// Small charts for the Athena views: inline SVG drawn from Athena's numbers, no library. The same figures as the
// console's web/charts.py: each <svg role="img"> has a <title> and a <desc> holding every number (so a screen reader
// gets the data), every day has a hover <title>, and the labels around it are HTML so text stays crisp at any width.
// The SVG stretches to its box (preserveAspectRatio="none"); lines keep their width (non-scaling strokes) and dots are
// round-capped zero-length strokes, so neither distorts. Colours come from the theme: the current period in the
// accent, the earlier one muted, hairline grids, amber only for a day over the target. Athena-specific (this fork).
import { html } from './lib.js';

let uidCount = 0;
const uid = (prefix) => `${prefix}-${++uidCount}`;
const n2 = (x) => String(Math.round(x * 100) / 100);
const plural = (n, noun) => `${n} ${n === 1 ? noun[0] : noun[1]}`;

// "<1 min", "12 min", "1.5 h", "2.3 days"; "–" for no data (inbox_stats.duration_words)
export function durationWords(minutes) {
  if (minutes == null) return '–';
  if (minutes < 1) return '<1 min';
  if (minutes < 90) return `${Math.round(minutes)} min`;
  const h = minutes / 60;
  const one = (x) => (Math.round(x * 10) / 10).toString();
  return h < 48 ? `${one(h)} h` : `${one(h / 24)} days`;
}

function Figure({ id, title, desc, w, h, klass, children }) {
  return html`<svg class=${`ch-svg ${klass || ''}`} viewBox=${`0 0 ${w} ${h}`} preserveAspectRatio="none" role="img"
    aria-labelledby=${`${id}-t ${id}-d`} focusable="false">
    <title id=${`${id}-t`}>${title}</title><desc id=${`${id}-d`}>${desc}</desc>${children}</svg>`;
}

// A column with a rounded top and a square foot on the baseline.
function bar(x, w, top, base, r = 3) {
  r = Math.min(r, w / 2, base - top);
  return `M${n2(x)} ${n2(base)}V${n2(top + r)}Q${n2(x)} ${n2(top)} ${n2(x + r)} ${n2(top)}H${n2(x + w - r)}`
    + `Q${n2(x + w)} ${n2(top)} ${n2(x + w)} ${n2(top + r)}V${n2(base)}Z`;
}

// First day, the first day of the current period, and today, under the plot.
function Axis({ series }) {
  if (!series?.length) return null;
  const split = series.findIndex((d) => d.current);
  const last = series[series.length - 1];
  return html`<div class="ch-x" aria-hidden="true"><span>${series[0].short}</span>
    ${split > 0 && html`<span class="ch-mid" style=${`left: ${n2((100 * (split + 0.5)) / series.length)}%`}>${series[split].short}</span>`}
    <span>${last.today ? 'Today' : last.short}</span></div>`;
}

// Daily counts as columns: [{label, short, value, current, today}]. Earlier days (current false) are muted; zero days
// draw nothing. `axis` false for a sparkline.
export function Columns({ series = [], title, noun = ['case', 'cases'], height = 56, empty, axis = true, tip }) {
  const id = uid('ch');
  const w = 280, n = Math.max(1, series.length);
  const values = series.map((d) => Number(d.value) || 0);
  const top = Math.max(0, ...values);
  const slot = w / n, bw = Math.min(slot * 0.62, 24), base = height - 1;
  const desc = series.length ? `Daily: ${series.map((d, i) => `${d.label} ${values[i]}`).join('; ')}.` : 'No days.';
  return html`<figure class="ch ch-spark" style=${`--ch-h: ${height}px`}>
    <div class="ch-plot">
      <${Figure} id=${id} title=${title} desc=${desc} w=${w} h=${height} klass="ch-cols">
        <line class="ch-base" x1="0" x2=${w} y1=${base + 0.5} y2=${base + 0.5} vector-effect="non-scaling-stroke" />
        ${series.map((d, i) => {
          const v = values[i];
          const hgt = v && top ? Math.max(3, ((base - 4) * v) / top) : 0;
          return html`<g key=${i} class="ch-day">
            ${hgt > 0 && html`<path class=${d.current === false ? 'ch-bar prev' : 'ch-bar'} d=${bar(i * slot + (slot - bw) / 2, bw, base - hgt, base)} />`}
            <rect class="ch-hit" x=${n2(i * slot)} y="0" width=${n2(slot)} height=${height}><title>${tip ? tip(d, v) : `${d.label}: ${plural(v, noun)}`}</title></rect></g>`;
        })}
      <//>
      ${!top && html`<span class="ch-empty"><span>${empty || `None in these ${series.length} days`}</span></span>`}
    </div>
    ${axis && html`<${Axis} series=${series} />`}
  </figure>`;
}

// A round number at or above x, for the top of an axis (charts._nice).
function nice(x) {
  if (x <= 0) return 1;
  const p = 10 ** Math.floor(Math.log10(x));
  for (const m of [1, 1.2, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10]) if (x <= m * p + 1e-9) return m * p;
  return 10 * p;
}
const unitFor = (top) => (top < 120 ? [1, 'min'] : top < 72 * 60 ? [60, 'h'] : [1440, 'd']);

// Daily medians in minutes ({..., value: minutes | null, n}) as a line with dots; days apart from their neighbours stay
// single dots. With `target` (minutes), a target line, and days above it get an amber dot.
export function Trend({ series = [], title, target, height = 150, empty = 'No data in these 14 days', noun = ['case', 'cases'] }) {
  const id = uid('tr');
  const w = 480, n = Math.max(1, series.length);
  const values = series.map((d) => (d.value == null ? null : Number(d.value)));
  const known = values.filter((v) => v != null);
  const peak = Math.max(0, ...known, ...(target ? [target] : []));
  const [per, unit] = unitFor(peak || target || 60);
  const top = nice(peak ? (peak / per) * 1.12 : (target || 60) / per);
  const padT = 6, padB = 4, plot = height - padT - padB, slot = w / n, base = padT + plot;
  const y = (m) => padT + plot * (1 - Math.min(m / per, top) / top);
  const ticks = [top, top / 2, 0];
  const runs = [];
  let run = [];
  values.forEach((v, i) => {
    if (v == null) { if (run.length) runs.push(run); run = []; return; }
    run.push([(i + 0.5) * slot, y(v)]);
  });
  if (run.length) runs.push(run);
  const near = (yy) => target && Math.abs(yy - y(target)) < 16;
  const pct = (yy) => (100 * yy) / height;
  const desc = `Daily median. ${series.map((d, i) => `${d.label} ${values[i] != null ? durationWords(values[i]) : 'no data'}`).join('; ')}.`
    + (target ? ` Target ${durationWords(target)}.` : '');
  return html`<figure class="ch ch-trend" style=${`--ch-h: ${height}px`}>
    <div class="ch-y" aria-hidden="true">
      ${(known.length ? ticks : [0]).filter((t) => !near(padT + plot * (1 - t / top))).map((t) => html`<span key=${t} style=${`top: ${n2(pct(padT + plot * (1 - t / top)))}%`}>${n2(t)} ${unit}</span>`)}
      ${target && html`<span class="ch-y-target" style=${`top: ${n2(pct(y(target)))}%`}>${durationWords(target)}</span>`}
    </div>
    <div class="ch-plot">
      <${Figure} id=${id} title=${title} desc=${desc} w=${w} h=${height} klass="ch-line">
        ${ticks.map((t) => html`<line key=${t} class=${t === 0 ? 'ch-base' : 'ch-grid'} x1="0" x2=${w} y1=${n2(padT + plot * (1 - t / top))} y2=${n2(padT + plot * (1 - t / top))} vector-effect="non-scaling-stroke" />`)}
        ${target && html`<line class="ch-target" x1="0" x2=${w} y1=${n2(y(target))} y2=${n2(y(target))} vector-effect="non-scaling-stroke" />`}
        ${runs.filter((r) => r.length > 1).map((r, i) => {
          const pts = r.map(([x, yy]) => `${n2(x)} ${n2(yy)}`).join('L');
          return html`<g key=${`r${i}`}><path class="ch-wash" d=${`M${n2(r[0][0])} ${n2(base)}L${pts}L${n2(r[r.length - 1][0])} ${n2(base)}Z`} />
            <path class="ch-path" d=${`M${pts}`} vector-effect="non-scaling-stroke" /></g>`;
        })}
        ${series.map((d, i) => {
          const v = values[i];
          const over = v != null && target != null && v > target;
          const tip = v == null ? `${d.label}: no data`
            : `${d.label}: median ${durationWords(v)}${d.n ? ` (${plural(d.n, noun)})` : ''}${over ? ', over the target' : ''}`;
          const cx = (i + 0.5) * slot;
          return html`<g key=${i} class="ch-day">
            ${v != null && html`<path class="ch-ring" d=${`M${n2(cx)} ${n2(y(v))}h0`} vector-effect="non-scaling-stroke" />
              <path class=${over ? 'ch-dot over' : 'ch-dot'} d=${`M${n2(cx)} ${n2(y(v))}h0`} vector-effect="non-scaling-stroke" />`}
            <rect class="ch-hit" x=${n2(i * slot)} y="0" width=${n2(slot)} height=${height}><title>${tip}</title></rect></g>`;
        })}
      <//>
      ${!known.length && html`<span class="ch-empty"><span>${empty}</span></span>`}
    </div>
    <div class="ch-xrow"><${Axis} series=${series} /></div>
  </figure>`;
}

// One whole split into parts: [[label, count, 'soft' | 'accent' | 'warn' | 'bad']]. Zero parts draw nothing; an
// empty whole is an empty track.
export function Segments({ parts = [], title }) {
  const id = uid('sg');
  const w = 280, h = 8, gap = 2;
  const total = parts.reduce((t, p) => t + p[1], 0);
  const shown = parts.filter((p) => p[1] > 0);
  const avail = w - gap * Math.max(0, shown.length - 1);
  let x = 0;
  return html`<figure class="ch ch-seg"><${Figure} id=${id} title=${title} desc=${`${parts.map(([l, c]) => `${l} ${c}`).join('; ')}.`} w=${w} h=${h} klass="ch-bar8">
    <rect class="ch-track" x="0" y="0" width=${w} height=${h} rx="4" />
    ${shown.map(([label, count, key]) => {
      const seg = (avail * count) / total;
      const at = x;
      x += seg + gap;
      return html`<rect key=${label} class=${`ch-part ${key}`} x=${n2(at)} y="0" width=${n2(Math.max(seg, 2))} height=${h} rx="4"><title>${label}: ${count}</title></rect>`;
    })}
  <//></figure>`;
}

// How much of a budget is used (0..1, may pass 1): a bar that turns amber at 80% and red at 100%.
export function Meter({ used, label = 'Budget used' }) {
  const pct = Math.max(0, Math.min(100, Math.round((used || 0) * 1000) / 10));
  const tone = used >= 1 ? 'bad' : used >= 0.8 ? 'warn' : '';
  return html`<span class=${`ath-meter ${tone}`} role="progressbar" aria-label=${label} aria-valuemin="0" aria-valuemax="100" aria-valuenow=${pct}>
    <span style=${`width: ${pct}%`}></span></span>`;
}
