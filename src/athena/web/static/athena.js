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

// "Ask Athena" in the top bar: Enter asks Athena in Chat; as you type, matching knowledge shows underneath.
(function () {
  var form = document.querySelector('form[data-ask]');
  if (!form) return;
  var input = form.querySelector('input[name=ask]');
  var pop = form.querySelector('.ask-pop');
  var timer = null, seq = 0, opts = [], hot = 0;
  function esc(s) { return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) { return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]; }); }
  var spark = '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 3l1.9 5.1L19 10l-5.1 1.9L12 17l-1.9-5.1L5 10l5.1-1.9z"/></svg>';
  var book = '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 19.5A2.5 2.5 0 0 1 6.5 17H20V3H6.5A2.5 2.5 0 0 0 4 5.5z"/><path d="M4 19.5A2.5 2.5 0 0 0 6.5 22H20v-5"/></svg>';
  var search = '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="11" cy="11" r="7"/><path d="m21 21-4.3-4.3"/></svg>';
  function close() { pop.hidden = true; input.setAttribute('aria-expanded', 'false'); input.removeAttribute('aria-activedescendant'); }
  function paint() {
    pop.innerHTML = opts.map(function (o, i) {
      return (o.head ? '<div class="ask-eyebrow" role="presentation">' + esc(o.head) + '</div>' : '') +
        '<a class="ask-opt" role="option" id="ask-opt-' + i + '" href="' + esc(o.href) + '" aria-selected="' + (i === hot) + '">' +
        '<span class="ask-ic">' + o.icon + '</span><span class="ask-t"><b>' + esc(o.title) + '</b>' + (o.sub ? '<small>' + esc(o.sub) + '</small>' : '') + '</span>' +
        (i === hot ? '<span class="ask-go">Enter</span>' : '') + '</a>';
    }).join('');
    pop.hidden = !opts.length;
    input.setAttribute('aria-expanded', opts.length ? 'true' : 'false');
    if (opts.length) input.setAttribute('aria-activedescendant', 'ask-opt-' + hot);
  }
  function base(q) {
    return [{ icon: spark, title: 'Ask Athena: “' + q + '”', sub: 'Answers from your knowledge, cases and tools, in Chat', href: '/chat?ask=' + encodeURIComponent(q) }];
  }
  function update() {
    var q = input.value.trim();
    hot = 0;
    if (!q) { opts = []; close(); return; }
    opts = base(q); paint();
    clearTimeout(timer);
    if (q.length < 2) return;
    var mine = ++seq;
    timer = setTimeout(function () {
      fetch('/api/knowledge?q=' + encodeURIComponent(q), { credentials: 'same-origin', headers: { Accept: 'application/json' } })
        .then(function (r) { return r.ok ? r.json() : []; })
        .then(function (rows) {
          if (mine !== seq || input.value.trim() !== q) return;
          var hits = (rows || []).slice(0, 4).map(function (k, i) {
            return { head: i === 0 ? 'From knowledge' : '', icon: book, title: k.title || 'Untitled',
              sub: [k.status === 'verified' ? 'Verified' : (k.status || ''), k.product || ''].filter(Boolean).join(' · '),
              href: '/knowledge?q=' + encodeURIComponent(k.title || q) };
          });
          opts = base(q).concat(hits, [{ icon: search, title: 'Search all knowledge for “' + q + '”', sub: '', href: '/knowledge?q=' + encodeURIComponent(q) }]);
          paint();
        }).catch(function () {});
    }, 160);
  }
  input.addEventListener('input', update);
  input.addEventListener('focus', function () { if (input.value.trim()) update(); });
  input.addEventListener('keydown', function (e) {
    if (pop.hidden) return;
    if (e.key === 'ArrowDown') { e.preventDefault(); hot = (hot + 1) % opts.length; paint(); }
    else if (e.key === 'ArrowUp') { e.preventDefault(); hot = (hot - 1 + opts.length) % opts.length; paint(); }
    else if (e.key === 'Escape') { close(); }
    else if (e.key === 'Enter' && opts[hot]) { e.preventDefault(); location.href = opts[hot].href; }
  });
  document.addEventListener('click', function (e) { if (!form.contains(e.target)) close(); });
  document.addEventListener('keydown', function (e) {
    var t = e.target, typing = t && (t.isContentEditable || /^(input|textarea|select)$/i.test(t.tagName));
    if (e.key === '/' && !typing && !e.metaKey && !e.ctrlKey && !e.altKey) { e.preventDefault(); input.focus(); }
  });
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
  document.addEventListener('submit', function (e) {  // the top bar's old ask form, wherever a page still has one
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
