"""Terminal UI: boxes and prompts. Everything goes to stderr so stdout stays machine-readable."""

from __future__ import annotations

import sys
import unicodedata

import click

WIDTH = 64
NO_COLOR = False


def is_interactive() -> bool:
    """A human at a terminal: stdin and stderr are both TTYs."""
    return sys.stdin.isatty() and sys.stderr.isatty()


def _unicode_ok() -> bool:
    enc = (getattr(sys.stderr, "encoding", None) or "").lower()
    return "utf" in enc


def _chars() -> dict[str, str]:
    if _unicode_ok():
        return {"tl": "┌", "tr": "┐", "bl": "└", "br": "┘", "h": "─", "v": "│"}
    return {"tl": "+", "tr": "+", "bl": "+", "br": "+", "h": "-", "v": "|"}


def _display_width(text: str) -> int:
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text)


def _style(text: str, color: str | None, bold: bool = False) -> str:
    if NO_COLOR or not color:
        return text
    return click.style(text, fg=color, bold=bold)


def echo(text: str = "") -> None:
    click.echo(text, err=True)


class Box:
    """A framed panel. Input fields can be placed inside it with ask()."""

    def __init__(self, title: str | None = None, color: str | None = None, bold: bool = False):
        self.c = _chars()
        self.color = color
        self.bold = bold
        self.closed = False
        if title:
            head = f"{self.c['h']} {title} "
            top = self.c["tl"] + head + self.c["h"] * max(0, WIDTH - _display_width(head)) + self.c["tr"]
        else:
            top = self.c["tl"] + self.c["h"] * WIDTH + self.c["tr"]
        echo(_style(top, color, bold))

    def line(self, text: str = "", color: str | None = None, bold: bool = False) -> None:
        body = "  " + text
        pad = max(0, WIDTH - _display_width(body))
        v = _style(self.c["v"], self.color, self.bold)
        echo(f"{v}{_style(body, color, bold)}{' ' * pad}{v}")

    def ask(self, label: str, hide: bool = False, default: str | None = None) -> str:
        self.line(label)
        v = _style(self.c["v"], self.color, self.bold)
        return click.prompt(
            f"{v}  >",
            prompt_suffix=" ",
            hide_input=hide,
            default=default,
            show_default=False,
            err=True,
        )

    def close(self) -> None:
        if not self.closed:
            echo(_style(self.c["bl"] + self.c["h"] * WIDTH + self.c["br"], self.color, self.bold))
            self.closed = True


def hyperlink(url: str) -> str:
    """OSC 8 hyperlink when stderr is a terminal; plain text otherwise."""
    if NO_COLOR or not sys.stderr.isatty():
        return url
    return f"\033]8;;{url}\033\\{url}\033]8;;\033\\"
