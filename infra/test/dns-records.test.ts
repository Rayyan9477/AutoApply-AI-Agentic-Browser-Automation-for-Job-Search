import { execFileSync } from 'child_process';
import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';

// eslint-disable-next-line @typescript-eslint/no-var-requires
const { buildRecords, formatRecords, relativeHost } = require('../scripts/dns-records.js');

// Fixtures shaped like `aws acm describe-certificate` and `aws sesv2 get-email-identity` output.
const acm = {
  Certificate: {
    DomainName: 'app.example.com',
    DomainValidationOptions: [
      {
        DomainName: 'app.example.com',
        ValidationStatus: 'PENDING_VALIDATION',
        ResourceRecord: {
          Name: '_0123abcd.app.example.com.',
          Type: 'CNAME',
          Value: '_9876fedc.abcdefgh.acm-validations.aws.',
        },
      },
    ],
  },
};
const ses = {
  VerifiedForSendingStatus: false,
  DkimAttributes: { SigningEnabled: true, Status: 'PENDING', Tokens: ['tok1', 'tok2', 'tok3'] },
  MailFromAttributes: { MailFromDomain: 'mail.example.com', MailFromDomainStatus: 'PENDING' },
};
const input = {
  domain: 'example.com',
  appHost: 'app.example.com',
  region: 'us-east-1',
  distributionDomain: 'd111abcdef8.cloudfront.net',
  acm,
  ses,
};

describe('relativeHost', () => {
  it('strips the domain and trailing dot, and maps the apex to @', () => {
    expect(relativeHost('_0123abcd.app.example.com.', 'example.com')).toBe('_0123abcd.app');
    expect(relativeHost('example.com', 'example.com')).toBe('@');
    expect(relativeHost('tok1._domainkey.example.com', 'example.com')).toBe('tok1._domainkey');
  });
  it('rejects names outside the domain', () => {
    expect(() => relativeHost('evil.org', 'example.com')).toThrow(/outside/);
  });
});

describe('buildRecords', () => {
  const recs = buildRecords(input);
  const find = (type: string, host: string) => recs.find((r: any) => r.type === type && r.host === host);

  it('lists the ACM validation CNAME relative to the domain, without trailing dots', () => {
    expect(find('CNAME', '_0123abcd.app')).toMatchObject({ value: '_9876fedc.abcdefgh.acm-validations.aws', purpose: expect.stringMatching(/certificate/i) });
  });

  it('points a subdomain app host at CloudFront with a CNAME', () => {
    expect(find('CNAME', 'app')).toMatchObject({ value: 'd111abcdef8.cloudfront.net' });
    expect(recs.some((r: any) => r.type === 'ALIAS')).toBe(false);
  });

  it('uses an ALIAS record at @ when the app host is the apex', () => {
    const apex = buildRecords({ ...input, appHost: 'example.com' });
    expect(apex.find((r: any) => r.type === 'ALIAS')).toMatchObject({ host: '@', value: 'd111abcdef8.cloudfront.net' });
    expect(apex.some((r: any) => r.type === 'CNAME' && r.host === '@')).toBe(false);
  });

  it('says the validation CNAME must stay permanently (ACM renewal)', () => {
    expect(find('CNAME', '_0123abcd.app').purpose).toMatch(/keep it permanently/);
  });

  it('suggests a URL redirect for the apex and never an ALIAS for a subdomain app host', () => {
    expect(find('URL Redirect', '@')).toMatchObject({ value: 'https://app.example.com' });
  });

  it('lists three DKIM CNAMEs', () => {
    for (const t of ['tok1', 'tok2', 'tok3']) {
      expect(find('CNAME', `${t}._domainkey`)).toMatchObject({ value: `${t}.dkim.amazonses.com` });
    }
  });

  it('lists MAIL FROM MX and SPF, root SPF and DMARC', () => {
    expect(find('MX', 'mail')).toMatchObject({ value: 'feedback-smtp.us-east-1.amazonses.com', priority: 10 });
    expect(find('TXT', 'mail')).toMatchObject({ value: 'v=spf1 include:amazonses.com ~all' });
    expect(find('TXT', '@')).toMatchObject({ value: 'v=spf1 include:amazonses.com ~all' });
    expect(find('TXT', '_dmarc')).toMatchObject({ value: 'v=DMARC1; p=none; rua=mailto:support@example.com' });
  });

  it('every record has type, host, value and a TTL', () => {
    for (const r of recs) {
      expect(r.type).toBeTruthy();
      expect(r.host).toBeTruthy();
      expect(r.value).toBeTruthy();
      expect(r.ttl).toBeTruthy();
    }
  });

  it('omits what is not known yet and says so (certificate not created, distribution not deployed)', () => {
    const early = buildRecords({ ...input, distributionDomain: '', acm: undefined });
    expect(early.some((r: any) => r.host === 'app')).toBe(false);
    expect(early.some((r: any) => r.purpose && /certificate/i.test(r.purpose))).toBe(false);
    expect(early.some((r: any) => r.host === 'tok1._domainkey')).toBe(true);
  });

  it('skips an ACM option that has no ResourceRecord yet (ACM publishes it a few seconds after creation)', () => {
    const pending = buildRecords({ ...input, acm: { Certificate: { DomainValidationOptions: [{ DomainName: 'app.example.com' }] } } });
    expect(pending.some((r: any) => /certificate/i.test(r.purpose))).toBe(false);
  });

  it('rejects a validation record outside the domain', () => {
    const bad = { Certificate: { DomainValidationOptions: [{ ResourceRecord: { Name: '_x.evil.org.', Type: 'CNAME', Value: 'v.' } }] } };
    expect(() => buildRecords({ ...input, acm: bad })).toThrow(/outside/);
  });
});

describe('formatRecords', () => {
  it('prints Type / Host / Value / TTL for Namecheap Advanced DNS', () => {
    const out = formatRecords(buildRecords(input), input);
    expect(out).toContain('Type');
    expect(out).toContain('Host');
    expect(out).toContain('Value');
    expect(out).toContain('TTL');
    expect(out).toContain('_0123abcd.app');
    expect(out).toContain('tok2._domainkey');
    expect(out).toMatch(/Automatic/);
    expect(out).not.toContain('example.com.\n');
  });
});

describe('formatRecords Namecheap mail-settings note', () => {
  const out = formatRecords(buildRecords(input), input);

  it('explains Email Forwarding vs Custom MX and that MAIL FROM MX lives on the mail subdomain', () => {
    expect(out).toMatch(/Mail Settings/);
    expect(out).toMatch(/Email Forwarding \(free\)/);
    expect(out).toMatch(/Custom MX/);
    expect(out).toMatch(/"mail" subdomain/);
  });

  it('offers two explicit choices, recommending forwarding and skipping the mail MX/TXT', () => {
    expect(out).toMatch(/\(A\) RECOMMENDED/);
    expect(out).toMatch(/SKIP the MX row and the TXT row for host "mail"/);
    expect(out).toMatch(/USE_DEFAULT_VALUE/);
    expect(out).toMatch(/\(B\) Only if you need a custom MAIL FROM/);
  });

  it('lists every forwarding MX and the hand-merged SPF for Custom MX mode', () => {
    for (const n of [1, 2, 3, 4, 5]) expect(out).toContain(`eforward${n}.registrar-servers.com`);
    expect(out).toMatch(/priority 15/);
    expect(out).toMatch(/priority 20/);
    expect(out).toContain('v=spf1 include:spf.efwd.registrar-servers.com include:amazonses.com ~all');
    expect(out).toMatch(/does not officially support forwarding/);
  });

  it('never claims MX can be added under Add New Record', () => {
    expect(out).not.toMatch(/Host "mail"/);
    expect(out).not.toMatch(/still accepts the MX row/);
    expect(out).toMatch(/no MX type under Host Records/);
  });
});

describe('dns-records.js CLI', () => {
  it('reads fixture JSON files and prints the records', () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'dnsrec-'));
    fs.writeFileSync(path.join(dir, 'acm.json'), JSON.stringify(acm));
    fs.writeFileSync(path.join(dir, 'ses.json'), JSON.stringify(ses));
    const out = execFileSync(
      'node',
      [
        path.join(__dirname, '..', 'scripts', 'dns-records.js'),
        '--domain', 'example.com',
        '--app-host', 'app.example.com',
        '--region', 'us-east-1',
        '--distribution-domain', 'd111abcdef8.cloudfront.net',
        '--acm-json', path.join(dir, 'acm.json'),
        '--ses-json', path.join(dir, 'ses.json'),
      ],
      { encoding: 'utf8' },
    );
    expect(out).toContain('tok3._domainkey');
    expect(out).toContain('d111abcdef8.cloudfront.net');
  });
});
