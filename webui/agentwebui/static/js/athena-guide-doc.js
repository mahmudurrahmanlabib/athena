// "How Athena works" (#/athena/guide): the rules for its Markdown, kept apart from the page (athena-guide.js) so the
// tests run them with node. The text lives in static/guide/*.md, one file per part: "# Title" names the part, each
// "## Heading" is a section (and a line in the table of contents), and a ```flow block is the diagram, one step per
// line as "who | title | what happens". Which parts a person reads depends on their role. No imports.
// Athena-specific (this fork).

// The parts, in reading order. `roles`: who reads it (everyone when absent).
export const PARTS = [
  { id: 'overview', file: 'overview.md' },
  { id: 'engineers', file: 'engineers.md' },
  { id: 'admins', file: 'admins.md', roles: ['admin', 'lead'] },
];

// The parts for a role: everyone reads the overview and the Engineer part; Admins and Leads read theirs too. Without
// a role (the chat app signed in with its own password, no Athena account) every part shows, as every Athena tab does.
export function partsFor(role) {
  const r = String(role || '').trim().toLowerCase();
  return PARTS.filter((p) => !p.roles || !r || p.roles.includes(r));
}

// A heading as an id for links (#/athena/guide?s=<id>): lower case, words joined by dashes.
export function slug(text) {
  return String(text || '').toLowerCase().replace(/[`*_~'’]/g, '').replace(/&/g, ' and ')
    .replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '') || 'section';
}

// One part's Markdown -> { title, intro, sections: [{ id, title, body }] }. `taken` collects ids across parts, so a
// heading that repeats one before it gets -2, -3… Headings inside a code fence stay text.
export function splitPart(source, taken = new Set()) {
  const lines = String(source || '').replace(/\r\n?/g, '\n').split('\n');
  let title = '';
  const intro = [];
  const sections = [];
  let fence = null;
  for (const line of lines) {
    const mark = line.match(/^\s*(```+|~~~+)/);
    if (mark) fence = fence ? (mark[1][0] === fence[0] && mark[1].length >= fence.length ? null : fence) : mark[1];
    const head = !fence && !mark && line.match(/^(#{1,2})\s+(.*?)\s*#*\s*$/);
    if (head && head[1] === '#' && !title && !sections.length) { title = head[2]; continue; }
    if (head && head[1] === '##') {
      let id = slug(head[2]);
      for (let n = 2; taken.has(id); n++) id = `${slug(head[2])}-${n}`;
      taken.add(id);
      sections.push({ id, title: head[2], body: [] });
      continue;
    }
    (sections.length ? sections[sections.length - 1].body : intro).push(line);
  }
  return { title, intro: intro.join('\n').trim(), sections: sections.map((s) => ({ ...s, body: s.body.join('\n').trim() })) };
}

// A ```flow block -> [{ who, title, text }]: "who | title | what happens", or "title | what happens".
export function parseFlow(code) {
  return String(code || '').split('\n').map((line) => line.trim()).filter(Boolean).map((line) => {
    const cells = line.split('|').map((c) => c.trim());
    if (cells.length >= 3) return { who: cells[0], title: cells[1], text: cells.slice(2).join(' | ') };
    return { who: '', title: cells[0], text: cells[1] || '' };
  });
}

// Who does a step, as a tone for its marker: Athena (accent), a person on the team (ok), anyone else (plain).
export function flowTone(who) {
  const w = String(who || '').trim().toLowerCase();
  if (w === 'athena') return 'athena';
  if (['you', 'a person', 'person', 'reviewer', 'the team'].includes(w)) return 'person';
  return 'other';
}
