// Theme: localStorage.os_theme ('light' | 'dark'), dark when none is stored.
// The same rule is inlined in index.html so the first paint is already right.
const KEY = 'os_theme'

export function currentTheme() {
  return document.documentElement.dataset.theme
}

export function setTheme(theme) {
  try { localStorage.setItem(KEY, theme) } catch { /* private mode: still apply for this session */ }
  document.documentElement.dataset.theme = theme
  document.querySelector('meta[name="color-scheme"]')?.setAttribute('content', theme)
  document.querySelector('meta[name="theme-color"]')?.setAttribute('content', theme === 'dark' ? '#0b0b0c' : '#faf9f7')
}
