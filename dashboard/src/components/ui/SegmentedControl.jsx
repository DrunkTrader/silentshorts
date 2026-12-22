/**
 * The single option-toggle group (docs/design.md): position, size, animation
 * and mode pickers.
 *
 * Props:
 *  - options: [{ value, label }]
 *  - value: selected value
 *  - onChange(value)
 *  - columns: grid column count (default: options.length, capped at 4)
 *  - size: 'sm' | 'md'
 */
export default function SegmentedControl({ options, value, onChange, columns, size = 'md' }) {
  const cols = columns || Math.min(options.length, 4);
  const pad = size === 'sm' ? 'px-2.5 py-1.5' : 'px-3 py-2.5';

  // Responsive tracks: `cols` columns when they fit, wrapping to fewer on
  // narrow containers so options never crush below a readable width.
  const minCol = size === 'sm' ? 48 : 88;
  const gridTemplateColumns = `repeat(auto-fill, minmax(max(${minCol}px, calc((100% - ${(cols - 1) * 6}px) / ${cols})), 1fr))`;

  return (
    <div className="grid gap-1.5" style={{ gridTemplateColumns }} role="radiogroup">
      {options.map((opt) => {
        const active = value === opt.value;
        return (
          <button
            key={opt.value}
            type="button"
            role="radio"
            aria-checked={active}
            onClick={() => onChange(opt.value)}
            className={`segment ${pad} rounded-input border text-xs lowercase flex flex-col items-center justify-center gap-1 transition-colors duration-200
              ${active
                ? 'border-ink bg-paper3 text-ink'
                : 'border-rule bg-paper text-muted hover:text-ink2 hover:border-rule2'}`}
          >
            <span className="font-medium">{opt.label}</span>
          </button>
        );
      })}
    </div>
  );
}
