// Pure helpers for the Tweet Card profile editor. The saved profile is a partial
// config (see silentshorts/layouts/tweet_card_config.py); the editor keeps a
// draft of it and PUTs the whole draft, so removing a key restores its default.

export const FONT_ROLES = [
  { path: ['profile', 'font'], label: 'Name and handle' },
  { path: ['headline', 'font'], label: 'Headline' },
  { path: ['stats', 'font'], label: 'Stats' },
  { path: ['date', 'font'], label: 'Date line' },
  { path: ['footer', 'font'], label: 'Footer' },
  { path: ['captions', 'font'], label: 'Captions' },
];
export const BUNDLED_FONTS = ['Archivo Black', 'Figtree', 'Liberation Serif'];
export const HIGHLIGHTS = [
  { value: 'auto', label: 'Auto (highlight the first part)' },
  { value: 'marker', label: 'Only **marked** words' },
  { value: 'none', label: 'No highlight' },
];

export const getIn = (obj, path) => path.reduce((o, k) => (o && typeof o === 'object' ? o[k] : undefined), obj);

// Immutable set; `undefined` removes the key and prunes sections left empty.
export function setIn(obj, path, value) {
  const [head, ...rest] = path;
  const base = obj && typeof obj === 'object' ? obj : {};
  const next = { ...base };
  const child = rest.length ? setIn(base[head], rest, value) : value;
  if (child === undefined || (rest.length && child && typeof child === 'object' && !Object.keys(child).length)) {
    delete next[head];
  } else {
    next[head] = child;
  }
  return next;
}

// A saved font may be the string shorthand or {family}; only the family is editable here.
export function fontFamily(cfg, path) {
  const v = getIn(cfg, path);
  if (typeof v === 'string') return v;
  return (v && v.family) || '';
}

export function setFontFamily(cfg, path, family) {
  const f = family.trim();
  return setIn(cfg, path, f ? { family: f } : undefined);
}

const COUNT_RE = /^\s*([0-9][0-9,]*(?:\.[0-9]+)?)\s*([kKmMbB]?)\s*$/;

// Mirrors Count + parse_count: "random" or a number with an optional K/M/B, 1 to 12 characters.
export function countError(text) {
  const t = String(text ?? '').trim();
  if (!t) return 'Enter a number such as 2.5M, or choose random';
  if (t.length > 12) return 'At most 12 characters';
  if (t.toLowerCase() !== 'random' && !COUNT_RE.test(t)) return 'Use a number such as 792, 54.5K or 2.5M';
  return '';
}

export const normaliseCount = (text) => {
  const t = String(text).trim();
  return t.toLowerCase() === 'random' ? 'random' : t.replace(/[kmb]$/, (c) => c.toUpperCase());
};

export const STAT_FIELDS = [
  { key: 'likes', label: 'Likes' },
  { key: 'retweets', label: 'Retweets' },
  { key: 'quote_tweets', label: 'Quote tweets' },
];

export const normaliseHandle = (text) => {
  const t = text.trim();
  return t && !t.startsWith('@') ? `@${t}` : t;
};

// One-line problem per field the server would refuse, keyed by a stable id.
export function validate(cfg, effective) {
  const read = (path) => getIn(cfg, path) ?? getIn(effective, path);
  const errors = {};
  const name = String(read(['profile', 'name']) ?? '').trim();
  if (!name || name.length > 60) errors.name = 'Name must be 1 to 60 characters';
  if (String(read(['profile', 'handle']) ?? '').length > 40) errors.handle = 'Handle can be at most 40 characters';
  const headline = String(read(['headline', 'text']) ?? '');
  if (!headline.trim() || headline.length > 200) errors.headline = 'Headline must be 1 to 200 characters, or auto';
  const date = String(read(['date', 'text']) ?? '');
  if (!date.trim() || date.length > 80) errors.date = 'Date line must be 1 to 80 characters, or auto';
  if (String(read(['footer', 'text']) ?? '').length > 80) errors.footer = 'Footer can be at most 80 characters';
  for (const { key } of STAT_FIELDS) {
    const v = read(['stats', key]);
    const err = countError(v);
    if (err) errors[key] = err;
  }
  for (const { path } of FONT_ROLES) {
    if (fontFamily(cfg, path).length > 60) errors[`font_${path[0]}`] = 'Font name can be at most 60 characters';
  }
  return errors;
}
