import React, { useCallback, useEffect, useRef, useState } from 'react';
import { AlertTriangle, Loader2, RefreshCw } from 'lucide-react';
import { getApiUrl } from '../config';
import { fetchQueue, patchItem, putDefaultPrivacy } from '../lib/publishQueueApi';
import {
  ACTION_LABEL, ACTION_ORDER, POLL_MS, PRIVACIES, STATE_TONE, blockedReason, canEdit, draftFor,
  driveLine, editPatch, errorText, formatWhen, fromLocalInput, runPlan, scheduleAllPlan, toLocalInput,
} from '../lib/publishQueue';
import Button from './ui/Button';
import Card from './ui/Card';
import Chip from './ui/Chip';
import Skeleton from './ui/Skeleton';

const cap = (s) => (s ? s[0].toUpperCase() + s.slice(1) : s);

function defaultStart() {
  const d = new Date(Date.now() + 3600 * 1000);
  d.setMinutes(0, 0, 0);
  return toLocalInput(d.toISOString());
}

function ItemEditor({ item, settings, busy, onSave, onCancel }) {
  const [draft, setDraft] = useState(() => draftFor(item));
  const set = (key) => (e) => setDraft((d) => ({ ...d, [key]: e.target.value }));
  const patch = editPatch(item, draft);
  const hasTime = !!fromLocalInput(draft.publish_at);
  const id = `pq-${item.id.replace(/[^a-z0-9]/gi, '-')}`;
  const submit = (e, action) => {
    e.preventDefault();
    onSave(action ? { ...patch, publish_at: fromLocalInput(draft.publish_at), action } : patch);
  };
  return (
    <form className="mt-3 grid gap-3 sm:grid-cols-2" onSubmit={(e) => submit(e)} aria-label={`Edit ${item.title}`}>
      <div className="sm:col-span-2">
        <label htmlFor={`${id}-title`} className="eyebrow block mb-1.5">Title</label>
        <input id={`${id}-title`} className="input-field" value={draft.title} onChange={set('title')} maxLength={100} required />
      </div>
      <div className="sm:col-span-2">
        <label htmlFor={`${id}-desc`} className="eyebrow block mb-1.5">Description</label>
        <textarea id={`${id}-desc`} className="input-field" rows={3} value={draft.description} onChange={set('description')} />
      </div>
      <div>
        <label htmlFor={`${id}-tags`} className="eyebrow block mb-1.5">Tags, comma separated</label>
        <input id={`${id}-tags`} className="input-field" value={draft.tags} onChange={set('tags')} />
      </div>
      <div>
        <label htmlFor={`${id}-at`} className="eyebrow block mb-1.5">Publish at (your time)</label>
        <input id={`${id}-at`} type="datetime-local" className="input-field" value={draft.publish_at} onChange={set('publish_at')} />
      </div>
      <div>
        <label htmlFor={`${id}-priv`} className="eyebrow block mb-1.5">Visibility</label>
        <select id={`${id}-priv`} className="input-field" value={draft.privacy} onChange={set('privacy')}>
          <option value="">Follow default ({settings.default_privacy})</option>
          {PRIVACIES.map((p) => <option key={p} value={p}>{cap(p)}</option>)}
        </select>
      </div>
      {settings.channels?.length > 0 && (
        <div>
          <label htmlFor={`${id}-channel`} className="eyebrow block mb-1.5">YouTube channel</label>
          <select id={`${id}-channel`} className="input-field" value={draft.channel} onChange={set('channel')}>
            <option value="">Follow default ({settings.channels.find((c) => c.id === settings.default_channel)?.title})</option>
            {settings.channels.map((c) => <option key={c.id} value={c.id}>{c.title}</option>)}
          </select>
        </div>
      )}
      <div className="sm:col-span-2 flex flex-wrap gap-2">
        <Button type="submit" disabled={busy || !draft.title.trim() || !Object.keys(patch).length}>Save</Button>
        {item.state === 'pending' && (
          <Button
            variant="ghost"
            disabled={busy || !draft.title.trim() || !hasTime}
            title={hasTime ? undefined : 'Set a publish time first'}
            onClick={(e) => submit(e, 'schedule')}
          >
            Save and schedule
          </Button>
        )}
        <Button variant="quiet" onClick={onCancel}>Cancel</Button>
      </div>
    </form>
  );
}

function ItemRow({ item, settings, busy, editing, onEdit, onAction, onSave }) {
  const effective = item.effective_privacy || settings.default_privacy;
  const forced = item.forced_private;
  return (
    <Card as="li" className="p-4 list-none">
      <div className="flex gap-3 sm:gap-4">
        {item.video_url ? (
          <video
            className="w-16 sm:w-20 aspect-[9/16] rounded-input bg-paper3 object-cover shrink-0"
            src={`${getApiUrl(item.video_url)}#t=0.1`}
            preload="metadata"
            muted
            playsInline
            controls
            aria-label={`Preview of ${item.title}`}
          />
        ) : (
          <div className="w-16 sm:w-20 aspect-[9/16] rounded-input bg-paper3 shrink-0" aria-hidden="true" />
        )}
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-2 mb-1">
            <h3 className="text-sm font-medium text-ink break-words min-w-0">{item.title || 'Untitled clip'}</h3>
            <Chip tone={STATE_TONE[item.state] || 'neutral'} data-state={item.state}>{cap(item.state)}</Chip>
            <Chip tone="neutral">{cap(effective)}{item.privacy ? '' : ' (default)'}</Chip>
            {item.channel_title && settings.channels?.length !== 1 && <Chip tone="neutral">{item.channel_title}</Chip>}
            {forced && <Chip tone="warn">Forced private{item.requested_privacy ? `, asked for ${item.requested_privacy}` : ''}</Chip>}
          </div>
          <p className="readout">
            {item.state === 'uploaded' ? 'Published' : 'Publishes'} {formatWhen(item.publish_at)}
            {item.source?.name ? ` · ${item.source.name}` : ''}
            {item.attempts ? ` · ${item.attempts} attempt${item.attempts === 1 ? '' : 's'}` : ''}
          </p>
          {item.youtube_url && (
            <p className="text-xs mt-1"><a className="underline underline-offset-2" href={item.youtube_url} target="_blank" rel="noopener noreferrer">View on YouTube</a></p>
          )}
          {item.error && <p className="text-danger text-xs mt-1.5 break-words" role="alert">{item.error}</p>}
          <div className="flex flex-wrap gap-2 mt-3" role="group" aria-label={`Actions for ${item.title}`}>
            {ACTION_ORDER.map((action) => {
              const reason = blockedReason(item, action, settings);
              return (
                <Button
                  key={action}
                  variant={action === 'skip' ? 'danger' : 'ghost'}
                  className="px-3 py-1.5 text-xs"
                  disabled={!!reason || busy}
                  title={reason || undefined}
                  aria-label={`${ACTION_LABEL[action]}: ${item.title}${reason ? ` (${reason})` : ''}`}
                  onClick={() => onAction(item, action)}
                >
                  {ACTION_LABEL[action]}
                </Button>
              );
            })}
            {canEdit(item.state) && (
              <Button variant="quiet" className="px-3 py-1.5 text-xs" aria-expanded={editing} onClick={onEdit}>
                {editing ? 'Close editor' : 'Edit'}
              </Button>
            )}
          </div>
        </div>
      </div>
      {editing && <ItemEditor item={item} settings={settings} busy={busy} onSave={onSave} onCancel={onEdit} />}
    </Card>
  );
}

export default function PublishQueueTab() {
  const [snap, setSnap] = useState(null);
  const [unavailable, setUnavailable] = useState('');
  const [loadError, setLoadError] = useState('');
  const [actionError, setActionError] = useState('');
  const [notice, setNotice] = useState('');
  const [busyId, setBusyId] = useState('');
  const [editingId, setEditingId] = useState('');
  const [bulk, setBulk] = useState({ start: defaultStart(), every: '24' });
  const [bulkBusy, setBulkBusy] = useState(false);
  const [privBusy, setPrivBusy] = useState(false);
  const mounted = useRef(true);

  const load = useCallback(async () => {
    try {
      const r = await fetchQueue();
      if (!mounted.current) return;
      if (r.unavailable) { setUnavailable(r.unavailable); return; }
      setUnavailable('');
      setLoadError('');
      setSnap(r.data);
    } catch (e) {
      if (mounted.current) setLoadError(errorText(e));
    }
  }, []);

  useEffect(() => {
    mounted.current = true;
    load();
    const tick = () => { if (document.visibilityState === 'visible') load(); };
    const timer = setInterval(tick, POLL_MS);
    document.addEventListener('visibilitychange', tick);
    return () => {
      mounted.current = false;
      clearInterval(timer);
      document.removeEventListener('visibilitychange', tick);
    };
  }, [load]);

  const mutate = async (id, body, okText) => {
    setBusyId(id);
    setActionError('');
    setNotice('');
    try {
      await patchItem(id, body);
      if (okText) setNotice(okText);
      setEditingId('');
      await load();
    } catch (e) {
      setActionError(errorText(e));
    } finally {
      if (mounted.current) setBusyId('');
    }
  };

  const onAction = (item, action) => {
    if (action === 'upload_now' && !window.confirm(`Upload "${item.title}" to YouTube now?`)) return;
    const body = action === 'schedule' ? { action, publish_at: item.publish_at } : { action };
    mutate(item.id, body, `${ACTION_LABEL[action]}: done`);
  };

  const onPrivacy = async (e) => {
    setPrivBusy(true);
    setActionError('');
    try {
      await putDefaultPrivacy(e.target.value);
      await load();
    } catch (err) {
      setActionError(errorText(err));
    } finally {
      if (mounted.current) setPrivBusy(false);
    }
  };

  const onScheduleAll = async (e) => {
    e.preventDefault();
    setActionError('');
    setNotice('');
    const r = scheduleAllPlan(snap.items, bulk.start, bulk.every);
    if (r.error) { setActionError(r.error); return; }
    setBulkBusy(true);
    const { done, failed } = await runPlan(r.plan, patchItem);
    if (!mounted.current) return;
    setBulkBusy(false);
    setNotice(`Scheduled ${done} of ${r.plan.length} items`);
    if (failed.length) {
      const title = (id) => snap.items.find((i) => i.id === id)?.title || id;
      setActionError(failed.map((f) => `${title(f.id)}: ${f.message}`).join(' | '));
    }
    await load();
  };

  if (unavailable) {
    return (
      <div className="animate-fade">
        <h1 className="font-display lowercase text-2xl text-ink mb-2">Publish queue</h1>
        <p className="text-sm text-muted" role="status">{unavailable}</p>
      </div>
    );
  }
  if (!snap) {
    return (
      <div aria-busy="true" aria-label="Loading the publish queue">
        <Skeleton className="h-8 w-48 mb-6" />
        {loadError
          ? <p className="text-danger text-sm" role="alert">{loadError}</p>
          : [0, 1].map((n) => <Skeleton key={n} className="h-28 mb-3" />)}
      </div>
    );
  }

  const { items, settings, drive } = snap;
  const pendingCount = items.filter((i) => i.state === 'pending').length;
  const capReached = settings.daily_cap > 0 && settings.uploads_today >= settings.daily_cap;

  return (
    <div className="animate-fade">
      <div className="flex flex-wrap items-center justify-between gap-3 mb-2">
        <h1 className="font-display lowercase text-2xl text-ink">Publish queue</h1>
        <Button variant="quiet" className="px-3 py-1.5 text-xs" onClick={load} aria-label="Refresh the queue">
          <RefreshCw size={14} aria-hidden="true" /> Refresh
        </Button>
      </div>
      <p className="text-muted text-sm mb-6">One shared queue for the dashboard and Telegram. Refreshes every 15 seconds.</p>

      {settings.forced_private_seen && (
        <div className="card p-4 mb-4 flex gap-3 items-start border-warn" role="status">
          <AlertTriangle size={18} className="text-warn shrink-0 mt-0.5" aria-hidden="true" />
          <p className="text-sm text-ink">YouTube kept uploads private: the Google project has not passed the API audit.</p>
        </div>
      )}
      {loadError && <p className="text-danger text-sm mb-4" role="alert">Could not refresh: {loadError}</p>}
      {actionError && <p className="text-danger text-sm mb-4 break-words" role="alert">{actionError}</p>}
      {notice && <p className="text-sm text-ink mb-4" role="status">{notice}</p>}

      <Card className="p-4 sm:p-5 mb-6 grid gap-4 sm:grid-cols-3">
        <div>
          <label htmlFor="pq-default-privacy" className="eyebrow block mb-1.5">Default visibility</label>
          <select id="pq-default-privacy" className="input-field" value={settings.default_privacy} onChange={onPrivacy} disabled={privBusy} aria-describedby="pq-default-hint">
            {PRIVACIES.map((p) => <option key={p} value={p}>{cap(p)}</option>)}
          </select>
          <p id="pq-default-hint" className="text-[11px] leading-relaxed text-muted mt-1.5">applies to videos still in the queue that follow the default</p>
        </div>
        <div>
          <p className="eyebrow mb-1.5">Uploads today</p>
          <p className="text-sm text-ink tabular" data-testid="daily-counter">
            {settings.uploads_today} of {settings.daily_cap}{capReached ? ' · cap reached' : ''}
          </p>
          <div className="h-1.5 rounded-full bg-paper3 mt-2 overflow-hidden" aria-hidden="true">
            <div className="h-full bg-brass" style={{ width: `${settings.daily_cap > 0 ? Math.min(100, (settings.uploads_today / settings.daily_cap) * 100) : 0}%` }} />
          </div>
        </div>
        <div>
          <p className="eyebrow mb-1.5">Google Drive</p>
          <p className="text-sm text-ink break-words" data-testid="drive-line">{driveLine(drive)}</p>
          {drive?.error && <p className="text-danger text-xs mt-1 break-words" role="alert">{drive.error}</p>}
        </div>
      </Card>

      <Card className="p-4 sm:p-5 mb-6">
        <form className="flex flex-wrap items-end gap-3" onSubmit={onScheduleAll} aria-label="Schedule all pending items">
          <div className="min-w-0">
            <label htmlFor="pq-bulk-start" className="eyebrow block mb-1.5">Schedule all pending starting at</label>
            <input id="pq-bulk-start" type="datetime-local" className="input-field" value={bulk.start} onChange={(e) => setBulk((b) => ({ ...b, start: e.target.value }))} required />
          </div>
          <div>
            <label htmlFor="pq-bulk-every" className="eyebrow block mb-1.5">Every (hours)</label>
            <input id="pq-bulk-every" type="number" min="0.5" max="720" step="0.5" className="input-field w-28" value={bulk.every} onChange={(e) => setBulk((b) => ({ ...b, every: e.target.value }))} required />
          </div>
          <Button type="submit" disabled={bulkBusy || !pendingCount}>
            {bulkBusy ? <Loader2 size={16} className="animate-spin" aria-hidden="true" /> : null}
            Schedule {pendingCount} pending
          </Button>
        </form>
      </Card>

      {items.length === 0 ? (
        <p className="text-sm text-muted py-8">The queue is empty. Finished clips from Drive or Telegram show up here.</p>
      ) : (
        <ul className="space-y-3 p-0" aria-label="Queue items">
          {items.map((item) => (
            <ItemRow
              key={item.id}
              item={item}
              settings={settings}
              busy={busyId === item.id || bulkBusy}
              editing={editingId === item.id}
              onEdit={() => setEditingId(editingId === item.id ? '' : item.id)}
              onAction={onAction}
              onSave={(body) => mutate(item.id, body, 'Saved')}
            />
          ))}
        </ul>
      )}
    </div>
  );
}
