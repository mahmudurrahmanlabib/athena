/* Setup → Tools & MCP: the live half of the tool table. Without this file the page still works: Preview and Save send
   the whole table, and the server (web/tool_levels.py) does the counting.
   - [data-tools-bar]: the count and what is not saved yet, as toggles and levels change. data-reviewers has how many
     people approve a call at L0…L5; data-new-default is a previewed default level.
   - [data-tool-filter]: typing a name shows only the tools that match, by the same rules as the server. */
(function () {
  'use strict';
  var bar = document.querySelector('[data-tools-bar]');
  if (!bar) return;
  var section = bar.closest('section');
  var rows = Array.prototype.slice.call(section.querySelectorAll('[data-tool]'));
  var reviewers = bar.getAttribute('data-reviewers').split(',').map(Number);
  var tally = bar.querySelector('[data-tally]'), pending = bar.querySelector('[data-pending]');

  function count() {
    var on = 0, one = 0, two = 0, levels = 0, lost = 0, turnedOn = 0, turnedOff = 0;
    rows.forEach(function (row) {
      var allowed = row.querySelector('input[name="allow"]').checked;
      var picked = row.querySelector('.level-seg input:checked');
      var level = picked ? Number(picked.value) : Number(row.dataset.was), was = Number(row.dataset.was);
      var wasOn = row.hasAttribute('data-was-on');
      if (allowed) { on++; if (level >= 5) two++; else if (reviewers[level]) one++; }
      if (level !== was) levels++;
      if (reviewers[level] < reviewers[was]) lost++;
      if (allowed && !wasOn) turnedOn++;
      if (!allowed && wasOn) turnedOff++;
    });
    tally.textContent = on + ' of ' + rows.length + ' allowed · ' + one + ' need a reviewer · ' + two + ' need two people';
    var said = [];
    if (levels) said.push(levels + (levels === 1 ? ' level' : ' levels') + ' changed');
    if (lost) said.push(lost + (lost === 1 ? ' loses' : ' lose') + ' a reviewer');
    if (turnedOn) said.push(turnedOn + ' turned on');
    if (turnedOff) said.push(turnedOff + ' turned off');
    if (bar.dataset.newDefault) said.push('default L' + bar.dataset.newDefault);
    pending.textContent = said.length ? 'Not saved: ' + said.join(' · ') : '';
  }
  section.addEventListener('change', function (e) { if (e.target.closest('[data-tool]')) count(); });

  var filter = section.querySelector('[data-tool-filter]'), matches = section.querySelector('[data-tool-matches]');
  if (!filter) return;
  var hint = matches.textContent;
  function matcher(text) {
    var parts = text.toLowerCase().split(/[,\s]+/).filter(Boolean);
    if (!parts.length) return null;
    var rules = parts.map(function (p) {
      if (p.indexOf('*') < 0) p = '*' + p + '*';
      return new RegExp('^' + p.split('*').map(function (x) { return x.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'); }).join('.*') + '$');
    });
    return function (name) { return rules.some(function (r) { return r.test(name.toLowerCase()); }); };
  }
  function narrow() {
    var match = matcher(filter.value), n = 0;
    rows.forEach(function (row) {
      var hit = !match || match(row.dataset.tool);
      row.hidden = !hit;
      if (hit) n++;
    });
    matches.textContent = !match ? hint : n ? n + ' of ' + rows.length + ' tools match, and only they show below. ' + hint : 'No tool matches. Use a word from the name, or * for any ending: list_*';
  }
  filter.addEventListener('input', narrow);
  /* Enter previews a change. With none picked, the name is only a filter, and it has already done its work. */
  filter.addEventListener('keydown', function (e) {
    if (e.key === 'Enter' && !section.querySelector('select[name="bulk_to"]').value) e.preventDefault();
  });
  if (filter.value) narrow();  /* the browser kept what was typed */
})();
