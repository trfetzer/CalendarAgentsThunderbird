"""CLI entrypoints for the local-first scheduling agent.

This stitches together the daemon loop, Flask UI, and utility commands
so we can iterate quickly while keeping the architecture separable.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Optional

import typer

from .config import AgentConfig, load_config
from .daemon import AgentDaemon
from .ui.app import create_app

cli = typer.Typer(help="Calendar agent control surface")


@cli.command()
def run_daemon(
    config_path: Path = typer.Option(
        Path("config.yaml"), exists=True, readable=True, help="Path to agent config"
    ),
) -> None:
    """Start the long-running agent daemon."""

    config = load_config(config_path)
    daemon = AgentDaemon(config)
    asyncio.run(daemon.run())


@cli.command()
def run_ui(
    config_path: Path = typer.Option(
        Path("config.yaml"), exists=True, readable=True, help="Path to agent config"
    ),
    host: str = typer.Option("127.0.0.1", help="UI bind host"),
    port: int = typer.Option(5001, help="UI bind port"),
) -> None:
    """Launch the minimal authorization & audit UI."""

    config = load_config(config_path)
    app = create_app(config, config_path)
    app.run(host=host, port=port, debug=config.debug_ui)


@cli.command()
def init_config(
    path: Path = typer.Option(Path("config.yaml"), help="Where to write the config"),
    email: str = typer.Option(..., prompt=True, help="Agent email identity"),
    imap_host: str = typer.Option(..., prompt=True, help="IMAP host (e.g. imap.gmail.com)"),
    smtp_host: str = typer.Option(..., prompt=True, help="SMTP host (e.g. smtp.gmail.com)"),
    app_password: str = typer.Option(..., prompt=True, hide_input=True, help="Gmail app password"),
    meeting_title: str = typer.Option("Meeting", prompt=True, help="Default meeting title"),
    meeting_location: str = typer.Option("", prompt=True, help="Default meeting location/link (e.g. Zoom/Meet URL)"),
    meeting_description: str = typer.Option("", prompt=True, help="Default meeting description"),
    default_duration_minutes: int = typer.Option(30, prompt=True, help="Default meeting duration in minutes"),
    persona: str = typer.Option("concise", prompt=True, help="Response persona: concise|warm|friendly"),
) -> None:
    """Generate a starter config file with secure defaults."""

    cfg = AgentConfig(
        email=email,
        imap_host=imap_host,
        smtp_host=smtp_host,
        app_password=app_password,
        meeting_title=meeting_title,
        meeting_location=meeting_location,
        meeting_description=meeting_description,
        default_duration_minutes=default_duration_minutes,
        persona=persona,
    )
    path.write_text(cfg.model_dump_yaml())
    typer.secho(f"Wrote config to {path}", fg=typer.colors.GREEN)


@cli.command()
def keygen(
    config_path: Path = typer.Option(Path("config.yaml"), help="Existing config file"),
    overwrite: bool = typer.Option(False, help="Regenerate keys even if present"),
) -> None:
    """Create a long-term signing keypair and store it locally."""

    config = load_config(config_path)
    from .identity.keys import ensure_agent_keys

    ensure_agent_keys(config, overwrite=overwrite)
    typer.secho("Agent keypair ready", fg=typer.colors.GREEN)


@cli.command()
def doctor() -> None:
    """Quick health checks for config, keys, and environment."""

    from .diagnostics import run_diagnostics

    run_diagnostics()


def main() -> None:  # entrypoint for project.scripts
    cli()


if __name__ == "__main__":
    main()
