import { Link } from 'react-router-dom';

import { useMediaQuery } from './useMediaQuery';

export interface ResponsiveColumn<T> {
  key: string;
  header: string;
  render: (row: T) => React.ReactNode;
  width?: string;
  align?: 'left' | 'right' | 'center';
  hideOnMobile?: boolean;
  primary?: boolean;
}

export interface ResponsiveTableProps<T> {
  columns: ResponsiveColumn<T>[];
  rows: T[];
  getRowKey: (row: T) => string;
  onRowClick?: (row: T) => void;
  rowLabel?: (row: T) => string;
  /** When set, the primary cell renders a real link (the keyboard/screen-reader target) and the row itself is not focusable. */
  rowHref?: (row: T) => string;
  emptyState?: React.ReactNode;
  caption?: string;
  breakpoint?: number;
}

const INTERACTIVE = 'button, a, input, select, textarea, [role="button"]';

const srOnly: React.CSSProperties = {
  position: 'absolute', width: 1, height: 1, padding: 0, margin: -1, overflow: 'hidden',
  clip: 'rect(0,0,0,0)', whiteSpace: 'nowrap', border: 0,
};

const controlReset: React.CSSProperties = {
  display: 'inline', margin: 0, padding: 0, border: 0, background: 'none', color: 'inherit',
  font: 'inherit', textAlign: 'inherit', cursor: 'pointer',
};

export function ResponsiveTable<T>({
  columns, rows, getRowKey, onRowClick, rowLabel, rowHref, emptyState, caption, breakpoint = 700,
}: ResponsiveTableProps<T>) {
  const mobile = useMediaQuery(`(max-width: ${breakpoint}px)`);

  if (rows.length === 0) return <>{emptyState ?? null}</>;

  // The row itself is never a tab stop: its primary cell holds the real control (link or button) and
  // the rest of the row stays clickable by mouse as a convenience.
  const rowProps = (row: T) => {
    if (!onRowClick) return { style: {} as React.CSSProperties };
    return {
      style: { cursor: 'pointer' } as React.CSSProperties,
      onClick: (e: React.MouseEvent<HTMLElement>) => {
        if ((e.target as HTMLElement).closest(INTERACTIVE)) return;
        onRowClick(row);
      },
    };
  };

  const primaryCol = columns.find((x) => x.primary) ?? columns[0];
  const cell = (c: ResponsiveColumn<T>, row: T) => {
    if (!onRowClick || c !== primaryCol) return c.render(row);
    if (rowHref) {
      return (
        <Link to={rowHref(row)} className="aa-rt-row" aria-label={rowLabel?.(row)} style={{ color: 'inherit', textDecoration: 'none' }}>
          {c.render(row)}
        </Link>
      );
    }
    return (
      <button type="button" className="aa-rt-row" aria-label={rowLabel?.(row)} onClick={() => onRowClick(row)} style={controlReset}>
        {c.render(row)}
      </button>
    );
  };

  if (mobile) {
    const primary = columns.find((c) => c.primary) ?? columns[0];
    if (!primary) return null;
    const rest = columns.filter((c) => c !== primary && !c.hideOnMobile);
    return (
      <>
        {caption && <div style={srOnly}>{caption}</div>}
        <ul style={{ listStyle: 'none', margin: 0, padding: 0, display: 'grid', gap: 10 }}>
          {rows.map((row) => {
            const { style, ...rp } = rowProps(row);
            return (
              <li
                key={getRowKey(row)}
                {...rp}
                style={{
                  ...style,
                  background: 'var(--surface)', border: '1px solid var(--border)',
                  borderRadius: 'var(--r-lg)', padding: 14, display: 'grid', gap: 8,
                }}
              >
                <div style={{ font: '600 14px/1.3 var(--font)', color: 'var(--text)' }}>{cell(primary, row)}</div>
                {rest.map((c) => (
                  <div key={c.key} style={{ display: 'flex', justifyContent: 'space-between', gap: 12, alignItems: 'center' }}>
                    <span style={{ font: '500 12px/1.2 var(--font)', color: 'var(--text-3)' }}>{c.header}</span>
                    <span style={{ font: '500 13px/1.3 var(--font)', color: 'var(--text-2)', textAlign: 'right' }}>{c.render(row)}</span>
                  </div>
                ))}
              </li>
            );
          })}
        </ul>
      </>
    );
  }

  return (
    <>
      <table style={{ width: '100%', borderCollapse: 'collapse', font: '500 13px/1.4 var(--font)', color: 'var(--text-2)' }}>
        {caption && <caption style={srOnly}>{caption}</caption>}
        <thead>
          <tr>
            {columns.map((c) => (
              <th
                key={c.key}
                scope="col"
                style={{
                  width: c.width, textAlign: c.align ?? 'left', padding: '10px 12px',
                  font: '600 11px/1.2 var(--font)', color: 'var(--text-3)', textTransform: 'uppercase',
                  letterSpacing: '.04em', borderBottom: '1px solid var(--border)',
                }}
              >
                {c.header}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((row) => {
            const { style, ...rp } = rowProps(row);
            return (
              <tr key={getRowKey(row)} {...rp} style={{ ...style, borderBottom: '1px solid var(--border)' }}>
                {columns.map((c) => (
                  <td key={c.key} style={{ textAlign: c.align ?? 'left', padding: '12px' }}>{cell(c, row)}</td>
                ))}
              </tr>
            );
          })}
        </tbody>
      </table>
    </>
  );
}

export default ResponsiveTable;
