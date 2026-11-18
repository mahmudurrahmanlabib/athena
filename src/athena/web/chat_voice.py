"""Voice for chat (round 6, athena/chat_voice.py): the chat app's read aloud, voice mode and dictation with ElevenLabs.

JSON for signed-in people (the chat app calls these through its bridge, /api/athena/voice/*; the key stays here):
- GET  /api/voice/config      {speak, dictate, provider, voice, model, max_chars, max_clip_seconds, today: {chars,
                              chars_cap, seconds, seconds_cap}}
- POST /api/voice/speak       {text} → audio/mpeg as it arrives (markdown and code taken out, at most 5,000 characters,
                              long text read in pieces). 409 not set up · 429 today's allowance used · 502 ElevenLabs
- POST /api/voice/transcribe  {audio: base64, mime, seconds, language} as JSON, or multipart with a `file` → {text,
                              language, seconds}. Same refusals.
Settings → Connections → Voice, "Voice for chat" (Admins and Leads change it; Viewers see it):
- POST /settings/connections/voice/chat         save the key, voice, models, switches and daily allowances
- POST /settings/connections/voice/chat/test    test the key end to end
- POST /settings/connections/voice/chat/forget  forget the saved key (ELEVENLABS_API_KEY, if set, takes over)
"""

from __future__ import annotations

import base64
import binascii
from collections.abc import Callable
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response, StreamingResponse
from starlette.background import BackgroundTask

from .. import chat_voice as cv
from .. import permissions
from .ui import ICONS

if TYPE_CHECKING:
    from ..identity import Principal
    from ..runtime import Athena

PAGE = "/settings/connections/voice"
# Two icons the section uses (kept here, beside what uses them).
ICONS.setdefault("mic", '<rect x="9" y="2" width="6" height="12" rx="3"/><path d="M19 10v1a7 7 0 0 1-14 0v-1M12 18v4M8 22h8"/>')
ICONS.setdefault("volume", '<path d="M11 5 6 9H2v6h4l5 4z"/><path d="M15.5 8.5a5 5 0 0 1 0 7M19 5a10 10 0 0 1 0 14"/>')
MAX_TEXT_IN = 50_000  # longer than this isn't a reply to read; it's refused before any cleaning


def page_context(athena: Athena, p: Principal) -> dict[str, Any]:
    """The "Voice for chat" section of Settings → Connections → Voice. Never the key: only where it comes from and its
    last four characters."""
    cfg = cv.settings(athena)
    listed = athena.db.kv_get(cv.NS, "voices") or {"voices": [], "error": None}
    voices = list(listed.get("voices") or [])
    if cfg.voice_id and not any(v["id"] == cfg.voice_id for v in voices):
        voices.insert(0, {"id": cfg.voice_id, "name": cfg.voice_name or cfg.voice_id, "category": "", "about": "", "preview_url": None})
    if not cfg.key:
        state, words = "none", "Not set up"
    elif not cfg.can_speak and not cfg.can_dictate:
        state, words = "warn", "Choose a voice" if not cfg.voice_id else "Turned off"
    else:
        state, words = "ok", "On"
    test = athena.db.kv_get(cv.NS, "test")
    return {"state": state, "words": words, "key_from": cfg.key_from, "key_hint": cfg.key_hint, "env_key": cv.ENV_KEY,
            "voice_id": cfg.voice_id, "voice_name": cfg.voice_name, "voices": voices, "voices_error": listed.get("error"),
            "tts_model": cfg.tts_model, "stt_model": cfg.stt_model, "tts_models": cv.TTS_MODELS, "stt_models": cv.STT_MODELS,
            "speak": cfg.speak, "dictation": cfg.dictation, "daily_chars": cfg.daily_chars,
            "daily_minutes": cfg.daily_seconds // 60, "can_edit": permissions.allows(p, "connections"), "test": test, "month": cv.month(athena),
            "updated_at": cfg.updated_at, "saved_key": cfg.key_from == "settings"}


def install(app: FastAPI, athena: Athena, *, require: Callable[..., Principal], admin: Callable[..., Principal],
            check_csrf: Callable[[Any, str], None]) -> None:

    def refused(e: cv.VoiceError) -> JSONResponse:
        return JSONResponse({"detail": e.message, "code": e.code}, status_code=e.status, headers={"Cache-Control": "no-store"})

    async def json_of(request: Request) -> dict[str, Any]:
        try:
            data = await request.json()
        except ValueError as e:
            raise HTTPException(400, "body is not JSON") from e
        if not isinstance(data, dict):
            raise HTTPException(400, "body must be a JSON object")
        return data

    def media(request: Request) -> str:
        return request.headers.get("content-type", "").split(";")[0].strip().lower()

    # ----- the chat app ---------------------------------------------------------------------------------------------

    @app.get("/api/voice/config")
    async def voice_config(p: Principal = Depends(require)) -> JSONResponse:
        return JSONResponse(cv.client_config(athena, p.id), headers={"Cache-Control": "no-store"})

    @app.post("/api/voice/speak", response_model=None)
    async def voice_speak(request: Request, p: Principal = Depends(require)) -> Response:
        if media(request) != "application/json":  # a cross-site form can't send JSON without a preflight
            raise HTTPException(415, "expected Content-Type: application/json")
        text = (await json_of(request)).get("text")
        if not isinstance(text, str) or not text.strip():
            raise HTTPException(400, "send {\"text\": \"…\"}")
        if len(text) > MAX_TEXT_IN:
            raise HTTPException(413, f"at most {MAX_TEXT_IN:,} characters")
        try:
            reading = await cv.speak(athena, p.id, text)
        except cv.VoiceError as e:
            return refused(e)
        return StreamingResponse(reading.audio, media_type="audio/mpeg", background=BackgroundTask(reading.close),
                                 headers={"Cache-Control": "no-store", "X-Athena-Voice-Chars": str(reading.chars),
                                          "X-Accel-Buffering": "no"})

    @app.post("/api/voice/transcribe")
    async def voice_transcribe(request: Request, p: Principal = Depends(require)) -> JSONResponse:
        kind = media(request)
        seconds: Any = None
        language: Any = None
        if kind == "application/json":
            data = await json_of(request)
            raw = str(data.get("audio") or "")
            if raw.startswith("data:"):
                raw = raw.split(",", 1)[-1]
            if len(raw) > cv.MAX_AUDIO_BYTES * 4 // 3 + 8:
                return refused(cv.VoiceError(413, f"A recording can be up to {cv.MAX_AUDIO_BYTES // (1024 * 1024)} MB.", "too_big"))
            try:
                audio = base64.b64decode(raw, validate=True)
            except (binascii.Error, ValueError):
                raise HTTPException(400, "audio is base64") from None
            mime, seconds, language = str(data.get("mime") or ""), data.get("seconds"), data.get("language")
        elif kind == "multipart/form-data":
            form = await request.form()
            upload = form.get("file")
            if upload is None or isinstance(upload, str):
                raise HTTPException(400, "send the recording as the `file` field")
            audio = await upload.read(cv.MAX_AUDIO_BYTES + 1)
            mime = upload.content_type or str(form.get("mime") or "")
            try:
                seconds = float(str(form.get("seconds") or 0)) or None
            except ValueError:
                seconds = None
            language = form.get("language")
        else:
            raise HTTPException(415, "send JSON {audio, mime} or multipart/form-data with a file")
        try:
            heard = await cv.transcribe(athena, p.id, audio, mime, seconds=seconds if isinstance(seconds, (int, float)) else None,
                                        language=str(language) if isinstance(language, str) else None)
        except cv.VoiceError as e:
            return refused(e)
        return JSONResponse(heard, headers={"Cache-Control": "no-store"})

    # ----- Settings → Connections → Voice: "Voice for chat" ----------------------------------------------------------

    async def form_of(request: Request, p: Principal) -> dict[str, str]:
        form = await request.form()
        check_csrf(p, str(form.get("token") or ""))
        return {k: str(v) for k, v in form.items() if isinstance(v, str)}

    def back(done: str = "", error: str = "") -> RedirectResponse:
        query = f"?error={quote(error)}" if error else (f"?done={done}" if done else "")
        return RedirectResponse(f"{PAGE}{query}#chat", status_code=303)

    def number(raw: str, default: int) -> int:
        raw = raw.replace(",", "").strip()
        return int(raw) if raw.isdigit() else default

    @app.post(f"{PAGE}/chat", include_in_schema=False)
    async def chat_voice_save(request: Request, p: Principal = Depends(admin)) -> Response:
        data = await form_of(request, p)
        before = cv.settings(athena)
        listed = athena.db.kv_get(cv.NS, "voices") or {}
        voice_id = data.get("voice_id", "").strip()
        names = {v["id"]: v["name"] for v in listed.get("voices") or []}
        try:
            cfg = cv.save(athena, by=p.id, key=data.get("key", ""), voice_id=voice_id,
                          voice_name=names.get(voice_id) or (before.voice_name if voice_id == before.voice_id else voice_id),
                          tts_model=data.get("tts_model", ""), stt_model=data.get("stt_model", ""),
                          speak=data.get("speak") == "on", dictation=data.get("dictation") == "on",
                          daily_chars=number(data.get("daily_chars", ""), cv.DEFAULT_DAILY_CHARS),
                          daily_minutes=number(data.get("daily_minutes", ""), cv.DEFAULT_DAILY_MINUTES))
        except cv.VoiceError as e:
            return back(error=e.message)
        fresh = await cv.voices(athena, refresh=cfg.key != before.key)
        if not cfg.voice_id and fresh["voices"]:
            # A new key and no voice yet: start with the account's first ready-made voice, so it works straight away.
            first = next((v for v in fresh["voices"] if v["category"] == "premade"), fresh["voices"][0])
            athena.db.kv_set(cv.NS, "settings", {**(athena.db.kv_get(cv.NS, "settings") or {}), "voice_id": first["id"],
                                                 "voice_name": first["name"]})
            return back(done="chat_picked")
        if fresh.get("error"):
            return back(error=f"Saved, but the voices didn't load: {fresh['error']}")
        return back(done="chat_saved")

    @app.post(f"{PAGE}/chat/test", include_in_schema=False)
    async def chat_voice_test(request: Request, p: Principal = Depends(admin)) -> Response:
        await form_of(request, p)
        await cv.test(athena, by=p.id)
        return back(done="chat_tested")

    @app.post(f"{PAGE}/chat/forget", include_in_schema=False)
    async def chat_voice_forget(request: Request, p: Principal = Depends(admin)) -> Response:
        await form_of(request, p)
        cv.forget_key(athena, by=p.id)
        return back(done="chat_forgot")
