// Live updates from the API (docs/REALTIME.md): one WebSocket per tab, shared by every component
// that calls useRealtime. It signs in with a single-use ticket, subscribes to the topics in use,
// resumes from the last event it saw after a reconnect, and reconnects with backoff.
//
// Events carry ids, states and counts only: a component refetches the details it shows over REST.
// The status tells a page whether to rely on events ('live') or to keep polling (anything else).

import { useEffect, useRef, useState } from 'react';
import { API_BASE_URL, ApiError, SIGNED_OUT_EVENT, apiFetch } from '../api/client';

export type RealtimeStatus = 'connecting' | 'live' | 'paused' | 'offline';

export interface RealtimeEvent {
  seq: number | null;
  type: string;
  ts: string;
  claim_id?: string;
  job_id?: string;
  data: Record<string, unknown>;
}

interface Listener {
  topics: string[];
  onEvent: (event: RealtimeEvent) => void;
  onResync?: () => void;
}

// Closed by the server for good: signed out / session ended (4401), refused (4403).
const FINAL_CLOSE_CODES = new Set([4401, 4403]);
const SILENCE_MS = 70_000; // the server sends a heartbeat every 25 s: this long without one is a dead socket
const MAX_BACKOFF_MS = 30_000;

function socketUrl(): string {
  return `${API_BASE_URL.replace(/^http/, 'ws')}/api/v1/ws`;
}

class RealtimeConnection {
  status: RealtimeStatus = 'offline';
  private socket: WebSocket | null = null;
  private listeners = new Set<Listener>();
  private statusListeners = new Set<(status: RealtimeStatus) => void>();
  private subscribed = new Set<string>();
  private pending = new Map<string, string[]>(); // subscribe request id -> its topics, until the ack
  private requests = 0;
  private lastSeq: number | null = null;
  private backoff = 1000;
  private retryTimer: number | undefined;
  private silenceTimer: number | undefined;
  private stopped = false;

  constructor() {
    window.addEventListener(SIGNED_OUT_EVENT, () => this.reset());
  }

  add(listener: Listener): () => void {
    this.listeners.add(listener);
    this.stopped = false;
    if (this.socket?.readyState === WebSocket.OPEN) this.syncTopics();
    else if (!this.socket && this.retryTimer === undefined) void this.connect();
    return () => {
      this.listeners.delete(listener);
      if (this.listeners.size === 0) this.close();
      else this.syncTopics();
    };
  }

  watch(onStatus: (status: RealtimeStatus) => void): () => void {
    this.statusListeners.add(onStatus);
    return () => this.statusListeners.delete(onStatus);
  }

  private setStatus(status: RealtimeStatus) {
    if (status === this.status) return;
    this.status = status;
    this.statusListeners.forEach(notify => notify(status));
  }

  private wanted(): Set<string> {
    const topics = new Set<string>();
    this.listeners.forEach(listener => listener.topics.forEach(topic => topics.add(topic)));
    return topics;
  }

  private send(message: Record<string, unknown>) {
    if (this.socket?.readyState === WebSocket.OPEN) this.socket.send(JSON.stringify(message));
  }

  private syncTopics() {
    const wanted = this.wanted();
    const added = [...wanted].filter(topic => !this.subscribed.has(topic));
    const removed = [...this.subscribed].filter(topic => !wanted.has(topic));
    if (added.length) {
      const id = `sub-${++this.requests}`;
      this.pending.set(id, added);
      this.send({ op: 'subscribe', topics: added, id });
    }
    if (removed.length) this.send({ op: 'unsubscribe', topics: removed });
    this.subscribed = wanted;
  }

  private async connect() {
    if (this.stopped || this.listeners.size === 0) return;
    this.setStatus('connecting');
    let ticket: string;
    try {
      ticket = (await apiFetch<{ ticket: string }>('/api/v1/auth/ws-ticket', { method: 'POST' })).ticket;
    } catch (error) {
      // csrf_failed: asked before the page restored its session's CSRF token (the header connects
      // as the app starts): a retry a moment later succeeds.
      if (error instanceof ApiError && (error.status === 401 || (error.status === 403 && error.code !== 'csrf_failed'))) {
        this.setStatus('offline'); // not signed in with an account: nothing to retry until sign-in
        return;
      }
      this.retry();
      return;
    }
    if (this.stopped || this.listeners.size === 0) return;
    const socket = new WebSocket(socketUrl());
    this.socket = socket;
    socket.onopen = () => socket.send(JSON.stringify({ op: 'auth', ticket }));
    socket.onmessage = message => this.receive(message.data);
    socket.onclose = closed => {
      if (this.socket !== socket) return;
      this.socket = null;
      this.subscribed = new Set();
      this.pending.clear();
      window.clearTimeout(this.silenceTimer);
      if (FINAL_CLOSE_CODES.has(closed.code)) this.setStatus('offline');
      else this.retry();
    };
  }

  private retry() {
    if (this.stopped || this.listeners.size === 0) return;
    this.setStatus('connecting');
    const delay = this.backoff + Math.random() * 1000;
    this.backoff = Math.min(MAX_BACKOFF_MS, this.backoff * 2);
    this.retryTimer = window.setTimeout(() => {
      this.retryTimer = undefined;
      void this.connect();
    }, delay);
  }

  private heard() {
    window.clearTimeout(this.silenceTimer);
    this.silenceTimer = window.setTimeout(() => this.socket?.close(), SILENCE_MS);
  }

  private receive(raw: unknown) {
    let message: Record<string, unknown>;
    try {
      message = JSON.parse(String(raw));
    } catch {
      return;
    }
    this.heard();
    if (message.op === 'welcome') {
      this.backoff = 1000;
      this.setStatus(message.live ? 'live' : 'paused');
      this.subscribed = new Set(['system']);
      this.syncTopics();
      if (this.lastSeq !== null) this.send({ op: 'resume', last_seq: this.lastSeq });
      return;
    }
    if (message.op === 'resync') {
      // Events were missed (pruned, too many, or this tab fell behind): refetch, then carry on.
      if (typeof message.last_seq === 'number') this.lastSeq = message.last_seq;
      this.listeners.forEach(listener => listener.onResync?.());
      return;
    }
    if (message.op === 'ack' && typeof message.id === 'string' && this.pending.has(message.id)) {
      // A topic's events flow from this ack on: whatever happened between a component's first
      // REST read and now was not delivered, so the components on those topics refetch once.
      const topics = new Set(this.pending.get(message.id));
      this.pending.delete(message.id);
      this.listeners.forEach(listener => {
        if (listener.topics.some(topic => topics.has(topic))) listener.onResync?.();
      });
      return;
    }
    if (typeof message.op === 'string') return; // ack, pong, error
    const event = message as unknown as RealtimeEvent;
    if (event.type === 'system.database_unavailable') this.setStatus('paused');
    else if (event.type === 'system.database_available') this.setStatus('live');
    else if (event.type === 'system.heartbeat') this.setStatus(event.data.live ? 'live' : 'paused');
    if (event.seq !== null) {
      if (this.lastSeq !== null && event.seq <= this.lastSeq) return; // already seen (a replay overlap)
      this.lastSeq = event.seq;
    }
    this.listeners.forEach(listener => listener.onEvent(event));
  }

  private close() {
    window.clearTimeout(this.retryTimer);
    window.clearTimeout(this.silenceTimer);
    this.retryTimer = undefined;
    const socket = this.socket;
    this.socket = null;
    this.subscribed = new Set();
    this.pending.clear();
    socket?.close(1000);
    this.setStatus('offline');
  }

  /** Signed out: forget everything, including where the event stream was. */
  private reset() {
    this.stopped = true;
    this.lastSeq = null;
    this.close();
  }
}

let shared: RealtimeConnection | null = null;
const connection = () => (shared ??= new RealtimeConnection());

/**
 * Receive the live events of these topics; returns the connection's status. `onEvent` and
 * `onResync` may change between renders without resubscribing. While the status is not
 * 'live', a page keeps its polling: events are an addition, never the only source.
 */
export function useRealtime(
  topics: string[],
  onEvent: (event: RealtimeEvent) => void,
  onResync?: () => void,
): RealtimeStatus {
  const live = connection();
  const [status, setStatus] = useState<RealtimeStatus>(live.status);
  const handlers = useRef({ onEvent, onResync });
  handlers.current = { onEvent, onResync };
  const key = topics.join(',');

  useEffect(() => live.watch(setStatus), [live]);
  useEffect(() => {
    setStatus(live.status);
    return live.add({
      topics: key ? key.split(',') : [],
      onEvent: event => handlers.current.onEvent(event),
      onResync: () => handlers.current.onResync?.(),
    });
  }, [live, key]);

  return status;
}
