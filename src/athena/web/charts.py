"""Small server-rendered charts for the console: inline SVG, no JavaScript, no external library.

Each function returns Markup for one figure: an <svg role="img"> with a <title> and a <desc> holding every number (so a
screen reader gets the data), a hover <title> on each day's hit area, and HTML labels around it (axis ticks, the target,
the first and last day) so text stays crisp at any width. The SVG stretches to its box (preserveAspectRatio="none");
lines use non-scaling strokes and dots are round-capped zero-length strokes, so neither distorts.

Colours follow the design system: the violet series (the current period in lavender, the earlier one muted), hairline
gridlines, amber and red only for status (a day over the reply target, follow-ups overdue). Styles: static/inbox.css.

    columns(series, title=..., noun=("ticket", "tickets"))      a 14-day column sparkline (stat tiles)
    trend(series, title=..., target=30)                          daily medians as a line with dots, and a target line
    segments(parts, title=...)                                   one whole split into parts (a thin bar)
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from typing import Any

from markupsafe import Markup, escape

from ..inbox_stats import duration_words

ACCENT = "#A78BFA"
ACCENT_SOFT = "rgba(167,139,250,.34)"
ACCENT_WASH = "rgba(167,139,250,.10)"
GRID = "rgba(255,255,255,.07)"
BASE = "rgba(255,255,255,.14)"
TARGET = "rgba(255,255,255,.34)"
WARN = "#F0C27A"
BAD = "#FFA3A6"
SURFACE = "#16131F"  # the ring around a dot: about the card's colour on the page


def _n(x: float) -> str:
    return f"{x:.2f}".rstrip("0").rstrip(".")


def _plural(n: int, noun: Sequence[str]) -> str:
    return f"{n} {noun[0] if n == 1 else noun[1]}"


def _svg(uid: str, w: int, h: int, title: str, desc: str, body: str, cls: str = "") -> str:
    return (f'<svg class="ch-svg {cls}" viewBox="0 0 {w} {h}" preserveAspectRatio="none" role="img" '
            f'aria-labelledby="{uid}-t {uid}-d" focusable="false"><title id="{uid}-t">{escape(title)}</title>'
            f'<desc id="{uid}-d">{escape(desc)}</desc>{body}</svg>')


def _bar(x: float, w: float, top: float, base: float, r: float = 3) -> str:
    """A column with a rounded top and a square foot on the baseline."""
    r = min(r, w / 2, base - top)
    return (f"M{_n(x)} {_n(base)}V{_n(top + r)}Q{_n(x)} {_n(top)} {_n(x + r)} {_n(top)}H{_n(x + w - r)}"
            f"Q{_n(x + w)} {_n(top)} {_n(x + w)} {_n(top + r)}V{_n(base)}Z")


def _axis(series: Sequence[dict[str, Any]], split: int | None) -> str:
    """First day, the first day of the current period, and today, under the plot."""
    if not series:
        return ""
    mid = ""
    if split is not None and 0 < split < len(series):
        left = 100 * (split + 0.5) / len(series)
        mid = f'<span class="ch-mid" style="left:{_n(left)}%">{escape(series[split]["short"])}</span>'
    last = "Today" if series[-1].get("today") else series[-1]["short"]
    return f'<div class="ch-x" aria-hidden="true"><span>{escape(series[0]["short"])}</span>{mid}<span>{escape(last)}</span></div>'


def columns(series: Sequence[dict[str, Any]], *, title: str, noun: Sequence[str] = ("case", "cases"), uid: str = "ch",
            height: int = 56, empty: str | None = None) -> Markup:
    """Daily counts as columns. Days of the earlier period (`current` false) are muted; zero days draw nothing."""
    w, n = 280, max(1, len(series))
    values = [int(d.get("value") or 0) for d in series]
    top = max(values, default=0)
    slot = w / n
    bw = min(slot * 0.62, 24)
    base = height - 1
    parts = [f'<line x1="0" x2="{w}" y1="{_n(base + 0.5)}" y2="{_n(base + 0.5)}" stroke="{BASE}" stroke-width="1" vector-effect="non-scaling-stroke"/>']
    for i, d in enumerate(series):
        v = values[i]
        x = i * slot
        tip = f"{d['label']}: {_plural(v, noun)}"
        mark = ""
        if v and top:
            h = max(3.0, (base - 4) * v / top)
            fill = ACCENT if d.get("current", True) else ACCENT_SOFT
            mark = f'<path class="ch-bar" d="{_bar(x + (slot - bw) / 2, bw, base - h, base)}" fill="{fill}"/>'
        parts.append(f'<g class="ch-day">{mark}<rect class="ch-hit" x="{_n(x)}" y="0" width="{_n(slot)}" height="{height}" '
                     f'fill="transparent"><title>{escape(tip)}</title></rect></g>')
    desc = ("Daily: " + "; ".join(f"{d['label']} {values[i]}" for i, d in enumerate(series)) + ".") if series else "No days."
    split = next((i for i, d in enumerate(series) if d.get("current")), None)
    body = _svg(uid, w, height, title, desc, "".join(parts), "ch-cols")
    note = ""
    if not top:
        note = f'<span class="ch-empty"><span>{escape(empty or "None in these " + str(len(series)) + " days")}</span></span>'
    return Markup(f'<figure class="ch ch-spark" style="--ch-h:{height}px"><div class="ch-plot">{body}{note}</div>'
                  f'{_axis(series, split)}</figure>')


def _unit(top_minutes: float) -> tuple[float, str, str]:
    """(minutes per unit, short unit, long unit) for an axis whose highest value is `top_minutes`."""
    if top_minutes < 120:
        return 1.0, "min", "minutes"
    if top_minutes < 72 * 60:
        return 60.0, "h", "hours"
    return 1440.0, "d", "days"


def _nice(x: float) -> float:
    """A round number at or above x, for the top of an axis: 1, 1.2, 1.5, 2, 2.5, 3, 4, 5, 6, 8 or 10 × a power of ten."""
    if x <= 0:
        return 1.0
    p = 10 ** math.floor(math.log10(x))
    for m in (1, 1.2, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10):
        if x <= m * p + 1e-9:
            return m * p
    return 10 * p


def trend(series: Sequence[dict[str, Any]], *, title: str, target: float | None = None, uid: str = "tr",
          height: int = 150, empty: str = "No data in these 14 days", noun: Sequence[str] = ("case", "cases")) -> Markup:
    """Daily medians (minutes, None for a day without data) as a line with dots; days apart from their neighbours stay
    single dots. A target line (minutes) when given; days above it get an amber dot."""
    w, n = 480, max(1, len(series))
    values: list[float | None] = [d.get("value") for d in series]
    known = [v for v in values if v is not None]
    peak = max(known + ([target] if target else []), default=0.0)
    per, short, _ = _unit(peak or (target or 60))
    top = _nice((peak / per) * 1.12 if peak else (target or 60) / per)
    pad_t, pad_b = 6, 4
    plot = height - pad_t - pad_b
    slot = w / n

    def y(minutes: float) -> float:
        return pad_t + plot * (1 - min(minutes / per, top) / top)

    parts = []
    ticks = [top, top / 2, 0.0]
    for t in ticks:
        yy = pad_t + plot * (1 - t / top)
        parts.append(f'<line x1="0" x2="{w}" y1="{_n(yy)}" y2="{_n(yy)}" stroke="{BASE if t == 0 else GRID}" stroke-width="1" '
                     f'vector-effect="non-scaling-stroke"/>')
    if target:
        ty = y(target)
        parts.append(f'<line class="ch-target" x1="0" x2="{w}" y1="{_n(ty)}" y2="{_n(ty)}" stroke="{TARGET}" stroke-width="1" '
                     f'vector-effect="non-scaling-stroke"/>')
    # connected runs: a wash under each, then the line
    runs: list[list[tuple[float, float]]] = []
    run: list[tuple[float, float]] = []
    for i, v in enumerate(values):
        if v is None:
            if run:
                runs.append(run)
            run = []
            continue
        run.append(((i + 0.5) * slot, y(v)))
    if run:
        runs.append(run)
    base = pad_t + plot
    for r in runs:
        if len(r) < 2:
            continue
        pts = "L".join(f"{_n(x)} {_n(yy)}" for x, yy in r)
        parts.append(f'<path d="M{_n(r[0][0])} {_n(base)}L{pts}L{_n(r[-1][0])} {_n(base)}Z" fill="{ACCENT_WASH}"/>')
        parts.append(f'<path d="M{pts}" fill="none" stroke="{ACCENT}" stroke-width="2" stroke-linejoin="round" '
                     f'stroke-linecap="round" vector-effect="non-scaling-stroke"/>')
    for i, d in enumerate(series):
        v = values[i]
        x = i * slot
        count = d.get("n")
        if v is None:
            tip = f"{d['label']}: no data"
            mark = ""
        else:
            over = target is not None and v > target
            tip = f"{d['label']}: median {duration_words(v)}" + (f" ({_plural(int(count), noun)})" if count else "") + (
                ", over the target" if over else "")
            cx, cy = (i + 0.5) * slot, y(v)
            colour = WARN if over else ACCENT
            mark = (f'<path d="M{_n(cx)} {_n(cy)}h0" stroke="{SURFACE}" stroke-width="12" stroke-linecap="round" vector-effect="non-scaling-stroke"/>'
                    f'<path class="ch-dot" d="M{_n(cx)} {_n(cy)}h0" stroke="{colour}" stroke-width="8" stroke-linecap="round" vector-effect="non-scaling-stroke"/>')
        parts.append(f'<g class="ch-day">{mark}<rect class="ch-hit" x="{_n(x)}" y="0" width="{_n(slot)}" height="{height}" '
                     f'fill="transparent"><title>{escape(tip)}</title></rect></g>')
    desc_days = "; ".join(f"{d['label']} {duration_words(values[i]) if values[i] is not None else 'no data'}" for i, d in enumerate(series))
    desc = f"Daily median. {desc_days}." + (f" Target {duration_words(target)}." if target else "")
    svg = _svg(uid, w, height, title, desc, "".join(parts), "ch-line")
    def pct(yy: float) -> float:
        return 100 * yy / height

    def near(yy: float) -> bool:
        return target is not None and abs(yy - y(target)) < 16

    shown = ticks if known else [0.0]  # no data: no scale to read, only the baseline (and the target)
    labels = "".join(f'<span style="top:{_n(pct(pad_t + plot * (1 - t / top)))}%">{_n(t)} {short}</span>'
                     for t in shown if not near(pad_t + plot * (1 - t / top)))
    if target:  # the target's value sits in the axis, where it can't cover a dot
        labels += f'<span class="ch-y-target" style="top:{_n(pct(y(target)))}%">{escape(duration_words(target))}</span>'
    note = f'<span class="ch-empty"><span>{escape(empty)}</span></span>' if not known else ""
    split = next((i for i, d in enumerate(series) if d.get("current")), None)
    return Markup(f'<figure class="ch ch-trend" style="--ch-h:{height}px"><div class="ch-y" aria-hidden="true">{labels}</div>'
                  f'<div class="ch-plot">{svg}{note}</div><div class="ch-xrow">{_axis(series, split)}</div></figure>')


def segments(parts: Sequence[tuple[str, int, str]], *, title: str, uid: str = "sg", noun: Sequence[str] = ("item", "items")) -> Markup:
    """One whole split into parts: (label, count, colour key: 'soft' | 'accent' | 'warn' | 'bad'). Zero parts draw nothing;
    an empty whole is an empty track."""
    w, h = 280, 8
    total = sum(c for _, c, _ in parts)
    colours = {"soft": ACCENT_SOFT, "accent": ACCENT, "warn": WARN, "bad": BAD}
    shown = [(label, c, key) for label, c, key in parts if c > 0]
    gap = 2.0
    body = [f'<rect x="0" y="0" width="{w}" height="{h}" rx="4" fill="rgba(255,255,255,.07)"/>'] if not shown else []
    x = 0.0
    avail = w - gap * (len(shown) - 1)
    for label, c, key in shown:
        seg = avail * c / total
        body.append(f'<rect x="{_n(x)}" y="0" width="{_n(max(seg, 2))}" height="{h}" rx="4" fill="{colours.get(key, ACCENT)}">'
                    f'<title>{escape(label)}: {c}</title></rect>')
        x += seg + gap
    desc = "; ".join(f"{label} {c}" for label, c, _ in parts) + "." if parts else ""
    return Markup(f'<figure class="ch ch-seg">{_svg(uid, w, h, title, desc, "".join(body), "ch-bar8")}</figure>')
