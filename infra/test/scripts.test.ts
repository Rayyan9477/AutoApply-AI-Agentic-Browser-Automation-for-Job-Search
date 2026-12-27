import { spawnSync } from 'child_process';
import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';

const dir = path.join(__dirname, '..', 'scripts');
const hasBash = spawnSync('bash', ['--version']).status === 0;

(hasBash ? describe : describe.skip)('deploy scripts', () => {
  test.each(fs.readdirSync(dir).filter((f) => f.endsWith('.sh')))('%s passes bash -n', (f) => {
    const r = spawnSync('bash', ['-n', path.join(dir, f)], { encoding: 'utf8' });
    expect(r.stderr).toBe('');
    expect(r.status).toBe(0);
  });

  test('create-invites.sh never reads plaintext codes back from CloudWatch', () => {
    const s = fs.readFileSync(path.join(dir, 'create-invites.sh'), 'utf8');
    expect(s).not.toContain('get-log-events');
    expect(s).toContain('--code-hash');
    expect(s).toContain("randomBytes(12).toString(\"base64url\")");
  });

  test('create-invites.sh refuses --count above 50 (ECS command overrides are capped at 8192 chars)', () => {
    const s = fs.readFileSync(path.join(dir, 'create-invites.sh'), 'utf8');
    expect(s).toContain('8192');
    const r = spawnSync('bash', [path.join(dir, 'create-invites.sh'), '--count', '51'], { encoding: 'utf8' });
    expect(r.status).toBe(2);
    expect(r.stderr).toMatch(/at most 50/);
  });

  test('deploy.sh builds for the cdk.json cpuArchitecture and persists cloudfrontDomain', () => {
    const s = fs.readFileSync(path.join(dir, 'deploy.sh'), 'utf8');
    expect(s).toContain('docker_platform');
    expect(s).not.toContain('--platform linux/arm64');
    expect(s).toContain('persist_cloudfront_domain');
  });

  test('deploy.sh --first-deploy tells a manual-DNS owner about the certificate pause and prints the records', () => {
    const s = fs.readFileSync(path.join(dir, 'deploy.sh'), 'utf8');
    expect(s).toContain('dnsMode');
    expect(s).toContain('dns-records.sh');
  });

  test('preflight.sh checks the captcha secret, failing only when a site key is configured', () => {
    const s = fs.readFileSync(path.join(dir, 'preflight.sh'), 'utf8');
    const block = s.slice(s.indexOf('CAPTCHA_SECRET='), s.indexOf('if [ "$PROBLEMS" -gt 0 ]'));
    expect(block).toContain('autoapply/prod/captcha');
    expect(block).toContain('warn ');
    expect(block).toContain('captchaSiteKey');
    expect(block).toContain('secret_problem');
    expect(block).not.toMatch(/\bbad /);
    expect(block).not.toContain('get-secret-value');
  });

  const lib = path.join(dir, 'lib.sh').replace(/\\/g, '/');
  const bashEval = (code: string) =>
    spawnSync('bash', ['-c', `. "${lib}"; ${code}`], { encoding: 'utf8' });

  test('cdk.json targets X86_64 and docker_platform builds linux/amd64 for it', () => {
    const cdk = JSON.parse(fs.readFileSync(path.join(dir, '..', 'cdk.json'), 'utf8'));
    expect(cdk.context.cpuArchitecture).toBe('X86_64');
    const r = bashEval('docker_platform');
    expect(r.stdout).toBe('linux/amd64');
  });

  test('docker_platform still maps ARM64 to linux/arm64', () => {
    const r = bashEval('cfg() { echo ARM64; }; docker_platform');
    expect(r.stdout).toBe('linux/arm64');
  });

  test.each([
    'owner@example.invalid',
    'owner@example.com',
    'owner@example.org',
    'me@mail.example.com',
    'me@foo.invalid',
    'me@localhost',
    'not-an-email',
    '',
  ])('is_placeholder_email flags %p', (addr) => {
    expect(bashEval(`is_placeholder_email '${addr}'`).status).toBe(0);
  });

  test.each(['dev@gmail.com', 'rayyan@mycompany.io', 'a.b+c@sub.realdomain.co.uk', 'user@notexample.com'])(
    'is_placeholder_email accepts %p',
    (addr) => {
      expect(bashEval(`is_placeholder_email '${addr}'`).status).toBe(1);
    },
  );

  test('preflight.sh fails (bad) on a placeholder sesSenderEmail when no domain is set', () => {
    const s = fs.readFileSync(path.join(dir, 'preflight.sh'), 'utf8');
    const block = s.slice(s.indexOf('# 5. SES sender'), s.indexOf('# 6. Bedrock'));
    expect(block).toContain('is_placeholder_email');
    expect(block).toMatch(/bad "cdk\.json sesSenderEmail/);
    expect(block).toContain('dnsMode');
  });

  test('lib.sh exports a cygpath-based TMPDIR so aws.exe and node can open mktemp files on Git Bash', () => {
    const s = fs.readFileSync(path.join(dir, 'lib.sh'), 'utf8');
    expect(s).toContain('command -v cygpath');
    expect(s).toContain('export TMPDIR="$(cygpath -m /tmp)"');
  });

  test('register_task_revision fails loudly and deploy.sh dies on an empty task definition ARN', () => {
    const lib = fs.readFileSync(path.join(dir, 'lib.sh'), 'utf8');
    expect(lib).toMatch(/register-task-definition[^\n]*\n?[^\n]*\|\| \{ rm -f "\$tmp"; return 1; \}/);
    const d = fs.readFileSync(path.join(dir, 'deploy.sh'), 'utf8');
    expect(d).toContain('could not register a task definition revision for dbbootstrap');
    expect(d).toContain('could not register a task definition revision for migrate');
  });

  test('no script depends on /dev/stdin and every .sh is LF only', () => {
    for (const f of fs.readdirSync(dir).filter((x) => x.endsWith('.sh'))) {
      const s = fs.readFileSync(path.join(dir, f), 'utf8');
      expect(s).not.toContain('/dev/stdin');
      expect(s).not.toContain('\r');
    }
  });

  test('set-secret.sh maps names to keys, uses a temp file and never reads secrets back', () => {
    const s = fs.readFileSync(path.join(dir, 'set-secret.sh'), 'utf8');
    for (const k of ['EXA_API_KEY', 'CAPTCHA__SECRET_KEY', 'DB__PASSWORD', 'REDIS__AUTH_TOKEN', 'SECRETS__APP_KEYS']) {
      expect(s).toContain(k);
    }
    expect(s).toContain('read -rsp');
    expect(s).toContain('--secret-string "file://$F"');
    expect(s).not.toContain('get-secret-value');
    const r = spawnSync('bash', [path.join(dir, 'set-secret.sh'), 'bogus'], { encoding: 'utf8' });
    expect(r.status).toBe(2);
  });

  test('deploy.sh --first-deploy calls set-secret.sh exa instead of printing commands', () => {
    const s = fs.readFileSync(path.join(dir, 'deploy.sh'), 'utf8');
    expect(s).toContain('"$INFRA_DIR/scripts/set-secret.sh" exa');
    expect(s).not.toContain('print_secret_commands');
  });

  test('deploy.sh and rollback.sh fail fast without a TTY (cdk approval prompt)', () => {
    const lib = fs.readFileSync(path.join(dir, 'lib.sh'), 'utf8');
    expect(lib).toContain('process.stdout.isTTY');
    expect(lib).toContain('mintty');
    expect(fs.readFileSync(path.join(dir, 'deploy.sh'), 'utf8')).toContain('require_tty');
    expect(fs.readFileSync(path.join(dir, 'rollback.sh'), 'utf8')).toContain('require_tty');
    const r = bashEval('require_tty');
    expect(r.status).not.toBe(0);
    expect(r.stderr).toMatch(/real console/);
  });

  test('upload-spa.sh disables MSYS path conversion for the invalidation path', () => {
    const s = fs.readFileSync(path.join(dir, 'upload-spa.sh'), 'utf8');
    expect(s).toContain('MSYS_NO_PATHCONV=1 aws cloudfront create-invalidation');
  });

  test('preflight.sh requires alarmEmail and checks for an existing AWS services anomaly monitor', () => {
    const s = fs.readFileSync(path.join(dir, 'preflight.sh'), 'utf8');
    expect(s).toMatch(/bad "cdk\.json alarmEmail is empty/);
    expect(s).toContain('ce get-anomaly-monitors');
    expect(s).toContain('anomalyMonitorArn');
    expect(s).not.toMatch(/aws secretsmanager get-secret-value/);
  });

  test('deploy.sh deploys only the Edge stack first when moving an existing stack to a manual-DNS domain', () => {
    const s = fs.readFileSync(path.join(dir, 'deploy.sh'), 'utf8');
    expect(s).toContain('--exclusively');
    expect(s).toContain('get-email-identity');
  });

  test('Dockerfile strips CR from the entrypoint and retries the RDS CA download', () => {
    const d = fs.readFileSync(path.join(__dirname, '..', '..', 'docker', 'Dockerfile'), 'utf8');
    expect(d).toContain("sed -i 's/\\r$//' /usr/local/bin/entrypoint.sh");
    expect(d).toContain('--retry 5');
  });

  test('dns-records.sh is read-only, uses the Edge stack and never reads secret values', () => {
    const s = fs.readFileSync(path.join(dir, 'dns-records.sh'), 'utf8');
    expect(s).toContain('acm describe-certificate');
    expect(s).toContain('sesv2 get-email-identity');
    expect(s).toContain('dnsMode');
    expect(s).not.toMatch(/get-secret-value|put-|create-|delete-|update-/);
    const r = spawnSync('bash', [path.join(dir, 'dns-records.sh'), '--help'], { encoding: 'utf8' });
    expect(r.status).toBe(0);
    expect(r.stdout).toContain('Namecheap');
  });
  test('dns-records.sh tolerates a missing Edge stack: warns, exits 0 and still prints the static MX row', () => {
    const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'dnsrec-sh-'));
    const sdir = path.join(tmp, 'scripts');
    const bin = path.join(tmp, 'bin');
    fs.mkdirSync(sdir);
    fs.mkdirSync(bin);
    for (const f of ['lib.sh', 'dns-records.sh', 'dns-records.js']) fs.copyFileSync(path.join(dir, f), path.join(sdir, f));
    fs.writeFileSync(
      path.join(tmp, 'cdk.json'),
      JSON.stringify({ context: { domain: 'example.com', dnsMode: 'manual', appSubdomain: 'app' } }),
    );
    // Stub aws: every call fails like "Stack ... does not exist" (exit 254).
    fs.writeFileSync(path.join(bin, 'aws'), '#!/usr/bin/env bash\necho "Stack does not exist" >&2\nexit 254\n', { mode: 0o755 });
    const r = spawnSync('bash', [path.join(sdir, 'dns-records.sh')], {
      encoding: 'utf8',
      env: { ...process.env, PATH: `${bin}${path.delimiter}${process.env.PATH}` },
    });
    expect(r.status).toBe(0);
    expect(r.stderr).toMatch(/Edge stack has not been created yet/);
    expect(r.stdout).toMatch(/MX\s+mail\s+feedback-smtp\.us-east-1\.amazonses\.com/);
  });

  test('deploy.sh smoke falls back to the CloudFront domain when the manual-DNS app host does not resolve', () => {
    const s = fs.readFileSync(path.join(dir, 'deploy.sh'), 'utf8');
    expect(s).toContain('host_resolves');
    expect(s).toContain('DistributionDomain');
  });
});
