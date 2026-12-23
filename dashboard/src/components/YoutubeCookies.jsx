import React, { useEffect, useRef, useState } from 'react';
import { Loader2, Upload } from 'lucide-react';
import { apiJson } from '../lib/api';
import Button from './ui/Button';

// Settings: the cookies of a signed-in YouTube account. They go to the server
// once and never come back; only their count and dates do.

const URL_PATH = '/api/youtube-cookies';
const MAX_BYTES = 1_000_000;

const day = (seconds) => new Date(seconds * 1000)
  .toLocaleDateString('en-GB', { day: 'numeric', month: 'short', year: 'numeric' });

const isPast = (seconds) => Boolean(seconds) && seconds * 1000 < Date.now();

function describe({ source, count, signed_in: signedIn, expires_at: expiresAt, saved_at: savedAt }) {
  if (!source) return 'None yet. Public videos may still work.';
  const from = source === 'env'
    ? "from the server's .env file"
    : `added here${savedAt ? ` on ${day(savedAt)}` : ''}`;
  const cookies = `${count} ${count === 1 ? 'cookie' : 'cookies'}`;
  const expiry = expiresAt && !isPast(expiresAt) ? ` They expire on ${day(expiresAt)}.` : '';
  return `${cookies}, ${signedIn ? 'signed in' : 'not signed in'}, ${from}.${expiry}`;
}

export default function YoutubeCookies() {
  const [status, setStatus] = useState(null);
  const [text, setText] = useState('');
  const [busy, setBusy] = useState('');
  const [asking, setAsking] = useState(false);
  const [error, setError] = useState({ at: '', message: '' });
  const [notice, setNotice] = useState('');
  const fileRef = useRef(null);

  useEffect(() => {
    let live = true;
    apiJson(URL_PATH).then((s) => { if (live) setStatus(s); })
      .catch((e) => { if (live) setError({ at: 'load', message: e.detail || 'Could not read the cookie status.' }); });
    return () => { live = false; };
  }, []);

  const fail = (at, message) => setError({ at, message });

  const send = async (at, options, done) => {
    setBusy(at);
    setError({ at: '', message: '' });
    setNotice('');
    try {
      setStatus(await apiJson(URL_PATH, options));
      setNotice(done);
      return true;
    } catch (e) {
      fail(at, e.detail || 'That did not work. Try again.');
      return false;
    } finally {
      setBusy('');
    }
  };

  const save = (at, value) => send(at, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ text: value }),
  }, 'Cookies saved. The next job uses them.');

  const pickFile = async (e) => {
    const file = e.target.files?.[0];
    e.target.value = '';  // so the same file can be chosen again
    if (!file) return;
    setNotice('');
    if (file.size > MAX_BYTES) {
      fail('file', 'That file is larger than 1 MB. Export only the youtube.com cookies.');
      return;
    }
    let value;
    try {
      value = await file.text();
    } catch {
      fail('file', 'Could not read that file.');
      return;
    }
    await save('file', value);
  };

  const submitPaste = async (e) => {
    e.preventDefault();
    if (await save('paste', text)) setText('');
  };

  const remove = async () => {
    await send('remove', { method: 'DELETE' }, 'Cookies removed.');
    setAsking(false);
  };

  const alert = (at) => error.at === at && (
    <p className="text-danger text-sm mt-2" role="alert">{error.message}</p>
  );

  return (
    <section className="card p-4 sm:p-6 mb-6" aria-labelledby="cookies-title">
      <h2 id="cookies-title" className="font-display lowercase text-lg text-ink">YouTube cookies</h2>
      <p className="text-xs text-muted mt-1 leading-relaxed">
        YouTube sometimes asks this server to prove it is not a bot; cookies of a signed-in account get past that.
      </p>

      {alert('load')}
      {status && <p className="text-sm text-ink mt-4">{describe(status)}</p>}
      {status && isPast(status.expires_at) && (
        <p className="text-sm text-warn mt-1">
          They expired on {day(status.expires_at)}. Export them again and replace them.
        </p>
      )}
      {notice && <p className="text-sm text-ink mt-2" role="status">{notice}</p>}

      <ol className="list-decimal pl-5 mt-4 space-y-1 text-xs text-ink2 leading-relaxed">
        <li>Sign in to youtube.com in a private window.</li>
        <li>Export cookies.txt with a browser extension such as &quot;Get cookies.txt LOCALLY&quot;.</li>
        <li>Close that window without signing out and choose the file here.</li>
      </ol>
      <p className="text-xs text-muted mt-2">They stay on this server and are sent only to YouTube.</p>

      <div className="flex flex-wrap items-center gap-2 mt-4">
        <input ref={fileRef} type="file" accept=".txt,text/plain" tabIndex={-1} aria-label="cookies.txt file"
          className="sr-only" onChange={pickFile} />
        <Button variant="ghost" className="px-3 py-1.5 text-xs" disabled={Boolean(busy)}
          onClick={() => fileRef.current?.click()}>
          {busy === 'file'
            ? <Loader2 size={14} className="animate-spin" aria-hidden="true" />
            : <Upload size={14} aria-hidden="true" />}
          Choose cookies.txt
        </Button>
        {status?.source === 'app' && (asking ? (
          <span className="flex items-center gap-1.5">
            <Button variant="danger" className="px-2.5 py-1 text-xs" disabled={Boolean(busy)} onClick={remove}>
              Remove cookies
            </Button>
            <Button variant="quiet" className="px-2.5 py-1 text-xs" autoFocus onClick={() => setAsking(false)}>
              Keep
            </Button>
          </span>
        ) : (
          <Button variant="quiet" className="px-2.5 py-1 text-xs" disabled={Boolean(busy)}
            onClick={() => setAsking(true)}>
            Remove
          </Button>
        ))}
      </div>
      {alert('file')}
      {alert('remove')}

      <details className="mt-3">
        <summary className="cursor-pointer text-xs text-ink2">Paste the text instead</summary>
        <form onSubmit={submitPaste} className="mt-2 space-y-2">
          <label htmlFor="cookies-text" className="block text-xs text-muted">Content of cookies.txt</label>
          <textarea id="cookies-text" className="input-field font-mono" rows={5} value={text}
            spellCheck={false} autoComplete="off" autoCorrect="off" autoCapitalize="off"
            onChange={(e) => setText(e.target.value)} />
          {alert('paste')}
          <Button type="submit" variant="ghost" className="px-3 py-1.5 text-xs"
            disabled={Boolean(busy) || !text.trim()}>
            {busy === 'paste' && <Loader2 size={14} className="animate-spin" aria-hidden="true" />} Save cookies
          </Button>
        </form>
      </details>
    </section>
  );
}
