import { useEffect, useRef, useState } from 'react';
import type { BackendClaim } from '../api/claims';
import { can } from '../api/permissions';
import {
  MAX_UPLOAD_BYTES,
  clearEvidenceCache,
  deleteDocument,
  listDocuments,
  uploadDocument,
  type EvidenceDocument,
} from '../api/evidence';
import '../styles/evidence.css';

// ── Documents ──────────────────────────────────────────────────────────────
// PDFs attached to this claim for evidence retrieval, shown as file cards on
// the invoice. They are searched only when a reviewer opens a finding, and
// never change a rule result.

const UNLINKED = 'UNLINKED';

const METHOD_LABEL: Record<EvidenceDocument['method'], string> = {
  text: 'text read automatically',
  ocr: 'read with OCR',
  mixed: 'text + OCR',
  none: 'no readable text',
};

function attachmentIds(claim: BackendClaim): string[] {
  const attachments = Array.isArray(claim.attachments) ? claim.attachments : [];
  return attachments
    .map((item) => (item && typeof item === 'object' ? (item as { attachment_id?: unknown }).attachment_id : null))
    .filter((id): id is string => typeof id === 'string' && /^[A-Za-z0-9._:-]+$/.test(id));
}

function size(bytes: number): string {
  return bytes < 1024 * 1024 ? `${Math.max(1, Math.round(bytes / 1024))} KB` : `${(bytes / 1024 / 1024).toFixed(1)} MB`;
}

function PdfIcon({ small = false }: { small?: boolean }) {
  return (
    <span className={`iv-pdf${small ? ' is-small' : ''}`} aria-hidden="true">
      <svg width={small ? 14 : 18} height={small ? 14 : 18} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round">
        <path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z" /><path d="M14 3v5h5" />
      </svg>
      <b>PDF</b>
    </span>
  );
}

export default function DocumentsPanel({ claim, onChanged }: { claim: BackendClaim; onChanged: () => void }) {
  const ids = attachmentIds(claim);
  const [documents, setDocuments] = useState<EvidenceDocument[] | null>(null);
  const [failed, setFailed] = useState(false);
  const [linkTo, setLinkTo] = useState(ids[0] ?? UNLINKED);
  const [busy, setBusy] = useState(false);
  const [over, setOver] = useState(false);
  const [message, setMessage] = useState<{ tone: 'error' | 'ok'; text: string } | null>(null);
  const input = useRef<HTMLInputElement>(null);
  const inputId = `upload-${claim.claim_id}`;
  // Auditors read the documents; only reviewers and administrators add or remove them (the API enforces it).
  const mayChange = can('review');

  const refresh = (signal?: AbortSignal) =>
    listDocuments(claim.claim_id, signal)
      .then((response) => {
        setDocuments(response.documents);
        setFailed(false);
      })
      .catch((cause: unknown) => {
        if (cause instanceof DOMException && cause.name === 'AbortError') return;
        setFailed(true);
      });

  useEffect(() => {
    const controller = new AbortController();
    setDocuments(null);
    refresh(controller.signal);
    return () => controller.abort();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [claim.claim_id]);

  const changed = () => {
    clearEvidenceCache(claim.claim_id);
    onChanged();
  };

  const upload = async (file: File) => {
    setMessage(null);
    const isPdf = file.type === 'application/pdf' || file.name.toLowerCase().endsWith('.pdf');
    if (!isPdf) {
      setMessage({ tone: 'error', text: 'Only PDF files can be attached.' });
      return;
    }
    if (file.size > MAX_UPLOAD_BYTES) {
      setMessage({ tone: 'error', text: `${file.name} is ${size(file.size)}. The limit is 3 MB.` });
      return;
    }
    setBusy(true);
    try {
      const saved = await uploadDocument(claim.claim_id, linkTo, file);
      setMessage({
        tone: 'ok',
        text: saved.created ? `${saved.filename} added.` : `${saved.filename} was already attached.`,
      });
      await refresh();
      changed();
    } catch (cause) {
      setMessage({ tone: 'error', text: cause instanceof Error ? cause.message : 'The document could not be added.' });
    } finally {
      setBusy(false);
      if (input.current) input.current.value = '';
    }
  };

  const remove = async (document: EvidenceDocument) => {
    setMessage(null);
    setBusy(true);
    try {
      await deleteDocument(claim.claim_id, document.document_id);
      setMessage({ tone: 'ok', text: `${document.filename} removed.` });
      await refresh();
      changed();
    } catch {
      setMessage({ tone: 'error', text: 'The document could not be removed.' });
    } finally {
      setBusy(false);
    }
  };

  return (
    <section className="iv-att" aria-labelledby="documents-heading" data-path="/attachments">
      <div className="iv-att-h">
        <h2 id="documents-heading" className="iv-label">Attachments</h2>
        <span className="iv-small">
          {documents ? `${documents.length} document${documents.length === 1 ? '' : 's'}` : ''}
        </span>
      </div>

      {failed ? (
        <p className="iv-small">Attached documents could not be listed.</p>
      ) : documents === null ? (
        <p className="iv-small" role="status">Loading documents…</p>
      ) : documents.length > 0 && (
        <ul className="iv-docs">
          {documents.map((document) => (
            <li key={document.document_id} className="iv-doc-chip">
              <PdfIcon small />
              <span className="iv-att-name">
                <b>{document.filename}</b>
                <small>
                  <span className="mono">{document.attachment_id}</span> · {document.page_count} page{document.page_count === 1 ? '' : 's'} · {METHOD_LABEL[document.method]}
                  {document.warnings.includes('ocr_unavailable') && ' · OCR unavailable'}
                </small>
              </span>
              {mayChange && (
                <button type="button" className="iv-tool is-icon" disabled={busy} aria-label={`Remove ${document.filename}`} onClick={() => remove(document)}>
                  <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" aria-hidden="true"><path d="M5 7h14M10 7V5h4v2M7 7l1 12h8l1-12" /></svg>
                </button>
              )}
            </li>
          ))}
        </ul>
      )}

      {mayChange && <>
      <input
        ref={input}
        type="file"
        accept="application/pdf,.pdf"
        className="visually-hidden"
        id={inputId}
        disabled={busy}
        onChange={(event) => {
          const file = event.target.files?.[0];
          if (file) void upload(file);
        }}
      />
      <label
        htmlFor={inputId}
        className={`iv-drop${over ? ' is-over' : ''}${busy ? ' is-busy' : ''}`}
        onDragEnter={(event) => { event.preventDefault(); setOver(true); }}
        onDragOver={(event) => { event.preventDefault(); setOver(true); }}
        onDragLeave={() => setOver(false)}
        onDrop={(event) => {
          event.preventDefault();
          setOver(false);
          const file = event.dataTransfer.files?.[0];
          if (file && !busy) void upload(file);
        }}
      >
        <span className="iv-drop-ic" aria-hidden="true">
          <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.9" strokeLinecap="round" strokeLinejoin="round"><path d="M12 16V4M7 9l5-5 5 5" /><path d="M4 16v3a1 1 0 0 0 1 1h14a1 1 0 0 0 1-1v-3" /></svg>
        </span>
        <span>
          <b>{busy ? 'Working…' : 'Attach a PDF'}</b>
          <small>Drop it here, or click to browse · up to 3 MB · searched when you open a note</small>
        </span>
      </label>
      {ids.length > 0 && (
        <label className="iv-link-to">
          <span>Link new PDFs to</span>
          <select value={linkTo} onChange={(event) => setLinkTo(event.target.value)} disabled={busy}>
            {ids.map((id) => <option key={id} value={id}>{id}</option>)}
            <option value={UNLINKED}>Not linked to an attachment</option>
          </select>
        </label>
      )}
      </>}
      {message && (
        <p className={message.tone === 'error' ? 'iv-err' : 'iv-small'} role={message.tone === 'error' ? 'alert' : 'status'}>
          {message.text}
        </p>
      )}
    </section>
  );
}
