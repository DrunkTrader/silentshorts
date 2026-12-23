// Pure logic for the publish queue panel: the item state machine, time math for
// "schedule all", and the display helpers. No imports, so it runs under node.

export const PRIVACIES = ['private', 'unlisted', 'public'];
export const POLL_MS = 15000;

// Mirrors TRANSITIONS in silentshorts/integrations/publish_queue.py (operator
// actions only); tests/test_publish_queue_dashboard.py keeps the two equal.
const ALLOWED = {
  pending: ['schedule', 'upload_now', 'skip'],
  scheduled: ['schedule', 'upload_now', 'skip', 'unschedule'],
  uploading: [],
  uploaded: [],
  failed: ['retry', 'upload_now', 'skip'],
  skipped: [],
};
const EDITABLE = ['pending', 'scheduled', 'failed'];

export const ACTION_LABEL = {
  schedule: 'Schedule',
  upload_now: 'Upload now',
  skip: 'Skip',
  unschedule: 'Unschedule',
  retry: 'Retry',
};
export const ACTION_ORDER = ['schedule', 'upload_now', 'retry', 'unschedule', 'skip'];

export const STATE_TONE = {
  pending: 'neutral',
  scheduled: 'accent',
  uploading: 'accent',
  uploaded: 'ok',
  failed: 'danger',
  skipped: 'neutral',
};

export const allowedActions = (state) => ALLOWED[state] || [];
export const canEdit = (state) => EDITABLE.includes(state);

// null when the action may run, else the one-line reason it may not.
export function blockedReason(item, action, settings = {}) {
  if (!allowedActions(item.state).includes(action)) {
    return `Not available while the item is ${item.state}`;
  }
  if (action === 'schedule' && !item.publish_at) return 'Set a publish time first';
  if (action === 'upload_now' && settings.daily_cap > 0 && settings.uploads_today >= settings.daily_cap) {
    return `Daily cap of ${settings.daily_cap} uploads reached`;
  }
  return null;
}

const pad = (n) => String(n).padStart(2, '0');

// ISO instant -> value for <input type="datetime-local"> in the browser's zone.
export function toLocalInput(iso) {
  if (!iso) return '';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return '';
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

// <input type="datetime-local"> value (local zone) -> ISO UTC, or null.
export function fromLocalInput(value) {
  if (!value) return null;
  const d = new Date(value);
  return Number.isNaN(d.getTime()) ? null : d.toISOString();
}

export function formatWhen(iso) {
  if (!iso) return 'not set';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return 'not set';
  return d.toLocaleString(undefined, { weekday: 'short', month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' });
}

export const parseTags = (text) => String(text || '').split(',').map((t) => t.trim()).filter(Boolean);
const tagsText = (tags) => (Array.isArray(tags) ? tags.join(', ') : '');

// Only the fields that differ from the item, in the body shape PATCH expects.
export function editPatch(item, draft) {
  const patch = {};
  const title = draft.title.trim();
  if (title !== item.title) patch.title = title;
  if (draft.description !== item.description) patch.description = draft.description;
  const tags = parseTags(draft.tags);
  if (tags.join('\u0000') !== (item.tags || []).join('\u0000')) patch.tags = tags;
  const privacy = draft.privacy || null;
  if (privacy !== (item.privacy || null)) patch.privacy = privacy;
  const channel = draft.channel || null;
  if (channel !== (item.channel || null)) patch.channel = channel;
  const at = fromLocalInput(draft.publish_at);
  if (at && (!item.publish_at || new Date(item.publish_at).getTime() !== new Date(at).getTime())) {
    patch.publish_at = at;
  }
  return patch;
}

export function draftFor(item) {
  return {
    title: item.title || '',
    description: item.description || '',
    tags: tagsText(item.tags),
    privacy: item.privacy || '',
    channel: item.channel || '',
    publish_at: toLocalInput(item.publish_at),
  };
}

// "Schedule all pending": pending items in list order, the first at `startLocal`,
// each next one `everyHours` later. Returns {error} or {plan: [{id, publish_at}]}.
export function scheduleAllPlan(items, startLocal, everyHours, now = Date.now()) {
  const pending = items.filter((i) => i.state === 'pending');
  if (!pending.length) return { error: 'No pending items to schedule' };
  const start = fromLocalInput(startLocal);
  if (!start) return { error: 'Pick a start date and time' };
  const hours = Number(everyHours);
  if (!Number.isFinite(hours) || hours <= 0 || hours > 24 * 30) {
    return { error: 'Interval must be more than 0 and at most 720 hours' };
  }
  const startMs = new Date(start).getTime();
  if (startMs < now) return { error: 'The start time is in the past' };
  const step = Math.round(hours * 3600 * 1000);
  return {
    plan: pending.map((item, i) => ({ id: item.id, publish_at: new Date(startMs + i * step).toISOString() })),
  };
}

// Runs each step in order and keeps going past a failure, so one bad item does
// not strand the rest. `patch(id, body)` rejects with an Error on failure.
export async function runPlan(plan, patch) {
  const failed = [];
  let done = 0;
  for (const step of plan) {
    try {
      await patch(step.id, { publish_at: step.publish_at, action: 'schedule' });
      done += 1;
    } catch (e) {
      failed.push({ id: step.id, message: errorText(e) });
    }
  }
  return { done, failed };
}

export function errorText(e) {
  return (e && (e.detail || e.message)) || 'Request failed';
}

export function driveLine(drive) {
  if (!drive || !drive.enabled) return 'Drive sync is off';
  const parts = [`Drive sync: ${drive.state || 'idle'}`];
  if (drive.current) parts.push(drive.current);
  if (drive.last_sync) parts.push(`last sync ${formatWhen(drive.last_sync)}`);
  return parts.join(' · ');
}
