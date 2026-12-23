import React, { useCallback, useEffect, useState } from 'react';
import { Check, Copy, FolderPlus, HardDrive, Loader2, Trash2, Youtube } from 'lucide-react';
import { apiJson } from '../lib/api';
import Button from './ui/Button';

// Settings: the YouTube channels and the Google Drive the app is signed in to.
// Secrets go to the server once, when connecting, and never come back.
const JSON_HEADERS = { 'Content-Type': 'application/json' };
const send = (method, path, body) => apiJson(path, { method, headers: JSON_HEADERS, body: body && JSON.stringify(body) });

const FOLDERS = [
  ['input', 'Input', 'drop videos here'],
  ['processing', 'Processing', 'the video being worked on'],
  ['done', 'Done', 'one folder of clips per video'],
  ['failed', 'Failed', 'videos that did not work'],
];
const folderLink = (id) => (id ? `https://drive.google.com/drive/folders/${id}` : '');

function CopyLine({ text, label }) {
  const [copied, setCopied] = useState(false);
  const copy = () => navigator.clipboard?.writeText(text).then(() => {
    setCopied(true);
    setTimeout(() => setCopied(false), 1600);
  }).catch(() => {});
  return (
    <div className="flex items-center gap-2 rounded-input bg-paper3 px-3 py-2">
      <code className="text-xs text-ink break-all flex-1 select-all">{text}</code>
      <button type="button" onClick={copy} aria-label={label} title={label} className="p-1 text-muted hover:text-ink shrink-0">
        {copied ? <Check size={14} className="text-ok" /> : <Copy size={14} />}
      </button>
    </div>
  );
}

function ConnectForm({ kind, data, onCancel }) {
  const [reuse, setReuse] = useState(data.clients[0]?.ref || '');
  const [clientId, setClientId] = useState('');
  const [secret, setSecret] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const youtube = kind === 'youtube';
  const submit = async (e) => {
    e.preventDefault();
    setBusy(true);
    setError('');
    try {
      const { url } = await send('POST', '/api/google/connect', {
        kind, origin: window.location.origin, reuse, client_id: reuse ? '' : clientId, client_secret: reuse ? '' : secret,
      });
      window.location.assign(url);
    } catch (err) {
      setError(err.detail || 'Could not start the sign-in.');
      setBusy(false);
    }
  };
  const id = `google-${kind}`;
  return (
    <form onSubmit={submit} className="mt-3 rounded-card border border-rule p-4 space-y-3" aria-label={youtube ? 'Add a YouTube channel' : 'Connect Google Drive'}>
      {data.clients.length > 0 && (
        <div>
          <label htmlFor={`${id}-reuse`} className="eyebrow block mb-1.5">Google app</label>
          <select id={`${id}-reuse`} className="input-field" value={reuse} onChange={(e) => setReuse(e.target.value)}>
            {data.clients.map((c) => <option key={c.ref} value={c.ref}>Use {c.label}</option>)}
            <option value="">Another Google app (new client ID and secret)</option>
          </select>
          <p className="text-[11px] text-muted mt-1.5 leading-relaxed">
            A Google app in Personal mode only accepts the account that made it. For a channel on another account, make an app there and enter its ID and secret.
          </p>
        </div>
      )}
      {!reuse && (
        <>
          <div>
            <label htmlFor={`${id}-client`} className="eyebrow block mb-1.5">Client ID</label>
            <input id={`${id}-client`} className="input-field" value={clientId} onChange={(e) => setClientId(e.target.value)} placeholder="….apps.googleusercontent.com" autoComplete="off" spellCheck={false} required />
          </div>
          <div>
            <label htmlFor={`${id}-secret`} className="eyebrow block mb-1.5">Client secret</label>
            <input id={`${id}-secret`} type="password" className="input-field" value={secret} onChange={(e) => setSecret(e.target.value)} autoComplete="off" required />
          </div>
        </>
      )}
      <div>
        <p className="eyebrow mb-1.5">Redirect address the Google app must have</p>
        <CopyLine text={window.location.origin + data.callback} label="copy the redirect address" />
      </div>
      {error && <p className="text-danger text-xs" role="alert">{error}</p>}
      <div className="flex flex-wrap gap-2">
        <Button type="submit" disabled={busy}>
          {busy && <Loader2 size={14} className="animate-spin" aria-hidden="true" />} Sign in with Google
        </Button>
        <Button variant="quiet" onClick={onCancel}>Cancel</Button>
      </div>
    </form>
  );
}

function RemoveButton({ label, onConfirm }) {
  const [asking, setAsking] = useState(false);
  if (!asking) {
    return (
      <button type="button" onClick={() => setAsking(true)} aria-label={label} title={label} className="p-1.5 rounded-input text-muted hover:text-danger hover:bg-paper3">
        <Trash2 size={14} />
      </button>
    );
  }
  return (
    <span className="flex items-center gap-1.5">
      <Button variant="danger" className="px-2.5 py-1 text-xs" onClick={onConfirm}>Remove</Button>
      <Button variant="quiet" className="px-2.5 py-1 text-xs" onClick={() => setAsking(false)}>Keep</Button>
    </span>
  );
}

function DriveFolders({ drive, act, busy }) {
  const saved = Object.fromEntries(FOLDERS.map(([k]) => [k, folderLink(drive.folders[k])]));
  const [links, setLinks] = useState(saved);
  const changed = FOLDERS.some(([k]) => links[k].trim() !== saved[k]);
  const complete = FOLDERS.every(([k]) => drive.folders[k]);
  return (
    <div className="mt-4 space-y-3">
      {FOLDERS.map(([key, label, hint]) => (
        <div key={key}>
          <label htmlFor={`drive-${key}`} className="eyebrow block mb-1.5">{label} folder · {hint}</label>
          <input id={`drive-${key}`} className="input-field" value={links[key]} placeholder="paste the folder link" onChange={(e) => setLinks((l) => ({ ...l, [key]: e.target.value }))} />
        </div>
      ))}
      <div className="flex flex-wrap gap-2">
        <Button variant="ghost" disabled={busy || !changed} onClick={() => act(() => send('PUT', '/api/google/drive', { folders: links }), 'Folders saved.')}>Save folders</Button>
        {!complete && (
          <Button variant="quiet" disabled={busy} onClick={() => act(() => send('POST', '/api/google/drive/folders'), 'Folders created in your Drive.')}>
            <FolderPlus size={14} aria-hidden="true" /> Create them for me
          </Button>
        )}
      </div>
      <label className="flex items-start gap-2.5 text-sm text-ink pt-1">
        <input type="checkbox" className="mt-1" checked={drive.enabled} disabled={busy || (!complete && !drive.enabled)}
          onChange={(e) => act(() => send('PUT', '/api/google/drive', { enabled: e.target.checked }), e.target.checked ? 'Watching the input folder.' : 'Stopped.')} />
        <span>
          Make clips from videos in the input folder
          <span className="block text-[11px] text-muted leading-relaxed mt-0.5">
            Checked every few minutes. When all clips of a video are published, its folder goes to the Drive trash. Turn off any n8n workflow that watches the same folder first.
          </span>
        </span>
      </label>
    </div>
  );
}

export default function GoogleAccounts() {
  const [data, setData] = useState(null);
  const [adding, setAdding] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');

  useEffect(() => {
    let live = true;
    apiJson('/api/google').then((d) => { if (live) setData(d); })
      .catch((e) => { if (live) setError(e.detail || 'Could not read the Google accounts.'); });
    return () => { live = false; };
  }, []);

  const act = useCallback(async (call, done) => {
    setBusy(true);
    setError('');
    setNotice('');
    try {
      setData(await call());
      setNotice(done);
    } catch (e) {
      setError(e.detail || 'That did not work. Try again.');
    } finally {
      setBusy(false);
    }
  }, []);

  return (
    <section className="card p-4 sm:p-6 mb-6" aria-labelledby="google-title">
      <h2 id="google-title" className="font-display lowercase text-lg text-ink">Google accounts</h2>
      <p className="text-xs text-muted mt-1 leading-relaxed">
        The YouTube channels clips are published to, and the Google Drive videos come from. Kept on the server, never shown again.
      </p>
      {error && <p className="text-danger text-sm mt-3" role="alert">{error}</p>}
      {notice && <p className="text-sm text-ink mt-3" role="status">{notice}</p>}
      {data && (
        <>
          <div className="mt-5">
            <h3 className="text-sm font-medium text-ink flex items-center gap-2"><Youtube size={16} className="text-brass" aria-hidden="true" /> YouTube channels</h3>
            {data.channels.length === 0 && (
              <p className="text-xs text-muted mt-2">{data.n8n_uploads ? 'None yet: uploads go through n8n.' : 'None yet: clips cannot be uploaded.'}</p>
            )}
            <ul className="mt-2 space-y-1.5 p-0">
              {data.channels.map((ch) => (
                <li key={ch.id} className="list-none flex items-center gap-3 rounded-input border border-rule px-3 py-2">
                  <label className="flex items-center gap-2.5 min-w-0 flex-1 text-sm text-ink">
                    <input type="radio" name="default-channel" checked={ch.id === data.default_channel} disabled={busy}
                      onChange={() => act(() => send('PUT', '/api/google/default-channel', { channel: ch.id }), `New uploads go to ${ch.title}.`)} />
                    <span className="truncate">{ch.title}</span>
                    {ch.id === data.default_channel && <span className="readout shrink-0">DEFAULT</span>}
                  </label>
                  <RemoveButton label={`remove ${ch.title}`} onConfirm={() => act(() => send('DELETE', `/api/google/youtube/${ch.id}`), `${ch.title} removed. Its scheduled clips need another channel.`)} />
                </li>
              ))}
            </ul>
            {adding === 'youtube'
              ? <ConnectForm kind="youtube" data={data} onCancel={() => setAdding('')} />
              : <Button variant="ghost" className="mt-3 px-3 py-1.5 text-xs" onClick={() => setAdding('youtube')}>Add a channel</Button>}
          </div>

          <div className="mt-7">
            <h3 className="text-sm font-medium text-ink flex items-center gap-2"><HardDrive size={16} className="text-brass" aria-hidden="true" /> Google Drive</h3>
            {data.drive ? (
              <>
                <div className="mt-2 flex items-center gap-3 rounded-input border border-rule px-3 py-2">
                  <span className="text-sm text-ink truncate flex-1">{data.drive.title}</span>
                  <RemoveButton label="disconnect Google Drive" onConfirm={() => act(() => send('DELETE', `/api/google/drive/${data.drive.id}`), 'Google Drive disconnected.')} />
                </div>
                <DriveFolders key={JSON.stringify(data.drive.folders)} drive={data.drive} act={act} busy={busy} />
              </>
            ) : <p className="text-xs text-muted mt-2">Not connected.</p>}
            {adding === 'drive'
              ? <ConnectForm kind="drive" data={data} onCancel={() => setAdding('')} />
              : <Button variant="ghost" className="mt-3 px-3 py-1.5 text-xs" onClick={() => setAdding('drive')}>{data.drive ? 'Use another account' : 'Connect Google Drive'}</Button>}
          </div>
        </>
      )}
    </section>
  );
}
