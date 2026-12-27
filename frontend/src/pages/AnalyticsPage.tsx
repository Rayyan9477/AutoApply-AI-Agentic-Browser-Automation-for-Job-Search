import Icon, { type IconName } from '@/components/ui/Icon';
import { useDocumentTitle } from '@/hooks/useDocumentTitle';
import type { LLMBudgetStatus } from '@/types/analytics';
import { useApplicationFunnel, useATSDistribution, useLLMBudget, useLLMUsage, useTimeline } from '@/hooks/useAnalytics';
import { useFeatures } from '@/hooks/useFeatures';
import { STATUS_TABS } from '@/lib/status';
import { BUDGET_COLOR, budgetPercent, budgetResetLabel, budgetState } from '@/lib/budget';

const card: React.CSSProperties = {
  background: 'var(--surface)', border: '1px solid var(--border)', borderRadius: 'var(--r-lg)', boxShadow: 'var(--shadow-1)', padding: 18, minWidth: 0,
};

/** Funnel stages that only exist while automatic applying is on. */
const LIVE_APPLY_STAGES = new Set(['queued', 'approved', 'applying', 'simulated']);

/** User-facing label for a funnel stage key ("pending_review" -> "To apply"); unknown keys pass through. */
function stageLabel(stage: string): string {
  return STATUS_TABS.find((t) => t.status === stage)?.label ?? stage;
}

export default function AnalyticsPage() {
  useDocumentTitle('Insights');
  const { features } = useFeatures();
  const funnel = useApplicationFunnel();
  const ats = useATSDistribution();
  const llm = useLLMUsage();
  const timeline = useTimeline();
  const budget = useLLMBudget();

  const funnelData = (funnel.data ?? []).filter((f) => features.live_apply || f.count > 0 || !LIVE_APPLY_STAGES.has(f.stage));
  const atsData = ats.data ?? [];
  const llmData = llm.data ?? [];
  const days = timeline.data ?? [];
  const funnelMax = Math.max(1, ...funnelData.map((f) => f.count));
  const atsMax = Math.max(1, ...atsData.map((b) => b.count));
  const dayMax = Math.max(1, ...days.map((d) => d.applications_applied ?? 0));
  const dayTotal = days.reduce((n, d) => n + (d.applications_applied ?? 0), 0);
  const peak = days.reduce((best, d) => ((d.applications_applied ?? 0) > (best?.applications_applied ?? 0) ? d : best), days[0]);
  const activitySummary = `${dayTotal} ${dayTotal === 1 ? 'application' : 'applications'} over ${days.length} ${days.length === 1 ? 'day' : 'days'}${peak && (peak.applications_applied ?? 0) > 0 ? `, peak ${peak.applications_applied} on ${peak.date}` : ''}`;

  return (
    <div style={{ animation: 'aaUp .4s var(--ease) both' }}>
      <div style={{ marginBottom: 18 }}>
        <h1 style={{ margin: 0, font: '800 24px/1.1 var(--font)', letterSpacing: '-.03em' }}>Insights</h1>
        <p style={{ margin: '6px 0 0', font: '500 13px/1.4 var(--font)', color: 'var(--text-3)' }}>How your search is converting — funnel, match quality, activity, and AI spend.</p>
      </div>

      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit,minmax(min(320px,100%),1fr))', gap: 16 }}>
        {/* Funnel */}
        <Panel icon="filter" title="Application funnel">
          <ChartState isLoading={funnel.isLoading} isError={funnel.isError}>
          {funnelData.length === 0 ? <Empty /> : (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
              {funnelData.map((f) => (
                <div key={f.stage} style={{ display: 'flex', alignItems: 'center', gap: 12 }}>
                  <span style={{ width: 'clamp(70px,24%,110px)', flex: '0 0 auto', font: '600 12px/1.2 var(--font)', color: 'var(--text-2)', overflowWrap: 'anywhere' }}>{stageLabel(f.stage)}</span>
                  <div style={{ flex: '1 1 auto', height: 10, borderRadius: 5, background: 'var(--surface-2)', overflow: 'hidden' }}>
                    <div style={{ height: '100%', width: `${(f.count / funnelMax) * 100}%`, background: 'var(--accent)', borderRadius: 5, transition: 'width .5s var(--ease)' }} />
                  </div>
                  <span style={{ width: 34, textAlign: 'right', font: '700 12px/1 var(--mono)', color: 'var(--text)' }}>{f.count}</span>
                </div>
              ))}
            </div>
          )}
          </ChartState>
        </Panel>

        {/* ATS distribution */}
        <Panel icon="gauge" title="ATS score distribution">
          <ChartState isLoading={ats.isLoading} isError={ats.isError}>
          {atsData.length === 0 ? <Empty /> : (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
              {atsData.map((b) => (
                <div key={b.range_label} style={{ display: 'flex', alignItems: 'center', gap: 12 }}>
                  <span style={{ width: 70, flex: '0 0 auto', font: '600 11.5px/1.2 var(--mono)', color: 'var(--text-2)' }}>{b.range_label}</span>
                  <div style={{ flex: '1 1 auto', height: 10, borderRadius: 5, background: 'var(--surface-2)', overflow: 'hidden' }}>
                    <div style={{ height: '100%', width: `${(b.count / atsMax) * 100}%`, background: 'var(--applied)', borderRadius: 5 }} />
                  </div>
                  <span style={{ width: 34, textAlign: 'right', font: '700 12px/1 var(--mono)', color: 'var(--text)' }}>{b.count}</span>
                </div>
              ))}
            </div>
          )}
          </ChartState>
        </Panel>

        {/* Activity timeline */}
        <Panel icon="activity" title="Activity (applied / day)">
          <ChartState isLoading={timeline.isLoading} isError={timeline.isError}>
          {days.length === 0 ? <Empty /> : dayTotal === 0 ? <Empty text="No applications marked as applied yet." /> : (
            <>
              <div role="img" aria-label={activitySummary} style={{ display: 'flex', alignItems: 'flex-end', gap: 3, height: 90 }}>
                {days.map((d) => (
                  <div key={d.date} title={`${d.date}: ${d.applications_applied ?? 0}`} style={{ flex: '1 1 auto', minWidth: 3, maxWidth: 28, height: `${((d.applications_applied ?? 0) / dayMax) * 100}%`, background: 'var(--accent)', borderRadius: 2, opacity: 0.85 }} />
                ))}
              </div>
              <div aria-hidden="true" style={{ display: 'flex', justifyContent: 'space-between', marginTop: 6, font: '500 10.5px/1 var(--mono)', color: 'var(--text-3)' }}>
                <span>{days[0]?.date}</span>
                {days.length > 1 && <span>{days[days.length - 1]?.date}</span>}
              </div>
            </>
          )}
          </ChartState>
        </Panel>

        {/* LLM usage */}
        <Panel icon="cpu" title="AI usage & spend">
          {budget.data && <BudgetRow budget={budget.data} />}
          <ChartState isLoading={llm.isLoading} isError={llm.isError}>
          {llmData.length === 0 ? <Empty /> : (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
              {llmData.map((u) => (
                <div key={`${u.provider}-${u.model}`} style={{ display: 'flex', alignItems: 'center', gap: 12, padding: '10px 12px', borderRadius: 'var(--r-md)', background: 'var(--surface-2)', border: '1px solid var(--border)' }}>
                  <span style={{ flex: '1 1 auto', minWidth: 0 }}>
                    <span style={{ display: 'block', font: '700 12.5px/1.2 var(--font)', textTransform: 'capitalize' }}>{u.provider}</span>
                    <span style={{ display: 'block', font: '500 10.5px/1.2 var(--mono)', color: 'var(--text-3)', marginTop: 2, overflowWrap: 'anywhere' }}>{u.model} · {u.total_tokens.toLocaleString()} tok</span>
                  </span>
                  <span style={{ font: '700 12.5px/1 var(--mono)', color: 'var(--accent)' }}>${u.total_cost_usd.toFixed(2)}</span>
                </div>
              ))}
            </div>
          )}
          </ChartState>
        </Panel>
      </div>
    </div>
  );
}

/**
 * Per-panel fetch-state gate: error → house error notice, loading → shimmer,
 * else the panel body. Keeps one failing endpoint from blanking the other panels.
 */
function ChartState({ isLoading, isError, children }: { isLoading: boolean; isError: boolean; children: React.ReactNode }) {
  if (isError) {
    return (
      <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'center', gap: 10, padding: '20px 0', color: 'var(--text-3)', font: '500 12.5px/1.4 var(--font)' }}>
        <span style={{ color: 'var(--failed)', display: 'grid', placeItems: 'center' }}><Icon name="alert" size={16} /></span>
        Couldn't load this chart. Retry in a moment.
      </div>
    );
  }
  if (isLoading) {
    return (
      <div style={{ height: 90, borderRadius: 'var(--r-md)', background: 'linear-gradient(90deg,var(--surface-2),var(--hover),var(--surface-2))', backgroundSize: '200% 100%', animation: 'aaShimmer 1.3s linear infinite' }} />
    );
  }
  return <>{children}</>;
}

function Panel({ icon, title, children }: { icon: IconName; title: string; children: React.ReactNode }) {
  return (
    <section aria-label={title} style={card}>
      <div style={{ display: 'flex', alignItems: 'center', gap: 10, marginBottom: 16 }}>
        <span style={{ display: 'grid', placeItems: 'center', width: 30, height: 30, borderRadius: 8, background: 'var(--accent-soft)', color: 'var(--accent)' }}><Icon name={icon} size={15} /></span>
        <h2 style={{ margin: 0, font: '700 13.5px/1 var(--font)', letterSpacing: '-.01em' }}>{title}</h2>
      </div>
      {children}
    </section>
  );
}

function Empty({ text = 'No data yet.' }: { text?: string }) {
  return <p style={{ margin: 0, font: '500 12px/1.4 var(--font)', color: 'var(--text-3)' }}>{text}</p>;
}

/** Monthly LLM budget progress: spend vs. cap, coloured by how close the user is. */
function BudgetRow({ budget }: { budget: LLMBudgetStatus }) {
  const state = budgetState(budget);
  const pct = budgetPercent(budget);
  const capped = budget.limit_usd > 0;
  return (
    <div style={{ marginBottom: 14 }}>
      <div style={{ display: 'flex', justifyContent: 'space-between', flexWrap: 'wrap', gap: 10, font: '600 12px/1.3 var(--font)', color: 'var(--text-2)', marginBottom: 7 }}>
        <span>{capped ? `$${budget.spent_usd.toFixed(2)} of $${budget.limit_usd.toFixed(2)} this month` : `$${budget.spent_usd.toFixed(2)} this month`}</span>
        <span style={{ color: 'var(--text-3)' }}>{capped ? `Resets ${budgetResetLabel(budget)}` : 'No monthly cap'}</span>
      </div>
      {capped && (
        <div
          role="progressbar"
          aria-label="Monthly LLM budget"
          aria-valuemin={0}
          aria-valuemax={100}
          aria-valuenow={Math.min(100, pct)}
          style={{ height: 10, borderRadius: 5, background: 'var(--surface-2)', overflow: 'hidden' }}
        >
          <div style={{ height: '100%', width: `${Math.min(100, pct)}%`, background: BUDGET_COLOR[state], borderRadius: 5, transition: 'width .5s var(--ease)' }} />
        </div>
      )}
    </div>
  );
}
