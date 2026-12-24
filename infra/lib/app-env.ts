import { AppConfig, NAME_PREFIX } from './config';

/** Name of the SES configuration set (created by the Edge stack, referenced here by name and ARN). */
export const SES_CONFIGURATION_SET = NAME_PREFIX;
/** Custom header set by the CloudFront Function (edge functions may not add X-Forwarded-Proto). Keep in sync with edge-stack. */
export const PROTO_HEADER = 'x-autoapply-proto';
export const DB_APP_USERNAME = 'autoapply_app';
export const TERMS_VERSION = '2026-11-30';
export const BEDROCK_PROFILE_ID = 'us.anthropic.claude-sonnet-4-6';
export const BEDROCK_MODEL_ID = 'anthropic.claude-sonnet-4-6';
export const BEDROCK_FALLBACK_MODEL_ID = 'google.gemma-3-27b-it';
/** Destination regions of the US geo profile when called from us-east-1 (Bedrock model card, Regional Availability). */
export const BEDROCK_US_PROFILE_REGIONS: readonly string[] = ['us-east-1', 'us-east-2', 'us-west-2'];

/** Deterministic name of the files bucket created by the Base stack (a literal keeps IAM ARNs token-free). */
export function filesBucketName(config: AppConfig): string {
  return `${NAME_PREFIX}-files-${config.account}`;
}

/** Host that users reach the app on. Falls back to a clearly invalid placeholder until the CloudFront domain is known. */
export function publicHost(config: AppConfig): string {
  return config.appHost ?? (config.cloudfrontDomain !== '' ? config.cloudfrontDomain : 'pending-cloudfront-domain.invalid');
}

/** Address mail is sent from: a no-reply on the domain, or the single verified sandbox address. */
export function fromAddress(config: AppConfig): string {
  return config.customDomain ? `no-reply@${config.domain}` : config.sesSenderEmail;
}

export function supportAddress(config: AppConfig): string {
  return config.customDomain ? `support@${config.domain}` : config.sesSenderEmail;
}

/** ARN of the SES identity the app sends from. */
export function sesIdentityArn(config: AppConfig): string {
  const identity = config.customDomain ? config.domain : config.sesSenderEmail;
  return `arn:aws:ses:${config.region}:${config.account}:identity/${identity}`;
}

export function sesConfigurationSetArn(config: AppConfig): string {
  return `arn:aws:ses:${config.region}:${config.account}:configuration-set/${SES_CONFIGURATION_SET}`;
}

export interface AppEnvInputs {
  readonly config: AppConfig;
  readonly dbHost: string;
  readonly redisHost: string;
  readonly dataKeyArn: string;
  readonly vpcCidr: string;
}

/**
 * Plain (non-secret) environment shared by the api, worker, migrate and dbbootstrap containers.
 * Names are the app's pydantic-settings contract (nested delimiter "__"); list values must be JSON.
 */
export function buildAppEnv(i: AppEnvInputs): Record<string, string> {
  const { config } = i;
  const host = publicHost(config);
  return {
    ENVIRONMENT: 'production',
    REGISTRATION_MODE: 'invite',
    AUTH__REQUIRE_EMAIL_VERIFICATION: 'true',
    LOG_LEVEL: 'INFO',
    DB__HOST: i.dbHost,
    DB__PORT: '5432',
    DB__NAME: 'autoapply',
    DB__USERNAME: DB_APP_USERNAME,
    DB__SSL_MODE: 'verify-full',
    DB__SSL_CA_FILE: '/etc/ssl/rds/global-bundle.pem',
    REDIS__HOST: i.redisHost,
    REDIS__PORT: '6379',
    REDIS__TLS: 'true',
    PROXY__MODE: 'cloudfront',
    PROXY__PROTO_HEADER: PROTO_HEADER,
    PROXY__TRUSTED_CIDRS: JSON.stringify([i.vpcCidr]),
    EMAIL__PROVIDER: 'ses',
    EMAIL__SES_REGION: config.region,
    EMAIL__SES_CONFIGURATION_SET: SES_CONFIGURATION_SET,
    EMAIL__FROM_ADDRESS: fromAddress(config),
    EMAIL__FRONTEND_BASE_URL: `https://${host}`,
    SECRETS__PROVIDER: 'kms',
    SECRETS__KMS_KEY_ID: i.dataKeyArn,
    SECRETS__KMS_REGION: config.region,
    STORAGE__PROVIDER: 's3',
    STORAGE__BUCKET: filesBucketName(config),
    STORAGE__REGION: config.region,
    STORAGE__KMS_KEY_ID: i.dataKeyArn,
    STORAGE__SSE: 'aws:kms',
    FEATURES__BOARD_SEARCH: 'false',
    FEATURES__SESSION_IMPORT: 'false',
    BROWSER__LIVE_APPLY: 'false',
    LLM__PREFERRED_PROVIDER: 'bedrock',
    LLM__DEFAULT_MODEL: `bedrock/${BEDROCK_PROFILE_ID}`,
    // The app default lists a Mantle model first; Mantle is denied by IAM, so pin the fallback chain explicitly.
    LLM__FALLBACK_PROVIDERS: JSON.stringify([`bedrock/${BEDROCK_FALLBACK_MODEL_ID}`]),
    LLM__BEDROCK_REGION: config.region,
    LLM__USER_MONTHLY_BUDGET_USD: '2',
    LLM__PLATFORM_MONTHLY_BUDGET_USD: '50',
    EXA__DAILY_SEARCHES_PER_USER: '25',
    SUPPORT_EMAIL: supportAddress(config),
    LEGAL__TERMS_VERSION: TERMS_VERSION,
    // browser-use telemetry and cloud sync off (names from backend/app/observability/browser_env.py).
    ANONYMIZED_TELEMETRY: 'false',
    BROWSER_USE_CLOUD_SYNC: 'false',
    CORS_ORIGINS: JSON.stringify([`https://${host}`]),
  };
}

/**
 * CAPTCHA (Cloudflare Turnstile) env, api container only. The app's production gate rejects a site key
 * without a secret and the reverse, so nothing at all is injected until a site key is configured (the
 * default deploy boots with CAPTCHA disabled). The secret itself is injected as an ECS secret by AppStack
 * under the same condition, which keeps the pair consistent.
 */
export function buildCaptchaEnv(config: AppConfig): Record<string, string> {
  if (config.captchaSiteKey === '') return {};
  return {
    CAPTCHA__SITE_KEY: config.captchaSiteKey,
    CAPTCHA__REQUIRED: config.captchaRequired ? 'true' : 'false',
  };
}

/**
 * Extra plain env for the api container only. The 1 GiB api task also runs request handling, so only one
 * sandboxed résumé parse (child address-space cap PARSER__MAX_CHILD_MEMORY_BYTES) may run at a time.
 */
export function buildApiEnv(): Record<string, string> {
  return { PARSER__MAX_CONCURRENCY: '1' };
}
