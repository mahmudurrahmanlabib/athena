/* Working hours editor (round 6, templates/_hours_fields.html, web/hours.py). The page works without this file; it adds:
   - the day pills show and hide each day's row; "+" adds a time range (up to 3), "×" removes one (on a day's only
     range it turns the day off), "Copy to all days" copies the first day's ranges and place to every day picked;
   - "Somewhere else…" opens a box for the place in the person's words;
   - the summary line ("37.5 h a week · Tue–Sat") and "Your week" stay up to date, with the briefing time;
   - the same checks as the server, in words (no days, a range without a start or end, overlapping ranges, a night shift
     running into the next morning), shown before saving;
   - the browser's time zone on the first visit. */
(function () {
  'use strict';
  var card = document.querySelector('[data-hours-editor]');
  if (!card) return;
  var form = card.closest('form');
  var MAX = parseInt(card.getAttribute('data-max') || '3', 10);
  var ORDER = ['mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun'];
  var SHORT = { mon: 'Mon', tue: 'Tue', wed: 'Wed', thu: 'Thu', fri: 'Fri', sat: 'Sat', sun: 'Sun' };
  var PLACES = { office: 'Office', home: 'Home' };
  var enabled = card.querySelector('#hr-enabled');
  var problemBox = card.querySelector('[data-hours-problem]');
  var problemText = card.querySelector('[data-hours-problem-text]');
  var serverProblem = problemBox && !problemBox.hidden;

  function minutes(v) { var m = /^(\d{1,2}):(\d{2})/.exec(v || ''); return m ? parseInt(m[1], 10) * 60 + parseInt(m[2], 10) : null; }
  function hhmm(n) { n = ((n % 1440) + 1440) % 1440; var h = Math.floor(n / 60), m = n % 60; return (h < 10 ? '0' : '') + h + ':' + (m < 10 ? '0' : '') + m; }
  function span(a, b) { var s = minutes(a), e = minutes(b); if (s === null || e === null || s === e) return 0; return ((e > s ? e - s : e - s + 1440)) / 60; }
  function fmt(h) { var t = (Math.round(h * 10) / 10).toFixed(1); return t.slice(-2) === '.0' ? t.slice(0, -2) : t; }
  function each(list, fn) { Array.prototype.forEach.call(list, fn); }
  function name(day) { return rowOf(day).getAttribute('data-name'); }
  function rowOf(day) { return card.querySelector('.hr-row[data-day="' + day + '"]'); }
  function pillOf(day) { return card.querySelector('[data-day-pill][value="' + day + '"]'); }
  function onDays() { return ORDER.filter(function (d) { return pillOf(d).checked; }); }

  function daysLabel(days) {
    var on = ORDER.map(function (d, i) { return days.indexOf(d) >= 0 ? i : -1; }).filter(function (i) { return i >= 0; });
    if (!on.length) return 'None';
    if (on.length === 7) return 'Every day';
    var starts = on.filter(function (i) { return on.indexOf((i + 6) % 7) < 0; });
    if (on.length >= 3 && starts.length === 1) return SHORT[ORDER[starts[0]]] + '–' + SHORT[ORDER[(starts[0] + on.length - 1) % 7]];
    return on.map(function (i) { return SHORT[ORDER[i]]; }).join(', ');
  }

  function ranges(day) {
    var out = [];
    each(rowOf(day).querySelectorAll('[data-range]'), function (r) {
      var inputs = r.querySelectorAll('input[type=time]');
      out.push({ el: r, start: inputs[0], end: inputs[1] });
    });
    return out;
  }
  function place(day) {
    var row = rowOf(day), sel = row.querySelector('[data-location]');
    if (sel.value === 'other') return row.querySelector('[data-location-other]').value.trim();
    return PLACES[sel.value] || '';
  }
  function rangesText(list) {
    var parts = list.map(function (r) { return r.start.value + '–' + r.end.value + (r.end.value < r.start.value ? ' overnight' : ''); });
    return parts.length < 3 ? parts.join(' and ') : parts.slice(0, -1).join(', ') + ' and ' + parts[parts.length - 1];
  }

  /* ----- checks, the same as profile.clean_schedule ----- */
  function problems() {
    var out = [], bad = [];
    if (!enabled.checked) return { text: [], bad: bad };
    var days = onDays();
    if (!days.length) out.push('Pick at least one day you work, or turn working hours off.');
    var spans = [];
    days.forEach(function (d) {
      ranges(d).forEach(function (r) {
        var s = minutes(r.start.value), e = minutes(r.end.value);
        if (s === null || e === null) { out.push(name(d) + ' needs a start and an end for each time range.'); bad.push(s === null ? r.start : r.end); return; }
        if (s === e) { out.push(name(d) + ': a time range can’t start and end at the same time (' + r.start.value + ').'); bad.push(r.end); return; }
        var base = ORDER.indexOf(d) * 1440;
        spans.push({ a: base + s, b: base + (e > s ? e : e + 1440), day: d, r: r, text: r.start.value + '–' + r.end.value });
      });
    });
    var week = 7 * 1440;
    for (var i = 0; i < spans.length; i++) {
      for (var j = i + 1; j < spans.length; j++) {
        var x = spans[i], y = spans[j];
        [-week, 0, week].forEach(function (shift) {
          if (!(x.a < y.b + shift && y.a + shift < x.b)) return;
          if (x.day === y.day) out.push(name(x.day) + '’s ' + x.text + ' and ' + y.text + ' overlap: change one, or join them into one range.');
          else {
            var first = x.a < y.a + shift ? x : y, second = first === x ? y : x;
            out.push(name(first.day) + '’s ' + first.text + ' runs into ' + name(second.day) + '’s ' + second.text + ': end the night earlier or start the next day later.');
          }
          bad.push(x.r.end, y.r.start);
        });
      }
    }
    return { text: out.filter(function (t, k) { return out.indexOf(t) === k; }), bad: bad };
  }

  function showProblems(found) {
    each(card.querySelectorAll('input[aria-invalid]'), function (el) { el.removeAttribute('aria-invalid'); });
    found.bad.forEach(function (el) { el.setAttribute('aria-invalid', 'true'); el.closest('.hr-row').classList.add('is-bad'); });
    each(card.querySelectorAll('.hr-row.is-bad'), function (row) { if (!row.querySelector('[aria-invalid]')) row.classList.remove('is-bad'); });
    if (!problemBox) return;
    if (found.text.length) {
      problemText.textContent = found.text.slice(0, 3).join(' ');
      problemBox.hidden = false;
    } else if (!serverProblem) {
      problemBox.hidden = true;
    }
  }

  /* ----- the summary, "Your week" and the briefing ----- */
  function set(key, text) { each(form.querySelectorAll('[data-week="' + key + '"]'), function (el) { el.textContent = text; }); }

  function update() {
    card.classList.toggle('is-off', !enabled.checked);
    var days = onDays();
    ORDER.forEach(function (d) {
      var row = rowOf(d), list = ranges(d), add = row.querySelector('[data-add-range]');
      row.classList.toggle('on', days.indexOf(d) >= 0);
      add.hidden = false;
      add.disabled = list.length >= MAX;
      add.title = list.length >= MAX ? MAX + ' time ranges is the most for a day' : 'Add a time range';
      list.forEach(function (r) {
        var b = r.el.querySelector('[data-remove-range]');
        b.hidden = false;
        b.setAttribute('aria-label', list.length > 1 ? 'Remove ' + r.start.value + '–' + r.end.value + ' on ' + name(d)
          : 'Remove ' + name(d) + '’s hours (' + name(d) + ' becomes a day off)');
      });
      row.querySelector('[data-copy-all]').hidden = !(d === days[0] && days.length > 1);
      var other = row.querySelector('[data-location-other]');
      other.hidden = row.querySelector('[data-location]').value !== 'other';
    });

    var total = 0, split = 0, perDay = {};
    days.forEach(function (d) {
      var list = ranges(d), h = 0;
      list.forEach(function (r) { h += span(r.start.value, r.end.value); });
      if (list.length > 1) split += 1;
      perDay[fmt(h)] = true;
      total += h;
    });
    var on = enabled.checked;
    set('total', on ? fmt(total) : '0');
    var line = !on ? 'Working hours off' : days.length ? fmt(total) + ' h a week · ' + daysLabel(days) : 'No working days';
    each(card.querySelectorAll('[data-hours-summary]'), function (el) { el.textContent = line; });
    var note = !on ? 'Working hours are off: Athena keeps no shift for you.' : !days.length ? 'Pick the days you work.'
      : days.length + (days.length === 1 ? ' day' : ' days') + ' a week' + (split ? ', ' + split + ' with a split shift'
        : Object.keys(perDay).length === 1 ? ' · ' + Object.keys(perDay)[0] + ' h a day' : '');
    set('note', note);

    var dl = form.querySelector('[data-week-days]');
    if (dl) {
      while (dl.firstChild) dl.removeChild(dl.firstChild);
      if (on) days.forEach(function (d) {
        var div = document.createElement('div'), dt = document.createElement('dt'), dd = document.createElement('dd');
        dt.textContent = SHORT[d];
        dd.textContent = rangesText(ranges(d));
        var where = place(d);
        if (where) { var small = document.createElement('small'); small.textContent = where; dd.appendChild(small); }
        div.appendChild(dt); div.appendChild(dd); dl.appendChild(div);
      });
    }

    var firsts = days.map(function (d) { return ranges(d)[0].start.value; }).filter(Boolean);
    if (firsts.length) {
      var counts = {};
      firsts.forEach(function (t) { counts[t] = (counts[t] || 0) + 1; });
      var usual = firsts.slice().sort(function (a, b) { return (counts[b] - counts[a]) || (a < b ? -1 : 1); })[0];
      var lead = form.querySelector('[name="briefing_lead"]:checked');
      set('briefing', hhmm(minutes(usual) - parseInt(lead ? lead.value : '15', 10)));
    }
    var tzSel = form.querySelector('[name="timezone"]');
    if (tzSel) set('timezone', tzSel.value);
    showProblems(problems());
  }

  /* ----- adding, removing and copying ranges ----- */
  function rename(rangeEl, day) {
    var inputs = rangeEl.querySelectorAll('input[type=time]');
    inputs[0].name = day + '.start'; inputs[0].setAttribute('aria-label', name(day) + ', starts');
    inputs[1].name = day + '.end'; inputs[1].setAttribute('aria-label', name(day) + ', ends');
    each(inputs, function (el) { el.removeAttribute('aria-invalid'); });
  }

  card.addEventListener('click', function (ev) {
    var btn = ev.target.closest('button');
    if (!btn || !card.contains(btn)) return;
    var row = btn.closest('.hr-row');
    if (!row) return;
    var day = row.getAttribute('data-day'), list = ranges(day);
    if (btn.hasAttribute('data-add-range')) {
      if (list.length >= MAX) return;
      var last = list[list.length - 1], copy = last.el.cloneNode(true);
      var start = (minutes(last.end.value) || 1020) + 60;
      rename(copy, day);
      var inputs = copy.querySelectorAll('input[type=time]');
      inputs[0].value = hhmm(start); inputs[1].value = hhmm(start + 240);
      last.el.parentNode.appendChild(copy);
      update();
      inputs[0].focus();
    } else if (btn.hasAttribute('data-remove-range')) {
      var mine = btn.closest('[data-range]');
      if (list.length <= 1) {  // a day's only range: the day turns off
        pillOf(day).checked = false;
        update();
        pillOf(day).focus();
        return;
      }
      var at = list.findIndex(function (r) { return r.el === mine; });
      mine.parentNode.removeChild(mine);
      update();
      var left = ranges(day);
      left[Math.max(0, at - 1)].start.focus();
    } else if (btn.hasAttribute('data-copy-all')) {
      var from = ranges(day), sel = row.querySelector('[data-location]'), other = row.querySelector('[data-location-other]');
      onDays().forEach(function (d) {
        if (d === day) return;
        var target = rowOf(d), box = target.querySelector('[data-ranges]');
        while (box.firstChild) box.removeChild(box.firstChild);
        from.forEach(function (r) { var c = r.el.cloneNode(true); rename(c, d); box.appendChild(c); });
        each(box.querySelectorAll('input[type=time]'), function (el, k) {
          var src = from[Math.floor(k / 2)]; el.value = k % 2 ? src.end.value : src.start.value;
        });
        target.querySelector('[data-location]').value = sel.value;
        target.querySelector('[data-location-other]').value = other.value;
      });
      update();
      var label = btn.querySelector('[data-copy-label]'), n = onDays().length - 1;
      label.textContent = 'Copied to ' + n + (n === 1 ? ' more day' : ' more days');
      setTimeout(function () { label.textContent = 'Copy to all days'; }, 2500);
    }
  });

  card.addEventListener('change', function (ev) {
    var el = ev.target;
    if (el.matches('[data-day-pill]') && el.checked) {
      var first = ranges(el.value)[0];
      update();
      if (first) first.start.focus({ preventScroll: true });
      return;
    }
    if (el.matches('[data-location]') && el.value === 'other') {
      var box = el.closest('.hr-row').querySelector('[data-location-other]');
      box.hidden = false; box.focus();
    }
  });
  form.addEventListener('input', function () { serverProblem = false; update(); });
  form.addEventListener('change', function () { serverProblem = false; update(); });
  form.addEventListener('submit', function (ev) {
    var found = problems();
    if (!found.text.length) return;
    ev.preventDefault();
    serverProblem = false;
    showProblems(found);
    (found.bad[0] || problemBox).focus();
  });

  /* ----- the browser's time zone, the first time ----- */
  var tz = form.querySelector('[data-tz-detect]');
  if (tz && window.Intl) {
    var mine = Intl.DateTimeFormat().resolvedOptions().timeZone;
    if (mine && tz.querySelector('option[value="' + mine + '"]')) {
      tz.value = mine;
      var note = form.querySelector('[data-tz-note]');
      if (note) note.textContent = 'Detected from your browser. Change it if it’s wrong.';
    }
  }
  update();
})();
