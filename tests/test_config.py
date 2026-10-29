from __future__ import annotations

import os
from pathlib import Path

from athena.config import _interpolate, config_path, load_config, load_env

EXAMPLE = Path(__file__).parents[1] / "src" / "athena" / "example_config.yaml"
ENV_EXAMPLE = Path(__file__).parents[1] / ".env.example"


def test_defaults_cover_unset_and_empty_variables(monkeypatch):
    monkeypatch.delenv("ATHENA_X", raising=False)
    assert _interpolate("${ATHENA_X:-0}") == "0" and _interpolate("${ATHENA_X}") == ""
    monkeypatch.setenv("ATHENA_X", "")
    assert _interpolate("${ATHENA_X:-0}") == "0"
    monkeypatch.setenv("ATHENA_X", "42")
    assert _interpolate({"a": ["${ATHENA_X:-0}"]}) == {"a": ["42"]}


def test_example_config_loads_with_the_example_env(monkeypatch):
    for line in ENV_EXAMPLE.read_text().splitlines():
        if "=" in line and not line.startswith("#"):
            key, _, value = line.partition("=")
            monkeypatch.setenv(key, value)
    cfg = load_config(EXAMPLE)
    assert cfg.reviewer("lead").telegram_id == 0


def test_config_lookup_order(tmp_path, monkeypatch):
    monkeypatch.delenv("ATHENA_CONFIG", raising=False)
    monkeypatch.setenv("ATHENA_HOME", str(tmp_path / "home"))
    monkeypatch.chdir(tmp_path)
    assert config_path() == tmp_path / "home" / "athena.yaml"  # device-wide by default
    (tmp_path / "athena.yaml").write_text("organization_id: project\n")
    assert config_path().resolve() == (tmp_path / "athena.yaml").resolve()  # a project or deployment overrides it
    monkeypatch.setenv("ATHENA_CONFIG", "/etc/athena.yaml")
    assert config_path() == Path("/etc/athena.yaml")


def test_dotenv_fills_gaps_but_never_overrides(tmp_path, monkeypatch):
    for key in ("ATHENA_A", "ATHENA_B", "ATHENA_C", "ATHENA_D"):
        monkeypatch.setenv(key, "")
        monkeypatch.delenv(key)
    monkeypatch.setenv("ATHENA_D", "from-shell")
    env = tmp_path / ".env"
    env.write_text("# comment\nATHENA_A=plain\nexport ATHENA_B='quoted value'\nATHENA_C=\"x=y\"\nATHENA_D=from-file\nnot a line\n")
    load_env(env)
    assert (os.environ["ATHENA_A"], os.environ["ATHENA_B"], os.environ["ATHENA_C"]) == ("plain", "quoted value", "x=y")
    assert os.environ["ATHENA_D"] == "from-shell"
