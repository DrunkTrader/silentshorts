import React, { useCallback, useEffect, useRef, useState } from 'react';
import { Loader2 } from 'lucide-react';
import { apiFetch, apiJson } from '../lib/api';
import { getApiUrl } from '../config';
import {
  BUNDLED_FONTS, FONT_ROLES, HIGHLIGHTS, STAT_FIELDS, fontFamily, getIn, normaliseCount,
  normaliseHandle, setFontFamily, setIn, validate,
} from '../lib/tweetCard';
import Button from './ui/Button';

const JSON_HEADERS = { 'Content-Type': 'application/json' };

const failureText = async (res) => {
  const text = await res.text().catch(() => '');
  try {
    const d = JSON.parse(text).detail;
    if (typeof d === 'string') return d;
  } catch (_) { /* not JSON */ }
  return `Request failed (${res.status})`;
};

const messageOf = (e) => e?.detail || e?.message || 'Request failed';

// The saved Tweet Card profile: the same /api/tweet-card/profile the Telegram bot
// reads and writes, so a card styled here is the card a bot job renders.
export default function TweetCardProfile() {
  const [saved, setSaved] = useState(null);
  const [effective, setEffective] = useState({});
  const [draft, setDraft] = useState({});
  const [loadError, setLoadError] = useState('');
  const [error, setError] = useState('');
  const [note, setNote] = useState('');
  const [busy, setBusy] = useState('');
  const [preview, setPreview] = useState('');
  const [avatarUrl, setAvatarUrl] = useState('');
  const fileRef = useRef(null);

  const adopt = useCallback((view) => {
    setSaved(view.config || {});
    setDraft(view.config || {});
    setEffective(view.effective || {});
    setAvatarUrl(view.avatar_url || '');
  }, []);

  useEffect(() => {
    let live = true;
    apiJson('/api/tweet-card/profile')
      .then((view) => { if (live) adopt(view); })
      .catch((e) => { if (live) setLoadError(messageOf(e)); });
    return () => { live = false; };
  }, [adopt]);

  useEffect(() => () => { if (preview) URL.revokeObjectURL(preview); }, [preview]);

  if (loadError) return <p className="text-danger text-sm mt-3" role="alert">Could not load your card profile: {loadError}</p>;
  if (!saved) return <p className="readout mt-3" role="status"><Loader2 size={12} className="inline animate-spin" aria-hidden="true" /> Loading your card profile</p>;

  const read = (path) => getIn(draft, path) ?? getIn(effective, path);
  const errors = validate(draft, effective);
  const invalid = Object.keys(errors).length > 0;
  const dirty = JSON.stringify(draft) !== JSON.stringify(saved);
  const set = (path, value) => { setDraft((d) => setIn(d, path, value)); setNote(''); };
  const text = (path) => (e) => set(path, e.target.value);
  const flag = (path) => (e) => set(path, e.target.checked);
  const withStatus = async (label, fn) => {
    setBusy(label);
    setError('');
    try { await fn(); } catch (e) { setError(messageOf(e)); } finally { setBusy(''); }
  };

  const save = () => withStatus('save', async () => {
    adopt(await apiJson('/api/tweet-card/profile', { method: 'PUT', headers: JSON_HEADERS, body: JSON.stringify(draft) }));
    setNote('Saved as your default card.');
  });

  const showPreview = () => withStatus('preview', async () => {
    const res = await apiFetch('/api/tweet-card/preview', { method: 'POST', headers: JSON_HEADERS, body: JSON.stringify(draft) });
    if (!res.ok) throw new Error(await failureText(res));
    setPreview(URL.createObjectURL(await res.blob()));
  });

  const upload = (file) => file && withStatus('avatar', async () => {
    const form = new FormData();
    form.append('file', file);
    const res = await apiFetch('/api/tweet-card/avatar', { method: 'POST', body: form });
    if (!res.ok) throw new Error(await failureText(res));
    const { id, url } = await res.json();
    setAvatarUrl(url);
    set(['profile', 'avatar'], id);
  });

  const stat = ({ key, label }) => {
    const value = String(read(['stats', key]) ?? 'random');
    const random = value.toLowerCase() === 'random';
    const id = `tc-stat-${key}`;
    return (
      <div key={key}>
        <label htmlFor={id} className="eyebrow block mb-1.5">{label}</label>
        <select
          aria-label={`${label} source`}
          className="input-field mb-1.5"
          value={random ? 'random' : 'manual'}
          onChange={(e) => set(['stats', key], e.target.value === 'random' ? 'random' : (random ? '1K' : value))}
        >
          <option value="random">Random</option>
          <option value="manual">Set a number</option>
        </select>
        <input
          id={id}
          className="input-field"
          value={random ? 'random' : value}
          disabled={random}
          onChange={(e) => set(['stats', key], e.target.value)}
          onBlur={(e) => { if (!random && !errors[key]) set(['stats', key], normaliseCount(e.target.value)); }}
          aria-invalid={!!errors[key] || undefined}
          aria-describedby={errors[key] ? `${id}-err` : undefined}
          inputMode="text"
        />
        {errors[key] && <p id={`${id}-err`} className="text-danger text-[11px] mt-1">{errors[key]}</p>}
      </div>
    );
  };

  const field = (id, label, path, errKey, props = {}) => (
    <div>
      <label htmlFor={id} className="eyebrow block mb-1.5">{label}</label>
      <input
        id={id}
        className="input-field"
        value={read(path) ?? ''}
        onChange={text(path)}
        aria-invalid={!!errors[errKey] || undefined}
        aria-describedby={errors[errKey] ? `${id}-err` : undefined}
        {...props}
      />
      {errors[errKey] && <p id={`${id}-err`} className="text-danger text-[11px] mt-1">{errors[errKey]}</p>}
    </div>
  );

  const toggle = (id, label, path) => (
    <label htmlFor={id} className="flex items-center gap-2 text-xs text-ink2 cursor-pointer select-none">
      <input id={id} type="checkbox" checked={!!read(path)} onChange={flag(path)} className="w-4 h-4 shrink-0 accent-[var(--color-accent)] cursor-pointer" />
      {label}
    </label>
  );

  const avatarId = read(['profile', 'avatar']);

  return (
    <section className="mt-3 pt-3 border-t border-rule" aria-label="Tweet card profile">
      <p className="text-[11px] leading-relaxed text-muted mb-3">
        Saved as your default card, the same one the Telegram bot uses. Every Tweet Card clip picks it up.
      </p>

      <fieldset className="grid gap-3 sm:grid-cols-2 mb-4">
        <legend className="eyebrow mb-2">Profile</legend>
        {field('tc-name', 'Display name', ['profile', 'name'], 'name', { maxLength: 60 })}
        <div>
          <label htmlFor="tc-handle" className="eyebrow block mb-1.5">Handle</label>
          <input
            id="tc-handle"
            className="input-field"
            value={read(['profile', 'handle']) ?? ''}
            onChange={text(['profile', 'handle'])}
            onBlur={(e) => set(['profile', 'handle'], normaliseHandle(e.target.value))}
            maxLength={40}
            aria-invalid={!!errors.handle || undefined}
          />
          {errors.handle && <p className="text-danger text-[11px] mt-1">{errors.handle}</p>}
        </div>
        <div className="sm:col-span-2 flex flex-wrap items-center gap-3">
          {avatarUrl && <img src={getApiUrl(avatarUrl)} alt="Uploaded avatar" className="w-12 h-12 rounded-full object-cover border border-rule2" />}
          <input ref={fileRef} type="file" accept="image/*" tabIndex={-1} aria-label="Avatar image" className="hidden" onChange={(e) => { upload(e.target.files?.[0]); e.target.value = ''; }} />
          <Button variant="ghost" className="px-3 py-1.5 text-xs" disabled={busy === 'avatar'} onClick={() => fileRef.current?.click()}>
            {busy === 'avatar' ? 'Uploading' : avatarId ? 'Replace avatar' : 'Upload avatar'}
          </Button>
          {avatarId && <Button variant="quiet" className="px-3 py-1.5 text-xs" onClick={() => { setAvatarUrl(''); set(['profile', 'avatar'], undefined); }}>Remove avatar</Button>}
          <span className="readout">{avatarId ? 'Avatar set' : 'Default avatar'} · up to 5 MB</span>
        </div>
        <div className="sm:col-span-2 flex flex-wrap items-center gap-x-6 gap-y-2">
          {toggle('tc-badge', 'Verified badge', ['profile', 'show_badge'])}
          {toggle('tc-dots', 'Menu dots', ['profile', 'show_menu_dots'])}
          <label htmlFor="tc-badge-color" className="flex items-center gap-2 text-xs text-ink2">
            Badge colour
            <input id="tc-badge-color" type="color" value={read(['profile', 'badge_color']) || '#1d9bf0'} onChange={text(['profile', 'badge_color'])} className="h-8 w-10 p-0.5 rounded-input border border-rule2 bg-paper2" />
          </label>
        </div>
      </fieldset>

      <fieldset className="grid gap-3 sm:grid-cols-2 mb-4">
        <legend className="eyebrow mb-2">Headline</legend>
        <div className="sm:col-span-2">{field('tc-headline', 'Headline text, or auto for the clip\'s own', ['headline', 'text'], 'headline', { maxLength: 200 })}</div>
        <div>
          <label htmlFor="tc-highlight" className="eyebrow block mb-1.5">Highlight</label>
          <select id="tc-highlight" className="input-field" value={read(['headline', 'highlight']) || 'auto'} onChange={text(['headline', 'highlight'])}>
            {HIGHLIGHTS.map((h) => <option key={h.value} value={h.value}>{h.label}</option>)}
          </select>
        </div>
        <label htmlFor="tc-hl-color" className="flex items-center gap-2 text-xs text-ink2 sm:self-end sm:pb-2">
          Highlight colour
          <input id="tc-hl-color" type="color" value={read(['headline', 'highlight_color']) || '#ffd400'} onChange={text(['headline', 'highlight_color'])} className="h-8 w-10 p-0.5 rounded-input border border-rule2 bg-paper2" />
        </label>
        {(read(['headline', 'highlight']) || 'auto') === 'auto' && (
          <div>
            <label htmlFor="tc-ratio" className="eyebrow block mb-1.5">Share highlighted ({Math.round((read(['headline', 'highlight_ratio']) ?? 0.5) * 100)}%)</label>
            <input id="tc-ratio" type="range" min="0" max="1" step="0.05" className="w-full" value={read(['headline', 'highlight_ratio']) ?? 0.5} onChange={(e) => set(['headline', 'highlight_ratio'], Number(e.target.value))} />
          </div>
        )}
      </fieldset>

      <fieldset className="grid gap-3 sm:grid-cols-3 mb-4">
        <legend className="eyebrow mb-2">Stats</legend>
        <div className="sm:col-span-3">{toggle('tc-stats-on', 'Show stats row', ['stats', 'enabled'])}</div>
        {STAT_FIELDS.map(stat)}
      </fieldset>

      <fieldset className="grid gap-3 sm:grid-cols-2 mb-4">
        <legend className="eyebrow mb-2">Date line and footer</legend>
        <div>
          {toggle('tc-date-on', 'Show date line', ['date', 'enabled'])}
          <div className="mt-2">{field('tc-date', 'Date line, or auto for a random date', ['date', 'text'], 'date', { maxLength: 80 })}</div>
        </div>
        <div>
          {toggle('tc-footer-on', 'Show footer', ['footer', 'enabled'])}
          <div className="mt-2">{field('tc-footer', 'Footer text', ['footer', 'text'], 'footer', { maxLength: 80 })}</div>
        </div>
      </fieldset>

      <fieldset className="grid gap-3 sm:grid-cols-3 mb-4">
        <legend className="eyebrow mb-2">Fonts per role</legend>
        <datalist id="tc-fonts">{BUNDLED_FONTS.map((f) => <option key={f} value={f} />)}</datalist>
        {FONT_ROLES.map(({ path, label }) => {
          const id = `tc-font-${path[0]}`;
          return (
            <div key={id}>
              <label htmlFor={id} className="eyebrow block mb-1.5">{label}</label>
              <input
                id={id}
                list="tc-fonts"
                className="input-field"
                placeholder="Default"
                value={fontFamily(draft, path)}
                onChange={(e) => { setDraft((d) => setFontFamily(d, path, e.target.value)); setNote(''); }}
                aria-invalid={!!errors[`font_${path[0]}`] || undefined}
              />
              {errors[`font_${path[0]}`] && <p className="text-danger text-[11px] mt-1">{errors[`font_${path[0]}`]}</p>}
            </div>
          );
        })}
        <p className="sm:col-span-3 text-[11px] leading-relaxed text-muted">
          A bundled font or any family installed on the server. Leave blank for the default. Font files cannot be uploaded here.
        </p>
      </fieldset>

      <div className="flex flex-wrap items-center gap-2">
        <Button disabled={!!busy || invalid || !dirty} onClick={save}>
          {busy === 'save' ? <Loader2 size={16} className="animate-spin" aria-hidden="true" /> : null}
          Save as default card
        </Button>
        <Button variant="ghost" disabled={!!busy || invalid} onClick={showPreview}>
          {busy === 'preview' ? <Loader2 size={16} className="animate-spin" aria-hidden="true" /> : null}
          Preview
        </Button>
        {dirty && <span className="readout">Unsaved changes</span>}
      </div>
      {error && <p className="text-danger text-sm mt-3 break-words" role="alert">{error}</p>}
      {note && <p className="text-sm text-ink mt-3" role="status">{note}</p>}
      {preview && <img src={preview} alt="Tweet card preview" className="mt-4 max-w-[240px] w-full rounded-input border border-rule2" />}
    </section>
  );
}
