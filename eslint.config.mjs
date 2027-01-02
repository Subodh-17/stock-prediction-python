// Run by CI with npx, so the project needs no lint dependency. Only rules that point at likely mistakes.
const names = (list) => Object.fromEntries(list.split(" ").map((n) => [n, "readonly"]));

export default [{
  files: ["public/static/**/*.js"],
  languageOptions: {
    ecmaVersion: 2024, sourceType: "script",
    globals: names("window document navigator location history localStorage sessionStorage console fetch URL URLSearchParams AbortController AbortSignal Blob FormData Image FileReader Event CustomEvent HTMLElement Element Node crypto performance matchMedia getComputedStyle setTimeout clearTimeout setInterval clearInterval requestAnimationFrame cancelAnimationFrame ResizeObserver IntersectionObserver MutationObserver CSS confirm alert prompt devicePixelRatio innerWidth innerHeight addEventListener"),
  },
  rules: {
    "no-undef": "error", "no-unused-vars": ["error", { args: "none", caughtErrors: "none", ignoreRestSiblings: true }],
    "no-dupe-keys": "error", "no-dupe-args": "error", "no-dupe-else-if": "error", "no-duplicate-case": "error", "no-unreachable": "error",
    "no-const-assign": "error", "no-func-assign": "error", "no-self-assign": "error", "no-self-compare": "error", "no-unsafe-finally": "error",
    "no-unsafe-negation": "error", "no-unsafe-optional-chaining": "error", "use-isnan": "error", "valid-typeof": "error", "no-redeclare": "error",
  },
}];
