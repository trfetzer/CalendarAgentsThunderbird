"""Simple environment checks."""

from __future__ import annotations

from pathlib import Path

import typer


def run_diagnostics() -> None:
    paths = [Path("config.yaml"), Path("state/agent.key"), Path("state/agent.pub")]
    for p in paths:
        status = "exists" if p.exists() else "missing"
        typer.echo(f"{p}: {status}")
