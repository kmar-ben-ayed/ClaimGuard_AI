import type { CardRuleResult } from '../api/claimCards';

/** A status icon to sit beside the status word, so colour is never the only signal. */
export default function StatusIcon({ result, size = 14 }: { result: CardRuleResult; size?: number }) {
  const shape = result === 'FAIL'
    ? <><path d="M8.5 3h7L21 8.5v7L15.5 21h-7L3 15.5v-7z" /><path d="M12 8v5M12 16.5v.01" /></>
    : result === 'UNABLE'
      ? <><path d="M12 3.5 21.5 20h-19z" /><path d="M12 10v4M12 17v.01" /></>
      : result === 'REVIEW'
        ? <><circle cx="12" cy="12" r="8.5" /><circle cx="12" cy="12" r="3" /></>
        : result === 'PASS'
          ? <><circle cx="12" cy="12" r="8.5" /><path d="m8.5 12.2 2.4 2.4 4.6-5" /></>
          : <><circle cx="12" cy="12" r="8.5" /><path d="M8.5 12h7" /></>;
  return <svg width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">{shape}</svg>;
}
