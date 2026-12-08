"""Output formatting: text (default), --table, --json (SPEC.md §3.3)."""

from __future__ import annotations

import json
import sys
from typing import Any, Sequence

import click

from .ui import _display_width


def _cell(value: Any) -> str:
    if value is None:
        return "-"
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def emit(data: Any, fmt: str, columns: Sequence[str] | None = None, rows_key: str | None = None) -> None:
    """Print data. For table/text, rows come from data (a list) or data[rows_key]."""
    if fmt == "json":
        click.echo(json.dumps(data, ensure_ascii=False, indent=2))
        return
    rows = data[rows_key] if rows_key else data
    if isinstance(rows, dict):  # a single object: one field per line
        fields = [(k, _cell(v)) for k, v in rows.items() if k != "raw"]
        if fmt == "text":
            for k, v in fields:
                click.echo(f"{k}: {v}")
            return
        rows, columns = [{"field": k, "value": v} for k, v in fields], ("field", "value")
    if not isinstance(rows, list):
        click.echo(_cell(rows))
        return
    if not columns:
        columns = list(rows[0].keys()) if rows and isinstance(rows[0], dict) else []
        columns = [c for c in columns if c != "raw"]
    if fmt == "text":
        for r in rows:
            click.echo("\t".join(_cell(r.get(c)) for c in columns))
        return
    # table
    cells = [[_cell(r.get(c)) for c in columns] for r in rows]
    widths = [max([_display_width(c)] + [_display_width(row[i]) for row in cells]) for i, c in enumerate(columns)]

    def fmt_row(values):
        return "  ".join(v + " " * (w - _display_width(v)) for v, w in zip(values, widths)).rstrip()

    click.echo(fmt_row([c.upper() for c in columns]))
    for row in cells:
        click.echo(fmt_row(row))


def emit_error(err: dict[str, Any], fmt: str) -> None:
    if fmt == "json":
        print(json.dumps(err, ensure_ascii=False), file=sys.stderr)
    else:
        e = err["error"]
        print(f"error ({e['code']}): {e['message']}", file=sys.stderr)
        cands = e.get("details", {}).get("candidates")
        if cands:
            for c in cands:
                print(f"  {c.get('id')}  {c.get('name')}  {c.get('status')}", file=sys.stderr)
