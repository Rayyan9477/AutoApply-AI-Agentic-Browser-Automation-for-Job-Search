import { CfnOutput, Duration, RemovalPolicy, Stack, StackProps, Validations } from 'aws-cdk-lib';
import * as acm from 'aws-cdk-lib/aws-certificatemanager';
import * as cloudfront from 'aws-cdk-lib/aws-cloudfront';
import * as origins from 'aws-cdk-lib/aws-cloudfront-origins';
import * as cloudwatch from 'aws-cdk-lib/aws-cloudwatch';
import * as cwActions from 'aws-cdk-lib/aws-cloudwatch-actions';
import * as ec2 from 'aws-cdk-lib/aws-ec2';
import * as ecs from 'aws-cdk-lib/aws-ecs';
import * as elbv2 from 'aws-cdk-lib/aws-elasticloadbalancingv2';
import * as kms from 'aws-cdk-lib/aws-kms';
import * as route53 from 'aws-cdk-lib/aws-route53';
import * as targets from 'aws-cdk-lib/aws-route53-targets';
import * as s3 from 'aws-cdk-lib/aws-s3';
import * as sns from 'aws-cdk-lib/aws-sns';
import { Construct } from 'constructs';
import { AppConfig, NAME_PREFIX } from './config';
import { createEdgeSes, EdgeSes } from './edge-ses';
import { createEdgeWaf, EdgeWaf } from './edge-waf';

export interface EdgeStackProps extends StackProps {
  readonly config: AppConfig;
  readonly vpc: ec2.IVpc;
  readonly alb: elbv2.IApplicationLoadBalancer;
  readonly albSg: ec2.ISecurityGroup;
  readonly migrateSg: ec2.ISecurityGroup;
  readonly dataKey: kms.IKey;
  readonly alarmTopic: sns.ITopic;
  readonly cluster: ecs.ICluster;
  readonly apiTaskDefinition: ecs.TaskDefinition;
  readonly workerTaskDefinition: ecs.TaskDefinition;
  readonly migrateTaskDefinition: ecs.TaskDefinition;
  readonly dbBootstrapTaskDefinition: ecs.TaskDefinition;
}

/** The Content-Security-Policy from the plan (fonts are self-hosted, so no third-party sources). */
export const CONTENT_SECURITY_POLICY =
  "default-src 'self'; script-src 'self' https://challenges.cloudflare.com; frame-src https://challenges.cloudflare.com; img-src 'self' data: blob:; font-src 'self'; connect-src 'self' https://challenges.cloudflare.com; frame-ancestors 'none'; object-src 'none'; base-uri 'self'; form-action 'self'";

/** API-style paths routed to the VPC origin with caching off. The first two also get the client-IP function. */
export const API_BEHAVIOR_PATHS: readonly string[] = ['/api/*', '/ws'];
export const PLAIN_ORIGIN_PATHS: readonly string[] = ['/health', '/livez', '/readyz'];

/**
 * Overwrites any viewer-supplied values: the app trusts these headers only from VPC-CIDR peers (the ALB),
 * and CloudFront is the only thing that can reach the ALB.
 */
export const CLIENT_IP_FUNCTION_CODE = `function handler(event) {
  var request = event.request;
  request.headers['x-autoapply-client-ip'] = { value: event.viewer.ip };
  request.headers['x-autoapply-proto'] = { value: 'https' };
  return request;
}`;

/** Rewrites extensionless paths (SPA routes) to /index.html. API paths never reach this behavior. */
export const SPA_REWRITE_FUNCTION_CODE = `function handler(event) {
  var request = event.request;
  if (!/\\.[A-Za-z0-9]+$/.test(request.uri)) {
    request.uri = '/index.html';
  }
  return request;
}`;

/**
 * AutoApply-Prod-Edge: SPA bucket (OAC), CloudFront with a VPC origin to the internal ALB, WAF (CLOUDFRONT scope),
 * Route 53 records and ACM (custom-domain mode; with dnsMode=manual only the certificate, no records), SES identity and configuration set, and the outputs deploy.sh needs.
 * Everything lives in us-east-1, which CloudFront certificates and WAF CLOUDFRONT scope require.
 */
export class EdgeStack extends Stack {
  public readonly spaBucket: s3.Bucket;
  public readonly distribution: cloudfront.Distribution;
  public readonly vpcOrigin: origins.VpcOrigin;
  public readonly waf: EdgeWaf;
  public readonly ses: EdgeSes;
  public readonly responseHeadersPolicy: cloudfront.ResponseHeadersPolicy;
  public readonly healthCheck: route53.CfnHealthCheck;
  private readonly config: AppConfig;

  constructor(scope: Construct, id: string, props: EdgeStackProps) {
    super(scope, id, props);
    this.config = props.config;
    const { config } = props;

    const hostedZone = config.dnsMode === 'route53'
      ? route53.HostedZone.fromHostedZoneAttributes(this, 'Zone', {
          hostedZoneId: config.hostedZoneId,
          zoneName: config.hostedZoneName,
        })
      : undefined;
    // route53: ACM writes the validation record into the zone. manual: DNS validation without a zone; CloudFormation
    // waits until the owner adds the validation CNAME (scripts/dns-records.sh prints it) at the external DNS provider.
    // The stack is in us-east-1 (config enforces it), where CloudFront requires its certificates.
    const certificate =
      config.customDomain && config.appHost !== undefined
        ? new acm.Certificate(this, 'Certificate', {
            domainName: config.appHost,
            validation: acm.CertificateValidation.fromDns(hostedZone),
          })
        : undefined;

    // ---- SPA bucket (private, OAC) ----
    this.spaBucket = new s3.Bucket(this, 'SpaBucket', {
      bucketName: `${NAME_PREFIX}-spa-${config.account}`,
      encryption: s3.BucketEncryption.S3_MANAGED, // OAC reads SSE-S3 objects without extra key policy
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
      enforceSSL: true,
      versioned: true,
      removalPolicy: RemovalPolicy.RETAIN_ON_UPDATE_OR_DELETE,
      lifecycleRules: [{ noncurrentVersionExpiration: Duration.days(30), abortIncompleteMultipartUploadAfter: Duration.days(7) }],
    });

    // ---- WAF (managed groups in Count, rate rules block) ----
    this.waf = createEdgeWaf(this, config.region, config.account, props.dataKey);

    // ---- Functions ----
    const clientIpFunction = new cloudfront.Function(this, 'ClientIpFunction', {
      functionName: `${NAME_PREFIX}-client-ip`,
      comment: 'Sets x-autoapply-client-ip and x-forwarded-proto for the API and WebSocket behaviors',
      code: cloudfront.FunctionCode.fromInline(CLIENT_IP_FUNCTION_CODE),
      runtime: cloudfront.FunctionRuntime.JS_2_0,
    });
    const spaRewriteFunction = new cloudfront.Function(this, 'SpaRewriteFunction', {
      functionName: `${NAME_PREFIX}-spa-rewrite`,
      comment: 'Rewrites extensionless SPA routes to /index.html',
      code: cloudfront.FunctionCode.fromInline(SPA_REWRITE_FUNCTION_CODE),
      runtime: cloudfront.FunctionRuntime.JS_2_0,
    });

    // ---- Response headers ----
    this.responseHeadersPolicy = new cloudfront.ResponseHeadersPolicy(this, 'SecurityHeaders', {
      responseHeadersPolicyName: `${NAME_PREFIX}-security-headers`,
      comment: 'CSP, HSTS, nosniff, referrer policy, frame-ancestors none',
      securityHeadersBehavior: {
        contentSecurityPolicy: { contentSecurityPolicy: CONTENT_SECURITY_POLICY, override: true },
        strictTransportSecurity: { accessControlMaxAge: Duration.days(730), includeSubdomains: true, override: true },
        contentTypeOptions: { override: true },
        referrerPolicy: { referrerPolicy: cloudfront.HeadersReferrerPolicy.STRICT_ORIGIN_WHEN_CROSS_ORIGIN, override: true },
        frameOptions: { frameOption: cloudfront.HeadersFrameOption.DENY, override: true },
      },
      customHeadersBehavior: {
        customHeaders: [
          { header: 'Permissions-Policy', value: 'camera=(), microphone=(), geolocation=(), payment=()', override: true },
        ],
      },
    });

    // ---- Origins ----
    // Internal ALB reached through a CloudFront VPC origin (plain HTTP inside the VPC, port 80).
    this.vpcOrigin = origins.VpcOrigin.withApplicationLoadBalancer(props.alb, {
      vpcOriginName: `${NAME_PREFIX}-alb`,
      protocolPolicy: cloudfront.OriginProtocolPolicy.HTTP_ONLY,
      httpPort: 80,
      readTimeout: Duration.seconds(60),
      keepaliveTimeout: Duration.seconds(60),
    });
    const spaOrigin = origins.S3BucketOrigin.withOriginAccessControl(this.spaBucket);

    // CachingDisabled + AllViewerExceptHostHeader: every viewer header (including the Upgrade / Sec-WebSocket-* set),
    // cookie and query string reaches the ALB; the Host header is replaced by the origin domain, which the
    // VPC origin needs because it addresses the ALB by its own DNS name.
    const apiBehavior = (fn?: cloudfront.Function): cloudfront.BehaviorOptions => ({
      origin: this.vpcOrigin,
      allowedMethods: cloudfront.AllowedMethods.ALLOW_ALL, // WebSocket upgrade needs GET with Upgrade; the API uses all verbs
      cachePolicy: cloudfront.CachePolicy.CACHING_DISABLED,
      originRequestPolicy: cloudfront.OriginRequestPolicy.ALL_VIEWER_EXCEPT_HOST_HEADER,
      viewerProtocolPolicy: cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
      responseHeadersPolicy: this.responseHeadersPolicy,
      compress: false,
      functionAssociations:
        fn === undefined ? undefined : [{ function: fn, eventType: cloudfront.FunctionEventType.VIEWER_REQUEST }],
    });
    const additionalBehaviors: Record<string, cloudfront.BehaviorOptions> = {};
    for (const p of API_BEHAVIOR_PATHS) additionalBehaviors[p] = apiBehavior(clientIpFunction);
    for (const p of PLAIN_ORIGIN_PATHS) additionalBehaviors[p] = apiBehavior(); // function-free by design

    // ---- Distribution ----
    this.distribution = new cloudfront.Distribution(this, 'Distribution', {
      comment: `${NAME_PREFIX} app (SPA + API + WebSocket)`,
      defaultRootObject: 'index.html',
      priceClass: cloudfront.PriceClass.PRICE_CLASS_100,
      httpVersion: cloudfront.HttpVersion.HTTP2_AND_3,
      enableIpv6: true,
      // Only effective with a custom certificate (custom-domain mode); the default certificate is fixed at TLSv1.
      minimumProtocolVersion: certificate !== undefined ? cloudfront.SecurityPolicyProtocol.TLS_V1_2_2021 : undefined,
      webAclId: this.waf.webAcl.attrArn,
      domainNames: config.appHost !== undefined ? [config.appHost] : undefined,
      certificate,
      // No distribution-level error responses: they would turn API 404s into index.html.
      defaultBehavior: {
        origin: spaOrigin,
        allowedMethods: cloudfront.AllowedMethods.ALLOW_GET_HEAD,
        cachePolicy: cloudfront.CachePolicy.CACHING_OPTIMIZED,
        viewerProtocolPolicy: cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
        responseHeadersPolicy: this.responseHeadersPolicy,
        compress: true,
        functionAssociations: [{ function: spaRewriteFunction, eventType: cloudfront.FunctionEventType.VIEWER_REQUEST }],
      },
      additionalBehaviors,
    });

    // The VPC origin's service-managed SG can only be named after the first deploy (context vpcOriginServiceSgId).
    if (config.vpcOriginServiceSgId !== '') {
      new ec2.CfnSecurityGroupIngress(this, 'AlbFromVpcOriginServiceSg', {
        groupId: props.albSg.securityGroupId,
        ipProtocol: 'tcp',
        fromPort: 80,
        toPort: 80,
        sourceSecurityGroupId: config.vpcOriginServiceSgId,
        description: 'HTTP from the CloudFront VPC origin service security group',
      });
    }

    // ---- DNS and uptime check ----
    if (hostedZone !== undefined && config.appHost !== undefined) {
      const alias = route53.RecordTarget.fromAlias(new targets.CloudFrontTarget(this.distribution));
      new route53.ARecord(this, 'AppA', { zone: hostedZone, recordName: config.appHost, target: alias });
      new route53.AaaaRecord(this, 'AppAaaa', { zone: hostedZone, recordName: config.appHost, target: alias });
    }
    this.healthCheck = new route53.CfnHealthCheck(this, 'LivezHealthCheck', {
      healthCheckConfig: {
        type: 'HTTPS',
        // Manual DNS: the app host only resolves after the owner adds the record by hand, so probe the distribution itself.
        fullyQualifiedDomainName:
          config.dnsMode === 'route53' && config.appHost !== undefined
            ? config.appHost
            : this.distribution.distributionDomainName,
        port: 443,
        resourcePath: '/livez',
        requestInterval: 30,
        failureThreshold: 3,
        enableSni: true,
        regions: ['us-east-1', 'us-west-1', 'us-west-2'],
      },
      healthCheckTags: [{ key: 'Name', value: `${NAME_PREFIX}-livez` }],
    });
    const healthAlarm = new cloudwatch.Alarm(this, 'LivezHealthAlarm', {
      alarmName: `${NAME_PREFIX}-livez-unhealthy`,
      alarmDescription: 'Route 53 outside-in check of /livez (CloudFront, WAF, ALB, API) is failing',
      metric: new cloudwatch.Metric({
        namespace: 'AWS/Route53',
        metricName: 'HealthCheckStatus',
        dimensionsMap: { HealthCheckId: this.healthCheck.attrHealthCheckId },
        statistic: 'Minimum',
        period: Duration.minutes(1),
      }),
      threshold: 1,
      comparisonOperator: cloudwatch.ComparisonOperator.LESS_THAN_THRESHOLD,
      evaluationPeriods: 3,
      treatMissingData: cloudwatch.TreatMissingData.BREACHING,
    });
    healthAlarm.addAlarmAction(new cwActions.SnsAction(props.alarmTopic));

    // ---- SES ----
    this.ses = createEdgeSes(this, { config, dataKey: props.dataKey, hostedZone });

    // ---- Outputs for deploy.sh and the owner ----
    const out = (id: string, value: string, description: string): void => {
      new CfnOutput(this, id, { value, description });
    };
    out('DistributionDomain', this.distribution.distributionDomainName, 'Default CloudFront domain (set as context cloudfrontDomain when no custom domain)');
    out('DistributionId', this.distribution.distributionId, 'CloudFront distribution id (SPA invalidation)');
    out('AppUrl', `https://${config.appHost ?? this.distribution.distributionDomainName}`, 'Public app URL');
    out('SpaBucketName', this.spaBucket.bucketName, 'S3 bucket the SPA build is synced to');
    out('ClusterName', props.cluster.clusterName, 'ECS cluster for run-task and service updates');
    out('MigrateTaskFamily', props.migrateTaskDefinition.family, 'Task definition family for alembic upgrade (run-task)');
    out('DbBootstrapTaskFamily', props.dbBootstrapTaskDefinition.family, 'Task definition family for the app DB role bootstrap (run-task)');
    out('ApiTaskFamily', props.apiTaskDefinition.family, 'Task definition family of the api service');
    out('WorkerTaskFamily', props.workerTaskDefinition.family, 'Task definition family of the worker service');
    out(
      'RunTaskSubnetIds',
      props.vpc.selectSubnets({ subnetType: ec2.SubnetType.PUBLIC }).subnetIds.join(','),
      'Public subnet ids for run-task (tasks get public IPs; there is no NAT)',
    );
    out('MigrateSecurityGroupId', props.migrateSg.securityGroupId, 'Security group for the one-off migrate and dbbootstrap tasks');
    out('AlbSecurityGroupId', props.albSg.securityGroupId, 'ALB security group (add the VPC origin service SG as context vpcOriginServiceSgId)');
    out('DnsMode', config.dnsMode, 'DNS mode: none (default CloudFront domain), route53, or manual (records added by hand, see scripts/dns-records.sh)');
    out('DnsAppHost', config.appHost ?? '', 'Hostname users reach (empty without a custom domain)');
    if (certificate !== undefined) {
      out('CertificateArn', certificate.certificateArn, 'ACM certificate of the app host (manual DNS: its validation CNAME must be added by hand)');
    }
    out('SesConfigurationSetName', this.ses.configurationSet.configurationSetName, 'SES configuration set the app sends with');
    out('SesIdentity', config.customDomain ? config.domain : config.sesSenderEmail, 'SES identity (verify the email link, or publish the DKIM records)');
    out('WafWebAclArn', this.waf.webAcl.attrArn, 'WAF web ACL (managed groups start in Count mode)');

    this.addSuppressions();
  }

  private addSuppressions(): void {
    const ack = (node: Construct, id: string, reason: string): void => {
      Validations.of(node).acknowledge({ id: `AwsSolutions::AwsSolutions-${id}`, reason });
    };
    ack(
      this.spaBucket,
      'S1',
      'The bucket holds only public static build assets served through CloudFront OAC. S3 server access logs add cost and no signal; edge activity is covered by WAF logs (blocks and counts) and CloudTrail.',
    );
    ack(
      this.distribution,
      'CFR3',
      'CloudFront standard logs are off for the beta on purpose: they record cs-uri-query, which carries password-reset tokens. WAF logs redact the query string.',
    );
    ack(
      this.distribution,
      'CFR1',
      'No geo restriction: job seekers sign in from any country, and country blocking would be an owner policy decision.',
    );
    if (!this.config.customDomain) {
      ack(
        this.distribution,
        'CFR4',
        'Default-domain mode uses the default CloudFront certificate, whose minimum protocol is fixed by AWS. Custom-domain mode sets TLSv1.2_2021.',
      );
    }
  }
}
