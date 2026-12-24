import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';
import { execFileSync } from 'child_process';

// eslint-disable-next-line @typescript-eslint/no-var-requires
const { setContext } = require('../scripts/set-context.js');

const SRC = fs.readFileSync(path.join(__dirname, '..', 'cdk.json'), 'utf8');

function tmpCdk(): string {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'cdkjson-'));
  const f = path.join(dir, 'cdk.json');
  fs.writeFileSync(f, SRC);
  return f;
}

describe('set-context.js (deploy.sh --first-deploy persists cloudfrontDomain)', () => {
  it('writes cloudfrontDomain, leaves every other key and byte untouched, and is idempotent', () => {
    const f = tmpCdk();
    const before = JSON.parse(SRC);
    expect(setContext(f, 'cloudfrontDomain', 'd111abcdef8.cloudfront.net')).toBe(true);
    const after = JSON.parse(fs.readFileSync(f, 'utf8'));
    expect(after.context.cloudfrontDomain).toBe('d111abcdef8.cloudfront.net');
    after.context.cloudfrontDomain = before.context.cloudfrontDomain;
    expect(after).toEqual(before);
    const once = fs.readFileSync(f, 'utf8');
    expect(setContext(f, 'cloudfrontDomain', 'd111abcdef8.cloudfront.net')).toBe(false);
    expect(fs.readFileSync(f, 'utf8')).toBe(once);
    // only that one line differs
    const a = SRC.split('\n');
    const b = once.split('\n');
    expect(b.length).toBe(a.length);
    expect(b.filter((l, i) => l !== a[i])).toHaveLength(1);
  });

  it('writes "$" sequences in a value literally (no replacement-pattern expansion)', () => {
    const f = tmpCdk();
    const key = 'hostedZoneName';
    const value = 'a$&b$$c$1d$`e';
    expect(setContext(f, key as string, value)).toBe(true);
    expect(JSON.parse(fs.readFileSync(f, 'utf8')).context[key as string]).toBe(value);
  });

  it('rejects a non-cloudfront domain and a missing key', () => {
    const f = tmpCdk();
    expect(() => setContext(f, 'cloudfrontDomain', 'evil.example.com')).toThrow(/cloudfront/);
    expect(() => setContext(f, 'noSuchKey', 'x')).toThrow(/not found/);
    expect(fs.readFileSync(f, 'utf8')).toBe(SRC);
  });

  it('works as a CLI', () => {
    const f = tmpCdk();
    execFileSync('node', [path.join(__dirname, '..', 'scripts', 'set-context.js'), f, 'cloudfrontDomain', 'abc123.cloudfront.net']);
    expect(JSON.parse(fs.readFileSync(f, 'utf8')).context.cloudfrontDomain).toBe('abc123.cloudfront.net');
  });
});
