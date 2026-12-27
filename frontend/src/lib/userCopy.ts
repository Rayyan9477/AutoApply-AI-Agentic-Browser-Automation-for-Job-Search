/** Filters server-provided free text so developer details never reach users. */
const LEAK_RE = /[A-Z]{2,}__[A-Z_]+|resume_id|LIVE_APPLY|\bbrowser\.|traceback/i;

export function userFacingNote(app: { status: string; notes?: string | null }): string | null {
  if (app.status === 'simulated') return null;
  const note = app.notes?.trim();
  if (!note || LEAK_RE.test(note)) return null;
  return note;
}

/** The user's own note for the editor (`user_notes`): status-independent and never a system note. */
export function editableNote(app: { user_notes?: string | null }): string {
  return app.user_notes?.trim() ?? '';
}
