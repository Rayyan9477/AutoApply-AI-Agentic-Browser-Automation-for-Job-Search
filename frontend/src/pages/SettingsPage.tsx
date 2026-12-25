import { useEffect, useState } from 'react';
import { Link } from 'react-router-dom';

import HelpLink from '@/components/common/HelpLink';
import LLMDisclosure from '@/components/common/LLMDisclosure';
import ApplicationAnswersForm from '@/components/settings/ApplicationAnswersForm';
import ChangePasswordCard from '@/components/settings/ChangePasswordCard';
import ConnectedPlatformsCard from '@/components/settings/ConnectedPlatformsCard';
import DataExportCard from '@/components/settings/DataExportCard';
import DeleteAccountCard from '@/components/settings/DeleteAccountCard';
import EeoForm from '@/components/settings/EeoForm';
import ProfileCard from '@/components/settings/ProfileCard';
import SiteAccountsCard from '@/components/settings/SiteAccountsCard';
import Icon, { type IconName } from '@/components/ui/Icon';
import { useDocumentTitle } from '@/hooks/useDocumentTitle';
import { useFeatures } from '@/hooks/useFeatures';
import { useSettings, useUpdateSettings, useLLMProviders } from '@/hooks/useSettings';
import { errorDetail } from '@/lib/errors';
import { useAppStore } from '@/store/useAppStore';
import type { Settings } from '@/types/settings';

const card: React.CSSProperties = {
  background: 'var(--surface)', border: '1px solid var(--border)', borderRadius: 'var(--r-lg)', boxShadow: 'var(--shadow-1)', padding: 18,
};
const PLATFORMS = ['linkedin', 'indeed', 'glassdoor', 'exa'];
const controlStyle: React.CSSProperties = {
  height: 36, padding: '0 11px', borderRadius: 'var(--r-md)', background: 'var(--surface-3)',
  border: '1px solid var(--border-strong)', color: 'var(--text)', font: '500 12.5px/1 var(--font)', outline: 'none',
};

export default function SettingsPage() {
  useDocumentTitle('Settings');
  const notify = useAppStore((s) => s.showNotification);
  const { data, isError, refetch } = useSettings();
  const update = useUpdateSettings();
  const { features } = useFeatures();
  const { data: providers } = useLLMProviders(features.byo_llm_keys);
  const [draft, setDraft] = useState<Settings | null>(null);

  useEffect(() => {
    if (data) setDraft(data);
  }, [data]);

  if (isError && !draft) {
    return (
      <div style={{ ...card, display: 'flex', flexDirection: 'column', alignItems: 'center', gap: 12, padding: '40px 20px', textAlign: 'center' }}>
        <span style={{ color: 'var(--failed)', display: 'grid', placeItems: 'center' }}><Icon name="alert" size={18} /></span>
        <span style={{ font: '600 13px/1.4 var(--font)', color: 'var(--text-2)' }}>Couldn't load your settings.</span>
        <button
          onClick={() => void refetch()}
          style={{ display: 'inline-flex', alignItems: 'center', gap: 7, height: 34, padding: '0 16px', borderRadius: 'var(--r-md)', background: 'var(--surface-2)', border: '1px solid var(--border)', color: 'var(--text)', font: '700 12.5px/1 var(--font)', cursor: 'pointer' }}
        >
          Retry
        </button>
      </div>
    );
  }

  if (!draft) {
    return <div style={{ ...card, height: 120, background: 'linear-gradient(90deg,var(--surface-2),var(--hover),var(--surface-2))', backgroundSize: '200% 100%', animation: 'aaShimmer 1.3s linear infinite' }} />;
  }

  const set = <K extends keyof Settings>(key: K, value: Settings[K]) => setDraft({ ...draft, [key]: value });
  const togglePlatform = (p: string) => {
    const on = draft.platforms_enabled.includes(p);
    set('platforms_enabled', on ? draft.platforms_enabled.filter((x) => x !== p) : [...draft.platforms_enabled, p]);
  };
  const save = () => {
    // live_apply_enabled is read-only here (an admin switches it), so it is never sent back.
    const { live_apply_enabled: _readOnly, ...body } = draft;
    void _readOnly;
    update.mutate(body, {
      onSuccess: () => notify('Settings saved', 'success'),
      onError: (err) => notify(errorDetail(err, 'Could not save settings'), 'error'),
    });
  };

  const showApplyPrefs = features.live_apply;
  const showSave = features.live_apply || features.board_search;
  const subtitle = showApplyPrefs
    ? 'Tune how the agent applies, which platforms it searches, and your AI keys.'
    : 'Your account, AI usage and privacy.';

  return (
    <div style={{ animation: 'aaUp .4s var(--ease) both', maxWidth: 760 }}>
      <div style={{ display: 'flex', alignItems: 'flex-end', justifyContent: 'space-between', gap: 16, flexWrap: 'wrap', marginBottom: 18 }}>
        <div>
          <h1 style={{ margin: 0, font: '800 24px/1.1 var(--font)', letterSpacing: '-.03em' }}>Settings</h1>
          <p style={{ margin: '6px 0 0', font: '500 13px/1.4 var(--font)', color: 'var(--text-3)' }}>{subtitle}</p>
        </div>
        {showSave && (
        <button onClick={save} disabled={update.isPending} style={{ display: 'inline-flex', alignItems: 'center', gap: 7, height: 38, padding: '0 16px', borderRadius: 'var(--r-md)', background: 'var(--accent)', border: '1px solid var(--accent)', color: 'var(--accent-ink)', font: '700 12.5px/1 var(--font)', cursor: 'pointer' }}>
          <Icon name="check" size={14} sw={2.2} /> {update.isPending ? 'Saving…' : 'Save'}
        </button>
        )}
      </div>

      <ProfileCard style={{ marginBottom: 14 }} />
      <ChangePasswordCard style={{ marginBottom: 14 }} />

      {/* Apply preferences */}
      {showApplyPrefs && (
      <section style={{ ...card, marginBottom: 14 }}>
        <SectionTitle icon="cpu" title="Apply preferences" sub="Control the autonomy of the apply agent." />
        <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit,minmax(200px,1fr))', gap: 14, marginTop: 14 }}>
          {features.live_apply && (
            <Field label="Apply mode">
              <select aria-label="Apply mode" value={draft.apply_mode} onChange={(e) => set('apply_mode', e.target.value)} style={controlStyle}>
                <option value="review">Review each</option>
                <option value="autonomous">Autonomous</option>
                <option value="batch">Batch approve</option>
              </select>
            </Field>
          )}
          <Field label={`Min ATS score · ${Math.round(draft.min_ats_score * 100)}`}>
            <input type="range" min={0} max={100} value={Math.round(draft.min_ats_score * 100)} onChange={(e) => set('min_ats_score', Number(e.target.value) / 100)} aria-label="Minimum ATS score" style={{ accentColor: 'var(--accent)', width: '100%' }} />
          </Field>
        </div>
      </section>
      )}

      {/* Live apply status (read-only: an administrator switches it on per account) */}
      <section aria-labelledby="live-apply-h" style={{ ...card, marginBottom: 14 }}>
        <SectionTitle icon="cpu" title="Automatic applying" sub="Whether we can fill in and submit applications for you." headingId="live-apply-h" />
        <p data-testid="live-apply-status" style={{ margin: '14px 0 0', font: '500 12.5px/1.5 var(--font)', color: 'var(--text-2)' }}>
          {!features.live_apply
            ? 'Not available yet. You apply on the employer site and mark each application as applied here.'
            : draft.live_apply_enabled
              ? 'On for your account. We ask for your approval before submitting anything.'
              : 'Off for your account. Ask an administrator to switch it on. Until then you apply on the employer site and mark each application as applied.'}
        </p>
      </section>

      {features.live_apply && <ApplicationAnswersForm style={{ marginBottom: 14 }} />}
      {features.live_apply && <EeoForm style={{ marginBottom: 14 }} />}
      {features.live_apply && <SiteAccountsCard style={{ marginBottom: 14 }} />}

      {/* Platforms */}
      {features.board_search && (
        <section style={{ ...card, marginBottom: 14 }}>
          <SectionTitle icon="briefcase" title="Platforms" sub="Which job boards to search for roles." />
          <div style={{ display: 'flex', gap: 8, marginTop: 14, flexWrap: 'wrap' }}>
            {PLATFORMS.map((p) => {
              const on = draft.platforms_enabled.includes(p);
              return (
                <button key={p} aria-pressed={on} onClick={() => togglePlatform(p)} style={{ display: 'inline-flex', alignItems: 'center', gap: 7, height: 32, padding: '0 13px', borderRadius: 999, cursor: 'pointer', font: '600 12px/1 var(--font)', textTransform: 'capitalize', border: `1px solid ${on ? 'var(--accent-line)' : 'var(--border)'}`, background: on ? 'var(--accent-soft)' : 'var(--surface-2)', color: on ? 'var(--accent)' : 'var(--text-3)' }}>
                  {on && <Icon name="check" size={12} sw={2.4} />} {p}
                </button>
              );
            })}
          </div>
        </section>
      )}

      {/* Connected platforms (saved job-board logins for the apply agent) */}
      {features.session_import && <ConnectedPlatformsCard style={{ marginBottom: 14 }} />}

      {/* AI providers */}
      {features.byo_llm_keys && (
        <section style={{ ...card, marginBottom: 14 }}>
          <SectionTitle icon="key" title="AI providers" sub="Configured AI providers for matching and tailoring." />
          <div style={{ display: 'flex', flexDirection: 'column', gap: 8, marginTop: 14 }}>
            {(providers ?? []).length === 0 ? (
              <p style={{ margin: 0, font: '500 12.5px/1.4 var(--font)', color: 'var(--text-3)' }}>No providers configured yet.</p>
            ) : (
              (providers ?? []).map((p) => (
                <div key={p.provider} style={{ display: 'flex', alignItems: 'center', gap: 12, padding: '11px 13px', borderRadius: 'var(--r-md)', background: 'var(--surface-2)', border: '1px solid var(--border)' }}>
                  <span style={{ display: 'grid', placeItems: 'center', width: 30, height: 30, borderRadius: 8, background: p.configured ? 'var(--applied-soft)' : 'var(--surface-3)', color: p.configured ? 'var(--applied)' : 'var(--text-4)' }}><Icon name={p.configured ? 'check' : 'key'} size={15} /></span>
                  <span style={{ flex: '1 1 auto', minWidth: 0 }}>
                    <span style={{ display: 'block', font: '700 12.5px/1.2 var(--font)', textTransform: 'capitalize' }}>{p.provider}</span>
                    <span style={{ display: 'block', font: '500 11px/1.2 var(--mono)', color: 'var(--text-3)', marginTop: 2 }}>{p.model}</span>
                  </span>
                  {p.is_primary && <span style={{ height: 20, padding: '0 8px', display: 'inline-flex', alignItems: 'center', borderRadius: 5, background: 'var(--accent-soft)', color: 'var(--accent)', font: '700 9.5px/1 var(--mono)', letterSpacing: '.05em' }}>PRIMARY</span>}
                  <span style={{ font: '600 10.5px/1 var(--mono)', color: p.configured ? 'var(--applied)' : 'var(--text-4)' }}>{p.configured ? 'CONFIGURED' : 'NOT SET'}</span>
                </div>
              ))
            )}
          </div>
        </section>
      )}

      {/* Legal & help */}
      <section style={{ ...card, marginBottom: 14 }}>
        <SectionTitle icon="shield" title="Legal & help" sub="Terms, privacy policy, and beta support." />
        <div style={{ display: 'flex', flexWrap: 'wrap', gap: 16, marginTop: 14, font: '600 13px/1.4 var(--font)' }}>
          <Link to="/terms" style={{ color: 'var(--accent)', textDecoration: 'none' }}>
            Terms of Service
          </Link>
          <Link to="/privacy" style={{ color: 'var(--accent)', textDecoration: 'none' }}>
            Privacy Policy
          </Link>
          <HelpLink style={{ color: 'var(--accent)' }} />
        </div>
      </section>

      {/* AI usage: what is sent to the model provider (spend and limits live under Insights). */}
      <section style={{ ...card, marginBottom: 14 }}>
        <SectionTitle icon="cpu" title="AI usage" sub="How your résumé and job text are processed." />
        <LLMDisclosure style={{ marginTop: 14 }} />
        <Link to="/analytics" style={{ display: 'inline-block', marginTop: 12, color: 'var(--accent)', font: '600 13px/1.4 var(--font)', textDecoration: 'none' }}>
          See your AI spend in Insights
        </Link>
      </section>

      {/* Account: data export, then the danger zone */}
      <DataExportCard style={{ marginBottom: 14 }} />
      <DeleteAccountCard />
    </div>
  );
}

function SectionTitle({ icon, title, sub, headingId }: { icon: IconName; title: string; sub: string; headingId?: string }) {
  return (
    <div style={{ display: 'flex', alignItems: 'center', gap: 11 }}>
      <span style={{ display: 'grid', placeItems: 'center', width: 32, height: 32, borderRadius: 9, background: 'var(--accent-soft)', color: 'var(--accent)' }}><Icon name={icon} size={16} /></span>
      <span>
        <span id={headingId} style={{ display: 'block', font: '700 14px/1.2 var(--font)', letterSpacing: '-.01em' }}>{title}</span>
        <span style={{ display: 'block', font: '500 11.5px/1.3 var(--font)', color: 'var(--text-3)', marginTop: 2 }}>{sub}</span>
      </span>
    </div>
  );
}

function Field({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <label style={{ display: 'flex', flexDirection: 'column', gap: 7 }}>
      <span style={{ font: '600 11px/1 var(--font)', color: 'var(--text-3)', textTransform: 'uppercase', letterSpacing: '.05em' }}>{label}</span>
      {children}
    </label>
  );
}
