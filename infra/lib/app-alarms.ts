import { Duration } from 'aws-cdk-lib';
import * as cloudwatch from 'aws-cdk-lib/aws-cloudwatch';
import * as cw_actions from 'aws-cdk-lib/aws-cloudwatch-actions';
import * as ecs from 'aws-cdk-lib/aws-ecs';
import * as elbv2 from 'aws-cdk-lib/aws-elasticloadbalancingv2';
import * as logs from 'aws-cdk-lib/aws-logs';
import * as sns from 'aws-cdk-lib/aws-sns';
import { Construct } from 'constructs';
import { NAME_PREFIX } from './config';

export interface AlarmInputs {
  readonly topic: sns.ITopic;
  readonly alb: elbv2.ApplicationLoadBalancer;
  readonly targetGroup: elbv2.ApplicationTargetGroup;
  readonly cluster: ecs.ICluster;
  readonly services: ReadonlyArray<{ readonly service: ecs.FargateService; readonly desiredCount: number }>;
  readonly dbInstanceIdentifier: string;
  readonly redisReplicationGroupId: string;
  readonly apiLogGroup: logs.ILogGroup;
  readonly workerLogGroup: logs.ILogGroup;
  /** False in bootstrap mode (the worker runs no tasks, so a missing heartbeat is expected). */
  readonly workerHeartbeat: boolean;
}

export const METRIC_NAMESPACE = 'AutoApply/Prod';
/** Daily LLM spend alarm: one day of the 50 USD platform monthly ceiling. */
export const DAILY_LLM_COST_THRESHOLD_USD = 50 / 30;

const FIVE_MIN = Duration.minutes(5);

/** All alarms notify the shared SNS topic on ALARM and on recovery. */
export function addAlarms(scope: Construct, i: AlarmInputs): cloudwatch.Alarm[] {
  const alarms: cloudwatch.Alarm[] = [];
  const action = new cw_actions.SnsAction(i.topic);
  const add = (
    id: string,
    description: string,
    metric: cloudwatch.IMetric,
    props: Partial<cloudwatch.AlarmProps> & { threshold: number; comparisonOperator: cloudwatch.ComparisonOperator },
  ): void => {
    const alarm = new cloudwatch.Alarm(scope, id, {
      alarmName: `${NAME_PREFIX}-${id.replace(/([a-z])([A-Z])/g, '$1-$2').toLowerCase()}`,
      alarmDescription: description,
      metric,
      evaluationPeriods: 3,
      datapointsToAlarm: 2,
      treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
      ...props,
    });
    alarm.addAlarmAction(action);
    alarm.addOkAction(action);
    alarms.push(alarm);
  };

  add('Alb5xx', 'ALB or target 5xx responses are elevated', i.alb.metrics.httpCodeTarget(elbv2.HttpCodeTarget.TARGET_5XX_COUNT, { period: FIVE_MIN, statistic: 'Sum' }), {
    threshold: 10,
    comparisonOperator: cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
    evaluationPeriods: 2,
    datapointsToAlarm: 1,
  });
  add('AlbElb5xx', 'The ALB itself is returning 5xx', i.alb.metrics.httpCodeElb(elbv2.HttpCodeElb.ELB_5XX_COUNT, { period: FIVE_MIN, statistic: 'Sum' }), {
    threshold: 5,
    comparisonOperator: cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
    evaluationPeriods: 2,
    datapointsToAlarm: 1,
  });
  add('UnhealthyTargets', 'API targets are failing /readyz', i.targetGroup.metrics.unhealthyHostCount({ period: Duration.minutes(1), statistic: 'Maximum' }), {
    threshold: 1,
    comparisonOperator: cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
  });

  const rds = (metricName: string, statistic: string): cloudwatch.Metric =>
    new cloudwatch.Metric({
      namespace: 'AWS/RDS',
      metricName,
      dimensionsMap: { DBInstanceIdentifier: i.dbInstanceIdentifier },
      period: FIVE_MIN,
      statistic,
    });
  add('RdsCpu', 'RDS CPU above 80 percent', rds('CPUUtilization', 'Average'), {
    threshold: 80,
    comparisonOperator: cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
  });
  add('RdsFreeStorage', 'RDS free storage below 4 GiB (of 20 GiB)', rds('FreeStorageSpace', 'Minimum'), {
    threshold: 4 * 1024 * 1024 * 1024,
    comparisonOperator: cloudwatch.ComparisonOperator.LESS_THAN_THRESHOLD,
    evaluationPeriods: 1,
    datapointsToAlarm: 1,
  });
  add('RdsConnections', 'RDS connections near the t4g.micro limit', rds('DatabaseConnections', 'Maximum'), {
    threshold: 80,
    comparisonOperator: cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
  });

  // Single-node replication group: the node id is "<group id>-001".
  add(
    'ValkeyMemory',
    'Valkey memory above 80 percent (noeviction: writes fail when full)',
    new cloudwatch.Metric({
      namespace: 'AWS/ElastiCache',
      metricName: 'DatabaseMemoryUsagePercentage',
      dimensionsMap: { CacheClusterId: `${i.redisReplicationGroupId}-001` },
      period: FIVE_MIN,
      statistic: 'Maximum',
    }),
    { threshold: 80, comparisonOperator: cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD },
  );

  // Worker heartbeat: the monitor_system_health cron logs "monitor.system_health" every 15 minutes.
  if (i.workerHeartbeat) {
    const heartbeat = new logs.MetricFilter(scope, 'WorkerHeartbeatFilter', {
      logGroup: i.workerLogGroup,
      metricNamespace: METRIC_NAMESPACE,
      metricName: 'WorkerHeartbeat',
      filterPattern: logs.FilterPattern.stringValue('$.event', '=', 'monitor.system_health'),
      metricValue: '1',
    });
    add(
      'WorkerHeartbeat',
      'No worker heartbeat (monitor.system_health) in 30 minutes: the worker is hung or its crons stopped',
      heartbeat.metric({ statistic: 'Sum', period: Duration.minutes(30) }),
      {
        threshold: 1,
        comparisonOperator: cloudwatch.ComparisonOperator.LESS_THAN_THRESHOLD,
        evaluationPeriods: 1,
        datapointsToAlarm: 1,
        treatMissingData: cloudwatch.TreatMissingData.BREACHING,
      },
    );
  }

  // LLM spend: every completion logs cost_usd; alarm when a day's spend exceeds one day of the platform ceiling.
  const costFilters = [i.apiLogGroup, i.workerLogGroup].map(
    (logGroup, n) =>
      new logs.MetricFilter(scope, `LlmCostFilter${n === 0 ? 'Api' : 'Worker'}`, {
        logGroup,
        metricNamespace: METRIC_NAMESPACE,
        metricName: 'LlmCostUsd',
        filterPattern: logs.FilterPattern.stringValue('$.event', '=', 'llm_completion_success'),
        metricValue: '$.cost_usd',
      }),
  );
  add(
    'LlmDailyCost',
    'LLM spend over the last 24 hours exceeds one day of the platform monthly ceiling',
    costFilters[0].metric({ statistic: 'Sum', period: Duration.days(1) }),
    {
      threshold: DAILY_LLM_COST_THRESHOLD_USD,
      comparisonOperator: cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
      evaluationPeriods: 1,
      datapointsToAlarm: 1,
    },
  );

  for (const { service, desiredCount } of i.services) {
    if (desiredCount < 1) continue; // bootstrap: services intentionally run no tasks
    const name = service.node.id.toLowerCase();
    const id = `RunningTasks${service.node.id}`;
    add(
      id,
      `${name} running task count is below desired (${desiredCount})`,
      new cloudwatch.Metric({
        namespace: 'ECS/ContainerInsights',
        metricName: 'RunningTaskCount',
        dimensionsMap: { ClusterName: i.cluster.clusterName, ServiceName: service.serviceName },
        period: Duration.minutes(1),
        statistic: 'Minimum',
      }),
      {
        threshold: desiredCount,
        comparisonOperator: cloudwatch.ComparisonOperator.LESS_THAN_THRESHOLD,
        treatMissingData: cloudwatch.TreatMissingData.BREACHING,
      },
    );
  }
  return alarms;
}
