# AutoApply AI infrastructure (AWS CDK v2, TypeScript)

Last reviewed: 2026-12-09

Infrastructure for the invite-only private beta: ECS Fargate (`X86_64` per `cdk.json`; `ARM64` supported) running `api` and `worker` services behind CloudFront (with WAF) and an internal ALB (VPC origin), RDS PostgreSQL 16, ElastiCache Valkey, S3 (user files with SSE-KMS), SES, Secrets Manager, and KMS.
Stacks, in dependency order: `AutoApply-Prod-Base`, `AutoApply-Prod-Data`, `AutoApply-Prod-App`, `AutoApply-Prod-Edge`.
Deploys are manual (`scripts/deploy.sh`, `rollback.sh`, `preflight.sh`, `upload-spa.sh`, `set-secret.sh`, `create-invites.sh`, `dns-records.sh` for manual DNS; helpers `lib.sh`, `set-context.js`, `dns-records.js`; see `../docs/DEPLOY_AWS.md`). There is no CI/CD. Tests: jest suite, offline `cdk synth` clean with cdk-nag.

## Not yet deployed / pending

- **Live browser apply worker (paused 'Lane G'):** Not part of the current infra. A `browser-worker` image with Chromium, its ECS service, a locked-down egress security group, and Redis AUTH/TLS wiring for the browser worker are paused and omitted here (`BROWSER__LIVE_APPLY=false` in `lib/app-env.ts`, and `backend/app/config/settings.py` blocks enabling it in production until the A2+G isolation gate passes).
- **Owner prerequisites still pending:** Supply a deploy profile (`AWS_PROFILE`, IAM Identity Center / SSO), buy the domain (Namecheap, manual DNS), and set up SES (verify identity, request production access) and `alarmEmail`.

## Rules

- Synth and tests are offline: no `fromLookup`. Account, region, domain and AZ ids come from `cdk.json` context.
- Never put secrets in code or `cdk.json`. Secret values are created by CDK or set by the owner in Secrets Manager.
- Resource names start with `autoapply-prod-`, no em dashes, tags `Project=autoapply`, `Env=prod`.
- cdk-nag v3 (`AwsSolutionsChecks`) is a policy-validation plugin. Suppress with
  `Validations.of(construct).acknowledge({ id, reason })`; every suppression needs a reason.

## Context (`cdk.json`)

| key | meaning |
| --- | --- |
| `account`, `region` | target environment (`us-east-1` only) |
| `domain`, `hostedZoneId`, `hostedZoneName`, `appSubdomain` | empty `domain` = CloudFront default domain, no Route53/ACM. Set all three zone keys for a custom domain in Route 53 (`<appSubdomain>.<domain>`). For DNS kept elsewhere set `domain` + `dnsMode=manual` and leave the zone keys empty |
| `dnsMode` | empty (default: `route53` when `domain` is set, otherwise none), `route53`, or `manual`. `manual` (for example Namecheap): ACM certificate with DNS validation but no zone, SES domain identity with Easy DKIM 2048 and MAIL FROM `mail.<domain>`, and NO Route 53 records. The first deploy waits at the certificate until the validation CNAME is added; `scripts/dns-records.sh` prints every record to add (Type / Host / Value / TTL). Requires `domain`, forbids `hostedZoneId`/`hostedZoneName` |
| `sesSenderEmail` | required when `domain` is empty (single verified address, SES sandbox). `preflight.sh` FAILS on an empty, `.invalid` or `example.*` sender, so set a real mailbox you control before deploying. Unused when `domain` is set (mail is sent from `no-reply@<domain>`, replies go to `support@<domain>`) |
| `alarmEmail` | SNS alarm subscription email (optional in CDK schema, but `preflight.sh` fails when empty so budget, anomaly and health alarms reach a human) |
| `anomalyMonitorArn` | ARN of an existing Cost Explorer "AWS services" anomaly monitor (`arn:aws:ce::<ACCOUNT_ID>:anomalymonitor/<uuid>`). Optional; AWS allows one per account, so set this if the account already has one and `AutoApply-Prod-Base` reuses it |
| `azIds`, `azNames` | positional pairs. `use1-az3` is rejected (no VPC origin or Fargate ARM64 support). `azNames` are placeholders: `preflight.sh` (called by `deploy.sh`) verifies the name-to-id mapping for the account |
| `imageTag`, `bootstrap` | image tag to deploy; `bootstrap=true` creates services with zero tasks before the first image push |
| `budgetMonthlyUsd` | AWS Budgets threshold (default `150`) |
| `cpuArchitecture` | `X86_64` in `cdk.json` (this repo builds `linux/amd64`; `ARM64` stays supported and is the built-in default when the key is absent). Set it in `cdk.json` only: `scripts/deploy.sh` reads it to pick the Docker build platform. Switching replaces the task definitions |
| `cloudfrontDomain` | the `xxxx.cloudfront.net` domain of the Edge distribution, empty until Edge is deployed. While empty the app URL is a `.invalid` placeholder and prod boot refuses it; `deploy.sh` reads it from the Edge stack and passes it on (persist it in `cdk.json` for manual deploys) |
| `cloudfrontPrefixListId` | regional id of the `com.amazonaws.global.cloudfront.origin-facing` managed prefix list (`pl-3b927c52` in `us-east-1`; optional, verified read-only by `preflight.sh`) |
| `vpcOriginServiceSgId` | security group id of the service-managed `CloudFront-VPCOrigins-Service-SG` (empty until after the first Edge deploy; set it and redeploy Edge to tighten ALB ingress) |
| `captchaSiteKey` | Cloudflare Turnstile site key (8-64 chars). Empty (default) = CAPTCHA off and nothing injected. When set, the api task gets `CAPTCHA__SITE_KEY` and `CAPTCHA__SECRET_KEY` (from `autoapply/prod/captcha`, which the owner must fill first) |
| `captchaRequired` | `true` makes the api refuse to boot without the CAPTCHA secret. Requires `captchaSiteKey` |

Override on the CLI with `-c key=value` (lists as JSON: `-c 'azIds=["use1-az1","use1-az2"]'`).

## Local gates

```bash
npm ci
npx tsc --noEmit
npm test
npx cdk synth --quiet
```
