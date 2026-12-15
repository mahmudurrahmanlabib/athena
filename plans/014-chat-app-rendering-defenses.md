# Plan 014: Replies, shared chats and links cannot inject markup or steer the chat app

> **Executor instructions**: Read `plans/EXECUTOR.md` and `webui/AGENTS.md` first. Follow this plan step by step and
> run each verification. If a STOP condition occurs, stop and report. When done, update this plan's row in
> `plans/README.md`.
>
> **Drift check (run first)**: `git diff --stat e867427..HEAD -- webui/agentwebui/static/js/markdown.js webui/agentwebui/static/js/messages.js webui/agentwebui/static/js/main.js webui/agentwebui/static/js/composer.js webui/agentwebui/static/js/athena-embed.js webui/agentwebui/static/js/athena.js webui/agentwebui/static/index.html webui/agentwebui/server.py`

## Status

- **Priority**: P1
- **Effort**: M–L
- **Risk**: MED (the Markdown renderer is rewritten; existing replies must look the same)
- **Depends on**: 003 (both touch `webui/agentwebui/server.py`; this plan only changes `_frame_policy` and `index`)
- **Category**: security
- **Planned at**: commit `e867427`, 2026-11-20

## Why this matters

The chat app renders text it does not control: model replies (which can be steered by text in a customer's ticket
or a crawled web page), another person's shared chat, and Markdown files in the workspace. Its Markdown renderer
builds HTML with a chain of regular-expression replacements, and later replacements run over tags produced by
earlier ones. An image whose alt text contains a bare web address ends up with an `<a ...>` tag written **inside**
the `alt="..."` attribute, which closes the attribute early and lets the rest be read as attributes of the image.
The page has no script policy to contain that. Five smaller issues sit next to it. Script running in the chat
app's origin can approve drafts, write files and read any chat the person can.

## Current state

```js
// webui/agentwebui/static/js/markdown.js:22-45  inline(text)   (abridged)
s = esc(s);
s = s.replace(/!\[([^\]]*)\]\(([^)\s]+)...\)/g, (m, alt, url) => { const u = safeUrl(...); return u ? `<img src="${u}" alt="${alt}" loading="lazy" ...>` : m; });
s = s.replace(/\[([^\]]+)\]\(([^)\s]+)...\)/g, ...);                       // links
s = s.replace(/(^|[\s(])(https?:\/\/[^\s<)]+[^\s<).,;:!?'"])/g, (m, pre, url) => `${pre}<a href="${url}" ...>${url}</a>`);   // runs over the finished <img> too
s = s.replace(/\*\*([^*]+)\*\*|__([^_]+)__/g, ...);  // bold, then italic, strike, math: all over finished tags
```

Confirmed with a harmless input: `![see https://example.com/a b](https://example.com/x.png)` renders an `<img>`
whose `alt` value contains a complete `<a href="...">` tag.

```js
// markdown.js:10-20 safeUrl(): for agent chats a relative path goes through decodeURI(...), which throws URIError
// on a malformed % sequence. parse() runs inside useMemo during render (messages.js:145-146) and there is no error
// boundary anywhere, so one such reply breaks the chat's display for good.
```

Sinks for the HTML: `messages.js:154` (`dangerouslySetInnerHTML` for every reply), `files.js:304` (Markdown preview),
`athena-guide.js:130`. Exports of `markdown.js`: `parse(source, resolve = null)` returning blocks
`{type: 'html', html}` / `{type: 'code', lang, code, info, open}`, `highlight(code, lang)`, `plain(source)`.

Other issues in scope:

- **SVG file cards.** `messages.js:168-171` turns a model-written fenced `file` block named `*.svg` into a
  `FileCard` with `mime = image/svg+xml`; `messages.js:200-206` makes a `blob:` URL from it in the app's origin; the
  image lightbox (`main.js:50-54`) has an **Open** link (`href=${src} target="_blank"`). An SVG opened as its own
  page can run script, and a blob URL keeps the origin of the page that made it.
- **Frame address.** `athena.js:46` takes `framed = route.query?.p` from the URL hash; `athena-embed.js:58` builds
  `frame.src = \`${origin}${path}...\`` by string concatenation with no check that `path` is a path on that origin.
- **`?ask=` auto-send.** `main.js:164-167` puts `#/?ask=...` into `pendingAsk`; `composer.js:66-76` fills the box
  and calls `submit()` automatically. Any link someone clicks makes their browser send attacker-chosen text to
  their agent. The origin-checked `athena:open` message from the console (`athena-embed.js:69-75`) uses the same path.
- **Remote images load automatically**, which lets a reply send data out in an image address.
- **No script policy.** `server.py:197-201` `_frame_policy` sets only `frame-ancestors`. `index.html:16-23` has one
  inline script (the theme, before first paint).

## Scope

**In scope**: the files in the drift check, `webui/agentwebui/static/css/app.css` (the image placeholder style),
`webui/agentwebui/static/js/files.js` (it renders the `Markdown` component from `messages.js`: add the error
boundary around it) and `athena-guide.js` (only its use of `parse`), `webui/tests/js/markdown.test.mjs` (create), `webui/tests/test_app.py` or a new
`webui/tests/test_security_headers.py`, `.github/workflows/ci.yml` (one line to run `node --test`),
`webui/CHANGELOG.md`.

**Out of scope**: the console's templates and its Content-Security-Policy (the console has inline scripts and
handlers that need a separate pass); `vendor/`; any new dependency (no npm, no sanitizer library).

## Steps

### Step 1: Tests first

Create `webui/tests/js/markdown.test.mjs` using only `node:test` and `node:assert`, importing
`../../agentwebui/static/js/markdown.js`. Add a tiny helper that parses the output HTML with a regular expression
into tags and their attribute names. Cases (each asserts the exact set of tags and, for every tag, that its
attributes are within an allowed list: `a: href,target,rel`; `img: src,alt,loading,referrerpolicy,data-zoom,data-src`;
`code: class`):

1. plain paragraph, bold, italic, strike, inline code, links, images, lists, tables, headings, block quotes, fenced
   code: snapshot the current output for 12 ordinary inputs **before** changing the renderer and keep them as
   "looks the same" tests;
2. an image whose alt text contains a bare web address → exactly one `img`, no `a`;
3. a link whose label contains a bare web address, bold markers, or math markers → one `a`, attributes unchanged;
4. a web address containing `**`, `_`, `~~`, `$$` → the `href` is the address, untouched;
5. a relative link with a malformed `%` sequence and a resolver set → no throw, rendered as text;
6. `javascript:`, `data:text/html`, `vbscript:` addresses in links and images → rendered as text;
7. raw HTML in the source → escaped text.

Cases 2–5 fail today. Run: `node --test webui/tests/js/*.test.mjs` → the snapshots pass, the new cases fail.

### Step 2: Tokenize, then render

Rewrite `inline()` so no replacement ever runs over generated markup: scan the escaped text once and split it into
tokens (code span, image, link, bare address, text); render image and link tokens to their final tags; apply
bold/italic/strike/math **only inside text tokens and link labels**; join. Keep `safeUrl` as the single place that
decides which addresses are allowed, and wrap its `decodeURI` in `try/catch` returning `null`. Escape attribute
values where they are written (`esc` already escapes quotes; verify by reading it). Keep the exported API and the
block-level parser unchanged.

**Verify**: `node --test webui/tests/js/*.test.mjs` → all pass; `node --check webui/agentwebui/static/js/markdown.js`.

### Step 3: Remote images wait for a click

In the image token renderer, when the address is `http(s):` and its host is not the page's own, emit
`<img data-src="..." alt="..." data-zoom="1">` plus a small visible placeholder (`<span class="img-hold">Image from
<host> · Show</span>`; style it in `css/app.css` using existing tokens). In `messages.js` `Markdown`'s click
handler, a click on the placeholder sets `src` from `data-src`. Local files, `data:image/...` and same-origin
images load at once as today.

**Verify**: add two cases to the JS tests (remote → `data-src`, no `src`; local → `src`).

### Step 4: One broken reply does not break the chat

Add a small error boundary component in `messages.js` (Preact class component with `componentDidCatch`) around
each `Reply` and around the Markdown preview in `files.js`; its fallback shows the raw text in a `<pre>` with
"This reply couldn't be shown as formatted text." Check the vendored Preact build exports `Component`
(`grep -o "Component" webui/agentwebui/static/vendor/preact-htm.js | head -1`).

### Step 5: SVG and HTML file cards never open as a page

In `FileCard` (`messages.js:198-212`): when the content comes from `text` (a blob) and the type is
`image/svg+xml` or `text/html`, create the blob as `application/octet-stream` for download, show SVG previews only
through `<img>` (never as a link target), and pass `noOpen: true` to the lightbox; in `main.js` `Lightbox`, hide
the **Open** link when `src` starts with `blob:` or `noOpen` is set.

### Step 6: The Athena tab frames only the console

In `athena-embed.js`, before setting `frame.src`: require `typeof path === 'string'`, `path.startsWith('/')`,
not `//`, no backslash; build `const url = new URL(path, origin)` and require `url.origin === origin`; otherwise
render the existing "isn't connected" style state with "That page isn't part of Athena." Remove
`clipboard-read` from the frame's `allow` attribute (keep `clipboard-write`).

### Step 7: A link can fill in a question, not send it

`composer.js:66-76`: for a question that came from the page address, set the text and focus the box, and do **not**
call `submit()`. Keep auto-send only for the origin-checked `athena:open` message: have `athena-embed.js` set
`store.set({ pendingAsk: ask, pendingAskSend: true })` and `main.js` set `pendingAskSend: false`.

### Step 8: A script policy

`server.py` `_frame_policy`: for HTML responses (`response.content_type == "text/html"`), set
`Content-Security-Policy` to: `default-src 'self'; script-src 'self' 'sha256-<hash of the theme script>';
style-src 'self' 'unsafe-inline'; img-src 'self' data: blob: https:; media-src 'self' blob: data:;
connect-src 'self'; frame-src 'self' <console origin if set>; object-src 'none'; base-uri 'none'; form-action 'self'`
plus the existing `frame-ancestors` rule. Compute the hash at startup from the exact inline script text in
`index.html` (read the file, take the single inline `<script>` body, SHA-256, base64) so editing the script cannot
silently break the policy. Check for inline event handlers in `index.html` and the JS (`grep -rn "onerror=\|onclick=\"" webui/agentwebui/static/index.html`)
and move any into modules. `_send_file` keeps its own stricter policy (do not overwrite a policy a handler set).

**Verify**: new server test `test_pages_carry_a_script_policy_that_matches_the_inline_script`; then start the app
locally (`cd webui && AWL_ENV_FILE=<a temp .env with HOST=127.0.0.1 PORT=3915> $WPY -m agentwebui`), open
`http://127.0.0.1:3915/` in a headless browser if one is available, and confirm the console shows no policy
violations on sign-in, home and one chat. If no browser is available, say so in your report.

## Done criteria

- [ ] `node --test webui/tests/js/*.test.mjs` passes (snapshots + all new cases)
- [ ] Chat app suite passes (known failure aside), including the header test
- [ ] `grep -n "clipboard-read" webui/agentwebui/static/js/athena-embed.js` → no match
- [ ] CI runs `node --test webui/tests/js/*.test.mjs` in the `webui` job
- [ ] `plans/README.md` row updated

## STOP conditions

- A snapshot of ordinary Markdown cannot be kept identical after the rewrite: list the differences and stop for a
  decision if any changes meaning (not just whitespace).
- The script policy breaks a feature that needs inline script or `eval` (voice, charts): relax only the directive
  that feature needs, with a comment, and report it.
- The vendored Preact build has no class components.

## Deploy notes

After deploy, open the chat app with the browser console visible once and look for policy violation messages.
The console (Athena's own pages) still has no script policy: that is the next hardening step.

## Maintenance notes

Every new place that renders text from a model, a ticket or a file must go through `parse()` or plain text
nodes; never build HTML from such text directly. New inline tags need a line in the JS tests' allowed-attribute
table.
