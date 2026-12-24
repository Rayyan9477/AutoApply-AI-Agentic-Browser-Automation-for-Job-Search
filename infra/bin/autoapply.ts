#!/usr/bin/env node
import { App, Tags, Validations } from 'aws-cdk-lib';
import { AwsSolutionsChecks } from 'cdk-nag';
import { BaseStack } from '../lib/base-stack';
import { AppStack } from '../lib/app-stack';
import { DataStack } from '../lib/data-stack';
import { EdgeStack } from '../lib/edge-stack';
import { loadConfig, NAME_PREFIX } from '../lib/config';

const app = new App();
// Offline by design: account, region and AZs come from context, never from lookups.
// A bad config (for example use1-az3) throws here, so synth fails fast.
export const config = loadConfig((key) => app.node.tryGetContext(key));

// cdk-nag v3 is a policy-validation plugin; suppressions use Validations.of(x).acknowledge({ id, reason }).
Validations.of(app).addPlugins(new AwsSolutionsChecks(app, { verbose: true }));
Tags.of(app).add('Project', 'autoapply');
Tags.of(app).add('Env', 'prod');

const env = { account: config.account, region: config.region };

const base = new BaseStack(app, 'AutoApply-Prod-Base', { env, config, terminationProtection: true });
const data = new DataStack(app, 'AutoApply-Prod-Data', {
  env,
  config,
  terminationProtection: true,
  vpc: base.vpc,
  dataKey: base.dataKey,
  secretsKey: base.secretsKey,
  dbSecurityGroup: base.dbSg,
  redisSecurityGroup: base.redisSg,
  redisAuthSecret: base.redisAuthSecret,
});

const appStack = new AppStack(app, 'AutoApply-Prod-App', {
  env,
  config,
  terminationProtection: true,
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
  dbInstanceIdentifier: `${NAME_PREFIX}-db`,
  redisEndpointAddress: data.redisEndpointAddress,
  redisReplicationGroupId: `${NAME_PREFIX}-valkey`,
});

export const edgeStack = new EdgeStack(app, 'AutoApply-Prod-Edge', {
  env,
  config,
  terminationProtection: true,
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

export { appStack };

app.synth();
