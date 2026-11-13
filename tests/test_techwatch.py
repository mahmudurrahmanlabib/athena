"""The tech and vulnerability watch: version ranges, manifests, the in-code classifier, the daily run, and its API."""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from athena.connectors.base import Connector, register
from athena.db import Case, Message, now
from athena.db_techwatch import VulnItem
from athena.runtime import Athena
from athena.techwatch.advisories import classify, from_ghsa, from_nvd, from_osv
from athena.techwatch.stack import (
    NPM,
    PACKAGIST,
    PLATFORM,
    PYPI,
    StackItem,
    parse_go_mod,
    parse_pyproject,
    parse_requirements,
    parse_wordpress_plugin,
    stack_from_files,
)
from athena.techwatch.versions import in_expression, in_nvd_bounds, in_osv_events, minimum_version, version_key
from athena.web.app import create_app

from conftest import FakeClient, make_config

# ----- fixtures shaped like the real APIs -----------------------------------------------

OSV_LODASH = {
    "id": "GHSA-35jh-r3h4-6jhm", "summary": "Command Injection in lodash", "details": "lodash versions prior to 4.17.21 are "
    "vulnerable to Command Injection via the template function.", "aliases": ["CVE-2021-23337"],
    "published": "2021-05-06T16:05:51Z", "modified": "2024-01-01T00:00:00Z", "database_specific": {"severity": "HIGH"},
    "affected": [{"package": {"ecosystem": "npm", "name": "lodash"},
                  "ranges": [{"type": "ECOSYSTEM", "events": [{"introduced": "0"}, {"fixed": "4.17.21"}]}]}],
    "references": [{"type": "ADVISORY", "url": "https://nvd.nist.gov/vuln/detail/CVE-2021-23337"}],
}
GHSA_MINIMIST = {
    "ghsa_id": "GHSA-xvch-5gv4-984h", "cve_id": "CVE-2021-44906", "summary": "Prototype Pollution in minimist",
    "description": "Minimist before 1.2.6 is vulnerable to Prototype Pollution.", "severity": "critical",
    "html_url": "https://github.com/advisories/GHSA-xvch-5gv4-984h", "published_at": "2022-03-18T00:01:09Z",
    "updated_at": "2024-01-01T00:00:00Z", "withdrawn_at": None,
    "vulnerabilities": [
        {"package": {"ecosystem": "npm", "name": "minimist"}, "vulnerable_version_range": "< 0.2.4", "first_patched_version": "0.2.4"},
        {"package": {"ecosystem": "npm", "name": "minimist"}, "vulnerable_version_range": ">= 1.0.0, < 1.2.6",
         "first_patched_version": "1.2.6"},
    ],
}
NVD_WORDPRESS = {"cve": {
    "id": "CVE-2022-43497", "published": "2022-12-05T10:15:00.000", "lastModified": "2024-01-01T00:00:00.000",
    "vulnStatus": "Analyzed", "descriptions": [{"lang": "en", "value": "Cross-site scripting in WordPress. More text."}],
    "metrics": {"cvssMetricV31": [{"cvssData": {"baseScore": 5.4, "baseSeverity": "MEDIUM"}}]},
    "configurations": [{"nodes": [{"cpeMatch": [
        {"vulnerable": True, "criteria": "cpe:2.3:a:wordpress:wordpress:*:*:*:*:*:*:*:*",
         "versionStartIncluding": "6.0", "versionEndExcluding": "6.0.3"},
    ]}]}],
}}


# ----- versions ------------------------------------------------------------------

def test_version_ordering_handles_prereleases_and_prefixes():
    assert version_key("1.2.3") < version_key("1.2.10") < version_key("1.10.0")
    assert version_key("2.0.0-beta.1") < version_key("2.0.0-rc.1") < version_key("2.0.0") < version_key("2.0.0.post1")
    assert version_key("v1.4.2") == version_key("1.4.2") == version_key("1.4.2+build.7")
    assert version_key("4.17") == version_key("4.17.0")


def test_github_range_expressions():
    assert in_expression("1.2.5", ">= 1.0.0, < 1.2.6") is True
    assert in_expression("1.2.6", ">= 1.0.0, < 1.2.6") is False
    assert in_expression("0.9.0", ">= 1.0.0, < 1.2.6") is False
    assert in_expression("2.1.0", "= 2.1.0") is True
    assert in_expression("dev-main", "< 2") is None  # can't tell, never a guess


def test_osv_events_introduced_fixed_and_last_affected():
    events = [{"introduced": "0"}, {"fixed": "4.17.21"}]
    assert in_osv_events("4.17.20", events) is True
    assert in_osv_events("4.17.21", events) is False
    two_windows = [{"introduced": "1.0.0"}, {"fixed": "1.0.5"}, {"introduced": "2.0.0"}, {"last_affected": "2.0.3"}]
    assert in_osv_events("0.9.0", two_windows) is False
    assert in_osv_events("1.0.4", two_windows) is True
    assert in_osv_events("1.5.0", two_windows) is False
    assert in_osv_events("2.0.3", two_windows) is True
    assert in_osv_events("2.0.4", two_windows) is False


def test_nvd_bounds():
    match = {"criteria": "cpe:2.3:a:wordpress:wordpress:*:*:*:*:*:*:*:*", "versionStartIncluding": "6.0", "versionEndExcluding": "6.0.3"}
    assert in_nvd_bounds("6.0.2", match) is True
    assert in_nvd_bounds("6.0.3", match) is False
    assert in_nvd_bounds("6.0.3", {"criteria": "cpe:2.3:a:wordpress:wordpress:6.0.3:*:*:*:*:*:*:*"}) is True
    assert in_nvd_bounds("6.0.3", {"criteria": "cpe:2.3:a:wordpress:wordpress:*:*:*:*:*:*:*:*"}) is None


@pytest.mark.parametrize("constraint, expected", [
    ("^4.17.0", ("4.17.0", False)), ("~1.2", ("1.2", False)), ("==2.31.0", ("2.31.0", True)), ("1.2.3", ("1.2.3", True)),
    (">=1.0,<2", ("1.0", False)), ("1.2.*", ("1.2.0", False)), ("1.x", ("1.0", False)), ("*", (None, False)),
    ("dev-main", (None, False)), ("^2.0 || ^1.5", ("1.5", False)), ("~=1.4.2", ("1.4.2", False)),
])
def test_minimum_version_of_a_constraint(constraint, expected):
    assert minimum_version(constraint) == expected


# ----- manifests ------------------------------------------------------------------

def test_lockfiles_pin_manifest_versions():
    files = {
        "package.json": json.dumps({"dependencies": {"lodash": "^4.17.0"}, "devDependencies": {"jest": "^29.0.0"},
                                    "engines": {"node": ">=18"}}),
        "package-lock.json": json.dumps({"lockfileVersion": 3, "packages": {
            "": {}, "node_modules/lodash": {"version": "4.17.20"}, "node_modules/jest/node_modules/x": {"version": "1.0.0"}}}),
        "composer.json": json.dumps({"require": {"php": ">=7.4", "guzzlehttp/guzzle": "^7.4", "ext-json": "*"}}),
        "composer.lock": json.dumps({"packages": [{"name": "guzzlehttp/guzzle", "version": "7.4.1"}]}),
    }
    stack = {i.key: i for i in stack_from_files(files, source="acme/klasio")}
    lodash = stack[(NPM, "lodash")]
    assert lodash.version == "4.17.20" and lodash.pinned and lodash.source == "acme/klasio:package.json"
    assert stack[(NPM, "jest")].dev and stack[(NPM, "jest")].version == "29.0.0" and not stack[(NPM, "jest")].pinned
    assert stack[(PACKAGIST, "guzzlehttp/guzzle")].version == "7.4.1"
    assert stack[(PLATFORM, "php")].version == "7.4" and stack[(PLATFORM, "php")].cpe == "cpe:2.3:a:php:php"
    assert (PACKAGIST, "ext-json") not in stack


def test_python_go_and_wordpress_manifests():
    reqs = parse_requirements("requests==2.31.0\nDjango>=4.2,<5  # web\n-e .\ngit+https://x/y.git\nfoo[bar]~=1.0; python_version>'3'\n", "r")
    assert [(i.name, i.version, i.pinned) for i in reqs] == [("requests", "2.31.0", True), ("Django", "4.2", False), ("foo", "1.0", False)]
    pp = parse_pyproject('[project]\nrequires-python=">=3.11"\ndependencies=["httpx>=0.27"]\n'
                         '[tool.poetry.dependencies]\npython="^3.11"\npydantic={version="^2.7"}\n', "p")
    assert {(i.ecosystem, i.name, i.version) for i in pp} >= {(PYPI, "httpx", "0.27"), (PYPI, "pydantic", "2.7"), (PLATFORM, "python", "3.11")}
    go = parse_go_mod("module x\n\ngo 1.22\n\nrequire (\n\tgolang.org/x/net v0.17.0\n\tgithub.com/a/b v1.2.3 // indirect\n)\n"
                      "require github.com/c/d v0.1.0\n", "g")
    assert [(i.name, i.version, i.dev) for i in go if i.ecosystem == "Go"] == [
        ("golang.org/x/net", "0.17.0", False), ("github.com/a/b", "1.2.3", True), ("github.com/c/d", "0.1.0", False)]
    wp = parse_wordpress_plugin("<?php\n/**\n * Plugin Name: Klasio\n * Version: 2.3.1\n * Requires at least: 6.0\n"
                                " * Requires PHP: 7.4\n * Text Domain: klasio\n */", "w", "klasio")
    assert [(i.ecosystem, i.name, i.version) for i in wp] == [
        ("WordPress plugin", "klasio", "2.3.1"), (PLATFORM, "wordpress", "6.0"), (PLATFORM, "php", "7.4")]


# ----- the classifier ------------------------------------------------------------------

def test_classifier_decides_by_version_range():
    osv = from_osv(OSV_LODASH)
    assert osv.canonical_id == "CVE-2021-23337" and osv.severity == "high"
    hit = classify(StackItem(NPM, "lodash", "4.17.20", pinned=True), osv)
    assert hit.status == "applies" and "4.17.21" in hit.reason
    assert classify(StackItem(NPM, "lodash", "4.17.21", pinned=True), osv).status == "not_applicable"
    assert classify(StackItem(NPM, "lodash", None), osv).status == "needs_review"
    other = classify(StackItem(NPM, "underscore", "1.0.0"), osv)
    assert other.status == "not_applicable" and other.affected is None

    ghsa = from_ghsa(GHSA_MINIMIST)
    assert ghsa.canonical_id == "CVE-2021-44906" and ghsa.severity == "critical"
    assert classify(StackItem(NPM, "minimist", "1.2.5"), ghsa).status == "applies"
    assert classify(StackItem(NPM, "minimist", "0.2.3"), ghsa).status == "applies"
    assert classify(StackItem(NPM, "minimist", "1.2.6"), ghsa).status == "not_applicable"
    assert classify(StackItem(NPM, "minimist", "0.5.0"), ghsa).status == "not_applicable"

    nvd = from_nvd(NVD_WORDPRESS)
    wp = StackItem.from_dict({"ecosystem": "platform", "name": "wordpress", "version": "6.0.2"})
    assert wp.cpe == "cpe:2.3:a:wordpress:wordpress"
    assert classify(wp, nvd).status == "applies" and nvd.severity == "medium"
    assert classify(StackItem.from_dict({"ecosystem": "platform", "name": "wordpress", "version": "6.1"}), nvd).status == "not_applicable"


def test_a_withdrawn_advisory_never_applies():
    assert classify(StackItem(NPM, "lodash", "4.17.20"), from_osv({**OSV_LODASH, "withdrawn": "2024-01-01T00:00:00Z"})).status == "not_applicable"


# ----- the daily run ------------------------------------------------------------------

@register
class KindChannel(Connector):
    """A team channel that records each notice with its kind and case."""

    type = "kind_channel"
    capabilities = frozenset({"notify"})

    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self.notices: list[dict[str, Any]] = []

    async def notify(self, text: str, *, draft: dict[str, Any] | None = None, case: dict[str, Any] | None = None,
                     kind: str | None = None) -> None:
        self.notices.append({"text": text, "case": case, "kind": kind})


class FakeAdvisoryWeb:
    """OSV, GitHub and NVD in one MockTransport handler. Records what was asked."""

    def __init__(self) -> None:
        self.osv_vulns: dict[str, dict[str, Any]] = {"GHSA-35jh-r3h4-6jhm": OSV_LODASH}
        self.ghsa: list[dict[str, Any]] = [GHSA_MINIMIST]
        self.repo_files: dict[str, str] = {}
        self.feed = ""
        self.calls: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.calls.append(f"{request.method} {request.url.host}{request.url.path}")
        if url == "https://api.osv.dev/v1/querybatch":
            queries = json.loads(request.content)["queries"]
            results = []
            for q in queries:
                hits = [{"id": vid} for vid, v in self.osv_vulns.items()
                        if any(a["package"]["name"] == q["package"]["name"] and classify(
                            StackItem(q["package"]["ecosystem"], q["package"]["name"], q["version"]), from_osv(v)).status == "applies"
                               for a in v["affected"])]
                results.append({"vulns": hits} if hits else {})
            return httpx.Response(200, json={"results": results})
        if url.startswith("https://api.osv.dev/v1/vulns/"):
            return httpx.Response(200, json=self.osv_vulns[url.rsplit("/", 1)[1]])
        if request.url.path == "/advisories":
            affects = request.url.params["affects"].split(",")
            out = [g for g in self.ghsa if any(a.split("@")[0] == v["package"]["name"] for a in affects for v in g["vulnerabilities"])]
            return httpx.Response(200, json=out)
        if request.url.path.startswith("/repos/acme/klasio/contents/"):
            path = request.url.path.removeprefix("/repos/acme/klasio/contents/")
            return httpx.Response(200, text=self.repo_files[path]) if path in self.repo_files else httpx.Response(404)
        if request.url.host == "services.nvd.nist.gov":
            return httpx.Response(200, json={"vulnerabilities": [NVD_WORDPRESS]})
        if request.url.host == "feeds.example.com":
            return httpx.Response(200, text=self.feed)
        return httpx.Response(404, text="not faked")


@pytest.fixture
def watch(tmp_path):
    from athena.config import ConnectorConfig

    cfg = make_config(tmp_path, products=["Klasio"], features={"vuln_watch": True})
    cfg.connectors.append(ConnectorConfig(type="kind_channel", name="team"))
    athena = Athena(cfg, client=FakeClient([]))
    web = FakeAdvisoryWeb()
    athena.techwatch.transport = httpx.MockTransport(web)
    klasio = athena.products.resolve("klasio")
    athena.techwatch.configure(klasio.id, stack=[{"ecosystem": "npm", "name": "lodash", "version": "4.17.20"},
                                                 {"ecosystem": "npm", "name": "minimist", "version": "1.2.6"}],
                               security_owner="lead", actor="lead")
    return athena, web, klasio, athena.connectors.get("team")


async def test_watch_stays_off_without_its_flag(tmp_path):
    athena = Athena(make_config(tmp_path, products=["Klasio"]), client=FakeClient([]))
    web = FakeAdvisoryWeb()
    athena.techwatch.transport = httpx.MockTransport(web)
    assert await athena.techwatch.tick(now().replace(hour=23)) is None
    assert web.calls == []


async def test_daily_run_opens_a_case_and_alerts_for_what_applies(watch):
    athena, web, klasio, team = watch
    [run] = await athena.techwatch.run()
    # lodash 4.17.20 is affected; GitHub also answers for minimist, whose 1.2.6 is outside the range.
    assert run.new == {"applies": 1, "not_applicable": 1, "needs_review": 0} and not run.errors
    with athena.db.session() as s:
        [item] = s.scalars(select(VulnItem).where(VulnItem.status == "applies")).all()
        case = s.get(Case, item.case_id)
        notes = [m for m in s.scalars(select(Message).where(Message.case_id == case.id))]
    assert item.advisory_id == "CVE-2021-23337" and item.status == "applies" and item.fixed_version == "4.17.21"
    assert case.kind == "internal" and case.category == "vulnerability" and case.severity == "sev2"
    assert case.product_id == klasio.id and case.needs_attention
    assert any(m.direction == "inbound" and "Command Injection" in m.body for m in notes)  # advisory text stays untrusted
    assert any(m.direction == "internal" and "in code, not by a model" in m.body for m in notes)
    [alert] = [n for n in team.notices if n["kind"] == "security"]
    assert "CVE-2021-23337" in alert["text"] and alert["case"]["id"] == case.id and "Security owner: lead" in alert["text"]


async def test_second_source_and_second_run_do_not_duplicate(watch):
    athena, web, klasio, team = watch
    web.ghsa.append({**GHSA_MINIMIST, "ghsa_id": "GHSA-35jh-r3h4-6jhm", "cve_id": "CVE-2021-23337",
                     "vulnerabilities": [{"package": {"ecosystem": "npm", "name": "lodash"}, "vulnerable_version_range": "< 4.17.21"}]})
    await athena.techwatch.run()
    await athena.techwatch.run()
    with athena.db.session() as s:
        rows = s.scalars(select(VulnItem).where(VulnItem.package == "lodash")).all()
        cases = s.scalars(select(Case).where(Case.category == "vulnerability")).all()
    assert len(rows) == 1 and len(cases) == 1
    assert set(rows[0].source_ids) == {"GHSA-35jh-r3h4-6jhm", "CVE-2021-23337"}
    assert len([n for n in team.notices if n["kind"] == "security"]) == 1


async def test_out_of_range_items_are_recorded_with_the_reason(watch):
    athena, web, klasio, team = watch
    web.ghsa = [{**GHSA_MINIMIST, "vulnerabilities": GHSA_MINIMIST["vulnerabilities"]}]
    # GitHub answers for the package; our 1.2.6 is outside both ranges.
    [run] = await athena.techwatch.run()
    with athena.db.session() as s:
        na = s.scalars(select(VulnItem).where(VulnItem.status == "not_applicable")).one()
    assert na.package == "minimist" and "1.2.6 is outside the affected range" in na.reason and na.case_id is None
    assert run.new["not_applicable"] == 1


async def test_an_upgrade_resolves_what_applied(watch):
    athena, web, klasio, team = watch
    await athena.techwatch.run()
    athena.techwatch.configure(klasio.id, stack=[{"ecosystem": "npm", "name": "lodash", "version": "4.17.21"}], actor="lead")
    [run] = await athena.techwatch.run()
    with athena.db.session() as s:
        item = s.scalars(select(VulnItem).where(VulnItem.package == "lodash")).one()
        case = s.get(Case, item.case_id)
        last = s.scalars(select(Message).where(Message.case_id == case.id).order_by(Message.created_at.desc())).first()
    assert run.resolved == 1 and item.status == "resolved" and "outside the affected range" in item.reason
    assert case.needs_attention and "no longer applies" in last.body


async def test_stack_is_read_from_repo_manifests(watch):
    athena, web, klasio, team = watch
    web.repo_files = {"package.json": json.dumps({"dependencies": {"lodash": "^4.17.0"}}),
                      "package-lock.json": json.dumps({"packages": {"node_modules/lodash": {"version": "4.17.15"}}})}
    athena.techwatch.configure(klasio.id, stack=[], repos=["acme/klasio"], actor="lead")
    [run] = await athena.techwatch.run()
    product = athena.products.get(klasio.id)
    assert [(i.name, i.version, i.source) for i in athena.techwatch.stack(product)] == [("lodash", "4.17.15", "acme/klasio:package.json")]
    assert run.new["applies"] == 1


async def test_nvd_and_feed_items(watch):
    athena, web, klasio, team = watch
    athena.config.techwatch.sources = ["nvd"]
    athena.config.techwatch.feeds = [{"url": "https://feeds.example.com/wp.xml"}]
    web.feed = ("<rss><channel><item><guid>wf-1</guid><title>Klasio &lt;= 2.3.1 - Authenticated Stored XSS</title>"
                "<link>https://feeds.example.com/wf-1</link><description>A plugin flaw.</description></item>"
                "<item><guid>wf-2</guid><title>Some other plugin</title><link>https://feeds.example.com/wf-2</link></item></channel></rss>")
    athena.techwatch.configure(klasio.id, stack=[{"ecosystem": "platform", "name": "wordpress", "version": "6.0.1"},
                                                 {"ecosystem": "WordPress plugin", "name": "klasio", "version": "2.3.1"}], actor="lead")
    [run] = await athena.techwatch.run()
    assert run.new == {"applies": 1, "not_applicable": 0, "needs_review": 1}, run.errors
    with athena.db.session() as s:
        review = s.scalars(select(VulnItem).where(VulnItem.status == "needs_review")).one()
        case = s.get(Case, review.case_id)
    assert review.source == "feed" and case.severity == "sev4" and case.title.startswith("[security, check]")


async def test_tick_runs_once_a_day_and_posts_the_digest(watch):
    athena, web, klasio, team = watch
    athena.config.techwatch.weekly_report_weekday = None
    early = now().replace(hour=3)
    assert await athena.techwatch.tick(early) is None
    first = await athena.techwatch.tick(now().replace(hour=9))
    again = await athena.techwatch.tick(now().replace(hour=10))
    assert first is not None and again is None
    [digest] = [n for n in team.notices if n["kind"] == "tech_digest"]
    assert "Tech digest for Klasio" in digest["text"] and "CVE-2021-23337 in lodash" in digest["text"]


async def test_product_health_counts_from_records(watch):
    from athena.techwatch.reports import product_health, weekly_report

    athena, web, klasio, team = watch
    await athena.techwatch.run()
    with athena.db.session() as s:
        s.add(Case(org_id="test", kind="customer", title="Down", product="Klasio", product_id=klasio.id, severity="sev1",
                   created_at=now() - timedelta(hours=3), first_response_at=now() - timedelta(hours=2)))
    h = product_health(athena, athena.products.get(klasio.id))
    assert h["open_vulnerabilities"]["applies"] == 1 and h["open_vulnerabilities"]["by_severity"] == {"high": 1}
    assert h["first_response_sla"] == {"due": 1, "met": 0, "rate": 0.0}
    assert sorted(c["severity"] for c in h["urgent_open_cases"]) == ["sev1", "sev2"]  # the outage and the high-severity CVE
    assert "Open vulnerabilities: 1 (high 1)" in weekly_report(athena, athena.products.get(klasio.id))


# ----- API --------------------------------------------------------------------------------

def test_api_is_gated_and_lead_only_for_changes(tmp_path):
    off = Athena(make_config(tmp_path / "off", products=["Klasio"]), client=FakeClient([]))
    with TestClient(create_app(off, run_loop=False)) as client:
        assert client.get("/api/techwatch/products", auth=("lead", "lead-token")).status_code == 404

    on = Athena(make_config(tmp_path / "on", products=["Klasio"], features={"vuln_watch": True}), client=FakeClient([]))
    with TestClient(create_app(on, run_loop=False)) as client:
        assert client.get("/api/techwatch/products").status_code == 401
        body = {"stack": [{"ecosystem": "npm", "name": "lodash", "version": "4.17.20"}], "security_owner": "lead"}
        assert client.put("/api/techwatch/products/klasio", json=body, auth=("agent", "agent-token")).status_code == 403
        r = client.put("/api/techwatch/products/klasio", json=body, auth=("lead", "lead-token"))
        assert r.status_code == 200 and r.json()["stack"][0]["name"] == "lodash" and r.json()["security_owner"] == "lead"
        bad = client.put("/api/techwatch/products/klasio", json={"stack": [{"ecosystem": "cobol", "name": "x"}]},
                         auth=("lead", "lead-token"))
        assert bad.status_code == 400 and "unknown ecosystem" in bad.json()["detail"]
        assert client.get("/api/techwatch/products/nope", auth=("agent", "agent-token")).status_code == 404
        assert client.get("/api/techwatch/products/klasio/health", auth=("agent", "agent-token")).json()["product"] == "klasio"
        assert client.get("/api/techwatch/products/klasio/vulnerabilities", auth=("agent", "agent-token")).json() == []
