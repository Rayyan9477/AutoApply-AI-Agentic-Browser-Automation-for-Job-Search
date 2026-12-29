import type { ApplicationAnswers, CustomAnswer, SalaryPeriod, WorkMode } from '@/types/settings';

/** Editable form state for the answer sheet (numbers stay strings until validated). */
export interface AnswersForm {
  work_authorization: { country: string; authorized: boolean }[];
  needs_sponsorship: '' | 'yes' | 'no';
  willing_to_relocate: '' | 'yes' | 'no';
  work_mode_preference: '' | WorkMode;
  salary_amount: string;
  salary_currency: string;
  salary_period: SalaryPeriod;
  notice_period_days: string;
  earliest_start_date: string;
  years_experience: string;
  how_did_you_hear: string;
  custom_answers: CustomAnswer[];
}

export const LIMITS = {
  workAuth: 50,
  custom: 50,
  country: { min: 2, max: 100 },
  question: 300,
  answer: 2000,
  heard: 200,
  notice: 730,
  years: 80,
  salary: 1_000_000_000,
} as const;

export function toForm(a: ApplicationAnswers): AnswersForm {
  return {
    work_authorization: a.work_authorization.map((w) => ({ ...w })),
    needs_sponsorship: a.needs_sponsorship === null ? '' : a.needs_sponsorship ? 'yes' : 'no',
    willing_to_relocate: a.willing_to_relocate === null ? '' : a.willing_to_relocate ? 'yes' : 'no',
    work_mode_preference: a.work_mode_preference ?? '',
    salary_amount: a.salary_expectation ? String(a.salary_expectation.amount) : '',
    salary_currency: a.salary_expectation?.currency ?? '',
    salary_period: a.salary_expectation?.period ?? 'year',
    notice_period_days: a.notice_period_days === null ? '' : String(a.notice_period_days),
    earliest_start_date: a.earliest_start_date ?? '',
    years_experience: a.years_experience === null ? '' : String(a.years_experience),
    how_did_you_hear: a.how_did_you_hear,
    custom_answers: a.custom_answers.map((c) => ({ ...c })),
  };
}

const isWholeNumber = (v: string) => /^\d+$/.test(v.trim());

/** Field-keyed messages ('work_authorization.0.country', 'salary_amount', ...); empty = valid. */
export function validateAnswers(f: AnswersForm): Record<string, string> {
  const e: Record<string, string> = {};
  f.work_authorization.forEach((w, i) => {
    const len = w.country.trim().length;
    if (len < LIMITS.country.min || len > LIMITS.country.max) {
      e[`work_authorization.${i}.country`] = `Enter a country (${LIMITS.country.min}-${LIMITS.country.max} characters).`;
    }
  });
  if (f.salary_amount.trim() !== '') {
    const n = Number(f.salary_amount);
    if (!Number.isFinite(n) || n < 0 || n > LIMITS.salary) e['salary_amount'] = 'Enter a salary of 0 or more.';
    if (!/^[A-Za-z]{3}$/.test(f.salary_currency.trim())) e['salary_currency'] = 'Use a 3-letter currency code, e.g. USD.';
  }
  if (f.notice_period_days.trim() !== '' && (!isWholeNumber(f.notice_period_days) || Number(f.notice_period_days) > LIMITS.notice)) {
    e['notice_period_days'] = `Enter whole days between 0 and ${LIMITS.notice}.`;
  }
  if (f.years_experience.trim() !== '' && (!isWholeNumber(f.years_experience) || Number(f.years_experience) > LIMITS.years)) {
    e['years_experience'] = `Enter whole years between 0 and ${LIMITS.years}.`;
  }
  if (f.how_did_you_hear.length > LIMITS.heard) e['how_did_you_hear'] = `Keep this under ${LIMITS.heard} characters.`;
  f.custom_answers.forEach((c, i) => {
    const q = c.question.trim().length;
    if (q < 1 || q > LIMITS.question) e[`custom_answers.${i}.question`] = `Enter a question (up to ${LIMITS.question} characters).`;
    if (c.answer.length > LIMITS.answer) e[`custom_answers.${i}.answer`] = `Keep this under ${LIMITS.answer} characters.`;
  });
  return e;
}

/** Build the PUT body. Call only when {@link validateAnswers} found nothing. */
export function toPayload(f: AnswersForm): ApplicationAnswers {
  const salary = f.salary_amount.trim() !== '';
  return {
    work_authorization: f.work_authorization.map((w) => ({ country: w.country.trim(), authorized: w.authorized })),
    needs_sponsorship: f.needs_sponsorship === '' ? null : f.needs_sponsorship === 'yes',
    willing_to_relocate: f.willing_to_relocate === '' ? null : f.willing_to_relocate === 'yes',
    work_mode_preference: f.work_mode_preference === '' ? null : f.work_mode_preference,
    salary_expectation: salary
      ? { amount: Number(f.salary_amount), currency: f.salary_currency.trim().toUpperCase(), period: f.salary_period }
      : null,
    notice_period_days: f.notice_period_days.trim() === '' ? null : Number(f.notice_period_days),
    earliest_start_date: f.earliest_start_date === '' ? null : f.earliest_start_date,
    years_experience: f.years_experience.trim() === '' ? null : Number(f.years_experience),
    how_did_you_hear: f.how_did_you_hear.trim(),
    custom_answers: f.custom_answers.map((c) => ({ question: c.question.trim(), answer: c.answer.trim() })),
  };
}
