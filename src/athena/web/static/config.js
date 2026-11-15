/* Settings → Configuration, Setup → Athena's brain and Settings → Background (styles in config.css).
   - form[data-autosubmit]: flipping its switch submits it (the "Overrides athena.yaml" switch).
   - form[data-restart]: posts with fetch, shows "Restarting Athena…", and waits on /healthz until a new process
     answers (a new X-Athena-Boot), then reloads the page. Without JavaScript the form posts and the server's own
     waiting page does the same.
   - [data-bgm]: the monthly budget slider and its number stay in step, in tokens (and dollars at this month's rate).
   - details.secret-edit: opening "Replace" puts the cursor in the new value. */
(function () {
  'use strict';

  document.addEventListener('change', function (event) {
    var form = event.target.closest('form[data-autosubmit]');
    if (form && event.target.matches('input[type=checkbox]')) {
      if (form.requestSubmit) form.requestSubmit(); else form.submit();
    }
  });

  var ICON = '<svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 12a9 9 0 1 1-2.6-6.4L21 8"/><path d="M21 3v5h-5"/></svg>';

  function overlay() {
    var box = document.createElement('div');
    box.className = 'restart-overlay';
    box.innerHTML = '<div class="card restart-card" role="status" aria-live="polite"><span class="tile lg accent spin">' + ICON +
      '</span><h2>Restarting Athena…</h2><p class="lede" data-restart-note>Athena is finishing what she\'s doing, then starting ' +
      'again with the saved settings. This page comes back on its own.</p></div>';
    document.body.appendChild(box);
    return box;
  }

  function waitForNewBoot(boot, box) {
    var started = Date.now();
    function later() {
      if (Date.now() - started > 120000) {
        box.querySelector('[data-restart-note]').textContent = "Athena hasn't come back after two minutes. Check the server's log, then reload this page.";
        return;
      }
      setTimeout(poll, 1000);
    }
    function poll() {
      fetch('/healthz', {cache: 'no-store', credentials: 'same-origin'}).then(function (r) {
        var now = r.headers.get('X-Athena-Boot');
        if (r.ok && now && now !== boot) {
          location.href = location.pathname + '?' + (new URLSearchParams(location.search).get('s') ? 's=' + encodeURIComponent(new URLSearchParams(location.search).get('s')) + '&' : '') + 'restarted=1';
          return;
        }
        later();
      }, later);
    }
    setTimeout(poll, 1500);
  }

  document.addEventListener('submit', function (event) {
    var form = event.target.closest('form[data-restart]');
    if (!form || !window.fetch) return;
    event.preventDefault();
    var button = form.querySelector('button');
    if (button) button.disabled = true;
    var box = overlay();
    fetch(form.action, {method: 'POST', body: new FormData(form), credentials: 'same-origin', headers: {'X-Requested-With': 'fetch'}})
      .then(function (r) { return r.ok ? r.json() : Promise.reject(r); })
      .then(function (data) { waitForNewBoot(data.boot || form.getAttribute('data-boot'), box); })
      .catch(function () { waitForNewBoot(form.getAttribute('data-boot'), box); });
  });

  document.querySelectorAll('[data-bgm]').forEach(function (box) {
    var range = box.querySelector('[data-budget-range]');
    var input = box.querySelector('[data-budget-input]');
    var out = box.querySelector('[data-budget-out]');
    if (!range || !input || !out) return;
    var rate = parseFloat(box.getAttribute('data-rate') || '');
    function show(n) {
      var dollars = rate ? ' · about $' + (n * rate).toLocaleString('en-US', {minimumFractionDigits: 2, maximumFractionDigits: 2}) : '';
      out.textContent = n.toLocaleString('en-US') + ' tokens' + dollars;
      var min = +range.min, max = +range.max;
      range.style.setProperty('--p', ((Math.min(Math.max(n, min), max) - min) / (max - min) * 100).toFixed(1) + '%');
    }
    range.addEventListener('input', function () {
      var n = +range.value;
      input.value = n.toLocaleString('en-US');
      show(n);
    });
    input.addEventListener('input', function () {
      var n = parseInt(input.value.replace(/[^0-9]/g, ''), 10);
      if (isNaN(n)) return;
      if (n > +range.max) range.max = String(n);
      range.value = String(n);
      show(n);
    });
  });

  document.addEventListener('toggle', function (event) {
    var d = event.target;
    if (d.matches && d.matches('details.secret-edit') && d.open) {
      var input = d.querySelector('input');
      if (input) input.focus();
    }
  }, true);
})();
