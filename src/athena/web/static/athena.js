/* Athena console: small progressive enhancements. Every page works without this file.
   - [data-copy="text"] or [data-copy-from="#id"]: copy to the clipboard; the button's text (or its [data-label]
     child) becomes its data-copied text ("Copied" by default).
   - .pw .reveal: show or hide the password next to it.
   - form[data-password]: live rules, strength meter and "matches" line for choosing a password.
   - details.menu / details.mobile-menu: close when you click elsewhere or press Escape. */
(function () {
  'use strict';

  function copyText(text) {
    if (navigator.clipboard && window.isSecureContext) return navigator.clipboard.writeText(text);
    var area = document.createElement('textarea');
    area.value = text; area.setAttribute('readonly', ''); area.style.position = 'fixed'; area.style.opacity = '0';
    document.body.appendChild(area); area.select();
    try { document.execCommand('copy'); } catch (e) { /* nothing more to try */ }
    document.body.removeChild(area);
    return Promise.resolve();
  }

  document.addEventListener('click', function (event) {
    var btn = event.target.closest('[data-copy], [data-copy-from]');
    if (btn) {
      var text = btn.getAttribute('data-copy');
      if (text === null) {
        var src = document.querySelector(btn.getAttribute('data-copy-from'));
        text = !src ? '' : /^(INPUT|TEXTAREA)$/.test(src.tagName) ? src.value : src.innerText;
      }
      copyText(text.trim()).then(function () {
        var label = btn.querySelector('[data-label]') || btn;
        label.textContent = btn.getAttribute('data-copied') || 'Copied';
        btn.classList.add('copied');
        /* data-copied-note="#id": an element whose data-after text replaces its own once copied */
        var note = btn.getAttribute('data-copied-note') && document.querySelector(btn.getAttribute('data-copied-note'));
        if (note && note.dataset.after) note.textContent = note.dataset.after;
      });
      return;
    }
    var reveal = event.target.closest('.pw .reveal');
    if (reveal) {
      var wrap = reveal.closest('.pw');
      var shown = !wrap.classList.contains('shown');
      var scope = reveal.closest('[data-password]') || wrap;
      scope.querySelectorAll(scope === wrap ? 'input' : '.pw input').forEach(function (input) { input.type = shown ? 'text' : 'password'; });
      scope.querySelectorAll('.pw').forEach(function (w) { w.classList.toggle('shown', shown); });
      scope.querySelectorAll('.pw .reveal').forEach(function (b) {
        b.setAttribute('aria-pressed', shown ? 'true' : 'false');
        b.setAttribute('aria-label', shown ? 'Hide password' : 'Show password');
      });
      return;
    }
    document.querySelectorAll('details.menu[open], details.mobile-menu[open]').forEach(function (d) {
      if (!d.contains(event.target)) d.removeAttribute('open');
    });
  });

  document.addEventListener('keydown', function (event) {
    if (event.key !== 'Escape') return;
    document.querySelectorAll('details.menu[open], details.mobile-menu[open]').forEach(function (d) {
      d.removeAttribute('open');
      var s = d.querySelector('summary'); if (s) s.focus();
    });
  });

  /* choosing a password: the rules come from the server (data-min, data-mixed, data-digit, data-symbol, data-email) */
  var WORDS = ['amber', 'anchor', 'aster', 'atlas', 'beacon', 'birch', 'bramble', 'canyon', 'cedar', 'cinder', 'cobalt',
    'comet', 'copper', 'coral', 'delta', 'ember', 'falcon', 'fern', 'fjord', 'garnet', 'glacier', 'harbor', 'hazel',
    'heron', 'indigo', 'island', 'juniper', 'kestrel', 'lantern', 'ledger', 'lilac', 'linden', 'maple', 'meadow',
    'mesa', 'meteor', 'nectar', 'nimbus', 'oasis', 'onyx', 'orchard', 'otter', 'pebble', 'pine', 'quartz', 'quiet',
    'raven', 'ridge', 'saffron', 'signal', 'sparrow', 'summit', 'tandem', 'thistle', 'tidal', 'timber', 'velvet',
    'violet', 'walnut', 'willow', 'winter', 'yarrow', 'zenith', 'zephyr'];
  function pick(n) { var a = new Uint32Array(1); crypto.getRandomValues(a); return a[0] % n; }
  function cap(w) { return w.charAt(0).toUpperCase() + w.slice(1); }

  function wire(form) {
    var d = form.dataset;
    var min = parseInt(d.min || '12', 10);
    var email = (d.email || '').toLowerCase();
    var pw = form.querySelector('[data-pw-new]');
    var cf = form.querySelector('[data-pw-confirm]');
    if (!pw) return;
    var meter = form.querySelector('.meter');
    var status = form.querySelector('[data-pw-status]');
    var match = form.querySelector('[data-pw-match]');
    /* the submit button and its note may sit outside the form (a wizard footer, using form="…") */
    var outside = function (sel) { return form.querySelector(sel) || (form.id ? document.querySelector(sel + '[form="' + form.id + '"]') || document.querySelector(sel) : null); };
    var submit = outside('[data-pw-submit]');
    var blocked = outside('[data-pw-blocked]');
    var count = form.querySelector('[data-rule-count]');
    var checks = {
      length: function (v) { return v.length >= min; },
      email: function (v) { var l = v.toLowerCase(); return v.length > 0 && (!email || (l !== email && l !== email.split('@')[0])); },
      mixed: function (v) { return /[a-z]/.test(v) && /[A-Z]/.test(v); },
      digit: function (v) { return /\d/.test(v); },
      symbol: function (v) { return /[^A-Za-z0-9]/.test(v); }
    };
    function update() {
      var v = pw.value, ok = true;
      form.querySelectorAll('[data-rule]').forEach(function (li) {
        var met = (checks[li.dataset.rule] || function () { return true; })(v);
        li.classList.toggle('met', met);
        var mark = li.querySelector('.rule-mark'); if (mark) mark.setAttribute('aria-label', met ? 'Done' : 'Not yet');
        ok = ok && met;
      });
      if (count) count.textContent = v.length + ' character' + (v.length === 1 ? '' : 's');
      var classes = [/[a-z]/, /[A-Z]/, /\d/, /[^A-Za-z0-9]/].filter(function (r) { return r.test(v); }).length;
      var score = !v.length ? 0 : !ok ? 1 : (v.length >= 20 && classes >= 3) ? 4 : ((v.length >= 16 && classes >= 2) || (v.length >= 14 && classes >= 3)) ? 3 : 2;
      if (meter) meter.dataset.score = score;
      if (status) {
        var words = [['No password yet.', 'Use ' + min + ' or more characters. A few random words work well.'],
          [v.length < min ? 'Too short.' : 'Not yet.', v.length < min ? 'Add ' + (min - v.length) + ' more character' + (min - v.length === 1 ? '' : 's') + '.' : 'Meet every rule below.'],
          ['Fair.', 'Another word or two makes it much stronger.'], ['Strong.', 'Hard to guess. A longer passphrase is stronger still.'],
          ['Very strong.', 'Save it in your password manager.']][score];
        status.innerHTML = '';
        var b = document.createElement('b'); b.textContent = words[0];
        b.className = ['', 'bad-text', 'warn-text', 'ok-text', 'ok-text'][score];
        status.appendChild(b); status.appendChild(document.createTextNode(' ' + words[1]));
      }
      var same = cf && cf.value.length > 0 && cf.value === v;
      if (match && cf) {
        match.textContent = !cf.value.length ? 'Type the same password again.' : same ? 'Passwords match.' : 'Doesn’t match yet.';
        match.className = 'field-hint ' + (!cf.value.length ? '' : same ? 'ok-text' : 'warn-text');
      }
      var valid = ok && (!cf || same);
      if (submit) submit.disabled = !valid;
      if (blocked) blocked.hidden = valid;
    }
    pw.addEventListener('input', update);
    if (cf) cf.addEventListener('input', update);
    var suggest = form.querySelector('[data-pw-suggest]');
    if (suggest && window.crypto) {
      suggest.hidden = false;
      suggest.addEventListener('click', function () {
        var parts = [];
        while (parts.join('-').length < Math.max(min, 16)) parts.push(cap(WORDS[pick(WORDS.length)]));
        var value = parts.join('-') + '-' + (10 + pick(90));
        pw.value = value; if (cf) cf.value = value;
        var r = form.querySelector('.pw .reveal');
        if (r && !pw.closest('.pw').classList.contains('shown')) r.click();
        suggest.querySelector('[data-label]').textContent = 'Suggest another';
        update();
      });
    }
    update();
  }
  document.querySelectorAll('form[data-password]').forEach(wire);
})();

/* form[data-autosubmit]: send the form again when one of its choices changes (the Install page's command builder).
   Text fields wait until they lose focus, so typing isn't interrupted. */
document.addEventListener('change', function (event) {
  var form = event.target.closest && event.target.closest('form[data-autosubmit]');
  if (form && event.target.name) form.submit();
});

// Search in the top bar (POST /api/search, so the words stay out of addresses and access logs): as you type, what you
// may open, grouped by type; the last choice asks Athena in Chat instead. ⌘K, Ctrl+K or / puts the cursor in it.
(function () {
  var form = document.querySelector('form[data-search]');
  if (!form) return;
  var input = form.querySelector('input[type=search]');
  var pop = form.querySelector('.ask-pop');
  var note = pop.querySelector('.ask-note');
  var list = pop.querySelector('[role=listbox]');
  var said = form.querySelector('[role=status]');
  var kbd = form.querySelector('.ask-kbd');
  var WAIT = 220;
  var timer = null, request = null, query = '', groups = [], state = 'idle', failure = '', options = [], hot = -1;
  if (/Mac|iPhone|iPad/.test(navigator.platform || '')) kbd.textContent = '⌘K';

  function icon(paths) {
    return '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' + paths + '</svg>';
  }
  var ICONS = {
    'case': icon('<path d="M22 12h-6l-2 3h-4l-2-3H2"/><path d="M5.5 5.1 2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.5-6.9A2 2 0 0 0 16.8 4H7.2a2 2 0 0 0-1.7 1.1z"/>'),
    draft: icon('<path d="M12 20h9"/><path d="M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4z"/>'),
    knowledge: icon('<path d="M4 19.5A2.5 2.5 0 0 1 6.5 17H20V3H6.5A2.5 2.5 0 0 0 4 5.5z"/><path d="M4 19.5A2.5 2.5 0 0 0 6.5 22H20v-5"/>'),
    incident: icon('<path d="M10.3 3.9 1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0z"/><path d="M12 9v4"/><path d="M12 17h.01"/>'),
    issue: icon('<circle cx="12" cy="12" r="9"/><path d="M12 8v4"/><path d="M12 16h.01"/>'),
    ask: icon('<path d="M12 3l1.9 5.1L19 10l-5.1 1.9L12 17l-1.9-5.1L5 10l5.1-1.9z"/>'),
    more: icon('<path d="m6 9 6 6 6-6"/>')
  };
  function esc(s) { return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) { return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]; }); }
  function marked(pieces) {  // the server sends pieces of plain text, never markup
    return (pieces || []).map(function (p) { return p.match ? '<mark>' + esc(p.text) + '</mark>' : esc(p.text); }).join('');
  }
  function words(s) { s = String(s || '').replace(/_/g, ' '); return s.charAt(0).toUpperCase() + s.slice(1); }

  function rows() {
    var out = [];
    groups.forEach(function (g) {
      g.results.forEach(function (r) { out.push({ group: g, result: r, href: r.url }); });
      if (g.more) out.push({ group: g, more: true });
    });
    if (query) out.push({ ask: true, href: '/chat#ask=' + encodeURIComponent(query) });
    return out;
  }
  function row(o, i) {
    var open = ' class="ask-opt' + (o.more ? ' ask-more' : '') + '" role="option" tabindex="-1" id="ask-opt-' + i + '" data-i="' + i + '" aria-selected="' + (i === hot) + '"';
    if (o.more) return '<div' + open + '><span class="ask-ic">' + ICONS.more + '</span><span class="ask-t">' + (o.group.loading ? 'Loading…' : 'Show more ' + esc(o.group.label.toLowerCase())) + '</span></div>';
    if (o.ask) {
      return '<a' + open + ' href="' + esc(o.href) + '"><span class="ask-ic">' + ICONS.ask + '</span><span class="ask-t"><b>Ask Athena: “' + esc(query) + '”</b>' +
        '<small>Answers from your knowledge, cases and tools, in Chat</small></span></a>';
    }
    var r = o.result, body = marked(r.snippet);
    var tags = [r.related ? 'Close match' : '', words(r.status), r.product].filter(Boolean);
    return '<a' + open + ' href="' + esc(o.href) + '"><span class="ask-ic">' + (ICONS[r.type] || '') + '</span><span class="ask-t"><b>' + marked(r.title) + '</b>' +
      (body ? '<small>' + (r['in'] ? '<i>' + esc(r['in']) + ':</i> ' : '') + body + '</small>' : '') +
      (r.who && r['in'] !== 'Customer' ? '<small class="ask-who">' + esc(r.who) + '</small>' : '') + '</span>' +
      '<span class="ask-tags">' + tags.map(function (t) { return '<span>' + esc(t) + '</span>'; }).join('') + '</span></a>';
  }
  function section(id, label, inner) {
    return '<div role="group" aria-labelledby="ask-h-' + id + '"><div class="ask-eyebrow" id="ask-h-' + id + '" role="presentation">' + esc(label) + '</div>' + inner + '</div>';
  }
  function message() {
    if (state === 'busy') return groups.length ? '' : 'Searching…';
    if (state === 'short') return 'Type one more letter to search.';
    if (state === 'failed') return esc(failure) + ' <button type="button" class="linkish" data-again>Try again</button>';
    if (state === 'out') return 'You’re signed out. <a href="/login">Sign in again</a>';
    if (state === 'done' && !groups.length) return '<b>No results for “' + esc(query) + '”.</b> Try fewer words, the start of a word, or a case number. Search covers what you can open.';
    return '';
  }
  function paint() {
    var i = 0, html = '';
    options = rows();
    if (hot >= options.length) hot = options.length - 1;
    groups.forEach(function (g) {
      var inner = '';
      while (i < options.length && options[i].group === g) { inner += row(options[i], i); i++; }
      html += section(g.type, g.label, inner);
    });
    if (i < options.length) html += section('ask', 'Ask', row(options[i], i));
    list.innerHTML = html;
    list.setAttribute('aria-busy', String(state === 'busy'));
    note.innerHTML = message();
    note.hidden = !note.innerHTML;
    open(!!query);
    select(hot);
  }
  function open(yes) {
    pop.hidden = !yes;
    input.setAttribute('aria-expanded', String(yes));
    if (!yes) { input.removeAttribute('aria-activedescendant'); return; }
    var view = window.visualViewport ? window.visualViewport.height : window.innerHeight;  // less than the window with a phone's keyboard up
    pop.style.maxHeight = Math.max(120, Math.min(640, view - form.getBoundingClientRect().bottom - 20)) + 'px';
  }
  function select(i, scroll) {
    hot = i;
    list.querySelectorAll('[role=option]').forEach(function (el, n) {
      el.setAttribute('aria-selected', String(n === hot));
      if (n === hot && scroll) el.scrollIntoView({ block: 'nearest' });
    });
    if (hot >= 0) input.setAttribute('aria-activedescendant', 'ask-opt-' + hot); else input.removeAttribute('aria-activedescendant');
  }
  function stale(o) { return state === 'busy' && !!o && !o.ask; }  // found for the earlier words
  function step(by) {  // the next row that can be chosen
    var n = options.length, i = hot < 0 && by < 0 ? 0 : hot;
    for (var tries = 0; tries < n; tries++) {
      i = (i + by + n) % n;
      if (!stale(options[i])) { select(i, true); return; }
    }
  }
  function say(text) { said.textContent = text; }

  function post(body, signal) {
    return fetch('/api/search', { method: 'POST', credentials: 'same-origin', signal: signal,
      headers: { 'Content-Type': 'application/json', Accept: 'application/json', 'X-Requested-With': 'fetch' }, body: JSON.stringify(body) })
      .then(function (r) {
        if (r.ok) return r.json();
        var e = new Error('refused'); e.status = r.status; throw e;
      });
  }
  function failed(e) {
    if (e.status === 401) { state = 'out'; return; }
    state = 'failed';
    failure = e.status ? 'Search didn’t work just now.' : 'Couldn’t reach Athena. Check your connection.';
  }
  function search() {
    clearTimeout(timer);
    if (request) request.abort();
    var mine = request = new AbortController();
    var asked = query;
    post({ q: asked }, mine.signal).then(function (found) {
      if (mine !== request) return;
      groups = found.groups || [];
      state = found.short ? 'short' : 'done';
      var asking = hot >= 0 && options[hot] && options[hot].ask, now = rows();  // picked while waiting: it stays picked
      hot = asking ? now.length - 1 : now.length ? 0 : -1;
      var n = groups.reduce(function (t, g) { return t + g.results.length; }, 0);
      say(state === 'short' ? '' : n ? n + (n === 1 ? ' result shown' : ' results shown') : 'No results');
      paint();
    }).catch(function (e) {
      if (mine !== request || e.name === 'AbortError') return;
      groups = []; hot = -1;
      failed(e); say('Search didn’t work'); paint();
    });
  }
  function typed() {
    var q = input.value.trim().slice(0, 200);
    if (q === query && state !== 'failed') { open(!!q); return; }
    clearTimeout(timer);
    if (request) request.abort();
    request = null; query = q;
    if (!q) { groups = []; state = 'idle'; hot = -1; say(''); paint(); return; }
    // The last results stay, dimmed, until the new ones are here; stale() keeps them from being chosen meanwhile.
    state = 'busy'; hot = -1; paint();
    timer = setTimeout(search, WAIT);
  }
  function more(g) {
    if (g.loading) return;
    var asked = request;
    g.loading = true; paint();
    post({ q: query, type: g.type, offset: g.seen || g.results.length }).then(function (found) {
      if (asked !== request) return;
      var next = (found.groups || [])[0] || { results: [], more: false };
      g.seen = (g.seen || g.results.length) + next.results.length;
      var have = g.results.map(function (r) { return r.id; });
      g.results = g.results.concat(next.results.filter(function (r) { return have.indexOf(r.id) < 0; }));
      g.more = next.more; g.loading = false; state = 'done';  // an earlier try may have failed
      paint(); select(hot, true);
      say(next.results.length + ' more');
    }).catch(function (e) {
      if (asked !== request) return;
      g.loading = false; failed(e); paint();
    });
  }
  function choose(i) {
    var o = options[i];
    if (!o || stale(o)) return;
    if (o.more) { more(o.group); return; }
    var here = location.pathname + location.search === o.href.split('#')[0];
    if (o.ask) { input.value = ''; typed(); }  // also ends a search still under way
    open(false);
    location.href = o.href;
    if (here && !o.ask) location.reload();
  }

  input.addEventListener('input', typed);
  input.addEventListener('focus', function () { if (input.value.trim()) typed(); });
  input.addEventListener('keydown', function (e) {
    if (e.isComposing) return;
    var shown = !pop.hidden, n = options.length;
    if (e.key === 'ArrowDown' && !shown) { typed(); e.preventDefault(); }
    else if (e.key === 'ArrowDown' && n) { e.preventDefault(); step(1); }
    else if (e.key === 'ArrowUp' && shown && n) { e.preventDefault(); step(-1); }
    else if (e.key === 'Escape' && shown) { e.preventDefault(); open(false); }
    else if (e.key === 'Tab') open(false);
    else if (e.key === 'Enter') {
      e.preventDefault();
      if (shown && hot >= 0 && !stale(options[hot])) {
        if ((e.metaKey || e.ctrlKey) && options[hot].href) window.open(options[hot].href, '_blank', 'noopener');
        else choose(hot);
      }
    }
  });
  form.addEventListener('submit', function (e) { e.preventDefault(); });
  pop.addEventListener('mousedown', function (e) { if (state === 'busy' || !e.target.closest('a')) e.preventDefault(); });  // the cursor stays in the box
  pop.addEventListener('mousemove', function (e) {
    var el = e.target.closest('[role=option]');
    var i = el ? Number(el.getAttribute('data-i')) : hot;
    if (i !== hot && !stale(options[i])) select(i);
  });
  pop.addEventListener('click', function (e) {
    if (e.target.closest('[data-again]')) { state = 'busy'; paint(); search(); return; }
    var el = e.target.closest('[role=option]');
    if (el && stale(options[Number(el.getAttribute('data-i'))])) { e.preventDefault(); return; }
    if (!el || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey) return;
    e.preventDefault(); choose(Number(el.getAttribute('data-i')));
  });
  document.addEventListener('click', function (e) { if (!form.contains(e.target) && document.contains(e.target)) open(false); });
  // A phone's keyboard comes up after the box is focused.
  if (window.visualViewport) window.visualViewport.addEventListener('resize', function () { if (!pop.hidden) open(true); });
  window.addEventListener('athena:search', function () { input.focus(); input.select(); });
})();

// ⌘K, Ctrl+K and /: search. A page inside the chat app has no box of its own; there the chat app's search opens.
(function () {
  document.addEventListener('keydown', function (e) {
    var t = e.target, typing = t && (t.isContentEditable || /^(input|textarea|select)$/i.test(t.tagName));
    var k = (e.metaKey || e.ctrlKey) && !e.altKey && !e.shiftKey && String(e.key).toLowerCase() === 'k';
    var slash = e.key === '/' && !typing && !e.metaKey && !e.ctrlKey && !e.altKey;
    if (!k && !slash) return;
    var origin = document.body.classList.contains('embed') && window.parent !== window ? document.body.getAttribute('data-chat-origin') : '';
    if (origin) {
      if (!k) return;
      e.preventDefault();
      try { window.parent.postMessage({ type: 'athena:search' }, origin); } catch (err) {}
      return;
    }
    if (!document.querySelector('form[data-search]')) return;
    e.preventDefault();
    window.dispatchEvent(new Event('athena:search'));
  });
})();

// Chat: a question from the search box comes in the address's # part, which browsers never send to a server.
(function () {
  if (!document.body.classList.contains('chat-page')) return;
  function take() {
    if (location.hash.indexOf('#ask=') !== 0) return;
    var ask = '';
    try { ask = decodeURIComponent(location.hash.slice(5)).trim().slice(0, 2000); } catch (e) {}
    history.replaceState(null, '', location.pathname);
    if (!ask) return;
    var frame = document.querySelector('.chat-embed iframe'), waiting = document.querySelector('[data-ask-waiting]');
    if (frame) {
      var fresh = frame.cloneNode(false);  // a new frame: a changed # alone wouldn't load the chat app again
      fresh.src = frame.src.split('#')[0] + '#/?ask=' + encodeURIComponent(ask);
      frame.replaceWith(fresh);
    } else if (waiting) {
      waiting.querySelector('[data-ask-text]').textContent = ask;
      waiting.hidden = false;
    }
  }
  take();
  window.addEventListener('hashchange', take);
})();

// Inside the chat app (web/embed.py): links to Chat, Inbox, Approvals and Knowledge open the chat app's own views; this
// page tells the chat app where it is, so the address bar and back button follow it.
(function () {
  var body = document.body;
  var parentOrigin = body && body.classList.contains('embed') ? body.getAttribute('data-chat-origin') : '';
  if (!parentOrigin || window.parent === window) return;
  function send(msg) { try { window.parent.postMessage(msg, parentOrigin); } catch (e) {} }
  function native(url) {
    var p = url.pathname, q = url.searchParams;
    if (p === '/' || p === '/morning' || p === '/notifications') return '#/';
    if (p === '/chat') return q.get('ask') ? '#/?ask=' + encodeURIComponent(q.get('ask')) : '#/';
    if (p === '/inbox') return '#/athena/inbox' + (q.get('kind') ? '?kind=' + encodeURIComponent(q.get('kind')) : '');
    if (p.indexOf('/cases/') === 0) return '#/athena/inbox/' + encodeURIComponent(p.split('/')[2]);
    if (p === '/approvals' || p.indexOf('/drafts/') === 0) return '#/athena/approvals';
    if (p === '/knowledge' && !q.toString()) return '#/athena/knowledge';
    if (p === '/incidents') return '#/athena/incidents';
    if (p.indexOf('/incidents/') === 0) return '#/athena/incidents/' + encodeURIComponent(p.split('/')[2]);
    if (p === '/guide') return '#/athena/guide' + (q.get('s') ? '?s=' + encodeURIComponent(q.get('s')) : '');
    return '';
  }
  document.addEventListener('click', function (e) {
    var a = e.target.closest && e.target.closest('a[href]');
    if (!a || e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || a.target === '_blank') return;
    var url = new URL(a.getAttribute('href'), location.href);
    if (url.origin !== location.origin) { a.target = '_blank'; a.rel = 'noopener'; return; }
    var hash = native(url);
    if (hash) { e.preventDefault(); send({ type: 'athena:open', hash: hash }); }
  });
  document.addEventListener('submit', function (e) {  // a page's own form that asks Athena
    var f = e.target;
    if (f.getAttribute && f.getAttribute('action') === '/chat') {
      e.preventDefault();
      var ask = (new FormData(f).get('ask') || '').toString().trim();
      send({ type: 'athena:open', hash: ask ? '#/?ask=' + encodeURIComponent(ask) : '#/' });
    }
  });
  // The chat app's theme, when it changes while this page is open: {type: 'athena:theme', theme: 'light' | 'dark'}.
  // Kept in a cookie too, so the next page in the frame is drawn in it from the start (web/embed.py).
  window.addEventListener('message', function (e) {
    var m = e.data;
    if (e.origin !== parentOrigin || e.source !== window.parent || !m || m.type !== 'athena:theme') return;
    var theme = m.theme === 'light' ? 'light' : 'dark';
    var root = document.documentElement;
    if (theme === 'light') root.setAttribute('data-theme', 'light'); else root.removeAttribute('data-theme');
    var meta = document.querySelector('meta[name="color-scheme"]');
    if (meta) meta.setAttribute('content', theme);
    var bar = document.querySelector('meta[name="theme-color"]');
    if (bar) bar.setAttribute('content', theme === 'light' ? '#FFFFFF' : '#0A0910');
    try { document.cookie = 'athena_theme=' + theme + '; path=/; max-age=31536000; samesite=lax'; } catch (err) {}
  });
  send({ type: 'athena:page', path: location.pathname + location.search, title: document.title.split(' · ')[0] });
})();

/* button[data-voice-preview="#select"]: play (or stop) ElevenLabs' sample of the voice chosen in that select, from its
   option's data-preview address (Settings → Connections → Voice, "Voice for chat"). */
(function () {
  var playing = null, button = null;
  function stop() {
    if (playing) { playing.pause(); playing = null; }
    if (button) { var l = button.querySelector('[data-label]'); if (l) l.textContent = button.getAttribute('data-play-label') || 'Play sample'; button = null; }
  }
  document.addEventListener('click', function (e) {
    var btn = e.target.closest && e.target.closest('[data-voice-preview]');
    if (!btn) return;
    var again = btn === button;
    stop();
    if (again) return;
    var select = document.querySelector(btn.getAttribute('data-voice-preview'));
    var option = select && select.options[select.selectedIndex];
    var url = option && option.getAttribute('data-preview');
    var label = btn.querySelector('[data-label]');
    if (!url) { if (label) label.textContent = 'No sample for this voice'; return; }
    if (label) { btn.setAttribute('data-play-label', label.textContent === 'No sample for this voice' ? 'Play sample' : label.textContent); label.textContent = btn.getAttribute('data-stop-label') || 'Stop'; }
    button = btn;
    playing = new Audio(url);
    playing.addEventListener('ended', stop);
    playing.play().catch(stop);
  });
  document.addEventListener('change', function (e) { if (e.target.matches && e.target.matches('select') && button) stop(); });
})();
