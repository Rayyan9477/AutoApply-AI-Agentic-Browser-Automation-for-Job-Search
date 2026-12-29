/**
 * Terms of Service and Privacy Policy text. DRAFT pending legal review.
 * Set LEGAL_IS_PLACEHOLDER to false only after the operator name and domain are filled in,
 * a lawyer has reviewed every item in LEGAL_REVIEW_NOTES, and LEGAL__TERMS_VERSION is bumped.
 */
export const LEGAL_IS_PLACEHOLDER = true;

/** Date the final text was published. Replace before launch (bracketed while the text is a draft). */
export const LEGAL_LAST_UPDATED = '[YYYY-MM-DD]';

export const DRAFT_LEGAL_BANNER = 'Draft pending legal review';

/** Single source of truth for who operates the service. Replace the bracketed values before launch. */
export const LEGAL_OPERATOR = {
  name: '[Operator full legal name]',
  country: 'Pakistan',
  contactEmail: 'support@[domain]',
} as const;

export interface LegalSection {
  id: string;
  title: string;
  body: string[];
}

const OP = LEGAL_OPERATOR.name;
const EMAIL = LEGAL_OPERATOR.contactEmail;

/** Items for the lawyer. Not rendered to users. */
export const LEGAL_REVIEW_NOTES: string[] = [
  'Operator is an individual developer; confirm the correct legal capacity, registered address (if any) and whether a business registration is needed before charging users.',
  'Governing law and courts of Pakistan: confirm enforceability against consumers in the EU/UK/US and whether mandatory local consumer law overrides the choice of law or venue.',
  'Pakistan has no comprehensive data-protection statute in force at the time of drafting (a Personal Data Protection Bill has been proposed). Confirm current status and what the Prevention of Electronic Crimes Act 2016 requires of the operator.',
  'GDPR / UK GDPR: confirm whether the operator is subject to them (Art. 3(2)), whether an EU/UK representative (Art. 27) is needed, and whether the stated legal bases are right.',
  'International transfers: data is stored and processed in AWS us-east-1 (USA). Confirm the transfer mechanism (AWS DPA with Standard Contractual Clauses, UK Addendum) and whether users must be told more.',
  'Sub-processors: confirm AWS, Amazon Bedrock (Anthropic Claude models), Amazon SES and Exa data-processing terms, and each vendor retention and model-training terms for API data.',
  'Exa receives the free-text search query the user types plus location; users could type personal data into it. Confirm Exa retention and no-training terms for API queries.',
  'The app has no self-service account recovery during the 30-day grace period; confirm whether to promise any recovery by request.',
  'Retention of copies after deletion is stated from the current infrastructure settings: RDS automated backups 7 days; noncurrent versions of deleted files in S3 90 days (the backend deletes objects without version ids, so deleted files remain recoverable); app logs 30 days; WAF logs with client IPs 14 days; RDS logs 90 days; S3 server access logs 365 days. Confirm these figures are acceptable and re-check them if the infrastructure changes. If true permanent deletion is required, the backend needs versioned deletes.',
  'LLM usage records (token counts, model, cost, purpose, status, error text) are NOT removed by the retention job; they are removed only at account purge. Confirm this is acceptable or add a retention window.',
  'Logs: application logs may contain email addresses and IP addresses; the 30-day CloudWatch retention is stated in the policy. Confirm it is acceptable.',
  'Turnstile (Cloudflare) is currently disabled; if enabled, Cloudflare becomes a sub-processor and the privacy text below must be treated as active.',
  'Limitation of liability, indemnity and disclaimers: confirm they are valid under the governing law and for consumers in the users jurisdictions.',
  'Age limit 18+: confirm this is sufficient given the age attestation recorded at signup.',
  'Breach notification: the operator commits to notify affected users without undue delay; confirm the timeframe wording (GDPR Art. 33/34 is 72 hours to the regulator).',
  'Terms version and re-acceptance: bump LEGAL__TERMS_VERSION when the text changes materially so users are asked to re-accept.',
  'Invitation records keep the invited email address (invite_codes.bound_email) and are not removed by account purge; the retention text discloses this. Confirm that is acceptable or change the backend to clear it on purge.',
  'Legal bases: the policy states that no processing relies on consent. Confirm. Terms acceptance is treated as contract and the age confirmation as an eligibility check.',
  'Bedrock cross-region inference profile (us-east-1, us-east-2, us-west-2) and the Google Gemma fallback model are disclosed; confirm the AWS terms for the fallback model and update the text if the model configuration changes.',
  'Domain and support email are unknown at drafting time; replace support@[domain] and the operator name.',
];

export const TERMS_SECTIONS: LegalSection[] = [
  {
    id: 'agreement',
    title: 'Agreement and Operator',
    body: [
      `These Terms of Service govern your use of AutoApply AI (the "Service"). The Service is operated by ${OP}, an individual developer based in ${LEGAL_OPERATOR.country} ("we", "us"). Contact: ${EMAIL}.`,
      'The Service is a private, invite-only beta. By creating an account or using the Service you agree to these Terms and confirm you have read the Privacy Policy. If you do not agree, do not use the Service.',
    ],
  },
  {
    id: 'eligibility',
    title: 'Eligibility, Invitations and Accounts (18+)',
    body: [
      'You must be at least 18 years old. When you register you confirm your age and accept these Terms; we record the time and the version you accepted.',
      'Registration requires a valid invitation code and a verified email address. Invitation codes are personal to you and must not be shared or sold.',
      'Keep your password confidential. You are responsible for activity under your account. Tell us promptly at the contact address if you suspect unauthorised access.',
      'We may suspend or end access to a beta account, with or without notice, if you breach these Terms, if we suspect abuse, or if we end the beta.',
    ],
  },
  {
    id: 'the-service',
    title: 'What the Service Does',
    body: [
      'The Service helps you search for jobs, store résumés, compare them with job descriptions using match scoring, produce tailored résumé and cover-letter drafts, and track applications and notes.',
      'In this version the Service does not submit applications for you. You apply yourself on the employer or job-site pages and then record the result in the Service.',
      'Features may change, be limited or be removed during the beta. We may apply usage limits, including limits on AI usage per account.',
    ],
  },
  {
    id: 'ai-output',
    title: 'AI-Generated Output Disclaimer',
    body: [
      'Match scores, keyword suggestions, tailored résumés and cover letters are produced by AI models and automated scoring. They can be wrong, incomplete, outdated or misleading, and may state things about you that are not true.',
      'You must read and correct all output before you use it. Do not submit anything that you have not checked against your real history and qualifications.',
      'We do not guarantee any score, interview, job offer or other outcome.',
    ],
  },
  {
    id: 'user-responsibility',
    title: 'Your Responsibility for Content and Applications',
    body: [
      'You are solely responsible for the content you upload or enter (résumés, notes, profile answers), for its accuracy and for having the right to use it.',
      'You are solely responsible for every application you submit to a third-party employer or job site, and for complying with that employer\'s and site\'s terms of use. We are not a party to your dealings with employers.',
      'Do not rely on the Service for legal, immigration, career or financial advice.',
    ],
  },
  {
    id: 'third-party-listings',
    title: 'Third-Party Job Listings and Sites',
    body: [
      'Job postings and links shown in the Service come from third parties. We do not verify employers or postings, do not endorse them, and are not responsible for their accuracy, availability or the employer\'s conduct. Postings can be inaccurate, expired or fraudulent.',
      'Be cautious of postings that ask you for payment or for sensitive personal data such as bank or identity document details.',
    ],
  },
  {
    id: 'acceptable-use',
    title: 'Acceptable Use Policy',
    body: [
      'You must not: apply or create content on behalf of another person without their authority; submit false, fabricated or misleading credentials, employment history or qualifications; upload content you have no right to upload, or that is unlawful, defamatory or malware.',
      'You must not: send spam or bulk, repetitive applications; scrape, crawl or reverse engineer the Service; bypass rate limits, usage limits, invitation requirements or security controls; probe or attack the Service or other users\' accounts; share your account or invitation code; use the Service to harass or discriminate.',
      'You must not use the Service to breach the terms of any job board or employer site, including their rules on automation, and you must not provide third-party site credentials or session cookies where the Service has not asked for them.',
      'We may remove content, apply limits or suspend accounts that breach this policy. Serious or unlawful abuse may be reported to the authorities.',
    ],
  },
  {
    id: 'your-content',
    title: 'Your Content and Our Licence',
    body: [
      'You keep ownership of the content you provide. You grant us a limited, non-exclusive licence to store, process and display it, and to send it to our service providers (see the Privacy Policy), solely to run the Service for you.',
      'We do not use your résumés or other content to train AI models and we do not sell your data.',
      'The Service software, design and branding belong to the operator. You may not copy or resell them.',
    ],
  },
  {
    id: 'availability',
    title: 'Beta Status, No Warranty and Availability',
    body: [
      'The Service is a beta provided "as is" and "as available", without warranties of any kind, express or implied, including fitness for a particular purpose, accuracy, non-infringement and uninterrupted or error-free operation, to the extent permitted by law.',
      'We may change, interrupt or discontinue the Service at any time. Keep your own copies of important documents; you can download your data from Settings ("Download my data").',
    ],
  },
  {
    id: 'liability',
    title: 'Limitation of Liability and Indemnity',
    body: [
      'To the extent permitted by law, we are not liable for indirect, incidental, special or consequential loss, or for loss of employment opportunities, income, profits, data or goodwill, arising from your use of the Service or from AI output.',
      'To the extent permitted by law, our total liability for any claim relating to the Service is limited to the amount you paid us for the Service in the 12 months before the claim (which is zero during the free beta).',
      'Nothing in these Terms excludes liability that cannot be excluded by law, such as liability for fraud or for death or personal injury caused by negligence.',
      'You agree to indemnify us against claims, losses and costs arising from your content, your breach of these Terms or your breach of a third party\'s terms or rights, to the extent permitted by law.',
    ],
  },
  {
    id: 'termination',
    title: 'Termination and Account Deletion',
    body: [
      'You can stop using the Service at any time and can delete your account in Settings. Deletion is described in the Privacy Policy (permanent purge after a 30-day grace period).',
      'We may suspend or terminate your access under the Eligibility and Acceptable Use sections. Sections that by nature should survive termination (disclaimers, liability, governing law) will survive.',
      'If we end your access or the beta, we will give reasonable notice where practical so you can download your data, and we will then delete it as described in the Privacy Policy.',
    ],
  },
  {
    id: 'changes',
    title: 'Changes to These Terms',
    body: [
      'We may update these Terms. Each published version has a version identifier, shown at the top of this page. If a change is material we will ask you to review and accept the new version before you continue using the Service.',
      'If you do not accept a new version you may stop using the Service and delete your account.',
    ],
  },
  {
    id: 'general',
    title: 'General',
    body: [
      'If a provision of these Terms is unenforceable, the rest remains in effect. These Terms and the Privacy Policy are the entire agreement between you and us about the Service.',
      'You may not assign these Terms. We may assign them if the Service is transferred to another operator. A failure to enforce a provision is not a waiver of it.',
    ],
  },
  {
    id: 'governing-law',
    title: 'Governing Law, Disputes and Contact',
    body: [
      `These Terms are governed by the laws of ${LEGAL_OPERATOR.country}. The courts of ${LEGAL_OPERATOR.country} have jurisdiction over disputes, without affecting any mandatory consumer rights you have under the law of the country where you live.`,
      `Questions, notices and complaints: ${OP}, ${EMAIL}.`,
    ],
  },
];

export const PRIVACY_SECTIONS: LegalSection[] = [
  {
    id: 'controller',
    title: 'Who We Are',
    body: [
      `The controller of your personal data is ${OP}, an individual developer based in ${LEGAL_OPERATOR.country}, operating AutoApply AI as a private invite-only beta. Contact for all privacy requests: ${EMAIL}.`,
    ],
  },
  {
    id: 'data-inventory',
    title: 'Data We Collect',
    body: [
      'Account data: email address, name, password (stored only as an Argon2id hash), invitation code used, the time you verified your email, the time you accepted the Terms and which version, and your age confirmation.',
      'Content you provide: résumé files and the text extracted from them, profile and candidate details, preferences and settings, notes on applications, and any API keys you choose to store (stored encrypted).',
      'Job data: job search queries and results, saved or manually added jobs, applications and their current status and dates, and AI-generated outputs such as match scores, tailored résumés and cover letters.',
      'AI usage records: for each AI request we record the model, purpose, token counts, estimated cost, latency, status and any error text. These records are used to enforce usage limits and monitor cost.',
      'Technical data: IP address and request metadata, used for rate limiting and security (a hashed form of your email is used for login lockout); and server logs that may include your email address, IP address and request details. Refresh-token records (hashed) are kept for sign-in sessions.',
    ],
  },
  {
    id: 'purposes',
    title: 'How We Use Your Data and Legal Bases',
    body: [
      'To provide the Service (contract): create and secure your account, store your documents, search for jobs, score matches, generate tailored documents and cover letters, track applications, send verification and password-reset emails.',
      'To keep the Service secure and sustainable (legitimate interests): rate limiting, login lockout, abuse prevention, fraud and error detection, cost and usage limits, debugging and logs.',
      'To meet legal obligations and to respond to your requests, including export and deletion.',
      'We do not rely on consent for any processing in this version. If we add a feature that needs consent, we will ask for it separately and you can withdraw it at any time.',
      'We do not sell personal data, do not use it for advertising, and do not use your content to train AI models. We make no decisions with legal effect about you; AI output is advisory and you review it.',
    ],
  },
  {
    id: 'subprocessors',
    title: 'Service Providers (Sub-processors)',
    body: [
      'Amazon Web Services (USA, region us-east-1): hosting, database, cache, file storage (encrypted), email delivery (Amazon SES), secrets and key management.',
      'Amazon Bedrock (AWS, United States): when you use AI features (tailored résumés, résumé optimisation, cover letters), your résumé text, profile details, job descriptions and related prompts are sent to Anthropic Claude models through a US cross-region inference profile, which may process the request in AWS us-east-1, us-east-2 or us-west-2. If that model is unavailable, a fallback model (Google Gemma, hosted by AWS on Bedrock) is used. Under the AWS service terms, Bedrock does not use inputs or outputs to train models or share them with model providers.',
      'Exa (exa.ai): receives job search queries (for example job title and location terms) to find public job postings. We do not intentionally send your résumé to Exa.',
      'Cloudflare Turnstile: used for bot protection on signup, password reset and resending the verification email, only if it is enabled; if enabled, your IP address and browser signals are sent to Cloudflare.',
      'We do not use analytics or advertising providers. We may disclose data where required by law.',
    ],
  },
  {
    id: 'transfers',
    title: 'International Data Transfers',
    body: [
      `Your data is stored in AWS us-east-1 and processed in AWS regions in the United States, and the operator is in ${LEGAL_OPERATOR.country}. If you are in the EU, EEA, UK or elsewhere, your data is therefore transferred internationally. Where required we rely on appropriate safeguards such as the Standard Contractual Clauses included in the AWS data processing terms.`,
    ],
  },
  {
    id: 'retention',
    title: 'How Long We Keep Data',
    body: [
      'Account data, résumés, jobs, applications, notes, cover letters and AI usage records are kept while your account is active.',
      'Deleting your account signs you out everywhere immediately and revokes tokens. Your account is then scheduled for permanent deletion: a daily job deletes your records and stored files from our live systems once 30 days have passed.',
      'Automatic clean-up: automation run trajectories are deleted after 90 days and their screenshots after 30 days; used or expired email-verification and password-reset tokens after 7 days; and expired or revoked sign-in tokens after 30 days.',
      'Copies can remain for a limited time after deletion: database backups up to 7 days; earlier versions of deleted files in encrypted storage up to 90 days; application logs 30 days; firewall logs (which contain IP addresses) 14 days; database logs 90 days; storage access logs (which reference internal account IDs, not file contents) up to 365 days. These copies are not used and expire automatically.',
      'The email address an invitation was issued to is kept with the invitation record for audit and is not removed when your account is deleted.',
    ],
  },
  {
    id: 'rights',
    title: 'Your Rights',
    body: [
      'Access and portability: use "Download my data" in Settings for an export of your data and files.',
      'Correction: edit your profile, résumés and settings in the Service, or ask us to correct data.',
      'Deletion: delete your account in Settings; see How Long We Keep Data.',
      'Objection and restriction: you may object to processing based on legitimate interests or ask us to restrict it. Contact us at the address below.',
      'If you are in the EU, EEA or UK, you have rights under the GDPR or UK GDPR including access, rectification, erasure, restriction, portability and objection, and the right to complain to your local data protection authority. We will respond within one month.',
      `Pakistan: at the time of writing Pakistan has no comprehensive data-protection statute in force. The Prevention of Electronic Crimes Act 2016 applies to unauthorised access to and misuse of data. We handle data in line with the practices described in this policy regardless. [Legal review pending.]`,
      `To exercise any right, email ${EMAIL}.`,
    ],
  },
  {
    id: 'security',
    title: 'Security',
    body: [
      'Data is encrypted in transit between your browser and our service (HTTPS/TLS) and on connections to the database, cache and AWS services; traffic inside our private AWS network is isolated from the internet. Data is encrypted at rest (database, cache and file storage). Passwords are hashed with Argon2id. Stored secrets such as API keys are protected with envelope encryption using AWS KMS.',
      'Documents are processed in an isolated process with size and time limits. Access is separated per user, sign-in is rate limited with lockout after repeated failures, and sign-in tokens rotate on use.',
      'No system is perfectly secure. If a breach affects your personal data we will notify affected users and the relevant authorities where required, without undue delay.',
    ],
  },
  {
    id: 'cookies',
    title: 'Cookies and Local Storage',
    body: [
      'We set one essential cookie: an HttpOnly, SameSite=Strict, Secure refresh-token cookie that keeps you signed in for up to 30 days. It is not readable by scripts. The app also stores three small values in your browser\'s local storage, which stay until you clear them: a sign-in hint (no token), a marker that you have seen onboarding (keyed to your account ID), and your display preferences (theme, density, sidebar). They are used only to run the app and are never sent to third parties.',
      'We do not use analytics, advertising or tracking cookies, so there is no cookie banner. If Turnstile is enabled, Cloudflare may set its own bot-protection data.',
    ],
  },
  {
    id: 'children',
    title: 'Age Limit',
    body: ['The Service is for people aged 18 or over. We do not knowingly collect data from minors; contact us if you believe a minor has registered and we will delete the account.'],
  },
  {
    id: 'changes',
    title: 'Changes and Contact',
    body: [
      'We will update this policy when our practices change and will change the version shown on this page; material changes will be flagged to you in the app.',
      `Privacy questions and requests: ${OP}, ${EMAIL}.`,
    ],
  },
];
