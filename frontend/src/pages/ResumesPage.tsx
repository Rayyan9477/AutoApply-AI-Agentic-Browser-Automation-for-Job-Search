import { useState } from 'react';

import { useDocumentTitle } from '@/hooks/useDocumentTitle';
import { useMediaQuery } from '@/components/ui/useMediaQuery';
import Icon from '@/components/ui/Icon';
import LLMDisclosure from '@/components/common/LLMDisclosure';
import ResumeDropzone from '@/components/resumes/ResumeDropzone';
import ResumeCard from '@/components/resumes/ResumeCard';
import ResumePreviewPanel from '@/components/resumes/ResumePreviewPanel';
import { useResumes, useOptimizeResume, useGenerateResume, useScoreResume, useDeleteResume } from '@/hooks/useResumes';
import Modal from '@/components/ui/Modal';
import ResumeTextModal from '@/components/resumes/ResumeTextModal';
import { useJobs } from '@/hooks/useJobs';
import { downloadResumeFile } from '@/services/resumeService';
import { errorDetail } from '@/lib/errors';
import { useMutationError } from '@/hooks/useMutationError';
import { useAppStore } from '@/store/useAppStore';
import type { Resume, ResumeScoreResponse } from '@/types/resume';

const card: React.CSSProperties = {
  background: 'var(--surface)', border: '1px solid var(--border)', borderRadius: 'var(--r-lg)', boxShadow: 'var(--shadow-1)',
};
const notice: React.CSSProperties = { display: 'flex', alignItems: 'center', justifyContent: 'center', gap: 10, padding: '30px 20px', color: 'var(--text-3)', font: '500 12.5px/1.4 var(--font)', textAlign: 'center' };

export default function ResumesPage() {
  useDocumentTitle('Résumés');
  // Below 900px the preview panel stacks under the list instead of sitting in a 336px side column.
  const stacked = useMediaQuery('(max-width: 900px)');
  const notify = useAppStore((s) => s.showNotification);
  const onMutationError = useMutationError();
  const { data, isLoading, isError } = useResumes();
  const { data: jobData } = useJobs(1, 50);
  const optimize = useOptimizeResume();
  const generate = useGenerateResume();
  const score = useScoreResume();
  const remove = useDeleteResume();
  const [pendingDelete, setPendingDelete] = useState<Resume | null>(null);
  const [textOpen, setTextOpen] = useState(false);

  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [targetJobId, setTargetJobId] = useState('');
  const [scoreResult, setScoreResult] = useState<ResumeScoreResponse | null>(null);

  const resumes = data?.items ?? [];
  const jobs = jobData?.items ?? [];
  const selected = resumes.find((r) => r.id === selectedId) ?? resumes[0] ?? null;
  const baseResumeId = resumes.find((r) => r.type === 'base')?.id ?? resumes[0]?.id ?? null;

  const onSelect = (r: Resume) => { setSelectedId(r.id); setScoreResult(null); };

  const onOptimize = (r: Resume) =>
    optimize.mutate(r.id, {
      onSuccess: () => notify(`Optimized · ${r.name}`, 'success'),
      onError: (err) => onMutationError(err, 'Could not optimize this résumé'),
    });

  const onDownload = async (r: Resume, format: 'pdf' | 'docx') => {
    try {
      await downloadResumeFile(r.id, format, r.name);
    } catch (err) {
      notify(errorDetail(err, 'Could not download the résumé'), 'error');
    }
  };

  const confirmDelete = () => {
    const target = pendingDelete;
    if (!target) return;
    remove.mutate(target.id, {
      onSuccess: () => {
        notify(`Deleted · ${target.name}`, 'success');
        if (selected?.id === target.id) { setSelectedId(null); setScoreResult(null); }
        setPendingDelete(null);
      },
      onError: (err) => {
        setPendingDelete(null);
        notify(errorDetail(err, 'Could not delete this résumé'), 'error');
      },
    });
  };

  const onScore = () => {
    if (!selected || !targetJobId) return;
    score.mutate(
      { resumeId: selected.id, jobId: targetJobId },
      {
        onSuccess: (res) => { setScoreResult(res); notify('Scored against the selected job', 'success'); },
        onError: (err) => onMutationError(err, 'Could not score this résumé'),
      },
    );
  };

  const canGenerate = Boolean(baseResumeId) && Boolean(targetJobId) && !generate.isPending;
  const generateHint = !baseResumeId ? 'Upload a base résumé first' : !targetJobId ? 'Pick a target job in the panel' : undefined;

  const onGenerate = () => {
    if (!baseResumeId || !targetJobId) { notify('Pick a target job (in the panel) first', 'warning'); return; }
    if (!canGenerate) return; // aria-disabled doesn't block clicks — also guards a double submit while pending
    generate.mutate(
      { base_resume_id: baseResumeId, job_id: targetJobId },
      {
        onSuccess: () => notify('Tailored résumé generated', 'success'),
        onError: (err) => onMutationError(err, 'Could not generate the résumé'),
      },
    );
  };

  return (
    <div style={{ animation: 'aaUp .4s var(--ease) both' }}>
      <div style={{ display: 'flex', alignItems: 'flex-end', justifyContent: 'space-between', gap: 16, flexWrap: 'wrap', marginBottom: 18 }}>
        <div>
          <h1 style={{ margin: 0, font: '800 24px/1.1 var(--font)', letterSpacing: '-.03em' }}>Résumés</h1>
          <p style={{ margin: '6px 0 0', font: '500 13px/1.4 var(--font)', color: 'var(--text-3)' }}>Your base résumé plus tailored and optimized versions for specific roles.</p>
        </div>
        <button
          onClick={onGenerate}
          aria-disabled={!canGenerate}
          aria-describedby={generateHint ? 'generate-tailored-hint' : undefined}
          title={generateHint}
          style={{ display: 'inline-flex', alignItems: 'center', gap: 7, height: 36, padding: '0 14px', borderRadius: 'var(--r-md)', background: canGenerate ? 'var(--accent)' : 'var(--surface-2)', border: canGenerate ? '1px solid var(--accent)' : '1px solid var(--border)', color: canGenerate ? 'var(--accent-ink)' : 'var(--text-4)', font: '700 12.5px/1 var(--font)', cursor: canGenerate ? 'pointer' : 'not-allowed' }}
        >
          <Icon name="sparkle" size={14} /> {generate.isPending ? 'Generating…' : 'Generate tailored'}
        </button>
        {generateHint && (
          <span id="generate-tailored-hint" style={{ position: 'absolute', width: 1, height: 1, overflow: 'hidden', clip: 'rect(0 0 0 0)', whiteSpace: 'nowrap' }}>
            {generateHint}
          </span>
        )}
      </div>

      {isError ? (
        <div style={{ ...card, ...notice }}><span style={{ color: 'var(--failed)' }}><Icon name="alert" size={16} /></span> Couldn't load your résumés.</div>
      ) : isLoading ? (
        <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fill,minmax(206px,1fr))', gap: 14 }}>
          {Array.from({ length: 3 }).map((_, i) => (
            <div key={i} style={{ ...card, height: 200, background: 'linear-gradient(90deg,var(--surface-2),var(--hover),var(--surface-2))', backgroundSize: '200% 100%', animation: 'aaShimmer 1.3s linear infinite' }} />
          ))}
        </div>
      ) : (
        <div style={{ display: 'grid', gridTemplateColumns: stacked ? 'minmax(0,1fr)' : 'minmax(0,1fr) 336px', gap: 16, alignItems: 'start' }}>
          <div style={{ display: 'flex', flexDirection: 'column', gap: 16, minWidth: 0 }}>
            <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
              <ResumeDropzone />
              <LLMDisclosure />
            </div>

            {resumes.length === 0 ? (
              <div style={{ ...card, ...notice, flexDirection: 'column', gap: 8, padding: '40px 20px' }}>
                <div style={{ display: 'grid', placeItems: 'center', width: 44, height: 44, borderRadius: 12, background: 'var(--accent-soft)', color: 'var(--accent)' }}><Icon name="file" size={20} /></div>
                <div style={{ font: '700 14px/1.2 var(--font)', color: 'var(--text)' }}>No résumés yet</div>
                <span>Upload a PDF or DOCX to get started.</span>
              </div>
            ) : (
              <>
                <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between' }}>
                  <span style={{ font: '700 13px/1 var(--font)' }}>Your résumés</span>
                  <span style={{ font: '600 11px/1 var(--mono)', color: 'var(--text-4)' }}>{resumes.length} {resumes.length === 1 ? 'VARIANT' : 'VARIANTS'}</span>
                </div>
                <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fill,minmax(206px,1fr))', gap: 14 }}>
                  {resumes.map((r) => (
                    <ResumeCard
                      key={r.id}
                      resume={r}
                      jobLabel={jobs.find((j) => j.id === r.job_id)?.title}
                      selected={selected?.id === r.id}
                      onSelect={() => onSelect(r)}
                      onOptimize={() => onOptimize(r)}
                      onDownload={() => onDownload(r, r.has_pdf ? 'pdf' : 'docx')}
                      onDelete={() => setPendingDelete(r)}
                      optimizing={optimize.isPending}
                    />
                  ))}
                </div>
              </>
            )}
          </div>

          {selected && (
            <ResumePreviewPanel
              resume={selected}
              score={scoreResult}
              scoring={score.isPending}
              jobs={jobs}
              targetJobId={targetJobId}
              // The base résumé's stored pre-optimization ATS — powers the before/after delta pill.
              baseAtsScore={
                selected.type === 'optimized' && selected.base_resume_id
                  ? resumes.find((r) => r.id === selected.base_resume_id)?.ats_score ?? null
                  : null
              }
              onSelectJob={setTargetJobId}
              onScore={onScore}
              onDownload={(fmt) => onDownload(selected, fmt)}
              onViewText={() => setTextOpen(true)}
              onDelete={() => setPendingDelete(selected)}
            />
          )}
        </div>
      )}

      <ResumeTextModal resumeId={selected?.id ?? null} open={textOpen && selected != null} onClose={() => setTextOpen(false)} />
      <Modal
        open={pendingDelete != null}
        onClose={() => setPendingDelete(null)}
        title="Delete this résumé?"
        description={pendingDelete ? `“${pendingDelete.name}” and its generated files will be permanently removed. Applications that used this résumé keep their history but lose the link to it.` : undefined}
        footer={
          <>
            <button type="button" onClick={() => setPendingDelete(null)} style={{ height: 36, padding: '0 14px', borderRadius: 'var(--r-md)', background: 'transparent', border: '1px solid var(--border-2)', color: 'var(--text-2)', font: '700 12.5px/1 var(--font)', cursor: 'pointer' }}>Cancel</button>
            <button type="button" onClick={confirmDelete} disabled={remove.isPending} style={{ height: 36, padding: '0 14px', borderRadius: 'var(--r-md)', background: 'var(--rejected)', border: '1px solid var(--rejected)', color: 'var(--on-failed)', font: '700 12.5px/1 var(--font)', cursor: 'pointer' }}>{remove.isPending ? 'Deleting…' : 'Delete'}</button>
          </>
        }
      >
        <p style={{ margin: 0, font: '500 13px/1.5 var(--font)', color: 'var(--text-3)' }}>This cannot be undone.</p>
      </Modal>
    </div>
  );
}
