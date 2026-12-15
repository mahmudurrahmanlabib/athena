"""Voice for chat through the bridge (Athena round 6): the voice paths are allowed, a reading's audio passes through as
it arrives, and Athena's refusals keep their status and words."""
from __future__ import annotations

import asyncio
import base64

import pytest
from aiohttp import web

from agentwebui import athena

AUDIO = [b"ID3\x04\x00first-frames", b"\xff\xfbsecond-frames", b"\xff\xfblast-frames"]


@pytest.fixture
async def voice_athena(aiohttp_server):
    """Athena's /api/voice/*: config, a reading streamed in three pieces (the second waits for `go`), dictation."""
    seen: list[dict] = []
    go = asyncio.Event()

    async def handle(request: web.Request) -> web.StreamResponse:
        body = await request.json() if request.can_read_body else None
        tail = request.match_info["tail"]
        seen.append({"method": request.method, "path": request.path, "body": body,
                     "auth": request.headers.get("Authorization", "")})
        if tail == "voice/config":
            return web.json_response({"speak": True, "dictate": True, "provider": "ElevenLabs", "voice": "Rachel",
                                      "today": {"chars": 0, "chars_cap": 20000, "seconds": 0, "seconds_cap": 900}})
        if tail == "voice/speak" and body.get("text") == "over":
            return web.json_response({"detail": "You've used today's read-aloud allowance (20,000 characters).",
                                      "code": "daily_cap"}, status=429)
        if tail == "voice/speak":
            response = web.StreamResponse(headers={"Content-Type": "audio/mpeg", "Cache-Control": "no-store"})
            await response.prepare(request)
            await response.write(AUDIO[0])
            if body.get("text") == "wait":
                await asyncio.wait_for(go.wait(), 5)
            for chunk in AUDIO[1:]:
                await response.write(chunk)
            await response.write_eof()
            return response
        if tail == "voice/transcribe":
            return web.json_response({"text": "Restart the worker", "language": "en", "seconds": 2.5})
        return web.json_response({"detail": "Not Found"}, status=404)

    app = web.Application()
    app.router.add_route("*", "/api/{tail:.+}", handle)
    server = await aiohttp_server(app)
    server.seen, server.go = seen, go
    return server


def bridged(settings_for, server, **kw):
    url = str(server.make_url("")).rstrip("/")
    return settings_for(athena_url=url, athena_reviewer="lead", athena_reviewer_token="secret-token", **kw)


async def test_the_voice_config_passes_through(settings_for, client_for, voice_athena):
    client = await client_for(bridged(settings_for, voice_athena))
    response = await client.get("/api/athena/voice/config")
    assert response.status == 200 and (await response.json())["voice"] == "Rachel"
    assert voice_athena.seen[-1]["path"] == "/api/voice/config"


async def test_a_reading_is_passed_on_as_audio(settings_for, client_for, voice_athena):
    client = await client_for(bridged(settings_for, voice_athena))
    response = await client.post("/api/athena/voice/speak", json={"text": "Hello there."})
    assert response.status == 200 and response.headers["Content-Type"] == "audio/mpeg"
    assert response.headers["Cache-Control"] == "no-store"
    assert await response.read() == b"".join(AUDIO)
    sent = voice_athena.seen[-1]
    assert sent["method"] == "POST" and sent["path"] == "/api/voice/speak" and sent["body"] == {"text": "Hello there."}
    assert sent["auth"] == "Basic " + base64.b64encode(b"lead:secret-token").decode()


async def test_the_first_audio_arrives_before_the_reading_ends(settings_for, client_for, voice_athena):
    """Streamed, not read whole: the browser starts playing while Athena is still sending."""
    client = await client_for(bridged(settings_for, voice_athena))
    response = await client.post("/api/athena/voice/speak", json={"text": "wait"})
    assert response.status == 200
    first = await asyncio.wait_for(response.content.readexactly(len(AUDIO[0])), 3)
    assert first == AUDIO[0]
    voice_athena.go.set()  # only now does Athena send the rest
    assert await asyncio.wait_for(response.content.read(), 3) == b"".join(AUDIO[1:])


async def test_a_refusal_keeps_its_status_and_words(settings_for, client_for, voice_athena):
    client = await client_for(bridged(settings_for, voice_athena))
    response = await client.post("/api/athena/voice/speak", json={"text": "over"})
    assert response.status == 429
    assert await response.json() == {"detail": "You've used today's read-aloud allowance (20,000 characters).", "code": "daily_cap"}


async def test_a_dictation_goes_as_json_and_its_words_come_back(settings_for, client_for, voice_athena):
    client = await client_for(bridged(settings_for, voice_athena))
    clip = base64.b64encode(b"\x1aE\xdf\xa3webm-opus").decode()
    response = await client.post("/api/athena/voice/transcribe", json={"audio": clip, "mime": "audio/webm;codecs=opus",
                                                                      "seconds": 2.4, "language": "en-GB"})
    assert response.status == 200 and await response.json() == {"text": "Restart the worker", "language": "en", "seconds": 2.5}
    assert voice_athena.seen[-1]["body"] == {"audio": clip, "mime": "audio/webm;codecs=opus", "seconds": 2.4, "language": "en-GB"}


@pytest.mark.parametrize("method, path", [
    ("POST", "voice/config"), ("GET", "voice/speak"), ("GET", "voice/transcribe"), ("PUT", "voice/speak"),
    ("POST", "voice/speak/x"), ("POST", "voice"), ("GET", "voice/usage"), ("POST", "voice/settings"),
])
async def test_other_voice_paths_never_reach_athena(settings_for, client_for, voice_athena, method, path):
    client = await client_for(bridged(settings_for, voice_athena))
    response = await client.request(method, f"/api/athena/{path}", json={} if method in ("POST", "PUT") else None)
    assert response.status == 404
    assert voice_athena.seen == []


async def test_raw_audio_uploads_are_refused_by_the_json_rule(settings_for, client_for, voice_athena):
    client = await client_for(bridged(settings_for, voice_athena))
    response = await client.post("/api/athena/voice/transcribe", data=b"\x1aE\xdf\xa3", headers={"Content-Type": "audio/webm"})
    assert response.status == 415
    assert voice_athena.seen == []


def test_only_the_reading_streams():
    assert athena.STREAMED.fullmatch("voice/speak") and not athena.STREAMED.fullmatch("voice/transcribe")
    assert athena.ALLOWED["GET"].fullmatch("voice/config") and athena.ALLOWED["POST"].fullmatch("voice/transcribe")
