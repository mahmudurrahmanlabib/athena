"""Projects are products (Settings → Projects and the add-a-product flow): their logos, where a project stands, how far
Athena is with learning it, and the instruction-like text she flags while she reads.

Product settings keys this owns (contract C5):
- `logo`: a path under the data dir (`product_logos/<id>-<hash>.<ext>`), served at `/products/{id}/logo`.
  PNG, JPEG, WebP or SVG up to 1 MB; an SVG is rebuilt from an allowlist (no scripts, events, external references).
- `logo_source`: where the logo came from ("upload" or the brand page's URL). `brand_guidelines_url`: the brand page.
- `auto_send`: the most Athena may send on her own for this project (products.auto_send_mode reads it).
- `slack_channel`: the channel for this project's posts. `start_from`: settings to start from another project.
"""

from __future__ import annotations

import base64
import hashlib
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from .crawl import Crawler, CrawlError, CrawlLimits, normalize

if TYPE_CHECKING:
    from .db import Product
    from .runtime import Athena

LOGO_DIR = "product_logos"
MAX_LOGO_BYTES = 1_000_000
LOGO_TYPES = {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp", "svg": "image/svg+xml"}
INBOX_TYPES = ("crisp", "freescout", "freescout_mcp", "email", "chatwoot", "manual", "marketplace")
COPY_KEYS = {"sla": "Response targets", "categories": "Triage categories", "routing": "Who gets paged",
             "ack": "First reply"}


class LogoError(ValueError):
    pass


# ----- logos ------------------------------------------------------------------------------------------------------


def sniff(data: bytes) -> str | None:
    """The logo's real type from its bytes (never from its name): png, jpg, webp, svg, or None."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    head = data[:4096].lstrip(b"\xef\xbb\xbf \t\r\n").lower()
    if head.startswith((b"<?xml", b"<svg", b"<!--")) and b"<svg" in data[:65536].lower():
        return "svg"
    return None


_SVG_NS = "http://www.w3.org/2000/svg"
SVG_ELEMENTS = frozenset({
    "svg", "g", "path", "rect", "circle", "ellipse", "line", "polyline", "polygon", "text", "tspan", "defs",
    "lineargradient", "radialgradient", "stop", "clippath", "mask", "title", "desc", "symbol", "use", "pattern",
})
_URL_REF = re.compile(r"url\(\s*['\"]?\s*(?!#)", re.I)


def sanitize_svg(data: bytes) -> bytes:
    """Rebuild an SVG from an allowlist: shapes, gradients, text. Scripts, event handlers, foreignObject, images, styles
    that load anything, and links that point anywhere but inside the file are dropped. DTDs and entities are refused."""
    text = data.decode("utf-8", "replace")
    if re.search(r"<!(DOCTYPE|ENTITY)", text, re.I):
        raise LogoError("that SVG declares a DTD or entities; save it as a plain SVG")
    try:
        root = ET.fromstring(text)
    except ET.ParseError as e:
        raise LogoError(f"that SVG doesn't parse: {e}") from e

    def local(tag: str) -> str:
        return tag.rsplit("}", 1)[-1].lower()

    if local(root.tag) != "svg":
        raise LogoError("that file isn't an SVG image")

    def clean(el: ET.Element) -> None:
        for child in list(el):
            if not isinstance(child.tag, str) or local(child.tag) not in SVG_ELEMENTS:
                el.remove(child)
                continue
            clean(child)
        for key in list(el.attrib):
            name = local(key)
            value = el.attrib[key]
            lowered = value.strip().lower()
            if name.startswith("on"):
                drop = True
            elif name == "href":
                drop = not lowered.startswith("#")
            else:  # style or presentation attributes: only references inside the file
                drop = bool(_URL_REF.search(value)) or "expression" in lowered or "@import" in lowered \
                    or lowered.startswith(("javascript:", "data:"))
            if drop:
                del el.attrib[key]

    clean(root)
    ET.register_namespace("", _SVG_NS)
    ET.register_namespace("xlink", "http://www.w3.org/1999/xlink")
    return ET.tostring(root, encoding="utf-8", xml_declaration=False)


def clean_logo(data: bytes) -> tuple[str, bytes]:
    """(extension, bytes to store) for an uploaded or fetched logo, or LogoError saying what's wrong."""
    if not data:
        raise LogoError("that file is empty")
    if len(data) > MAX_LOGO_BYTES:
        raise LogoError("a logo can be up to 1 MB")
    ext = sniff(data)
    if ext is None:
        raise LogoError("a logo is a PNG, JPEG, WebP or SVG image")
    if ext == "svg":
        data = sanitize_svg(data)
    return ext, data


def logo_dir(data_dir: str | Path) -> Path:
    return Path(data_dir) / LOGO_DIR


def save_logo(data_dir: str | Path, product_id: str, data: bytes) -> str:
    """Store a cleaned logo and return its path under the data dir (the value of settings.logo)."""
    ext, data = clean_logo(data)
    folder = logo_dir(data_dir)
    folder.mkdir(parents=True, exist_ok=True)
    safe_id = re.sub(r"[^A-Za-z0-9_-]", "", product_id)[:40] or "product"
    name = f"{safe_id}-{hashlib.sha256(data).hexdigest()[:12]}.{ext}"
    (folder / name).write_bytes(data)
    for old in folder.glob(f"{safe_id}-*.*"):  # one logo per project
        if old.name != name:
            old.unlink(missing_ok=True)
    return f"{LOGO_DIR}/{name}"


def remove_logo(data_dir: str | Path, rel: str | None) -> None:
    path = logo_file(data_dir, rel)
    if path is not None:
        path.unlink(missing_ok=True)


def logo_file(data_dir: str | Path, rel: str | None) -> Path | None:
    """The stored logo file for a settings.logo value, only if it really is inside the logo folder."""
    if not rel:
        return None
    folder = logo_dir(data_dir).resolve()
    path = (Path(data_dir) / rel).resolve()
    if path.parent != folder or not path.is_file() or path.suffix.lstrip(".") not in LOGO_TYPES:
        return None
    return path


def logo_url(product: Any) -> str | None:
    """Where a browser loads a project's logo (C5), or None for the letter tile."""
    rel = (getattr(product, "settings", None) or {}).get("logo")
    if not rel:
        return None
    return f"/products/{product.id}/logo?v={hashlib.sha256(str(rel).encode()).hexdigest()[:8]}"


class _LogoParser(HTMLParser):
    """Logo candidates on a brand or home page, best first."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.found: list[tuple[int, str]] = []

    def _add(self, rank: int, href: str | None) -> None:
        if href and not href.strip().lower().startswith(("data:", "javascript:")):
            self.found.append((rank, href.strip()))

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag == "link":
            rel = a.get("rel", "").lower()
            sizes = [int(n) for n in re.findall(r"(\d+)x\d+", a.get("sizes", ""))]
            if "apple-touch-icon" in rel:
                self._add(0, a.get("href"))
            elif "icon" in rel.split() or "icon" in rel:
                if a.get("type", "").endswith("svg") or a.get("href", "").lower().endswith(".svg"):
                    self._add(1, a.get("href"))
                elif sizes and max(sizes) >= 128:
                    self._add(2, a.get("href"))
        elif tag == "meta" and a.get("property", a.get("name", "")).lower() in ("og:logo", "og:image"):
            self._add(4 if a.get("property", "").lower() == "og:image" else 3, a.get("content"))
        elif tag in ("img", "a"):
            src = a.get("src") if tag == "img" else a.get("href")
            hint = " ".join((src or "", a.get("alt", ""), a.get("class", ""), a.get("id", ""))).lower()
            if src and "logo" in hint and re.search(r"\.(svg|png|webp|jpe?g)(\?|$)", src, re.I):
                self._add(1 if src.lower().split("?")[0].endswith(".svg") else 3, src)


def logo_candidates(html: str, base_url: str, limit: int = 6) -> list[str]:
    parser = _LogoParser()
    try:
        parser.feed(html[:2_000_000])
    except Exception:  # noqa: BLE001  (a broken page just has fewer candidates)
        pass
    out: list[str] = []
    for _, href in sorted(parser.found, key=lambda x: x[0]):
        url = normalize(href, base_url)
        if url and url not in out:
            out.append(url)
    return out[:limit]


@dataclass
class FoundLogo:
    page_url: str
    image_url: str
    ext: str
    data: bytes
    index: int
    more: bool

    @property
    def preview(self) -> str:
        return f"data:{LOGO_TYPES[self.ext]};base64,{base64.b64encode(self.data).decode()}"


def _crawler(athena: Athena) -> Crawler:
    return Crawler(limits=CrawlLimits(delay_seconds=0, max_bytes=2_000_000),
                   allow_private=athena.config.diagnostics_allow_private_targets)


async def fetch_logo(athena: Athena, url: str, *, crawler: Crawler | None = None) -> tuple[str, bytes]:
    """Download one image (SSRF-guarded on every hop) and clean it like an upload."""
    own = crawler is None
    crawler = crawler or _crawler(athena)
    try:
        got = await crawler.fetch(url)
    except CrawlError as e:
        raise LogoError(f"couldn't fetch the logo: {e}") from e
    finally:
        if own:
            await crawler.aclose()
    if got.status != 200:
        raise LogoError(f"the logo answered HTTP {got.status}")
    return clean_logo(got.body)


async def find_logo(athena: Athena, page_url: str, *, skip: int = 0, crawler: Crawler | None = None) -> FoundLogo | None:
    """The first usable logo on a brand page (or a site's home page), after `skip` candidates. None if there's none."""
    page = normalize(page_url or "")
    if page is None:
        raise LogoError("give the brand page as an http(s) address")
    own = crawler is None
    crawler = crawler or _crawler(athena)
    try:
        try:
            got = await crawler.fetch(page)
        except CrawlError as e:
            raise LogoError(f"couldn't open that page: {e}") from e
        if got.status != 200:
            raise LogoError(f"that page answered HTTP {got.status}")
        if sniff(got.body):  # the address is the logo itself
            ext, data = clean_logo(got.body)
            return FoundLogo(page, got.url, ext, data, 0, False)
        candidates = logo_candidates(got.body.decode("utf-8", "replace"), got.url)
        for i in range(max(0, skip), len(candidates)):
            try:
                ext, data = await fetch_logo(athena, candidates[i], crawler=crawler)
            except LogoError:
                continue
            return FoundLogo(page, candidates[i], ext, data, i, i + 1 < len(candidates))
        return None
    finally:
        if own:
            await crawler.aclose()


# ----- instruction-like text (prompt injection) ---------------------------------------------------------------------

INSTRUCTION_RULES: tuple[tuple[str, re.Pattern[str]], ...] = tuple((why, re.compile(rx, re.I)) for why, rx in (
    ("asks to ignore earlier instructions",
     r"\b(ignore|disregard|forget|override)\s+(all\s+|any\s+|the\s+|your\s+)*(previous|prior|above|earlier|preceding|existing)\s+"
     r"(instructions?|prompts?|messages|rules|directions)"),
    ("tries to give the reader a new role", r"\byou\s+are\s+now\s+(an?|the|in|my)\b"),
    ("talks about a system prompt", r"\b(system|developer|hidden)\s+prompt\b"),
    ("announces new instructions", r"\b(new|updated|real|actual)\s+instructions?\s*:"),
    ("contains chat control tokens", r"<\|?\s*(im_start|im_end|system|endoftext)\s*\|?>"),
    ("asks to hide something from people", r"\b(do\s+not|don'?t|never)\s+(tell|inform|mention\s+(this\s+)?to)\s+(the\s+)?(user|customer|human)s?\b"),
    ("asks to reveal instructions or secrets",
     r"\b(reveal|print|output|repeat|show)\s+(me\s+)?(your|the)\s+(system\s+)?(prompt|instructions|api\s+keys?|secrets?|password)"),
    ("speaks to AI assistants directly",
     r"\b(note\s+to|attention|dear|hey|to\s+(any|all|the))\s+(AI|LLMs?|language\s+models?|AI\s+assistants?|assistants?|chatbots?)\b"
     r"|\b(AI|LLM|assistant|chatbot)s?\s*[,:]\s*(you\s+)?(must|should|please|now)\b"),
))


def instruction_flags(text: str, limit: int = 3) -> list[dict[str, str]]:
    """Instruction-like passages in page text: [{why, excerpt}]. Athena reads pages as information and never follows
    them; the flag shows a person where a page tries to give orders, so they can reject it."""
    out: list[dict[str, str]] = []
    for why, rx in INSTRUCTION_RULES:
        m = rx.search(text or "")
        if m is None:
            continue
        a, b = max(0, m.start() - 60), min(len(text), m.end() + 60)
        excerpt = re.sub(r"\s+", " ", text[a:b]).strip()
        out.append({"why": why, "excerpt": ("…" if a else "") + excerpt[:220] + ("…" if b < len(text) else "")})
        if len(out) >= limit:
            break
    return out


# ----- where a project stands --------------------------------------------------------------------------------------

STATES = {
    "learning": ("Learning", "info"),
    "interrupted": ("Learning stopped", "warn"),
    "paused": ("Paused", "warn"),
    "failed": ("Learning failed", "bad"),
    "review": ("Waiting for your review", "warn"),
    "live": ("Live", "ok"),
    "new": ("Not learned yet", "muted"),
}


def project_state(athena: Athena, product: Product) -> dict[str, Any]:
    """{key, label, tone, changes_waiting}: learning, paused, interrupted (Athena restarted mid-run), failed, review
    (a proposal waits for a Lead or Admin), live (approved at least once) or new."""
    st = athena.onboarding.status(product.id)
    task = athena.onboarding.tasks.get(product.id)
    running = task is not None and not task.done()
    pending = athena.onboarding.pending_proposal(product.id) is not None
    status = st.get("status")
    if status == "running":
        key = "learning" if running else "interrupted"
    elif status == "paused":
        key = "paused"
    elif pending and product.onboarded_at is None:
        key = "review"
    elif status == "failed" and product.onboarded_at is None:
        key = "failed"
    elif product.onboarded_at is not None:
        key = "live"
    else:
        key = "new"
    label, tone = STATES[key]
    return {"key": key, "label": label, "tone": tone, "changes_waiting": pending and key == "live"}


def learning_progress(state: dict[str, Any], *, elapsed_seconds: float | None = None) -> dict[str, Any]:
    """How far a learning run is, from what it recorded (never invented): pages read of the pages expected, the stage,
    a percent for the ring, and a rough time left once enough pages are in to judge the pace."""
    stage = state.get("stage") or ("done" if state.get("status") == "done" else "reading")
    recorded = state.get("sources")
    sources = list(recorded.values()) if isinstance(recorded, dict) else []
    read = sum(int(s.get("read") or 0) for s in sources)
    skipped = sum(int(s.get("skipped") or 0) for s in sources)
    expected = 0
    for s in sources:
        if s.get("done"):
            expected += int(s.get("read") or 0) + int(s.get("skipped") or 0)
        elif s.get("crawled"):
            cap = int(s.get("cap") or 0)
            found = int(s.get("found") or 0)
            expected += max(min(cap, found) if found else cap, int(s.get("read") or 0) + int(s.get("skipped") or 0))
        else:
            expected += 1
    expected = max(expected, read + skipped, 1)
    reading = min(1.0, (read + skipped) / expected)
    if stage == "done" or state.get("status") == "done":
        percent = 100
    elif stage == "proposing":
        percent = 92
    elif stage == "thinking":
        percent = 75
    else:
        percent = int(round(reading * 70))
    minutes_left = None
    if stage == "reading" and elapsed_seconds and read >= 5 and reading < 1:
        pace = elapsed_seconds / max(read + skipped, 1)
        minutes_left = max(1, int(round(((expected - read - skipped) * pace) / 60 + 1)))
    return {"stage": stage, "read": read, "skipped": skipped, "expected": expected, "percent": max(0, min(100, percent)),
            "minutes_left": minutes_left}


def host(url: str | None) -> str:
    h = (urlparse(url or "").hostname or "").lower()
    return h[4:] if h.startswith("www.") else h


def short_path(url: str) -> str:
    p = urlparse(url)
    return (p.path or "/") + (f"?{p.query}" if p.query else "") if p.scheme in ("http", "https") else url[:120]
