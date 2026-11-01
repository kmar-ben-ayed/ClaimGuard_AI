import { useEffect, useState, type CSSProperties, type FormEvent } from 'react';
import { useConfirm } from './ConfirmDialog';
import {
  ApiError, clearSession, confirmTwoStep, disableTwoStep, listSessions, revokeAllSessions, startTwoStep,
  type SessionInfo,
} from '../api/client';

// Two-step sign-in and the person's own sessions, on the Profile page (security review E3).
// Same card look as the rest of the page.

const card: CSSProperties = { background: 'var(--card-bg)', border: '1px solid var(--card-border)', borderRadius: 10, overflow: 'hidden', boxShadow: 'var(--card-shadow)', marginBottom: 20 };
const head: CSSProperties = { padding: '16px 20px', borderBottom: '1px solid var(--card-border)', fontWeight: 600, fontSize: '0.875rem', color: 'var(--text-primary)' };
const body: CSSProperties = { padding: 20, fontSize: '0.875rem', color: 'var(--text-secondary)' };
const input: CSSProperties = { background: 'var(--card-bg)', border: '1px solid var(--border)', borderRadius: 8, padding: '8px 12px', fontSize: '0.9375rem', fontFamily: 'var(--font-mono)', letterSpacing: '0.12em', color: 'var(--text-primary)', width: 140 };
const button: CSSProperties = { background: 'var(--accent)', color: 'var(--card-bg)', border: 'none', borderRadius: 8, padding: '8px 14px', fontWeight: 600, fontFamily: 'inherit', cursor: 'pointer' };
const quiet: CSSProperties = { ...button, background: 'transparent', color: 'var(--accent)', border: '1px solid var(--card-border)' };
const mono: CSSProperties = { fontFamily: 'var(--font-mono)', color: 'var(--text-primary)', overflowWrap: 'anywhere' };

function when(value: string): string {
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'short' });
}

function messageOf(error: unknown): string {
  return error instanceof ApiError || error instanceof Error ? error.message : 'Something went wrong. Try again.';
}

export default function SignInSecurity({ twoStepEnabled }: { twoStepEnabled: boolean }) {
  const [enabled, setEnabled] = useState(twoStepEnabled);
  const [setup, setSetup] = useState<{ secret: string; otpauth_uri: string } | null>(null);
  const [code, setCode] = useState('');
  const [recovery, setRecovery] = useState<string[] | null>(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const askConfirm = useConfirm();
  const [sessions, setSessions] = useState<SessionInfo[] | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    listSessions(controller.signal).then(r => setSessions(r.sessions)).catch(() => setSessions([]));
    return () => controller.abort();
  }, []);

  const run = async (action: () => Promise<void>) => {
    setBusy(true);
    setError('');
    try {
      await action();
    } catch (cause) {
      setError(messageOf(cause));
    } finally {
      setBusy(false);
    }
  };

  const begin = () => run(async () => { setSetup(await startTwoStep()); setCode(''); });
  const confirm = (e: FormEvent) => {
    e.preventDefault();
    void run(async () => {
      const result = await confirmTwoStep(code.trim());
      setRecovery(result.recovery_codes);
      setSetup(null);
      setEnabled(true);
      setCode('');
    });
  };
  const turnOff = (e: FormEvent) => {
    e.preventDefault();
    void run(async () => { await disableTwoStep(code.trim()); setEnabled(false); setRecovery(null); setCode(''); });
  };
  const signOutEverywhere = async () => {
    if (!(await askConfirm({
      title: 'Sign out on every device?',
      message: 'This ends every session for your account, this one included. You will need to sign in again.',
      confirmLabel: 'Sign out everywhere',
      tone: 'danger',
    }))) return;
    void run(async () => {
      await revokeAllSessions();
      clearSession();
      window.location.assign('/login');
    });
  };

  return (
    <>
      <div style={card}>
        <div style={head}>Two-step sign-in</div>
        <div style={body}>
          {recovery ? (
            <>
              <p style={{ marginTop: 0, color: 'var(--text-primary)', fontWeight: 600 }}>Two-step sign-in is on. Save these recovery codes now.</p>
              <p>Each works once, instead of a code from your phone. They are not shown again.</p>
              <ul style={{ ...mono, columns: 2, paddingLeft: '1.2rem' }}>{recovery.map(c => <li key={c}>{c}</li>)}</ul>
              <button type="button" style={quiet} onClick={() => setRecovery(null)}>I saved them</button>
            </>
          ) : enabled ? (
            <form onSubmit={turnOff} style={{ display: 'flex', flexWrap: 'wrap', gap: 10, alignItems: 'center' }}>
              <span style={{ flexBasis: '100%' }}>On: signing in asks for a code from your authenticator app. To turn it off, enter a current code.</span>
              <input style={input} value={code} onChange={e => setCode(e.target.value)} inputMode="numeric" autoComplete="one-time-code" aria-label="Authentication code" placeholder="123456" />
              <button type="submit" style={quiet} disabled={busy || !code.trim()}>Turn off</button>
            </form>
          ) : setup ? (
            <form onSubmit={confirm}>
              <p style={{ marginTop: 0 }}>In your authenticator app, add an account with this key (or open the link on your phone):</p>
              <p style={{ ...mono, fontSize: '1rem', letterSpacing: '0.08em' }}>{setup.secret.match(/.{1,4}/g)?.join(' ')}</p>
              <p style={{ ...mono, fontSize: '0.75rem' }}>{setup.otpauth_uri}</p>
              <div style={{ display: 'flex', gap: 10, alignItems: 'center', marginTop: 12 }}>
                <input style={input} value={code} onChange={e => setCode(e.target.value)} inputMode="numeric" autoComplete="one-time-code" aria-label="Code from the app" placeholder="123456" autoFocus />
                <button type="submit" style={button} disabled={busy || !code.trim()}>Turn on</button>
                <button type="button" style={quiet} onClick={() => setSetup(null)}>Cancel</button>
              </div>
            </form>
          ) : (
            <div style={{ display: 'flex', flexWrap: 'wrap', gap: 12, alignItems: 'center' }}>
              <span style={{ flex: 1, minWidth: 220 }}>Off. With it on, signing in also asks for a code from an authenticator app. Administrators need it to change rules, data or accounts.</span>
              <button type="button" style={button} onClick={begin} disabled={busy}>Set up</button>
            </div>
          )}
          {error && <p role="alert" style={{ color: 'var(--status-fail-ink)', marginBottom: 0 }}>{error}</p>}
        </div>
      </div>

      <div style={card}>
        <div style={head}>Sessions</div>
        <div style={body}>
          {sessions === null ? 'Loading…' : sessions.length === 0 ? 'No other sessions.' : (
            <ul style={{ listStyle: 'none', padding: 0, margin: '0 0 14px', display: 'grid', gap: 8 }}>
              {sessions.map(s => (
                <li key={s.session_id} style={{ display: 'flex', flexWrap: 'wrap', gap: 8, justifyContent: 'space-between' }}>
                  <span style={{ color: 'var(--text-primary)' }}>{s.current ? 'This browser' : 'Another sign-in'}</span>
                  <span>Started {when(s.created_at)} · last used {when(s.last_seen_at)}</span>
                </li>
              ))}
            </ul>
          )}
          <p style={{ marginTop: 0 }}>A session ends after 8 hours, or after 30 minutes without use.</p>
          <button type="button" style={quiet} onClick={signOutEverywhere} disabled={busy}>Sign out everywhere</button>
        </div>
      </div>
    </>
  );
}
