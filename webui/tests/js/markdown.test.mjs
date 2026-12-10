// The reply renderer (static/js/markdown.js): ordinary Markdown looks the same, and text from a model, a ticket or a
// shared chat can never add a tag or an attribute of its own. Run with `node --test webui/tests/js/`.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { parse } from '../../agentwebui/static/js/markdown.js';

// Every tag the renderer may write, with the attributes each may carry. A new inline tag needs a line here.
const ALLOWED = {
  a: ['href', 'target', 'rel'],
  img: ['src', 'alt', 'loading', 'referrerpolicy', 'data-zoom', 'data-src'],
  code: ['class'],
  button: ['type', 'class'],
  div: ['class'],
  ol: ['start'],
  th: ['style'],
  td: ['style'],
  ...Object.fromEntries(['p', 'br', 'strong', 'em', 'del', 'h2', 'h3', 'h4', 'hr', 'blockquote', 'pre', 'ul', 'li',
    'table', 'thead', 'tbody', 'tr'].map((t) => [t, []])),
};

// Reads rendered HTML strictly: every `<` must open a well-formed tag whose attributes are plain name="value" pairs.
// Anything else (a tag inside an attribute, a stray bracket) fails the test.
function tags(html) {
  const out = [];
  const TAG = /<(\/?)([a-z][a-z0-9]*)((?:\s+[a-z-]+="[^"<>]*")*)\s*>/y;
  for (let i = 0; i < html.length;) {
    const lt = html.indexOf('<', i);
    const text = html.slice(i, lt < 0 ? html.length : lt);
    assert.ok(!text.includes('>'), `stray > in text: ${text}`);
    assert.ok(!/&(?!(amp|lt|gt|quot|#\d+);)/.test(text), `unescaped & in text: ${text}`);
    if (lt < 0) break;
    TAG.lastIndex = lt;
    const m = TAG.exec(html);
    assert.ok(m, `malformed tag at ${lt}: ${html.slice(lt, lt + 80)}`);
    const attrs = Object.fromEntries([...m[3].matchAll(/([a-z-]+)="([^"]*)"/g)].map((a) => [a[1], a[2]]));
    if (!m[1]) {
      assert.ok(m[2] in ALLOWED, `tag not allowed: ${m[2]}`);
      for (const name of Object.keys(attrs)) assert.ok(ALLOWED[m[2]].includes(name), `${m[2]} may not carry ${name}`);
      for (const name of ['href', 'src', 'data-src']) {
        if (name in attrs) assert.match(attrs[name], /^(https?:|mailto:|#\/|\/|data:image\/)/, `${name}="${attrs[name]}"`);
      }
      out.push({ tag: m[2], attrs });
    }
    i = TAG.lastIndex;
  }
  return out;
}

const html = (source, resolve) => parse(source, resolve).filter((b) => b.type === 'html').map((b) => b.html).join('');
const names = (source, resolve) => tags(html(source, resolve)).map((t) => t.tag);
const localResolve = (path) => `/api/chats/c1/local?path=${encodeURIComponent(path)}`;

// 1. Ordinary Markdown: recorded from the renderer before it was rewritten, and must not change.
const SNAPSHOTS = [
  ['Just a plain paragraph of text.\nWith a second line.',
    '<p>Just a plain paragraph of text.<br>With a second line.</p>'],
  ['Some **bold**, __also bold__, *italic*, _also italic_ and ~~struck~~ words.',
    '<p>Some <strong>bold</strong>, <strong>also bold</strong>, <em>italic</em>, <em>also italic</em> and <del>struck</del> words.</p>'],
  ['Run `npm test` or ``a `tick` inside``, then $$x^2$$ and \\(y+1\\).',
    '<p>Run <code>npm test</code> or <code>a `tick` inside</code>, then <code class="math">x^2</code> and <code class="math">y+1</code>.</p>'],
  ['See [the docs](https://example.com/docs?a=1&b=2) and [Inbox](#/athena/inbox) or mail [us](mailto:team@example.com).',
    '<p>See <a href="https://example.com/docs?a=1&amp;b=2" target="_blank" rel="noopener noreferrer">the docs</a> and '
    + '<a href="#/athena/inbox">Inbox</a> or mail <a href="mailto:team@example.com" target="_blank" rel="noopener noreferrer">us</a>.</p>'],
  ['Visit https://example.com/path?q=1. Or (https://example.org/x), done.',
    '<p>Visit <a href="https://example.com/path?q=1" target="_blank" rel="noopener noreferrer">https://example.com/path?q=1</a>. '
    + 'Or (<a href="https://example.org/x" target="_blank" rel="noopener noreferrer">https://example.org/x</a>), done.</p>'],
  // The one planned change: an image from another site now waits for a click (it had src= and no button before).
  ['![A chart](https://example.com/chart.png) and ![tiny](data:image/png;base64,iVBORw0KGgo=)',
    '<p><img data-src="https://example.com/chart.png" alt="A chart" loading="lazy" referrerpolicy="no-referrer" data-zoom="1">'
    + '<button type="button" class="img-hold">Image from example.com · Show</button> and '
    + '<img src="data:image/png;base64,iVBORw0KGgo=" alt="tiny" loading="lazy" referrerpolicy="no-referrer" data-zoom="1"></p>'],
  ['- one\n- two with **bold**\n  - nested\n- [x] done\n- [ ] todo\n\n3. three\n4. four',
    '<ul><li>one</li><li>two with <strong>bold</strong></li><ul><li>nested</li></ul><li>☑ done</li><li>☐ todo</li></ul>'
    + '<ol start="3"><li>three</li><li>four</li></ol>'],
  ['| Name | Count | Share |\n|:-----|------:|:-----:|\n| *a* | 1 | `x` |\n| b | 22 | [l](https://e.com) |',
    '<div class="tablewrap"><table><thead><tr><th>Name</th><th style="text-align:right">Count</th><th style="text-align:center">Share</th>'
    + '</tr></thead><tbody><tr><td><em>a</em></td><td style="text-align:right">1</td><td style="text-align:center"><code>x</code></td></tr>'
    + '<tr><td>b</td><td style="text-align:right">22</td><td style="text-align:center">'
    + '<a href="https://e.com" target="_blank" rel="noopener noreferrer">l</a></td></tr></tbody></table></div>'],
  ['# Title\n## Sub *it*\n#### Deep\n---\nAfter rule.',
    '<h2>Title</h2><h3>Sub <em>it</em></h3><h4>Deep</h4><hr><p>After rule.</p>'],
  ['> quoted **text**\n> more\n>\n> ```js\n> let a = 1;\n> ```',
    '<blockquote><p>quoted <strong>text</strong><br>more</p><pre><code>let a = 1;</code></pre></blockquote>'],
  ['Before\n```python title="x"\nprint("<hi>")\n```\nAfter & <b>raw</b> "quotes"',
    '<p>Before</p><p>After &amp; &lt;b&gt;raw&lt;/b&gt; &quot;quotes&quot;</p>'],
  ['snake_case_name and 2*3*4 and a_b and price * qty',
    '<p>snake_case_name and 2*3*4 and a_b and price * qty</p>'],
];

for (const [i, [source, expected]] of SNAPSHOTS.entries()) {
  test(`ordinary markdown ${i + 1} looks the same`, () => {
    assert.equal(html(source), expected);
    tags(expected);
  });
}

test('a fenced code block comes back as its own block', () => {
  assert.deepEqual(parse('Before\n```python title="x"\nprint("<hi>")\n```\nAfter')[1],
    { type: 'code', lang: 'python', info: 'title="x"', code: 'print("<hi>")', open: false });
});

test('a link around bold text or an image keeps both', () => {
  assert.deepEqual(names('**[Download](https://example.com/f.zip)**'), ['p', 'strong', 'a']);
  assert.deepEqual(names('[![badge](data:image/png;base64,iVBORw0KGgo=)](https://example.com)'), ['p', 'a', 'img']);
});

// 2. An address in an image's alt text stays text inside the attribute.
test('an image whose alt text holds a web address is one image and no link', () => {
  const found = tags(html('![see https://example.com/a b](data:image/png;base64,iVBORw0KGgo=)'));
  assert.deepEqual(found.map((t) => t.tag), ['p', 'img']);
  assert.equal(found[1].attrs.alt, 'see https://example.com/a b');
});

test('an image whose alt text holds bold, math or code markers is one image', () => {
  const found = tags(html('![**a** $$b$$ _c_ `d`](data:image/png;base64,iVBORw0KGgo=)'));
  assert.deepEqual(found.map((t) => t.tag), ['p', 'img']);
});

// 3. A link's label is decorated, never linked again.
test('a link whose label holds a web address, bold or math markers is one link', () => {
  for (const label of ['see https://example.com/a', '**bold** label', '$$x$$ and \\(y\\)']) {
    const found = tags(html(`[${label}](https://example.org/b)`));
    assert.equal(found.filter((t) => t.tag === 'a').length, 1, label);
    const a = found.find((t) => t.tag === 'a');
    assert.deepEqual(a.attrs, { href: 'https://example.org/b', target: '_blank', rel: 'noopener noreferrer' });
  }
});

// 4. Markers inside an address are part of the address.
test('a web address holding emphasis or math markers keeps its exact href', () => {
  for (const url of ['https://example.com/a**b**c', 'https://example.com/a_b_c_d', 'https://example.com/~~x~~y', 'https://example.com/$$1$$2']) {
    for (const source of [`go ${url} now`, `[here](${url})`]) {
      const found = tags(html(source));
      assert.deepEqual(found.map((t) => t.tag), ['p', 'a'], source);
      assert.equal(found[1].attrs.href, url, source);
    }
  }
});

// 5. A malformed escape in a local path is text, not a crash.
test('a relative link with a malformed percent sequence renders as text', () => {
  let out;
  assert.doesNotThrow(() => { out = html('[report](docs/100%.md) and ![x](img/%E0%A4%A.png)', localResolve); });
  assert.deepEqual(tags(out).map((t) => t.tag), ['p']);
  assert.match(out, /\[report\]\(docs\/100%\.md\)/);
});

test('a relative image in an agent chat loads from the chat folder at once', () => {
  const found = tags(html('![chart](out/chart.png)', localResolve));
  assert.deepEqual(found.map((t) => t.tag), ['p', 'img']);
  assert.equal(found[1].attrs.src, '/api/chats/c1/local?path=out%2Fchart.png');
});

// 6. Script addresses never become links or images.
test('javascript, data:text/html and vbscript addresses render as text', () => {
  const bad = ['javascript:alert(1)', 'JaVaScRiPt:alert(1)', 'data:text/html;base64,PHNjcmlwdD4=', 'vbscript:msgbox(1)'];
  for (const resolve of [null, localResolve]) {
    for (const url of bad) {
      for (const source of [`[x](${url})`, `![x](${url})`]) {
        assert.deepEqual(names(source, resolve), ['p'], `${source} ${resolve ? 'agent' : 'model'}`);
      }
    }
  }
});

// 7. Raw HTML is text.
test('raw HTML in the source is escaped text', () => {
  const source = '<img src=x onerror="alert(1)"> <script>alert(1)</script> <a href="javascript:x">y</a>';
  const out = html(source);
  assert.deepEqual(tags(out).map((t) => t.tag), ['p']);
  assert.ok(out.includes('&lt;script&gt;'));
});

test('a quote in a link or image address cannot end the attribute', () => {
  for (const source of ['[x](https://example.com/"onmouseover="alert(1))', '![x](https://example.com/"onerror="alert(1).png)',
    'https://example.com/"onmouseover="alert(1)']) {
    tags(html(source));
  }
});

test('the reply text cannot forge the renderer\'s placeholders', () => {
  const out = html('a \u00000\u0000 b `c`');
  tags(out);
  assert.ok(!out.includes('undefined'));
});

// Remote images wait for a click; local, data: and same-origin images load at once.
test('an image from another site waits for a click', () => {
  const found = tags(html('![x](https://tracker.example.net/p.png?d=secret)'));
  assert.deepEqual(found.map((t) => t.tag), ['p', 'img', 'button']);
  assert.equal(found[1].attrs['data-src'], 'https://tracker.example.net/p.png?d=secret');
  assert.ok(!('src' in found[1].attrs));
  assert.match(html('![x](https://tracker.example.net/p.png)'), /Image from tracker\.example\.net · Show/);
});

test('a local, inline or same-origin image loads at once', () => {
  assert.equal(tags(html('![x](out/a.png)', localResolve))[1].attrs.src, '/api/chats/c1/local?path=out%2Fa.png');
  assert.ok(tags(html('![x](data:image/png;base64,iVBORw0KGgo=)'))[1].attrs.src);
  const before = globalThis.location;
  globalThis.location = { host: 'chat.example.com' };
  try {
    const found = tags(html('![x](https://chat.example.com/brand/logo)'));
    assert.deepEqual(found.map((t) => t.tag), ['p', 'img']);
    assert.equal(found[1].attrs.src, 'https://chat.example.com/brand/logo');
  } finally { globalThis.location = before; }
});
