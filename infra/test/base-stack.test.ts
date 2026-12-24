import { App } from 'aws-cdk-lib';
import { Match, Template } from 'aws-cdk-lib/assertions';
import { BaseStack } from '../lib/base-stack';
import { loadConfig } from '../lib/config';

const baseCtx: Record<string, unknown> = {
  account: '253025918446',
  region: 'us-east-1',
  sesSenderEmail: 'owner@example.invalid',
  azIds: ['use1-az1', 'use1-az2'],
  azNames: ['us-east-1a', 'us-east-1b'],
};

function build(extra: Record<string, unknown> = {}): { stack: BaseStack; t: Template } {
  const ctx = { ...baseCtx, ...extra };
  const stack = new BaseStack(new App(), 'T', {
    config: loadConfig((k) => ctx[k]),
    env: { account: '253025918446', region: 'us-east-1' },
  });
  return { stack, t: Template.fromStack(stack) };
}

type Res = { Properties: Record<string, any>; DeletionPolicy?: string };
const byName = (t: Template, name: string): Res | undefined =>
  Object.values(t.findResources('AWS::SecretsManager::Secret')).find((s) => s.Properties.Name === name) as Res | undefined;

describe('BaseStack', () => {
  const { stack, t } = build();

  it('creates two rotating CMKs with the expected aliases', () => {
    t.resourceCountIs('AWS::KMS::Key', 2);
    t.allResourcesProperties('AWS::KMS::Key', Match.objectLike({ EnableKeyRotation: true }));
    t.hasResourceProperties('AWS::KMS::Alias', { AliasName: 'alias/autoapply-prod-data' });
    t.hasResourceProperties('AWS::KMS::Alias', { AliasName: 'alias/autoapply-prod-secrets' });
  });

  it('builds a 2-AZ VPC with 2 public + 2 isolated subnets, no NAT, S3 gateway endpoint', () => {
    t.hasResourceProperties('AWS::EC2::VPC', { CidrBlock: '10.40.0.0/16' });
    t.resourceCountIs('AWS::EC2::Subnet', 4);
    t.resourceCountIs('AWS::EC2::NatGateway', 0);
    t.hasResourceProperties('AWS::EC2::VPCEndpoint', { VpcEndpointType: 'Gateway' });
    const subnets = Object.values(t.findResources('AWS::EC2::Subnet'));
    const ids = subnets.map((r) => r.Properties.AvailabilityZoneId);
    expect(new Set(ids)).toEqual(new Set(['use1-az1', 'use1-az2']));
    expect(ids).not.toContain('use1-az3');
    // Pinned by id only: a name could resolve to use1-az3 in the target account.
    for (const r of subnets) expect(r.Properties.AvailabilityZone).toBeUndefined();
    expect(stack.vpc.availabilityZones).toHaveLength(2);
  });

  it('has no 0.0.0.0/0 ingress anywhere', () => {
    for (const r of Object.values(t.findResources('AWS::EC2::SecurityGroup'))) {
      for (const rule of (r.Properties.SecurityGroupIngress ?? []) as Record<string, unknown>[]) {
        expect(rule.CidrIp).not.toBe('0.0.0.0/0');
        expect(rule.CidrIpv6).not.toBe('::/0');
      }
    }
    for (const r of Object.values(t.findResources('AWS::EC2::SecurityGroupIngress'))) {
      expect(r.Properties.CidrIp).toBeUndefined();
      expect(r.Properties.SourceSecurityGroupId).toBeDefined();
    }
  });

  it('wires the SG graph: db from api/worker/migrate, redis from api/worker, ALB to api', () => {
    const ingress = Object.values(t.findResources('AWS::EC2::SecurityGroupIngress')).map((r) => r.Properties);
    const port = (p: number) => ingress.filter((i) => i.FromPort === p);
    expect(port(5432)).toHaveLength(3);
    expect(port(6379)).toHaveLength(2);
    expect(port(8000)).toHaveLength(1);
    expect(ingress).toHaveLength(6);
  });

  it('creates the ECR repo with AES256, scan on push, keep last 20', () => {
    t.hasResourceProperties('AWS::ECR::Repository', {
      RepositoryName: 'autoapply',
      EncryptionConfiguration: Match.absent(), // AES256 is the CloudFormation default; a KMS config would appear here
      ImageScanningConfiguration: { ScanOnPush: true },
      LifecyclePolicy: { LifecyclePolicyText: Match.stringLikeRegexp('"countNumber":20') },
    });
  });

  it('creates the files bucket with SSE-KMS (data key), bucket key, BPA, versioning, RETAIN, TLS only', () => {
    const buckets = t.findResources('AWS::S3::Bucket', {
      Properties: { BucketName: Match.stringLikeRegexp('files') },
    });
    const [[logicalId, bucket]] = Object.entries(buckets) as [string, Res][];
    expect(bucket.DeletionPolicy).toBe('RetainExceptOnCreate');
    expect(bucket.Properties.VersioningConfiguration).toEqual({ Status: 'Enabled' });
    expect(bucket.Properties.PublicAccessBlockConfiguration).toEqual({
      BlockPublicAcls: true,
      BlockPublicPolicy: true,
      IgnorePublicAcls: true,
      RestrictPublicBuckets: true,
    });
    const enc = bucket.Properties.BucketEncryption.ServerSideEncryptionConfiguration[0];
    expect(enc.BucketKeyEnabled).toBe(true);
    expect(enc.ServerSideEncryptionByDefault.SSEAlgorithm).toBe('aws:kms');
    expect(JSON.stringify(enc.ServerSideEncryptionByDefault.KMSMasterKeyID)).toContain('DataKey');
    t.hasResourceProperties('AWS::S3::BucketPolicy', {
      Bucket: { Ref: logicalId },
      PolicyDocument: {
        Statement: Match.arrayWith([
          Match.objectLike({ Effect: 'Deny', Condition: { Bool: { 'aws:SecureTransport': 'false' } } }),
        ]),
      },
    });
  });

  it('creates a multi-region trail with log file validation on its own bucket', () => {
    t.hasResourceProperties('AWS::CloudTrail::Trail', {
      IsMultiRegionTrail: true,
      EnableLogFileValidation: true,
      IsLogging: true,
    });
    t.hasResourceProperties('AWS::S3::Bucket', { BucketName: Match.stringLikeRegexp('trail') });
  });

  it('creates the alarm topic encrypted, with no email subscription by default', () => {
    t.hasResourceProperties('AWS::SNS::Topic', { TopicName: 'autoapply-prod-alarms', KmsMasterKeyId: Match.anyValue() });
    t.resourceCountIs('AWS::SNS::Subscription', 0);
  });

  it('subscribes alarmEmail when set', () => {
    const { t: t2 } = build({ alarmEmail: 'ops@example.com' });
    t2.hasResourceProperties('AWS::SNS::Subscription', { Protocol: 'email', Endpoint: 'ops@example.com' });
  });

  it('creates a monthly budget with SNS notifications and an anomaly monitor/subscription', () => {
    t.hasResourceProperties('AWS::Budgets::Budget', {
      Budget: Match.objectLike({ BudgetType: 'COST', TimeUnit: 'MONTHLY', BudgetLimit: { Amount: 150, Unit: 'USD' } }),
    });
    t.hasResourceProperties('AWS::CE::AnomalyMonitor', { MonitorType: 'DIMENSIONAL', MonitorDimension: 'SERVICE' });
    t.hasResourceProperties('AWS::CE::AnomalySubscription', { Frequency: 'IMMEDIATE' });
  });

  it('GetSecretValue alert rule uses ENABLED_WITH_ALL_CLOUDTRAIL_MANAGEMENT_EVENTS and anything-but prefixes', () => {
    t.hasResourceProperties('AWS::Events::Rule', {
      Name: 'autoapply-prod-unexpected-getsecretvalue',
      State: 'ENABLED_WITH_ALL_CLOUDTRAIL_MANAGEMENT_EVENTS',
      EventPattern: Match.objectLike({ detail: Match.objectLike({ eventName: ['GetSecretValue'] }) }),
      Targets: Match.arrayWith([Match.objectLike({ Arn: Match.anyValue() })]),
    });
    const rule = Object.values(t.findResources('AWS::Events::Rule')).find(
      (r) => r.Properties.Name === 'autoapply-prod-unexpected-getsecretvalue',
    );
    const pattern = JSON.stringify(rule?.Properties.EventPattern);
    expect(pattern).toContain('anything-but');
    expect(pattern).toContain('role/autoapply-prod-');
    expect(pattern).toContain('role/cdk-hnb659fds-');
    // IAM users and root have no session issuer: they need their own branch.
    expect(pattern).toContain('$or');
    expect(pattern).toContain('IAMUser');
    expect(pattern).toContain('Root');
  });

  it('puts every secret on the secrets CMK, with the expected names', () => {
    const secrets = Object.values(t.findResources('AWS::SecretsManager::Secret'));
    const names = secrets.map((s) => s.Properties.Name as string).sort();
    expect(names).toEqual(
      [
        'autoapply/prod/app',
        'autoapply/prod/captcha',
        'autoapply/prod/db-app',
        'autoapply/prod/exa',
        'autoapply/prod/fernet',
        'autoapply/prod/gen/auth-secret-key',
        'autoapply/prod/gen/metrics-token',
        'autoapply/prod/redis-auth',
      ].sort(),
    );
    for (const s of secrets) {
      expect(JSON.stringify(s.Properties.KmsKeyId)).toContain('SecretsKey');
    }
  });

  it('always exports the captcha secret ARN so toggling CAPTCHA never deletes an in-use export', () => {
    const outs = (t.toJSON() as { Outputs?: Record<string, { Export?: { Name: string } }> }).Outputs ?? {};
    expect(Object.values(outs).map((o) => o.Export?.Name ?? '')).toEqual(
      expect.arrayContaining([expect.stringMatching(/:ExportsOutputRefCaptchaSecret079959CE0BA9E728$/)]),
    );
  });

  it('captcha secret is a REPLACE_ME placeholder holding CAPTCHA__SECRET_KEY on the secrets CMK', () => {
    const s = byName(t, 'autoapply/prod/captcha');
    const body = JSON.stringify(s?.Properties.SecretString);
    expect(body).toContain('CAPTCHA__SECRET_KEY');
    expect(body).toContain('REPLACE_ME');
    expect(JSON.stringify(s?.Properties.KmsKeyId)).toContain('SecretsKey');
  });

  it('generates alphanumeric redis-auth and db-app values with the JSON keys the app expects', () => {
    t.hasResourceProperties('AWS::SecretsManager::Secret', {
      Name: 'autoapply/prod/redis-auth',
      GenerateSecretString: Match.objectLike({ GenerateStringKey: 'REDIS__AUTH_TOKEN', ExcludePunctuation: true }),
    });
    t.hasResourceProperties('AWS::SecretsManager::Secret', {
      Name: 'autoapply/prod/db-app',
      GenerateSecretString: Match.objectLike({ GenerateStringKey: 'DB__PASSWORD', ExcludePunctuation: true }),
    });
  });

  it('app secret holds AUTH__SECRET_KEY and METRICS_TOKEN via dynamic references (no plaintext)', () => {
    const body = JSON.stringify(byName(t, 'autoapply/prod/app')?.Properties.SecretString);
    expect(body).toContain('AUTH__SECRET_KEY');
    expect(body).toContain('METRICS_TOKEN');
    expect(body).toContain('resolve:secretsmanager');
  });

  it('fernet defaults to an empty key (a non-empty placeholder would crash the app legacy decryptor) and exa is a placeholder', () => {
    const fernet = JSON.stringify(byName(t, 'autoapply/prod/fernet')?.Properties.SecretString);
    expect(fernet).toContain('SECRETS__APP_KEYS');
    expect(fernet).not.toContain('REPLACE_ME');
    expect(JSON.parse(JSON.parse(fernet))).toEqual({ SECRETS__APP_KEYS: '' });
    expect(JSON.stringify(byName(t, 'autoapply/prod/exa')?.Properties.SecretString)).toContain('EXA_API_KEY');
  });

  it('keeps data resources on RETAIN', () => {
    // RetainExceptOnCreate: a failed FIRST create cleans itself up (no orphaned fixed-name resources); updates and
    // stack deletes still retain.
    for (const type of ['AWS::KMS::Key', 'AWS::S3::Bucket', 'AWS::SecretsManager::Secret', 'AWS::ECR::Repository']) {
      for (const r of Object.values(t.findResources(type))) {
        expect((r as Res).DeletionPolicy).toBe('RetainExceptOnCreate');
        expect((r as Res & { UpdateReplacePolicy?: string }).UpdateReplacePolicy).toBe('Retain');
      }
    }
  });

  it('creates the AWS services anomaly monitor by default and reuses anomalyMonitorArn when set', () => {
    t.resourceCountIs('AWS::CE::AnomalyMonitor', 1);
    const arn = 'arn:aws:ce::253025918446:anomalymonitor/abcd1234-ab12-cd34-ef56-0123456789ab';
    const { t: t2 } = build({ anomalyMonitorArn: arn });
    t2.resourceCountIs('AWS::CE::AnomalyMonitor', 0);
    t2.hasResourceProperties('AWS::CE::AnomalySubscription', { MonitorArnList: [arn] });
  });
});
