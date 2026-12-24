import { RemovalPolicy } from 'aws-cdk-lib';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as kms from 'aws-cdk-lib/aws-kms';
import * as logs from 'aws-cdk-lib/aws-logs';
import * as wafv2 from 'aws-cdk-lib/aws-wafv2';
import { Construct } from 'constructs';
import { NAME_PREFIX } from './config';

/** WAF log group names must start with aws-waf-logs-. */
export const WAF_LOG_GROUP_NAME = `aws-waf-logs-${NAME_PREFIX}`;
/** Auth endpoints under the stricter per-IP rate rule (refresh, ws-ticket and me fall under RateAll). */
export const RATE_AUTH_PATHS: readonly string[] = [
  '/api/v1/auth/login',
  '/api/v1/auth/register',
  '/api/v1/auth/forgot-password',
  '/api/v1/auth/reset-password',
  '/api/v1/auth/verify-email',
  '/api/v1/auth/resend-verification',
];
export const RATE_AUTH_LIMIT = 100;
export const RATE_ALL_LIMIT = 1000;
export const RATE_WINDOW_SECONDS = 300;

export interface EdgeWaf {
  readonly webAcl: wafv2.CfnWebACL;
  readonly logGroup: logs.LogGroup;
  readonly loggingConfiguration: wafv2.CfnLoggingConfiguration;
}

function visibility(name: string): wafv2.CfnWebACL.VisibilityConfigProperty {
  return { cloudWatchMetricsEnabled: true, sampledRequestsEnabled: true, metricName: name };
}

function managedGroup(name: string, priority: number): wafv2.CfnWebACL.RuleProperty {
  return {
    name,
    priority,
    // Count mode for the first week (spec): flip to `none: {}` once the logs show no false positives.
    overrideAction: { count: {} },
    statement: { managedRuleGroupStatement: { vendorName: 'AWS', name } },
    visibilityConfig: visibility(name),
  };
}

function uriStartsWith(path: string): wafv2.CfnWebACL.StatementProperty {
  return {
    byteMatchStatement: {
      searchString: path,
      fieldToMatch: { uriPath: {} },
      positionalConstraint: 'STARTS_WITH',
      textTransformations: [{ priority: 0, type: 'NONE' }],
    },
  };
}

/**
 * CLOUDFRONT-scope web ACL (must live in us-east-1) plus its logging configuration.
 * Default allow; rate rules block, the two managed groups only count. No Core Rule Set: its 8 KB body rule
 * would block resume uploads (body size is enforced by the app).
 */
export function createEdgeWaf(scope: Construct, region: string, account: string, dataKey: kms.IKey): EdgeWaf {
  const webAcl = new wafv2.CfnWebACL(scope, 'WebAcl', {
    name: `${NAME_PREFIX}-edge`,
    description: 'AutoApply prod edge ACL, per-IP rate limits and managed groups in count mode',
    scope: 'CLOUDFRONT',
    defaultAction: { allow: {} },
    visibilityConfig: visibility(`${NAME_PREFIX}-edge`),
    rules: [
      {
        name: 'RateAuth',
        priority: 0,
        action: { block: {} },
        statement: {
          rateBasedStatement: {
            limit: RATE_AUTH_LIMIT,
            evaluationWindowSec: RATE_WINDOW_SECONDS,
            aggregateKeyType: 'IP',
            scopeDownStatement: { orStatement: { statements: RATE_AUTH_PATHS.map(uriStartsWith) } },
          },
        },
        visibilityConfig: visibility('RateAuth'),
      },
      {
        name: 'RateAll',
        priority: 1,
        action: { block: {} },
        statement: {
          rateBasedStatement: { limit: RATE_ALL_LIMIT, evaluationWindowSec: RATE_WINDOW_SECONDS, aggregateKeyType: 'IP' },
        },
        visibilityConfig: visibility('RateAll'),
      },
      managedGroup('AWSManagedRulesAmazonIpReputationList', 10),
      managedGroup('AWSManagedRulesKnownBadInputsRuleSet', 11),
    ],
  });

  // The CMK must let CloudWatch Logs encrypt this group (the App stack covers only /autoapply-prod/*).
  const logGroupArn = `arn:aws:logs:${region}:${account}:log-group:${WAF_LOG_GROUP_NAME}`;
  if (dataKey instanceof kms.Key) {
    dataKey.addToResourcePolicy(
      new iam.PolicyStatement({
        sid: 'AllowCloudWatchLogsWafGroup',
        principals: [new iam.ServicePrincipal(`logs.${region}.amazonaws.com`)],
        actions: ['kms:Encrypt*', 'kms:Decrypt*', 'kms:ReEncrypt*', 'kms:GenerateDataKey*', 'kms:Describe*'],
        resources: ['*'],
        conditions: { ArnLike: { 'kms:EncryptionContext:aws:logs:arn': logGroupArn } },
      }),
    );
  }
  const logGroup = new logs.LogGroup(scope, 'WafLogs', {
    logGroupName: WAF_LOG_GROUP_NAME,
    retention: logs.RetentionDays.TWO_WEEKS,
    encryptionKey: dataKey,
    removalPolicy: RemovalPolicy.RETAIN_ON_UPDATE_OR_DELETE,
  });

  const loggingConfiguration = new wafv2.CfnLoggingConfiguration(scope, 'WafLogging', {
    resourceArn: webAcl.attrArn,
    logDestinationConfigs: [logGroupArn],
    // Reset tokens travel in query strings: never log them. Credentials in headers are dropped as well.
    redactedFields: [
      { queryString: {} },
      { singleHeader: { Name: 'authorization' } },
      { singleHeader: { Name: 'cookie' } },
    ],
    // Keep only BLOCK and COUNT decisions (the rest is noise and cost).
    loggingFilter: {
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
  loggingConfiguration.node.addDependency(logGroup);
  return { webAcl, logGroup, loggingConfiguration };
}
