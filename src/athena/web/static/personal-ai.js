/* Connect your AI (templates/_ai_cards.html). Every form works without this file.
   - [data-ai-poll="<url>"]: while Sign in with ChatGPT waits, ask every 3 s; reload once it's no longer waiting.
   - form[data-ai-use]: "Use for my chats" saves as soon as a choice is picked (its Save button hides).
   - form[data-confirm]: asks before disconnecting. */
(function () {
  'use strict';
  var poll = document.querySelector('[data-ai-poll]');
  if (poll) {
    var url = poll.getAttribute('data-ai-poll');
    var tries = 0;
    var timer = setInterval(function () {
      if (++tries > 400) { clearInterval(timer); return; }  // 20 minutes: the code has expired by then
      fetch(url, { credentials: 'same-origin', headers: { Accept: 'application/json' } })
        .then(function (r) { return r.ok ? r.json() : null; })
        .then(function (data) {
          if (data && data.state && data.state !== 'waiting') { clearInterval(timer); window.location.reload(); }
        })
        .catch(function () { /* the server restarting: ask again next time */ });
    }, 3000);
  }
  var use = document.querySelector('form[data-ai-use]');
  if (use) {
    var save = use.querySelector('[data-ai-save]');
    if (save) save.hidden = true;
    use.addEventListener('change', function (event) {
      if (event.target && event.target.name === 'use') use.submit();
    });
  }
  document.addEventListener('submit', function (event) {
    var form = event.target;
    var ask = form && form.getAttribute && form.getAttribute('data-confirm');
    if (ask && !window.confirm(ask)) event.preventDefault();
  }, true);
})();
