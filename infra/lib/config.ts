/**
 * Typed, read-only deployment configuration for AutoApply infra.
 *
 * Values come from cdk.json context (or `-c key=value`). No secrets, no AWS
 * lookups: synth must stay offline and reproducible.
 */

/** Fargate CPU architecture. ARM64 is ~20% cheaper; X86_64 is the fallback when arm64 images cannot be built locally. */
export type CpuArchitecture = 'ARM64' | 'X86_64';
export const CPU_ARCHITECTURES: readonly CpuArchitecture[] = ['ARM64', 'X86_64'];

/**
 * How DNS for the custom domain is managed. `none`: no custom domain. `route53`: a hosted zone in this account (records
 * and certificate validation are automatic). `manual`: DNS stays elsewhere (for example Namecheap); the owner adds the
 * records printed by scripts/dns-records.sh.
 */
export type DnsMode = 'none' | 'route53' | 'manual';

export interface AppConfig {
  readonly account: string;
  readonly region: string;
  /** Empty string means no custom domain (CloudFront default domain, SES single-address sandbox mode). */
  readonly domain: string;
  readonly hostedZoneId: string;
  readonly hostedZoneName: string;
  readonly appSubdomain: string;
  readonly sesSenderEmail: string;
  readonly alarmEmail: string;
  /**
   * ARN of an EXISTING Cost Explorer "AWS services" anomaly monitor. AWS allows one per account (not adjustable), so when
   * the account already has one, set this and the Base stack reuses it instead of creating a second (which fails).
   */
  readonly anomalyMonitorArn: string;
  readonly azIds: readonly string[];
  readonly azNames: readonly string[];
  readonly imageTag: string;
  /** When true, services are created with zero desired tasks (image not pushed yet). */
  readonly bootstrap: boolean;
  /** Fargate runtime platform and the docker platform deploy.sh builds (linux/arm64 or linux/amd64). */
  readonly cpuArchitecture: CpuArchitecture;
  readonly budgetMonthlyUsd: number;
  /**
   * Default CloudFront domain (xxxx.cloudfront.net). Only used when `domain` is empty: it is unknown until the Edge
   * stack exists, so the owner sets it after the first Edge deploy and redeploys the App stack.
   */
  readonly cloudfrontDomain: string;
  /** Regional id of the com.amazonaws.global.cloudfront.origin-facing managed prefix list (offline: no lookup). Optional. */
  readonly cloudfrontPrefixListId: string;
  /**
   * Id of the service-managed CloudFront-VPCOrigins-Service-SG. It only exists after the first Edge deploy, so the
   * owner sets it afterwards and redeploys Edge to tighten the ALB ingress. Optional.
   */
  readonly vpcOriginServiceSgId: string;
  /** Cloudflare Turnstile site key (public). Empty means CAPTCHA is not configured and no CAPTCHA env is injected. */
  readonly captchaSiteKey: string;
  /** Enforce CAPTCHA on public signup/reset endpoints. Requires captchaSiteKey. */
  readonly captchaRequired: boolean;
  readonly customDomain: boolean;
  readonly dnsMode: DnsMode;
  /** Public app hostname when a custom domain is used, otherwise undefined (CloudFront default domain). */
  readonly appHost: string | undefined;
}

/** Availability zone IDs in us-east-1 that support neither CloudFront VPC origins nor Fargate ARM64. */
export const FORBIDDEN_AZ_IDS: readonly string[] = ['use1-az3'];

export const NAME_PREFIX = 'autoapply-prod';

/** Managed prefix list com.amazonaws.global.cloudfront.origin-facing in us-east-1 (deploy.sh re-verifies it read-only). */
export const CLOUDFRONT_ORIGIN_FACING_PREFIX_LIST_US_EAST_1 = 'pl-3b927c52';

const ACCOUNT_RE = /^\d{12}$/;
const REGION_RE = /^[a-z]{2}-[a-z]+-\d$/;
const AZ_ID_RE = /^[a-z0-9]+-az\d+$/;
const AZ_NAME_RE = /^[a-z]{2}-[a-z]+-\d[a-z]$/;
const EMAIL_RE = /^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$/;
const HOSTNAME_RE = /^(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,}$/;
const DNS_LABEL_RE = /^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$/;
const IMAGE_TAG_RE = /^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$/;
const CF_DOMAIN_RE = /^[a-z0-9]+\.cloudfront\.net$/;
const PREFIX_LIST_RE = /^pl-[0-9a-f]{8,17}$/;
const SG_ID_RE = /^sg-[0-9a-f]{8,17}$/;
const CAPTCHA_SITE_KEY_RE = /^[A-Za-z0-9_-]{8,64}$/;
const ANOMALY_MONITOR_ARN_RE = /^arn:aws:ce::\d{12}:anomalymonitor\/[0-9a-f-]{36}$/;
const ZONE_ID_RE = /^Z[A-Z0-9]{5,31}$/;

export type ContextReader = (key: string) => unknown;

function str(read: ContextReader, key: string, fallback = ''): string {
  const v = read(key);
  if (v === undefined || v === null) return fallback;
  if (typeof v === 'number') return String(v);
  if (typeof v !== 'string') throw new Error(`context "${key}" must be a string`);
  return v.trim();
}

function list(read: ContextReader, key: string): string[] {
  let v: unknown = read(key);
  if (typeof v === 'string') {
    // `-c azIds='["a","b"]'` arrives as a string.
    try {
      v = JSON.parse(v);
    } catch {
      v = (v as string)
        .split(',')
        .map((s: string) => s.trim())
        .filter(Boolean);
    }
  }
  if (!Array.isArray(v) || v.some((x) => typeof x !== 'string')) {
    throw new Error(`context "${key}" must be a list of strings`);
  }
  return (v as string[]).map((s) => s.trim());
}

function bool(read: ContextReader, key: string, fallback: boolean): boolean {
  const v = read(key);
  if (v === undefined || v === null || v === '') return fallback;
  if (typeof v === 'boolean') return v;
  if (v === 'true') return true;
  if (v === 'false') return false;
  throw new Error(`context "${key}" must be true or false`);
}

function num(read: ContextReader, key: string, fallback: number): number {
  const v = read(key);
  if (v === undefined || v === null || v === '') return fallback;
  const n = typeof v === 'number' ? v : Number(v);
  if (!Number.isFinite(n) || n <= 0) throw new Error(`context "${key}" must be a positive number`);
  return n;
}

export function loadConfig(read: ContextReader): AppConfig {
  const account = str(read, 'account');
  if (!ACCOUNT_RE.test(account)) throw new Error('context "account" must be a 12-digit AWS account id');

  const region = str(read, 'region', 'us-east-1');
  if (!REGION_RE.test(region)) throw new Error('context "region" is not a valid AWS region');
  if (region !== 'us-east-1') {
    throw new Error('only us-east-1 is supported (CloudFront certs, Bedrock profile, AZ id guard)');
  }

  const azIds = list(read, 'azIds');
  const azNames = list(read, 'azNames');
  if (azIds.length < 2) throw new Error('context "azIds" needs at least 2 availability zone ids');
  for (const id of azIds) {
    if (!AZ_ID_RE.test(id)) throw new Error(`azId "${id}" is not a valid availability zone id`);
    if (FORBIDDEN_AZ_IDS.includes(id)) {
      throw new Error(
        `azId "${id}" is not allowed: it supports neither CloudFront VPC origins nor Fargate ARM64`,
      );
    }
  }
  if (new Set(azIds).size !== azIds.length) throw new Error('context "azIds" has duplicates');
  if (azNames.length !== azIds.length) {
    throw new Error('context "azNames" must have the same length as "azIds" (positional mapping)');
  }
  for (const n of azNames) {
    if (!n.startsWith(region) || !AZ_NAME_RE.test(n)) {
      throw new Error(`azName "${n}" is not a valid availability zone name in ${region}`);
    }
  }
  if (new Set(azNames).size !== azNames.length) throw new Error('context "azNames" has duplicates');

  const domain = str(read, 'domain').toLowerCase();
  const hostedZoneId = str(read, 'hostedZoneId');
  const hostedZoneName = str(read, 'hostedZoneName').toLowerCase();
  const sesSenderEmail = str(read, 'sesSenderEmail');
  const alarmEmail = str(read, 'alarmEmail');
  const appSubdomain = str(read, 'appSubdomain', 'app').toLowerCase();
  const imageTag = str(read, 'imageTag', 'bootstrap');
  const customDomain = domain !== '';

  if (!DNS_LABEL_RE.test(appSubdomain)) {
    throw new Error('context "appSubdomain" must be alphanumeric (hyphens allowed inside)');
  }
  if (!IMAGE_TAG_RE.test(imageTag)) throw new Error('context "imageTag" is not a valid image tag');

  const rawDnsMode = str(read, 'dnsMode').toLowerCase();
  if (rawDnsMode !== '' && rawDnsMode !== 'route53' && rawDnsMode !== 'manual') {
    throw new Error('context "dnsMode" must be route53 or manual (or empty)');
  }
  if (!customDomain && rawDnsMode !== '') throw new Error('context "dnsMode" requires "domain" to be set');
  const dnsMode: DnsMode = !customDomain ? 'none' : rawDnsMode === 'manual' ? 'manual' : 'route53';

  if (customDomain) {
    if (!HOSTNAME_RE.test(domain)) throw new Error('context "domain" is not a valid hostname');
    if (dnsMode === 'manual') {
      if (hostedZoneId !== '' || hostedZoneName !== '') {
        throw new Error('hostedZoneId/hostedZoneName must be empty when dnsMode is manual (DNS stays outside Route 53)');
      }
    } else {
      if (!ZONE_ID_RE.test(hostedZoneId)) {
        throw new Error(
          'context "hostedZoneId" is required (and must look like Z...) when domain is set; for DNS outside Route 53 set dnsMode=manual',
        );
      }
      if (!HOSTNAME_RE.test(hostedZoneName)) {
        throw new Error('context "hostedZoneName" is required when domain is set');
      }
      if (domain !== hostedZoneName && !domain.endsWith(`.${hostedZoneName}`)) {
        throw new Error('context "domain" must equal or be inside "hostedZoneName"');
      }
    }
    if (sesSenderEmail !== '' && !EMAIL_RE.test(sesSenderEmail)) {
      throw new Error('context "sesSenderEmail" is not a valid email address');
    }
  } else {
    if (hostedZoneId !== '' || hostedZoneName !== '') {
      throw new Error('hostedZoneId/hostedZoneName were given but domain is empty');
    }
    if (!EMAIL_RE.test(sesSenderEmail)) {
      throw new Error('context "sesSenderEmail" (a valid email) is required when domain is empty');
    }
  }
  if (alarmEmail !== '' && !EMAIL_RE.test(alarmEmail)) {
    throw new Error('context "alarmEmail" is not a valid email address');
  }

  const anomalyMonitorArn = str(read, 'anomalyMonitorArn');
  if (anomalyMonitorArn !== '' && !ANOMALY_MONITOR_ARN_RE.test(anomalyMonitorArn)) {
    throw new Error('context "anomalyMonitorArn" must look like arn:aws:ce::<account>:anomalymonitor/<uuid>');
  }

  const cloudfrontDomain = str(read, 'cloudfrontDomain').toLowerCase();
  if (cloudfrontDomain !== '' && !CF_DOMAIN_RE.test(cloudfrontDomain)) {
    throw new Error('context "cloudfrontDomain" must look like xxxx.cloudfront.net');
  }
  // Fixed, publicly documented AWS-managed id of com.amazonaws.global.cloudfront.origin-facing in us-east-1.
  const cloudfrontPrefixListId = str(read, 'cloudfrontPrefixListId', CLOUDFRONT_ORIGIN_FACING_PREFIX_LIST_US_EAST_1);
  if (cloudfrontPrefixListId !== '' && !PREFIX_LIST_RE.test(cloudfrontPrefixListId)) {
    throw new Error('context "cloudfrontPrefixListId" must look like pl-0123abcd');
  }

  const cpuArchitecture = str(read, 'cpuArchitecture', 'ARM64').toUpperCase();
  if (!(CPU_ARCHITECTURES as readonly string[]).includes(cpuArchitecture)) {
    throw new Error('context "cpuArchitecture" must be ARM64 or X86_64');
  }

  const vpcOriginServiceSgId = str(read, 'vpcOriginServiceSgId');
  if (vpcOriginServiceSgId !== '' && !SG_ID_RE.test(vpcOriginServiceSgId)) {
    throw new Error('context "vpcOriginServiceSgId" must look like sg-0123abcd');
  }

  const captchaSiteKey = str(read, 'captchaSiteKey');
  const captchaRequired = bool(read, 'captchaRequired', false);
  if (captchaSiteKey !== '' && !CAPTCHA_SITE_KEY_RE.test(captchaSiteKey)) {
    throw new Error('context "captchaSiteKey" must be 8-64 characters of letters, digits, hyphen or underscore');
  }
  if (captchaSiteKey.includes('REPLACE_ME')) throw new Error('context "captchaSiteKey" is still a placeholder');
  if (captchaRequired && captchaSiteKey === '') {
    throw new Error('context "captchaSiteKey" is required when captchaRequired is true');
  }

  return Object.freeze({
    account,
    region,
    domain,
    hostedZoneId,
    hostedZoneName,
    appSubdomain,
    sesSenderEmail,
    alarmEmail,
    anomalyMonitorArn,
    azIds: Object.freeze([...azIds]),
    azNames: Object.freeze([...azNames]),
    imageTag,
    bootstrap: bool(read, 'bootstrap', false),
    cpuArchitecture: cpuArchitecture as CpuArchitecture,
    budgetMonthlyUsd: num(read, 'budgetMonthlyUsd', 150),
    cloudfrontDomain,
    cloudfrontPrefixListId,
    vpcOriginServiceSgId,
    captchaSiteKey,
    captchaRequired,
    customDomain,
    dnsMode,
    appHost: customDomain ? `${appSubdomain}.${domain}` : undefined,
  });
}
