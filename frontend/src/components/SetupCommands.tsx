import { useState } from 'react';
import '../styles/setup-commands.css';

/* TEMPORARY, FOR THE COMPETITION JUDGES. Remove after judging: delete this file and
   styles/setup-commands.css, and in pages/Login.tsx remove the import and the line
   `{loginState !== 'forgot' ? <SetupCommands /> : <ResetPasswordCommand />}`.

   The app has no self sign-up, so a judge running it locally creates an administrator account
   with create_user.py. This shows the exact command, run from the repository root while the
   stack is up. */

const COMMANDS = {
  create:
    'docker compose exec backend python docker/start.py run src/create_user.py --email judge@example.org --name "Judge"',
  reset:
    'docker compose exec backend python docker/start.py run src/create_user.py --reset-password --email admin@example.org',
};

function CopyCommand({ command, label }: { command: string; label: string }) {
  const [copied, setCopied] = useState(false);
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(command);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1600);
    } catch {
      // Clipboard blocked (insecure origin, permissions): the command stays selectable.
    }
  };
  return (
    <div className="setup-cmd">
      <code aria-label={label}>{command}</code>
      <button type="button" onClick={copy} aria-label={`Copy: ${label}`} className={copied ? 'is-copied' : undefined}>
        {copied ? (
          <svg width="14" height="14" viewBox="0 0 16 16" fill="none" aria-hidden="true">
            <path d="M3.5 8.5l3 3 6-7" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" />
          </svg>
        ) : (
          <svg width="14" height="14" viewBox="0 0 16 16" fill="none" aria-hidden="true">
            <rect x="5" y="5" width="8.5" height="8.5" rx="2" stroke="currentColor" strokeWidth="1.5" />
            <path d="M3 10.5V4a1.5 1.5 0 011.5-1.5H10" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" />
          </svg>
        )}
        <span>{copied ? 'Copied' : 'Copy'}</span>
      </button>
    </div>
  );
}

function JudgesTag() {
  return <span className="setup-judges-tag">For judges</span>;
}

function TerminalIcon() {
  return (
    <span className="setup-help-icon" aria-hidden="true">
      <svg width="16" height="16" viewBox="0 0 16 16" fill="none">
        <rect x="1.5" y="2.5" width="13" height="11" rx="2" stroke="currentColor" strokeWidth="1.4" />
        <path d="M4.5 6.5l2 1.75-2 1.75M8.5 10.5h3" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" strokeLinejoin="round" />
      </svg>
    </span>
  );
}

export function ResetPasswordCommand() {
  return (
    <section className="setup-help" aria-labelledby="setup-reset-title">
      <div className="setup-help-head">
        <TerminalIcon />
        <div>
          <JudgesTag />
          <h2 id="setup-reset-title">Forgot your password?</h2>
          <p>
            Set a new password from a terminal in the project folder. It asks for it twice (at least 12
            characters), clears a lockout and ends open sessions.
          </p>
        </div>
      </div>
      <CopyCommand command={COMMANDS.reset} label="Reset the administrator's password" />
    </section>
  );
}

export default function SetupCommands() {
  return (
    <section className="setup-help" aria-labelledby="setup-help-title">
      <div className="setup-help-head">
        <TerminalIcon />
        <div>
          <JudgesTag />
          <h2 id="setup-help-title">No account yet?</h2>
          <p>Create an administrator account from a terminal in the project folder.</p>
        </div>
      </div>

      <ol className="setup-steps">
        <li>
          <span className="setup-step-text">
            Run this command. Change the email and name if you like; it asks for a password twice
            (at least 12 characters, not shown while typing).
          </span>
          <CopyCommand command={COMMANDS.create} label="Create an administrator account" />
        </li>
        <li>
          <span className="setup-step-text">Sign in above with that email and password.</span>
        </li>
      </ol>
    </section>
  );
}
