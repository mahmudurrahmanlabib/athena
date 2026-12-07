/* Your profile, Working hours, Calendar and Knowledge: small progressive enhancements. Every form works without it.
   - form[data-autosave]: saves on change (fetch, the same POST with Accept: application/json), shows the status pill
     ([data-autosave-status]) and hides the form's Save button. A failed save says why and keeps the button.
   - [data-file-input]: shows the chosen file names in the matching [data-file-name].
   Working hours have their own editor script (hours.js, round 6). */
(function () {
  'use strict';

  var status = document.querySelector('[data-autosave-status]');
  function show(state, text) {
    if (!status) return;
    status.hidden = false;
    status.classList.toggle('saving', state === 'saving');
    status.classList.toggle('failed', state === 'failed');
    var label = status.querySelector('[data-autosave-label]');
    if (label) label.textContent = text;
  }

  document.querySelectorAll('form[data-autosave]').forEach(function (form) {
    form.classList.add('js-autosave');
    if (status) status.hidden = false;
    var timer = null;
    function save() {
      show('saving', 'Saving…');
      fetch(form.action, { method: 'POST', body: new FormData(form), headers: { Accept: 'application/json' }, credentials: 'same-origin' })
        .then(function (r) { return r.json().then(function (body) { return { ok: r.ok, body: body }; }); })
        .then(function (res) {
          if (!res.ok || !res.body.ok) throw new Error((res.body && (res.body.error || res.body.detail)) || 'Not saved');
          show('ok', 'Saved just now');
          form.classList.add('js-autosave');
          var summary = form.querySelector('[data-hours-summary] span');
          if (summary && res.body.summary) summary.textContent = res.body.summary;
        })
        .catch(function (e) {
          show('failed', 'Not saved: ' + e.message);
          form.classList.remove('js-autosave');
        });
    }
    form.addEventListener('change', function () { clearTimeout(timer); timer = setTimeout(save, 250); });
    form.addEventListener('input', function (event) {
      if (event.target.matches('input[type=text], input[type=tel], textarea')) { clearTimeout(timer); timer = setTimeout(save, 900); }
    });
    form.addEventListener('submit', function (event) { event.preventDefault(); clearTimeout(timer); save(); });
  });

  document.querySelectorAll('[data-file-input]').forEach(function (input) {
    input.addEventListener('change', function () {
      var scope = input.closest('form') || document;
      var label = scope.querySelector('[data-file-name]');
      if (!label) return;
      var names = Array.prototype.map.call(input.files || [], function (f) { return f.name; });
      if (names.length) label.textContent = names.length === 1 ? names[0] : names.length + ' files: ' + names.join(', ');
      var upload = scope.querySelector('input[name=avatar_source][value=upload]');
      if (upload && names.length) upload.checked = true;
    });
  });
})();
