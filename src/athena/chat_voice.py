"""Voice for chat (round 6): the team's ElevenLabs reads replies aloud and hears dictation in the chat app.

An Admin sets it on Settings → Connections → Voice ("Voice for chat"): the API key (encrypted with the server key, or
ELEVENLABS_API_KEY from the environment), a voice from the account's voices, the text-to-speech model, and whether
dictation uses ElevenLabs' speech-to-text. The chat app calls Athena's /api/voice/* through its bridge, so the key never
reaches a browser. Each person has a daily allowance (characters read aloud, seconds dictated); usage is counted per
person per day and for the team per month.

ElevenLabs' API, as documented at elevenlabs.io/docs/api-reference (checked 2026-11-17):
- POST /v1/text-to-speech/{voice_id}/stream?output_format=…  JSON {text, model_id, previous_text}  → audio bytes
- POST /v1/speech-to-text  multipart: model_id, file (+ language_code)  → {text, language_code, words, …}
- GET  /v2/voices?page_size=…&next_page_token=…  → {voices: [{voice_id, name, category, preview_url, labels}], has_more,
  next_page_token}
- GET  /v1/user/subscription  → {tier, character_count, character_limit, …}
Every call carries the key in the `xi-api-key` header.
"""

from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import httpx
from sqlalchemy import delete

from .db import KV
from .redact import forget_known, remember

if TYPE_CHECKING:
    from .runtime import Athena

log = logging.getLogger("athena.chat_voice")

NS = "chat_voice"  # kv: "settings", "voices" (the account's voice list, cached), "test" (the last Test)
USAGE = "chat_voice_usage"  # kv: "day:<YYYY-MM-DD>:<person>" and "month:<YYYY-MM>"
ENV_KEY = "ELEVENLABS_API_KEY"
API = os.environ.get("ELEVENLABS_API_URL", "https://api.elevenlabs.io").rstrip("/")
TRANSPORT: httpx.AsyncBaseTransport | None = None  # tests answer for ElevenLabs here

# (id, name, words for the select). ElevenLabs' models page: Flash v2.5 ~100 ms latency at half the price per character,
# 40,000 characters a request; Multilingual v2 the most lifelike, 10,000. Scribe v2 and v3 are the current speech-to-text
# models (the docs no longer list scribe_v1).
TTS_MODELS = (("eleven_flash_v2_5", "Flash v2.5", "fastest, half the price"),
              ("eleven_multilingual_v2", "Multilingual v2", "most natural, a little slower"))
STT_MODELS = (("scribe_v2", "Scribe v2", "accurate, 90+ languages"),
              ("scribe_v3", "Scribe v3", "newest, most accurate"))
OUTPUT_FORMAT = "mp3_44100_64"  # speech at half the bytes of the default 128 kbps, on every plan
MAX_TEXT = 5000  # characters read per request, after the markdown and code are taken out
CHUNK = 1500  # long text goes to ElevenLabs in pieces of about this many characters, split between sentences
MAX_AUDIO_BYTES = 10 * 1024 * 1024
MAX_CLIP_SECONDS = 120  # one dictation; the chat app stops recording here
DEFAULT_DAILY_CHARS = 20_000
DEFAULT_DAILY_MINUTES = 15
VOICES_FRESH = timedelta(minutes=30)
TIMEOUT = httpx.Timeout(60.0, connect=10.0)


class VoiceError(Exception):
    """Something to tell the person, with the HTTP status to answer with."""

    def __init__(self, status: int, message: str, code: str = "voice_error"):
        super().__init__(message)
        self.status, self.message, self.code = status, message, code


@dataclass
class Settings:
    key: str
    key_from: str  # settings | env | ""
    key_hint: str  # ••••last4, never the key
    voice_id: str
    voice_name: str
    tts_model: str
    stt_model: str
    speak: bool
    dictation: bool
    daily_chars: int
    daily_seconds: int
    updated_by: str
    updated_at: str

    @property
    def can_speak(self) -> bool:
        return bool(self.key and self.voice_id and self.speak)

    @property
    def can_dictate(self) -> bool:
        return bool(self.key and self.dictation)


def _now() -> datetime:
    return datetime.now(UTC)


def hint(key: str) -> str:
    return f"••••{key[-4:]}" if key else ""


def settings(athena: Athena) -> Settings:
    row = athena.db.kv_get(NS, "settings") or {}
    key, key_from = "", ""
    if row.get("key"):
        try:
            key, key_from = athena.secret_box.decrypt(str(row["key"])), "settings"
        except Exception:  # the server key changed: as if it weren't set; the page says so
            key = ""
    if not key:
        key = os.environ.get(ENV_KEY, "").strip()
        key_from = "env" if key else ""
    if key:
        remember(key)  # never in a log line or anything the model reads
    tts = str(row.get("tts_model") or "")
    stt = str(row.get("stt_model") or "")
    return Settings(
        key=key, key_from=key_from, key_hint=hint(key), voice_id=str(row.get("voice_id") or ""),
        voice_name=str(row.get("voice_name") or ""),
        tts_model=tts if tts in {m for m, *_ in TTS_MODELS} else TTS_MODELS[0][0],
        stt_model=stt if stt in {m for m, *_ in STT_MODELS} else STT_MODELS[0][0],
        speak=bool(row.get("speak", True)), dictation=bool(row.get("dictation", True)),
        daily_chars=int(row.get("daily_chars") or DEFAULT_DAILY_CHARS),
        daily_seconds=int(row.get("daily_seconds") or DEFAULT_DAILY_MINUTES * 60),
        updated_by=str(row.get("updated_by") or ""), updated_at=str(row.get("updated_at") or ""))


def save(athena: Athena, *, by: str, key: str = "", voice_id: str = "", voice_name: str = "", tts_model: str = "",
         stt_model: str = "", speak: bool = True, dictation: bool = True, daily_chars: int = DEFAULT_DAILY_CHARS,
         daily_minutes: int = DEFAULT_DAILY_MINUTES) -> Settings:
    """An Admin's choices. An empty key keeps the saved one (or the environment's)."""
    key = "".join(str(key or "").split())
    if key and len(key) < 20:
        raise VoiceError(400, "That doesn't look like an ElevenLabs API key: copy it again from ElevenLabs → Developers → API keys.")
    if tts_model not in {m for m, *_ in TTS_MODELS}:
        raise VoiceError(400, "Choose one of the listed text-to-speech models.")
    if stt_model not in {m for m, *_ in STT_MODELS}:
        raise VoiceError(400, "Choose one of the listed speech-to-text models.")
    if not 500 <= daily_chars <= 1_000_000:
        raise VoiceError(400, "Characters a day is between 500 and 1,000,000.")
    if not 1 <= daily_minutes <= 600:
        raise VoiceError(400, "Dictation minutes a day is between 1 and 600.")
    row = dict(athena.db.kv_get(NS, "settings") or {})
    before = {k: row.get(k) for k in ("voice_id", "tts_model", "stt_model", "speak", "dictation", "daily_chars", "daily_seconds")}
    if key:
        row["key"] = athena.secret_box.encrypt(key)
        remember(key)
    elif not row.get("key") and not os.environ.get(ENV_KEY, "").strip():
        raise VoiceError(400, "Paste the ElevenLabs API key.")
    row.update(voice_id=voice_id.strip()[:64], voice_name=voice_name.strip()[:120], tts_model=tts_model, stt_model=stt_model,
               speak=bool(speak), dictation=bool(dictation), daily_chars=int(daily_chars), daily_seconds=int(daily_minutes) * 60,
               updated_by=by, updated_at=_now().isoformat(timespec="seconds"))
    athena.db.kv_set(NS, "settings", row)
    if key:
        athena.db.kv_set(NS, "voices", None)  # another account's voices
        athena.db.kv_set(NS, "test", None)
    changed = sorted(k for k, v in before.items() if v != row.get(k))
    athena.db.audit(athena.config.organization_id, by, "chat_voice.settings", key_changed=bool(key), changed=changed)
    return settings(athena)


def forget_key(athena: Athena, *, by: str) -> None:
    row = dict(athena.db.kv_get(NS, "settings") or {})
    if row.pop("key", None) is None:
        return
    athena.db.kv_set(NS, "settings", row)
    athena.db.kv_set(NS, "voices", None)
    athena.db.kv_set(NS, "test", None)
    athena.db.audit(athena.config.organization_id, by, "chat_voice.key_forgotten")


# ----- ElevenLabs ----------------------------------------------------------------------------------------------------


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url=API, timeout=TIMEOUT, transport=TRANSPORT, follow_redirects=False,
                             headers={"User-Agent": "Athena-Support/0.2"})


def _why(r: httpx.Response, body: bytes | None = None) -> str:
    """ElevenLabs' own words for a refusal ({"detail": {"status", "message"}} or a validation list), else the status."""
    try:
        detail = json.loads(body if body is not None else r.content).get("detail")
    except Exception:
        detail = None
    if isinstance(detail, dict):
        words = str(detail.get("message") or detail.get("status") or "")
    elif isinstance(detail, list) and detail and isinstance(detail[0], dict):
        words = str(detail[0].get("msg") or "")
    else:
        words = str(detail or "")
    return forget_known(words)[:240]


def _refusal(r: httpx.Response, body: bytes | None = None) -> VoiceError:
    why = _why(r, body)
    if r.status_code == 401:
        return VoiceError(502, f"ElevenLabs refused the team's API key{': ' + why if why else ''}. An Admin can check it on "
                               "Settings → Connections → Voice.", "elevenlabs_key")
    if r.status_code == 429:
        return VoiceError(503, "ElevenLabs is busy or the team's plan has run out for now. Try again in a little while.",
                          "elevenlabs_busy")
    return VoiceError(502, f"ElevenLabs answered {r.status_code}{': ' + why if why else ''}.", "elevenlabs_error")


async def voices(athena: Athena, *, refresh: bool = False) -> dict[str, Any]:
    """The account's voices for the Settings select: {voices: [...], fetched_at, error}. Kept for half an hour."""
    cached = athena.db.kv_get(NS, "voices")
    if cached and not refresh:
        try:
            if _now() - datetime.fromisoformat(cached["fetched_at"]) < VOICES_FRESH:
                return cached
        except (KeyError, ValueError, TypeError):
            pass
    cfg = settings(athena)
    if not cfg.key:
        return {"voices": [], "fetched_at": None, "error": None}
    out: list[dict[str, Any]] = []
    token: str | None = None
    error = None
    try:
        async with _client() as http:
            for _ in range(3):  # up to 300 voices
                params: dict[str, Any] = {"page_size": 100, "include_total_count": "false"}
                if token:
                    params["next_page_token"] = token
                r = await http.get("/v2/voices", params=params, headers={"xi-api-key": cfg.key})
                if r.status_code != 200:
                    raise _refusal(r)
                data = r.json()
                for v in data.get("voices") or []:
                    if not v.get("voice_id"):
                        continue
                    labels = v.get("labels") or {}
                    about = ", ".join(str(labels[k]) for k in ("accent", "gender", "age", "descriptive", "use_case") if labels.get(k))
                    out.append({"id": str(v["voice_id"]), "name": str(v.get("name") or v["voice_id"])[:80],
                                "category": str(v.get("category") or ""), "about": about[:120],
                                "preview_url": v.get("preview_url") if str(v.get("preview_url") or "").startswith("https://") else None})
                token = data.get("next_page_token")
                if not data.get("has_more") or not token:
                    break
    except VoiceError as e:
        error = e.message
    except (httpx.HTTPError, ValueError) as e:
        error = f"Couldn't reach ElevenLabs ({type(e).__name__})."
    result = {"voices": out, "fetched_at": _now().isoformat(timespec="seconds"), "error": error}
    if error is None or not cached:
        athena.db.kv_set(NS, "voices", result)
    return result if error is None or not cached else {**cached, "error": error}


async def test(athena: Athena, *, by: str) -> dict[str, Any]:
    """Test the key end to end: the voices list, the plan (when the key may read it), a two-word reading with the chosen
    voice and model, and that reading transcribed back when dictation is on. Costs a handful of characters."""
    cfg = settings(athena)
    checks: list[tuple[str, str]] = []
    ok = True
    if not cfg.key:
        result = {"ok": False, "checks": [("bad", "No API key yet: paste one and save.")], "checked_at": _now().isoformat(timespec="seconds")}
        athena.db.kv_set(NS, "test", result)
        return result
    try:
        listed = await voices(athena, refresh=True)
        if listed.get("error"):
            raise VoiceError(502, listed["error"])
        checks.append(("ok", f"ElevenLabs accepted the key · {len(listed['voices'])} voice{'s' if len(listed['voices']) != 1 else ''} on the account"))
        async with _client() as http:
            r = await http.get("/v1/user/subscription", headers={"xi-api-key": cfg.key})
            if r.status_code == 200:
                sub = r.json()
                used, limit = sub.get("character_count"), sub.get("character_limit")
                plan = str(sub.get("tier") or "").replace("_", " ")
                words = f"{plan.capitalize()} plan" if plan else "Plan"
                if isinstance(used, int) and isinstance(limit, int):
                    words += f" · {used:,} of {limit:,} characters used this period"
                checks.append(("ok", words))
            else:
                checks.append(("wait", "The key can't read the plan (that permission is off); everything else still works."))
            if not cfg.voice_id:
                checks.append(("bad", "Choose a voice, then save."))
                ok = False
            else:
                r = await http.post(f"/v1/text-to-speech/{cfg.voice_id}", params={"output_format": OUTPUT_FORMAT},
                                    headers={"xi-api-key": cfg.key}, json={"text": "Hello from Athena.", "model_id": cfg.tts_model})
                if r.status_code != 200 or not r.content:
                    raise _refusal(r)
                checks.append(("ok", f"Read a sample with {cfg.voice_name or cfg.voice_id} on {dict((m, n) for m, n, _ in TTS_MODELS)[cfg.tts_model]}"))
                if cfg.dictation:
                    heard = await _stt(http, cfg, r.content, "audio/mpeg", None)
                    text = str(heard.get("text") or "").strip()
                    checks.append(("ok" if text else "warn", f"Speech-to-text heard it back: “{text[:60]}”" if text else
                                   "Speech-to-text answered, but heard nothing in the sample."))
    except VoiceError as e:
        checks.append(("bad", e.message))
        ok = False
    except httpx.HTTPError as e:
        checks.append(("bad", f"Couldn't reach ElevenLabs ({type(e).__name__})."))
        ok = False
    result = {"ok": ok, "checks": checks, "checked_at": _now().isoformat(timespec="seconds")}
    athena.db.kv_set(NS, "test", result)
    athena.db.audit(athena.config.organization_id, by, "chat_voice.test", ok=ok)
    return result


# ----- what is read: plain sentences, in pieces ------------------------------------------------------------------------

_FENCE = re.compile(r"```.*?(?:```|$)", re.S)
_SENTENCE = re.compile(r"(?<=[.!?…])\s+")


def clean(text: str) -> str:
    """Markdown as plain sentences: code blocks are skipped, links read as their words, addresses as "a link"."""
    t = _FENCE.sub(" (code omitted) ", str(text or ""))
    t = re.sub(r"`([^`]+)`", r"\1", t)
    t = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r"\1", t)
    t = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", t)
    t = re.sub(r"https?://\S+?(?=[.,;:!?)]*(?:\s|$))", "a link", t)
    t = re.sub(r"<[^>]{1,200}>", " ", t)
    t = re.sub(r"^\s{0,3}(?:#{1,6}|[-*+]|\d+[.)])\s+", "", t, flags=re.M)
    t = re.sub(r"^\s*\|?[-:| ]{3,}\|?\s*$", " ", t, flags=re.M)  # a table's rule line
    t = re.sub(r"[*_~>|#]", " ", t)
    # Each line (a list item, a heading, a table row) reads as its own sentence.
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in t.splitlines()]
    t = " ".join(line if line[-1] in ".!?:;,…" else f"{line}." for line in lines if line)
    return re.sub(r"\s+", " ", t).strip()


def pieces(text: str, size: int = CHUNK) -> list[str]:
    """Sentences grouped into pieces of at most `size` characters (a longer sentence is split between words)."""
    out: list[str] = []
    current = ""
    for sentence in _SENTENCE.split(text):
        while len(sentence) > size:
            cut = sentence.rfind(" ", 0, size)
            cut = cut if cut > size // 2 else size
            head, sentence = sentence[:cut].strip(), sentence[cut:].strip()
            if current:
                out.append(current)
                current = ""
            out.append(head)
        if current and len(current) + 1 + len(sentence) > size:
            out.append(current)
            current = sentence
        else:
            current = f"{current} {sentence}".strip()
    if current:
        out.append(current)
    return [p for p in out if p]


def capped(text: str, limit: int = MAX_TEXT) -> str:
    """At most `limit` characters, ending on a sentence when one ends near the cut."""
    if len(text) <= limit:
        return text
    cut = max(text.rfind(m, 0, limit) for m in (". ", "! ", "? "))
    return text[: cut + 1] if cut > limit * 0.6 else text[:limit]


# ----- usage: each person's day, the team's month ----------------------------------------------------------------------


def _day(when: datetime | None = None) -> str:
    return (when or _now()).strftime("%Y-%m-%d")


def _month(when: datetime | None = None) -> str:
    return (when or _now()).strftime("%Y-%m")


def used_today(athena: Athena, person: str) -> dict[str, int]:
    row = athena.db.kv_get(USAGE, f"day:{_day()}:{person}") or {}
    return {"chars": int(row.get("chars") or 0), "seconds": int(round(float(row.get("seconds") or 0)))}


def month(athena: Athena, when: datetime | None = None) -> dict[str, Any]:
    row = athena.db.kv_get(USAGE, f"month:{_month(when)}") or {}
    return {"chars": int(row.get("chars") or 0), "seconds": int(round(float(row.get("seconds") or 0))),
            "readings": int(row.get("readings") or 0), "dictations": int(row.get("dictations") or 0),
            "people": len(row.get("people") or [])}


def _count(athena: Athena, person: str, *, chars: int = 0, seconds: float = 0.0) -> None:
    today, this_month = f"day:{_day()}:{person}", f"month:{_month()}"
    with athena.db.session() as s:
        for key in (today, this_month):
            row = s.get(KV, (USAGE, key))
            value = dict(row.value or {}) if row else {}
            value["chars"] = int(value.get("chars") or 0) + chars
            value["seconds"] = round(float(value.get("seconds") or 0) + seconds, 1)
            if key == this_month:
                value["readings" if chars else "dictations"] = int(value.get("readings" if chars else "dictations") or 0) + 1
                people = list(value.get("people") or [])
                if person not in people and len(people) < 1000:
                    people.append(person)
                value["people"] = people
            if row is None:
                s.add(KV(namespace=USAGE, key=key, value=value))
                if key == today:  # a new day: forget each person's days from before last month
                    old = f"day:{_day(_now() - timedelta(days=40))}"
                    s.execute(delete(KV).where(KV.namespace == USAGE, KV.key.like("day:%"), KV.key < old))
            else:
                row.value = value


def allowance(athena: Athena, person: str, cfg: Settings | None = None) -> dict[str, int]:
    cfg = cfg or settings(athena)
    used = used_today(athena, person)
    return {"chars": used["chars"], "chars_cap": cfg.daily_chars, "seconds": used["seconds"], "seconds_cap": cfg.daily_seconds}


def client_config(athena: Athena, person: str) -> dict[str, Any]:
    """GET /api/voice/config: what the chat app may use, words first, never the key."""
    cfg = settings(athena)
    return {"speak": cfg.can_speak, "dictate": cfg.can_dictate, "provider": "ElevenLabs" if cfg.key else None,
            "voice": (cfg.voice_name or None) if cfg.can_speak else None,
            "model": cfg.tts_model if cfg.can_speak else None, "max_chars": MAX_TEXT, "max_clip_seconds": MAX_CLIP_SECONDS,
            "today": allowance(athena, person, cfg)}


# ----- reading aloud ----------------------------------------------------------------------------------------------------


@dataclass
class Reading:
    """Audio on its way from ElevenLabs: iterate `audio`; `close` ends it early (the person stopped listening)."""

    audio: AsyncIterator[bytes]
    chars: int
    close: Callable[[], Awaitable[None]]


async def speak(athena: Athena, person: str, text: str) -> Reading:
    """The reading of `text` as it arrives. Refusals (not set up, today's allowance, ElevenLabs saying no to the first
    piece) come before the first byte, as VoiceError, so the answer can still be a JSON error."""
    cfg = settings(athena)
    if not cfg.can_speak:
        raise VoiceError(409, "Reading aloud with ElevenLabs isn't set up. An Admin sets it on Settings → Connections → Voice.",
                         "voice_off")
    plain = capped(clean(text))
    if not plain:
        raise VoiceError(400, "There's nothing to read in that text.", "nothing_to_read")
    used = used_today(athena, person)["chars"]
    if used + len(plain) > cfg.daily_chars:
        left = max(0, cfg.daily_chars - used)
        raise VoiceError(429, f"You've used today's read-aloud allowance ({cfg.daily_chars:,} characters"
                              f"{f'; {left:,} left' if left else ''}). It starts again at midnight UTC; until then "
                              "replies are read by your browser's voice.", "daily_cap")
    parts = pieces(plain)
    http = _client()
    open_: list[httpx.Response] = []

    async def close() -> None:
        for r in open_:
            await r.aclose()
        await http.aclose()

    try:
        open_.append(await _open(http, cfg, parts[0], None))
    except BaseException:
        await close()
        raise
    _count(athena, person, chars=len(plain))

    async def audio() -> AsyncIterator[bytes]:
        try:
            async for chunk in open_[0].aiter_bytes():
                yield chunk
            previous = parts[0]
            for part in parts[1:]:
                try:
                    open_.append(await _open(http, cfg, part, previous))
                except VoiceError as e:
                    log.warning("ElevenLabs stopped reading part way: %s", e.message)
                    return
                async for chunk in open_[-1].aiter_bytes():
                    yield chunk
                previous = part
        except httpx.HTTPError as e:
            log.warning("ElevenLabs stream broke off: %s", type(e).__name__)
        finally:
            await close()

    return Reading(audio(), len(plain), close)


async def _open(http: httpx.AsyncClient, cfg: Settings, text: str, previous: str | None) -> httpx.Response:
    body: dict[str, Any] = {"text": text, "model_id": cfg.tts_model}
    if previous:
        body["previous_text"] = previous[-500:]  # keeps the intonation flowing from one piece to the next
    request = http.build_request("POST", f"/v1/text-to-speech/{cfg.voice_id}/stream", params={"output_format": OUTPUT_FORMAT},
                                 headers={"xi-api-key": cfg.key, "Accept": "audio/mpeg"}, json=body)
    try:
        r = await http.send(request, stream=True)
    except httpx.HTTPError as e:
        raise VoiceError(502, f"Couldn't reach ElevenLabs ({type(e).__name__}).", "elevenlabs_unreachable") from e
    if r.status_code != 200:
        body_bytes = await r.aread()
        await r.aclose()
        raise _refusal(r, body_bytes)
    return r


# ----- dictation -------------------------------------------------------------------------------------------------------

AUDIO_TYPES = {"audio/webm": "webm", "audio/ogg": "ogg", "audio/mp4": "m4a", "audio/mpeg": "mp3", "audio/wav": "wav",
               "audio/x-wav": "wav", "audio/aac": "aac", "video/webm": "webm"}


async def transcribe(athena: Athena, person: str, audio: bytes, mime: str, *, seconds: float | None = None,
                     language: str | None = None) -> dict[str, Any]:
    """{text, language, seconds} for a recording from the chat app (MediaRecorder: webm or ogg with Opus, or mp4)."""
    cfg = settings(athena)
    if not cfg.can_dictate:
        raise VoiceError(409, "Dictation with ElevenLabs isn't set up. An Admin sets it on Settings → Connections → Voice.",
                         "voice_off")
    base = (mime or "").split(";")[0].strip().lower()
    if base not in AUDIO_TYPES:
        raise VoiceError(415, "Send the recording as webm, ogg, mp4, mp3 or wav audio.", "audio_type")
    if not audio:
        raise VoiceError(400, "The recording is empty.", "empty")
    if len(audio) > MAX_AUDIO_BYTES:
        raise VoiceError(413, f"A recording can be up to {MAX_AUDIO_BYTES // (1024 * 1024)} MB.", "too_big")
    claimed = min(float(seconds), MAX_CLIP_SECONDS) if isinstance(seconds, (int, float)) and seconds > 0 else None
    used = used_today(athena, person)["seconds"]
    if used + (claimed or 1) > cfg.daily_seconds:
        raise VoiceError(429, f"You've used today's dictation allowance ({cfg.daily_seconds // 60} minutes). It starts again at "
                              "midnight UTC; until then your browser's own dictation is used where it can.", "daily_cap")
    lang = (language or "").split("-")[0].strip().lower()
    async with _client() as http:
        try:
            data = await _stt(http, cfg, audio, base, lang if re.fullmatch(r"[a-z]{2,3}", lang) else None)
        except httpx.HTTPError as e:
            raise VoiceError(502, f"Couldn't reach ElevenLabs ({type(e).__name__}).", "elevenlabs_unreachable") from e
    took = data.get("audio_duration_secs")
    heard = float(took) if isinstance(took, (int, float)) and took > 0 else claimed or max(1.0, len(audio) / 16_000)
    _count(athena, person, seconds=heard)
    return {"text": str(data.get("text") or "").strip(), "language": data.get("language_code"), "seconds": round(heard, 1)}


async def _stt(http: httpx.AsyncClient, cfg: Settings, audio: bytes, mime: str, language: str | None) -> dict[str, Any]:
    fields = {"model_id": cfg.stt_model, "tag_audio_events": "false"}
    if language:
        fields["language_code"] = language
    r = await http.post("/v1/speech-to-text", headers={"xi-api-key": cfg.key}, data=fields,
                        files={"file": (f"dictation.{AUDIO_TYPES.get(mime, 'webm')}", audio, mime)})
    if r.status_code != 200:
        raise _refusal(r)
    data = r.json()
    if isinstance(data.get("transcripts"), list):  # a multichannel answer: one channel here
        data = (data["transcripts"] or [{}])[0]
    return data
