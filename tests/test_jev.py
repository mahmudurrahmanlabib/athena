"""Jev on OpenRouter (sprint task A, issue #94): typed Choice, Score and yes/no answers, or None when Jev can't answer.
OpenRouter and TypeSafe are faked with httpx.MockTransport; no real key is used."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from athena import jev as jev_module
from athena.config import JevConfig
from athena.jev import Jev, choice, noul, parse_answer, score
from athena.runtime import Athena

from conftest import FakeClient, make_config


def completion(answers: dict[str, Any], *, cost: float | None = 0.00001) -> dict[str, Any]:
    usage: dict[str, Any] = {"prompt_tokens": 300}
    if cost is not None:
        usage["cost"] = cost
    return {"choices": [{"message": {"role": "assistant", "content": json.dumps({"answers": answers})}}], "usage": usage}


def transport(replies: list[Any], seen: list[httpx.Request]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        reply = replies.pop(0) if replies else replies_default
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, httpx.Response):
            return reply
        return httpx.Response(200, json=reply)

    replies_default = completion({})
    return httpx.MockTransport(handler)


@pytest.fixture
def key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-fake")


def make_jev(tmp_path: Any, replies: list[Any], seen: list[httpx.Request], **cfg: Any) -> Jev:
    config = make_config(tmp_path, features={"jev": True}, jev=JevConfig(**cfg))
    athena = Athena(config, client=FakeClient([]))
    athena.jev.transport = transport(replies, seen)
    return athena.jev


async def test_with_the_flag_off_nothing_calls_openrouter(tmp_path: Any, key: None) -> None:
    seen: list[httpx.Request] = []
    athena = Athena(make_config(tmp_path), client=FakeClient([]))
    athena.jev.transport = transport([completion({"q": {"type": "noul", "noul": 0.9}})], seen)
    assert await athena.jev.ask_yes_no("Is this spam?", {"text": "win a prize"}) is None
    assert seen == []
    assert "features.jev" in athena.jev.unavailable_reason()


async def test_a_valid_choice_comes_back_typed_and_the_request_is_typesafes_own(tmp_path: Any, key: None) -> None:
    seen: list[httpx.Request] = []
    j = make_jev(tmp_path, [completion({"q": {"type": "choice", "choice": "flywp", "confidence": 0.8,
                                               "probabilities": {"flywp": 0.9, "klasio": 0.1}}})], seen)
    got = await j.ask_choice("Which product is the message about?", {"flywp": "FlyWP hosting", "klasio": "Klasio LMS"},
                             {"message": "my FlyWP server is down"}, purpose="sort", case_id="c1")
    assert got is not None and got.value == "flywp" and got.confidence == 0.8 and got.probabilities["klasio"] == 0.1
    req = seen[0]
    assert str(req.url) == "https://openrouter.ai/api/v1/chat/completions"
    assert req.headers["authorization"] == "Bearer sk-or-fake"
    body = json.loads(req.content)
    assert body["model"] == "~typesafe/jev-latest"
    sent = json.loads(body["messages"][0]["content"])
    assert sent["questions"]["q"] == {"type": "choice", "instructions": "Which product is the message about?",
                                      "criteria": {"flywp": "FlyWP hosting", "klasio": "Klasio LMS"}}
    assert sent["state"] == {"message": "my FlyWP server is down"}


async def test_a_yes_no_reads_the_noul_with_an_unsettled_middle(tmp_path: Any, key: None) -> None:
    seen: list[httpx.Request] = []
    j = make_jev(tmp_path, [completion({"q": {"type": "noul", "noul": 0.95}}), completion({"q": {"type": "noul", "noul": 0.1}}),
                            completion({"q": {"type": "noul", "noul": 0.5}})], seen)
    assert (await j.ask_yes_no("Is this spam?", "x")).value is True
    assert (await j.ask_yes_no("Is this spam?", "x")).value is False
    unsettled = await j.ask_yes_no("Is this spam?", "x")
    assert unsettled is not None and unsettled.value is None and "not settled" in unsettled.reason


async def test_a_score_is_scaled_from_0_to_1(tmp_path: Any, key: None) -> None:
    seen: list[httpx.Request] = []
    j = make_jev(tmp_path, [completion({"q": {"type": "score", "score": 3.0, "confidence": 0.6,
                                               "probabilities": {"0": 0, "1": 0, "2": 0.1, "3": 0.8, "4": 0.1}}})], seen)
    got = await j.ask_score("How upset is the customer?", "x")
    assert got is not None and got.value == 0.75


async def test_a_malformed_answer_is_none_after_one_retry(tmp_path: Any, key: None) -> None:
    seen: list[httpx.Request] = []
    bad = completion({"q": {"type": "choice", "choice": "not_an_option", "confidence": 0.9}})
    j = make_jev(tmp_path, [bad, {"choices": [{"message": {"content": "not json"}}]}], seen)
    assert await j.ask_choice("Which?", {"a": "first", "b": "second"}, "x") is None
    assert len(seen) == 2  # one retry, then None
    assert j.status()["reachable"] is False and j.status()["since"]


async def test_a_timeout_is_none_and_a_retry_that_works_clears_it(tmp_path: Any, key: None) -> None:
    seen: list[httpx.Request] = []
    j = make_jev(tmp_path, [httpx.ReadTimeout("slow"), httpx.ReadTimeout("slow")], seen)
    assert await j.ask_yes_no("Is this spam?", "x") is None
    assert "timed out" in j.status()["reason"]
    j.transport = transport([httpx.ReadTimeout("slow"), completion({"q": {"type": "noul", "noul": 0.9}})], seen)
    assert (await j.ask_yes_no("Is this spam?", "x")).value is True
    assert j.status()["reachable"] is True and j.status()["since"] is None


async def test_an_http_error_is_none(tmp_path: Any, key: None) -> None:
    seen: list[httpx.Request] = []
    j = make_jev(tmp_path, [httpx.Response(529, text="overloaded"), httpx.Response(529, text="overloaded")], seen)
    assert await j.ask_yes_no("Is this spam?", "x") is None
    assert "529" in j.status()["reason"]


async def test_once_todays_budget_is_spent_jev_is_not_asked(tmp_path: Any, key: None) -> None:
    seen: list[httpx.Request] = []
    j = make_jev(tmp_path, [completion({"q": {"type": "noul", "noul": 0.9}}, cost=0.6),
                            completion({"q": {"type": "noul", "noul": 0.9}}, cost=0.6)], seen, daily_budget_usd=1.0)
    assert await j.ask_yes_no("Is this spam?", "x") is not None
    assert await j.ask_yes_no("Is this spam?", "x") is not None  # 0.6 spent: still under 1.0 before the call
    assert await j.ask_yes_no("Is this spam?", "x") is None  # 1.2 spent
    assert len(seen) == 2 and "budget" in j.unavailable_reason()


async def test_without_a_key_nothing_is_sent(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    seen: list[httpx.Request] = []
    j = make_jev(tmp_path, [], seen)
    assert await j.ask_yes_no("Is this spam?", "x") is None and seen == []
    assert "OPENROUTER_API_KEY" in j.unavailable_reason()


async def test_the_typesafe_endpoint_posts_the_request_as_is(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TYPESAFE_API_KEY", "ts-fake")
    seen: list[httpx.Request] = []
    j = make_jev(tmp_path, [{"model": "jev-1.14.0", "answers": {"q": {"type": "noul", "noul": 0.2}},
                             "usage": {"input_tokens": 1000, "output_tokens": 5}}], seen,
                 endpoint="typesafe", model="jev-latest", api_key_env="TYPESAFE_API_KEY")
    got = await j.ask_yes_no("Is this about billing?", "x")
    assert got is not None and got.value is False
    assert str(seen[0].url) == "https://api.typesafe.ai/v1/systemone"
    assert json.loads(seen[0].content)["questions"]["q"]["type"] == "noul"
    assert j.spent_today() == pytest.approx(1000 * jev_module.PRICE_PER_INPUT_TOKEN)


async def test_every_call_reaches_the_model_call_ledger(tmp_path: Any, key: None, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(jev_module, "ledger_hooks", [calls.append])
    seen: list[httpx.Request] = []
    j = make_jev(tmp_path, [completion({"q": {"type": "noul", "noul": 0.9}})], seen)
    await j.ask_yes_no("Is this spam?", "x", purpose="sort.spam", case_id="cas_1")
    assert calls[0]["purpose"] == "sort.spam" and calls[0]["case_id"] == "cas_1" and calls[0]["ok"] is True
    assert calls[0]["question_ids"] == ["q"] and calls[0]["cost_usd"] > 0 and calls[0]["latency_ms"] >= 0


def test_the_parser_refuses_what_wasnt_asked() -> None:
    from athena.jev import JevError

    with pytest.raises(JevError):
        parse_answer(choice("Which?", {"a": "x"}), {"type": "choice", "choice": "a", "probabilities": {"zzz": 1.0}})
    with pytest.raises(JevError):
        parse_answer(score("How?", ["low", "high"]), {"type": "score", "score": 4})
    with pytest.raises(JevError):
        parse_answer(noul("Is it?"), {"type": "noul", "noul": 1.5})
    with pytest.raises(JevError):
        parse_answer(noul("Is it?"), {"type": "choice", "choice": "a"})


def test_healthz_reports_jev_only_with_the_flag(tmp_path: Any, key: None) -> None:
    from fastapi.testclient import TestClient

    from athena.web.app import create_app

    off = Athena(make_config(tmp_path / "off"), client=FakeClient([]))
    assert "jev" not in TestClient(create_app(off)).get("/healthz").json()
    on = Athena(make_config(tmp_path / "on", features={"jev": True}), client=FakeClient([]))
    got = TestClient(create_app(on)).get("/healthz").json()["jev"]
    assert got == {"enabled": True, "reachable": True, "words": None, "since": None}


def test_the_cli_says_why_it_cant_ask(tmp_path: Any, capsys: pytest.CaptureFixture[str]) -> None:
    from athena import cli

    (tmp_path / "athena.yaml").write_text(f"data_dir: {tmp_path}\nmodel: {{provider: none}}\n")
    with pytest.raises(SystemExit):
        cli.main(["-c", str(tmp_path / "athena.yaml"), "jev", "ask", "Is this spam?", "--text", "hello"])
    assert "features.jev" in capsys.readouterr().err
