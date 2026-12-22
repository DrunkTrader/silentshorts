import js from '@eslint/js'
import globals from 'globals'
import reactHooks from 'eslint-plugin-react-hooks'
import reactRefresh from 'eslint-plugin-react-refresh'
import { defineConfig, globalIgnores } from 'eslint/config'

export default defineConfig([
  globalIgnores(['dist']),
  {
    files: ['**/*.{js,jsx}'],
    extends: [
      js.configs.recommended,
      reactHooks.configs['recommended-latest'],
      reactRefresh.configs.vite,
    ],
    languageOptions: {
      ecmaVersion: 2020,
      globals: globals.browser,
      parserOptions: {
        ecmaVersion: 'latest',
        ecmaFeatures: { jsx: true },
        sourceType: 'module',
      },
    },
    rules: {
      // `catch (e)` / `catch (_)` with the error deliberately ignored is the
      // house style for best-effort localStorage and fetch calls.
      'no-unused-vars': ['error', {
        varsIgnorePattern: '^[A-Z_]', argsIgnorePattern: '^(Icon|Tag|_)', caughtErrors: 'none',  // `icon: Icon` / `as: Tag` are rendered as JSX tags, which this config cannot see
      }],
      'no-empty': ['error', { allowEmptyCatch: true }],
      // Contexts and modals export a hook or a constant next to the component.
      'react-refresh/only-export-components': ['error', { allowConstantExport: true }],
    },
  },
  {
    files: ['vite.config.js'],
    languageOptions: { globals: { ...globals.node } },
  },
])
