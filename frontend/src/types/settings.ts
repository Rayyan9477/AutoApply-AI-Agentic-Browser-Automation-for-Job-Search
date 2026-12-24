export interface WorkExperience {
  title: string;
  company: string;
  start_date: string;
  end_date: string;
  description: string;
  responsibilities: string[];
}

export interface Education {
  degree: string;
  institution: string;
  graduation_year: string;
  gpa?: string;
}

export interface CandidateProfile {
  full_name: string;
  email: string;
  phone: string;
  location: string;
  linkedin_url: string;
  github_url: string;
  summary: string;
  skills: string[];
  experience: WorkExperience[];
  education: Education[];
  certifications: string[];
}

/**
 * Current user settings.
 * Corresponds to the backend `SettingsResponse` Pydantic schema.
 */
export interface Settings {
  apply_mode: string;
  min_ats_score: number;
  max_parallel: number;
  preferred_provider: string;
  platforms_enabled: string[];
  candidate_profile: CandidateProfile;
  /** Read-only: only an admin can switch live apply on for a user. */
  live_apply_enabled?: boolean;
}

/** Alias matching the backend schema name `SettingsResponse`. */
export type SettingsResponse = Settings;

/** Request to update user settings. Only provided fields are changed. */
export interface SettingsUpdate {
  apply_mode?: string;
  min_ats_score?: number;
  max_parallel?: number;
  preferred_provider?: string;
  platforms_enabled?: string[];
  candidate_profile?: CandidateProfile;
}

/** Status of a configured LLM provider. */
export interface LLMProviderStatus {
  provider: string;
  configured: boolean;
  model: string;
  is_primary: boolean;
}

// ---- Application answer sheet (GET/PUT /settings/application-answers) -------------------------

export interface WorkAuthorization {
  country: string;
  authorized: boolean;
}

export type SalaryPeriod = 'year' | 'month' | 'week' | 'day' | 'hour';

export interface SalaryExpectation {
  amount: number;
  currency: string;
  period: SalaryPeriod;
}

export interface CustomAnswer {
  question: string;
  answer: string;
}

export type WorkMode = 'remote' | 'hybrid' | 'onsite';

export interface ApplicationAnswers {
  work_authorization: WorkAuthorization[];
  /** null = prefer not to say (the agent then asks instead of attesting). */
  needs_sponsorship: boolean | null;
  willing_to_relocate: boolean | null;
  work_mode_preference: WorkMode | null;
  salary_expectation: SalaryExpectation | null;
  notice_period_days: number | null;
  /** ISO date (YYYY-MM-DD). */
  earliest_start_date: string | null;
  years_experience: number | null;
  how_did_you_hear: string;
  custom_answers: CustomAnswer[];
}

// ---- EEO self-identification (GET/PUT /settings/eeo) -----------------------------------------

export type Gender = 'male' | 'female' | 'non_binary' | 'decline';
export type RaceEthnicity =
  | 'hispanic_latino'
  | 'white'
  | 'black_african_american'
  | 'asian'
  | 'native_american_alaska_native'
  | 'native_hawaiian_pacific_islander'
  | 'two_or_more'
  | 'decline';
export type VeteranStatus = 'protected_veteran' | 'not_protected_veteran' | 'not_veteran' | 'decline';
export type DisabilityStatus = 'yes' | 'no' | 'decline';

export interface EEOAnswers {
  gender: Gender;
  race_ethnicity: RaceEthnicity;
  veteran_status: VeteranStatus;
  disability_status: DisabilityStatus;
}

// ---- ATS site accounts (the agent created these on career sites) -----------------------------

export interface SiteAccount {
  scope: string;
  login_email: string;
  status: string;
  created_at: string;
  last_used_at: string | null;
}
