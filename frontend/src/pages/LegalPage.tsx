import { Link } from 'react-router-dom';

import LegalFooter from '@/components/common/LegalFooter';
import BrandMark from '@/components/ui/BrandMark';
import Icon from '@/components/ui/Icon';
import {
  DRAFT_LEGAL_BANNER,
  LEGAL_IS_PLACEHOLDER,
  LEGAL_LAST_UPDATED,
  LEGAL_OPERATOR,
  PRIVACY_SECTIONS,
  TERMS_SECTIONS,
} from '@/content/legal';
import { useDocumentTitle } from '@/hooks/useDocumentTitle';
import { useFeatures } from '@/hooks/useFeatures';
import { BRAND } from '@/lib/brand';
import { useAuthStore } from '@/store/useAuthStore';

interface LegalPageProps {
  doc: 'terms' | 'privacy';
}

/** Public placeholder page for /terms and /privacy, accessible both signed in and signed out. */
export default function LegalPage({ doc }: LegalPageProps) {
  const { features } = useFeatures();
  const status = useAuthStore((s) => s.status);
  const isAuthenticated = status === 'authenticated';

  const isTerms = doc === 'terms';
  const title = isTerms ? 'Terms of Service' : 'Privacy Policy';
  const sections = isTerms ? TERMS_SECTIONS : PRIVACY_SECTIONS;
  const supportEmail = features.support_email || LEGAL_OPERATOR.contactEmail;
  const siblingTo = isTerms ? '/privacy' : '/terms';
  const siblingLabel = isTerms ? 'Privacy Policy' : 'Terms of Service';
  useDocumentTitle(title);

  return (
    <div
      style={{
        minHeight: '100vh',
        display: 'flex',
        flexDirection: 'column',
        background: 'var(--bg)',
        color: 'var(--text)',
        fontFamily: 'var(--font)',
        letterSpacing: '-.01em',
      }}
    >
      <header
        style={{
          width: '100%',
          maxWidth: 880,
          margin: '0 auto',
          padding: '16px clamp(16px,4vw,24px)',
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'space-between',
          gap: 16,
          flexWrap: 'wrap',
        }}
      >
        <Link to={isAuthenticated ? '/dashboard' : '/'} style={{ textDecoration: 'none', color: 'inherit' }}>
          <BrandMark size="md" />
        </Link>
        <div style={{ display: 'flex', alignItems: 'center', gap: 16, flexWrap: 'wrap' }}>
          <Link
            to={siblingTo}
            style={{ font: '600 12.5px/1 var(--font)', color: 'var(--text-3)', textDecoration: 'none' }}
          >
            {siblingLabel}
          </Link>
          <Link
            to={isAuthenticated ? '/dashboard' : '/'}
            style={{
              display: 'inline-flex',
              alignItems: 'center',
              gap: 6,
              height: 34,
              padding: '0 13px',
              borderRadius: 'var(--r-md)',
              border: '1px solid var(--border-2)',
              color: 'var(--text-2)',
              textDecoration: 'none',
              font: '600 12.5px/1 var(--font)',
            }}
          >
            {isAuthenticated ? 'Back to dashboard' : 'Back to home'}
          </Link>
        </div>
      </header>

      <main style={{ flex: '1 0 auto', width: '100%', maxWidth: 880, margin: '0 auto', padding: '12px clamp(16px,4vw,24px) 48px' }}>
        {LEGAL_IS_PLACEHOLDER && (
          <div
            role="status"
            style={{
              display: 'flex',
              alignItems: 'center',
              gap: 10,
              padding: '12px 15px',
              marginBottom: 22,
              borderRadius: 'var(--r-md)',
              background: 'var(--review-soft)',
              border: '1px solid var(--review-line)',
              color: 'var(--review)',
              font: '600 13px/1.45 var(--font)',
            }}
          >
            <Icon name="alert" size={16} />
            <span>{DRAFT_LEGAL_BANNER}</span>
          </div>
        )}

        <div style={{ marginBottom: 24 }}>
          <h1 style={{ margin: '0 0 10px', font: '800 clamp(26px,7vw,32px)/1.15 var(--font)', letterSpacing: '-.03em' }}>
            {title}
          </h1>
          <div
            style={{
              display: 'flex',
              alignItems: 'center',
              flexWrap: 'wrap',
              gap: 16,
              font: '500 12px/1.4 var(--mono)',
              color: 'var(--text-3)',
            }}
          >
            <span>Version: {features.terms_version || 'Draft'}</span>
            <span>Last updated: {LEGAL_IS_PLACEHOLDER ? 'Draft' : LEGAL_LAST_UPDATED}</span>
            <span>
              Operator: {LEGAL_OPERATOR.name}, {LEGAL_OPERATOR.country}
            </span>
          </div>
        </div>

        <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
          {sections.map((section) => (
            <section
              key={section.id}
              id={section.id}
              style={{
                background: 'var(--surface)',
                border: '1px solid var(--border)',
                borderRadius: 'var(--r-lg)',
                padding: 'clamp(16px,4vw,20px) clamp(16px,4vw,22px)',
                boxShadow: 'var(--shadow-1)',
              }}
            >
              <h2 style={{ margin: '0 0 10px', font: '700 17px/1.3 var(--font)', letterSpacing: '-.015em' }}>
                {section.title}
              </h2>
              <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
                {section.body.map((paragraph, index) => (
                  <p
                    key={index}
                    style={{
                      margin: 0,
                      font: '500 13.5px/1.6 var(--font)',
                      color: 'var(--text-2)',
                      overflowWrap: 'anywhere',
                    }}
                  >
                    {paragraph.split(LEGAL_OPERATOR.contactEmail).join(supportEmail)}
                  </p>
                ))}
              </div>
            </section>
          ))}
        </div>
      </main>

      <LegalFooter
        leading={`${BRAND.name} · Private beta`}
        style={{ width: '100%', maxWidth: 880, margin: '0 auto' }}
      />
    </div>
  );
}
