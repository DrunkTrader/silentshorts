// "2:10", "1:02:03" or plain seconds -> seconds. Blank is null, junk is NaN.
export function parseTimecode(text) {
  const t = String(text || '').trim();
  if (!t) return null;
  if (!/^\d+(:[0-5]?\d){0,2}$/.test(t)) return NaN;
  return t.split(':').reduce((total, part) => total * 60 + Number(part), 0);
}
