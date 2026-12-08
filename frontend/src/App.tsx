import { Routes, Route } from 'react-router-dom';

import AppLayout from '@/components/layout/AppLayout';
import Toaster from '@/components/ui/Toaster';
import OfflineBanner from '@/components/ui/OfflineBanner';
import DashboardPage from '@/pages/DashboardPage';
import JobSearchPage from '@/pages/JobSearchPage';
import ApplicationsPage from '@/pages/ApplicationsPage';
import AppDetailPage from '@/pages/AppDetailPage';
import ResumesPage from '@/pages/ResumesPage';
import SettingsPage from '@/pages/SettingsPage';
import AnalyticsPage from '@/pages/AnalyticsPage';
import AdminPage from '@/pages/AdminPage';
import OnboardingPage from '@/pages/OnboardingPage';
import LandingPage from '@/pages/LandingPage';
import LoginPage from '@/pages/LoginPage';
import RegisterPage from '@/pages/RegisterPage';
import ForgotPasswordPage from '@/pages/ForgotPasswordPage';
import ResetPasswordPage from '@/pages/ResetPasswordPage';
import VerifyEmailPage from '@/pages/VerifyEmailPage';
import LegalPage from '@/pages/LegalPage';
import SystemStatePage from '@/pages/SystemStatePage';
import { RequireAuth } from '@/components/auth/RequireAuth';
import { RequireSuperuser } from '@/components/auth/RequireSuperuser';
import { PublicOnly } from '@/components/auth/PublicOnly';
import { useAuthStore } from '@/store/useAuthStore';

function NotFoundRoute() {
  const status = useAuthStore((s) => s.status);
  if (status === 'loading') return null;
  if (status === 'authenticated') {
    return (
      <AppLayout>
        <SystemStatePage code="404" inShell />
      </AppLayout>
    );
  }
  return <SystemStatePage code="404" signedOut />;
}

function App() {
  return (
    <>
      <OfflineBanner />

      <Routes>
        <Route path="/" element={<PublicOnly><LandingPage /></PublicOnly>} />
        <Route path="/login" element={<PublicOnly><LoginPage /></PublicOnly>} />
        <Route path="/register" element={<PublicOnly redirectTo="/onboarding"><RegisterPage /></PublicOnly>} />
        <Route path="/forgot-password" element={<PublicOnly><ForgotPasswordPage /></PublicOnly>} />
        <Route path="/reset-password" element={<PublicOnly><ResetPasswordPage /></PublicOnly>} />
        {/* Not wrapped in PublicOnly: the link works whether or not the user is signed in. */}
        <Route path="/verify-email" element={<VerifyEmailPage />} />
        <Route path="/terms" element={<LegalPage doc="terms" />} />
        <Route path="/privacy" element={<LegalPage doc="privacy" />} />
        <Route path="/onboarding" element={<RequireAuth><OnboardingPage /></RequireAuth>} />
        <Route
          element={
            <RequireAuth>
              <AppLayout />
            </RequireAuth>
          }
        >
          <Route path="/dashboard" element={<DashboardPage />} />
          <Route path="/jobs" element={<JobSearchPage />} />
          <Route path="/applications" element={<ApplicationsPage />} />
          <Route path="/applications/:id" element={<AppDetailPage />} />
          <Route path="/resumes" element={<ResumesPage />} />
          <Route path="/settings" element={<SettingsPage />} />
          <Route path="/analytics" element={<AnalyticsPage />} />
          <Route path="/admin" element={<RequireSuperuser><AdminPage /></RequireSuperuser>} />
        </Route>
        {/* Outside RequireAuth so a mistyped URL shows a 404 to signed-out visitors too. */}
        <Route path="*" element={<NotFoundRoute />} />
      </Routes>

      <Toaster />
    </>
  );
}

export default App;
