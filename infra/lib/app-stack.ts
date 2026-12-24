import { Duration, RemovalPolicy, Stack, StackProps, Validations } from 'aws-cdk-lib';
import * as cloudwatch from 'aws-cdk-lib/aws-cloudwatch';
import * as ec2 from 'aws-cdk-lib/aws-ec2';
import * as ecr from 'aws-cdk-lib/aws-ecr';
import * as ecs from 'aws-cdk-lib/aws-ecs';
import * as elbv2 from 'aws-cdk-lib/aws-elasticloadbalancingv2';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as kms from 'aws-cdk-lib/aws-kms';
import * as logs from 'aws-cdk-lib/aws-logs';
import * as secretsmanager from 'aws-cdk-lib/aws-secretsmanager';
import * as sns from 'aws-cdk-lib/aws-sns';
import { Construct } from 'constructs';
import { addAlarms } from './app-alarms';
import { buildApiEnv, buildAppEnv, buildCaptchaEnv, filesBucketName } from './app-env';
import { addTaskPolicies } from './app-iam';
import { VPC_CIDR } from './base-stack';
import { AppConfig, CpuArchitecture, NAME_PREFIX } from './config';

export interface AppStackProps extends StackProps {
  readonly config: AppConfig;
  readonly vpc: ec2.IVpc;
  readonly albSg: ec2.ISecurityGroup;
  readonly apiSg: ec2.ISecurityGroup;
  readonly workerSg: ec2.ISecurityGroup;
  readonly migrateSg: ec2.ISecurityGroup;
  readonly dataKey: kms.IKey;
  readonly secretsKey: kms.IKey;
  readonly repository: ecr.IRepository;
  readonly alarmTopic: sns.ITopic;
  readonly appSecret: secretsmanager.ISecret;
  readonly fernetSecret: secretsmanager.ISecret;
  readonly exaSecret: secretsmanager.ISecret;
  readonly captchaSecret: secretsmanager.ISecret;
  readonly redisAuthSecret: secretsmanager.ISecret;
  readonly dbAppSecret: secretsmanager.ISecret;
  /** RDS-managed master secret (JSON keys username, password). */
  readonly dbMasterSecret: secretsmanager.ISecret;
  readonly dbEndpointAddress: string;
  readonly dbInstanceIdentifier: string;
  readonly redisEndpointAddress: string;
  readonly redisReplicationGroupId: string;
}

const API_PORT = 8000;
/** Fargate runtime platform for the configured cpuArchitecture (ARM64 default, X86_64 when the dev machine cannot build arm64). */
function runtimePlatformFor(arch: CpuArchitecture): ecs.RuntimePlatform {
  return {
    cpuArchitecture: arch === 'X86_64' ? ecs.CpuArchitecture.X86_64 : ecs.CpuArchitecture.ARM64,
    operatingSystemFamily: ecs.OperatingSystemFamily.LINUX,
  };
}

/**
 * AutoApply-Prod-App: ECS Fargate (ARM64 by default, see cpuArchitecture) cluster, api and worker services, one-off migrate and dbbootstrap
 * task definitions, the internal ALB (the CloudFront VPC origin target), task roles, log groups and alarms.
 */
export class AppStack extends Stack {
  private readonly config: AppConfig;
  public readonly cluster: ecs.Cluster;
  public readonly alb: elbv2.ApplicationLoadBalancer;
  public readonly listener: elbv2.ApplicationListener;
  public readonly targetGroup: elbv2.ApplicationTargetGroup;
  public readonly apiService: ecs.FargateService;
  public readonly workerService: ecs.FargateService;
  public readonly apiTaskDefinition: ecs.FargateTaskDefinition;
  public readonly workerTaskDefinition: ecs.FargateTaskDefinition;
  public readonly migrateTaskDefinition: ecs.FargateTaskDefinition;
  public readonly dbBootstrapTaskDefinition: ecs.FargateTaskDefinition;
  public readonly alarms: cloudwatch.Alarm[];

  constructor(scope: Construct, id: string, props: AppStackProps) {
    super(scope, id, props);
    this.config = props.config;
    const { config, vpc } = props;
    // Import Base resources by ARN so grants only edit this stack's roles. Passing the real constructs makes CDK
    // write role ARNs into the Base key, secret and repository policies, which creates a Base -> App dependency cycle.
    const dataKey = kms.Key.fromKeyArn(this, 'ImportedDataKey', props.dataKey.keyArn);
    const secretsKey = kms.Key.fromKeyArn(this, 'ImportedSecretsKey', props.secretsKey.keyArn);
    const repository = ecr.Repository.fromRepositoryAttributes(this, 'ImportedRepository', {
      repositoryArn: props.repository.repositoryArn,
      repositoryName: props.repository.repositoryName,
    });
    const importSecret = (id: string, source: secretsmanager.ISecret, key: kms.IKey): secretsmanager.ISecret =>
      secretsmanager.Secret.fromSecretAttributes(this, id, { secretCompleteArn: source.secretArn, encryptionKey: key });
    const appSecret = importSecret('ImportedAppSecret', props.appSecret, secretsKey);
    const exaSecret = importSecret('ImportedExaSecret', props.exaSecret, secretsKey);
    const captchaSecret = importSecret('ImportedCaptchaSecret', props.captchaSecret, secretsKey);
    const redisAuthSecret = importSecret('ImportedRedisAuthSecret', props.redisAuthSecret, secretsKey);
    const dbAppSecret = importSecret('ImportedDbAppSecret', props.dbAppSecret, secretsKey);
    const dbMasterSecret = importSecret('ImportedDbMasterSecret', props.dbMasterSecret, secretsKey);
    const desired = config.bootstrap ? 0 : 1;

    // ---- Logs: 30 days, encrypted with the data CMK ----
    props.dataKey.addToResourcePolicy(
      new iam.PolicyStatement({
        sid: 'AllowCloudWatchLogsAppGroups',
        principals: [new iam.ServicePrincipal(`logs.${config.region}.amazonaws.com`)],
        actions: ['kms:Encrypt*', 'kms:Decrypt*', 'kms:ReEncrypt*', 'kms:GenerateDataKey*', 'kms:Describe*'],
        resources: ['*'],
        conditions: {
          ArnLike: {
            'kms:EncryptionContext:aws:logs:arn': `arn:aws:logs:${config.region}:${config.account}:log-group:/${NAME_PREFIX}/*`,
          },
        },
      }),
    );
    const logGroup = (family: string): logs.LogGroup =>
      new logs.LogGroup(this, `${family}Logs`, {
        logGroupName: `/${NAME_PREFIX}/${family.toLowerCase()}`,
        retention: logs.RetentionDays.ONE_MONTH,
        encryptionKey: dataKey,
        removalPolicy: RemovalPolicy.RETAIN_ON_UPDATE_OR_DELETE,
      });
    const apiLogs = logGroup('Api');
    const workerLogs = logGroup('Worker');
    const migrateLogs = logGroup('Migrate');
    const bootstrapLogs = logGroup('DbBootstrap');

    // ---- Cluster ----
    this.cluster = new ecs.Cluster(this, 'Cluster', {
      clusterName: `${NAME_PREFIX}-cluster`,
      vpc,
      containerInsightsV2: ecs.ContainerInsights.ENABLED,
    });

    // ---- Shared container inputs ----
    const image = ecs.ContainerImage.fromEcrRepository(repository, config.imageTag);
    const env = buildAppEnv({
      config,
      dbHost: props.dbEndpointAddress,
      redisHost: props.redisEndpointAddress,
      dataKeyArn: dataKey.keyArn,
      vpcCidr: VPC_CIDR,
    });
    // Migrate and dbbootstrap get the master username as a secret, so DB__USERNAME must not also be plain env
    // (ECS rejects a name that is both an environment variable and a secret).
    const { DB__USERNAME: _appUser, ...ownerEnv } = env;
    void _appUser;
    const sm = ecs.Secret.fromSecretsManager;
    const runtimeSecrets: Record<string, ecs.Secret> = {
      DB__PASSWORD: sm(dbAppSecret, 'DB__PASSWORD'),
      REDIS__AUTH_TOKEN: sm(redisAuthSecret, 'REDIS__AUTH_TOKEN'),
      AUTH__SECRET_KEY: sm(appSecret, 'AUTH__SECRET_KEY'),
      METRICS_TOKEN: sm(appSecret, 'METRICS_TOKEN'),
      EXA_API_KEY: sm(exaSecret, 'EXA_API_KEY'),
      // SECRETS__APP_KEYS (legacy Fernet KEK) is deliberately NOT injected: the empty default JSON value
      // would arrive as an empty string, and a malformed non-empty value would fail the app at runtime. The
      // autoapply/prod/fernet secret stays in the Base stack for a future Fernet-to-KMS migration.
    };
    // CAPTCHA is api-only and all-or-nothing: the production gate rejects a site key without the secret (and the
    // reverse), and the worker also runs the gate, so the pair is injected into the api task only, only when configured.
    const captchaEnv = buildCaptchaEnv(config);
    const apiSecrets: Record<string, ecs.Secret> =
      config.captchaSiteKey === ''
        ? runtimeSecrets
        : { ...runtimeSecrets, CAPTCHA__SECRET_KEY: sm(captchaSecret, 'CAPTCHA__SECRET_KEY') };
    const masterSecrets: Record<string, ecs.Secret> = {
      DB__USERNAME: sm(dbMasterSecret, 'username'),
      DB__PASSWORD: sm(dbMasterSecret, 'password'),
    };

    const taskDef = (
      family: string,
      cpu: number,
      memoryLimitMiB: number,
      logs_: logs.ILogGroup,
      command: string,
      secrets: Record<string, ecs.Secret>,
      extra: Partial<ecs.ContainerDefinitionOptions> = {},
    ): ecs.FargateTaskDefinition => {
      const roleFor = (kind: 'exec' | 'task'): iam.Role =>
        new iam.Role(this, `${family}${kind === 'exec' ? 'Execution' : 'Task'}Role`, {
          roleName: `${NAME_PREFIX}-${command}-${kind}`,
          assumedBy: new iam.ServicePrincipal('ecs-tasks.amazonaws.com'),
        });
      const td = new ecs.FargateTaskDefinition(this, `${family}Task`, {
        family: `${NAME_PREFIX}-${command}`,
        executionRole: roleFor('exec'),
        taskRole: roleFor('task'),
        cpu,
        memoryLimitMiB,
        runtimePlatform: runtimePlatformFor(config.cpuArchitecture),
      });
      td.addContainer(`${family}Container`, {
        containerName: command,
        image,
        command: [command],
        environment: env,
        secrets,
        readonlyRootFilesystem: false,
        logging: ecs.LogDrivers.awsLogs({ logGroup: logs_, streamPrefix: command }),
        ...extra,
      });
      // Secrets Manager reads (and the CMK decrypt) are granted to the execution role by ecs.Secret.
      secretsKey.grantDecrypt(td.obtainExecutionRole());
      return td;
    };

    this.apiTaskDefinition = taskDef('Api', 512, 1024, apiLogs, 'api', apiSecrets, {
      environment: { ...env, ...buildApiEnv(), ...captchaEnv },
      portMappings: [{ containerPort: API_PORT, protocol: ecs.Protocol.TCP }],
      healthCheck: {
        command: ['CMD', 'python', '-c', `import urllib.request; urllib.request.urlopen('http://127.0.0.1:${API_PORT}/livez', timeout=3)`],
        interval: Duration.seconds(30),
        timeout: Duration.seconds(5),
        retries: 3,
        startPeriod: Duration.seconds(40),
      },
    });
    this.workerTaskDefinition = taskDef('Worker', 256, 1024, workerLogs, 'worker', runtimeSecrets, {
      stopTimeout: Duration.seconds(120),
    });
    this.migrateTaskDefinition = taskDef('Migrate', 256, 512, migrateLogs, 'migrate', masterSecrets, { environment: ownerEnv });
    this.dbBootstrapTaskDefinition = taskDef(
      'DbBootstrap',
      256,
      512,
      bootstrapLogs,
      'dbbootstrap',
      { ...masterSecrets, APP_DB_PASSWORD: sm(dbAppSecret, 'DB__PASSWORD') },
      { environment: ownerEnv },
    );

    for (const td of [this.apiTaskDefinition, this.workerTaskDefinition]) {
      addTaskPolicies(td.taskRole, { config, dataKey, allowSes: true });
    }

    // ---- Internal ALB (CloudFront VPC origin target) ----
    this.alb = new elbv2.ApplicationLoadBalancer(this, 'Alb', {
      loadBalancerName: `${NAME_PREFIX}-alb`,
      vpc,
      internetFacing: false,
      vpcSubnets: { subnetType: ec2.SubnetType.PRIVATE_ISOLATED },
      securityGroup: props.albSg,
      idleTimeout: Duration.seconds(600),
      dropInvalidHeaderFields: true,
      deletionProtection: true,
    });
    this.listener = this.alb.addListener('Http', {
      port: 80,
      protocol: elbv2.ApplicationProtocol.HTTP,
      open: false,
    });
    // Ingress from the CloudFront managed prefix list (optional, set after discovery). The Edge stack adds the
    // service-managed VPC-origin security group once the VPC origin exists. Nothing else can reach the ALB.
    if (config.cloudfrontPrefixListId !== '') {
      new ec2.CfnSecurityGroupIngress(this, 'AlbFromCloudFront', {
        groupId: props.albSg.securityGroupId,
        ipProtocol: 'tcp',
        fromPort: 80,
        toPort: 80,
        sourcePrefixListId: config.cloudfrontPrefixListId,
        description: 'HTTP from the CloudFront origin-facing managed prefix list',
      });
    }

    // ---- Services ----
    const baseService = {
      cluster: this.cluster,
      minHealthyPercent: 100,
      maxHealthyPercent: 200,
      circuitBreaker: { enable: true, rollback: true },
      desiredCount: desired,
      assignPublicIp: true, // public subnets, no NAT gateway: egress goes through the internet gateway
      vpcSubnets: { subnetType: ec2.SubnetType.PUBLIC },
      enableExecuteCommand: false,
      propagateTags: ecs.PropagatedTagSource.SERVICE,
    };
    this.apiService = new ecs.FargateService(this, 'Api', {
      ...baseService,
      serviceName: `${NAME_PREFIX}-api`,
      taskDefinition: this.apiTaskDefinition,
      securityGroups: [props.apiSg],
      healthCheckGracePeriod: Duration.seconds(60),
    });
    this.workerService = new ecs.FargateService(this, 'Worker', {
      ...baseService,
      serviceName: `${NAME_PREFIX}-worker`,
      taskDefinition: this.workerTaskDefinition,
      securityGroups: [props.workerSg],
    });

    this.targetGroup = this.listener.addTargets('ApiTargets', {
      targetGroupName: `${NAME_PREFIX}-api`,
      port: API_PORT,
      protocol: elbv2.ApplicationProtocol.HTTP,
      targets: [this.apiService],
      deregistrationDelay: Duration.seconds(30),
      healthCheck: {
        path: '/readyz',
        healthyHttpCodes: '200',
        interval: Duration.seconds(30),
        timeout: Duration.seconds(5),
        healthyThresholdCount: 2,
        unhealthyThresholdCount: 3,
      },
    });
    // migrate and dbbootstrap run through run-task with props.migrateSg (see scripts/deploy.sh); expose it for tooling.
    void props.migrateSg;

    // ---- Alarms ----
    this.alarms = addAlarms(this, {
      topic: props.alarmTopic,
      alb: this.alb,
      targetGroup: this.targetGroup,
      cluster: this.cluster,
      services: [
        { service: this.apiService, desiredCount: desired },
        { service: this.workerService, desiredCount: desired },
      ],
      dbInstanceIdentifier: props.dbInstanceIdentifier,
      redisReplicationGroupId: props.redisReplicationGroupId,
      apiLogGroup: apiLogs,
      workerLogGroup: workerLogs,
      workerHeartbeat: desired > 0,
    });

    this.addSuppressions();
  }

  private addSuppressions(): void {
    const ack = (node: Construct, id: string, reason: string): void => {
      Validations.of(node).acknowledge({ id: `AwsSolutions::AwsSolutions-${id}`, reason });
    };
    const envReason =
      'Environment holds only non-secret configuration (hostnames, flags, ARNs, names). Every credential is injected through ecs.Secret from Secrets Manager.';
    for (const td of [this.apiTaskDefinition, this.workerTaskDefinition, this.migrateTaskDefinition, this.dbBootstrapTaskDefinition]) {
      ack(td, 'ECS2', envReason);
      ack(
        td.obtainExecutionRole(),
        'IAM5[Resource::*]',
        'ecr:GetAuthorizationToken does not support resource-level permissions (AWS requires Resource *). All other execution-role statements name specific ARNs.',
      );
    }
    for (const td of [this.apiTaskDefinition, this.workerTaskDefinition]) {
      ack(
        td.taskRole,
        `IAM5[Resource::arn:aws:s3:::${filesBucketName(this.config)}/*]`,
        'Object keys are tenant-prefixed and dynamic, so the grant covers objects in the one files bucket only (Get, Put, Delete, Abort). Actions are never wildcards.',
      );
      ack(
        td.taskRole,
        `IAM5[Resource::arn:aws:ses:${this.config.region}:${this.config.account}:identity/*]`,
        'In the SES sandbox the recipient identity is authorised too, so any identity in this account and region is allowed. The ses:FromAddress condition pins the sender and actions are never wildcards.',
      );
    }
    ack(
      this.alb,
      'ELB2',
      'ALB access logs are off on purpose: request lines carry password-reset tokens in the query string. WAF and CloudFront log with the query string redacted, and the app emits structured access logs without query strings.',
    );
    ack(
      this.alb,
      'EC23',
      'The ALB is internal and has no 0.0.0.0/0 ingress; only the CloudFront managed prefix list and the service-managed VPC-origin security group (Edge stack) are admitted.',
    );
  }
}
