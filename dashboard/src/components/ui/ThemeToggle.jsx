import { useState } from 'react';
import { Moon, Sun } from 'lucide-react';
import { currentTheme, setTheme } from '../../lib/theme';

// Light/dark switch. Starts from the pre-paint value set in index.html.
export default function ThemeToggle() {
  const [theme, setLocal] = useState(currentTheme);
  const dark = theme === 'dark';
  const toggle = () => {
    const next = dark ? 'light' : 'dark';
    setTheme(next);
    setLocal(next);
  };
  return (
    <button
      type="button"
      onClick={toggle}
      aria-pressed={dark}
      aria-label="Dark theme"
      title={dark ? 'Switch to light theme' : 'Switch to dark theme'}
      className="w-8 h-8 rounded-full flex items-center justify-center text-muted hover:text-ink hover:bg-paper3 transition-colors"
    >
      {dark ? <Sun size={16} /> : <Moon size={16} />}
    </button>
  );
}
