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
