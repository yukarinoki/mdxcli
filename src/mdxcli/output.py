"""Output formatting: --json, --table, or text for humans (pretty.py) (SPEC.md §3.3)."""

from __future__ import annotations

import json
from typing import Any, Callable, Sequence

import click

from .ui import _display_width, _style


def _cell(value: Any) -> str:
    if value is None:
        return "-"
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def emit(
    data: Any,
    fmt: str,
    text: Callable[[Any], None] | None = None,
    columns: Sequence[str] | None = None,
    rows_key: str | None = None,
) -> None:
    """Print data. `text` renders it for humans. Table rows come from data (a list) or data[rows_key]."""
    if fmt == "text" and text:
        text(data)
        return
    if fmt == "json":
        click.echo(json.dumps(data, ensure_ascii=False, indent=2))
        return
    rows = data[rows_key] if rows_key else data
    if isinstance(rows, dict):  # a single object: one field per line
        rows, columns = [{"field": k, "value": v} for k, v in rows.items() if k != "raw"], ("field", "value")
    if not isinstance(rows, list):
        click.echo(_cell(rows))
        return
    if not columns:
        columns = list(rows[0].keys()) if rows and isinstance(rows[0], dict) else []
        columns = [c for c in columns if c != "raw"]
    cells = [[_cell(r.get(c)) for c in columns] for r in rows]
    widths = [max([_display_width(c)] + [_display_width(row[i]) for row in cells]) for i, c in enumerate(columns)]

    def fmt_row(values):
        return "  ".join(v + " " * (w - _display_width(v)) for v, w in zip(values, widths)).rstrip()

    click.echo(fmt_row([c.upper() for c in columns]))
    for row in cells:
        click.echo(fmt_row(row))


def emit_error(err: dict[str, Any], fmt: str) -> None:
    if fmt == "json":
        click.echo(json.dumps(err, ensure_ascii=False), err=True)
    else:
        e = err["error"]
        click.echo(f"{_style('✘ Error:', 'red', True)} {e['message']}", err=True)
        cands = e.get("details", {}).get("candidates")
        if cands:
            for c in cands:
                click.echo(f"  {c.get('id')}  {c.get('name')}  {c.get('status')}", err=True)
