import { closeSync, fstatSync, openSync, readSync, statSync } from 'node:fs';

/** Path of the dev API log the "log" mail provider writes to (unset = local suite skipped). */
export const MAIL_LOG = process.env.E2E_MAIL_LOG ?? '';

/** Current size of the log in bytes: record it BEFORE the action that sends the email. */
export function logOffset(file: string = MAIL_LOG): number {
  return statSync(file).size;
}

/** Only the bytes written after `offset`. */
function readFrom(file: string, offset: number): string {
  const fd = openSync(file, 'r');
  try {
    const size = fstatSync(fd).size;
    if (size <= offset) return '';
    const buf = Buffer.alloc(size - offset);
    readSync(fd, buf, 0, buf.length, offset);
    return buf.toString('utf8');
  } finally {
    closeSync(fd);
  }
}

export type MailKind = 'verify' | 'reset';

/** Masked form the dev mailer logs: first character, three stars, domain (`p***@example.com`). */
export function maskedRecipient(email: string): string {
  const [local = '', domain = ''] = email.split('@');
  return `${local.charAt(0)}***@${domain}`;
}

/** Newest verify/reset link for `email` written after `offset`, or null. */
export function findLink(kind: MailKind, email: string, offset: number, file: string = MAIL_LOG): string | null {
  const event = kind === 'verify' ? 'email_verification_email' : 'password_reset_email';
  const key = kind === 'verify' ? 'verify_link' : 'reset_link';
  const to = `to=${maskedRecipient(email)}`;
  const lines = readFrom(file, offset)
    .split(/\r?\n/)
    .filter((l) => l.includes(event) && l.includes(to));
  for (let i = lines.length - 1; i >= 0; i -= 1) {
    const m = new RegExp(`${key}='([^']+)'`).exec(lines[i] ?? '');
    if (m?.[1]) return m[1];
  }
  return null;
}

/** Poll the log (up to `timeoutMs`) for the newest link for `email` written after `offset`. */
export async function waitForLink(kind: MailKind, email: string, offset: number, timeoutMs = 15_000): Promise<string> {
  const deadline = Date.now() + timeoutMs;
  for (;;) {
    const link = findLink(kind, email, offset);
    if (link) return link;
    if (Date.now() > deadline) throw new Error(`No ${kind} link for ${maskedRecipient(email)} within ${timeoutMs}ms`);
    await new Promise((r) => setTimeout(r, 250));
  }
}
