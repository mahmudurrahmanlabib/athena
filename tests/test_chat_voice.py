"""Voice for chat (round 6, athena/chat_voice.py and web/chat_voice.py): the chat app's read aloud, voice mode and
dictation with the team's ElevenLabs, through Athena. ElevenLabs is faked with httpx.MockTransport; no real key here."""

from __future__ import annotations

import base64
import json
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import httpx
import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from sqlalchemy import select

from athena import chat_voice as cv
from athena.db import AuditEvent
from athena.identity import CLI
from athena.runtime import Athena
from athena.web.app import create_app

from conftest import FakeClient, make_config

FAST = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
GOOD = "correct horse battery staple"
KEY = "sk_" + "a1b2c3d4" * 6  # what an ElevenLabs key looks like; never a real one
VOICES = [{"voice_id": "v-rachel", "name": "Rachel", "category": "premade", "preview_url": "https://storage.example/rachel.mp3",
           "labels": {"accent": "american", "gender": "female", "descriptive": "calm"}},
          {"voice_id": "v-own", "name": "Our support voice", "category": "cloned", "preview_url": None, "labels": {}}]


class ElevenLabs:
    """ElevenLabs' API as documented: TTS stream, speech-to-text, voices, subscription. Records every request."""

    def __init__(self) -> None:
        self.calls: list[httpx.Request] = []
        self.refuse: int | None = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        if request.headers.get("xi-api-key") != KEY or self.refuse == 401:
            return httpx.Response(401, json={"detail": {"status": "invalid_api_key", "message": "Invalid API key"}})
        path = request.url.path
        if path == "/v2/voices":
            return httpx.Response(200, json={"voices": VOICES, "has_more": False, "total_count": 2, "next_page_token": None})
        if path == "/v1/user/subscription":
            return httpx.Response(200, json={"tier": "creator", "character_count": 1200, "character_limit": 100000})
        if path.startswith("/v1/text-to-speech/"):
            if self.refuse:
                return httpx.Response(self.refuse, json={"detail": {"status": "busy", "message": "Too many concurrent requests"}})
            body = json.loads(request.content)
            return httpx.Response(200, content=b"ID3" + body["text"][:20].encode(), headers={"Content-Type": "audio/mpeg"})
        if path == "/v1/speech-to-text":
            return httpx.Response(200, json={"language_code": "en", "language_probability": 0.98, "text": "Restart the queue worker",
                                             "words": [], "audio_duration_secs": 2.5})
        return httpx.Response(404, json={"detail": "Not Found"})

    def tts(self) -> list[httpx.Request]:
        return [c for c in self.calls if c.url.path.startswith("/v1/text-to-speech/")]


@pytest.fixture
def eleven(monkeypatch) -> ElevenLabs:
    fake = ElevenLabs()
    monkeypatch.setattr(cv, "TRANSPORT", httpx.MockTransport(fake))
    monkeypatch.delenv(cv.ENV_KEY, raising=False)
    return fake


def build(tmp_path, monkeypatch) -> Athena:
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    athena = Athena(make_config(tmp_path, features={"accounts": True, "connector_store": True}), client=FakeClient([]))
    athena.accounts.hasher = FAST  # type: ignore[union-attr]
    return athena


@contextmanager
def signed_in(athena: Athena, email: str = "ada@example.com", role: str = "admin") -> Iterator[TestClient]:
    if athena.accounts.by_email(email) is None:
        user, temp = athena.accounts.create(email=email, role=role, name=email.split("@")[0].title(), by=CLI)
        athena.accounts.change_password(user.id, temp, GOOD)
    with TestClient(create_app(athena, run_loop=False)) as c:
        r = c.post("/login", data={"email": email, "password": GOOD}, follow_redirects=False)
        assert r.status_code == 303, r.text
        yield c


def set_up(athena: Athena, **changes: Any) -> None:
    settings = {"key": KEY, "voice_id": "v-rachel", "voice_name": "Rachel", "tts_model": "eleven_flash_v2_5",
                "stt_model": "scribe_v2", "speak": True, "dictation": True, "daily_chars": 20_000, "daily_minutes": 15, **changes}
    cv.save(athena, by="test", **settings)


def csrf(c: TestClient) -> str:
    return c.get("/settings/connections/voice").text.split('name="token" value="')[1].split('"')[0]


# ----- the chat app's API ---------------------------------------------------------------------------------------------


def test_config_says_whats_on_and_never_the_key(tmp_path, monkeypatch, eleven):
    athena = build(tmp_path, monkeypatch)
    with signed_in(athena, role="engineer") as c:
        assert c.get("/api/voice/config").json()["speak"] is False
        set_up(athena)
        got = c.get("/api/voice/config")
        assert got.status_code == 200 and got.headers["cache-control"] == "no-store"
        body = got.json()
        assert body["speak"] is True and body["dictate"] is True and body["voice"] == "Rachel" and body["provider"] == "ElevenLabs"
        assert body["today"] == {"chars": 0, "chars_cap": 20_000, "seconds": 0, "seconds_cap": 900}
        assert KEY not in got.text and KEY[-4:] not in got.text


def test_signed_in_people_only(tmp_path, monkeypatch, eleven):
    athena = build(tmp_path, monkeypatch)
    set_up(athena)
    with TestClient(create_app(athena, run_loop=False)) as c:
        assert c.get("/api/voice/config").status_code == 401
        assert c.post("/api/voice/speak", json={"text": "Hello"}).status_code == 401
        assert c.post("/api/voice/transcribe", json={"audio": "AAAA", "mime": "audio/webm"}).status_code == 401
    assert eleven.calls == []


def test_speak_streams_elevenlabs_audio_without_the_markdown(tmp_path, monkeypatch, eleven):
    athena = build(tmp_path, monkeypatch)
    set_up(athena)
    with signed_in(athena, role="engineer") as c:
        reply = "## Fix\nRestart the **queue** worker.\n```bash\nsystemctl restart worker\n```\nSee [the guide](https://docs.example/q)."
        got = c.post("/api/voice/speak", json={"text": reply})
        assert got.status_code == 200 and got.headers["content-type"] == "audio/mpeg"
        assert got.headers["cache-control"] == "no-store" and got.content.startswith(b"ID3")
        sent = eleven.tts()[0]
        assert sent.url.path == "/v1/text-to-speech/v-rachel/stream" and sent.url.params["output_format"] == "mp3_44100_64"
        assert sent.headers["xi-api-key"] == KEY
        body = json.loads(sent.content)
        assert body["model_id"] == "eleven_flash_v2_5"
        assert body["text"] == "Fix. Restart the queue worker. (code omitted). See the guide."
        assert "systemctl" not in body["text"] and "https://" not in body["text"] and "*" not in body["text"]
        used = int(got.headers["x-athena-voice-chars"])
        assert c.get("/api/voice/config").json()["today"]["chars"] == used == len(body["text"])
    assert cv.month(athena)["chars"] == used and cv.month(athena)["readings"] == 1 and cv.month(athena)["people"] == 1


def test_long_text_is_read_in_pieces_one_stream_and_capped(tmp_path, monkeypatch, eleven):
    athena = build(tmp_path, monkeypatch)
    set_up(athena)
    sentence = "This sentence is about forty-five characters. "
    with signed_in(athena) as c:
        got = c.post("/api/voice/speak", json={"text": sentence * 300})  # ~14,000 characters
        assert got.status_code == 200
        calls = eleven.tts()
        assert len(calls) == 4  # 5,000 characters at most, in pieces of at most 1,500
        texts = [json.loads(r.content)["text"] for r in calls]
        assert all(len(t) <= cv.CHUNK for t in texts) and sum(len(t) for t in texts) <= cv.MAX_TEXT
        assert all(t.endswith(".") for t in texts)  # split between sentences
        assert "previous_text" not in json.loads(calls[0].content) and json.loads(calls[1].content)["previous_text"]
        assert got.content.count(b"ID3") == 4  # one stream, every piece in order
        assert int(got.headers["x-athena-voice-chars"]) <= cv.MAX_TEXT
        assert c.post("/api/voice/speak", json={"text": "x" * 60_000}).status_code == 413
        assert c.post("/api/voice/speak", json={"text": "```\nonly code\n```"}).status_code == 200  # "(code omitted)."
        assert c.post("/api/voice/speak", json={"text": "  "}).status_code == 400


def test_the_daily_read_aloud_allowance_says_so_in_words(tmp_path, monkeypatch, eleven):
    athena = build(tmp_path, monkeypatch)
    set_up(athena, daily_chars=500)
    with signed_in(athena, role="engineer") as c:
        assert c.post("/api/voice/speak", json={"text": "a" * 300 + "."}).status_code == 200
        over = c.post("/api/voice/speak", json={"text": "b" * 300 + "."})
        assert over.status_code == 429 and over.json()["code"] == "daily_cap"
        assert "today's read-aloud allowance (500 characters; 199 left)" in over.json()["detail"]
        assert "browser's voice" in over.json()["detail"]
        assert len(eleven.tts()) == 1  # the refused one never reached ElevenLabs
    with signed_in(athena, "bo@example.com", role="engineer") as c:  # each person has their own day
        assert c.post("/api/voice/speak", json={"text": "b" * 300 + "."}).status_code == 200


def test_not_set_up_or_switched_off_is_409(tmp_path, monkeypatch, eleven):
    athena = build(tmp_path, monkeypatch)
    with signed_in(athena) as c:
        off = c.post("/api/voice/speak", json={"text": "Hello."})
        assert off.status_code == 409 and "Settings → Connections → Voice" in off.json()["detail"]
        set_up(athena, speak=False, dictation=False)
        assert c.post("/api/voice/speak", json={"text": "Hello."}).status_code == 409
        clip = base64.b64encode(b"\x1aE\xdf\xa3webm").decode()
        assert c.post("/api/voice/transcribe", json={"audio": clip, "mime": "audio/webm"}).status_code == 409
    assert eleven.calls == []


def test_elevenlabs_refusing_is_a_502_in_words_without_the_key(tmp_path, monkeypatch, eleven):
    athena = build(tmp_path, monkeypatch)
    set_up(athena)
    eleven.refuse = 401
    with signed_in(athena) as c:
        got = c.post("/api/voice/speak", json={"text": "Hello there."})
        assert got.status_code == 502 and "refused the team's API key: Invalid API key" in got.json()["detail"]
        assert KEY not in got.text
        eleven.refuse = 429
        busy = c.post("/api/voice/speak", json={"text": "Hello there."})
        assert busy.status_code == 503 and busy.json()["code"] == "elevenlabs_busy"
    assert cv.month(athena)["chars"] == 0  # nothing read, nothing counted


def test_transcribe_returns_the_words_from_json_or_a_file(tmp_path, monkeypatch, eleven):
    athena = build(tmp_path, monkeypatch)
    set_up(athena)
    audio = b"\x1aE\xdf\xa3" + b"opus" * 400
    with signed_in(athena, role="engineer") as c:
        got = c.post("/api/voice/transcribe", json={"audio": base64.b64encode(audio).decode(), "mime": "audio/webm;codecs=opus",
                                                     "seconds": 2.4, "language": "en-GB"})
        assert got.status_code == 200 and got.json() == {"text": "Restart the queue worker", "language": "en", "seconds": 2.5}
        sent = eleven.calls[-1]
        assert sent.url.path == "/v1/speech-to-text" and sent.headers["xi-api-key"] == KEY
        assert sent.headers["content-type"].startswith("multipart/form-data")
        form = sent.content
        assert b'name="model_id"\r\n\r\nscribe_v2' in form and b'name="language_code"\r\n\r\nen' in form
        assert b'name="file"; filename="dictation.webm"' in form and audio in form
        as_file = c.post("/api/voice/transcribe", files={"file": ("clip.ogg", audio, "audio/ogg")}, data={"seconds": "2"})
        assert as_file.status_code == 200 and as_file.json()["text"] == "Restart the queue worker"
        assert b'filename="dictation.ogg"' in eleven.calls[-1].content
        today = c.get("/api/voice/config").json()["today"]
        assert today["seconds"] == 5  # ElevenLabs' own audio_duration_secs, twice
        bad = c.post("/api/voice/transcribe", json={"audio": base64.b64encode(b"x").decode(), "mime": "text/plain"})
        assert bad.status_code == 415
        assert c.post("/api/voice/transcribe", json={"audio": "not base64!", "mime": "audio/webm"}).status_code == 400
        assert c.post("/api/voice/transcribe", content=b"raw", headers={"content-type": "audio/webm"}).status_code == 415
    assert cv.month(athena)["dictations"] == 2


def test_the_daily_dictation_allowance(tmp_path, monkeypatch, eleven):
    athena = build(tmp_path, monkeypatch)
    set_up(athena, daily_minutes=1)
    clip = base64.b64encode(b"\x1aE\xdf\xa3audio").decode()
    with signed_in(athena) as c:
        for _ in range(23):  # 2.5 seconds each, as ElevenLabs measured
            assert c.post("/api/voice/transcribe", json={"audio": clip, "mime": "audio/webm", "seconds": 2}).status_code == 200
        over = c.post("/api/voice/transcribe", json={"audio": clip, "mime": "audio/webm", "seconds": 5})
        assert over.status_code == 429 and "today's dictation allowance (1 minutes)" in over.json()["detail"]


# ----- Settings → Connections → Voice: "Voice for chat" ---------------------------------------------------------------


def test_admins_save_it_the_key_is_encrypted_and_never_shown(tmp_path, monkeypatch, eleven):
    athena = build(tmp_path, monkeypatch)
    with signed_in(athena) as c:
        page = c.get("/settings/connections/voice").text
        assert "Voice for chat" in page and "Paste it here" in page and "Not set up" in page
        token = csrf(c)
        r = c.post("/settings/connections/voice/chat", data={"token": token, "key": f"  {KEY}\n", "voice_id": "", "tts_model": "eleven_flash_v2_5",
                                                             "stt_model": "scribe_v2", "speak": "on", "dictation": "on",
                                                             "daily_chars": "20,000", "daily_minutes": "15"}, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/settings/connections/voice?done=chat_picked#chat"
        row = athena.db.kv_get(cv.NS, "settings")
        assert row["key"].startswith("f1:") and KEY not in json.dumps(row)
        assert athena.secret_box.decrypt(row["key"]) == KEY
        assert row["voice_id"] == "v-rachel" and row["voice_name"] == "Rachel"  # started on the first ready-made voice
        page = c.get("/settings/connections/voice").text
        assert KEY not in page and f"••••{KEY[-4:]} · saved, encrypted" in page
        assert 'data-preview="https://storage.example/rachel.mp3"' in page and "Our support voice" in page
        assert "Saved. Athena started you on the account" in c.get("/settings/connections/voice?done=chat_picked").text
        # An empty key keeps the saved one; the voice and model change.
        r = c.post("/settings/connections/voice/chat", data={"token": token, "key": "", "voice_id": "v-own", "tts_model": "eleven_multilingual_v2",
                                                             "stt_model": "scribe_v3", "speak": "on", "daily_chars": "5000",
                                                             "daily_minutes": "10"}, follow_redirects=False)
        assert r.headers["location"].endswith("done=chat_saved#chat")
        cfg = cv.settings(athena)
        assert (cfg.key, cfg.voice_id, cfg.voice_name, cfg.tts_model, cfg.stt_model) == (KEY, "v-own", "Our support voice", "eleven_multilingual_v2", "scribe_v3")
        assert cfg.dictation is False and cfg.daily_chars == 5000 and cfg.daily_seconds == 600
        bad = c.post("/settings/connections/voice/chat", data={"token": token, "voice_id": "v-own", "tts_model": "eleven_v9",
                                                               "stt_model": "scribe_v2"}, follow_redirects=False)
        assert "error=" in bad.headers["location"]
    with athena.db.session() as s:
        audits = [(a.action, a.detail) for a in s.scalars(select(AuditEvent).where(AuditEvent.action.like("chat_voice.%")))]
    assert [a for a, _ in audits] == ["chat_voice.settings", "chat_voice.settings"]
    assert audits[0][1]["key_changed"] is True and audits[1][1]["key_changed"] is False
    assert KEY not in json.dumps([d for _, d in audits])


def test_only_admins_and_leads_change_it(tmp_path, monkeypatch, eleven):
    athena = build(tmp_path, monkeypatch)
    set_up(athena)
    with signed_in(athena, "op@example.com", role="viewer") as c:  # a Viewer sees it, changes nothing
        page = c.get("/settings/connections/voice").text
        assert "Only Admins and Leads change the team&#39;s voice." in page or "Only Admins and Leads change the team's voice." in page
        assert 'id="cv-key" name="key"' in page and "disabled" in page.split('id="cv-key"')[1].split(">")[0]
        token = csrf(c)
        for path in ("/settings/connections/voice/chat", "/settings/connections/voice/chat/test", "/settings/connections/voice/chat/forget"):
            assert c.post(path, data={"token": token, "key": "sk_" + "z" * 40, "tts_model": "eleven_flash_v2_5",
                                      "stt_model": "scribe_v2"}, follow_redirects=False).status_code == 403
    with signed_in(athena, "sam@example.com", role="engineer") as c:
        assert c.get("/settings/connections/voice").status_code == 403
        assert c.post("/settings/connections/voice/chat", data={"key": "x"}, follow_redirects=False).status_code == 403
    assert cv.settings(athena).key == KEY


def test_the_environment_key_is_the_default_and_a_saved_key_takes_over(tmp_path, monkeypatch, eleven):
    athena = build(tmp_path, monkeypatch)
    monkeypatch.setenv(cv.ENV_KEY, "sk_" + "e" * 40)
    cfg = cv.settings(athena)
    assert cfg.key_from == "env" and cfg.key_hint == "••••eeee"
    cv.save(athena, by="test", voice_id="v-rachel", voice_name="Rachel", tts_model="eleven_flash_v2_5", stt_model="scribe_v2")
    assert cv.settings(athena).key_from == "env"  # no key pasted: the environment's stays
    with signed_in(athena) as c:
        assert "from ELEVENLABS_API_KEY" in c.get("/settings/connections/voice").text
        token = csrf(c)
        c.post("/settings/connections/voice/chat", data={"token": token, "key": KEY, "voice_id": "v-rachel", "tts_model": "eleven_flash_v2_5",
                                                         "stt_model": "scribe_v2", "speak": "on", "dictation": "on"})
        assert cv.settings(athena).key == KEY and cv.settings(athena).key_from == "settings"
        r = c.post("/settings/connections/voice/chat/forget", data={"token": token}, follow_redirects=False)
        assert r.headers["location"].endswith("done=chat_forgot#chat")
        assert cv.settings(athena).key_from == "env"


def test_the_test_reads_and_hears_a_sample_and_the_page_shows_it(tmp_path, monkeypatch, eleven):
    athena = build(tmp_path, monkeypatch)
    set_up(athena)
    with signed_in(athena) as c:
        r = c.post("/settings/connections/voice/chat/test", data={"token": csrf(c)}, follow_redirects=False)
        assert r.headers["location"].endswith("done=chat_tested#chat")
        result = athena.db.kv_get(cv.NS, "test")
        assert result["ok"] is True
        words = " | ".join(text for _, text in result["checks"])
        assert "ElevenLabs accepted the key · 2 voices" in words and "Creator plan · 1,200 of 100,000 characters" in words
        assert "Read a sample with Rachel on Flash v2.5" in words and "heard it back: “Restart the queue worker”" in words
        paths = [call.url.path for call in eleven.calls]
        assert "/v1/text-to-speech/v-rachel" in paths and "/v1/speech-to-text" in paths
        page = c.get("/settings/connections/voice").text
        assert "Last test" in page and "Read a sample with Rachel" in page
        eleven.refuse = 401
        c.post("/settings/connections/voice/chat/test", data={"token": csrf(c)})
        assert athena.db.kv_get(cv.NS, "test")["ok"] is False


def test_this_months_usage_shows_on_the_page_and_the_hub_card(tmp_path, monkeypatch, eleven):
    athena = build(tmp_path, monkeypatch)
    set_up(athena)
    with signed_in(athena) as c:
        c.post("/api/voice/speak", json={"text": "Hello there, this is the team voice."})
        c.post("/api/voice/transcribe", json={"audio": base64.b64encode(b"\x1aE\xdf\xa3a").decode(), "mime": "audio/webm"})
        page = c.get("/settings/connections/voice").text
        assert "36 characters read aloud · 1 reading" in page
        assert "2 seconds dictated · 1 recording" in page and "1 person" in page
        hub = c.get("/settings/connections").text
        assert "Voice for chat" in hub


def test_clean_and_pieces():
    assert cv.clean("- one\n- two\n\n| a | b |\n|---|---|\n| 1 | 2 |") == "one. two. a b. 1 2."
    assert cv.clean("See https://a.example/x. Then `run it`!") == "See a link. Then run it!"
    parts = cv.pieces("Short one. " + "word " * 400 + "end.", size=300)
    assert all(len(p) <= 300 for p in parts) and parts[0] == "Short one."
    assert cv.capped("One. Two. Three.", 10) == "One. Two."
