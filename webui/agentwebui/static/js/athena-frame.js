// Pure helpers for the Athena tab's frame (athena-embed.js), kept apart so they run anywhere (tests run them in node).
// Athena-specific (this fork).

// The console knows two themes. This app's light ones (Light, Paper, a light Custom) set `color-scheme: light` on the
// page (tokens.css); every other one is dark to the console.
export function frameTheme(colorScheme) {
  return String(colorScheme || '').includes('light') ? 'light' : 'dark';
}

// A console address as the page reported it, without the parameters this app added to the frame's address.
export function pagePath(path) {
  let p = String(path || '/');
  for (const key of ['athena_project', 'athena_theme']) p = p.replace(new RegExp(`([?&])${key}=[^&]*&?`), '$1');
  return p.replace(/[?&]$/, '');
}
