# AI guards

The rule engine decides every result; a model only explains a finding the engine already made.
These are the guards around that explanation, and where each one lives in the code.

## Before the model sees anything (`backend/src/AI_agent/llm_adapter.py`)

- **Fixed result.** The rule status, rule id and "needs human review" flag are written into the system
  prompt as fixed values the model may not change.
- **Untrusted data boundary.** Claim values and evidence go in the user message between
  `[UNTRUSTED DATA]` markers, as JSON. Control characters are stripped, the markers are escaped if a value
  contains them, and every value is cut to a fixed length (`MAX_UNTRUSTED_VALUE_LENGTH`,
  `MAX_EVIDENCE_VALUE_LENGTH`).
- **Pseudonymised identifiers.** Patient, member, claim, invoice and authorization values are replaced by
  per-request pseudonyms (`RequestPseudonymizer`); the mapping never leaves the server.
- **Only what the finding needs.** The model gets the finding, its evidence paths and the rule's id,
  version, source and severity, not the whole claim.

## After the model answers (`validate_explanation`, `validate_generated_content`)

- **Exact shape.** The reply must be a JSON object with exactly the expected keys.
- **Citations.** It may cite only the finding's own evidence paths and only its rule id, and must keep the
  "needs human review" flag unchanged.
- **No clinical advice.** Diagnoses, treatment suggestions, medication and dose instructions, and statements
  about what care a patient needs are refused (`_has_prohibited_clinical_advice`). Administrative wording
  about claims, codes and authorizations is allowed.
- **No invented facts.** Numbers and labelled identifiers that do not appear in the evidence are refused
  (`_unsupported_factual_values`).

## When a guard refuses the reply

The engine's own deterministic explanation and the rule's corrective action are used instead
(`deterministic_fallback`), and the response says `fallback_used: true`. The audit log records the
provider, a hash of the finding and whether the fallback was used, never the claim data.

## Documents used as evidence (`backend/src/evidence_rag/sanitize.py`)

Uploaded document text is untrusted data. It is cleaned for display, instruction-like phrasing is flagged
(`injection_suspected`) and shown to the reviewer as a warning, and document text never changes a rule
result. See [EVIDENCE_RAG.md](EVIDENCE_RAG.md).

## Tests

`backend/tests/test_llm_prompt_security.py`, `test_explanation_validation.py` and the injection cases in
`test_fhir.py`, `test_evidence_chunk.py` and `test_evidence_retrieval.py`.
