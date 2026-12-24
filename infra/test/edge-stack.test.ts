import { App } from 'aws-cdk-lib';
import { Match, Template } from 'aws-cdk-lib/assertions';
import { AppStack } from '../lib/app-stack';
import { BaseStack } from '../lib/base-stack';
import { loadConfig } from '../lib/config';
import { DataStack } from '../lib/data-stack';
import { CLIENT_IP_FUNCTION_CODE, CONTENT_SECURITY_POLICY, EdgeStack, SPA_REWRITE_FUNCTION_CODE } from '../lib/edge-stack';

const baseCtx: Record<string, unknown> = {
  account: '253025918446',
  region: 'us-east-1',
  sesSenderEmail: 'owner@example.invalid',
  azIds: ['use1-az1', 'use1-az2'],
  azNames: ['us-east-1a', 'us-east-1b'],
  imageTag: 'abc123',
};
const customCtx: Record<string, unknown> = {
  domain: 'example.com',
  hostedZoneId: 'Z0123456789ABCDEFGHIJ',
  hostedZoneName: 'example.com',
  alarmEmail: 'ops@example.com',
};

// Managed policy ids (stable AWS constants).
const CACHING_DISABLED = '4135ea2d-6df8-44a3-9df3-4b5a84be39ad';
const ALL_VIEWER_EXCEPT_HOST_HEADER = 'b689b0a8-53d0-40ab-baf2-68738e2966ac';

type Json = Record<string, any>;

function build(extra: Record<string, unknown> = {}): Template {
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
  const edge = new EdgeStack(app, 'Edge', {
    env,
    config,
    vpc: base.vpc,
    alb: appStack.alb,
    albSg: base.albSg,
    migrateSg: base.migrateSg,
    dataKey: base.dataKey,
    alarmTopic: base.alarmTopic,
    cluster: appStack.cluster,
    apiTaskDefinition: appStack.apiTaskDefinition,
    workerTaskDefinition: appStack.workerTaskDefinition,
    migrateTaskDefinition: appStack.migrateTaskDefinition,
    dbBootstrapTaskDefinition: appStack.dbBootstrapTaskDefinition,
  });
  return Template.fromStack(edge);
}

function distribution(t: Template): Json {
  const all = Object.values(t.findResources('AWS::CloudFront::Distribution')) as Json[];
  expect(all).toHaveLength(1);
  return all[0].Properties.DistributionConfig;
}
function behavior(t: Template, path: string): Json {
  const b = (distribution(t).CacheBehaviors as Json[]).find((x) => x.PathPattern === path);
  if (!b) throw new Error(`no behavior ${path}`);
  return b;
}
function functionByName(t: Template, name: string): Json {
  const fn = (Object.entries(t.findResources('AWS::CloudFront::Function')) as [string, Json][]).find(
    ([, r]) => r.Properties.Name === name,
  );
  if (!fn) throw new Error(`no function ${name}`);
  return { logicalId: fn[0], ...fn[1].Properties };
}
function fnArnRef(logicalId: string): Json {
  return { 'Fn::GetAtt': [logicalId, 'FunctionARN'] };
}

describe('EdgeStack (default-domain mode)', () => {
  const t = build();

  test('distribution has a VPC origin to the internal ALB plus the S3 SPA origin with OAC', () => {
    t.resourceCountIs('AWS::CloudFront::VpcOrigin', 1);
    t.hasResourceProperties('AWS::CloudFront::VpcOrigin', {
      VpcOriginEndpointConfig: Match.objectLike({ HTTPPort: 80, OriginProtocolPolicy: 'http-only' }),
    });
    const origins = distribution(t).Origins as Json[];
    expect(origins).toHaveLength(2);
    expect(origins.filter((o) => o.VpcOriginConfig !== undefined)).toHaveLength(1);
    expect(origins.filter((o) => o.S3OriginConfig !== undefined && o.OriginAccessControlId !== undefined)).toHaveLength(1);
    t.resourceCountIs('AWS::CloudFront::OriginAccessControl', 1);
  });

  test.each(['/api/*', '/ws', '/health', '/livez', '/readyz'])('%s is routed to the VPC origin with caching disabled', (path) => {
    const b = behavior(t, path);
    expect(b.CachePolicyId).toBe(CACHING_DISABLED);
    expect(b.OriginRequestPolicyId).toBe(ALL_VIEWER_EXCEPT_HOST_HEADER);
    expect(b.ViewerProtocolPolicy).toBe('redirect-to-https');
    expect(b.AllowedMethods).toEqual(['GET', 'HEAD', 'OPTIONS', 'PUT', 'PATCH', 'POST', 'DELETE']);
    const vpcOriginId = (distribution(t).Origins as Json[]).find((o) => o.VpcOriginConfig !== undefined)?.Id;
    expect(b.TargetOriginId).toBe(vpcOriginId);
  });

  test('no custom origin request policy exists, so /health, /livez and /readyz cannot silently drop viewer headers', () => {
    t.resourceCountIs('AWS::CloudFront::OriginRequestPolicy', 0);
    for (const path of ['/health', '/livez', '/readyz']) {
      expect(behavior(t, path).OriginRequestPolicyId).toBe(ALL_VIEWER_EXCEPT_HOST_HEADER);
    }
  });

  test('the client-IP function is on /api/* and /ws only; /health, /livez and /readyz are function-free', () => {
    const fn = functionByName(t, 'autoapply-prod-client-ip');
    for (const path of ['/api/*', '/ws']) {
      expect(behavior(t, path).FunctionAssociations).toEqual([
        { EventType: 'viewer-request', FunctionARN: fnArnRef(fn.logicalId) },
      ]);
    }
    for (const path of ['/health', '/livez', '/readyz']) {
      expect(behavior(t, path).FunctionAssociations).toBeUndefined();
    }
    expect(fn.FunctionCode).toBe(CLIENT_IP_FUNCTION_CODE);
    expect(fn.FunctionCode).toContain("'x-autoapply-client-ip'");
    expect(fn.FunctionCode).toContain('event.viewer.ip');
    expect(fn.FunctionCode).toContain("'x-autoapply-proto'");
    // CloudFront edge functions fail validation (502) when they add any of these headers.
    const disallowed = ['x-forwarded-proto', 'x-real-ip', 'host', 'via', 'connection', 'upgrade', 'x-forwarded-for', 'content-length', 'transfer-encoding', 'expect', 'te', 'trailer', 'proxy-authorization', 'proxy-authenticate', 'keep-alive', 'x-amz-cf-id', 'x-edge-', 'x-cache'];
    const written = [...String(fn.FunctionCode).matchAll(/request\.headers\['([^']+)'\]\s*=/g)].map((m) => m[1].toLowerCase());
    expect(written.length).toBeGreaterThan(0);
    for (const h of written) expect(disallowed.some((d) => h === d || (d.endsWith('-') && h.startsWith(d)))).toBe(false);
    expect(fn.FunctionConfig.Runtime).toBe('cloudfront-js-2.0');
  });

  test('the default behavior serves the SPA from S3 with the rewrite function and no custom error responses', () => {
    const d = distribution(t);
    const fn = functionByName(t, 'autoapply-prod-spa-rewrite');
    expect(d.DefaultCacheBehavior.FunctionAssociations).toEqual([
      { EventType: 'viewer-request', FunctionARN: fnArnRef(fn.logicalId) },
    ]);
    expect(fn.FunctionCode).toBe(SPA_REWRITE_FUNCTION_CODE);
    expect(d.DefaultCacheBehavior.AllowedMethods).toEqual(['GET', 'HEAD']);
    expect(d.CustomErrorResponses).toBeUndefined();
    expect(d.PriceClass).toBe('PriceClass_100');
    expect(d.HttpVersion).toBe('http2and3');
  });

  test('the response headers policy carries the plan CSP, HSTS, nosniff, referrer policy and frame-ancestors none', () => {
    expect(CONTENT_SECURITY_POLICY).toBe(
      "default-src 'self'; script-src 'self' https://challenges.cloudflare.com; frame-src https://challenges.cloudflare.com; img-src 'self' data: blob:; font-src 'self'; connect-src 'self' https://challenges.cloudflare.com; frame-ancestors 'none'; object-src 'none'; base-uri 'self'; form-action 'self'",
    );
    t.hasResourceProperties('AWS::CloudFront::ResponseHeadersPolicy', {
      ResponseHeadersPolicyConfig: Match.objectLike({
        SecurityHeadersConfig: {
          ContentSecurityPolicy: { ContentSecurityPolicy: CONTENT_SECURITY_POLICY, Override: true },
          StrictTransportSecurity: Match.objectLike({ AccessControlMaxAgeSec: 63072000, IncludeSubdomains: true, Override: true }),
          ContentTypeOptions: { Override: true },
          ReferrerPolicy: { ReferrerPolicy: 'strict-origin-when-cross-origin', Override: true },
          FrameOptions: { FrameOption: 'DENY', Override: true },
        },
      }),
    });
    expect(CONTENT_SECURITY_POLICY).toContain("frame-ancestors 'none'");
  });

  test('WAF is CLOUDFRONT scope, attached, with rate rules blocking and managed groups in count mode', () => {
    t.hasResourceProperties('AWS::WAFv2::WebACL', { Scope: 'CLOUDFRONT', DefaultAction: { Allow: {} } });
    const acl = Object.values(t.findResources('AWS::WAFv2::WebACL'))[0] as Json;
    const rules = acl.Properties.Rules as Json[];
    const byName = Object.fromEntries(rules.map((r) => [r.Name, r]));
    expect(Object.keys(byName).sort()).toEqual([
      'AWSManagedRulesAmazonIpReputationList',
      'AWSManagedRulesKnownBadInputsRuleSet',
      'RateAll',
      'RateAuth',
    ]);
    for (const name of ['AWSManagedRulesAmazonIpReputationList', 'AWSManagedRulesKnownBadInputsRuleSet']) {
      expect(byName[name].OverrideAction).toEqual({ Count: {} });
    }
    expect(byName.RateAll.Action).toEqual({ Block: {} });
    expect(byName.RateAll.Statement.RateBasedStatement).toMatchObject({ Limit: 1000, EvaluationWindowSec: 300, AggregateKeyType: 'IP' });
    expect(byName.RateAuth.Action).toEqual({ Block: {} });
    const rateAuth = byName.RateAuth.Statement.RateBasedStatement;
    expect(rateAuth).toMatchObject({ Limit: 100, EvaluationWindowSec: 300, AggregateKeyType: 'IP' });
    const paths = (rateAuth.ScopeDownStatement.OrStatement.Statements as Json[]).map((s) => s.ByteMatchStatement.SearchString);
    // Must match the real routes in backend/app/api/v1/auth.py (forgot-password sends SES mail).
    expect(paths).toEqual(['/api/v1/auth/login', '/api/v1/auth/register', '/api/v1/auth/forgot-password', '/api/v1/auth/reset-password', '/api/v1/auth/verify-email', '/api/v1/auth/resend-verification']);
    expect(distribution(t).WebACLId).toEqual({ 'Fn::GetAtt': [Object.keys(t.findResources('AWS::WAFv2::WebACL'))[0], 'Arn'] });
  });

  test('WAF logging redacts the query string and keeps only BLOCK and COUNT', () => {
    t.hasResourceProperties('AWS::WAFv2::LoggingConfiguration', {
      RedactedFields: Match.arrayWith([{ QueryString: {} }]),
      LoggingFilter: {
        DefaultBehavior: 'DROP',
        Filters: [
          {
            Behavior: 'KEEP',
            Requirement: 'MEETS_ANY',
            Conditions: [{ ActionCondition: { Action: 'BLOCK' } }, { ActionCondition: { Action: 'COUNT' } }],
          },
        ],
      },
    });
    t.hasResourceProperties('AWS::Logs::LogGroup', {
      LogGroupName: 'aws-waf-logs-autoapply-prod',
      RetentionInDays: 14,
      KmsKeyId: Match.anyValue(),
    });
  });

  test('the SPA bucket is private, TLS-only and reachable only by CloudFront through OAC', () => {
    t.hasResourceProperties('AWS::S3::Bucket', {
      BucketName: 'autoapply-prod-spa-253025918446',
      PublicAccessBlockConfiguration: {
        BlockPublicAcls: true,
        BlockPublicPolicy: true,
        IgnorePublicAcls: true,
        RestrictPublicBuckets: true,
      },
    });
    t.hasResourceProperties('AWS::S3::BucketPolicy', {
      PolicyDocument: {
        Statement: Match.arrayWith([
          Match.objectLike({
            Principal: { Service: 'cloudfront.amazonaws.com' },
            Action: 's3:GetObject',
            Condition: { StringEquals: { 'AWS:SourceArn': Match.anyValue() } },
          }),
        ]),
      },
    });
  });

  test('no custom-domain resources: no ACM, no hosted-zone records, a single verified email identity', () => {
    t.resourceCountIs('AWS::CertificateManager::Certificate', 0);
    t.resourceCountIs('AWS::Route53::RecordSet', 0);
    expect(distribution(t).Aliases).toBeUndefined();
    t.hasResourceProperties('AWS::SES::EmailIdentity', { EmailIdentity: 'owner@example.invalid' });
    t.hasResourceProperties('AWS::SES::ConfigurationSet', {
      Name: 'autoapply-prod',
      DeliveryOptions: { TlsPolicy: 'REQUIRE' },
    });
    t.hasResourceProperties('AWS::SES::ConfigurationSetEventDestination', {
      EventDestination: Match.objectLike({ MatchingEventTypes: ['bounce', 'complaint'], Enabled: true }),
    });
  });

  test('the Route 53 health check hits /livez over HTTPS and its alarm notifies SNS', () => {
    t.hasResourceProperties('AWS::Route53::HealthCheck', {
      HealthCheckConfig: Match.objectLike({ Type: 'HTTPS', ResourcePath: '/livez', Port: 443, RequestInterval: 30, EnableSNI: true }),
    });
    t.hasResourceProperties('AWS::CloudWatch::Alarm', {
      Namespace: 'AWS/Route53',
      MetricName: 'HealthCheckStatus',
      AlarmActions: Match.anyValue(),
    });
  });

  test('outputs expose what deploy.sh needs', () => {
    const outs = Object.keys(t.toJSON().Outputs as Json);
    for (const o of [
      'DistributionDomain',
      'DistributionId',
      'SpaBucketName',
      'ClusterName',
      'MigrateTaskFamily',
      'DbBootstrapTaskFamily',
      'RunTaskSubnetIds',
      'MigrateSecurityGroupId',
      'AlbSecurityGroupId',
    ]) {
      expect(outs).toContain(o);
    }
    const family = (id: string): unknown => (t.toJSON().Outputs as Json)[id].Value;
    expect(family('MigrateTaskFamily')).toBe('autoapply-prod-migrate');
    expect(family('DbBootstrapTaskFamily')).toBe('autoapply-prod-dbbootstrap');
  });

  test('no ALB ingress rule unless the VPC origin service SG is configured', () => {
    t.resourceCountIs('AWS::EC2::SecurityGroupIngress', 0);
    const withSg = build({ vpcOriginServiceSgId: 'sg-0123456789abcdef0' });
    withSg.hasResourceProperties('AWS::EC2::SecurityGroupIngress', {
      IpProtocol: 'tcp',
      FromPort: 80,
      ToPort: 80,
      SourceSecurityGroupId: 'sg-0123456789abcdef0',
    });
  });
});

describe('EdgeStack (custom-domain mode)', () => {
  const t = build(customCtx);

  test('ACM certificate, aliases, TLS 1.2 minimum and Route 53 A and AAAA alias records', () => {
    t.hasResourceProperties('AWS::CertificateManager::Certificate', {
      DomainName: 'app.example.com',
      ValidationMethod: 'DNS',
    });
    const d = distribution(t);
    expect(d.Aliases).toEqual(['app.example.com']);
    expect(d.ViewerCertificate).toMatchObject({ MinimumProtocolVersion: 'TLSv1.2_2021', SslSupportMethod: 'sni-only' });
    t.hasResourceProperties('AWS::Route53::RecordSet', { Name: 'app.example.com.', Type: 'A', HostedZoneId: 'Z0123456789ABCDEFGHIJ' });
    t.hasResourceProperties('AWS::Route53::RecordSet', { Name: 'app.example.com.', Type: 'AAAA' });
  });

  test('SES domain identity with Easy DKIM, MAIL FROM, SPF and DMARC records', () => {
    t.hasResourceProperties('AWS::SES::EmailIdentity', {
      EmailIdentity: 'example.com',
      DkimAttributes: { SigningEnabled: true },
      MailFromAttributes: { MailFromDomain: 'mail.example.com', BehaviorOnMxFailure: 'USE_DEFAULT_VALUE' },
    });
    const recs = Object.values(t.findResources('AWS::Route53::RecordSet')).map((r) => (r as Json).Properties);
    expect(recs.filter((r) => r.Type === 'CNAME')).toHaveLength(3);
    expect(recs.find((r) => r.Type === 'MX')).toMatchObject({ Name: 'mail.example.com.' });
    const txt = recs.filter((r) => r.Type === 'TXT');
    expect(txt.some((r) => r.Name === '_dmarc.example.com.' && JSON.stringify(r.ResourceRecords).includes('p=quarantine'))).toBe(true);
    expect(txt.some((r) => r.Name === 'mail.example.com.' && JSON.stringify(r.ResourceRecords).includes('include:amazonses.com'))).toBe(true);
  });

  test('the health check targets the custom host on /livez', () => {
    t.hasResourceProperties('AWS::Route53::HealthCheck', {
      HealthCheckConfig: Match.objectLike({ FullyQualifiedDomainName: 'app.example.com', ResourcePath: '/livez' }),
    });
  });

  test('AppUrl output is the custom host', () => {
    expect((t.toJSON().Outputs as Json).AppUrl.Value).toBe('https://app.example.com');
  });
});

describe('EdgeStack (manual-DNS mode, e.g. Namecheap)', () => {
  const t = build({ domain: 'example.com', dnsMode: 'manual', alarmEmail: 'ops@example.com' });

  test('no hosted zone and no Route 53 records of any kind', () => {
    t.resourceCountIs('AWS::Route53::RecordSet', 0);
    t.resourceCountIs('AWS::Route53::HostedZone', 0);
    expect(JSON.stringify(t.toJSON())).not.toContain('HostedZoneId');
  });

  test('ACM certificate for the app host uses DNS validation without a zone, so no validation records are written', () => {
    t.hasResourceProperties('AWS::CertificateManager::Certificate', {
      DomainName: 'app.example.com',
      ValidationMethod: 'DNS',
    });
    const cert = Object.values(t.findResources('AWS::CertificateManager::Certificate'))[0] as Json;
    expect(cert.Properties.DomainValidationOptions).toBeUndefined();
  });

  test('CloudFront gets the alias and certificate exactly as in Route 53 mode', () => {
    const d = distribution(t);
    expect(d.Aliases).toEqual(['app.example.com']);
    expect(d.ViewerCertificate).toMatchObject({ MinimumProtocolVersion: 'TLSv1.2_2021', SslSupportMethod: 'sni-only' });
    expect((t.toJSON().Outputs as Json).AppUrl.Value).toBe('https://app.example.com');
  });

  test('SES domain identity with Easy DKIM 2048 and custom MAIL FROM', () => {
    t.hasResourceProperties('AWS::SES::EmailIdentity', {
      EmailIdentity: 'example.com',
      DkimAttributes: { SigningEnabled: true },
      DkimSigningAttributes: Match.objectLike({ NextSigningKeyLength: 'RSA_2048_BIT' }),
      MailFromAttributes: { MailFromDomain: 'mail.example.com', BehaviorOnMxFailure: 'USE_DEFAULT_VALUE' },
    });
  });

  test('outputs name the certificate, the DNS mode and the SES identity for dns-records.sh', () => {
    const outs = t.toJSON().Outputs as Json;
    expect(Object.keys(outs)).toEqual(expect.arrayContaining(['CertificateArn', 'DnsMode', 'DnsAppHost', 'SesIdentity', 'DistributionDomain']));
    expect(outs.DnsMode.Value).toBe('manual');
    expect(outs.DnsAppHost.Value).toBe('app.example.com');
    expect(outs.SesIdentity.Value).toBe('example.com');
  });

  test('the uptime check does not depend on DNS that the owner adds by hand', () => {
    const hc = Object.values(t.findResources('AWS::Route53::HealthCheck'))[0] as Json;
    expect(hc.Properties.HealthCheckConfig.FullyQualifiedDomainName).not.toBe('app.example.com');
  });
});

describe('EdgeStack Route 53 mode keeps working', () => {
  test('route53 mode still writes the zone records', () => {
    const t = build(customCtx);
    expect(Object.keys(t.findResources('AWS::Route53::RecordSet')).length).toBeGreaterThan(0);
    expect((t.toJSON().Outputs as Json).DnsMode.Value).toBe('route53');
  });
});
