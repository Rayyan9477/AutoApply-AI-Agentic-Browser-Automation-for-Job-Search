import { App } from 'aws-cdk-lib';
import { Match, Template } from 'aws-cdk-lib/assertions';
import { BaseStack } from '../lib/base-stack';
import { loadConfig } from '../lib/config';
import { DataStack } from '../lib/data-stack';

const ctx: Record<string, unknown> = {
  account: '253025918446',
  region: 'us-east-1',
  sesSenderEmail: 'owner@example.invalid',
  azIds: ['use1-az1', 'use1-az2'],
  azNames: ['us-east-1a', 'us-east-1b'],
};

function build(): { data: DataStack; t: Template } {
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
  return { data, t: Template.fromStack(data) };
}

describe('DataStack', () => {
  const { data, t } = build();

  it('creates a private, encrypted, single-AZ PostgreSQL 16 t4g.micro on gp3 20 GB', () => {
    t.resourceCountIs('AWS::RDS::DBInstance', 1);
    t.hasResourceProperties('AWS::RDS::DBInstance', {
      Engine: 'postgres',
      EngineVersion: Match.stringLikeRegexp('^16\\.'),
      DBInstanceClass: 'db.t4g.micro',
      AllocatedStorage: '20',
      StorageType: 'gp3',
      StorageEncrypted: true,
      KmsKeyId: Match.anyValue(),
      MultiAZ: false,
      PubliclyAccessible: false,
      BackupRetentionPeriod: 7,
      DeletionProtection: true,
      DBName: 'autoapply',
    });
  });

  it('keeps the snapshot-on-delete policy', () => {
    t.hasResource('AWS::RDS::DBInstance', { DeletionPolicy: 'Snapshot', UpdateReplacePolicy: 'Snapshot' });
  });

  it('uses an RDS-managed master secret encrypted with a CMK, with no plaintext password', () => {
    t.hasResourceProperties('AWS::RDS::DBInstance', {
      ManageMasterUserPassword: true,
      MasterUsername: 'autoapply_master',
      MasterUserSecret: { KmsKeyId: Match.anyValue() },
    });
    const db = Object.values(t.findResources('AWS::RDS::DBInstance'))[0].Properties;
    expect(db.MasterUserPassword).toBeUndefined();
    expect(data.masterSecretKey).toBeDefined();
  });

  it('forces TLS through the parameter group', () => {
    t.hasResourceProperties('AWS::RDS::DBParameterGroup', { Parameters: { 'rds.force_ssl': '1' } });
  });

  it('places RDS and Valkey in the two isolated subnets via subnet groups', () => {
    for (const type of ['AWS::RDS::DBSubnetGroup', 'AWS::ElastiCache::SubnetGroup']) {
      const ids = Object.values(t.findResources(type))[0].Properties.SubnetIds as unknown[];
      expect(ids).toHaveLength(2);
    }
  });

  it('creates a single-node Valkey replication group with TLS and an at-rest CMK', () => {
    t.hasResourceProperties('AWS::ElastiCache::ReplicationGroup', {
      Engine: 'valkey',
      CacheNodeType: 'cache.t4g.micro',
      NumCacheClusters: 1,
      TransitEncryptionEnabled: true,
      AtRestEncryptionEnabled: true,
      KmsKeyId: Match.anyValue(),
      Port: 6379,
    });
  });

  it('sets maxmemory-policy=noeviction on the Valkey parameter group', () => {
    t.hasResourceProperties('AWS::ElastiCache::ParameterGroup', { Properties: { 'maxmemory-policy': 'noeviction' } });
  });

  it('takes the AUTH token from the redis-auth secret as a dynamic reference (no literal token)', () => {
    const rg = Object.values(t.findResources('AWS::ElastiCache::ReplicationGroup'))[0].Properties;
    const rendered = JSON.stringify(rg.AuthToken);
    expect(rendered).toContain('{{resolve:secretsmanager:');
    expect(rendered).toContain(':SecretString:REDIS__AUTH_TOKEN');
  });

  it('attaches the Base security groups and creates none of its own', () => {
    t.resourceCountIs('AWS::EC2::SecurityGroup', 0);
    t.hasResourceProperties('AWS::RDS::DBInstance', { VPCSecurityGroups: Match.anyValue() });
    t.hasResourceProperties('AWS::ElastiCache::ReplicationGroup', { SecurityGroupIds: Match.anyValue() });
  });

  it('exposes endpoint addresses for the App stack', () => {
    expect(data.dbEndpointAddress).toBeDefined();
    expect(data.redisEndpointAddress).toBeDefined();
  });

  it('pre-creates retained log groups with retention (no LogRetention custom resource)', () => {
    t.resourceCountIs('AWS::Logs::LogGroup', 2);
    t.allResourcesProperties('AWS::Logs::LogGroup', { RetentionInDays: 90 });
    t.resourceCountIs('Custom::LogRetention', 0);
  });
});
