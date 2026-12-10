from __future__ import annotations

import base64
import contextlib
import io
import re

import pytest
import yaml

from athena import banner, cli
from athena.config import load_config

ESCAPES = re.compile(r"\033\[[0-9;]*m")


class _Terminal(io.StringIO):
    def isatty(self) -> bool:
        return True


@pytest.mark.parametrize(("env", "protocol"), [
    ({"TERM": "xterm-kitty"}, "kitty"),
    ({"TERM_PROGRAM": "ghostty"}, "kitty"),
    ({"TERM_PROGRAM": "iTerm.app"}, "iterm2"),
    ({"LC_TERMINAL": "iTerm2"}, "iterm2"),
    ({"TERM_PROGRAM": "WezTerm"}, "iterm2"),
    ({"TERM_PROGRAM": "WarpTerminal"}, "iterm2"),
    ({"TERM_PROGRAM": "Apple_Terminal"}, None),
    ({"TERM_PROGRAM": "iTerm.app", "TMUX": "/tmp/tmux-1/default,1,0"}, None),
])
def test_image_protocol_detection(env, protocol):
    assert banner.image_protocol(env) == protocol


def test_text_banner_is_the_braille_picture_and_the_name():
    out = ESCAPES.sub("", banner.render(None))
    lines = out.splitlines()
    assert banner.WORDMARK.splitlines()[0] in lines and all(len(line) <= 80 for line in lines)
    assert banner.BRAILLE.read_text().splitlines()[0] in out
    assert "Agentic" not in out  # just the name


def test_no_color_means_no_colour_codes():
    assert "\033[" not in banner.banner({"NO_COLOR": "1", "ATHENA_BANNER": "text"})
    assert "\033[38;2;" in banner.banner({"ATHENA_BANNER": "text"})


def test_kitty_gets_the_png_in_chunks():
    out = banner.picture("kitty")
    chunks = re.findall(r"\033_G([^;]*);([^\033]*)\033\\", out)
    assert chunks[0][0].startswith("a=T,f=100,c=40,") and chunks[-1][0] == "q=2,m=0"
    assert all(c[0] == "q=2,m=1" for c in chunks[1:-1]) and all(len(c[1]) <= 4096 for c in chunks)
    assert base64.b64decode("".join(c[1] for c in chunks)) == banner.IMAGE.read_bytes()


def test_iterm2_gets_the_png_inline():
    out = banner.picture("iterm2")
    head, data = re.fullmatch(r"\033\]1337;File=([^:]*):([^\a]*)\a\n", out).groups()
    assert "inline=1" in head and "width=40" in head
    assert base64.b64decode(data) == banner.IMAGE.read_bytes()


def test_banner_can_be_turned_off():
    assert banner.banner({"ATHENA_BANNER": "off"}) == ""


def test_banner_shows_at_a_terminal_only(monkeypatch):
    monkeypatch.setenv("ATHENA_BANNER", "text")
    tty, log = _Terminal(), io.StringIO()
    monkeypatch.setattr("sys.stderr", tty)
    cli._banner()
    assert banner.WORDMARK.splitlines()[0] in ESCAPES.sub("", tty.getvalue())
    monkeypatch.setattr("sys.stderr", log)
    cli._banner()
    assert log.getvalue() == ""


TOKENS = ("ATHENA_LEAD_TOKEN", "ATHENA_AGENT1_TOKEN", "ATHENA_INTAKE_TOKEN", "ATHENA_MONITORING_TOKEN")


@pytest.fixture
def clean_env(monkeypatch):
    """init writes a .env that loading the config copies into os.environ; put those variables back afterwards."""
    for key in (*TOKENS, "ATHENA_CONFIG"):
        monkeypatch.setenv(key, "")
        monkeypatch.delenv(key)
    return monkeypatch


def test_init_greets_with_the_banner(tmp_path, clean_env):
    clean_env.setenv("ATHENA_BANNER", "text")
    tty = _Terminal()
    clean_env.setattr("sys.stderr", tty)
    clean_env.chdir(tmp_path)
    cli.main(["-c", str(tmp_path / "athena.yaml"), "init"])
    assert banner.WORDMARK.splitlines()[0] in ESCAPES.sub("", tty.getvalue()) and (tmp_path / "athena.yaml").exists()


def test_init_sets_up_athena_for_the_whole_device(tmp_path, clean_env):
    home, elsewhere = tmp_path / "home", tmp_path / "some-project"
    elsewhere.mkdir()
    clean_env.setenv("ATHENA_HOME", str(home))
    clean_env.chdir(elsewhere)
    cli.main(["init"])
    assert (home / "athena.yaml").exists() and not (elsewhere / "athena.yaml").exists()
    assert f"data_dir: {home.resolve() / 'data'}" in (home / "athena.yaml").read_text()
    env = home / ".env"
    assert env.stat().st_mode & 0o777 == 0o600 and (home / "data" / "athena.db").exists()
    lead = re.search(r"^ATHENA_LEAD_TOKEN=([0-9a-f]{32})$", env.read_text(), re.M).group(1)

    clean_env.delenv("ATHENA_LEAD_TOKEN")  # a fresh shell: nothing exported
    cfg = load_config()  # from any directory, without exporting anything
    assert cfg.source_path == str((home / "athena.yaml").resolve()) and cfg.reviewer("lead").token == lead

    with pytest.raises(SystemExit):
        cli.main(["init"])  # never overwrites without --force


def test_doctor_finds_the_device_config_from_anywhere(tmp_path, clean_env, capsys):
    clean_env.setenv("ATHENA_HOME", str(tmp_path / "home"))
    clean_env.chdir(tmp_path)
    cli.main(["init"])
    capsys.readouterr()
    cli.main(["doctor"])
    out = capsys.readouterr().out
    assert f"config {tmp_path / 'home' / 'athena.yaml'} (found)" in out and "web token set" in out


def test_doctor_counts_accounts_that_approve_instead_of_athena_yaml_reviewers(tmp_path, clean_env, capsys):
    """With accounts on, people approve with their own accounts (Settings → People): an empty `reviewers:` in
    athena.yaml is fine, and the doctor says how many accounts approve instead of "no reviewers" (round 9)."""
    clean_env.setenv("ATHENA_HOME", str(tmp_path / "home"))
    clean_env.setenv("ATHENA_SECRET_KEY", "k" * 40)
    clean_env.chdir(tmp_path)
    cli.main(["init"])
    cfg = tmp_path / "home" / "athena.yaml"
    data = yaml.safe_load(cfg.read_text())
    data["reviewers"], data["features"] = [], {**(data.get("features") or {}), "accounts": True}
    cfg.write_text(yaml.safe_dump(data, sort_keys=False))
    cli.main(["users", "add", "ada@example.com", "--role", "admin"])
    capsys.readouterr()
    with contextlib.suppress(SystemExit):
        cli.main(["doctor"])
    out = capsys.readouterr().out
    assert "no reviewers" not in out and "1 account approve customer messages (up to L5)" in out
