import { Duration, RemovalPolicy, SecretValue, Stack, StackProps, Validations } from 'aws-cdk-lib';
import * as budgets from 'aws-cdk-lib/aws-budgets';
import * as ce from 'aws-cdk-lib/aws-ce';
import * as cloudtrail from 'aws-cdk-lib/aws-cloudtrail';
import * as ec2 from 'aws-cdk-lib/aws-ec2';
import * as ecr from 'aws-cdk-lib/aws-ecr';
import * as events from 'aws-cdk-lib/aws-events';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as kms from 'aws-cdk-lib/aws-kms';
import * as s3 from 'aws-cdk-lib/aws-s3';
import * as secretsmanager from 'aws-cdk-lib/aws-secretsmanager';
import * as sns from 'aws-cdk-lib/aws-sns';
import * as subs from 'aws-cdk-lib/aws-sns-subscriptions';
import { Construct } from 'constructs';
import { AppConfig, NAME_PREFIX } from './config';

export interface BaseStackProps extends StackProps {
  readonly config: AppConfig;
}

export const VPC_CIDR = '10.40.0.0/16';
/** Roles that may legitimately call GetSecretValue (app roles and the CDK deploy roles that resolve dynamic references). */
const EXPECTED_SECRET_READER_ROLE_PREFIXES = [`${NAME_PREFIX}-`, 'cdk-hnb659fds-'];

/**
 * AutoApply-Prod-Base: encryption keys, network, security groups, registry, buckets,
 * audit trail, alarm topic, cost guards and the Secrets Manager secrets.
 * Everything here outlives the app stack, so removal policies are RETAIN where data lives.
 */
export class BaseStack extends Stack {
  public readonly dataKey: kms.Key;
  public readonly secretsKey: kms.Key;
  public readonly vpc: ec2.Vpc;
  public readonly albSg: ec2.SecurityGroup;
  public readonly apiSg: ec2.SecurityGroup;
  public readonly workerSg: ec2.SecurityGroup;
  public readonly migrateSg: ec2.SecurityGroup;
  public readonly dbSg: ec2.SecurityGroup;
  public readonly redisSg: ec2.SecurityGroup;
  public readonly repository: ecr.Repository;
  public readonly filesBucket: s3.Bucket;
  public readonly logsBucket: s3.Bucket;
  public readonly trailBucket: s3.Bucket;
  public readonly trail: cloudtrail.Trail;
  public readonly alarmTopic: sns.Topic;
  public readonly appSecret: secretsmanager.Secret;
  public readonly fernetSecret: secretsmanager.Secret;
  public readonly exaSecret: secretsmanager.Secret;
  public readonly captchaSecret: secretsmanager.Secret;
  public readonly redisAuthSecret: secretsmanager.Secret;
  public readonly dbAppSecret: secretsmanager.Secret;

  private readonly configuredAzNames: string[];

  /** Offline synth: never ask EC2 (an environment-agnostic lookup) for the AZ list; use the configured names. */
  public override get availabilityZones(): string[] {
    return [...this.configuredAzNames];
  }

  constructor(scope: Construct, id: string, props: BaseStackProps) {
    super(scope, id, props);
    const { config } = props;
    this.configuredAzNames = [...config.azNames];

    // ---- KMS ----
    this.dataKey = new kms.Key(this, 'DataKey', {
      alias: `alias/${NAME_PREFIX}-data`,
      description: 'AutoApply prod data key (S3 files, RDS, logs, SNS)',
      enableKeyRotation: true,
      removalPolicy: RemovalPolicy.RETAIN_ON_UPDATE_OR_DELETE,
    });
    this.secretsKey = new kms.Key(this, 'SecretsKey', {
      alias: `alias/${NAME_PREFIX}-secrets`,
      description: 'AutoApply prod Secrets Manager key',
      enableKeyRotation: true,
      removalPolicy: RemovalPolicy.RETAIN_ON_UPDATE_OR_DELETE,
    });

    // ---- Network ----
    this.vpc = new ec2.Vpc(this, 'Vpc', {
      vpcName: `${NAME_PREFIX}-vpc`,
      ipAddresses: ec2.IpAddresses.cidr(VPC_CIDR),
      availabilityZones: [...config.azNames],
      natGateways: 0,
      subnetConfiguration: [
        { name: 'public', subnetType: ec2.SubnetType.PUBLIC, cidrMask: 24 },
        { name: 'isolated', subnetType: ec2.SubnetType.PRIVATE_ISOLATED, cidrMask: 24 },
      ],
      gatewayEndpoints: {
        S3: {
          service: ec2.GatewayVpcEndpointAwsService.S3,
          subnets: [{ subnetType: ec2.SubnetType.PUBLIC }, { subnetType: ec2.SubnetType.PRIVATE_ISOLATED }],
        },
      },
    });

    // Pin subnets to AZ IDs (names map to different ids per account). Delete the name so the template carries only
    // AvailabilityZoneId, which makes the use1-az3 guard real instead of a config-only check.
    for (const subnet of [...this.vpc.publicSubnets, ...this.vpc.isolatedSubnets]) {
      const idx = config.azNames.indexOf(subnet.availabilityZone);
      const cfn = subnet.node.defaultChild as ec2.CfnSubnet;
      cfn.addPropertyDeletionOverride('AvailabilityZone');
      cfn.addPropertyOverride('AvailabilityZoneId', config.azIds[idx]);
    }

    const sg = (name: string, description: string): ec2.SecurityGroup =>
      new ec2.SecurityGroup(this, `${name}Sg`, {
        vpc: this.vpc,
        securityGroupName: `${NAME_PREFIX}-${name.toLowerCase()}`,
        description,
        allowAllOutbound: false,
      });
    // The ALB ingress rule (CloudFront VPC origin) is added by the Edge stack; nothing here admits the internet.
    this.albSg = sg('Alb', 'Internal ALB (ingress added for the CloudFront VPC origin only)');
    this.apiSg = sg('Api', 'API tasks');
    this.workerSg = sg('Worker', 'Worker tasks (no ingress)');
    this.migrateSg = sg('Migrate', 'One-off migrate and dbbootstrap tasks (no ingress)');
    this.dbSg = sg('Db', 'RDS PostgreSQL');
    this.redisSg = sg('Redis', 'ElastiCache Valkey');

    this.albSg.connections.allowTo(this.apiSg, ec2.Port.tcp(8000), 'ALB to API');
    for (const task of [this.apiSg, this.workerSg, this.migrateSg]) {
      task.addEgressRule(ec2.Peer.anyIpv4(), ec2.Port.tcp(443), 'HTTPS egress (ECR, Logs, Secrets Manager, Bedrock, SES, Exa)');
      task.connections.allowTo(this.dbSg, ec2.Port.tcp(5432), 'PostgreSQL');
    }
    for (const task of [this.apiSg, this.workerSg]) {
      task.connections.allowTo(this.redisSg, ec2.Port.tcp(6379), 'Valkey');
    }

    // ---- Buckets ----
    this.logsBucket = new s3.Bucket(this, 'LogsBucket', {
      bucketName: `${NAME_PREFIX}-logs-${this.account}`,
      encryption: s3.BucketEncryption.S3_MANAGED, // S3 server access logging cannot deliver to a KMS bucket
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
      enforceSSL: true,
      versioned: true,
      removalPolicy: RemovalPolicy.RETAIN_ON_UPDATE_OR_DELETE,
      lifecycleRules: [
        { expiration: Duration.days(365), noncurrentVersionExpiration: Duration.days(30), abortIncompleteMultipartUploadAfter: Duration.days(7) },
      ],
    });

    this.filesBucket = new s3.Bucket(this, 'FilesBucket', {
      bucketName: `${NAME_PREFIX}-files-${this.account}`,
      encryption: s3.BucketEncryption.KMS,
      encryptionKey: this.dataKey,
      bucketKeyEnabled: true,
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
      enforceSSL: true,
      versioned: true,
      removalPolicy: RemovalPolicy.RETAIN_ON_UPDATE_OR_DELETE,
      serverAccessLogsBucket: this.logsBucket,
      serverAccessLogsPrefix: 'files/',
      lifecycleRules: [
        { noncurrentVersionExpiration: Duration.days(90), abortIncompleteMultipartUploadAfter: Duration.days(7) },
      ],
    });

    this.trailBucket = new s3.Bucket(this, 'TrailBucket', {
      bucketName: `${NAME_PREFIX}-trail-${this.account}`,
      encryption: s3.BucketEncryption.S3_MANAGED,
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
      enforceSSL: true,
      versioned: true,
      removalPolicy: RemovalPolicy.RETAIN_ON_UPDATE_OR_DELETE,
      serverAccessLogsBucket: this.logsBucket,
      serverAccessLogsPrefix: 'trail/',
      lifecycleRules: [{ expiration: Duration.days(400), noncurrentVersionExpiration: Duration.days(30) }],
    });

    this.vpc.addFlowLog('FlowLog', {
      destination: ec2.FlowLogDestination.toS3(this.logsBucket, 'vpc-flow/'),
      trafficType: ec2.FlowLogTrafficType.REJECT,
    });

    // ---- ECR ----
    this.repository = new ecr.Repository(this, 'Repository', {
      repositoryName: 'autoapply',
      encryption: ecr.RepositoryEncryption.AES_256,
      imageScanOnPush: true,
      removalPolicy: RemovalPolicy.RETAIN_ON_UPDATE_OR_DELETE,
      lifecycleRules: [{ description: 'Keep the last 20 images', maxImageCount: 20 }],
    });

    // ---- CloudTrail (multi-region management events, file validation) ----
    this.trail = new cloudtrail.Trail(this, 'Trail', {
      trailName: `${NAME_PREFIX}-trail`,
      bucket: this.trailBucket,
      isMultiRegionTrail: true,
      includeGlobalServiceEvents: true,
      enableFileValidation: true,
      managementEvents: cloudtrail.ReadWriteType.ALL,
    });

    // ---- Alarm topic ----
    this.alarmTopic = new sns.Topic(this, 'AlarmTopic', {
      topicName: `${NAME_PREFIX}-alarms`,
      masterKey: this.dataKey,
      enforceSSL: true,
    });
    for (const svc of ['cloudwatch.amazonaws.com', 'events.amazonaws.com', 'budgets.amazonaws.com', 'costalerts.amazonaws.com']) {
      this.dataKey.addToResourcePolicy(
        new iam.PolicyStatement({
          sid: `Allow${svc.split('.')[0]}Publish`,
          principals: [new iam.ServicePrincipal(svc)],
          actions: ['kms:GenerateDataKey*', 'kms:Decrypt'],
          resources: ['*'],
          conditions: { StringEquals: { 'aws:SourceAccount': this.account } },
        }),
      );
      this.alarmTopic.addToResourcePolicy(
        new iam.PolicyStatement({
          sid: `Allow${svc.split('.')[0]}Publish`,
          principals: [new iam.ServicePrincipal(svc)],
          actions: ['sns:Publish'],
          resources: [this.alarmTopic.topicArn],
          conditions: { StringEquals: { 'aws:SourceAccount': this.account } },
        }),
      );
    }
    if (config.alarmEmail !== '') {
      this.alarmTopic.addSubscription(new subs.EmailSubscription(config.alarmEmail));
    }

    // ---- Budgets and anomaly detection ----
    new budgets.CfnBudget(this, 'MonthlyBudget', {
      budget: {
        budgetName: `${NAME_PREFIX}-monthly`,
        budgetType: 'COST',
        timeUnit: 'MONTHLY',
        budgetLimit: { amount: config.budgetMonthlyUsd, unit: 'USD' },
      },
      notificationsWithSubscribers: [
        { type: 'ACTUAL', threshold: 80 },
        { type: 'ACTUAL', threshold: 100 },
        { type: 'FORECASTED', threshold: 100 },
      ].map((n) => ({
        notification: {
          notificationType: n.type,
          comparisonOperator: 'GREATER_THAN',
          threshold: n.threshold,
          thresholdType: 'PERCENTAGE',
        },
        subscribers: [{ subscriptionType: 'SNS', address: this.alarmTopic.topicArn }],
      })),
    });
    // One AWS-managed "AWS services" monitor per account (hard quota): reuse an existing one when configured.
    const anomalyMonitorArn =
      config.anomalyMonitorArn !== ''
        ? config.anomalyMonitorArn
        : new ce.CfnAnomalyMonitor(this, 'AnomalyMonitor', {
            monitorName: `${NAME_PREFIX}-services`,
            monitorType: 'DIMENSIONAL',
            monitorDimension: 'SERVICE',
          }).attrMonitorArn;
    new ce.CfnAnomalySubscription(this, 'AnomalySubscription', {
      subscriptionName: `${NAME_PREFIX}-anomalies`,
      frequency: 'IMMEDIATE',
      monitorArnList: [anomalyMonitorArn],
      subscribers: [{ type: 'SNS', address: this.alarmTopic.topicArn }],
      thresholdExpression: JSON.stringify({
        Dimensions: { Key: 'ANOMALY_TOTAL_IMPACT_ABSOLUTE', MatchOptions: ['GREATER_THAN_OR_EQUAL'], Values: ['10'] },
      }),
    });

    // ---- EventBridge security alerts (CloudTrail management events) ----
    const alertRule = (id: string, name: string, description: string, pattern: object): void => {
      new events.CfnRule(this, id, {
        name: `${NAME_PREFIX}-${name}`,
        description,
        state: 'ENABLED_WITH_ALL_CLOUDTRAIL_MANAGEMENT_EVENTS',
        eventPattern: pattern,
        targets: [{ id: 'alarm-topic', arn: this.alarmTopic.topicArn }],
      });
    };
    alertRule('SecretReadAlert', 'unexpected-getsecretvalue', 'GetSecretValue by a principal outside the app and CDK deploy roles', {
      source: ['aws.secretsmanager'],
      'detail-type': ['AWS API Call via CloudTrail'],
      detail: {
        eventSource: ['secretsmanager.amazonaws.com'],
        eventName: ['GetSecretValue'],
        // Roles outside the expected prefixes, OR any IAM user / root (those events carry no session issuer).
        $or: [
          {
            userIdentity: {
              sessionContext: {
                sessionIssuer: {
                  arn: [{ 'anything-but': { prefix: EXPECTED_SECRET_READER_ROLE_PREFIXES.map((p) => `arn:aws:iam::${this.account}:role/${p}`) } }],
                },
              },
            },
          },
          { userIdentity: { type: ['IAMUser', 'Root'] } },
        ],
      },
    });
    alertRule('RootSignInAlert', 'root-signin', 'Root account console sign-in', {
      'detail-type': ['AWS Console Sign In via CloudTrail'],
      detail: { userIdentity: { type: ['Root'] } },
    });
    alertRule('KmsDisableAlert', 'kms-key-disable-delete', 'KMS key disabled or scheduled for deletion', {
      source: ['aws.kms'],
      'detail-type': ['AWS API Call via CloudTrail'],
      detail: { eventSource: ['kms.amazonaws.com'], eventName: ['DisableKey', 'ScheduleKeyDeletion'] },
    });

    // ---- Secrets (all on the secrets CMK) ----
    const secret = (id: string, path: string, description: string, extra: Partial<secretsmanager.SecretProps>): secretsmanager.Secret =>
      new secretsmanager.Secret(this, id, {
        secretName: `autoapply/prod/${path}`,
        description,
        encryptionKey: this.secretsKey,
        removalPolicy: RemovalPolicy.RETAIN_ON_UPDATE_OR_DELETE,
        ...extra,
      });
    const generated = (key: string, length: number): secretsmanager.SecretStringGenerator => ({
      secretStringTemplate: '{}',
      generateStringKey: key,
      passwordLength: length,
      excludePunctuation: true,
    });

    // Secrets Manager generates one key per secret, so the two app keys come from two generator secrets
    // that the app secret references through CloudFormation dynamic references (no plaintext in the template).
    const authKeyGen = secret('AuthKeyGenerator', 'gen/auth-secret-key', 'Generator for AUTH__SECRET_KEY (referenced by autoapply/prod/app)', {
      generateSecretString: generated('value', 64),
    });
    const metricsGen = secret('MetricsTokenGenerator', 'gen/metrics-token', 'Generator for METRICS_TOKEN (referenced by autoapply/prod/app)', {
      generateSecretString: generated('value', 48),
    });
    this.appSecret = secret('AppSecret', 'app', 'JSON: AUTH__SECRET_KEY, METRICS_TOKEN', {
      secretObjectValue: {
        AUTH__SECRET_KEY: authKeyGen.secretValueFromJson('value'),
        METRICS_TOKEN: metricsGen.secretValueFromJson('value'),
      },
    });
    this.fernetSecret = secret('FernetSecret', 'fernet', 'JSON: SECRETS__APP_KEYS (legacy Fernet KEK; empty by default because a non-empty value must be a valid Fernet key)', {
      secretObjectValue: { SECRETS__APP_KEYS: SecretValue.unsafePlainText('') },
    });
    this.exaSecret = secret('ExaSecret', 'exa', 'JSON: EXA_API_KEY (placeholder; owner sets the real value)', {
      secretObjectValue: { EXA_API_KEY: SecretValue.unsafePlainText('REPLACE_ME_OWNER_SETS_EXA_KEY') },
    });
    this.captchaSecret = secret('CaptchaSecret', 'captcha', 'JSON: CAPTCHA__SECRET_KEY (Turnstile secret; placeholder, owner sets the real value; optional)', {
      secretObjectValue: { CAPTCHA__SECRET_KEY: SecretValue.unsafePlainText('REPLACE_ME_OWNER_SETS_CAPTCHA_SECRET') },
    });
    // Always export: App only consumes it when CAPTCHA is on, and a conditional export would make a
    // disable (or any deploy without the site key) fail with 'export in use'.
    this.exportValue(this.captchaSecret.secretArn);
    this.redisAuthSecret = secret('RedisAuthSecret', 'redis-auth', 'JSON: REDIS__AUTH_TOKEN (Valkey AUTH token, alphanumeric)', {
      generateSecretString: generated('REDIS__AUTH_TOKEN', 64),
    });
    this.dbAppSecret = secret('DbAppSecret', 'db-app', 'JSON: DB__PASSWORD for the autoapply_app role (alphanumeric)', {
      generateSecretString: generated('DB__PASSWORD', 48),
    });

    const manualRotation =
      'Rotation is a documented manual runbook (new value plus forced new deployment); ECS injects secrets only at task start.';
    for (const s of [this.appSecret, this.fernetSecret, this.exaSecret, this.captchaSecret, this.redisAuthSecret, this.dbAppSecret, authKeyGen, metricsGen]) {
      Validations.of(s).acknowledge({ id: 'AwsSolutions::AwsSolutions-SMG4', reason: manualRotation });
    }
  }
}
