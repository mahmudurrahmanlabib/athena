"""`athena readiness --product` (sprint task T, issue #113): one line per check, green only when every check is."""

from __future__ import annotations

import pytest

from athena.cli import main
from athena.db import Knowledge, Product
from athena.product_readiness import check_product, green, report
from athena.runtime import Athena

from conftest import FakeClient, make_config


def build(tmp_path) -> Athena:
    return Athena(make_config(tmp_path, products=["Klasio", "FlyWP"]), client=FakeClient([]))


def test_each_check_says_ok_fail_or_not_in_this_build(tmp_path):
    athena = build(tmp_path)
    klasio = athena.products.resolve("klasio")
    checks = {c.name: c for c in check_product(athena, "klasio")}
    assert checks["onboarded"].ok is False and "athena product onboard klasio" in checks["onboarded"].detail
    assert checks["verified knowledge"].ok is False and checks["metrics up"].ok is True
    for name in ("Jev reachable", "alone mode set", "pager test sent"):
        if not hasattr(athena, {"Jev reachable": "jev", "alone mode set": "alone", "pager test sent": "pager"}[name]):
            assert checks[name].ok is None and "not in this build" in checks[name].detail
    assert not green(list(checks.values()))

    with athena.db.session() as s:
        s.get(Product, klasio.id).brief = "Klasio is an LMS for schools."
        s.add(Knowledge(org_id=athena.config.organization_id, product_id=klasio.id, kind="procedure", title="Reset",
                        body="Settings → Reset.", status="verified"))
    checks = {c.name: c for c in check_product(athena, "klasio")}
    assert checks["onboarded"].ok and checks["verified knowledge"].ok and "1 verified entry" in checks["verified knowledge"].detail


def test_an_unknown_product_is_red():
    from types import SimpleNamespace

    athena = SimpleNamespace(products=SimpleNamespace(resolve=lambda slug: None))
    [only] = check_product(athena, "dokan")  # type: ignore[arg-type]
    assert only.ok is False and "no product 'dokan'" in only.detail


def test_the_report_and_the_command(tmp_path, capsys):
    athena = build(tmp_path)
    text, ok = report(athena, ["klasio", "flywp"])
    assert not ok and text.splitlines()[0] == "klasio: not ready" and "flywp: not ready" in text
    assert any(line.strip().startswith("[ok  ] metrics up") for line in text.splitlines())
    cfg = tmp_path / "athena.yaml"
    cfg.write_text(f"products: [Klasio]\ndata_dir: {tmp_path / 'cli'}\nmodel: {{provider: none}}\n")
    with pytest.raises(SystemExit) as out:
        main(["-c", str(cfg), "readiness", "--product", "klasio"])
    assert out.value.code == 1 and "klasio: not ready" in capsys.readouterr().out


def test_with_observability_on_every_metric_has_to_compute(tmp_path, monkeypatch):
    from athena import observability

    athena = build(tmp_path)
    athena.config.features["observability"] = True
    assert next(c for c in check_product(athena, "klasio") if c.name == "metrics up").detail.endswith("GET /metrics answers")
    monkeypatch.setattr(observability, "prometheus", lambda athena: "athena_metrics_errors 1\n")
    assert next(c for c in check_product(athena, "klasio") if c.name == "metrics up").ok is False
