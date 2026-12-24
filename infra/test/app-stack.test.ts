import { App } from 'aws-cdk-lib';
import { Match, Template } from 'aws-cdk-lib/assertions';
import { AppStack } from '../lib/app-stack';
import { BaseStack } from '../lib/base-stack';
import { loadConfig } from '../lib/config';
import { DataStack } from '../lib/data-stack';

const baseCtx: Record<string, unknown> = {
  account: '253025918446',
  region: 'us-east-1',
  sesSenderEmail: 'owner@example.invalid',
  azIds: ['use1-az1', 'use1-az2'],
  azNames: ['us-east-1a', 'us-east-1b'],
  imageTag: 'abc123',
};

function build(extra: Record<string, unknown> = {}): { t: Template; base: Template } {
  const ctx = { ...baseCtx, ...extra };
  const app = new App();
  const config = loadConfig((k) => ctx[k]);
  const env = { account: config.account, region: config.region };
  const base = new BaseStack(app, 'Base', { env, config });
  const data = new DataStack(app, 'Data', {
    env,
    config,
    vpc: base.vpc,
    dataKey: base.dataKey,
    secretsKey: base.secretsKey,
    dbSecurityGroup: base.dbSg,
    redisSecurityGroup: base.redisSg,
    redisAuthSecret: base.redisAuthSecret,
  });
  const appStack = new AppStack(app, 'App', {
    env,
    config,
    vpc: base.vpc,
    albSg: base.albSg,
    apiSg: base.apiSg,
    workerSg: base.workerSg,
    migrateSg: base.migrateSg,
    dataKey: base.dataKey,
    secretsKey: base.secretsKey,
    repository: base.repository,
    alarmTopic: base.alarmTopic,
    appSecret: base.appSecret,
    fernetSecret: base.fernetSecret,
    exaSecret: base.exaSecret,
    captchaSecret: base.captchaSecret,
    redisAuthSecret: base.redisAuthSecret,
    dbAppSecret: base.dbAppSecret,
    dbMasterSecret: data.masterSecret,
    dbEndpointAddress: data.dbEndpointAddress,
    dbInstanceIdentifier: 'autoapply-prod-db',
    redisEndpointAddress: data.redisEndpointAddress,
    redisReplicationGroupId: 'autoapply-prod-valkey',
  });
  return { t: Template.fromStack(appStack), base: Template.fromStack(base) };
}

type Json = Record<string, any>;
function taskDefs(t: Template): Json[] {
  return Object.values(t.findResources('AWS::ECS::TaskDefinition')) as Json[];
}
function byFamily(t: Template, family: string): Json {
  const td = taskDefs(t).find((r) => r.Properties.Family === family);
  if (!td) throw new Error(`no task definition ${family}`);
  return td.Properties;
}
function logGroupRef(t: Template, name: string): Json {
  const id = Object.keys(t.findResources('AWS::Logs::LogGroup', { Properties: { LogGroupName: name } }))[0];
  return { Ref: id };
}
function envOf(td: Json): Record<string, string> {
  return Object.fromEntries((td.ContainerDefinitions[0].Environment as Json[]).map((e) => [e.Name, e.Value]));
}

describe('AppStack', () => {
  const { t, base } = build();

  it('never declares a container env name that is also a secret name (ECS RegisterTaskDefinition rejects it)', () => {
    for (const td of taskDefs(t)) {
      for (const c of td.Properties.ContainerDefinitions as Json[]) {
        const envNames = ((c.Environment ?? []) as Json[]).map((e) => e.Name);
        const secretNames = ((c.Secrets ?? []) as Json[]).map((s) => s.Name);
        expect(envNames.filter((n) => secretNames.includes(n))).toEqual([]);
      }
    }
    for (const fam of ['autoapply-prod-migrate', 'autoapply-prod-dbbootstrap']) {
      expect(envOf(byFamily(t, fam))).not.toHaveProperty('DB__USERNAME');
    }
    expect(envOf(byFamily(t, 'autoapply-prod-api')).DB__USERNAME).toBe('autoapply_app');
  });

  it('points the app at the custom proto header the CloudFront Function sets', () => {
    expect(envOf(byFamily(t, 'autoapply-prod-api')).PROXY__PROTO_HEADER).toBe('x-autoapply-proto');
  });

  it('names every task and execution role autoapply-prod-*', () => {
    const names = Object.values(t.findResources('AWS::IAM::Role')).map((r) => (r as Json).Properties.RoleName);
    expect(names.length).toBeGreaterThanOrEqual(8);
    for (const n of names) expect(n).toMatch(/^autoapply-prod-/);
  });

  it('creates a worker heartbeat metric filter and alarm that treats missing data as breaching', () => {
    t.hasResourceProperties('AWS::Logs::MetricFilter', {
      LogGroupName: logGroupRef(t, '/autoapply-prod/worker'),
      FilterPattern: Match.stringLikeRegexp('monitor\\.system_health'),
      MetricTransformations: [Match.objectLike({ MetricName: 'WorkerHeartbeat', MetricValue: '1' })],
    });
    t.hasResourceProperties('AWS::CloudWatch::Alarm', {
      AlarmName: 'autoapply-prod-worker-heartbeat',
      ComparisonOperator: 'LessThanThreshold',
      Threshold: 1,
      Period: 1800,
      TreatMissingData: 'breaching',
    });
  });

  it('creates LLM cost metric filters on api and worker plus a daily-sum alarm', () => {
    for (const lg of ['/autoapply-prod/api', '/autoapply-prod/worker']) {
      t.hasResourceProperties('AWS::Logs::MetricFilter', {
        LogGroupName: logGroupRef(t, lg),
        FilterPattern: Match.stringLikeRegexp('llm_completion_success'),
        MetricTransformations: [Match.objectLike({ MetricName: 'LlmCostUsd', MetricValue: '$.cost_usd' })],
      });
    }
    t.hasResourceProperties('AWS::CloudWatch::Alarm', {
      AlarmName: 'autoapply-prod-llm-daily-cost',
      Statistic: 'Sum',
      Period: 86400,
      ComparisonOperator: 'GreaterThanThreshold',
    });
  });

  it('skips the heartbeat alarm in bootstrap mode (worker has no tasks)', () => {
    const b = build({ bootstrap: true }).t;
    b.resourceCountIs('AWS::Logs::MetricFilter', 2);
    const names = Object.values(b.findResources('AWS::CloudWatch::Alarm')).map((a) => (a as Json).Properties.AlarmName);
    expect(names).not.toContain('autoapply-prod-worker-heartbeat');
  });

  it('creates a cluster with Container Insights', () => {
    t.hasResourceProperties('AWS::ECS::Cluster', {
      ClusterSettings: Match.arrayWith([{ Name: 'containerInsights', Value: 'enabled' }]),
    });
  });

  it('defines api, worker, migrate and dbbootstrap task definitions, all ARM64 Fargate', () => {
    const families = taskDefs(t)
      .map((r) => r.Properties.Family)
      .sort();
    expect(families).toEqual(['autoapply-prod-api', 'autoapply-prod-dbbootstrap', 'autoapply-prod-migrate', 'autoapply-prod-worker']);
    for (const td of taskDefs(t)) {
      expect(td.Properties.RuntimePlatform).toEqual({ CpuArchitecture: 'ARM64', OperatingSystemFamily: 'LINUX' });
      expect(td.Properties.RequiresCompatibilities).toEqual(['FARGATE']);
    }
  });

  it('uses X86_64 Fargate when cpuArchitecture=X86_64', () => {
    const { t: x } = build({ cpuArchitecture: 'X86_64' });
    expect(taskDefs(x)).toHaveLength(4);
    for (const td of taskDefs(x)) {
      expect(td.Properties.RuntimePlatform).toEqual({ CpuArchitecture: 'X86_64', OperatingSystemFamily: 'LINUX' });
    }
  });

  it('sizes api 512/1024 on port 8000 and worker 256/1024 with stopTimeout 120', () => {
    const api = byFamily(t, 'autoapply-prod-api');
    expect([api.Cpu, api.Memory]).toEqual(['512', '1024']);
    expect(api.ContainerDefinitions[0].PortMappings).toEqual([{ ContainerPort: 8000, Protocol: 'tcp' }]);
    expect(api.ContainerDefinitions[0].Command).toEqual(['api']);
    expect(JSON.stringify(api.ContainerDefinitions[0].HealthCheck.Command)).toContain('/livez');
    const worker = byFamily(t, 'autoapply-prod-worker');
    expect([worker.Cpu, worker.Memory]).toEqual(['256', '1024']);
    expect(worker.ContainerDefinitions[0].StopTimeout).toBe(120);
    expect(worker.ContainerDefinitions[0].Command).toEqual(['worker']);
    expect(byFamily(t, 'autoapply-prod-migrate').ContainerDefinitions[0].Command).toEqual(['migrate']);
    expect(byFamily(t, 'autoapply-prod-dbbootstrap').ContainerDefinitions[0].Command).toEqual(['dbbootstrap']);
  });

  it('pulls the image from the autoapply ECR repository at the configured tag', () => {
    const image = JSON.stringify(byFamily(t, 'autoapply-prod-api').ContainerDefinitions[0].Image);
    expect(image).toContain('":abc123"');
  });

  it('sets the app env contract exactly', () => {
    const e = envOf(byFamily(t, 'autoapply-prod-api'));
    expect(e).toMatchObject({
      ENVIRONMENT: 'production',
      REGISTRATION_MODE: 'invite',
      DB__PORT: '5432',
      DB__NAME: 'autoapply',
      DB__USERNAME: 'autoapply_app',
      DB__SSL_MODE: 'verify-full',
      DB__SSL_CA_FILE: '/etc/ssl/rds/global-bundle.pem',
      REDIS__PORT: '6379',
      REDIS__TLS: 'true',
      PROXY__MODE: 'cloudfront',
      PROXY__TRUSTED_CIDRS: '["10.40.0.0/16"]',
      EMAIL__PROVIDER: 'ses',
      EMAIL__SES_REGION: 'us-east-1',
      EMAIL__SES_CONFIGURATION_SET: 'autoapply-prod',
      EMAIL__FROM_ADDRESS: 'owner@example.invalid',
      SECRETS__PROVIDER: 'kms',
      SECRETS__KMS_REGION: 'us-east-1',
      STORAGE__PROVIDER: 's3',
      STORAGE__BUCKET: 'autoapply-prod-files-253025918446',
      STORAGE__REGION: 'us-east-1',
      STORAGE__SSE: 'aws:kms',
      FEATURES__BOARD_SEARCH: 'false',
      FEATURES__SESSION_IMPORT: 'false',
      BROWSER__LIVE_APPLY: 'false',
      LLM__PREFERRED_PROVIDER: 'bedrock',
      LLM__DEFAULT_MODEL: 'bedrock/us.anthropic.claude-sonnet-4-6',
      LLM__BEDROCK_REGION: 'us-east-1',
      LLM__USER_MONTHLY_BUDGET_USD: '2',
      LLM__PLATFORM_MONTHLY_BUDGET_USD: '50',
      EXA__DAILY_SEARCHES_PER_USER: '25',
      ANONYMIZED_TELEMETRY: 'false',
      BROWSER_USE_CLOUD_SYNC: 'false',
    });
    expect(JSON.parse(e.LLM__FALLBACK_PROVIDERS)).toEqual(['bedrock/google.gemma-3-27b-it']);
    expect(JSON.parse(e.CORS_ORIGINS)).toHaveLength(1);
    for (const k of ['DB__HOST', 'REDIS__HOST', 'SECRETS__KMS_KEY_ID', 'STORAGE__KMS_KEY_ID', 'SUPPORT_EMAIL', 'LEGAL__TERMS_VERSION', 'EMAIL__FRONTEND_BASE_URL']) {
      expect(e[k]).toBeDefined();
    }
    expect(e.EMAIL__FRONTEND_BASE_URL).toMatch(/^https:\/\//);
  });

  it('limits sandboxed parses to one at a time on the api task only', () => {
    expect(envOf(byFamily(t, 'autoapply-prod-api')).PARSER__MAX_CONCURRENCY).toBe('1');
    for (const fam of ['worker', 'migrate', 'dbbootstrap']) {
      expect(envOf(byFamily(t, `autoapply-prod-${fam}`)).PARSER__MAX_CONCURRENCY).toBeUndefined();
    }
  });

  it('requires email verification and, by default, injects no CAPTCHA env or secret anywhere (boots clean)', () => {
    for (const fam of ['api', 'worker', 'migrate', 'dbbootstrap']) {
      const td = byFamily(t, `autoapply-prod-${fam}`);
      const e = envOf(td);
      expect(e.AUTH__REQUIRE_EMAIL_VERIFICATION).toBe('true');
      expect(Object.keys(e).filter((k) => k.startsWith('CAPTCHA__'))).toEqual([]);
      const secrets = ((td.ContainerDefinitions[0].Secrets ?? []) as Json[]).map((s) => s.Name);
      expect(secrets).not.toContain('CAPTCHA__SECRET_KEY');
    }
  });

  it('injects the CAPTCHA site key, required flag and secret into the api task only when a site key is set', () => {
    const c = build({ captchaSiteKey: '0x4AAAAAAAtestkey1', captchaRequired: 'true' }).t;
    const apiDef = byFamily(c, 'autoapply-prod-api');
    const e = envOf(apiDef);
    expect(e.CAPTCHA__SITE_KEY).toBe('0x4AAAAAAAtestkey1');
    expect(e.CAPTCHA__REQUIRED).toBe('true');
    const secret = (apiDef.ContainerDefinitions[0].Secrets as Json[]).find((s) => s.Name === 'CAPTCHA__SECRET_KEY');
    expect(secret).toBeDefined();
    expect(JSON.stringify(secret)).toContain('CAPTCHA__SECRET_KEY');
    // The worker also runs the production gate, so it must get neither half of the pair.
    for (const fam of ['worker', 'migrate', 'dbbootstrap']) {
      const td = byFamily(c, `autoapply-prod-${fam}`);
      expect(Object.keys(envOf(td)).filter((k) => k.startsWith('CAPTCHA__'))).toEqual([]);
      expect(((td.ContainerDefinitions[0].Secrets ?? []) as Json[]).map((s) => s.Name)).not.toContain('CAPTCHA__SECRET_KEY');
    }
    // The api execution role may read the captcha secret (scoped to its ARN); the worker's must not.
    const policyFor = (name: string): string =>
      JSON.stringify(Object.values(c.findResources('AWS::IAM::Policy')).filter((p) => (p as Json).Properties.PolicyName.startsWith(name)));
    expect(policyFor('ApiExecutionRole')).toContain('RefCaptchaSecret');
    expect(policyFor('WorkerExecutionRole')).not.toContain('RefCaptchaSecret');
  });

  it('defaults CAPTCHA__REQUIRED to false when only a site key is given', () => {
    const c = build({ captchaSiteKey: '0x4AAAAAAAtestkey1' }).t;
    expect(envOf(byFamily(c, 'autoapply-prod-api')).CAPTCHA__REQUIRED).toBe('false');
  });

  it('injects credentials as ECS secrets and never as plain env', () => {
    const api = byFamily(t, 'autoapply-prod-api').ContainerDefinitions[0];
    const secretNames = (api.Secrets as Json[]).map((s) => s.Name).sort();
    expect(secretNames).toEqual(['AUTH__SECRET_KEY', 'DB__PASSWORD', 'EXA_API_KEY', 'METRICS_TOKEN', 'REDIS__AUTH_TOKEN']);
    // SECRETS__APP_KEYS must not be injected: an empty/malformed legacy Fernet key is not boot-validated.
    expect(JSON.stringify(taskDefs(t))).not.toContain('fernet');
    for (const td of taskDefs(t)) {
      const names = (td.Properties.ContainerDefinitions[0].Environment as Json[]).map((e) => e.Name);
      for (const n of ['DB__PASSWORD', 'REDIS__AUTH_TOKEN', 'AUTH__SECRET_KEY', 'METRICS_TOKEN', 'EXA_API_KEY', 'SECRETS__APP_KEYS', 'APP_DB_PASSWORD']) {
        expect(names).not.toContain(n);
      }
    }
    expect(JSON.stringify(taskDefs(t))).not.toMatch(/REPLACE_ME/);
  });

  it('runs migrate and dbbootstrap with the RDS master credentials', () => {
    for (const fam of ['autoapply-prod-migrate', 'autoapply-prod-dbbootstrap']) {
      const secrets = byFamily(t, fam).ContainerDefinitions[0].Secrets as Json[];
      const names = secrets.map((s) => s.Name);
      expect(names).toEqual(expect.arrayContaining(['DB__USERNAME', 'DB__PASSWORD']));
      expect(JSON.stringify(secrets.find((s) => s.Name === 'DB__USERNAME'))).toContain(':username::');
    }
    const boot = byFamily(t, 'autoapply-prod-dbbootstrap').ContainerDefinitions[0].Secrets as Json[];
    expect(boot.map((s) => s.Name)).toContain('APP_DB_PASSWORD');
  });

  it('runs services with circuit breaker rollback, 100/200 percent and a 60 s grace period', () => {
    t.resourceCountIs('AWS::ECS::Service', 2);
    t.allResourcesProperties('AWS::ECS::Service', {
      LaunchType: 'FARGATE',
      DeploymentConfiguration: Match.objectLike({
        MinimumHealthyPercent: 100,
        MaximumPercent: 200,
        DeploymentCircuitBreaker: { Enable: true, Rollback: true },
      }),
      DesiredCount: 1,
    });
    t.hasResourceProperties('AWS::ECS::Service', { ServiceName: 'autoapply-prod-api', HealthCheckGracePeriodSeconds: 60 });
  });

  it('creates services with zero tasks when bootstrap=true and skips the running-task alarms', () => {
    const b = build({ bootstrap: true }).t;
    b.allResourcesProperties('AWS::ECS::Service', { DesiredCount: 0 });
    b.resourcePropertiesCountIs('AWS::CloudWatch::Alarm', { Namespace: 'ECS/ContainerInsights' }, 0);
  });

  it('uses an internal ALB with a 600 s idle timeout and deletion protection', () => {
    t.hasResourceProperties('AWS::ElasticLoadBalancingV2::LoadBalancer', {
      Scheme: 'internal',
      Type: 'application',
      LoadBalancerAttributes: Match.arrayWith([{ Key: 'idle_timeout.timeout_seconds', Value: '600' }]),
    });
    t.hasResourceProperties('AWS::ElasticLoadBalancingV2::LoadBalancer', {
      LoadBalancerAttributes: Match.arrayWith([{ Key: 'deletion_protection.enabled', Value: 'true' }]),
    });
  });

  it('listens on HTTP 80 only and checks /readyz with a 30 s deregistration delay', () => {
    t.resourceCountIs('AWS::ElasticLoadBalancingV2::Listener', 1);
    t.hasResourceProperties('AWS::ElasticLoadBalancingV2::Listener', { Port: 80, Protocol: 'HTTP' });
    t.hasResourceProperties('AWS::ElasticLoadBalancingV2::TargetGroup', {
      Port: 8000,
      TargetType: 'ip',
      HealthCheckPath: '/readyz',
      TargetGroupAttributes: Match.arrayWith([{ Key: 'deregistration_delay.timeout_seconds', Value: '30' }]),
    });
  });

  it('admits only the CloudFront managed prefix list on the ALB by default (port 80), and nothing from the internet', () => {
    t.resourceCountIs('AWS::EC2::SecurityGroupIngress', 1);
    t.hasResourceProperties('AWS::EC2::SecurityGroupIngress', {
      SourcePrefixListId: 'pl-3b927c52',
      FromPort: 80,
      ToPort: 80,
      IpProtocol: 'tcp',
    });
    expect(JSON.stringify(t.toJSON())).not.toContain('0.0.0.0/0');
  });

  it('adds no ALB ingress when the prefix list is explicitly emptied', () => {
    build({ cloudfrontPrefixListId: '' }).t.resourceCountIs('AWS::EC2::SecurityGroupIngress', 0);
  });

  it('admits the CloudFront managed prefix list on the ALB when configured', () => {
    const p = build({ cloudfrontPrefixListId: 'pl-3b927c52' }).t;
    p.hasResourceProperties('AWS::EC2::SecurityGroupIngress', {
      SourcePrefixListId: 'pl-3b927c52',
      FromPort: 80,
      ToPort: 80,
      IpProtocol: 'tcp',
    });
  });

  it('keeps IAM least-privilege: no wildcard Allow actions, Bedrock scoped to profile and model ARNs, Mantle denied', () => {
    const statements: Json[] = [];
    for (const p of Object.values(t.findResources('AWS::IAM::Policy')) as Json[]) {
      const st = p.Properties.PolicyDocument.Statement;
      statements.push(...(Array.isArray(st) ? st : [st]));
    }
    const asArr = (v: unknown): unknown[] => (Array.isArray(v) ? v : [v]);
    for (const s of statements.filter((x) => x.Effect === 'Allow')) {
      for (const a of asArr(s.Action)) {
        expect(String(a)).not.toBe('*');
        expect(String(a)).not.toMatch(/:\*$/);
      }
    }
    const bedrockAllow = statements.filter((s) => s.Effect === 'Allow' && asArr(s.Action).some((a) => String(a).startsWith('bedrock:')));
    expect(bedrockAllow.length).toBeGreaterThanOrEqual(3);
    const resources = JSON.stringify(bedrockAllow.map((s) => s.Resource));
    expect(resources).toContain('inference-profile/us.anthropic.claude-sonnet-4-6');
    for (const r of ['us-east-1', 'us-east-2', 'us-west-2']) {
      expect(resources).toContain(`arn:aws:bedrock:${r}::foundation-model/anthropic.claude-sonnet-4-6`);
    }
    expect(resources).toContain('foundation-model/google.gemma-3-27b-it');
    expect(resources).not.toContain('"*"');
    expect(JSON.stringify(bedrockAllow)).toContain('bedrock:InferenceProfileArn');
    const deny = statements.find((s) => s.Effect === 'Deny');
    expect(deny).toMatchObject({ Action: ['bedrock:CallWithBearerToken', 'bedrock-mantle:*'] });
  });

  it('limits SES to the identity and configuration set, S3 to the files bucket and KMS to the data key', () => {
    const doc = JSON.stringify(t.findResources('AWS::IAM::Policy'));
    // SES sandbox authorises the recipient identity too, so the resource is identity/* (account+region
    // scoped) and the ses:FromAddress condition is what pins the sender.
    const sesStmt = Object.values(t.findResources('AWS::IAM::Policy'))
      .flatMap((p: any) => p.Properties.PolicyDocument.Statement)
      .find((st: any) => st.Sid === 'SesSend');
    expect(sesStmt).toBeDefined();
    expect(sesStmt.Resource).toEqual([
      'arn:aws:ses:us-east-1:253025918446:identity/*',
      'arn:aws:ses:us-east-1:253025918446:configuration-set/autoapply-prod',
    ]);
    expect(sesStmt.Condition).toEqual({ StringEquals: { 'ses:FromAddress': 'owner@example.invalid' } });
    expect(doc).not.toContain('identity/owner@example.invalid');
    expect(doc).toContain('arn:aws:s3:::autoapply-prod-files-253025918446/*');
    expect(doc).toContain('kms:GenerateDataKey');
  });

  it('gives each log group 30-day retention and the data CMK', () => {
    t.resourceCountIs('AWS::Logs::LogGroup', 4);
    t.allResourcesProperties('AWS::Logs::LogGroup', { RetentionInDays: 30, KmsKeyId: Match.anyValue() });
  });

  it('wires the alarm set to the SNS topic', () => {
    const alarms = Object.values(t.findResources('AWS::CloudWatch::Alarm')) as Json[];
    expect(alarms.length).toBeGreaterThanOrEqual(9);
    for (const a of alarms) {
      expect(a.Properties.AlarmActions).toHaveLength(1);
    }
    const metrics = alarms.map((a) => a.Properties.MetricName);
    for (const m of ['HTTPCode_Target_5XX_Count', 'HTTPCode_ELB_5XX_Count', 'UnHealthyHostCount', 'CPUUtilization', 'FreeStorageSpace', 'DatabaseConnections', 'DatabaseMemoryUsagePercentage', 'RunningTaskCount']) {
      expect(metrics).toContain(m);
    }
  });

  it('does not make the Base stack depend on the App stack', () => {
    expect(JSON.stringify(base.toJSON())).not.toContain('TaskRole');
  });

  it('supports the custom-domain mode', () => {
    const d = build({
      domain: 'example.com',
      hostedZoneId: 'Z0123456789ABC',
      hostedZoneName: 'example.com',
      sesSenderEmail: '',
    }).t;
    const e = envOf(byFamily(d, 'autoapply-prod-api'));
    expect(e.EMAIL__FRONTEND_BASE_URL).toBe('https://app.example.com');
    expect(e.EMAIL__FROM_ADDRESS).toBe('no-reply@example.com');
    expect(e.CORS_ORIGINS).toBe('["https://app.example.com"]');
  });

  it('manual-DNS mode sends from no-reply@<domain>, shows support@<domain>, and pins ses:FromAddress to the same sender', () => {
    const d = build({ domain: 'example.com', dnsMode: 'manual', sesSenderEmail: '' }).t;
    const e = envOf(byFamily(d, 'autoapply-prod-api'));
    expect(e.EMAIL__FROM_ADDRESS).toBe('no-reply@example.com');
    expect(e.SUPPORT_EMAIL).toBe('support@example.com');
    expect(e.EMAIL__FRONTEND_BASE_URL).toBe('https://app.example.com');
    const sesStmt = Object.values(d.findResources('AWS::IAM::Policy'))
      .flatMap((p: any) => p.Properties.PolicyDocument.Statement)
      .find((st: any) => st.Sid === 'SesSend');
    expect(sesStmt.Condition).toEqual({ StringEquals: { 'ses:FromAddress': e.EMAIL__FROM_ADDRESS } });
  });

  it('without a domain SUPPORT_EMAIL and the FromAddress condition use the single verified sender', () => {
    const e = envOf(byFamily(t, 'autoapply-prod-api'));
    expect(e.SUPPORT_EMAIL).toBe('owner@example.invalid');
    expect(e.EMAIL__FROM_ADDRESS).toBe('owner@example.invalid');
  });
});
