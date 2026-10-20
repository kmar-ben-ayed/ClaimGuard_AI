import { useMemo, useState, type CSSProperties } from 'react';
import Sentinel from '../components/Sentinel';
import { acceptInvitation, MIN_PASSWORD_LENGTH } from '../api/users';

/** The one-time token travels in the URL fragment, so it never reaches a server log. */
function tokenFromLocation(): string {
  return new URLSearchParams(window.location.hash.replace(/^#/, '')).get('token') ?? '';
}

const fieldStyle: CSSProperties = {
  width: '100%',
  background: 'var(--card-bg)',
  border: '1px solid var(--border)',
  borderRadius: 8,
  padding: '10px 14px',
  fontSize: '0.9375rem',
  color: 'var(--text-primary)',
  fontFamily: 'inherit',
  outline: 'none',
};
const labelStyle: CSSProperties = { display: 'block', fontSize: '0.875rem', fontWeight: 600, color: 'var(--text-primary)', marginBottom: 6 };

export default function AcceptInvitation({ onSignIn }: { onSignIn: () => void }) {
  const token = useMemo(tokenFromLocation, []);
  const [name, setName] = useState('');
  const [password, setPassword] = useState('');
  const [repeat, setRepeat] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [doneFor, setDoneFor] = useState('');

  const mismatch = repeat.length > 0 && repeat !== password;
  const ready = password.length >= MIN_PASSWORD_LENGTH && repeat === password && !busy;

  const submit = (event: React.FormEvent) => {
    event.preventDefault();
    if (!ready) return;
    setBusy(true);
    setError('');
    acceptInvitation(token, name.trim(), password)
      .then(result => {
        setDoneFor(result.email);
        window.history.replaceState(null, '', window.location.pathname); // drop the used token from the address bar
      })
      .catch(e => setError(e.message))
      .finally(() => setBusy(false));
  };

  return (
    <div className="auth-shell" style={{ display: 'flex', minHeight: '100vh', alignItems: 'center', justifyContent: 'center', padding: 16, fontFamily: 'var(--font-sans)' }}>
      <div className="auth-content" style={{ width: '100%', maxWidth: 420 }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: 12, marginBottom: 20 }}>
          <Sentinel state="idle" size={32} />
          <h1 style={{ fontSize: '1.25rem', margin: 0 }}>Set up your account</h1>
        </div>

        {doneFor ? (
          <>
            <p role="status">Your account for {doneFor} is ready. Sign in with the password you just chose.</p>
            <button type="submit" onClick={onSignIn} style={{ ...fieldStyle, marginTop: 16, cursor: 'pointer', fontWeight: 600, background: 'var(--accent-ink)', color: 'var(--card-bg)', border: 'none' }}>
              Go to sign in
            </button>
          </>
        ) : !token ? (
          <p role="alert">This invitation link is incomplete. Open the link from your invitation email again, or ask an administrator for a new one.</p>
        ) : (
          <form onSubmit={submit} style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
            <p style={{ margin: 0 }}>Choose the password you will sign in with. Nobody else sees it, including the administrator who invited you.</p>
            {error && <p role="alert" className="auth-error" style={{ margin: 0, color: 'var(--status-fail-ink)' }}>{error}</p>}
            <div>
              <label htmlFor="invite-name" style={labelStyle}>Your name (optional)</label>
              <input id="invite-name" value={name} autoComplete="name" onChange={e => setName(e.target.value)} style={fieldStyle}
                placeholder="As it should appear in the app" />
            </div>
            <div>
              <label htmlFor="invite-password" style={labelStyle}>Password</label>
              <input id="invite-password" type="password" value={password} autoComplete="new-password" required
                onChange={e => setPassword(e.target.value)} style={fieldStyle} />
              <p style={{ fontSize: '0.8125rem', margin: '6px 0 0' }}>At least {MIN_PASSWORD_LENGTH} characters.</p>
            </div>
            <div>
              <label htmlFor="invite-repeat" style={labelStyle}>Repeat password</label>
              <input id="invite-repeat" type="password" value={repeat} autoComplete="new-password" required
                onChange={e => setRepeat(e.target.value)} style={fieldStyle} aria-invalid={mismatch || undefined} />
              {mismatch && <p style={{ fontSize: '0.8125rem', margin: '6px 0 0', color: 'var(--status-fail-ink)' }}>The passwords do not match.</p>}
            </div>
            <button type="submit" disabled={!ready}
              style={{ ...fieldStyle, cursor: ready ? 'pointer' : 'default', fontWeight: 600, background: 'var(--accent-ink)', color: 'var(--card-bg)', border: 'none', opacity: ready ? 1 : 0.6 }}>
              {busy ? 'Setting up…' : 'Create my account'}
            </button>
          </form>
        )}
      </div>
    </div>
  );
}
