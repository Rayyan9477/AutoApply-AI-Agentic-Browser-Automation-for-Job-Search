import type { LLMBudgetStatus } from '@/types/analytics';

export type BudgetState = 'ok' | 'warn' | 'over';

/** Whole-number percent of the monthly cap used (0 when uncapped). */
export function budgetPercent(b: LLMBudgetStatus): number {
  return b.limit_usd > 0 ? Math.round((b.spent_usd / b.limit_usd) * 100) : 0;
}

/** ok < 80% <= warn < 100% <= over. Uncapped budgets are always ok. */
export function budgetState(b: LLMBudgetStatus): BudgetState {
  if (b.limit_usd <= 0) return 'ok';
  const ratio = b.spent_usd / b.limit_usd;
  return ratio >= 1 ? 'over' : ratio >= 0.8 ? 'warn' : 'ok';
}

/** Human reset date, e.g. "Dec 1" (the server sends a UTC instant). */
export function budgetResetLabel(b: LLMBudgetStatus): string {
  return new Date(b.resets_at).toLocaleDateString('en-US', { month: 'short', day: 'numeric', timeZone: 'UTC' });
}

export const BUDGET_COLOR: Record<BudgetState, string> = {
  ok: 'var(--accent)',
  warn: 'var(--review)',
  over: 'var(--failed)',
};
