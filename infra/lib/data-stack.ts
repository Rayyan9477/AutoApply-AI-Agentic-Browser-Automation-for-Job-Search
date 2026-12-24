import { Duration, RemovalPolicy, Stack, StackProps, Validations } from 'aws-cdk-lib';
import * as ec2 from 'aws-cdk-lib/aws-ec2';
import * as elasticache from 'aws-cdk-lib/aws-elasticache';
import * as kms from 'aws-cdk-lib/aws-kms';
import * as logs from 'aws-cdk-lib/aws-logs';
import * as rds from 'aws-cdk-lib/aws-rds';
import * as secretsmanager from 'aws-cdk-lib/aws-secretsmanager';
import { Construct } from 'constructs';
import { AppConfig, NAME_PREFIX } from './config';

export interface DataStackProps extends StackProps {
  readonly config: AppConfig;
  readonly vpc: ec2.IVpc;
  /** CMK for RDS storage, performance data and Valkey at-rest encryption. */
  readonly dataKey: kms.IKey;
  /** CMK that encrypts the RDS-managed master secret (same key the app roles already decrypt secrets with). */
  readonly secretsKey: kms.IKey;
  readonly dbSecurityGroup: ec2.ISecurityGroup;
  readonly redisSecurityGroup: ec2.ISecurityGroup;
  /** Secret autoapply/prod/redis-auth with JSON key REDIS__AUTH_TOKEN. */
  readonly redisAuthSecret: secretsmanager.ISecret;
}

export const DB_NAME = 'autoapply';
export const DB_MASTER_USERNAME = 'autoapply_master';
export const REDIS_AUTH_KEY = 'REDIS__AUTH_TOKEN';

/**
 * AutoApply-Prod-Data: RDS PostgreSQL 16 (single AZ) and a single-node ElastiCache Valkey.
 * Both live in the isolated subnets and are reachable only through the security groups from the Base stack.
 */
export class DataStack extends Stack {
  public readonly database: rds.DatabaseInstance;
  public readonly dbEndpointAddress: string;
  /** RDS-managed master secret (JSON username and password). Used by the migrate and dbbootstrap tasks. */
  public readonly masterSecret: secretsmanager.ISecret;
  /** CMK that encrypts masterSecret; consumers must be granted kms:Decrypt on it. */
  public readonly masterSecretKey: kms.IKey;
  public readonly redisGroup: elasticache.CfnReplicationGroup;
  public readonly redisEndpointAddress: string;

  constructor(scope: Construct, id: string, props: DataStackProps) {
    super(scope, id, props);
    const { vpc, dataKey, secretsKey } = props;
    const isolated: ec2.SubnetSelection = { subnetType: ec2.SubnetType.PRIVATE_ISOLATED };

    // ---- RDS PostgreSQL 16 ----
    const engine = rds.DatabaseInstanceEngine.postgres({ version: rds.PostgresEngineVersion.VER_16_13 });
    const parameterGroup = new rds.ParameterGroup(this, 'DbParameterGroup', {
      engine,
      description: 'AutoApply prod PostgreSQL 16: TLS required for every connection',
      parameters: { 'rds.force_ssl': '1' },
    });
    const subnetGroup = new rds.SubnetGroup(this, 'DbSubnetGroup', {
      description: 'AutoApply prod DB subnets (isolated)',
      vpc,
      vpcSubnets: isolated,
      subnetGroupName: `${NAME_PREFIX}-db`,
      removalPolicy: RemovalPolicy.RETAIN_ON_UPDATE_OR_DELETE,
    });

    this.database = new rds.DatabaseInstance(this, 'Database', {
      instanceIdentifier: `${NAME_PREFIX}-db`,
      engine,
      instanceType: ec2.InstanceType.of(ec2.InstanceClass.T4G, ec2.InstanceSize.MICRO),
      vpc,
      subnetGroup,
      securityGroups: [props.dbSecurityGroup],
      publiclyAccessible: false,
      multiAz: false,
      databaseName: DB_NAME,
      credentials: rds.Credentials.fromUsername(DB_MASTER_USERNAME),
      manageMasterUserPassword: true,
      allocatedStorage: 20,
      storageType: rds.StorageType.GP3,
      storageEncrypted: true,
      storageEncryptionKey: dataKey,
      parameterGroup,
      caCertificate: rds.CaCertificate.RDS_CA_RDS2048_G1,
      backupRetention: Duration.days(7),
      copyTagsToSnapshot: true,
      deletionProtection: true,
      removalPolicy: RemovalPolicy.SNAPSHOT,
      autoMinorVersionUpgrade: true,
      enablePerformanceInsights: true,
      performanceInsightEncryptionKey: dataKey,
      cloudwatchLogsExports: ['postgresql', 'upgrade'],
    });
    // Pre-create the export log groups with a retention (avoids the LogRetention custom resource and its Lambda).
    for (const logType of ['postgresql', 'upgrade']) {
      const lg = new logs.LogGroup(this, `DbLogs-${logType}`, {
        logGroupName: `/aws/rds/instance/${NAME_PREFIX}-db/${logType}`,
        retention: logs.RetentionDays.THREE_MONTHS,
        removalPolicy: RemovalPolicy.RETAIN_ON_UPDATE_OR_DELETE,
      });
      this.database.node.addDependency(lg);
    }
    // The L2 has no prop for the managed secret's CMK; encrypt it with the secrets key.
    const cfnDb = this.database.node.defaultChild as rds.CfnDBInstance;
    cfnDb.masterUserSecret = { kmsKeyId: secretsKey.keyId };

    this.masterSecret = secretsmanager.Secret.fromSecretCompleteArn(this, 'MasterSecret', cfnDb.attrMasterUserSecretSecretArn);
    this.masterSecretKey = secretsKey;
    this.dbEndpointAddress = this.database.dbInstanceEndpointAddress;

    // ---- ElastiCache Valkey ----
    const redisSubnets = new elasticache.CfnSubnetGroup(this, 'RedisSubnetGroup', {
      cacheSubnetGroupName: `${NAME_PREFIX}-redis`,
      description: 'AutoApply prod Valkey subnets (isolated)',
      subnetIds: vpc.selectSubnets(isolated).subnetIds,
    });
    const redisParams = new elasticache.CfnParameterGroup(this, 'RedisParameterGroup', {
      cacheParameterGroupFamily: 'valkey8',
      description: 'AutoApply prod Valkey: never evict (queue and lock data)',
      properties: { 'maxmemory-policy': 'noeviction' },
    });

    this.redisGroup = new elasticache.CfnReplicationGroup(this, 'Redis', {
      replicationGroupId: `${NAME_PREFIX}-valkey`,
      replicationGroupDescription: 'AutoApply prod Valkey (Arq queue, pub/sub, rate limits)',
      engine: 'valkey',
      engineVersion: '8.0',
      cacheNodeType: 'cache.t4g.micro',
      numCacheClusters: 1,
      automaticFailoverEnabled: false,
      multiAzEnabled: false,
      port: 6379,
      cacheSubnetGroupName: redisSubnets.ref,
      cacheParameterGroupName: redisParams.ref,
      securityGroupIds: [props.redisSecurityGroup.securityGroupId],
      transitEncryptionEnabled: true,
      transitEncryptionMode: 'required',
      atRestEncryptionEnabled: true,
      kmsKeyId: dataKey.keyArn,
      // CloudFormation dynamic reference: resolved by CloudFormation at deploy time, never in the template text.
      authToken: props.redisAuthSecret.secretValueFromJson(REDIS_AUTH_KEY).unsafeUnwrap(),
      snapshotRetentionLimit: 1,
      snapshotWindow: '06:00-07:00',
      preferredMaintenanceWindow: 'sun:07:30-sun:08:30',
      autoMinorVersionUpgrade: true,
    });
    this.redisEndpointAddress = this.redisGroup.attrPrimaryEndPointAddress;

    Validations.of(this.database).acknowledge({
      id: 'AwsSolutions::AwsSolutions-RDS3',
      reason: 'Single-AZ is a deliberate cost decision (release plan I-3); mitigated by 7-day automated backups, deletion protection and a final snapshot.',
    });
    Validations.of(this.database).acknowledge({
      id: 'AwsSolutions::AwsSolutions-RDS11',
      reason: 'Default port 5432 is kept: the instance is in isolated subnets and only the app security groups can reach it, with TLS forced.',
    });
    Validations.of(this.redisGroup).acknowledge({
      id: 'AwsSolutions::AwsSolutions-AEC4',
      reason: 'Single node by design (cost decision, release plan I-3); Valkey holds queue and cache data that the app tolerates losing on a node replacement.',
    });
  }
}
