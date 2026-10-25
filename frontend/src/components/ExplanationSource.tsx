// Where an explanation came from: the rule engine's own text, or a model explanation that passed
// the guards. The rule's result never depends on it (rules decide, AI explains).

import '../styles/explanation-source.css';

export type ExplanationOrigin = 'fallback' | 'llm';

const LABEL: Record<ExplanationOrigin, string> = { llm: 'AI-validated', fallback: 'Fallback' };
const TITLE: Record<ExplanationOrigin, string> = {
  llm: 'Written by the language model and checked by the guards (cited evidence, no invented values).',
  fallback: "The rule engine's own text: the model was unavailable or its explanation did not pass the guards.",
};

export default function ExplanationSource({ origin, className = '' }: { origin: ExplanationOrigin; className?: string }) {
  return (
    <span className={`explanation-source is-${origin} ${className}`.trim()} title={TITLE[origin]}>
      {LABEL[origin]}
    </span>
  );
}
