import { useEffect, useMemo, useRef, useState, type KeyboardEvent } from 'react';
import { useNavigate, useSearchParams } from 'react-router-dom';

import Icon from '@/components/ui/Icon';
import Pager from '@/components/ui/Pager';
import { ResponsiveTable, type ResponsiveColumn } from '@/components/ui/ResponsiveTable';
import { useApplications, useBulkApprove } from '@/hooks/useApplications';
import { useDocumentTitle } from '@/hooks/useDocumentTitle';
import { useFeatures } from '@/hooks/useFeatures';
import { useMutationError } from '@/hooks/useMutationError';
import { safeHref } from '@/lib/safeHref';
import { useAppStore } from '@/store/useAppStore';
import { STATUS_TABS, statusMeta, atsColor, atsPercent, isApprovable, relativeTime } from '@/lib/status';
import type { Application } from '@/types/application';

const card: React.CSSProperties = {
  background: 'var(--surface)', border: '1px solid var(--border)', borderRadius: 'var(--r-lg)', boxShadow: 'var(--shadow-1)',
};

const TABS: { key: string; label: string; status?: string }[] = [
  { key: 'all', label: 'All' },
  ...STATUS_TABS.map((t) => ({ key: t.status, label: t.label, status: t.status })),
];

const PAGE_SIZE = 50;

export default function ApplicationsPage() {
  useDocumentTitle('Applications');
  const navigate = useNavigate();
  const notify = useAppStore((s) => s.showNotification);
  const [params, setParams] = useSearchParams();
  const [selected, setSelected] = useState<Set<string>>(new Set());
  // The page belongs to a status, so switching tabs is back on page 1 in the same render (no stray fetch).
  const [pageState, setPageState] = useState<{ status: string | undefined; page: number }>({ status: undefined, page: 1 });
  const { features } = useFeatures();
  const requested = params.get('status');
  const tab = TABS.some((t) => t.key === requested) ? (requested as string) : 'all';
  const status = TABS.find((t) => t.key === tab)?.status;
  const page = pageState.status === status ? pageState.page : 1;
  const setPage = (p: number) => setPageState({ status, page: p });
  const { data, isLoading, isError } = useApplications(page, PAGE_SIZE, status);
  const bulk = useBulkApprove();
  const onMutationError = useMutationError();
  const liveApply = features.live_apply;
  const tabRefs = useRef<Record<string, HTMLButtonElement | null>>({});

  const items = data?.items ?? [];

  // A tab change (click, keyboard, or the browser's back button) drops the selection.
  useEffect(() => {
    setSelected(new Set());
  }, [status]);

  // Clamp: if the result set shrank so the current page is empty, jump to the last real page.
  useEffect(() => {
    if (data && page > 1 && data.items.length === 0) {
      setPageState({ status, page: Math.max(1, Math.ceil(data.total / PAGE_SIZE)) });
      setSelected(new Set());
    }
  }, [data, page, status]);

  const toggle = (id: string) =>
    setSelected((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });

  const selectTab = (key: string) => {
    const next = new URLSearchParams(params);
    if (key === 'all') next.delete('status');
    else next.set('status', key);
    setParams(next, { replace: true });
  };

  const onTabKeyDown = (e: KeyboardEvent<HTMLDivElement>) => {
    const idx = TABS.findIndex((t) => t.key === tab);
    let nextIdx = idx;
    if (e.key === 'ArrowRight') nextIdx = (idx + 1) % TABS.length;
    else if (e.key === 'ArrowLeft') nextIdx = (idx - 1 + TABS.length) % TABS.length;
    else if (e.key === 'Home') nextIdx = 0;
    else if (e.key === 'End') nextIdx = TABS.length - 1;
    else return;
    e.preventDefault();
    const nextKey = TABS[nextIdx]?.key;
    if (!nextKey) return;
    selectTab(nextKey);
    tabRefs.current[nextKey]?.focus();
  };

  const approveSelected = () => {
    const ids = [...selected];
    if (!ids.length) return;
    bulk.mutate(ids, {
      onSuccess: (r) => { notify(`${r.approved} approved`, 'success'); setSelected(new Set()); },
      onError: (err) => onMutationError(err, 'Bulk approve failed'),
    });
  };

  const columns = useMemo<ResponsiveColumn<Application>[]>(() => {
    const cols: ResponsiveColumn<Application>[] = [];
    if (liveApply) {
      cols.push({
        key: 'select', header: 'Select', width: '48px',
        render: (a) => isApprovable(a.status) ? (
          <input
            type="checkbox"
            aria-label={`Select ${a.job_title ?? 'application'}`}
            checked={selected.has(a.id)}
            onChange={() => toggle(a.id)}
            style={{ width: 16, height: 16, accentColor: 'var(--accent)', cursor: 'pointer' }}
          />
        ) : null,
      });
    }
    cols.push({
      key: 'role', header: 'Role', primary: true,
      render: (a) => (
        <div style={{ minWidth: 0 }}>
          <div style={{ font: '700 12.5px/1.25 var(--font)', color: 'var(--text)', overflowWrap: 'anywhere' }}>{a.job_title ?? 'Untitled role'}</div>
          <div style={{ font: '500 11px/1.3 var(--font)', color: 'var(--text-3)', marginTop: 2 }}>{a.company ?? '—'}</div>
        </div>
      ),
    });
    if (liveApply) {
      cols.push({
        key: 'mode', header: 'Mode',
        render: (a) => <span style={{ font: '600 10.5px/1 var(--mono)', color: 'var(--text-3)', textTransform: 'uppercase', letterSpacing: '.03em' }}>{a.apply_mode}</span>,
      });
    }
    cols.push(
      {
        key: 'status', header: 'Status',
        render: (a) => {
          const sm = statusMeta(a.status);
          return (
            <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6, height: 22, padding: '0 9px', borderRadius: 999, background: sm.soft, color: sm.color, font: '700 11px/1 var(--font)' }}>
              <span style={{ width: 6, height: 6, borderRadius: '50%', background: sm.color }} /> {sm.label}
            </span>
          );
        },
      },
      {
        key: 'ats', header: 'ATS', align: 'center',
        render: (a) => (
          <span style={{ font: '700 12.5px/1 var(--mono)', color: a.ats_score != null ? atsColor(atsPercent(a.ats_score)) : 'var(--text-4)' }}>
            {a.ats_score != null ? atsPercent(a.ats_score) : '—'}
          </span>
        ),
      },
      {
        key: 'applied', header: 'Applied',
        render: (a) => <span style={{ font: '500 11.5px/1 var(--mono)', color: 'var(--text-3)', whiteSpace: 'nowrap' }}>{a.applied_at ? relativeTime(a.applied_at) : '—'}</span>,
      },
      {
        key: 'posting', header: 'Posting', align: 'right',
        render: (a) => {
          const href = safeHref(a.job_url);
          return href ? (
            <a
              href={href}
              target="_blank"
              rel="noopener noreferrer"
              aria-label="Open posting"
              title="Open posting"
              style={{ display: 'inline-grid', placeItems: 'center', width: 30, height: 30, borderRadius: 'var(--r-sm)', color: 'var(--text-3)' }}
            >
              <Icon name="ext" size={14} />
            </a>
          ) : <span style={{ color: 'var(--text-4)' }}>—</span>;
        },
      },
    );
    return cols;
  }, [liveApply, selected]);

  const tabLabel = TABS.find((t) => t.key === tab)?.label ?? 'All';

  return (
    <div style={{ animation: 'aaUp .4s var(--ease) both' }}>
      <div style={{ display: 'flex', alignItems: 'flex-end', justifyContent: 'space-between', gap: 16, flexWrap: 'wrap', marginBottom: 18 }}>
        <div>
          <h1 style={{ margin: 0, font: '800 24px/1.1 var(--font)', letterSpacing: '-.03em' }}>Applications</h1>
          <p style={{ margin: '6px 0 0', font: '500 13px/1.4 var(--font)', color: 'var(--text-3)' }}>Track your job applications from saved to offer.</p>
        </div>
      </div>

      {/* Status tabs: roving tabindex, arrow keys move and select */}
      <div
        role="tablist"
        aria-label="Filter by status"
        onKeyDown={onTabKeyDown}
        style={{ display: 'flex', gap: 4, marginBottom: 14, flexWrap: 'wrap' }}
      >
        {TABS.map((t) => {
          const active = t.key === tab;
          return (
            <button
              key={t.key}
              ref={(el) => { tabRefs.current[t.key] = el; }}
              id={`apps-tab-${t.key}`}
              role="tab"
              type="button"
              aria-selected={active}
              aria-controls="apps-panel"
              tabIndex={active ? 0 : -1}
              onClick={() => selectTab(t.key)}
              style={{ height: 34, padding: '0 13px', borderRadius: 'var(--r-md)', border: `1px solid ${active ? 'var(--accent-line)' : 'var(--border)'}`, background: active ? 'var(--accent-soft)' : 'var(--surface-2)', color: active ? 'var(--accent)' : 'var(--text-3)', font: '600 12px/1 var(--font)', cursor: 'pointer' }}
            >
              {t.label}
            </button>
          );
        })}
      </div>

      {/* Bulk bar */}
      {liveApply && selected.size > 0 && (
        <div style={{ ...card, display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 12, flexWrap: 'wrap', padding: '11px 16px', marginBottom: 12, borderColor: 'var(--accent-line)', background: 'var(--accent-soft)' }}>
          <span style={{ font: '700 12.5px/1 var(--font)', color: 'var(--accent)' }}>{selected.size} selected</span>
          <div style={{ display: 'flex', gap: 8 }}>
            <button onClick={() => setSelected(new Set())} style={{ height: 32, padding: '0 12px', borderRadius: 'var(--r-md)', background: 'transparent', border: '1px solid var(--border-2)', color: 'var(--text-2)', font: '600 12px/1 var(--font)', cursor: 'pointer' }}>Clear</button>
            <button onClick={approveSelected} disabled={bulk.isPending} style={{ display: 'inline-flex', alignItems: 'center', gap: 6, height: 32, padding: '0 14px', borderRadius: 'var(--r-md)', background: 'var(--accent)', border: '1px solid var(--accent)', color: 'var(--accent-ink)', font: '700 12px/1 var(--font)', cursor: 'pointer' }}>
              <Icon name="check" size={13} sw={2.2} /> Approve {selected.size}
            </button>
          </div>
        </div>
      )}

      <div id="apps-panel" role="tabpanel" aria-labelledby={`apps-tab-${tab}`}>
        {isError ? (
          <div style={{ ...card }}><Notice text="Couldn't load applications. Retry in a moment." /></div>
        ) : isLoading ? (
          <div style={{ ...card, padding: 8 }}>
            {Array.from({ length: 6 }).map((_, i) => (
              <div key={i} style={{ height: 'var(--row-h)', margin: 4, borderRadius: 'var(--r-sm)', background: 'linear-gradient(90deg,var(--surface-2),var(--hover),var(--surface-2))', backgroundSize: '200% 100%', animation: 'aaShimmer 1.3s linear infinite' }} />
            ))}
          </div>
        ) : (
          <div style={{ ...card, overflow: 'hidden', padding: items.length === 0 ? 0 : 4 }}>
            <ResponsiveTable
              columns={columns}
              rows={items}
              getRowKey={(a) => a.id}
              onRowClick={(a) => navigate(`/applications/${a.id}`)}
              rowHref={(a) => `/applications/${a.id}`}
              caption={`${tabLabel} applications`}
              emptyState={
                <div style={{ padding: '46px 20px', textAlign: 'center', color: 'var(--text-3)' }}>
                  <div style={{ display: 'inline-grid', placeItems: 'center', width: 44, height: 44, borderRadius: 12, background: 'var(--surface-2)', color: 'var(--text-4)', marginBottom: 12 }}><Icon name="inbox" size={20} /></div>
                  <div style={{ font: '700 14px/1.2 var(--font)', color: 'var(--text)' }}>Nothing here yet</div>
                  <p style={{ margin: '6px 0 0', font: '500 12px/1.4 var(--font)' }}>No applications match this filter.</p>
                </div>
              }
            />
          </div>
        )}
      </div>
      <Pager page={page} pageSize={PAGE_SIZE} total={data?.total ?? 0} onPage={(p) => { setPage(p); setSelected(new Set()); }} />
    </div>
  );
}

function Notice({ text }: { text: string }) {
  return (
    <div style={{ display: 'flex', alignItems: 'center', gap: 10, padding: '30px 20px', justifyContent: 'center', color: 'var(--text-3)', font: '500 12.5px/1.4 var(--font)' }}>
      <span style={{ color: 'var(--failed)' }}><Icon name="alert" size={16} /></span> {text}
    </div>
  );
}
