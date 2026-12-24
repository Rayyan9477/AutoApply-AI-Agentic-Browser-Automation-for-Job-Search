import { loadConfig } from '../lib/config';

const base: Record<string, unknown> = {
  account: '253025918446',
  region: 'us-east-1',
  domain: '',
  hostedZoneId: '',
  hostedZoneName: '',
  appSubdomain: 'app',
  sesSenderEmail: 'owner@example.com',
  alarmEmail: '',
  azIds: ['use1-az1', 'use1-az2'],
  azNames: ['us-east-1a', 'us-east-1b'],
  imageTag: 'bootstrap',
  bootstrap: false,
  budgetMonthlyUsd: 150,
};

const load = (over: Record<string, unknown> = {}) => {
  const ctx = { ...base, ...over };
  return loadConfig((k) => ctx[k]);
};

describe('loadConfig', () => {
  it('defaults cpuArchitecture to ARM64 and accepts X86_64 (case-insensitive)', () => {
    expect(load().cpuArchitecture).toBe('ARM64');
    expect(load({ cpuArchitecture: 'ARM64' }).cpuArchitecture).toBe('ARM64');
    expect(load({ cpuArchitecture: 'x86_64' }).cpuArchitecture).toBe('X86_64');
  });

  it('rejects an unknown cpuArchitecture', () => {
    expect(() => load({ cpuArchitecture: 'amd64' })).toThrow(/cpuArchitecture/);
    expect(() => load({ cpuArchitecture: true })).toThrow(/cpuArchitecture/);
  });

  it('accepts the default placeholders (no domain, sandbox SES)', () => {
    const c = load();
    expect(c.customDomain).toBe(false);
    expect(c.appHost).toBeUndefined();
    expect(c.azIds).toEqual(['use1-az1', 'use1-az2']);
    expect(c.budgetMonthlyUsd).toBe(150);
  });

  it('is read-only', () => {
    const c = load();
    expect(Object.isFrozen(c)).toBe(true);
    expect(Object.isFrozen(c.azIds)).toBe(true);
  });

  it('rejects use1-az3 anywhere in azIds', () => {
    expect(() => load({ azIds: ['use1-az1', 'use1-az3'] })).toThrow(/use1-az3/);
    expect(() => load({ azIds: ['use1-az3', 'use1-az2'] })).toThrow(/use1-az3/);
  });

  it('requires matching, distinct azIds and azNames', () => {
    expect(() => load({ azIds: ['use1-az1'], azNames: ['us-east-1a'] })).toThrow(/at least 2/);
    expect(() => load({ azNames: ['us-east-1a'] })).toThrow(/same length/);
    expect(() => load({ azIds: ['use1-az1', 'use1-az1'] })).toThrow(/duplicates/);
    expect(() => load({ azNames: ['us-east-1a', 'eu-west-1a'] })).toThrow(/azName/);
  });

  it('requires sesSenderEmail when domain is empty', () => {
    expect(() => load({ sesSenderEmail: '' })).toThrow(/sesSenderEmail/);
    expect(() => load({ sesSenderEmail: 'not-an-email' })).toThrow(/sesSenderEmail/);
  });

  it('supports custom domain mode and derives the app host', () => {
    const c = load({
      domain: 'example.com',
      hostedZoneId: 'Z0123456789ABC',
      hostedZoneName: 'example.com',
      sesSenderEmail: '',
    });
    expect(c.customDomain).toBe(true);
    expect(c.appHost).toBe('app.example.com');
  });

  it('requires hosted zone attributes when a domain is set', () => {
    expect(() => load({ domain: 'example.com' })).toThrow(/hostedZoneId/);
    expect(() =>
      load({ domain: 'example.com', hostedZoneId: 'Z0123456789ABC', hostedZoneName: 'other.org' }),
    ).toThrow(/inside/);
  });

  it('rejects zone attributes without a domain', () => {
    expect(() => load({ hostedZoneId: 'Z0123456789ABC' })).toThrow(/domain is empty/);
  });

  it('rejects non-alphanumeric names', () => {
    expect(() => load({ appSubdomain: 'app_1!' })).toThrow(/appSubdomain/);
    expect(() => load({ appSubdomain: '-app' })).toThrow(/appSubdomain/);
    expect(() => load({ imageTag: 'bad tag!' })).toThrow(/imageTag/);
  });

  it('rejects bad account and region', () => {
    expect(() => load({ account: '123' })).toThrow(/account/);
    expect(() => load({ region: 'eu-west-1' })).toThrow(/us-east-1/);
  });

  it('parses string context passed via -c', () => {
    const c = load({ azIds: '["use1-az1","use1-az2"]', bootstrap: 'true', budgetMonthlyUsd: '200' });
    expect(c.bootstrap).toBe(true);
    expect(c.budgetMonthlyUsd).toBe(200);
    expect(() => load({ bootstrap: 'yes' })).toThrow(/bootstrap/);
  });

  it('validates the optional CloudFront domain and prefix list id', () => {
    expect(load().cloudfrontDomain).toBe('');
    expect(load({ cloudfrontDomain: 'd111111abcdef8.cloudfront.net' }).cloudfrontDomain).toBe('d111111abcdef8.cloudfront.net');
    expect(() => load({ cloudfrontDomain: 'example.com' })).toThrow(/cloudfrontDomain/);
    expect(load({ cloudfrontPrefixListId: 'pl-3b927c52' }).cloudfrontPrefixListId).toBe('pl-3b927c52');
    expect(() => load({ cloudfrontPrefixListId: 'nope' })).toThrow(/cloudfrontPrefixListId/);
  });
});

describe('loadConfig dnsMode', () => {
  const zone = { domain: 'example.com', hostedZoneId: 'Z0123456789ABC', hostedZoneName: 'example.com', sesSenderEmail: '' };

  it('is none without a domain and route53 by default with a domain', () => {
    expect(load().dnsMode).toBe('none');
    expect(load(zone).dnsMode).toBe('route53');
    expect(load({ ...zone, dnsMode: 'route53' }).dnsMode).toBe('route53');
  });

  it('manual mode needs a domain, derives the same app host and forbids hosted zone keys', () => {
    const c = load({ domain: 'example.com', dnsMode: 'manual', sesSenderEmail: '' });
    expect(c.dnsMode).toBe('manual');
    expect(c.customDomain).toBe(true);
    expect(c.appHost).toBe('app.example.com');
    expect(() => load({ domain: 'example.com', dnsMode: 'manual', hostedZoneId: 'Z0123456789ABC' })).toThrow(/hostedZone/);
    expect(() => load({ domain: 'example.com', dnsMode: 'manual', hostedZoneName: 'example.com' })).toThrow(/hostedZone/);
  });

  it('rejects dnsMode without a domain, unknown values, and route53 without a zone', () => {
    expect(() => load({ dnsMode: 'manual' })).toThrow(/dnsMode/);
    expect(() => load({ dnsMode: 'route53' })).toThrow(/dnsMode/);
    expect(() => load({ ...zone, dnsMode: 'cloudflare' })).toThrow(/dnsMode/);
    expect(() => load({ domain: 'example.com', dnsMode: 'route53' })).toThrow(/hostedZoneId/);
  });

  it('points a domain without a zone at dnsMode=manual', () => {
    expect(() => load({ domain: 'example.com' })).toThrow(/dnsMode=manual/);
  });

  it('manual mode validates the domain hostname', () => {
    expect(() => load({ domain: 'not a host', dnsMode: 'manual' })).toThrow(/domain/);
  });
});

describe('loadConfig anomalyMonitorArn', () => {
  it('defaults to empty and accepts a Cost Explorer monitor ARN', () => {
    expect(load().anomalyMonitorArn).toBe('');
    const arn = 'arn:aws:ce::253025918446:anomalymonitor/abcd1234-ab12-cd34-ef56-0123456789ab';
    expect(load({ anomalyMonitorArn: arn }).anomalyMonitorArn).toBe(arn);
  });
  it('rejects a malformed ARN', () => {
    expect(() => load({ anomalyMonitorArn: 'not-an-arn' })).toThrow(/anomalyMonitorArn/);
  });
});

describe('loadConfig captcha context', () => {
  it('defaults to no site key and not required', () => {
    const c = load();
    expect(c.captchaSiteKey).toBe('');
    expect(c.captchaRequired).toBe(false);
  });

  it('accepts a site key with required as a string or boolean', () => {
    const c = load({ captchaSiteKey: '0x4AAAAAAAtestkey1', captchaRequired: 'true' });
    expect(c.captchaSiteKey).toBe('0x4AAAAAAAtestkey1');
    expect(c.captchaRequired).toBe(true);
    expect(load({ captchaSiteKey: '0x4AAAAAAAtestkey1', captchaRequired: true }).captchaRequired).toBe(true);
  });

  it('rejects required without a site key', () => {
    expect(() => load({ captchaRequired: 'true' })).toThrow(/captchaSiteKey/);
  });

  it('rejects malformed or placeholder site keys and a non-boolean required flag', () => {
    expect(() => load({ captchaSiteKey: 'bad key!' })).toThrow(/captchaSiteKey/);
    expect(() => load({ captchaSiteKey: 'REPLACE_ME_site' })).toThrow(/captchaSiteKey/);
    expect(() => load({ captchaRequired: 'maybe' })).toThrow(/captchaRequired/);
  });
});
