import { useCallback, useEffect, useMemo, useState } from 'react';
import { useConfirm } from './ConfirmDialog';
import { friendlyError } from '../api/errors';
import { clearSession } from '../api/client';
import { ROLE_SUMMARY } from '../api/permissions';
import {
  createInvitation, createUser, listInvitations, listUsers, MIN_PASSWORD_LENGTH, resetPassword, resetTwoStep, resendInvitation,
  revokeInvitation, ROLE_LABELS, updateUser, type InvitableRole, type Invitation, type Role, type User,
} from '../api/users';

const NEW = 'new';
const NEW_SELECTION_NONE = '';
const INVITE = 'invite';
const INVITABLE: InvitableRole[] = ['reviewer', 'auditor'];
const ROLES = Object.keys(ROLE_LABELS) as Role[];

interface Draft {
  email: string;
  display_name: string;
  role: Role;
  active: boolean;
  password: string;
}

const blankDraft: Draft = { email: '', display_name: '', role: 'reviewer', active: true, password: '' };

/** The signed-in person's email, as the server reported it at sign-in. */
function signedInEmail(): string {
  try {
    return (sessionStorage.getItem('claimguard-demo-actor') ?? '').trim().toLowerCase();
  } catch {
    return '';
  }
}

/** What the chosen role may do, in plain words, beside the role field (security plan Phase 5). */
function RoleSummary({ role }: { role: Role }) {
  return (
    <div className="ad-field" aria-live="polite">
      <span>What this role can do</span>
      <ul className="ad-muted" style={{ margin: 0, paddingLeft: '1.1rem' }}>
        {ROLE_SUMMARY[role].map(line => <li key={line}>{line}</li>)}
      </ul>
    </div>
  );
}

/** The server has already ended this session; leave cleanly instead of failing on the next request. */
function signOutHere() {
  clearSession();
  window.location.assign('/login');
}

/**
 * Accounts are created here by an administrator: by email invitation, where the person
 * sets their own password from a one-time link, or directly with a first password the
 * administrator passes on. Changing a role, disabling an account or setting a new password
 * signs that person out everywhere, so each of those asks first, and says so
 * plainly when the account is your own. Nothing is selected on arrival, so the
 * first form you see is never your own account's.
 */
export default function UserManager() {
  const [users, setUsers] = useState<User[] | null>(null);
  const [invitations, setInvitations] = useState<Invitation[]>([]);
  const [selected, setSelected] = useState<string | null>(null);
  const [draft, setDraft] = useState<Draft>(blankDraft);
  const [newPassword, setNewPassword] = useState('');
  const [query, setQuery] = useState('');
  const [busy, setBusy] = useState(false);
  const confirm = useConfirm();
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');

  const load = useCallback((select?: string) => {
    listUsers()
      .then(list => {
        setUsers(list);
        setSelected(current => select ?? current);
      })
      .catch(e => { setUsers([]); setError(friendlyError(e, e.message)); });
    listInvitations()
      .then(list => setInvitations(list.filter(invitation => invitation.status === 'pending')))
      .catch(() => setInvitations([]));
  }, []);

  useEffect(() => { load(); }, [load]);

  const current = users?.find(user => user.user_id === selected) ?? null;
  const creating = selected === NEW;
  const inviting = selected === INVITE;
  const invitation = invitations.find(item => item.invitation_id === selected) ?? null;
  const me = signedInEmail();
  const isMe = (user: User | null) => !!user && !!me && user.email === me;

  useEffect(() => {
    setDraft(current ? { ...current, password: '' } : blankDraft);
    setNewPassword('');
  }, [current]);

  const choose = (id: string) => { setSelected(id); setError(''); setNotice(''); };

  const shown = useMemo(() => {
    const needle = query.trim().toLowerCase();
    return (users ?? []).filter(user => !needle || `${user.email} ${user.display_name}`.toLowerCase().includes(needle));
  }, [users, query]);

  const run = (action: () => Promise<unknown>, done: string, select?: string) => {
    setBusy(true);
    setError('');
    setNotice('');
    action()
      .then(() => { setNotice(done); load(select); })
      .catch(e => setError(friendlyError(e, e.message)))
      .finally(() => setBusy(false));
  };

  const create = () => {
    const { email, display_name, role, password } = draft;
    setBusy(true);
    setError('');
    setNotice('');
    createUser({ email, display_name, role, password })
      .then(user => { setNotice(`Account created. ${user.email} can sign in with the password you set.`); load(user.user_id); })
      .catch(e => setError(friendlyError(e, e.message)))
      .finally(() => setBusy(false));
  };

  const invite = () => {
    const { email, display_name, role } = draft;
    run(() => createInvitation({ email, display_name, role: role as InvitableRole }),
      `Invitation created for ${email.trim()}. The email goes out within a minute; its link works once, for 24 hours.`, NEW_SELECTION_NONE);
  };

  const save = async () => {
    if (!current) return;
    const changes = {
      ...(draft.display_name !== current.display_name ? { display_name: draft.display_name } : {}),
      ...(draft.role !== current.role ? { role: draft.role } : {}),
      ...(draft.active !== current.active ? { active: draft.active } : {}),
    };
    // A role change or deactivation ends that person's sessions on the server.
    const endsSessions = 'role' in changes || changes.active === false;
    if (endsSessions) {
      const ok = await confirm(isMe(current)
        ? {
          title: 'Change your own account?',
          message: `Saving signs you out here and everywhere${changes.active === false ? ', and you will not be able to sign in again' : ''}.`,
          confirmLabel: 'Save and sign out',
          tone: 'danger',
        }
        : {
          title: `Save changes to ${current.email}?`,
          message: 'Their role or access changes, so they will be signed out everywhere.',
          confirmLabel: 'Save changes',
          tone: 'danger',
        });
      if (!ok) return;
    }
    if (endsSessions && isMe(current)) {
      setBusy(true);
      updateUser(current.user_id, changes).then(signOutHere).catch(e => { setError(friendlyError(e, e.message)); setBusy(false); });
      return;
    }
    run(() => updateUser(current.user_id, changes), 'Saved.');
  };

  const setPassword = async () => {
    if (!current) return;
    if (isMe(current)) {
      if (!(await confirm({
        title: 'Set a new password for your own account?',
        message: 'You will be signed out here and everywhere, then sign in with the new password.',
        confirmLabel: 'Set password and sign out',
        tone: 'danger',
      }))) return;
      setBusy(true);
      resetPassword(current.user_id, newPassword).then(signOutHere).catch(e => { setError(friendlyError(e, e.message)); setBusy(false); });
      return;
    }
    if (!(await confirm({
      title: `Set a new password for ${current.email}?`,
      message: 'They will be signed out everywhere and need the new password to sign in.',
      confirmLabel: 'Set new password',
      tone: 'danger',
    }))) return;
    run(() => resetPassword(current.user_id, newPassword), `New password set. ${current.email} was signed out everywhere.`);
  };

  const clearTwoStep = async () => {
    if (!current) return;
    if (!(await confirm({
      title: `Remove two-step sign-in for ${current.email}?`,
      message: 'They sign in with their password alone, then set two-step sign-in up again. They are signed out everywhere.',
      confirmLabel: 'Remove two-step sign-in',
      tone: 'danger',
    }))) return;
    run(() => resetTwoStep(current.user_id), `Two-step sign-in removed for ${current.email}; they were signed out everywhere.`);
  };

  const dirty = current
    ? draft.display_name !== current.display_name || draft.role !== current.role || draft.active !== current.active
    : false;
  const field = <K extends keyof Draft>(key: K) => (value: Draft[K]) => setDraft(d => ({ ...d, [key]: value }));
  const passwordHint = `At least ${MIN_PASSWORD_LENGTH} characters. Give it to the person directly, not by email.`;

  return (
    <div className="ad-workspace">
      <aside className="ad-list" aria-label="Users">
        <div className="ad-list-head">
          <span>Users {users ? `(${users.length})` : ''}</span>
          <span>
            <button type="button" className="ad-btn is-small" onClick={() => choose(NEW)} disabled={!users}>Add</button>{' '}
            <button type="button" className="ad-btn is-primary is-small"
              onClick={() => { choose(INVITE); setDraft({ ...blankDraft, role: 'reviewer' }); }} disabled={!users}>Invite</button>
          </span>
        </div>
        <label className="ad-search">
          <span className="visually-hidden">Find a user</span>
          <input type="search" placeholder="Find by email or name" value={query} onChange={e => setQuery(e.target.value)} />
        </label>
        <div className="ad-list-body">
          {!users ? (
            <p className="ad-muted">Loading…</p>
          ) : shown.length === 0 ? (
            <p className="ad-muted">{query ? 'Nothing matches.' : 'No accounts yet.'}</p>
          ) : shown.map(user => (
            <button key={user.user_id} type="button" className="ad-item" aria-current={selected === user.user_id || undefined}
              onClick={() => choose(user.user_id)}>
              <span className="ad-item-top">
                <span>{user.display_name}{isMe(user) && <span className="ad-muted"> (you)</span>}</span>
                <span className={`ad-state is-${user.active ? 'pass' : 'na'}`}>{user.active ? 'Active' : 'Disabled'}</span>
              </span>
              <span className="ad-item-sub">{user.email} · {ROLE_LABELS[user.role]}</span>
            </button>
          ))}
          {invitations.length > 0 && (
            <>
              <p className="ad-list-head"><span>Invited ({invitations.length})</span></p>
              {invitations.map(item => (
                <button key={item.invitation_id} type="button" className="ad-item" aria-current={selected === item.invitation_id || undefined}
                  onClick={() => choose(item.invitation_id)}>
                  <span className="ad-item-top">
                    <span>{item.display_name}</span>
                    <span className="ad-state is-review">{item.email_status === 'failed' ? 'Email failed' : 'Invited'}</span>
                  </span>
                  <span className="ad-item-sub">{item.email} · {ROLE_LABELS[item.role]}</span>
                </button>
              ))}
            </>
          )}
        </div>
      </aside>

      <div className="ad-editor is-form">
        {invitation ? (
          <>
            <header className="ad-editor-head is-pinned">
              <div>
                <h2>Invitation: {invitation.display_name}</h2>
                <p className="ad-meta">{invitation.email} · {ROLE_LABELS[invitation.role]} · invited by {invitation.invited_by}</p>
              </div>
            </header>
            <div className="ad-editor-body">
              {error && <p className="ad-error" role="alert">{error}</p>}
              {notice && <p className="ad-callout is-pass" role="status">{notice}</p>}
              <p>
                Email: {invitation.email_status === 'sent' ? 'sent' : invitation.email_status === 'failed' ? 'could not be delivered' : 'waiting to be sent'}.
                {' '}The link expires {new Date(invitation.expires_at).toLocaleString()}.
              </p>
              <p className="ad-hint">Resending makes a new link and the old one stops working.</p>
            </div>
            <footer className="ad-bar is-footer">
              <button type="button" className="ad-btn" disabled={busy}
                onClick={async () => {
                  if (await confirm({
                    title: `Revoke the invitation for ${invitation.email}?`,
                    message: 'The invitation link stops working. You can invite them again later.',
                    confirmLabel: 'Revoke invitation',
                    tone: 'danger',
                  })) run(() => revokeInvitation(invitation.invitation_id), 'Invitation revoked.', NEW_SELECTION_NONE);
                }}>Revoke</button>
              <button type="button" className="ad-btn is-primary" disabled={busy}
                onClick={() => run(() => resendInvitation(invitation.invitation_id), `A new link was sent to ${invitation.email}.`)}>Resend</button>
            </footer>
          </>
        ) : inviting ? (
          <>
            <header className="ad-editor-head is-pinned">
              <div>
                <h2>Invite someone</h2>
                <p className="ad-meta">They get a one-time link by email and set their own password. Invitations grant reviewer or auditor access.</p>
              </div>
            </header>
            <div className="ad-editor-body">
              {error && <p className="ad-error" role="alert">{error}</p>}
              {notice && <p className="ad-callout is-pass" role="status">{notice}</p>}
              <label className="ad-field">
                <span>Email</span>
                <input type="email" value={draft.email} autoComplete="off" onChange={e => field('email')(e.target.value)} />
              </label>
              <label className="ad-field">
                <span>Name</span>
                <input value={draft.display_name} autoComplete="off" onChange={e => field('display_name')(e.target.value)} />
              </label>
              <label className="ad-field">
                <span>Role</span>
                <select value={draft.role} onChange={e => field('role')(e.target.value as Role)}>
                  {INVITABLE.map(role => <option key={role} value={role}>{ROLE_LABELS[role]}</option>)}
                </select>
              </label>
              <RoleSummary role={draft.role} />
            </div>
            <footer className="ad-bar is-footer">
              <span className="ad-muted">The link works once, for 24 hours.</span>
              <button type="button" className="ad-btn is-primary" onClick={invite}
                disabled={busy || !draft.email.trim() || !draft.display_name.trim()}>
                {busy ? 'Sending…' : 'Send invitation'}
              </button>
            </footer>
          </>
        ) : !current && !creating ? (
          <div className="ad-blank">
            {error && <p className="ad-error" role="alert">{error}</p>}
            {notice && <p className="ad-callout is-pass" role="status">{notice}</p>}
            <p>{users ? 'Select an account to edit, or press Invite to add someone.' : 'Loading…'}</p>
          </div>
        ) : (
          <>
            <header className="ad-editor-head is-pinned">
              <div>
                <h2>{current ? <>Edit account: {current.display_name}{isMe(current) && ' (you)'}</> : 'New account'}</h2>
                <p className="ad-meta">{current ? current.email : 'They sign in with this email and the password you set.'}</p>
              </div>
            </header>
            <div className="ad-editor-body">
              {error && <p className="ad-error" role="alert">{error}</p>}
              {notice && <p className="ad-callout is-pass" role="status">{notice}</p>}

              {creating && (
                <label className="ad-field">
                  <span>Email</span>
                  <input type="email" value={draft.email} autoComplete="off" onChange={e => field('email')(e.target.value)} />
                </label>
              )}
              <label className="ad-field">
                <span>Name</span>
                <input value={draft.display_name} autoComplete="off" onChange={e => field('display_name')(e.target.value)} />
              </label>
              <label className="ad-field">
                <span>Role</span>
                <select value={draft.role} onChange={e => field('role')(e.target.value as Role)}>
                  {ROLES.map(role => <option key={role} value={role}>{ROLE_LABELS[role]}</option>)}
                </select>
              </label>
              <RoleSummary role={draft.role} />

              {current ? (
                <>
                  <label className="ad-toggle">
                    <input type="checkbox" checked={draft.active} onChange={e => field('active')(e.target.checked)} />
                    Account active (a disabled account cannot sign in)
                  </label>
                  <section className="ad-section">
                    <label className="ad-field">
                      <span>{isMe(current) ? 'Set a new password for your own account' : `Set a new password for ${current.display_name}`}</span>
                      <input type="password" value={newPassword} autoComplete="new-password" onChange={e => setNewPassword(e.target.value)} />
                    </label>
                    <p className="ad-hint">
                      {isMe(current)
                        ? `At least ${MIN_PASSWORD_LENGTH} characters. You are signed out and sign in again with the new password.`
                        : `${passwordHint} They are signed out everywhere.`}
                    </p>
                    <button type="button" className="ad-btn" onClick={setPassword}
                      disabled={busy || newPassword.length < MIN_PASSWORD_LENGTH}>Set password</button>
                  </section>
                </>
              ) : (
                <>
                  <label className="ad-field">
                    <span>Password</span>
                    <input type="password" value={draft.password} autoComplete="new-password" onChange={e => field('password')(e.target.value)} />
                  </label>
                  <p className="ad-hint">{passwordHint}</p>
                </>
              )}
            </div>
            <footer className="ad-bar is-footer">
              {current ? (
                <>
                  <span className={dirty ? 'ad-text-review' : 'ad-muted'}>{dirty ? 'Unsaved changes' : 'All changes saved'}</span>
                  {current.two_step_enabled && (
                    <button type="button" className="ad-btn" onClick={clearTwoStep} disabled={busy}>Reset two-step sign-in</button>
                  )}
                  <button type="button" className="ad-btn" onClick={() => setDraft({ ...current, password: '' })} disabled={!dirty || busy}>Discard</button>
                  <button type="button" className="ad-btn is-primary" onClick={save} disabled={!dirty || busy}>{busy ? 'Saving…' : 'Save'}</button>
                </>
              ) : (
                <>
                  <span className="ad-muted">Nothing is saved until you create the account.</span>
                  <button type="button" className="ad-btn is-primary" onClick={create}
                    disabled={busy || !draft.email.trim() || !draft.display_name.trim() || draft.password.length < MIN_PASSWORD_LENGTH}>
                    {busy ? 'Creating…' : 'Create account'}
                  </button>
                </>
              )}
            </footer>
          </>
        )}
      </div>
    </div>
  );
}
