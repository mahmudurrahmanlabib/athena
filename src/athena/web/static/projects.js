/* Projects pages (projects slice): small enhancements on top of plain forms that work without JavaScript.
   - add a product: logo picker (upload preview, look for a logo on a brand page), more source rows, team chips,
     "start from" lists, the summary line in the footer;
   - learning: refresh the live part of the page while Athena is learning. */
(function () {
  'use strict';

  function $(sel, root) { return (root || document).querySelector(sel); }
  function $$(sel, root) { return Array.prototype.slice.call((root || document).querySelectorAll(sel)); }

  // ----- add a product -------------------------------------------------------------------------------------------
  var form = $('[data-project-form]');
  if (form) {
    var preview = $('[data-logo-preview]', form);
    var letter = $('[data-logo-letter]', form);
    var showLogo = function (src) {
      if (!preview) return;
      if (src) { preview.src = src; preview.hidden = false; if (letter) letter.hidden = true; }
      else { preview.removeAttribute('src'); preview.hidden = true; if (letter) letter.hidden = false; }
    };

    // the letter tile follows the name until there's a logo
    var nameInput = $('[data-name]', form);
    var tile = letter ? $('.brand-tile', letter) : null;
    if (nameInput && tile) nameInput.addEventListener('input', function () {
      tile.textContent = (nameInput.value.trim().charAt(0) || '?').toUpperCase();
    });

    // Upload a logo | Use our brand guidelines
    $$('input[name="logo_mode"]', form).forEach(function (radio) {
      radio.addEventListener('change', function () {
        $$('[data-panel]', form).forEach(function (p) { p.hidden = p.getAttribute('data-panel') !== radio.value; });
        var file = $('[data-logo-file]', form);
        var used = $('[data-logo-url]', form);
        if (radio.value === 'upload') showLogo(file && file.files && file.files[0] ? URL.createObjectURL(file.files[0]) : '');
        else showLogo(used && used.value ? used.getAttribute('data-preview') || '' : '');
      });
    });
    var file = $('[data-logo-file]', form);
    if (file) file.addEventListener('change', function () {
      showLogo(file.files && file.files[0] ? URL.createObjectURL(file.files[0]) : '');
    });

    // Look for a logo on the brand page
    var findBtn = $('[data-find-logo]', form);
    var found = $('[data-found]', form);
    var status = $('[data-find-status]', form);
    var usedInput = $('[data-logo-url]', form);
    var current = null;
    var look = function (skip) {
      var url = ($('[data-brand-url]', form) || {}).value || '';
      if (!url) { status.textContent = 'Paste the brand page address first.'; return; }
      status.textContent = 'Looking…';
      found.hidden = true;
      fetch('/api/projects/logo/find', {
        method: 'POST', credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json', 'Accept': 'application/json' },
        body: JSON.stringify({ url: url, skip: skip || 0 })
      }).then(function (r) {
        return r.json().then(function (data) { return { ok: r.ok, data: data }; });
      }).then(function (res) {
        if (!res.ok) { status.textContent = res.data.detail || 'That page could not be read.'; return; }
        if (!res.data.found) { status.textContent = skip ? 'No other logo on that page. Upload one instead.' : 'No usable logo on that page. Upload one instead.'; return; }
        current = res.data;
        $('[data-found-img]', found).src = current.preview;
        var where = current.page_url.replace(/^https?:\/\//, '');
        $('[data-found-text]', found).textContent = 'Found this logo on ' + where + '. Use it?';
        $('[data-not-this]', found).hidden = !current.more;
        $('[data-use-this]', found).textContent = 'Use this logo';
        found.hidden = false;
        status.textContent = '';
      }).catch(function () { status.textContent = 'That page could not be read.'; });
    };
    if (findBtn) {
      findBtn.addEventListener('click', function () { look(0); });
      $('[data-not-this]', found).addEventListener('click', function () { look(current ? current.index + 1 : 0); });
      $('[data-use-this]', found).addEventListener('click', function () {
        if (!current) return;
        if (usedInput.value === current.image_url) {  // Undo
          usedInput.value = ''; usedInput.removeAttribute('data-preview'); showLogo('');
          this.textContent = 'Use this logo'; status.textContent = '';
          return;
        }
        usedInput.value = current.image_url;
        usedInput.setAttribute('data-preview', current.preview);
        showLogo(current.preview);
        this.textContent = 'Undo';
        status.textContent = 'In use. Athena keeps the page link with the project.';
      });
    }

    // Add a page or feed
    var addBtn = $('[data-add-source]', form);
    if (addBtn) {
      addBtn.hidden = false;
      addBtn.addEventListener('click', function () {
        var rows = $$('[data-extra]', form);
        var last = rows[rows.length - 1];
        var copy = last.cloneNode(true);
        var n = rows.length;
        $$('select, input', copy).forEach(function (el) {
          el.id = el.id.replace(/-\d+$/, '-' + n);
          if (el.tagName === 'INPUT') el.value = '';
        });
        $$('label', copy).forEach(function (l) { l.htmlFor = l.htmlFor.replace(/-\d+$/, '-' + n); });
        last.parentNode.insertBefore(copy, last.nextSibling);
        $('input', copy).focus();
        summary();
      });
    }

    // A team chip ticks its people
    $$('input[data-team]', form).forEach(function (chip) {
      chip.addEventListener('change', function () {
        chip.getAttribute('data-team').split(' ').forEach(function (id) {
          var box = $('input[data-person="' + id + '"]', form);
          if (box) box.checked = chip.checked;
        });
        summary();
      });
    });

    // Start from: show what that project would give
    var from = $('[data-start-from]', form);
    if (from) {
      var sync = function () {
        $$('[data-copy-for]', form).forEach(function (l) { l.hidden = l.getAttribute('data-copy-for') !== from.value; });
        var note = $('[data-scratch-note]', form);
        if (note) note.hidden = !!from.value;
      };
      from.addEventListener('change', sync);
      sync();
    }

    // "5 sources · 1 inbox · 3 people · #channel"
    var out = $('[data-summary]', form);
    var plural = function (n, one, many) { return n + ' ' + (n === 1 ? one : many); };
    var summary = function () {
      if (!out) return;
      var sources = $$('[data-src]', form).filter(function (i) { return i.value.trim(); }).length
        + $$('[data-src-int]', form).filter(function (i) { return i.value.trim(); }).length;
      var files = $('[data-src-files]', form);
      sources += files && files.files ? files.files.length : 0;
      var inboxes = $$('input[name="inboxes"]:checked', form).length;
      var people = $$('input[name="members"]:checked', form).length;
      var channel = ($('[data-channel]', form) || {}).value || '';
      var parts = [plural(sources, 'source', 'sources')];
      if ($('input[name="inboxes"]', form)) parts.push(plural(inboxes, 'inbox', 'inboxes'));
      if ($('input[name="members"]', form)) parts.push(plural(people, 'person', 'people'));
      if (channel.trim()) parts.push(channel.trim().charAt(0) === '#' ? channel.trim() : '#' + channel.trim());
      out.textContent = parts.join(' · ');
    };
    form.addEventListener('input', summary);
    form.addEventListener('change', summary);
    summary();
  }

  // ----- learning: keep the live part fresh ---------------------------------------------------------------------
  var live = $('[data-live-url]');
  if (live) {
    var timer = null;
    var tick = function () {
      if (document.hidden) return;
      fetch(live.getAttribute('data-live-url'), { credentials: 'same-origin', headers: { 'Accept': 'text/html' } })
        .then(function (r) { return r.ok ? r.text() : null; })
        .then(function (html) {
          if (!html) return;
          var doc = new DOMParser().parseFromString(html, 'text/html');
          var next = doc.querySelector('[data-live]');
          if (!next) return;
          live.innerHTML = next.innerHTML;
          if (next.getAttribute('data-running') !== '1') { clearInterval(timer); }
        })
        .catch(function () {});
    };
    if (live.getAttribute('data-running') === '1') timer = setInterval(tick, 4000);
  }
})();
