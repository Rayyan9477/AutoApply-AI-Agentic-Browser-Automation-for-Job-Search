import { Duration, RemovalPolicy } from 'aws-cdk-lib';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as kms from 'aws-cdk-lib/aws-kms';
import * as route53 from 'aws-cdk-lib/aws-route53';
import * as ses from 'aws-cdk-lib/aws-ses';
import * as sns from 'aws-cdk-lib/aws-sns';
import { Construct } from 'constructs';
import { SES_CONFIGURATION_SET } from './app-env';
import { AppConfig, NAME_PREFIX } from './config';

export interface EdgeSes {
  readonly identity: ses.EmailIdentity;
  readonly configurationSet: ses.ConfigurationSet;
  readonly eventsTopic: sns.Topic;
}

export interface EdgeSesInputs {
  readonly config: AppConfig;
  readonly dataKey: kms.IKey;
  /** Present only with dnsMode=route53. */
  readonly hostedZone?: route53.IHostedZone;
}

/** The MAIL FROM host SES sends bounces to (a subdomain of the sending domain). */
export function mailFromDomain(domain: string): string {
  return `mail.${domain}`;
}

/**
 * SES for password-reset and notification mail.
 * Custom-domain mode: domain identity with Easy DKIM, custom MAIL FROM (MX + SPF) and a DMARC record.
 * Default mode: a single email identity (the owner clicks the verification mail; SES sandbox).
 * Either way there is one configuration set with bounce and complaint events published to SNS.
 */
export function createEdgeSes(scope: Construct, i: EdgeSesInputs): EdgeSes {
  const { config } = i;

  // Bounce and complaint events: a CMK-encrypted topic that SES may publish to.
  const eventsTopic = new sns.Topic(scope, 'SesEventsTopic', {
    topicName: `${NAME_PREFIX}-ses-events`,
    masterKey: i.dataKey,
    enforceSSL: true,
  });
  if (i.dataKey instanceof kms.Key) {
    i.dataKey.addToResourcePolicy(
      new iam.PolicyStatement({
        sid: 'AllowSesPublishEvents',
        principals: [new iam.ServicePrincipal('ses.amazonaws.com')],
        actions: ['kms:GenerateDataKey*', 'kms:Decrypt'],
        resources: ['*'],
        conditions: { StringEquals: { 'aws:SourceAccount': config.account } },
      }),
    );
  }
  eventsTopic.addToResourcePolicy(
    new iam.PolicyStatement({
      sid: 'AllowSesPublish',
      principals: [new iam.ServicePrincipal('ses.amazonaws.com')],
      actions: ['sns:Publish'],
      resources: [eventsTopic.topicArn],
      conditions: { StringEquals: { 'aws:SourceAccount': config.account } },
    }),
  );

  const configurationSet = new ses.ConfigurationSet(scope, 'ConfigurationSet', {
    configurationSetName: SES_CONFIGURATION_SET,
    tlsPolicy: ses.ConfigurationSetTlsPolicy.REQUIRE,
    reputationMetrics: true,
    suppressionReasons: ses.SuppressionReasons.BOUNCES_AND_COMPLAINTS,
  });
  configurationSet.addEventDestination('BounceComplaint', {
    destination: ses.EventDestination.snsTopic(eventsTopic),
    events: [ses.EmailSendingEvent.BOUNCE, ses.EmailSendingEvent.COMPLAINT],
  });

  if (!config.customDomain) {
    const identity = new ses.EmailIdentity(scope, 'Identity', {
      identity: ses.Identity.email(config.sesSenderEmail),
      configurationSet,
    });
    identity.applyRemovalPolicy(RemovalPolicy.RETAIN_ON_UPDATE_OR_DELETE);
    return { identity, configurationSet, eventsTopic };
  }

  const zone = i.hostedZone;
  if (config.dnsMode === 'route53' && zone === undefined) throw new Error('route53 SES needs the hosted zone');
  const mailFrom = mailFromDomain(config.domain);
  const identity = new ses.EmailIdentity(scope, 'Identity', {
    identity: ses.Identity.domain(config.domain),
    configurationSet,
    dkimSigning: true,
    dkimIdentity: ses.DkimIdentity.easyDkim(ses.EasyDkimSigningKeyLength.RSA_2048_BIT),
    mailFromDomain: mailFrom,
    mailFromBehaviorOnMxFailure: ses.MailFromBehaviorOnMxFailure.USE_DEFAULT_VALUE,
  });
  identity.applyRemovalPolicy(RemovalPolicy.RETAIN_ON_UPDATE_OR_DELETE);
  // Manual DNS: the identity is created with Easy DKIM and MAIL FROM, but no records are written;
  // scripts/dns-records.sh lists the DKIM CNAMEs, MAIL FROM MX/SPF, root SPF and DMARC for the owner to add.
  if (zone === undefined) return { identity, configurationSet, eventsTopic };

  // Easy DKIM: three CNAMEs. The zone may be the parent of `domain`, so records are written explicitly.
  const dkim: Array<[string, string]> = [
    [identity.dkimDnsTokenName1, identity.dkimDnsTokenValue1],
    [identity.dkimDnsTokenName2, identity.dkimDnsTokenValue2],
    [identity.dkimDnsTokenName3, identity.dkimDnsTokenValue3],
  ];
  dkim.forEach(([name, value], idx) => {
    new route53.CnameRecord(scope, `DkimCname${idx + 1}`, {
      zone,
      recordName: name,
      domainName: value,
      ttl: Duration.hours(1),
    });
  });
  new route53.MxRecord(scope, 'MailFromMx', {
    zone,
    recordName: mailFrom,
    values: [{ priority: 10, hostName: `feedback-smtp.${config.region}.amazonses.com` }],
    ttl: Duration.hours(1),
  });
  new route53.TxtRecord(scope, 'MailFromSpf', {
    zone,
    recordName: mailFrom,
    values: ['v=spf1 include:amazonses.com ~all'],
    ttl: Duration.hours(1),
  });
  // DMARC: quarantine; aggregate reports go to the owner's alarm address when one is set.
  const rua = config.alarmEmail !== '' ? `; rua=mailto:${config.alarmEmail}` : '';
  new route53.TxtRecord(scope, 'Dmarc', {
    zone,
    recordName: `_dmarc.${config.domain}`,
    values: [`v=DMARC1; p=quarantine${rua}`],
    ttl: Duration.hours(1),
  });
  return { identity, configurationSet, eventsTopic };
}
