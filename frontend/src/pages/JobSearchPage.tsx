import { useEffect, useRef, useState } from 'react';
import { useNavigate, useSearchParams } from 'react-router-dom';

import Icon from '@/components/ui/Icon';
import LLMDisclosure from '@/components/common/LLMDisclosure';
import JobDrawer from '@/components/jobs/JobDrawer';
import BoardSearchChips from '@/components/jobs/BoardSearchChips';
import AddJobModal from '@/components/jobs/AddJobModal';
import { useDocumentTitle } from '@/hooks/useDocumentTitle';
import Pager from '@/components/ui/Pager';
import { useJobs, useSearchJobs, useAnalyzeJob } from '@/hooks/useJobs';
import { useBoardSearchSafeguard } from '@/hooks/useJobSearchEvents';
import { useCreateApplication } from '@/hooks/useApplications';
import { useResumes, useGenerateResume } from '@/hooks/useResumes';
import { useMutationError } from '@/hooks/useMutationError';
import { useFeatures } from '@/hooks/useFeatures';
import { Link } from 'react-router-dom';
import {
  cleanSearchWarning,
  isSearchLimitReached, isFeatureDisabled, searchBudgetMessage, errorDetail, SEARCH_LIMIT_MESSAGE, FEATURE_DISABLED_SEARCH_MESSAGE,
} from '@/lib/errors';
import { getJob, getSearchStatus } from '@/services/jobService';
import { useAppStore } from '@/store/useAppStore';
import { atsColor, relativeTime } from '@/lib/status';
import type { Job, JobAnalysisResponse } from '@/types/job';

const card: React.CSSProperties = {
  background: 'var(--surface)', border: '1px solid var(--border)', borderRadius: 'var(--r-lg)', boxShadow: 'var(--shadow-1)',
};

const PLATFORMS: { key: string; label: string; color: string }[] = [
  { key: 'linkedin', label: 'LinkedIn', color: 'var(--approved)' },
  { key: 'indeed', label: 'Indeed', color: 'var(--interview)' },
  { key: 'glassdoor', label: 'Glassdoor', color: 'var(--applied)' },
  { key: 'exa', label: 'Exa', color: 'var(--accent)' },
];

const PAGE_SIZE = 30;

const labelOf = (key: string) => PLATFORMS.find((p) => p.key === key)?.label ?? key;

/**
 * Board events can reach the socket before the POST response carries the search id (they are
 * dropped as unknown), and a deduped search reuses an id whose boards already finished. Pull the
 * current state once after seeding so neither case leaves chips spinning.
 */
async function recoverEarlyEvents(searchId: string): Promise<void> {
  try {
    const status = await getSearchStatus(searchId);
    const store = useAppStore.getState();
    if (store.boardSearch?.searchId !== searchId) return;
    const merged = { ...store.boardSearch.boards };
    for (const [name, board] of Object.entries(status.boards)) {
      if (board.status !== 'pending') merged[name] = board;
    }
    store.setBoardSearch(searchId, merged);
    const settled = Object.values(merged).every((b) => b.status !== 'pending');
    if (status.status !== 'running' && settled) {
      const warnings = status.warnings ?? [];
      store.showNotification(
        warnings.length > 0
          ? `Board search finished: ${status.total} new roles. Some sources couldn't be searched: ${warnings.join('; ')}`
          : `Board search finished: ${status.total} new roles`,
        warnings.length > 0 ? 'info' : 'success',
      );
    }
  } catch {
    // No status yet (or no Redis): live events and the safeguard cover it.
  }
}

export default function JobSearchPage() {
  useDocumentTitle('Job search');
  const navigate = useNavigate();
  const notify = useAppStore((s) => s.showNotification);
  const [searchParams] = useSearchParams();
  const [query, setQuery] = useState('');
  const [location, setLocation] = useState('');
  // Exa is the primary source; boards drive a real browser (slow), so they are opt-in.
  const [platforms, setPlatforms] = useState<Set<string>>(new Set(['exa']));
  const [page, setPage] = useState(1);
  const { data, isLoading, isError } = useJobs(page, PAGE_SIZE);
  const boardSearch = useAppStore((s) => s.boardSearch);
  const boardsPending = Object.values(boardSearch?.boards ?? {}).some((b) => b.status === 'pending');
  useBoardSearchSafeguard();
  const { features } = useFeatures();
  const boardsEnabled = features.board_search;
  const { data: resumeData, isSuccess: resumesLoaded } = useResumes();
  const search = useSearchJobs();
  const analyze = useAnalyzeJob();
  const createApp = useCreateApplication();
  const generate = useGenerateResume();
  const onMutationError = useMutationError();

  const [drawerJob, setDrawerJob] = useState<Job | null>(null);
  const [analysis, setAnalysis] = useState<JobAnalysisResponse | null>(null);
  const [addOpen, setAddOpen] = useState(false);

  const jobs = data?.items ?? [];
  const resumes = resumeData?.items ?? [];
  const baseResumes = resumes
    .filter((r) => r.type === 'base')
    .sort((a, b) => new Date(b.created_at).getTime() - new Date(a.created_at).getTime());
  const hasNoResume = resumesLoaded && resumes.length === 0;
  const baseResumeId = baseResumes[0]?.id ?? resumes[0]?.id ?? null;

  const openDrawer = (job: Job) => {
    setDrawerJob(job);
    setAnalysis(null);
    if (hasNoResume || !baseResumeId) return;
    analyze.mutate(
      { jobId: job.id, resumeId: baseResumeId ?? undefined },
      {
        onSuccess: (r) => setAnalysis(r),
        onError: (err) => onMutationError(err, 'Could not analyze this job'),
      },
    );
  };

  const onGenerateTailored = () => {
    if (!drawerJob || !baseResumeId) return;
    generate.mutate(
      { base_resume_id: baseResumeId, job_id: drawerJob.id },
      {
        onSuccess: () => notify(`Tailored résumé generated · ${drawerJob.title}`, 'success'),
        onError: (err) => onMutationError(err, 'Could not generate the résumé'),
      },
    );
  };

  const togglePlatform = (key: string) =>
    setPlatforms((prev) => {
      const next = new Set(prev);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });

  const noPlatform = boardsEnabled && platforms.size === 0;

  const [searchUnavailable, setSearchUnavailable] = useState(false);

  const runSearch = () => {
    const selected = boardsEnabled ? [...platforms] : ['exa'];
    if (selected.length === 0) { notify('Select at least one platform', 'warning'); return; }
    if (!query.trim()) { notify('Enter a job title or keywords to search', 'warning'); return; }
    useAppStore.getState().clearBoardSearch();
    setSearchUnavailable(false);
    search.mutate(
      { query: query.trim(), location: location.trim() || undefined, platforms: selected },
      {
        onSuccess: (r) => {
          // The toaster shows one notification at a time, so fold any per-platform
          // warnings into a single info toast rather than overwriting the count.
          setPage(1);
          const warnings = (r.warnings ?? []).map(cleanSearchWarning);
          const pending = r.pending_boards ?? [];
          // Nothing found because the source itself failed: say so instead of suggesting a new query.
          setSearchUnavailable(r.total === 0 && warnings.length > 0 && pending.length === 0);
          if (r.search_id && pending.length > 0) {
            useAppStore.getState().setBoardSearch(
              r.search_id,
              Object.fromEntries(pending.map((b) => [b, { status: 'pending' as const }])),
            );
            void recoverEarlyEvents(r.search_id);
          }
          const background = pending.length > 0 ? `; searching ${pending.map(labelOf).join(', ')} in the background` : '';
          if (r.total === 0 && warnings.length > 0 && pending.length === 0) {
            notify(warnings.join(' '), 'warning');
          } else if (warnings.length > 0) {
            notify(`Found ${r.total} matching roles${background}. Some sources couldn't be searched: ${warnings.join('; ')}`, 'info');
          } else {
            notify(`Found ${r.total} matching roles${background}`, 'success');
          }
        },
        onError: (err) => {
          if (isSearchLimitReached(err)) notify(SEARCH_LIMIT_MESSAGE, 'warning');
          else if (isFeatureDisabled(err)) notify(FEATURE_DISABLED_SEARCH_MESSAGE, 'warning');
          else notify(searchBudgetMessage(err) ?? errorDetail(err, 'Search failed — try again'), 'error');
        },
      },
    );
  };

  const onAnalyze = (job: Job) =>
    analyze.mutate(
      { jobId: job.id, resumeId: baseResumeId ?? undefined },
      {
        onSuccess: (r) => notify(`Analyzed · ${Math.round(r.match_score * 100)} ATS match`, 'success'),
        onError: (err) => onMutationError(err, 'Could not analyze this job'),
      },
    );

  const onSave = (job: Job) =>
    createApp.mutate(
      { job_id: job.id, resume_id: baseResumes[0]?.id },
      {
        onSuccess: (created) => {
          notify(`${created.already_existed ? 'Already in your pipeline' : 'Saved to pipeline'} · ${job.title}`, 'success');
          navigate(`/applications/${created.id}`);
        },
        onError: () => notify('Could not save this job to your pipeline', 'error'),
      },
    );

  // Deep link from an application's "View job details": /jobs?job=<id> opens that job's drawer.
  const deepLinkId = searchParams.get('job');
  const openedDeepLink = useRef<string | null>(null);
  const openDrawerRef = useRef(openDrawer);
  openDrawerRef.current = openDrawer;
  useEffect(() => {
    if (!deepLinkId || openedDeepLink.current === deepLinkId) return;
    openedDeepLink.current = deepLinkId;
    getJob(deepLinkId)
      .then((j) => openDrawerRef.current(j))
      .catch(() => notify('Could not open that job', 'error'));
  }, [deepLinkId, notify]);

  return (
    <div style={{ animation: 'aaUp .4s var(--ease) both' }}>
      <div style={{ marginBottom: 16, display: 'flex', alignItems: 'flex-end', justifyContent: 'space-between', gap: 12, flexWrap: 'wrap' }}>
        <div style={{ minWidth: 0 }}>
          <h1 style={{ margin: 0, font: '800 24px/1.1 var(--font)', letterSpacing: '-.03em' }}>Jobs</h1>
          <p style={{ margin: '6px 0 0', font: '500 13px/1.4 var(--font)', color: 'var(--text-3)' }}>Search for roles and see how well each one matches your résumé.</p>
        </div>
        <button
          type="button"
          onClick={() => setAddOpen(true)}
          style={{ flex: '0 0 auto', display: 'inline-flex', alignItems: 'center', gap: 7, height: 38, padding: '0 15px', borderRadius: 'var(--r-md)', background: 'var(--surface-2)', border: '1px solid var(--border)', color: 'var(--text)', font: '700 12.5px/1 var(--font)', cursor: 'pointer' }}
        >
          <Icon name="plus" size={14} sw={2.2} /> Add a job
        </button>
      </div>

      {/* Search bar */}
      <form
        onSubmit={(e) => { e.preventDefault(); runSearch(); }}
        style={{ ...card, display: 'flex', gap: 10, padding: 12, marginBottom: 8, flexWrap: 'wrap' }}
      >
        <div style={{ flex: '2 1 260px', display: 'flex', alignItems: 'center', gap: 9, height: 40, padding: '0 12px', borderRadius: 'var(--r-md)', background: 'var(--surface-3)', border: '1px solid var(--border-strong)' }}>
          <span style={{ color: 'var(--text-3)', display: 'grid', placeItems: 'center' }}><Icon name="search" size={16} /></span>
          <input
            aria-label="Job title or keywords"
            placeholder="Job title, skills, or company"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            style={{ flex: 1, background: 'transparent', border: 0, outline: 'none', color: 'var(--text)', font: '500 13px/1 var(--font)' }}
          />
        </div>
        <div style={{ flex: '1 1 180px', display: 'flex', alignItems: 'center', gap: 9, height: 40, padding: '0 12px', borderRadius: 'var(--r-md)', background: 'var(--surface-3)', border: '1px solid var(--border-strong)' }}>
          <span style={{ color: 'var(--text-3)', display: 'grid', placeItems: 'center' }}><Icon name="mappin" size={16} /></span>
          <input
            aria-label="Location"
            placeholder="Location or Remote"
            value={location}
            onChange={(e) => setLocation(e.target.value)}
            style={{ flex: 1, background: 'transparent', border: 0, outline: 'none', color: 'var(--text)', font: '500 13px/1 var(--font)' }}
          />
        </div>
        <button
          type="submit"
          disabled={search.isPending || noPlatform}
          title={noPlatform ? 'Select at least one platform' : undefined}
          style={{
            flex: '0 0 auto',
            display: 'inline-flex',
            alignItems: 'center',
            gap: 7,
            height: 40,
            padding: '0 18px',
            borderRadius: 'var(--r-md)',
            background: 'var(--accent)',
            border: '1px solid var(--accent)',
            color: 'var(--accent-ink)',
            font: '700 13px/1 var(--font)',
            cursor: search.isPending || noPlatform ? 'not-allowed' : 'pointer',
            opacity: search.isPending || noPlatform ? 0.5 : 1,
          }}
        >
          {search.isPending ? 'Searching…' : 'Search'}
        </button>
      </form>
      {(!boardsEnabled || platforms.has('exa')) && (
        <LLMDisclosure variant="search" compact style={{ marginBottom: 14 }} />
      )}

      {/* Platform chips: only when browser board search is enabled; otherwise Exa is used silently. */}
      {boardsEnabled && <div style={{ display: 'flex', gap: 8, marginBottom: 16, flexWrap: 'wrap' }}>
        {PLATFORMS.map((p) => {
          const on = platforms.has(p.key);
          return (
            <button
              key={p.key}
              aria-pressed={on}
              title={p.key === 'exa' ? undefined : 'Slower: drives a real browser'}
              onClick={() => togglePlatform(p.key)}
              style={{ display: 'inline-flex', alignItems: 'center', gap: 7, height: 30, padding: '0 12px', borderRadius: 999, cursor: 'pointer', font: '600 12px/1 var(--font)', border: `1px solid ${on ? 'var(--accent-line)' : 'var(--border)'}`, background: on ? 'var(--accent-soft)' : 'var(--surface-2)', color: on ? 'var(--accent)' : 'var(--text-3)' }}
            >
              <span style={{ width: 6, height: 6, borderRadius: '50%', background: on ? p.color : 'var(--text-4)' }} /> {p.label}
            </button>
          );
        })}
      </div>}

      <BoardSearchChips boards={boardSearch?.boards ?? null} onDismiss={() => useAppStore.getState().clearBoardSearch()} />

      {/* Results grid */}
      {isError ? (
        <div style={{ ...card, ...notice }}><span style={{ color: 'var(--failed)' }}><Icon name="alert" size={16} /></span> Couldn't load jobs. Retry in a moment.</div>
      ) : isLoading ? (
        <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fill,minmax(300px,1fr))', gap: 14 }}>
          {Array.from({ length: 6 }).map((_, i) => (
            <div key={i} style={{ ...card, height: 150, background: 'linear-gradient(90deg,var(--surface-2),var(--hover),var(--surface-2))', backgroundSize: '200% 100%', animation: 'aaShimmer 1.3s linear infinite' }} />
          ))}
        </div>
      ) : jobs.length === 0 ? (
        <div style={{ ...card, ...notice, flexDirection: 'column', gap: 8, padding: '46px 20px' }}>
          <div style={{ display: 'grid', placeItems: 'center', width: 44, height: 44, borderRadius: 12, background: 'var(--accent-soft)', color: 'var(--accent)' }}><Icon name="search" size={20} /></div>
          {boardsPending ? (
            <>
              <div style={{ font: '700 14px/1.2 var(--font)', color: 'var(--text)' }}>Searching job boards…</div>
              <span>Results from the boards you selected will appear here as each one finishes.</span>
            </>
          ) : searchUnavailable ? (
            <>
              <div style={{ font: '700 14px/1.2 var(--font)', color: 'var(--text)' }}>Job search is unavailable right now</div>
              <span>We couldn't reach the job source. Try again in a few minutes.</span>
            </>
          ) : search.isSuccess ? (
            <>
              <div style={{ font: '700 14px/1.2 var(--font)', color: 'var(--text)' }}>No matching roles</div>
              <span>Nothing matched your search. Try broadening the keywords or changing the location.</span>
            </>
          ) : (
            <>
              <div style={{ font: '700 14px/1.2 var(--font)', color: 'var(--text)' }}>No jobs yet</div>
              <span>Run a search above to find matching roles.</span>
            </>
          )}
        </div>
      ) : (
        <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fill,minmax(300px,1fr))', gap: 14 }}>
          {jobs.map((j) => (
            <JobCardView key={j.id} job={j} noResume={hasNoResume} onOpen={() => openDrawer(j)} onAnalyze={() => onAnalyze(j)} onSave={() => onSave(j)} analyzing={analyze.isPending} applying={createApp.isPending} />
          ))}
        </div>
      )}

      <Pager page={page} pageSize={PAGE_SIZE} total={data?.total ?? 0} onPage={setPage} />

      <AddJobModal
        open={addOpen}
        onClose={() => setAddOpen(false)}
        onCreated={(job) => {
          setAddOpen(false);
          setPage(1);
          notify(`Added · ${job.title}`, 'success');
          openDrawer(job);
        }}
      />

      {drawerJob && (
        <JobDrawer
          job={drawerJob}
          analysis={analysis}
          analyzing={analyze.isPending}
          baseResumeId={baseResumeId}
          generating={generate.isPending}
          onClose={() => setDrawerJob(null)}
          onGenerate={onGenerateTailored}
          onSave={() => onSave(drawerJob)}
          saving={createApp.isPending}
        />
      )}
    </div>
  );
}

const notice: React.CSSProperties = { display: 'flex', alignItems: 'center', justifyContent: 'center', gap: 10, padding: '30px 20px', color: 'var(--text-3)', font: '500 12.5px/1.4 var(--font)', textAlign: 'center' };

function ScoreRing({ score }: { score: number | null }) {
  const r = 15.5;
  const c = 2 * Math.PI * r;
  const pct = score != null ? Math.max(0, Math.min(1, score)) : 0;
  const color = score != null ? atsColor(Math.round(score * 100)) : 'var(--text-4)';
  return (
    <div style={{ position: 'relative', width: 40, height: 40, flex: '0 0 auto' }}>
      <svg width={40} height={40} viewBox="0 0 40 40" style={{ transform: 'rotate(-90deg)' }}>
        <circle cx={20} cy={20} r={r} fill="none" stroke="var(--surface-2)" strokeWidth={3.5} />
        <circle cx={20} cy={20} r={r} fill="none" stroke={color} strokeWidth={3.5} strokeLinecap="round" strokeDasharray={c} strokeDashoffset={c * (1 - pct)} />
      </svg>
      <span style={{ position: 'absolute', inset: 0, display: 'grid', placeItems: 'center', font: '700 11px/1 var(--mono)', color }}>
        {score != null ? Math.round(score * 100) : '—'}
      </span>
    </div>
  );
}

function JobCardView({ job, noResume, onOpen, onAnalyze, onSave, analyzing, applying }: { job: Job; noResume: boolean; onOpen: () => void; onAnalyze: () => void; onSave: () => void; analyzing: boolean; applying: boolean }) {
  const plat = PLATFORMS.find((p) => p.key === job.platform);
  return (
    <div style={{ ...card, padding: 15, display: 'flex', flexDirection: 'column', gap: 11 }}>
      <div style={{ display: 'flex', alignItems: 'flex-start', justifyContent: 'space-between', gap: 10 }}>
        {noResume ? <span /> : <ScoreRing score={job.match_score} />}
        <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6, height: 22, padding: '0 9px', borderRadius: 999, background: 'var(--surface-2)', border: '1px solid var(--border)', color: 'var(--text-3)', font: '600 10.5px/1 var(--font)' }}>
          <span style={{ width: 6, height: 6, borderRadius: '50%', background: plat?.color ?? 'var(--text-4)' }} /> {plat?.label ?? job.platform}
        </span>
      </div>
      <div>
        <button onClick={onOpen} style={{ display: 'block', width: '100%', textAlign: 'left', padding: 0, margin: 0, background: 'none', border: 0, cursor: 'pointer', font: '700 14px/1.3 var(--font)', color: 'var(--text)' }}>{job.title}</button>
        <div style={{ font: '500 12px/1.3 var(--font)', color: 'var(--text-3)', marginTop: 3 }}>{job.company} · {job.location || (job.remote ? 'Remote' : '—')}</div>
      </div>
      <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>
        {job.remote && <Tag>Remote</Tag>}
        {job.job_type && <Tag>{job.job_type}</Tag>}
        {job.posted_date && <Tag>{relativeTime(job.posted_date)}</Tag>}
      </div>
      {noResume && (
        <Link to="/resumes" style={{ font: '600 12px/1.3 var(--font)', color: 'var(--accent)' }}>
          Upload a résumé to see your match score
        </Link>
      )}
      <div style={{ display: 'flex', gap: 8, marginTop: 2 }}>
        {job.match_score == null && !noResume && (
          <button onClick={onAnalyze} disabled={analyzing} style={btn('ghost')}>
            <Icon name="target" size={13} sw={2} /> Analyze
          </button>
        )}
        <button onClick={onSave} disabled={applying} style={btn('primary')}>
          <Icon name="bookmark" size={13} sw={2.2} /> Save to pipeline
        </button>
      </div>
    </div>
  );
}

function Tag({ children }: { children: React.ReactNode }) {
  return <span style={{ height: 22, padding: '0 8px', display: 'inline-flex', alignItems: 'center', borderRadius: 6, background: 'var(--surface-2)', border: '1px solid var(--border)', color: 'var(--text-3)', font: '600 10.5px/1 var(--font)' }}>{children}</span>;
}

function btn(kind: 'primary' | 'ghost'): React.CSSProperties {
  const primary = kind === 'primary';
  return {
    flex: '1 1 auto', display: 'inline-flex', alignItems: 'center', justifyContent: 'center', gap: 6, height: 32,
    padding: '0 12px', borderRadius: 'var(--r-md)', cursor: 'pointer', font: '700 12px/1 var(--font)',
    background: primary ? 'var(--accent)' : 'var(--surface-2)', border: `1px solid ${primary ? 'var(--accent)' : 'var(--border)'}`,
    color: primary ? 'var(--accent-ink)' : 'var(--text-2)',
  };
}
