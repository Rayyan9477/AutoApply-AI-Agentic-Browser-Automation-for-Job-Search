import { useEffect, useRef, useState } from 'react';
import { useNavigate } from 'react-router-dom';

import BrandMark from '@/components/ui/BrandMark';
import LLMDisclosure from '@/components/common/LLMDisclosure';
import Icon, { type IconName } from '@/components/ui/Icon';
import ResumeDropzone from '@/components/resumes/ResumeDropzone';
import { useDocumentTitle } from '@/hooks/useDocumentTitle';
import { useFeatures } from '@/hooks/useFeatures';
import { useUpdateSettings } from '@/hooks/useSettings';
import { BRAND } from '@/lib/brand';
import { markOnboarded } from '@/lib/postLogin';
import { useAuthStore } from '@/store/useAuthStore';
import type { SettingsUpdate } from '@/types/settings';

const PLATFORMS = ['linkedin', 'indeed', 'glassdoor', 'exa'];

export default function OnboardingPage() {
  useDocumentTitle('Get started');
  const navigate = useNavigate();
  const updateSettings = useUpdateSettings();
  const { features } = useFeatures();
  const showPrefs = features.live_apply || features.board_search;
  const STEP_COUNT = showPrefs ? 3 : 2;
  const [step, setStep] = useState(0);
  const userId = useAuthStore((s) => s.user?.id);
  const contentRef = useRef<HTMLDivElement>(null);
  const firstRender = useRef(true);

  // Onboarding is shown once per user and browser, whether it is finished or skipped.
  useEffect(() => {
    if (userId) markOnboarded(userId);
  }, [userId]);

  // Move focus to the new step's heading so screen readers announce it.
  useEffect(() => {
    if (firstRender.current) { firstRender.current = false; return; }
    const heading = contentRef.current?.querySelector('h1');
    if (heading) { heading.setAttribute('tabindex', '-1'); heading.focus(); }
  }, [step]);
  const [applyMode, setApplyMode] = useState('review');
  const [platforms, setPlatforms] = useState<Set<string>>(new Set(PLATFORMS));

  const togglePlatform = (p: string) =>
    setPlatforms((prev) => { const n = new Set(prev); if (n.has(p)) n.delete(p); else n.add(p); return n; });

  const finish = () => {
    const patch: SettingsUpdate = {};
    if (features.live_apply) patch.apply_mode = applyMode;
    if (features.board_search) patch.platforms_enabled = [...platforms];
    if (Object.keys(patch).length > 0) updateSettings.mutate(patch);
    navigate('/dashboard');
  };
  const onPrimary = () => (step < STEP_COUNT - 1 ? setStep(step + 1) : finish());
  const primaryLabel = step < STEP_COUNT - 1 ? (step === 0 ? 'Get started' : 'Continue') : 'Go to dashboard';

  return (
    <main id="main" style={{ minHeight: '100vh', display: 'grid', placeItems: 'center', background: 'var(--bg)', color: 'var(--text)', fontFamily: 'var(--font)', letterSpacing: '-.01em', padding: 20 }}>
      <div style={{ width: '100%', maxWidth: 540 }}>
        {/* Brand + progress */}
        <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: 20 }}>
          <BrandMark size="sm" />
          <div style={{ display: 'flex', gap: 6 }}>
            <span style={{ position: 'absolute', width: 1, height: 1, margin: -1, padding: 0, overflow: 'hidden', clip: 'rect(0 0 0 0)', whiteSpace: 'nowrap', border: 0 }}>Step {step + 1} of {STEP_COUNT}</span>
            {Array.from({ length: STEP_COUNT }).map((_, i) => (
              <span key={i} aria-hidden="true" style={{ width: i === step ? 22 : 8, height: 8, borderRadius: 4, background: i <= step ? 'var(--accent)' : 'var(--surface-2)', transition: 'width .2s var(--ease)' }} />
            ))}
          </div>
        </div>

        <div style={{ background: 'var(--surface)', border: '1px solid var(--border)', borderRadius: 'var(--r-xl)', boxShadow: 'var(--shadow-2)', padding: 28, minHeight: 300, display: 'flex', flexDirection: 'column' }}>
          <div ref={contentRef} style={{ flex: '1 1 auto' }}>
            {step === 0 && (
              <>
                <h1 style={{ margin: '0 0 8px', font: '800 24px/1.2 var(--font)', letterSpacing: '-.02em' }}>Welcome to {BRAND.name}</h1>
                <p style={{ margin: '0 0 20px', font: '500 13.5px/1.5 var(--font)', color: 'var(--text-3)' }}>Your job-search copilot helps you find roles, tailor your résumé, and track every application. Quick steps to set it up.</p>
                <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
                  <Feature icon="file" title="Add your résumé" sub="Tailor it per role and score every match." />
                  <Feature icon="briefcase" title="Find real postings" sub="Search for roles and save the ones you like." />
                  {features.live_apply && <Feature icon="cpu" title="Apply with review" sub="Review each application before it is submitted." />}
                </div>
              </>
            )}
            {step === 1 && (
              <>
                <h1 style={{ margin: '0 0 8px', font: '800 22px/1.2 var(--font)', letterSpacing: '-.02em' }}>Add your résumé</h1>
                <p style={{ margin: '0 0 20px', font: '500 13px/1.5 var(--font)', color: 'var(--text-3)' }}>Upload a base résumé (PDF or DOCX). You can skip this and add one later.</p>
                <ResumeDropzone variant="onboarding" />
                <LLMDisclosure style={{ marginTop: 12 }} />
              </>
            )}
            {step === 2 && showPrefs && (
              <>
                <h1 style={{ margin: '0 0 8px', font: '800 22px/1.2 var(--font)', letterSpacing: '-.02em' }}>Your preferences</h1>
                <p style={{ margin: '0 0 18px', font: '500 13px/1.5 var(--font)', color: 'var(--text-3)' }}>You can change any of this later in Settings.</p>
                {features.live_apply && (
                <label style={{ display: 'flex', flexDirection: 'column', gap: 7, marginBottom: 16 }}>
                  <span style={{ font: '600 11px/1 var(--font)', color: 'var(--text-3)', textTransform: 'uppercase', letterSpacing: '.05em' }}>Apply mode</span>
                  <select aria-label="Apply mode" value={applyMode} onChange={(e) => setApplyMode(e.target.value)} style={{ height: 40, padding: '0 11px', borderRadius: 'var(--r-md)', background: 'var(--surface-3)', border: '1px solid var(--border-strong)', color: 'var(--text)', font: '500 13px/1 var(--font)' }}>
                    <option value="review">Review each before applying</option>
                    <option value="batch">Batch-approve</option>
                    <option value="autonomous">Fully autonomous</option>
                  </select>
                </label>
                )}
                {features.board_search && (<>
                <span style={{ display: 'block', font: '600 11px/1 var(--font)', color: 'var(--text-3)', textTransform: 'uppercase', letterSpacing: '.05em', marginBottom: 8 }}>Platforms</span>
                <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
                  {PLATFORMS.map((p) => {
                    const on = platforms.has(p);
                    return (
                      <button key={p} type="button" aria-pressed={on} onClick={() => togglePlatform(p)} style={{ display: 'inline-flex', alignItems: 'center', gap: 7, height: 32, padding: '0 13px', borderRadius: 999, cursor: 'pointer', font: '600 12px/1 var(--font)', textTransform: 'capitalize', border: `1px solid ${on ? 'var(--accent-line)' : 'var(--border)'}`, background: on ? 'var(--accent-soft)' : 'var(--surface-2)', color: on ? 'var(--accent)' : 'var(--text-3)' }}>
                        {on && <Icon name="check" size={12} sw={2.4} />} {p}
                      </button>
                    );
                  })}
                </div>
                </>)}
              </>
            )}
          </div>

          <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 10, marginTop: 24 }}>
            {step > 0 ? (
              <button type="button" onClick={() => setStep(step - 1)} style={{ height: 40, padding: '0 14px', borderRadius: 'var(--r-md)', background: 'transparent', border: '1px solid var(--border-2)', color: 'var(--text-2)', font: '700 12.5px/1 var(--font)', cursor: 'pointer' }}>Back</button>
            ) : (
              <button type="button" onClick={() => navigate('/dashboard')} style={{ height: 40, padding: '0 4px', background: 'transparent', border: 0, color: 'var(--text-4)', font: '600 12px/1 var(--font)', cursor: 'pointer' }}>Skip</button>
            )}
            <button type="button" onClick={onPrimary} style={{ height: 40, padding: '0 18px', borderRadius: 'var(--r-md)', background: 'var(--accent)', border: '1px solid var(--accent)', color: 'var(--accent-ink)', font: '700 12.5px/1 var(--font)', cursor: 'pointer' }}>{primaryLabel}</button>
          </div>
        </div>
      </div>
    </main>
  );
}

function Feature({ icon, title, sub }: { icon: IconName; title: string; sub: string }) {
  return (
    <div style={{ display: 'flex', gap: 12, alignItems: 'center' }}>
      <span style={{ flex: '0 0 auto', display: 'grid', placeItems: 'center', width: 36, height: 36, borderRadius: 10, background: 'var(--accent-soft)', color: 'var(--accent)' }}><Icon name={icon} size={17} /></span>
      <span>
        <span style={{ display: 'block', font: '700 13px/1.2 var(--font)' }}>{title}</span>
        <span style={{ display: 'block', font: '500 11.5px/1.3 var(--font)', color: 'var(--text-3)', marginTop: 2 }}>{sub}</span>
      </span>
    </div>
  );
}
