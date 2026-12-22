/** @type {import('tailwindcss').Config} */
export default {
  darkMode: ['selector', '[data-theme="dark"]'],
  content: [
    "./index.html",
    "./src/**/*.{js,ts,jsx,tsx}",
  ],
  theme: {
    extend: {
      colors: {
        // channel-backed (tokens.css) so alpha modifiers like bg-brass/10 compile
        // and every colour flips with the theme
        paper: "oklch(var(--c-paper) / <alpha-value>)",
        paper2: "oklch(var(--c-paper-2) / <alpha-value>)",
        paper3: "oklch(var(--c-paper-3) / <alpha-value>)",
        ink: "oklch(var(--c-ink) / <alpha-value>)",
        ink2: "oklch(var(--c-ink-2) / <alpha-value>)",
        muted: "oklch(var(--c-muted) / <alpha-value>)",
        brass: "oklch(var(--c-accent) / <alpha-value>)",
        brassink: "oklch(var(--c-accent-ink) / <alpha-value>)",
        ok: "oklch(var(--c-ok) / <alpha-value>)",
        warn: "oklch(var(--c-warn) / <alpha-value>)",
        danger: "oklch(var(--c-danger) / <alpha-value>)",
      },
      fontFamily: {
        sans: "var(--font-body)",
        mono: "var(--font-mono)",
      },
      borderColor: {
        rule: "var(--color-rule)",
        rule2: "var(--color-rule-2)",
      },
      borderRadius: {
        sm: "var(--radius-sm)",
        card: "var(--radius-card)",
        input: "var(--radius-input)",
      },
      fontSize: {
        micro: ["10.5px", { letterSpacing: "0.10em" }],
      },
      transitionTimingFunction: {
        out: "var(--ease-out)",
      },
      animation: {
        'fade': 'fadeIn 0.4s var(--ease-out)',
        // modals rise as bottom sheets on phones
        'sheet-up': 'sheetUp 0.26s var(--ease-out)',
      },
      keyframes: {
        fadeIn: {
          from: { opacity: '0' },
          to: { opacity: '1' },
        },
        sheetUp: {
          from: { transform: 'translateY(12px)', opacity: '0' },
          to: { transform: 'translateY(0)', opacity: '1' },
        },
      },
    },
  },
  plugins: [],
}
