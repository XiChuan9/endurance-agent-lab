"""CLI for paired audit experiments. Every mutating operation uses the run coordinator."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Annotated, Any

import typer

from ..config import load_dotenv
from .bundle import export_bundle, run_checksums
from .protocol import resolve
from .reporting import write_report
from .review import export_review, import_review, write_fixture_example
from .runner import initialize, locked, rebuild, start
from .runner import resume as resume_run

app = typer.Typer(
    help="Freeze, run, replay and review paired public audits.",
    no_args_is_help=True,
    pretty_exceptions_enable=False,
)
DEFAULT_CONFIG = Path("experiments/paired-audit-v1.yaml")


def _describe(p: dict[str, Any], destination: Path) -> None:
    typer.echo(
        json.dumps(
            {
                "phase": p["phase"],
                "provider": p["provider"],
                "model": p["model"],
                "generation": p["generation"],
                "timeout_seconds": p["timeout_seconds"],
                "cases": len(p["case_ids"]),
                "conditions": p["conditions"],
                "repeats": p["repeats"],
                "planned_units": len(p["order"]),
                "maximum_visible_attempts": len(p["order"]) * p["max_attempts"],
                "output_parent": str(destination),
                "protocol_hash": p["protocol_hash"],
            },
            indent=2,
        )
    )


def _refresh(
    root: Path,
    p: dict[str, Any],
    rows: list[dict[str, Any]],
    *,
    extras: tuple[tuple[str, int], ...] = (),
) -> None:
    export_review(root, p, rows, extras=extras)
    if p["provider"] == "synthetic":
        write_fixture_example(root, p, rows)
    write_report(root, p, rows)
    run_checksums(root, p)


@app.command()
def validate(config: Path = DEFAULT_CONFIG) -> None:
    """Validate public resources and display the frozen design without calling a model."""
    _describe(resolve(config), Path(os.getenv("EAL_RUNS_DIR", "runs")))


@app.command()
def run(
    config: Annotated[Path | None, typer.Option(help="Versioned experiment configuration.")] = None,
    resume: Annotated[
        Path | None, typer.Option(help="Continue unfinished units from a frozen run.")
    ] = None,
    from_snapshot: Annotated[
        Path | None, typer.Option(help="Start a new run from these frozen inputs.")
    ] = None,
    runs_dir: Annotated[
        Path | None, typer.Option(help="Parent for new experiment directories.")
    ] = None,
    pilot: Annotated[
        bool, typer.Option(help="Run the prespecified six cases once per arm.")
    ] = False,
    dry_run: bool = False,
    prepare_only: Annotated[
        bool,
        typer.Option(help="Freeze pending units and make a report without calling the provider."),
    ] = False,
) -> None:
    """Execute independent paired requests, or display the planned request budget."""
    load_dotenv()
    dest = runs_dir or Path(os.getenv("EAL_RUNS_DIR", "runs"))
    if resume is not None:
        if any((config, from_snapshot, runs_dir, pilot, dry_run, prepare_only)):
            raise typer.BadParameter(
                "--resume uses only the frozen experiment. Remove other options."
            )
        root = resume
        with locked(root):
            frozen, _ = rebuild(root)
            _describe(frozen, root)
        resume_run(root)
    else:
        if from_snapshot is not None:
            if config or pilot:
                raise typer.BadParameter("--from-snapshot uses the saved configuration and phase.")
            with locked(from_snapshot):
                p, _ = rebuild(from_snapshot)
        else:
            p = resolve(config or DEFAULT_CONFIG, pilot=pilot)
        _describe(p, dest)
        if dry_run:
            return
        root = initialize(p, dest) if prepare_only else start(p, dest)
    with locked(root):
        frozen, rows = rebuild(root)
        _refresh(root, frozen, rows)
    typer.echo(f"Experiment directory: {root}")
    typer.echo(f"Report: {root / 'report.html'}")


@app.command()
def report(run_dir: Path) -> None:
    """Reparse saved responses, check identities and rebuild report files offline."""
    with locked(run_dir):
        p, rows = rebuild(run_dir)
        _refresh(run_dir, p, rows)
    typer.echo(str(run_dir / "report.html"))


@app.command("review-export")
def review_export(
    run_dir: Path,
    extra: Annotated[
        list[str] | None, typer.Option(help="Optional post-hoc case:repeat pair.")
    ] = None,
) -> None:
    """Write the coach packet and blank response template. Keep the mapping with the coordinator."""
    extras = []
    for value in extra or []:
        try:
            case_id, repeat = value.split(":")
            extras.append((case_id, int(repeat)))
        except ValueError as exc:
            raise typer.BadParameter("Use --extra END-001:2 for a post-hoc review.") from exc
    with locked(run_dir):
        p, rows = rebuild(run_dir)
        _refresh(run_dir, p, rows, extras=tuple(extras))
    typer.echo(str(run_dir / "review"))


@app.command("review-import")
def review_import(
    run_dir: Path, file: Annotated[Path, typer.Option(exists=True, dir_okay=False)]
) -> None:
    """Validate and import a completed form, then rebuild coverage and scores."""
    with locked(run_dir):
        p, rows = rebuild(run_dir)
        import_review(run_dir, p, rows, file)
        _refresh(run_dir, p, rows)
    typer.echo(str(run_dir / "report.html"))


@app.command("export")
def export(run_dir: Path, output: Annotated[Path, typer.Option(help="New ZIP filename.")]) -> None:
    """Make a portable local package containing public inputs and opted-in review records."""
    with locked(run_dir):
        p, _ = rebuild(run_dir)
        export_bundle(run_dir, p, output)
    typer.echo(str(output))
