"""The terminal banner: Athena's muse, owl, and hourglass, then her name.

Terminals that draw pictures (kitty, Ghostty, iTerm2, WezTerm, Warp) get the image itself, gold lines on a transparent
background. Every other terminal gets the same picture in braille dots.
"""

from __future__ import annotations

import base64
import os
import shutil
from collections.abc import Mapping
from pathlib import Path

ASSETS = Path(__file__).parent / "assets"
IMAGE = ASSETS / "muse.png"
BRAILLE = ASSETS / "muse.txt"
PICTURE_COLUMNS = 40

WORDMARK = """\
 █████╗ ████████╗██╗  ██╗███████╗███╗   ██╗ █████╗
██╔══██╗╚══██╔══╝██║  ██║██╔════╝████╗  ██║██╔══██╗
███████║   ██║   ███████║█████╗  ██╔██╗ ██║███████║
██╔══██║   ██║   ██╔══██║██╔══╝  ██║╚██╗██║██╔══██║
██║  ██║   ██║   ██║  ██║███████╗██║ ╚████║██║  ██║
╚═╝  ╚═╝   ╚═╝   ╚═╝  ╚═╝╚══════╝╚═╝  ╚═══╝╚═╝  ╚═╝"""
WIDTH = max(len(line) for line in WORDMARK.splitlines())

VIOLET = ("#D9CFFF", "#7A5CFF")  # the wordmark, top row to bottom (the console's accent)
GOLD = ("#F2C76E", "#C98A2E")  # the braille picture, top row to bottom (the image's own gold)
RESET = "\033[0m"


def image_protocol(env: Mapping[str, str] = os.environ) -> str | None:
    """Which inline-image escape this terminal understands, if any."""
    term, program = env.get("TERM", ""), env.get("TERM_PROGRAM", "")
    if env.get("TMUX") or term.startswith(("screen", "tmux")):
        return None  # multiplexers swallow image escapes
    if term in ("xterm-kitty", "xterm-ghostty") or env.get("KITTY_WINDOW_ID") or program == "ghostty":
        return "kitty"
    if program in ("iTerm.app", "WezTerm", "WarpTerminal") or env.get("LC_TERMINAL") == "iTerm2":
        return "iterm2"
    return None


def _gradient(start: str, end: str, steps: int) -> list[str]:
    a, b = ([int(c[i:i + 2], 16) for i in (1, 3, 5)] for c in (start, end))
    out = []
    for n in range(steps):
        t = n / max(1, steps - 1)
        r, g, bl = (round(x + (y - x) * t) for x, y in zip(a, b, strict=True))
        out.append(f"\033[38;2;{r};{g};{bl}m")
    return out


def _paint(lines: list[str], colours: tuple[str, str], colour: bool, indent: str = "") -> str:
    if not colour:
        return "".join(f"{indent}{line}\n" for line in lines)
    return "".join(f"{indent}{c}{line}{RESET}\n" for c, line in zip(_gradient(*colours, len(lines)), lines, strict=True))


def picture(protocol: str | None, colour: bool = True, indent: str = "") -> str:
    if protocol == "iterm2":
        data = IMAGE.read_bytes()
        return (f"{indent}\033]1337;File=inline=1;size={len(data)};width={PICTURE_COLUMNS};preserveAspectRatio=1:"
                f"{base64.b64encode(data).decode()}\a\n")
    if protocol == "kitty":
        data = base64.b64encode(IMAGE.read_bytes()).decode()
        chunks = [data[i:i + 4096] for i in range(0, len(data), 4096)]
        first = f"a=T,f=100,c={PICTURE_COLUMNS},"  # transmit and show a PNG, as wide as the braille version
        escapes = [f"\033_G{first if i == 0 else ''}q=2,m={int(i < len(chunks) - 1)};{chunk}\033\\"
                   for i, chunk in enumerate(chunks)]
        return indent + "".join(escapes) + "\n"
    return _paint(BRAILLE.read_text().splitlines(), GOLD, colour, indent)


def render(protocol: str | None, colour: bool = True) -> str:
    indent = " " * ((WIDTH - PICTURE_COLUMNS) // 2)
    return picture(protocol, colour, indent) + "\n" + _paint(WORDMARK.splitlines(), VIOLET, colour) + "\n"


def banner(env: Mapping[str, str] = os.environ) -> str:
    """The banner for this terminal, or "" when it is turned off or would not fit.

    ATHENA_BANNER=off hides it, =text forces braille, =image forces the picture; NO_COLOR drops the colours.
    """
    choice = env.get("ATHENA_BANNER", "auto")
    if choice == "off" or shutil.get_terminal_size().columns < WIDTH:
        return ""
    protocol = {"text": None, "image": image_protocol(env) or "iterm2"}.get(choice, image_protocol(env))
    return render(protocol, colour=not env.get("NO_COLOR"))
