/* A person's own setup and their morning (templates/welcome_*.html, morning.html): small enhancements only. Every
   page works without this file.
   - [data-client] buttons pick one client's instructions ([data-client-panel]); without JS every panel shows.
   - [data-mcp-poll="/api/mcp/connections"]: checks every 5 s until the person's Claude has signed in, then says so.
   - Working hours have their own file (hours.js, round 6).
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
