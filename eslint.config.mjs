// Run by CI with npx, so the project needs no lint dependency. Only rules that point at likely mistakes.
import { readFileSync, readdirSync } from 'node:fs';

const names = list => Object.fromEntries(list.split(' ').map(n => [n, 'readonly']));

// The workstation's scripts share the page's top-level scope, so each one may use the names that the others declare there.
const WS = 'public/static/ws/';
const shared = Object.fromEntries(
  readdirSync(WS).flatMap(f =>
    [...readFileSync(WS + f, 'utf8').matchAll(/^(?:async )?(?:function|const|let) (\w+|\$)/gm)].map(m => [m[1], 'writable'])
  )
);

export default [
  {
    files: ['public/static/**/*.js'],
    languageOptions: {
      ecmaVersion: 2024,
      sourceType: 'script',
      globals: names(
        'window document navigator location history localStorage sessionStorage console fetch URL URLSearchParams AbortController AbortSignal Blob FormData Image FileReader Event CustomEvent HTMLElement Element Node crypto performance matchMedia getComputedStyle setTimeout clearTimeout setInterval clearInterval requestAnimationFrame cancelAnimationFrame ResizeObserver IntersectionObserver MutationObserver CSS confirm alert prompt devicePixelRatio innerWidth innerHeight addEventListener'
      ),
    },
    rules: {
      'no-undef': 'error',
      'no-unused-vars': ['error', { args: 'none', caughtErrors: 'none', ignoreRestSiblings: true }],
      'no-dupe-keys': 'error',
      'no-dupe-args': 'error',
      'no-dupe-else-if': 'error',
      'no-duplicate-case': 'error',
      'no-unreachable': 'error',
      'no-const-assign': 'error',
      'no-func-assign': 'error',
      'no-self-assign': 'error',
      'no-self-compare': 'error',
      'no-unsafe-finally': 'error',
      'no-unsafe-negation': 'error',
      'no-unsafe-optional-chaining': 'error',
      'use-isnan': 'error',
      'valid-typeof': 'error',
      'no-redeclare': 'error',
    },
  },
  {
    files: ['public/static/ws/*.js'],
    languageOptions: { globals: shared },
    rules: {
      'no-redeclare': ['error', { builtinGlobals: false }],
      'no-unused-vars': ['error', { vars: 'local', args: 'none', caughtErrors: 'none', ignoreRestSiblings: true }],
    },
  },
];
