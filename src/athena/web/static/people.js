/* Settings → People, Invite people and Teams: small progressive enhancements. Every page works without this file.
   - form[data-autosave]: each change posts the form at once (X-Requested-With: fetch → JSON), then the person and
     the list are redrawn from the server, so what you see is what was saved. Without the script: Save buttons.
   - [data-proj-switch] / [data-proj-box] / [data-inbox-of]: a project and its inboxes tick together.
   - [data-people-search]: filters the list as you type (the form still searches on Enter).
   - Invite: the role picker updates the note and hides projects for roles without inboxes; Enter in the emails box adds.
   - [data-reveal="#id"]: show or hide a temporary password. [data-shared]: "I've shared it" progress.
   - form[data-confirm]: asks before a reset or disabling someone (older pages; People now opens a confirmation page).
   - form[data-quick-role]: a role picker (each row of the list, and the person's Role card). Save shows once the
     picked role differs from the current one; one click saves it.
   - [data-confirm-panel]: brought into view and focused when a confirmation opens. */
(function () {
  'use strict';
  var root = document.documentElement;
  root.classList.add('pp-js');
  /* a page that shows a password once was a POST: reloading it must not post again (a second reset or invite) */
  var replace = document.querySelector('[data-replace-url]');
  if (replace && window.history && history.replaceState) history.replaceState(null, '', replace.getAttribute('data-replace-url'));

  function $(sel, el) { return (el || document).querySelector(sel); }
  function $$(sel, el) { return Array.prototype.slice.call((el || document).querySelectorAll(sel)); }

  /* ---------- a project and its inboxes ---------- */

  function syncProject(scope, pid, on) {
    $$('[data-inbox-of="' + pid + '"]', scope).forEach(function (box) { box.checked = on; });
    var body = $('[data-proj-body="' + pid + '"]', scope);
    if (body) body.hidden = !on;
  }

  function projectFromInboxes(scope, pid) {
    var boxes = $$('[data-inbox-of="' + pid + '"]', scope);
    if (!boxes.length) return;
    var n = boxes.filter(function (b) { return b.checked; }).length;
    var sw = $('[data-proj-switch="' + pid + '"]', scope);
    if (sw && !sw.disabled && n === 0) { sw.checked = false; syncProject(scope, pid, false); }
    var box = $('[data-proj-box="' + pid + '"]', scope);
    if (box) {
      box.checked = n > 0;
      box.indeterminate = n > 0 && n < boxes.length;
      var sub = box.closest('[data-proj]') && $('[data-sub]', box.closest('[data-proj]'));
      if (sub) sub.textContent = n ? n + ' of ' + boxes.length + (boxes.length === 1 ? ' inbox' : ' inboxes') : 'No access';
    }
  }

  /* ---------- saving as you click ---------- */

  var queue = Promise.resolve();

  function savedNote(text, bad) {
    var el = $('[data-saved]');
    if (!el) return;
    el.textContent = text;
    el.classList.toggle('bad', !!bad);
  }

  /* Redraw every [data-redraw id=…] region from the server's copy of the page, keeping open folds and focus. */
  function redraw() {
    var regions = $$('[data-redraw][id]');
    if (!regions.length) return Promise.resolve();
    var person = $('[data-person]');
    var active = document.activeElement;
    var key = null;
    if (active && active.id) key = '#' + active.id;
    else if (active && active.name) key = '[name="' + active.name + '"]' + (/^(checkbox|radio)$/.test(active.type) ? '[value="' + active.value + '"]' : '');
    var open = {};
    regions.forEach(function (r) { open[r.id] = $$('details', r).map(function (d) { return d.open; }); });
    var newpw = person && $('.pp-newpw', person);  /* a password shown once stays on screen until you leave */
    var href = (person && person.getAttribute('data-href')) || location.pathname + location.search;
    return fetch(href, { credentials: 'same-origin' }).then(function (r) { return r.text(); }).then(function (html) {
      var doc = new DOMParser().parseFromString(html, 'text/html');
      regions.forEach(function (r) {
        var fresh = doc.getElementById(r.id);
        if (fresh) r.innerHTML = fresh.innerHTML;
        $$('details', r).forEach(function (d, i) { if (open[r.id][i]) d.open = true; });
      });
      var line = newpw && person && $('[data-pw-line]', person);
      if (line) line.parentNode.insertBefore(newpw, line.nextSibling);
      if (key) { var again = $(key); if (again) again.focus(); }
    });
  }

  function autosave(form) {
    var data = new FormData(form), action = form.action;  /* what was on screen when you clicked */
    queue = queue.then(function () {
      savedNote('Saving…');
      return fetch(action, { method: 'POST', body: data, credentials: 'same-origin',
                                  headers: { 'X-Requested-With': 'fetch' } })
        .then(function (r) { return r.json().catch(function () { return { ok: r.ok, error: 'Something went wrong. Reload and try again.' }; }); })
        .then(function (res) {
          return redraw().then(function () {
            if (res && res.ok) savedNote('Saved');
            else savedNote((res && (res.error || res.detail)) || 'Not saved. Reload and try again.', true);
          });
        })
        .catch(function () { savedNote('Not saved: Athena didn’t answer. Check your connection.', true); });
    });
  }

  document.addEventListener('change', function (event) {
    var t = event.target;
    if (t.matches('[data-proj-switch]')) syncProject(t.closest('form'), t.getAttribute('data-proj-switch'), t.checked);
    if (t.matches('[data-proj-box]')) {
      var card = t.closest('[data-card]') || t.closest('form'), pid = t.getAttribute('data-proj-box');
      syncProject(card, pid, t.checked);
      projectFromInboxes(card, pid);
    }
    if (t.matches('[data-inbox-of]')) projectFromInboxes(t.closest('[data-card]') || t.closest('form'), t.getAttribute('data-inbox-of'));
    if (t.matches('[data-role]')) roleChanged(t);
    if (t.closest('[data-card]')) summarize(t.closest('[data-card]'));
    if (t.matches('[data-shared]')) shared();
    var form = t.closest('form[data-autosave]');
    if (form && t.type !== 'text' && t.type !== 'search' && t.type !== 'email') autosave(form);
  });

  document.addEventListener('submit', function (event) {
    var form = event.target;
    var ask = form.getAttribute('data-confirm');
    if (ask && !window.confirm(ask)) { event.preventDefault(); return; }
    if (form.matches('[data-autosave]')) { event.preventDefault(); autosave(form); }
  });

  /* ---------- role pickers ---------- */

  function quickRole(form) {
    var sel = $('select[name="role"]', form), btn = $('[data-quick-save]', form);
    if (!sel || !btn) return;
    btn.hidden = sel.value === sel.getAttribute('data-current');
    var opt = sel.selectedOptions && sel.selectedOptions[0];
    var line = form.parentNode && $('[data-role-line]', form.parentNode);
    if (line && opt && opt.getAttribute('data-line')) line.textContent = opt.getAttribute('data-line');
  }
  $$('form[data-quick-role]').forEach(quickRole);
  document.addEventListener('change', function (event) {
    var form = event.target.closest && event.target.closest('form[data-quick-role]');
    if (form && event.target.name === 'role') quickRole(form);
  });

  /* ---------- a confirmation that just opened ---------- */

  var panel = $('[data-confirm-panel]');
  if (panel) {
    try { panel.scrollIntoView({ block: 'start' }); } catch (e) { /* older browsers */ }
    panel.focus({ preventScroll: true });
  }

  /* ---------- live search ---------- */

  document.addEventListener('input', function (event) {
    var t = event.target;
    if (t.matches('[data-people-search]')) {
      var q = t.value.trim().toLowerCase(), shown = 0;
      $$('[data-person-row]').forEach(function (row) {
        var hit = !q || (row.getAttribute('data-search') || '').indexOf(q) !== -1;
        row.hidden = !hit;
        if (hit) shown++;
      });
      var none = $('[data-people-none]');
      if (none) none.hidden = shown > 0 || !$$('[data-person-row]').length;
    }
    if (t.matches('[data-emails]')) { t.style.height = 'auto'; t.style.height = Math.min(t.scrollHeight, 160) + 'px'; }
  });

  /* ---------- invite ---------- */

  function roleChanged(select) {
    var card = select.closest('[data-card]');
    var opt = select.options[select.selectedIndex];
    if (!card || !opt) return;
    var note = $('[data-role-note]', card); if (note) note.textContent = opt.getAttribute('data-note') || '';
    var label = $('[data-role-label]', card); if (label) label.textContent = opt.getAttribute('data-label') || opt.textContent;
    var grid = $('[data-grid]', card); if (grid) grid.hidden = opt.getAttribute('data-grid') !== '1';
  }

  function summarize(card) {
    var out = $('[data-summary]', card), select = $('[data-role]', card);
    if (!out || !select) return;
    var opt = select.options[select.selectedIndex], text;
    if (opt && opt.getAttribute('data-grid') !== '1') text = 'Every product';  // Admins, Leads and Viewers
    else {
      var names = [], n = 0;
      $$('[data-proj]', card).forEach(function (p) {
        var box = $('[data-proj-box]', p);
        if (box && box.checked) {
          names.push($('.pp-proj-name', p).textContent);
          n += $$('[data-inbox-of]', p).filter(function (b) { return b.checked; }).length;
        }
      });
      var list = names.length <= 2 ? names.join(' and ') : names.slice(0, -1).join(', ') + ' and ' + names[names.length - 1];
      text = names.length ? list + ' · ' + n + (n === 1 ? ' inbox' : ' inboxes') : 'No products yet';
    }
    out.textContent = text;
    out.classList.toggle('warn-text', text === 'No products yet');
  }

  document.addEventListener('keydown', function (event) {
    var t = event.target;
    if (event.key === 'Enter' && !event.shiftKey && t.matches && t.matches('[data-emails]')) {
      event.preventDefault();
      var add = t.form && $('button[name="action"][value="review"]:not(.pp-default)', t.form);
      if (add) add.click();
    }
  });

  /* ---------- passwords shown once ---------- */

  document.addEventListener('click', function (event) {
    var btn = event.target.closest('[data-reveal]');
    if (!btn) return;
    var box = $(btn.getAttribute('data-reveal'));
    if (!box) return;
    var show = box.hasAttribute('data-masked');
    if (show) box.removeAttribute('data-masked'); else box.setAttribute('data-masked', '');
    btn.setAttribute('aria-pressed', show ? 'true' : 'false');
    var label = btn.getAttribute('aria-label') || '';
    if (label) btn.setAttribute('aria-label', show ? label.replace(/^Show/, 'Hide') : label.replace(/^Hide/, 'Show'));
    var text = $('[data-reveal-label]', btn); if (text) text.textContent = show ? 'Hide' : 'Show';
  });

  function shared() {
    var boxes = $$('[data-shared]');
    var n = boxes.filter(function (b) { return b.checked; }).length;
    boxes.forEach(function (b) { var card = b.closest('[data-share]'); if (card) card.classList.toggle('shared', b.checked); });
    var count = $('[data-shared-count]');
    if (count) count.textContent = n + ' of ' + boxes.length + ' shared';
    var bar = $('[data-shared-bar]');
    if (bar) {
      bar.style.width = (boxes.length ? Math.round(n / boxes.length * 100) : 0) + '%';
      bar.parentNode.setAttribute('aria-valuenow', String(n));
    }
    var hint = $('[data-done-hint]');
    if (hint) {
      if (!hint.getAttribute('data-before')) hint.setAttribute('data-before', hint.textContent);
      var all = boxes.length && n === boxes.length;
      hint.textContent = all ? hint.getAttribute('data-all') : hint.getAttribute('data-before');
      hint.classList.toggle('ok-text', !!all);
      hint.classList.toggle('warn-text', !all);
    }
  }
})();
