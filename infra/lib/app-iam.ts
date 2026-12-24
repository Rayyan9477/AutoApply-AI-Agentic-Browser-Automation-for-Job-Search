import * as iam from 'aws-cdk-lib/aws-iam';
import * as kms from 'aws-cdk-lib/aws-kms';
import { AppConfig } from './config';
import {
  BEDROCK_FALLBACK_MODEL_ID,
  BEDROCK_MODEL_ID,
  BEDROCK_PROFILE_ID,
  BEDROCK_US_PROFILE_REGIONS,
  filesBucketName,
  fromAddress,
  sesConfigurationSetArn,
} from './app-env';

export interface TaskPolicyInputs {
  readonly config: AppConfig;
  readonly dataKey: kms.IKey;
  /** The worker sends no user-facing mail by default but the app shares one mailer, so both get SES. */
  readonly allowSes: boolean;
}

/**
 * Least-privilege runtime permissions for the api and worker task roles.
 * Every statement names specific ARNs; the only `*` resources are the explicit denies.
 */
export function addTaskPolicies(role: iam.IRole, i: TaskPolicyInputs): void {
  const { config } = i;
  const profileArn = `arn:aws:bedrock:${config.region}:${config.account}:inference-profile/${BEDROCK_PROFILE_ID}`;

  role.addToPrincipalPolicy(
    new iam.PolicyStatement({
      sid: 'BedrockInferenceProfile',
      actions: ['bedrock:InvokeModel', 'bedrock:InvokeModelWithResponseStream'],
      resources: [profileArn],
    }),
  );
  // The profile fans out to foundation models in each destination region; only calls made through
  // this profile are allowed on those models.
  role.addToPrincipalPolicy(
    new iam.PolicyStatement({
      sid: 'BedrockFoundationModelViaProfile',
      actions: ['bedrock:InvokeModel', 'bedrock:InvokeModelWithResponseStream'],
      resources: BEDROCK_US_PROFILE_REGIONS.map((r) => `arn:aws:bedrock:${r}::foundation-model/${BEDROCK_MODEL_ID}`),
      conditions: { StringEquals: { 'bedrock:InferenceProfileArn': profileArn } },
    }),
  );
  role.addToPrincipalPolicy(
    new iam.PolicyStatement({
      sid: 'BedrockFallbackModel',
      actions: ['bedrock:InvokeModel', 'bedrock:InvokeModelWithResponseStream'],
      resources: [`arn:aws:bedrock:${config.region}::foundation-model/${BEDROCK_FALLBACK_MODEL_ID}`],
    }),
  );
  role.addToPrincipalPolicy(
    new iam.PolicyStatement({
      sid: 'DenyBedrockBearerAndMantle',
      effect: iam.Effect.DENY,
      actions: ['bedrock:CallWithBearerToken', 'bedrock-mantle:*'],
      resources: ['*'],
    }),
  );

  role.addToPrincipalPolicy(
    new iam.PolicyStatement({
      sid: 'FilesObjects',
      actions: ['s3:GetObject', 's3:PutObject', 's3:DeleteObject', 's3:AbortMultipartUpload'],
      resources: [`arn:aws:s3:::${filesBucketName(config)}/*`],
    }),
  );
  role.addToPrincipalPolicy(
    new iam.PolicyStatement({
      sid: 'FilesList',
      actions: ['s3:ListBucket'],
      resources: [`arn:aws:s3:::${filesBucketName(config)}`],
    }),
  );
  // One CMK serves S3 SSE-KMS and the KMS envelope secrets provider (GenerateDataKey and Decrypt).
  role.addToPrincipalPolicy(
    new iam.PolicyStatement({
      sid: 'DataKeyUse',
      actions: ['kms:GenerateDataKey', 'kms:Decrypt'],
      resources: [i.dataKey.keyArn],
    }),
  );

  if (i.allowSes) {
    role.addToPrincipalPolicy(
      new iam.PolicyStatement({
        sid: 'SesSend',
        actions: ['ses:SendEmail', 'ses:SendRawEmail'],
        // In the SES sandbox the recipient identity is authorised too, so any identity in this account
        // and region is allowed; the ses:FromAddress condition pins the sender.
        resources: [`arn:aws:ses:${config.region}:${config.account}:identity/*`, sesConfigurationSetArn(config)],
        conditions: { StringEquals: { 'ses:FromAddress': fromAddress(config) } },
      }),
    );
  }
}
