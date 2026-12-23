import { useCallback, useEffect, useRef, useState } from 'react';
import { Activity, HardDrive, Loader2, Minus, Monitor, Send } from 'lucide-react';
import { apiJson } from '../lib/api';
import { jobRow, otherWork } from '../lib/activity';
import Button from './ui/Button';
import StatusChip from './StatusChip';

// Everything the server is working on, wherever it was started: the web app,
// the Telegram bot or the Google Drive folder. A side panel on every screen,
// minimized to a button in the bottom left corner.
const BUSY_MS = 3000;
const QUIET_MS = 15000;
const ICONS = { Telegram: Send, 'Google Drive': HardDrive, 'Web app': Monitor };
const SMALL = 'px-3 py-1.5 text-xs';
const OPEN_KEY = 'silentshorts_running_open';
const isPhone = () => window.matchMedia('(max-width: 767px)').matches;

const load = async () => {
  const active = await apiJson('/api/jobs/active');
  const statuses = await Promise.all(active.jobs.map((j) => apiJson(`/api/status/${j.job_id}`).catch(() => null)));
  return {
    rows: active.jobs.map((j, i) => jobRow(j, statuses[i], active.now)),
    other: otherWork(active),
    waiting: active.waiting || [],
  };
};

// A button that asks once more, in place, before it stops anything.
function CancelButton({ label, question, yes, onConfirm }) {
  const [asking, setAsking] = useState(false);
  const [busy, setBusy] = useState(false);
  if (!asking) {
    return <Button variant="quiet" className={SMALL} aria-label={label} onClick={() => setAsking(true)}>Cancel</Button>;
  }
  const confirm = async () => {
    setBusy(true);
    await onConfirm();
    setBusy(false);
    setAsking(false);
  };
  return (
    <div role="group" aria-label={label} className="flex flex-wrap items-center gap-2">
      <span className="text-xs text-ink2">{question}</span>
      <Button variant="danger" className={SMALL} disabled={busy} onClick={confirm}>{yes}</Button>
      <Button variant="quiet" className={SMALL} disabled={busy} autoFocus onClick={() => setAsking(false)}>Keep</Button>
    </div>
  );
}

function JobRow({ row, isOpen, onOpen, onCancel }) {
  const Icon = ICONS[row.origin];
  return (
    <li className="py-3 space-y-2">
      <div className="space-y-2">
        <div className="min-w-0">
          <p className="text-sm text-ink truncate" title={row.name}>{row.name}</p>
          <p className="text-xs text-muted tabular flex flex-wrap items-center gap-x-2">
            <span className="inline-flex items-center gap-1"><Icon size={12} aria-hidden="true" /> {row.origin}</span>
            <span>{row.detail}</span>
            {row.elapsed && <span>running for {row.elapsed}</span>}
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <StatusChip stage={row.stage} label={row.label} />
          {isOpen
            ? <span className="text-xs text-muted">shown</span>
            : <Button variant="quiet" className={SMALL} aria-label={`Open ${row.name}`} onClick={() => onOpen(row)}>Open</Button>}
          <CancelButton
            label={`Cancel ${row.name}`}
            question={row.fromDrive ? 'Stop it? The video moves to the failed folder.' : 'Stop it? This is final.'}
            yes="Yes, stop"
            onConfirm={() => onCancel(`/api/jobs/${row.id}/cancel`)}
          />
        </div>
      </div>
      {row.pct != null && (
        <div className="h-1 rounded-full bg-paper3 overflow-hidden" role="progressbar" aria-label={`${row.name}: ${row.stage}`} aria-valuenow={row.pct} aria-valuemin={0} aria-valuemax={100}>
          <div className="h-full bg-brass transition-[width] duration-200 ease-out" style={{ width: `${row.pct}%` }} />
        </div>
      )}
    </li>
  );
}

// `openJobId`: the job shown in the workspace.
export default function JobsPanel({ openJobId, onOpen }) {
  const [open, setOpen] = useState(() => localStorage.getItem(OPEN_KEY) === '1');
  const [data, setData] = useState(null);
  const [offline, setOffline] = useState(false);
  const [error, setError] = useState('');
  const latest = useRef(0);

  const refresh = useCallback(async () => {
    const mine = ++latest.current;
    try {
      const next = await load();
      if (mine !== latest.current) return true;
      setData(next);
      setOffline(false);
      return next.rows.length + next.other.length + next.waiting.length > 0;
    } catch {
      if (mine === latest.current) setOffline(true);
      return false;
    }
  }, []);

  // One request at a time, none while the page is in the background. Starting or
  // opening a job here refreshes at once.
  useEffect(() => {
    let timer;
    let live = true;
    const tick = async () => {
      clearTimeout(timer);
      if (document.hidden) return;
      const busy = await refresh();
      clearTimeout(timer);
      if (live) timer = setTimeout(tick, busy ? BUSY_MS : QUIET_MS);
    };
    tick();
    document.addEventListener('visibilitychange', tick);
    return () => {
      live = false;
      clearTimeout(timer);
      document.removeEventListener('visibilitychange', tick);
    };
  }, [refresh, openJobId]);

  const cancel = async (path) => {
    setError('');
    try {
      await apiJson(path, { method: 'POST' });
    } catch (e) {
      // 404 and 409: it ended by itself in the meantime, the new list shows it.
      if (e.status !== 404 && e.status !== 409) setError(e.detail || 'Could not cancel it. Try again.');
    }
    await refresh();
  };

  // The button of the other state takes over the keyboard focus.
  const [toggled, setToggled] = useState(false);
  const toggle = (next) => {
    setToggled(true);
    localStorage.setItem(OPEN_KEY, next ? '1' : '0');
    setOpen(next);
  };
  const { rows = [], other = [], waiting = [] } = data || {};
  const count = rows.length + other.length + waiting.length;
  if (!open) {
    return (
      <button
        type="button"
        onClick={() => toggle(true)}
        autoFocus={toggled}
        aria-expanded={false}
        title="Running now"
        className="fixed z-30 left-3 bottom-[calc(68px+env(safe-area-inset-bottom,0px))] md:left-2.5 md:bottom-[3.75rem] md:w-11 lg:w-[11.75rem] min-h-10 px-2.5 flex items-center justify-center lg:justify-start gap-2 rounded-input border border-rule2 bg-paper3 text-[13px] text-ink2 hover:text-ink shadow-lg md:shadow-none transition-colors"
      >
        <Activity size={16} className={`shrink-0 ${count ? 'text-brass' : 'text-muted'}`} aria-hidden="true" />
        <span className="md:sr-only lg:not-sr-only lg:flex-1 text-left">Running</span>
        <span className={`tabular text-xs ${count ? 'text-brass' : 'text-muted'}`}>{offline ? '!' : count}</span>
      </button>
    );
  }
  const openRow = (row) => {
    if (isPhone()) toggle(false); // there the panel covers the workspace
    onOpen(row.id, row.source);
  };
  return (
    <aside aria-labelledby="running-title" className="fixed z-40 inset-x-0 bottom-[calc(56px+env(safe-area-inset-bottom,0px))] max-h-[70vh] rounded-t-card border-t shadow-lg md:static md:z-auto md:w-80 md:h-full md:max-h-none md:rounded-none md:border-t-0 md:border-r md:shadow-none shrink-0 px-4 bg-paper2 border-rule overflow-y-auto custom-scrollbar animate-fade">
      <div className="sticky top-0 z-10 bg-paper2 h-14 flex items-center gap-2 text-sm">
        <h2 id="running-title" className="font-medium text-ink lowercase">Running now</h2>
        <span className="text-xs text-muted tabular">{count > 0 && count}</span>
        <button
          type="button"
          onClick={() => toggle(false)}
          autoFocus={toggled}
          aria-label="Minimize"
          title="Minimize"
          className="ml-auto -mr-2 p-2 rounded-input text-muted hover:text-ink hover:bg-paper3 transition-colors"
        >
          <Minus size={16} aria-hidden="true" />
        </button>
      </div>
      {(offline || !count) && (
        <p className="pb-4 text-xs text-muted">
          {offline ? 'The server does not answer. Trying again…' : data ? 'Nothing is running or waiting.' : 'Loading…'}
        </p>
      )}
      {error && <p role="alert" className="pb-2 text-xs text-danger">{error}</p>}
      {count > 0 && (
        <ul className="divide-y divide-rule border-t border-rule">
          {rows.map((row) => (
            <JobRow key={row.id} row={row} isOpen={row.id === openJobId} onOpen={openRow} onCancel={cancel} />
          ))}
          {other.map((w, i) => (
            <li key={`${w.text}-${i}`} className="py-3 flex items-center gap-3">
              <div className="min-w-0 flex-1">
                <p className="text-sm text-ink truncate" title={w.name}>{w.name}</p>
                <p className="text-xs text-muted">{w.text}</p>
              </div>
              <Loader2 size={14} className="animate-spin text-brass shrink-0" aria-hidden="true" />
            </li>
          ))}
          {waiting.map((w) => (
            <li key={w.file_id} className="py-3 space-y-2">
              <div className="min-w-0">
                <p className="text-sm text-ink truncate" title={w.name}>{w.name}</p>
                <p className="text-xs text-muted flex items-center gap-1">
                  <HardDrive size={12} aria-hidden="true" /> Google Drive, starts when nothing else runs
                </p>
              </div>
              <div className="flex flex-wrap items-center gap-2">
                <StatusChip stage="queued" />
                {w.can_cancel && (
                  <CancelButton
                    label={`Cancel ${w.name}`}
                    question="Take it out of the line? It stays in Drive."
                    yes="Yes, take it out"
                    onConfirm={() => cancel(`/api/jobs/waiting/${encodeURIComponent(w.file_id)}/cancel`)}
                  />
                )}
              </div>
            </li>
          ))}
        </ul>
      )}
    </aside>
  );
}
