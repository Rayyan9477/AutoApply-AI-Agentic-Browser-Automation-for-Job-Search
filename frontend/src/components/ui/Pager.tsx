import Icon from '@/components/ui/Icon';

interface PagerProps {
  page: number;
  pageSize: number;
  total: number;
  onPage: (page: number) => void;
}

const btn = (disabled: boolean): React.CSSProperties => ({
  display: 'inline-flex', alignItems: 'center', gap: 5, height: 30, padding: '0 11px',
  borderRadius: 'var(--r-md)', background: 'var(--surface-2)', border: '1px solid var(--border)',
  color: 'var(--text-2)', font: '600 12px/1 var(--font)',
  cursor: disabled ? 'not-allowed' : 'pointer', opacity: disabled ? 0.5 : 1,
});

/** Prev / "Page X of Y" / Next. Renders nothing when everything fits on one page. */
export default function Pager({ page, pageSize, total, onPage }: PagerProps) {
  const totalPages = Math.max(1, Math.ceil(total / pageSize));
  if (totalPages <= 1) return null;
  const atStart = page <= 1;
  const atEnd = page >= totalPages;
  return (
    <nav aria-label="Pagination" style={{ display: 'flex', alignItems: 'center', justifyContent: 'center', gap: 12, marginTop: 14 }}>
      <button type="button" aria-label="Previous page" disabled={atStart} onClick={() => onPage(page - 1)} style={btn(atStart)}>
        <Icon name="chevL" size={14} /> Prev
      </button>
      <span style={{ font: '600 12px/1 var(--mono)', color: 'var(--text-3)' }}>Page {page} of {totalPages}</span>
      <button type="button" aria-label="Next page" disabled={atEnd} onClick={() => onPage(page + 1)} style={btn(atEnd)}>
        Next <Icon name="chevR" size={14} />
      </button>
    </nav>
  );
}
