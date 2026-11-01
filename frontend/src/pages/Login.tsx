import { useState } from 'react';
import BrandLogo from '../components/BrandLogo';
import ThemeToggle from '../components/ThemeToggle';
import '../styles/auth-brand.css';
// TEMPORARY, for the competition judges: remove after judging (see components/SetupCommands.tsx).
import SetupCommands, { ResetPasswordCommand } from '../components/SetupCommands';

type LoginState = 'idle' | 'loading' | 'error' | 'forgot';

interface LoginProps {
  onLogin: (email: string, password: string, remember: boolean, code?: string) => Promise<void> | void;
  theme: 'light' | 'dark';
  onToggleTheme: () => void;
}

export default function Login({ onLogin, theme, onToggleTheme }: LoginProps) {
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [remember, setRemember] = useState(false);
  const [showPassword, setShowPassword] = useState(false);
  const [loginState, setLoginState] = useState<LoginState>('idle');
  // Set when the server could not check the password at all (its database is down), so the
  // page does not wrongly say the password was incorrect.
  const [unavailable, setUnavailable] = useState(false);
  // Two-step sign-in: asked for only once the server says this account uses it.
  const [needsCode, setNeedsCode] = useState(false);
  const [code, setCode] = useState('');
  const [codeWrong, setCodeWrong] = useState(false);

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!email || !password || (needsCode && !code.trim())) return;
    setLoginState('loading');
    try {
      await onLogin(email, password, remember, needsCode ? code.trim() : undefined);
    } catch (error) {
      const reason = (error as { code?: string } | null)?.code;
      if (reason === 'two_step_required') {
        setNeedsCode(true);
        setLoginState('idle');
        return;
      }
      setCodeWrong(reason === 'two_step_failed');
      setUnavailable(reason === 'database_unavailable');
      setLoginState('error');
    }
  };

  return (
    <div
      style={{
        display: 'flex',
        minHeight: '100vh',
        fontFamily: 'var(--font-sans)',
        overflow: 'hidden',
      }}
      className="auth-shell"
    >
      {/* Left — branding panel */}
      <div
        style={{
          width: '43%',
          background: 'var(--sidebar-bg)',
          display: 'flex',
          flexDirection: 'column',
          padding: '40px clamp(28px, 4vw, 56px)',
          position: 'relative',
          overflow: 'hidden',
        }}
        className="auth-brand"
      >
        {/* Ambient background: masked grid and two slowly drifting glows. */}
        <div className="auth-bg" aria-hidden="true">
          <span className="auth-bg-grid" />
          <span className="auth-bg-glow is-a" />
          <span className="auth-bg-glow is-b" />
        </div>

        {/* Logo */}
        <div className="auth-brand-logo">
          <BrandLogo size={38} />
        </div>

        {/* Centre: an animated shield being inspected, then the message. */}
        <div className="auth-brand-center">
          <div className="auth-visual" aria-hidden="true">
            <span className="auth-pulse" />
            <span className="auth-pulse is-late" />
            <span className="auth-ring is-outer"><i /></span>
            <span className="auth-ring is-inner"><i /></span>
            <span className="auth-core">
              <svg width="64" height="64" viewBox="0 0 24 24" fill="none">
                <defs>
                  <linearGradient id="auth-shield" x1="4" y1="2" x2="20" y2="22" gradientUnits="userSpaceOnUse">
                    <stop offset="0" stopColor="#00f2fe" />
                    <stop offset="1" stopColor="#4facfe" />
                  </linearGradient>
                </defs>
                <path
                  className="auth-shield-outline"
                  pathLength={1}
                  d="M12 2.5l7.5 2.8v6.1c0 4.6-3.1 8.4-7.5 9.6-4.4-1.2-7.5-5-7.5-9.6V5.3L12 2.5z"
                  fill="url(#auth-shield)"
                  fillOpacity="0.14"
                  stroke="url(#auth-shield)"
                  strokeWidth="1.4"
                  strokeLinejoin="round"
                />
                <path
                  className="auth-shield-check"
                  pathLength={1}
                  d="M8.4 12.1l2.5 2.5 4.8-5"
                  stroke="#ffffff"
                  strokeWidth="1.8"
                  strokeLinecap="round"
                  strokeLinejoin="round"
                />
              </svg>
              <span className="auth-scan" />
            </span>
            <span className="auth-tag is-pass">Pass</span>
            <span className="auth-tag is-fail">Fail</span>
            <span className="auth-tag is-uta">Unable to assess</span>
          </div>

          <div className="auth-copy">
            <h2 className="auth-title">
              Evidence before <span className="auth-title-accent">decisions.</span>
            </h2>
            <p className="auth-lede">
              Deterministic checks surface the finding. Source evidence explains why. A reviewer
              remains responsible for the decision.
            </p>
          </div>

          <ul className="auth-points">
            {[
              '15 deterministic validation rules',
              'Evidence paths preserved for review',
              'Reviewer actions recorded to audit',
            ].map((label) => (
              <li key={label}>
                <span className="auth-point-check" aria-hidden="true">
                  <svg width="10" height="10" viewBox="0 0 10 10" fill="none">
                    <path pathLength={1} d="M2 5l2.5 2.5 3.5-4" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round" />
                  </svg>
                </span>
                <span>{label}</span>
              </li>
            ))}
          </ul>
        </div>

        {/* Footer */}
        <p className="auth-brand-foot">© 2026 ClaimGuard AI · Enterprise Edition</p>
      </div>

      {/* Right — form panel */}
      <div
        style={{
          flex: 1,
          background: 'var(--canvas-bg)',
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'center',
          padding: 48,
        }}
        className="auth-form-panel"
      >
        <ThemeToggle theme={theme} onToggle={onToggleTheme} className="auth-theme-toggle" />

        {/* The sign-in card and the account help are two separate cards, stacked. */}
        <div className="auth-stack">
        <div style={{ width: '100%', maxWidth: 420 }} className="auth-content">
          {loginState !== 'forgot' ? (
            <>
              <div style={{ marginBottom: 36 }}>
                <h1
                  style={{
                    fontSize: '1.75rem',
                    fontWeight: 700,
                    color: 'var(--text-primary)',
                    letterSpacing: '-0.03em',
                    marginBottom: 8,
                  }}
                >
                  Welcome back
                </h1>
                <p style={{ fontSize: '0.9375rem', color: 'var(--text-secondary)' }}>
                  Sign in to ClaimGuard AI
                </p>
              </div>

              {/* Error */}
              {loginState === 'error' && (
                <div
                  style={{
                    background: 'var(--status-fail-bg)',
                    border: '1px solid var(--status-fail-border)',
                    borderRadius: 8,
                    padding: '12px 16px',
                    marginBottom: 20,
                    display: 'flex',
                    alignItems: 'center',
                    gap: 10,
                    animation: 'shake 0.3s ease',
                  }}
                  className="auth-error"
                >
                  <svg width="16" height="16" viewBox="0 0 16 16" fill="none">
                    <circle cx="8" cy="8" r="7" stroke="var(--status-fail)" strokeWidth="1.2" />
                    <path d="M8 5v3.5M8 10.5v.5" stroke="var(--status-fail)" strokeWidth="1.3" strokeLinecap="round" />
                  </svg>
                  <span style={{ fontSize: '0.875rem', color: 'var(--status-fail-ink)', fontWeight: 500 }}>
                    {unavailable
                      ? 'Sign-in is paused because the database is unavailable. Try again in a moment.'
                      : codeWrong
                        ? 'That code is not right, or it was already used. Wait for the next code and try again.'
                        : 'Email or password is incorrect, or the account is locked or disabled. Ask an administrator if you need access.'}
                  </span>
                </div>
              )}

              <form onSubmit={handleSubmit} style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
                {/* Email */}
                <div>
                  <label
                    htmlFor="login-email"
                    style={{ display: 'block', fontSize: '0.875rem', fontWeight: 600, color: 'var(--text-primary)', marginBottom: 6 }}
                  >
                    Email
                  </label>
                  <input
                    id="login-email"
                    type="email"
                    value={email}
                    onChange={(e) => setEmail(e.target.value)}
                    placeholder="you@organization.com"
                    required
                    style={{
                      width: '100%',
                      background: 'var(--card-bg)',
                      border: `1px solid ${loginState === 'error' ? 'var(--status-fail-border)' : 'var(--border)'}`,
                      borderRadius: 8,
                      padding: '10px 14px',
                      fontSize: '0.9375rem',
                      color: 'var(--text-primary)',
                      fontFamily: 'inherit',
                      outline: 'none',
                      transition: 'border-color 0.15s ease',
                    }}
                    onFocus={(e) => (e.target.style.borderColor = 'var(--accent-ink)')}
                    onBlur={(e) => (e.target.style.borderColor = loginState === 'error' ? 'var(--status-fail-border)' : 'var(--border)')}
                  />
                </div>

                {/* Password */}
                <div>
                  <div style={{ display: 'flex', justifyContent: 'space-between', marginBottom: 6 }}>
                    <label htmlFor="login-password" style={{ fontSize: '0.875rem', fontWeight: 600, color: 'var(--text-primary)' }}>
                      Password
                    </label>
                    <button
                      type="button"
                      onClick={() => setLoginState('forgot')}
                      style={{
                        background: 'none',
                        border: 'none',
                        cursor: 'pointer',
                        fontSize: '0.8125rem',
                        color: 'var(--accent)',
                        fontFamily: 'inherit',
                        padding: 0,
                        fontWeight: 500,
                      }}
                    >
                      Need access?
                    </button>
                  </div>
                  <div style={{ position: 'relative' }}>
                    <input
                      id="login-password"
                      type={showPassword ? 'text' : 'password'}
                      value={password}
                      onChange={(e) => setPassword(e.target.value)}
                      placeholder="••••••••"
                      required
                      style={{
                        width: '100%',
                        background: 'var(--card-bg)',
                        border: `1px solid ${loginState === 'error' ? 'var(--status-fail-border)' : 'var(--border)'}`,
                        borderRadius: 8,
                        padding: '10px 44px 10px 14px',
                        fontSize: '0.9375rem',
                        color: 'var(--text-primary)',
                        fontFamily: 'inherit',
                        outline: 'none',
                      }}
                      onFocus={(e) => (e.target.style.borderColor = 'var(--accent-ink)')}
                      onBlur={(e) => (e.target.style.borderColor = loginState === 'error' ? 'var(--status-fail-border)' : 'var(--border)')}
                    />
                    <button
                      type="button"
                      onClick={() => setShowPassword(shown => !shown)}
                      aria-label={showPassword ? 'Hide password' : 'Show password'}
                      aria-pressed={showPassword}
                      aria-controls="login-password"
                      title={showPassword ? 'Hide password' : 'Show password'}
                      style={{
                        position: 'absolute',
                        top: '50%',
                        right: 6,
                        transform: 'translateY(-50%)',
                        width: 32,
                        height: 32,
                        display: 'flex',
                        alignItems: 'center',
                        justifyContent: 'center',
                        background: 'none',
                        border: 'none',
                        borderRadius: 6,
                        color: 'var(--text-secondary)',
                        cursor: 'pointer',
                        padding: 0,
                      }}
                    >
                      <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                        <path d="M2 12s3.6-7 10-7 10 7 10 7-3.6 7-10 7S2 12 2 12z" />
                        <circle cx="12" cy="12" r="3" />
                        {showPassword && <path d="M4 4l16 16" />}
                      </svg>
                    </button>
                  </div>
                </div>

                {needsCode && (
                  <div>
                    <label htmlFor="login-code" style={{ display: 'block', fontSize: '0.875rem', fontWeight: 600, color: 'var(--text-primary)', marginBottom: 6 }}>
                      Authentication code
                    </label>
                    <input
                      id="login-code"
                      value={code}
                      onChange={(e) => setCode(e.target.value)}
                      inputMode="numeric"
                      autoComplete="one-time-code"
                      autoFocus
                      placeholder="123456"
                      required
                      style={{
                        width: '100%',
                        background: 'var(--card-bg)',
                        border: `1px solid ${loginState === 'error' ? 'var(--status-fail-border)' : 'var(--border)'}`,
                        borderRadius: 8,
                        padding: '10px 14px',
                        fontSize: '0.9375rem',
                        letterSpacing: '0.12em',
                        color: 'var(--text-primary)',
                        fontFamily: 'var(--font-mono)',
                        outline: 'none',
                      }}
                    />
                    <p style={{ margin: '6px 0 0', fontSize: '0.8125rem', color: 'var(--text-secondary)' }}>
                      From your authenticator app, or one of your recovery codes.
                    </p>
                  </div>
                )}

                {/* Remember me */}
                <label
                  style={{ display: 'flex', alignItems: 'center', gap: 10, cursor: 'pointer' }}
                >
                  <input
                    type="checkbox"
                    checked={remember}
                    onChange={(e) => setRemember(e.target.checked)}
                    style={{ width: 18, height: 18, margin: 0, accentColor: 'var(--accent)', cursor: 'pointer', flexShrink: 0 }}
                  />
                  <span style={{ fontSize: '0.875rem', color: 'var(--text-secondary)' }}>Remember me</span>
                </label>

                {/* Submit */}
                <button
                  type="submit"
                  disabled={loginState === 'loading'}
                  style={{
                    width: '100%',
                    background: loginState === 'loading' ? 'var(--accent-hover)' : 'var(--accent-ink)',
                    border: 'none',
                    borderRadius: 8,
                    padding: '11px 0',
                    fontSize: '0.9375rem',
                    fontWeight: 600,
                    color: 'var(--card-bg)',
                    cursor: loginState === 'loading' ? 'default' : 'pointer',
                    fontFamily: 'inherit',
                    display: 'flex',
                    alignItems: 'center',
                    justifyContent: 'center',
                    gap: 10,
                    transition: 'background 0.15s ease',
                  }}
                  onMouseEnter={(e) => {
                    if (loginState !== 'loading') (e.currentTarget.style.background = 'var(--accent-hover)');
                  }}
                  onMouseLeave={(e) => {
                    if (loginState !== 'loading') (e.currentTarget.style.background = 'var(--accent-ink)');
                  }}
                >
                  {loginState === 'loading' ? (
                    <>
                      <svg
                        width="16"
                        height="16"
                        viewBox="0 0 16 16"
                        fill="none"
                        style={{ animation: 'sentinel-orbit 0.7s linear infinite' }}
                      >
                        <circle cx="8" cy="8" r="6" stroke="rgba(255,255,255,0.3)" strokeWidth="2" />
                        <path d="M8 2a6 6 0 016 6" stroke="var(--card-bg)" strokeWidth="2" strokeLinecap="round" />
                      </svg>
                      Signing in...
                    </>
                  ) : (
                    'Sign in'
                  )}
                </button>
              </form>
            </>
          ) : (
            /* Access help view */
            <>
              <button
                onClick={() => setLoginState('idle')}
                style={{
                  background: 'none',
                  border: 'none',
                  cursor: 'pointer',
                  display: 'flex',
                  alignItems: 'center',
                  gap: 6,
                  color: 'var(--text-secondary)',
                  fontSize: '0.875rem',
                  fontFamily: 'inherit',
                  padding: 0,
                  marginBottom: 28,
                }}
              >
                <svg width="14" height="14" viewBox="0 0 14 14" fill="none">
                  <path d="M9 2L4 7l5 5" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" strokeLinejoin="round" />
                </svg>
                Back to sign in
              </button>

              <div style={{ marginBottom: 28 }}>
                <h1 style={{ fontSize: '1.5rem', fontWeight: 700, color: 'var(--text-primary)', letterSpacing: '-0.03em', marginBottom: 8 }}>
                  Need access or a new password?
                </h1>
                <p style={{ fontSize: '0.9375rem', color: 'var(--text-secondary)' }}>
                  Accounts and passwords are managed by your administrator. Ask them to create your account or set a new password in Admin, Users.
                </p>
              </div>
            </>
          )}
        </div>
        {/* TEMPORARY, for the competition judges: remove after judging. */}
        {loginState !== 'forgot' ? <SetupCommands /> : <ResetPasswordCommand />}
        </div>
      </div>
    </div>
  );
}
