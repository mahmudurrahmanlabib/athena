/* A person's own setup and their morning (templates/welcome_*.html, morning.html): small enhancements only. Every
   page works without this file.
   - [data-client] buttons pick one client's instructions ([data-client-panel]); without JS every panel shows.
   - [data-mcp-poll="/api/mcp/connections"]: checks every 5 s until the person's Claude has signed in, then says so.
   - form[data-hours-form]: the ± buttons next to time inputs, the live "Your week" summary, the browser's time zone.
   - form[data-autosubmit]: saves as soon as a choice changes (its button stays for keyboards and no-JS).
   - [data-countdown="n"]: counts seconds down to 0. */
(function () {
  'use strict';

  /* ----- Your Claude: one client at a time ----- */
  var clients = document.querySelectorAll('[data-client]');
  function pickClient(id) {
    clients.forEach(function (b) { b.setAttribute('aria-pressed', b.dataset.client === id ? 'true' : 'false'); });
    document.querySelectorAll('[data-client-panel]').forEach(function (p) { p.hidden = p.dataset.clientPanel !== id; });
  }
  if (clients.length) {
    clients.forEach(function (b) { b.addEventListener('click', function () { pickClient(b.dataset.client); }); });
    pickClient(clients[0].dataset.client);
  }

  /* ----- Your Claude: notice the connection ----- */
  var poll = document.querySelector('[data-mcp-poll]');
  if (poll && poll.querySelector('[data-waiting]') && window.fetch) {
    var timer = setInterval(function () {
      fetch(poll.dataset.mcpPoll, { credentials: 'same-origin', headers: { Accept: 'application/json' } })
        .then(function (r) { return r.ok ? r.json() : []; })
        .then(function (rows) {
          if (!rows || !rows.length) return;
          clearInterval(timer);
          var names = rows.map(function (c) { return c.client_name; }).join(', ');
          poll.querySelector('[data-waiting]').hidden = true;
          var box = poll.querySelector('[data-connected]');
          box.querySelector('[data-connected-text]').textContent = names + ' signed in just now.';
          box.hidden = false;
        })
        .catch(function () { /* try again next time */ });
    }, 5000);
  }

  /* ----- Working hours ----- */
  function minutes(v) { var m = /^(\d{1,2}):(\d{2})/.exec(v || ''); return m ? parseInt(m[1], 10) * 60 + parseInt(m[2], 10) : null; }
  function hhmm(n) { n = ((n % 1440) + 1440) % 1440; var h = Math.floor(n / 60), m = n % 60; return (h < 10 ? '0' : '') + h + ':' + (m < 10 ? '0' : '') + m; }
  function span(a, b) { var s = minutes(a), e = minutes(b); if (s === null || e === null || s === e) return 0; var d = e - s; return (d > 0 ? d : d + 1440) / 60; }
  function fmt(h) { var t = (Math.round(h * 10) / 10).toFixed(1); return t.slice(-2) === '.0' ? t.slice(0, -2) : t; }
  var LABEL = { mon: 'Mon', tue: 'Tue', wed: 'Wed', thu: 'Thu', fri: 'Fri', sat: 'Sat', sun: 'Sun' };
  var ORDER = ['mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun'];
  function daysLabel(days) {
    if (days.join() === 'mon,tue,wed,thu,fri') return 'Mon–Fri';
    var idx = days.map(function (d) { return ORDER.indexOf(d); });
    if (days.length >= 3 && idx[idx.length - 1] - idx[0] === days.length - 1) return LABEL[days[0]] + '–' + LABEL[days[days.length - 1]];
    return days.map(function (d) { return LABEL[d]; }).join(', ') || 'None';
  }

  var form = document.querySelector('form[data-hours-form]');
  if (form) {
    form.querySelectorAll('[data-step-for]').forEach(function (b) {
      b.hidden = false;
      b.addEventListener('click', function () {
        var input = document.getElementById(b.dataset.stepFor);
        var now = minutes(input.value);
        if (now === null) now = 540;
        input.value = hhmm(now + parseInt(b.dataset.delta, 10));
        input.dispatchEvent(new Event('input', { bubbles: true }));
      });
    });
    var tz = form.querySelector('[data-tz-detect]');
    if (tz && window.Intl) {
      var mine = Intl.DateTimeFormat().resolvedOptions().timeZone;
      if (mine && tz.querySelector('option[value="' + mine + '"]')) {
        tz.value = mine;
        var note = form.querySelector('[data-tz-note]'); if (note) note.textContent = 'Detected from your browser. Change it if it’s wrong.';
      }
    }
    var set = function (key, text) { form.querySelectorAll('[data-week="' + key + '"]').forEach(function (el) { el.textContent = text; }); };
    var update = function () {
      var get = function (n) { var el = form.querySelector('[name="' + n + '"]'); return el ? el.value : ''; };
      var checked = function (n) { return Array.prototype.map.call(form.querySelectorAll('[name="' + n + '"]:checked'), function (el) { return el.value; }); };
      var days = checked('days'), weekendOn = !!form.querySelector('[name="weekends"]:checked'), wdays = weekendOn ? checked('weekend_days') : [];
      var dayH = span(get('hours.start'), get('hours.end')), weH = span(get('weekend_hours.start'), get('weekend_hours.end'));
      var weekH = dayH * days.length, wkH = weH * wdays.length;
      set('total', fmt(weekH + wkH));
      set('note', wdays.length ? fmt(weekH) + ' h on weekdays + ' + fmt(wkH) + ' h on weekends' : fmt(dayH) + ' h a day, ' + days.length + (days.length === 1 ? ' day' : ' days') + ' a week');
      set('weekday_line', fmt(dayH) + ' h a day · ' + fmt(weekH) + ' h a week');
      set('weekend_line', wdays.length ? fmt(weH) + ' h a day · ' + fmt(wkH) + ' h a weekend' : 'Pick Saturday, Sunday or both');
      set('workdays', days.length ? daysLabel(days) + ' · ' + get('hours.start') + '–' + get('hours.end') : 'None picked');
      set('weekends', wdays.length ? daysLabel(wdays) + ' · ' + get('weekend_hours.start') + '–' + get('weekend_hours.end') : 'Off');
      var lead = form.querySelector('[name="briefing_lead"]:checked');
      var start = minutes(get('hours.start'));
      if (start !== null) set('briefing', hhmm(start - parseInt(lead ? lead.value : '15', 10)));
      set('timezone', get('timezone'));
    };
    form.addEventListener('input', update);
    form.addEventListener('change', update);
    update();
  }

  /* ----- save a choice as soon as it changes ----- */
  document.querySelectorAll('form[data-autosubmit]').forEach(function (f) {
    f.addEventListener('change', function () { if (f.requestSubmit) f.requestSubmit(); else f.submit(); });
  });

  /* ----- countdowns ----- */
  var counters = document.querySelectorAll('[data-countdown]');
  if (counters.length) {
    var tick = setInterval(function () {
      var running = 0;
      counters.forEach(function (el) {
        var n = Math.max(0, parseInt(el.dataset.countdown, 10) - 1);
        el.dataset.countdown = String(n); el.textContent = String(n);
        if (n > 0) running += 1;
      });
      if (!running) clearInterval(tick);
    }, 1000);
  }
})();
