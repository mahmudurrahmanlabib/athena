// "How Athena works" (#/athena/guide): the in-app guide for everyone, drawn natively so it follows the theme. Its
// text is plain Markdown shipped with the app (static/guide/*.md), rendered with the replies' renderer (markdown.js);
// the rules for splitting it, the parts per role and the flow diagram are in athena-guide-doc.js. Everyone reads the
// overview and the Engineer part; Admins and Leads also read theirs. `?s=<section>` opens the page at a section.
// Athena-specific (this fork).
import { html, useState, useEffect, useMemo, useRef, useStore, cx } from './lib.js';
import { Icon } from './icons.js';
import { parse } from './markdown.js';
import { Title, Failure, Skeleton } from './athena-kit.js';
import { partsFor, splitPart, parseFlow, flowTone } from './athena-guide-doc.js';

const files = new Map(); // file -> Promise<text>, kept for the page's life (the address changes with every update)

function loadFile(file) {
  if (!files.has(file)) {
    const url = new URL(`../guide/${file}`, import.meta.url);
    files.set(file, fetch(url, { credentials: 'same-origin' }).then((r) => {
      if (!r.ok) throw Object.assign(new Error(`${file} answered ${r.status}.`), { status: r.status });
      return r.text();
    }).catch((e) => { files.delete(file); throw e; }));
  }
  return files.get(file);
}

function useGuide(parts) {
  const [state, setState] = useState({ texts: null, error: null });
  const [attempt, setAttempt] = useState(0);
  const key = parts.map((p) => p.file).join(',');
  useEffect(() => {
    let alive = true;
    setState((s) => ({ texts: s.texts?.key === key ? s.texts : null, error: null }));
    Promise.all(parts.map((p) => loadFile(p.file)))
      .then((list) => { if (alive) setState({ texts: { key, list }, error: null }); })
      .catch((e) => { if (alive) setState({ texts: null, error: { status: e.status || 500, message: e.message } }); });
    return () => { alive = false; };
  }, [key, attempt]);
  const doc = useMemo(() => {
    if (!state.texts) return null;
    const taken = new Set();
    return parts.map((p, i) => ({ ...p, ...splitPart(state.texts.list[i], taken) }));
  }, [state.texts]);
  return { doc, error: state.error, reload: () => setAttempt((n) => n + 1) };
}

const sectionEl = (id) => document.getElementById(`guide-${id}`);
const jump = (id, smooth) => sectionEl(id)?.scrollIntoView({ behavior: smooth ? 'smooth' : 'auto', block: 'start' });

const ROLE_WORDS = {
  admin: 'You’re an Admin, so the part for Admins & Leads is included.',
  lead: 'You’re a Lead, so the part for Admins & Leads is included.',
  engineer: 'Written for your role: the basics and the part for Engineers.',
  viewer: 'You’re a Viewer: you can open everything in Athena but change nothing. The Engineer part shows how the work gets done.',
};

export function Guide() {
  const { role, wanted } = useStore((s) => ({ role: s.athenaUser?.role || '', wanted: s.route?.query?.s || '' }));
  const parts = useMemo(() => partsFor(role), [role]);
  const { doc, error, reload } = useGuide(parts);
  const [active, setActive] = useState('');
  const body = useRef(null);
  const held = useRef(0); // after a jump, the section jumped to stays marked while the page scrolls there

  // Open at ?s=<section> once the text is in, and again whenever a link elsewhere asks for another one.
  useEffect(() => { if (doc && wanted) requestAnimationFrame(() => jump(wanted, false)); }, [doc, wanted]);

  // The table of contents marks the section being read: the first one in the top third of the page.
  useEffect(() => {
    if (!doc || typeof IntersectionObserver === 'undefined') return undefined;
    const seen = new Map();
    const watch = new IntersectionObserver((entries) => {
      for (const e of entries) seen.set(e.target.dataset.id, e.isIntersecting);
      const first = doc.flatMap((p) => p.sections).find((s) => seen.get(s.id));
      if (first && Date.now() > held.current) setActive(first.id);
    }, { root: body.current?.closest('.ath-scroll') || null, rootMargin: '0px 0px -65% 0px' });
    body.current?.querySelectorAll('.guide-sec').forEach((el) => watch.observe(el));
    return () => watch.disconnect();
  }, [doc]);

  // A link to another section (the contents, or one in the text) scrolls there and keeps the address in step.
  const onClick = (e) => {
    const a = e.target.closest?.('a[href^="#/athena/guide?s="]');
    if (!a || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey) return;
    const id = decodeURIComponent(a.getAttribute('href').split('?s=')[1] || '');
    if (!sectionEl(id)) return;
    e.preventDefault();
    history.replaceState(null, '', `#/athena/guide?s=${encodeURIComponent(id)}`);
    held.current = Date.now() + 1500;
    setActive(id);
    jump(id, !matchMedia('(prefers-reduced-motion: reduce)').matches);
  };

  return html`<div class="guide-wrap" onClick=${onClick}>
    <${Title} title="How Athena works" lead="How a customer’s message becomes an approved reply, what each role does, and where to find things. Short sections: skip to what you need." />
    ${!doc ? (error ? html`<${Failure} error=${error} what="the guide" onRetry=${reload} />` : html`<${Skeleton} rows=${4} />`) : html`
      <div class="guide">
        <${Contents} doc=${doc} active=${active} />
        <div class="guide-body" ref=${body}>
          ${ROLE_WORDS[role] && html`<p class="guide-for"><${Icon} name="person" size=${15} /><span>${ROLE_WORDS[role]}</span></p>`}
          ${doc.map((part, n) => html`<section key=${part.id} class="guide-part" aria-labelledby=${`guide-part-${part.id}`}>
            <div class="guide-part-head"><span class="cap">Part ${n + 1}</span><h2 id=${`guide-part-${part.id}`}>${part.title}</h2></div>
            ${part.intro && html`<${Markdown} source=${part.intro} />`}
            ${part.sections.map((s) => html`<section key=${s.id} id=${`guide-${s.id}`} data-id=${s.id} class="guide-sec" aria-labelledby=${`guide-h-${s.id}`}>
              <h3 id=${`guide-h-${s.id}`}>${s.title}</h3>
              <${Markdown} source=${s.body} />
            </section>`)}
          </section>`)}
          <p class="guide-foot"><${Icon} name="file-text" size=${14} /><span>This guide ships with the chat app as plain Markdown (static/guide), so it’s quick to correct when Athena changes.</span></p>
        </div>
      </div>`}
  </div>`;
}

function Contents({ doc, active }) {
  return html`<nav class="guide-toc card" aria-label="On this page">
    <span class="cap">On this page</span>
    ${doc.map((part) => html`<div key=${part.id} class="guide-toc-part">
      <span class="guide-toc-n">${part.title}</span>
      <ol>${part.sections.map((s) => html`<li key=${s.id}><a href=${`#/athena/guide?s=${s.id}`} class=${cx(active === s.id && 'on')}
        aria-current=${active === s.id ? 'location' : undefined}>${s.title}</a></li>`)}</ol>
    </div>`)}
  </nav>`;
}

// Markdown through the replies' renderer: everything escaped first, links only http(s) or a place in this app. A
// ```flow block is the diagram.
function Markdown({ source }) {
  const blocks = useMemo(() => parse(source), [source]);
  return html`<div class="prose guide-prose">${blocks.map((b, i) => (b.type === 'code'
    ? (b.lang === 'flow' ? html`<${Flow} key=${i} steps=${parseFlow(b.code)} />` : html`<pre key=${i} class="guide-code"><code>${b.code}</code></pre>`)
    : html`<div key=${i} class="md" dangerouslySetInnerHTML=${{ __html: b.html }}></div>`))}</div>`;
}

function Flow({ steps }) {
  return html`<ol class="guide-flow" aria-label="How work flows, step by step">
    ${steps.map((s, i) => html`<li key=${i} class=${cx('guide-step', `t-${flowTone(s.who)}`)}>
      <span class="guide-step-n" aria-hidden="true">${i + 1}</span>
      <div class="guide-step-b">
        <div class="guide-step-t"><b>${s.title}</b>${s.who && html`<span class="guide-who">${s.who}</span>`}</div>
        ${s.text && html`<p>${s.text}</p>`}
      </div>
    </li>`)}
  </ol>`;
}
