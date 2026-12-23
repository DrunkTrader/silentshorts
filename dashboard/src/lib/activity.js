// Pure: how one job of GET /api/jobs/active reads in the running panel.
// `status` is that job's /api/status, null while it has not loaded.
import { deriveStage } from './jobStage.js';

export const ORIGINS = { telegram: 'Telegram', drive: 'Google Drive', web: 'Web app' };

export function clock(seconds) {
  const s = Math.max(0, Math.floor(seconds));
  const [h, m, r] = [Math.floor(s / 3600), Math.floor(s / 60) % 60, s % 60];
  const two = (n) => String(n).padStart(2, '0');
  return h ? `${h}:${two(m)}:${two(r)}` : `${m}:${two(r)}`;
}

const percent = (have, total) => (total > 0 ? Math.min(100, Math.floor((have * 100) / total)) : null);

// "now" is the server's clock, so a wrong clock on this computer changes nothing.
export function jobRow(job, status, now) {
  const info = deriveStage({ status: job.status, logs: status?.logs || [], queue: status?.queue || null });
  let { detail, pct } = info;
  const { stage, clips } = info;
  let label; // the stage chip says this instead of the stage
  const d = status?.download;
  if (stage === 'queued') {
    if (job.status === 'queued' && !status && job.position) detail = `#${job.position} in line`;
    const wait = status?.queue?.eta_seconds;
    if (wait > 0) detail += `, about ${Math.max(1, Math.round(wait / 60))} min`;
  } else if (stage === 'transcribing' && pct == null && d && !d.done) {
    label = 'Downloading';
    pct = d.what === 'parts' ? percent(d.have, d.of) : percent(d.bytes, d.total);
    detail = pct == null ? 'Downloading the video' : `Downloading the video ${pct}%`;
  } else if (stage === 'rendering' && clips?.total) {
    pct = percent(clips.ready, clips.total);
  }
  return {
    id: job.job_id,
    name: job.source || `Job ${job.job_id.slice(0, 8)}`,
    origin: ORIGINS[job.origin] || ORIGINS.web,
    fromDrive: job.origin === 'drive',
    stage,
    label,
    detail,
    pct,
    elapsed: job.status === 'processing' && job.started_at ? clock(now - job.started_at) : '',
  };
}

// Work that is not a job, so it has no stages and nothing to cancel.
export function otherWork({ drive, edits = [], uploads = [] }) {
  const out = [];
  if (drive) {
    const doing = drive.step === 'fetching' ? 'Copying from Google Drive' : 'Saving its clips to Google Drive';
    out.push({ name: drive.name, text: drive.error ? `Waiting: ${drive.error}` : doing });
  }
  for (const name of edits) out.push({ name: name || 'A clip', text: 'Re-rendering a clip' });
  for (const name of uploads) out.push({ name: name || 'A clip', text: 'Uploading to YouTube' });
  return out;
}
