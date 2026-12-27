import { useState } from 'react';
import { useParams, useNavigate } from 'react-router-dom';

import { userFacingNote } from '@/lib/userCopy';
import Icon from '@/components/ui/Icon';
import RunTimeline from '@/components/applications/RunTimeline';
import CoverLetterCard from '@/components/applications/CoverLetterCard';
import ApplyActions from '@/components/applications/ApplyActions';
import NotesEditor from '@/components/applications/NotesEditor';
import RunEvidencePanel from '@/components/applications/RunEvidencePanel';
import ResumeTextModal from '@/components/resumes/ResumeTextModal';
import { useDocumentTitle } from '@/hooks/useDocumentTitle';
import { useMutationError } from '@/hooks/useMutationError';
import { useApplication, useRetryApplication, useUpdateStatus } from '@/hooks/useApplications';
import { useAppStore } from '@/store/useAppStore';
import { useFeatures } from '@/hooks/useFeatures';
import { useRunEvidence } from '@/hooks/useRunEvidence';
import { buildAppTimeline, buildManualTimeline } from '@/lib/timeline';
import { statusMeta, atsColor, atsPercent, relativeTime, nextStatuses, canRetry, UNCONFIRMED_COPY } from '@/lib/status';
import type { ApiError } from '@/types/api';
import type { ApplicationStatus } from '@/types/application';

const card: React.CSSProperties = {
  background: 'var(--surface)', border: '1px solid var(--border)', borderRadius: 'var(--r-lg)', boxShadow: 'var(--shadow-1)',
};
/** Pre-submission states get a one-click Withdraw (the backend forbids withdrawing mid-`applying`). */
const QUICK_WITHDRAW = new Set(['queued', 'pending_review', 'approved']);

const errDetail = (err: unknown, fallback: string) => (err as ApiError | null)?.detail ?? fallback;

export default function AppDetailPage() {
  const { id } = useParams();
  const navigate = useNavigate();
  const notify = useAppStore((s) => s.showNotification);
  const { data: app, isLoading, isError } = useApplication(id);
  useDocumentTitle(app ? `${app.job_title ?? 'Untitled role'} · Application` : 'Application');
  const [resumeOpen, setResumeOpen] = useState(false);
  const updateStatus = useUpdateStatus();
  const retry = useRetryApplication();
  const { features } = useFeatures();
  const onMutationError = useMutationError();
  const busy = updateStatus.isPending || retry.isPending;
  const showRun = Boolean(app && (features.live_apply || app.outcome || app.status === 'unconfirmed'));
  const { data: run } = useRunEvidence(app?.id, showRun);

  const setStatus = (status: ApplicationStatus, msg: string) =>
    app &&
    updateStatus.mutate(
      { appId: app.id, status },
      { onSuccess: () => notify(msg, 'success'), onError: (err) => notify(errDetail(err, 'Could not update status'), 'error') },
    );

  const rerun = () =>
    app &&
    retry.mutate(app.id, {
      onSuccess: () => notify('Re-queued — the agent will retry', 'success'),
      onError: (err) => onMutationError(err, errDetail(err, 'Could not re-run this application')),
    });

  return (
    <div style={{ animation: 'aaUp .4s var(--ease) both', maxWidth: 860 }}>
      <button
        onClick={() => navigate('/applications')}
        style={{ display: 'inline-flex', alignItems: 'center', gap: 7, height: 30, padding: '0 10px 0 8px', marginBottom: 16, borderRadius: 'var(--r-md)', background: 'transparent', border: '1px solid transparent', color: 'var(--text-3)', font: '600 12.5px/1 var(--font)', cursor: 'pointer' }}
      >
        <Icon name="chevL" size={15} /> Applications
      </button>

      {isLoading ? (
        <div style={{ ...card, height: 160, background: 'linear-gradient(90deg,var(--surface-2),var(--hover),var(--surface-2))', backgroundSize: '200% 100%', animation: 'aaShimmer 1.3s linear infinite' }} />
      ) : isError || !app ? (
        <div style={{ ...card, padding: '40px 20px', textAlign: 'center', color: 'var(--text-3)' }}>
          <div style={{ display: 'inline-grid', placeItems: 'center', width: 44, height: 44, borderRadius: 12, background: 'var(--failed-soft)', color: 'var(--failed)', marginBottom: 12 }}>
            <Icon name="alert" size={20} />
          </div>
          <div style={{ font: '700 15px/1.2 var(--font)', color: 'var(--text)' }}>Application not found</div>
          <p style={{ margin: '6px 0 0', font: '500 12.5px/1.4 var(--font)' }}>It may have been removed, or the link is stale.</p>
        </div>
      ) : (
        (() => {
          const sm = statusMeta(app.status);
          const unconfirmed = app.status === 'unconfirmed';
          const steps = features.live_apply || unconfirmed
            ? buildAppTimeline(app.apply_mode, app.status, { notes: userFacingNote(app), liveApply: true })
            : buildManualTimeline(app.status);
          const moves = nextStatuses(app.status);
          return (
            <>
              {/* Header */}
              <div style={{ ...card, padding: 20, marginBottom: 16 }}>
                <div style={{ display: 'flex', alignItems: 'flex-start', justifyContent: 'space-between', gap: 16, flexWrap: 'wrap' }}>
                  <div style={{ minWidth: 0 }}>
                    <div style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
                      <h1 style={{ margin: 0, font: '800 21px/1.2 var(--font)', letterSpacing: '-.02em', overflowWrap: 'anywhere' }}>{app.job_title ?? 'Untitled role'}</h1>
                      <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6, height: 24, padding: '0 10px', borderRadius: 999, background: sm.soft, color: sm.color, font: '700 11.5px/1 var(--font)' }}>
                        <span style={{ width: 6, height: 6, borderRadius: '50%', background: sm.color }} />
                        {sm.label}
                      </span>
                    </div>
                    <p style={{ margin: '7px 0 0', font: '500 13px/1.4 var(--font)', color: 'var(--text-3)' }}>
                      {app.company ?? '—'} · {features.live_apply ? `${app.apply_mode} mode · ` : ''}{app.applied_at ? `applied ${relativeTime(app.applied_at)}` : `created ${relativeTime(app.created_at)}`}
                    </p>
                  </div>
                  {app.ats_score != null && (
                    <div style={{ flex: '0 0 auto', display: 'flex', flexDirection: 'column', alignItems: 'center', gap: 3 }}>
                      <span style={{ font: '800 24px/1 var(--mono)', color: atsColor(atsPercent(app.ats_score)) }}>{atsPercent(app.ats_score)}</span>
                      <span style={{ font: '600 9px/1 var(--mono)', letterSpacing: '.1em', color: 'var(--text-4)' }}>ATS</span>
                    </div>
                  )}
                </div>

                {unconfirmed && (
                  <div role="note" style={{ display: 'flex', gap: 9, alignItems: 'flex-start', marginTop: 14, padding: '10px 12px', borderRadius: 'var(--r-md)', background: 'var(--review-soft)', border: '1px solid var(--review)' }}>
                    <span style={{ color: 'var(--review)', flex: '0 0 auto', marginTop: 1 }}><Icon name="alert" size={14} /></span>
                    <span style={{ font: '500 12.5px/1.45 var(--font)', color: 'var(--text-2)' }}>{UNCONFIRMED_COPY}</span>
                  </div>
                )}

                <div style={{ display: 'flex', gap: 9, marginTop: 16, flexWrap: 'wrap' }}>
                  {!features.live_apply && !unconfirmed && <ApplyActions app={app} />}
                  {unconfirmed && (
                    <>
                      <ActionButton icon="check" label="Mark applied" primary disabled={busy} onClick={() => setStatus('applied', 'Marked as applied')} />
                      <ActionButton icon="alert" label="Mark failed" disabled={busy} onClick={() => setStatus('failed', 'Marked as failed')} />
                      <ActionButton icon="x" label="Withdraw" danger disabled={busy} onClick={() => setStatus('withdrawn', 'Application withdrawn')} />
                    </>
                  )}
                  {features.live_apply && canRetry(app.status) && (
                    <ActionButton icon="refresh" label="Re-run" primary disabled={busy} onClick={rerun} />
                  )}
                  {QUICK_WITHDRAW.has(app.status) && moves.includes('withdrawn') && (
                    <ActionButton icon="x" label="Withdraw" danger disabled={busy} onClick={() => setStatus('withdrawn', 'Application withdrawn')} />
                  )}
                  {moves.length > 0 && !unconfirmed && (
                    <MoveToSelect
                      options={moves}
                      disabled={busy}
                      onMove={(s) => setStatus(s, `Moved to ${statusMeta(s).label}`)}
                    />
                  )}
                  <ActionButton icon="briefcase" label="View job details" onClick={() => navigate(`/jobs?job=${encodeURIComponent(app.job_id)}`)} />
                  {app.resume_id && <ActionButton icon="file" label="View résumé used" onClick={() => setResumeOpen(true)} />}
                </div>
              </div>

              {/* Timeline */}
              <div style={{ ...card, padding: 20 }}>
                <div style={{ font: '700 14px/1 var(--font)', letterSpacing: '-.01em', marginBottom: 16 }}>{features.live_apply ? 'Run timeline' : 'Progress'}</div>
                <RunTimeline steps={steps} />
              </div>

              {run && <RunEvidencePanel run={run} />}

              <CoverLetterCard app={app} />

              <NotesEditor key={app.id} app={app} />

              <ResumeTextModal title="Résumé used" resumeId={app.resume_id} open={resumeOpen} onClose={() => setResumeOpen(false)} />
            </>
          );
        })()
      )}
    </div>
  );
}

/** "Move to…" control: lists only the manual transitions the backend allows from the current status. */
function MoveToSelect({ options, disabled, onMove }: { options: ApplicationStatus[]; disabled?: boolean; onMove: (s: ApplicationStatus) => void }) {
  // Browsing the options (arrow keys) must not change the status (WCAG 3.2.2): the move is only
  // sent when the user confirms with the Move button.
  const [choice, setChoice] = useState('');
  return (
    <span style={{ display: 'inline-flex', gap: 6 }}>
      <select
        aria-label="Move to"
        value={choice}
        disabled={disabled}
        onChange={(e) => setChoice(e.target.value)}
        style={{ height: 34, padding: '0 11px', borderRadius: 'var(--r-md)', background: 'var(--surface-2)', border: '1px solid var(--border-strong)', color: 'var(--text-2)', font: '700 12px/1 var(--font)', cursor: disabled ? 'default' : 'pointer', opacity: disabled ? 0.6 : 1 }}
      >
        <option value="">Move to…</option>
        {options.map((s) => (
          <option key={s} value={s}>{statusMeta(s).label}</option>
        ))}
      </select>
      {choice && (
        <button
          type="button"
          disabled={disabled}
          onClick={() => {
            const next = choice as ApplicationStatus;
            setChoice('');
            onMove(next);
          }}
          style={{ height: 34, padding: '0 13px', borderRadius: 'var(--r-md)', background: 'var(--accent)', border: '1px solid var(--accent)', color: 'var(--accent-ink)', font: '700 12px/1 var(--font)', cursor: disabled ? 'default' : 'pointer', opacity: disabled ? 0.6 : 1 }}
        >
          Move
        </button>
      )}
    </span>
  );
}

function ActionButton({ icon, label, onClick, primary, danger, disabled }: { icon: 'refresh' | 'x' | 'briefcase' | 'file' | 'check' | 'alert'; label: string; onClick: () => void; primary?: boolean; danger?: boolean; disabled?: boolean }) {
  const bg = primary ? 'var(--accent)' : danger ? 'var(--rejected-soft)' : 'var(--surface-2)';
  const color = primary ? 'var(--accent-ink)' : danger ? 'var(--rejected)' : 'var(--text-2)';
  const border = primary ? 'var(--accent)' : danger ? 'var(--rejected)' : 'var(--border)';
  return (
    <button
      onClick={onClick}
      disabled={disabled}
      style={{ display: 'inline-flex', alignItems: 'center', gap: 7, height: 34, padding: '0 13px', borderRadius: 'var(--r-md)', background: bg, border: `1px solid ${border}`, color, font: '700 12px/1 var(--font)', cursor: disabled ? 'default' : 'pointer', opacity: disabled ? 0.6 : 1 }}
    >
      <Icon name={icon} size={14} sw={2} /> {label}
    </button>
  );
}
