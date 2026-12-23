import { useEffect, useId, useMemo, useRef, useState } from 'react';
import { ArrowDown, ChevronDown, Terminal } from 'lucide-react';
import { logLines } from '../lib/jobLog';

// The job's log. `fill`: take the height the parent has left (a running job on a
// wide screen), else a capped box. It follows the newest line until the reader
// scrolls up.
export default function JobLog({ logs, times, fill = false, defaultOpen = false }) {
  const [open, setOpen] = useState(defaultOpen);
  const [debug, setDebug] = useState(false);
  const [following, setFollowing] = useState(true);
  const box = useRef(null);
  const id = useId();
  const all = useMemo(() => logLines(logs, times), [logs, times]);
  const plain = useMemo(() => all.filter((l) => !l.debug), [all]);
  const lines = debug ? all : plain;
  const hidden = all.length - plain.length;

  useEffect(() => {
    if (following && box.current) box.current.scrollTop = box.current.scrollHeight;
  }, [lines.length, following, open]);

  const onScroll = (e) => {
    const { scrollHeight, scrollTop, clientHeight } = e.currentTarget;
    setFollowing(scrollHeight - scrollTop - clientHeight < 24);
  };

  return (
    <section
      aria-label="Log"
      className={`relative flex flex-col rounded-input border border-rule bg-paper overflow-hidden ${fill && open ? 'md:flex-1 md:min-h-[14rem]' : 'shrink-0'}`}
    >
      <div className="flex items-center gap-3 px-3.5 sm:px-4 bg-paper2 text-xs text-muted">
        <button
          type="button"
          onClick={() => setOpen((v) => !v)}
          aria-expanded={open}
          aria-controls={id}
          className="flex-1 min-h-10 flex items-center gap-2 text-left hover:text-ink transition-colors"
        >
          <Terminal size={14} aria-hidden="true" />
          <span className="text-ink2 font-medium">Log</span>
          <span className="tabular">{lines.length} {lines.length === 1 ? 'line' : 'lines'}</span>
          <ChevronDown size={16} aria-hidden="true" className={`transition-transform duration-200 ${open ? 'rotate-180' : ''}`} />
        </button>
        {open && hidden > 0 && (
          <label className="flex items-center gap-2 min-h-10 cursor-pointer whitespace-nowrap hover:text-ink transition-colors">
            <input type="checkbox" checked={debug} onChange={(e) => setDebug(e.target.checked)} className="accent-[var(--color-accent)]" />
            debug ({hidden})
          </label>
        )}
      </div>
      {open && (
        <div
          id={id}
          ref={box}
          onScroll={onScroll}
          role="log"
          aria-live="off"
          aria-label="Log lines"
          tabIndex={0}
          className={`px-3.5 sm:px-4 py-3 overflow-y-auto custom-scrollbar border-t border-rule font-mono text-xs leading-relaxed ${fill ? 'max-h-72 md:max-h-none md:flex-1 md:min-h-0' : 'max-h-72'}`}
        >
          {lines.length === 0 && <p className="text-muted">Nothing yet.</p>}
          {lines.map((l) => (
            <div key={l.n} className="flex gap-3 py-0.5">
              <span className="hidden sm:inline shrink-0 text-muted tabular">{l.time}</span>
              <span className={`min-w-0 break-words ${l.error ? 'text-danger' : l.debug ? 'text-muted' : 'text-ink2'}`}>{l.text}</span>
            </div>
          ))}
        </div>
      )}
      {open && !following && (
        <button
          type="button"
          onClick={() => setFollowing(true)}
          className="absolute bottom-3 right-4 inline-flex items-center gap-1.5 rounded-input border border-rule2 bg-paper2 px-3 py-1.5 text-xs text-ink shadow-lg hover:bg-paper3 transition-colors"
        >
          <ArrowDown size={12} aria-hidden="true" /> Latest
        </button>
      )}
    </section>
  );
}
