// Keyboard shortcuts: one definition, read by the pages that handle the keys and by the
// Help menu that lists them, so the list can never drift from what the keys really do.

export const IS_MAC = typeof navigator !== 'undefined'
  && /Mac|iPhone|iPad/i.test((navigator as Navigator & { userAgentData?: { platform?: string } }).userAgentData?.platform
    || navigator.platform || navigator.userAgent);

/** The modifier for app-wide shortcuts, as this computer's keyboard labels it. */
export const MOD_LABEL = IS_MAC ? '⌘' : 'Ctrl';

export interface Shortcut {
  /** What the key does, as the Help menu says it. */
  label: string;
  /** The keys, as shown: each item is one key cap. */
  keys: string[];
}

/** Anywhere in the workspace. */
export const GLOBAL_SHORTCUTS: Shortcut[] = [
  { label: 'Search claims, rules and runs', keys: [MOD_LABEL, 'K'] },
  { label: 'Close a dialog, menu or the tour', keys: ['Esc'] },
];

export type ClaimReviewCommand =
  | 'next' | 'previous' | 'approve' | 'request' | 'reject' | 'edit' | 'fillBlank' | 'openNote' | 'rerun' | 'closeNote';

/** Claim review: the key each command answers to (see keyOf), and how the Help menu shows it. */
export const CLAIM_REVIEW_SHORTCUTS: Array<Shortcut & { command: ClaimReviewCommand; key: string }> = [
  { command: 'next', key: 'j', keys: ['J'], label: 'Next claim' },
  { command: 'previous', key: 'k', keys: ['K'], label: 'Previous claim' },
  { command: 'openNote', key: 'n', keys: ['N'], label: 'Open the next finding to review' },
  { command: 'closeNote', key: 'Escape', keys: ['Esc'], label: 'Close the open finding' },
  { command: 'fillBlank', key: 'f', keys: ['F'], label: 'Fill in a blank field a finding needs' },
  { command: 'edit', key: 'e', keys: ['E'], label: 'Edit the claim' },
  { command: 'request', key: 'i', keys: ['I'], label: 'Request information from the clinic' },
  { command: 'reject', key: 'x', keys: ['X'], label: 'Reject the claim' },
  { command: 'approve', key: 'a', keys: ['A'], label: 'Sign and approve' },
  { command: 'rerun', key: 'rerun', keys: ['Shift', 'R'], label: 'Re-run the rules' },
];

/** The key a keydown means on Claim review: a letter (lower case), Shift+R, or a named key. */
export function keyOf(event: KeyboardEvent): string {
  if (event.key === 'R' && event.shiftKey) return 'rerun';
  return event.key.length === 1 ? event.key.toLowerCase() : event.key;
}

const BY_KEY = new Map(CLAIM_REVIEW_SHORTCUTS.map((item) => [item.key, item.command]));
const BY_COMMAND = new Map(CLAIM_REVIEW_SHORTCUTS.map((item) => [item.command, item]));

export function claimReviewCommand(event: KeyboardEvent): ClaimReviewCommand | undefined {
  return BY_KEY.get(keyOf(event));
}

/** "Shortcut: Shift+R", for a button's tooltip. */
export function shortcutHint(command: ClaimReviewCommand): string {
  return `Shortcut: ${BY_COMMAND.get(command)?.keys.join('+') ?? ''}`;
}

/** The value for a button's aria-keyshortcuts. */
export function ariaShortcut(command: ClaimReviewCommand): string {
  return BY_COMMAND.get(command)?.keys.map((key) => (key === 'Esc' ? 'Escape' : key)).join('+') ?? '';
}
