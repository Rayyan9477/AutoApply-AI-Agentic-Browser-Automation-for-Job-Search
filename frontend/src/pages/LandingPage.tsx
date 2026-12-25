import { Link } from 'react-router-dom';

import LegalFooter from '@/components/common/LegalFooter';
import BrandMark from '@/components/ui/BrandMark';
import Icon, { type IconName } from '@/components/ui/Icon';
import { useDocumentTitle } from '@/hooks/useDocumentTitle';
import { useFeatures } from '@/hooks/useFeatures';
import { BRAND } from '@/lib/brand';

const FEATURES: { icon: IconName; title: string; sub: string }[] = [
  { icon: 'search', title: 'Find real postings', sub: 'Exa-powered search, ranked by how well each role matches your résumé.' },
  { icon: 'file', title: 'Résumés that pass ATS', sub: 'Tailor and optimize your résumé per role and score every match.' },
  { icon: 'wand', title: 'Cover letters in one click', sub: 'Generate focused cover letters grounded in your résumé and the posting.' },
  { icon: 'bookmark', title: 'You apply, we track', sub: 'Open the posting, apply on the employer site, and mark it applied.' },
  { icon: 'chart', title: 'Insights that matter', sub: 'Funnel, match quality, activity, and AI usage — all in one view.' },
];

const linkBtn = (primary: boolean): React.CSSProperties => ({
  display: 'inline-flex', alignItems: 'center', gap: 8, height: 44, padding: '0 20px', borderRadius: 'var(--r-md)',
  textDecoration: 'none', font: '700 13.5px/1 var(--font)', cursor: 'pointer',
  background: primary ? 'var(--accent)' : 'transparent', border: `1px solid ${primary ? 'var(--accent)' : 'var(--border-2)'}`,
  color: primary ? 'var(--accent-ink)' : 'var(--text)',
  boxShadow: primary ? '0 0 0 1px var(--accent-line),0 8px 24px -10px var(--accent-glow)' : 'none',
});

export default function LandingPage() {
  useDocumentTitle();
  const { features } = useFeatures();
  // Fail-closed default is invite-only until the server's registration mode arrives.
  const betaBadge = features.registration_mode === 'invite' ? 'Private beta, invite only' : features.registration_mode === 'closed' ? 'Private beta, sign-ups closed' : 'Open beta';
  return (
    <div style={{ minHeight: '100vh', background: 'var(--bg)', color: 'var(--text)', fontFamily: 'var(--font)', letterSpacing: '-.01em' }}>
      {/* Nav */}
      <header style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 12, maxWidth: 1120, margin: '0 auto', padding: '16px clamp(16px,4vw,24px)' }}>
        <BrandMark size="md" />
        <nav aria-label="Account" style={{ display: 'flex', alignItems: 'center', gap: 12 }}>
          <Link to="/login" style={{ font: '700 13px/1 var(--font)', color: 'var(--text-2)', textDecoration: 'none' }}>Sign in</Link>
          <Link to="/register" style={{ ...linkBtn(true), height: 40, padding: '0 16px' }}>Get started</Link>
        </nav>
      </header>
      <main id="main">

      {/* Hero */}
      <section aria-labelledby="hero-title" style={{ maxWidth: 820, margin: '0 auto', padding: 'clamp(36px,9vw,70px) clamp(16px,4vw,24px) 40px', textAlign: 'center' }}>
        <div style={{ display: 'inline-flex', alignItems: 'center', gap: 8, flexWrap: 'wrap', justifyContent: 'center', marginBottom: 22 }}>
          <span style={{ display: 'inline-flex', alignItems: 'center', gap: 7, height: 28, padding: '0 12px', borderRadius: 999, background: 'var(--accent-soft)', border: '1px solid var(--accent-line)', color: 'var(--accent)', font: '600 11.5px/1 var(--mono)', letterSpacing: '.04em' }}>
            <span style={{ width: 6, height: 6, borderRadius: '50%', background: 'var(--accent)' }} /> {BRAND.tagline.toUpperCase()}
          </span>
          <span style={{ display: 'inline-flex', alignItems: 'center', height: 28, padding: '0 12px', borderRadius: 999, background: 'var(--surface)', border: '1px solid var(--border)', color: 'var(--text-2)', font: '600 11.5px/1 var(--mono)', letterSpacing: '.02em' }}>
            {betaBadge}
          </span>
        </div>
        <h1 id="hero-title" style={{ margin: 0, font: '800 clamp(32px,9vw,46px)/1.08 var(--font)', letterSpacing: '-.035em' }}>
          Your job search,<br /><span style={{ color: 'var(--accent)' }}>with a copilot.</span>
        </h1>
        <p style={{ margin: '20px auto 0', maxWidth: 560, font: '500 16px/1.5 var(--font)', color: 'var(--text-3)' }}>
          Find roles, see how well you match, tailor your résumé and cover letter, then apply on the employer site and track it here.
        </p>
        <div style={{ display: 'flex', gap: 12, justifyContent: 'center', marginTop: 30, flexWrap: 'wrap' }}>
          <Link to="/register" style={linkBtn(true)}><Icon name="search" size={16} sw={2} /> Get started</Link>
          <Link to="/login" style={linkBtn(false)}>Sign in</Link>
        </div>
      </section>

      {/* Features */}
      <section aria-labelledby="features-title" style={{ maxWidth: 1000, margin: '0 auto', padding: '30px clamp(16px,4vw,24px) 80px' }}>
        <h2 id="features-title" style={{ margin: '0 0 20px', textAlign: 'center', font: '800 clamp(22px,5.5vw,28px)/1.2 var(--font)', letterSpacing: '-.025em' }}>
          What your copilot does
        </h2>
        <ul style={{ listStyle: 'none', margin: 0, padding: 0, display: 'grid', gridTemplateColumns: 'repeat(auto-fit,minmax(min(280px,100%),1fr))', gap: 16 }}>
          {FEATURES.map((f) => (
            <li key={f.title} style={{ background: 'var(--surface)', border: '1px solid var(--border)', borderRadius: 'var(--r-lg)', boxShadow: 'var(--shadow-1)', padding: 20 }}>
              <span style={{ display: 'grid', placeItems: 'center', width: 40, height: 40, borderRadius: 11, background: 'var(--accent-soft)', color: 'var(--accent)', marginBottom: 14 }}><Icon name={f.icon} size={19} /></span>
              <h3 style={{ margin: 0, font: '700 15px/1.3 var(--font)' }}>{f.title}</h3>
              <p style={{ margin: '7px 0 0', font: '500 13px/1.5 var(--font)', color: 'var(--text-3)' }}>{f.sub}</p>
            </li>
          ))}
        </ul>
      </section>
      </main>

      <LegalFooter centered leading={`${BRAND.name} · Private beta · You stay in control.`} style={{ padding: '22px 24px' }} />
    </div>
  );
}
