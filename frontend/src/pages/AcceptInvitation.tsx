import { useState } from 'react';
import { useNavigate } from 'react-router-dom';
import Sentinel from '../components/Sentinel';
import { acceptInvitation } from '../api/client';

export default function AcceptInvitation() {
  const navigate = useNavigate();
  const [displayName, setDisplayName] = useState('');
  const [password, setPassword] = useState('');
  const [confirmation, setConfirmation] = useState('');
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState('');
  const token = new URLSearchParams(window.location.hash.slice(1)).get('token') || '';

  const submit = async (event: React.FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    setMessage('');
    if (!token) {
      setMessage('This invitation link is missing its token. Ask an administrator to resend it.');
      return;
    }
    if (password !== confirmation) {
      setMessage('The passwords do not match.');
      return;
    }
    setBusy(true);
    try {
      await acceptInvitation(token, displayName, password);
      navigate('/login', { replace: true, state: { invitationAccepted: true } });
    } catch (error) {
      setMessage(error instanceof Error ? error.message : 'Could not accept this invitation.');
    } finally {
      setBusy(false);
    }
  };

  return (
    <main style={{
      minHeight: '100vh',
      display: 'grid',
      placeItems: 'center',
      padding: 24,
      background: 'var(--canvas-bg)',
      fontFamily: 'var(--font-sans)',
    }}>
      <section style={{
        width: '100%',
        maxWidth: 440,
        padding: 32,
        border: '1px solid var(--card-border)',
        borderRadius: 14,
        background: 'var(--card-bg)',
        boxShadow: 'var(--card-shadow)',
      }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: 10, marginBottom: 28 }}>
          <Sentinel state="idle" size={32} />
          <strong style={{ color: 'var(--text-primary)', fontSize: '1.15rem' }}>ClaimGuard</strong>
        </div>
        <h1 style={{ color: 'var(--text-primary)', fontSize: '1.5rem', margin: '0 0 8px' }}>
          Complete your account
        </h1>
        <p style={{ color: 'var(--text-secondary)', lineHeight: 1.55, margin: '0 0 24px' }}>
          Choose the name shown to your teammates and set a password. This invitation can only be used once.
        </p>
        {message && (
          <div role="alert" style={{
            padding: 12,
            marginBottom: 18,
            borderRadius: 8,
            color: 'var(--status-fail-ink)',
            background: 'var(--status-fail-bg)',
            border: '1px solid var(--status-fail-border)',
          }}>{message}</div>
        )}
        <form onSubmit={submit} style={{ display: 'grid', gap: 16 }}>
          <label style={{ display: 'grid', gap: 6, color: 'var(--text-primary)', fontWeight: 600 }}>
            Name shown in ClaimGuard
            <input
              type="text"
              autoComplete="name"
              minLength={1}
              maxLength={120}
              required
              value={displayName}
              onChange={event => setDisplayName(event.target.value)}
              style={{ padding: '10px 12px', borderRadius: 8, border: '1px solid var(--border)', background: 'var(--canvas-bg)', color: 'var(--text-primary)' }}
            />
          </label>
          <label style={{ display: 'grid', gap: 6, color: 'var(--text-primary)', fontWeight: 600 }}>
            Password (12 characters minimum)
            <input
              type="password"
              autoComplete="new-password"
              minLength={12}
              maxLength={128}
              required
              value={password}
              onChange={event => setPassword(event.target.value)}
              style={{ padding: '10px 12px', borderRadius: 8, border: '1px solid var(--border)', background: 'var(--canvas-bg)', color: 'var(--text-primary)' }}
            />
          </label>
          <label style={{ display: 'grid', gap: 6, color: 'var(--text-primary)', fontWeight: 600 }}>
            Confirm password
            <input
              type="password"
              autoComplete="new-password"
              minLength={12}
              maxLength={128}
              required
              value={confirmation}
              onChange={event => setConfirmation(event.target.value)}
              style={{ padding: '10px 12px', borderRadius: 8, border: '1px solid var(--border)', background: 'var(--canvas-bg)', color: 'var(--text-primary)' }}
            />
          </label>
          <button className="btn btn-primary" type="submit" disabled={busy} style={{ padding: '11px 16px' }}>
            {busy ? 'Activating account…' : 'Set password and activate'}
          </button>
        </form>
        <button type="button" onClick={() => navigate('/login')} style={{
          width: '100%',
          marginTop: 14,
          padding: 10,
          border: 0,
          background: 'transparent',
          color: 'var(--accent)',
          cursor: 'pointer',
        }}>Back to sign in</button>
      </section>
    </main>
  );
}
