"""Export the frozen public run and explicitly shareable review chains."""

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path
from typing import Any
from zipfile import ZIP_DEFLATED, ZipFile

from ..io import atomic_write_text, dump_data, load_data
from ..resources import installed_share_root
from ..utils.hashing import sha256_file
from .protocol import verify_public_cases
from .reporting import development_checks, write_report
from .review import export_review, exportable_history
from .runner import rebuild, unit_path

# The source copy lets an unpacked run replay a dirty/editable installation.
# Include named runtime modules only. Never traverse a checkout, run or environment.
RUNTIME_MODULES = {
    "": "__init__ __main__ cli config constants io resources",
    "analytics": "__init__ derived validation",
    "evals": "__init__ aggregate benchmark runner",
    "experiment": "__init__ bundle cli comparison inputs protocol reporting review runner transport",
    "graders": "__init__ deterministic",
    "longitudinal": "__init__ store",
    "models": "__init__ audit benchmark common context run track",
    "providers": "__init__ base openai_provider replay rule_based",
    "rendering": "__init__ markdown",
    "skills": "__init__ loader",
    "utils": "__init__ git hashing time",
}

REPORT_FILES = (
    "report.html",
    "report.md",
    "report.json",
    "paired-table.json",
    "review/packet.html",
    "review/response-template.json",
    "review-map.json",
)


def _run_files(root: Path, protocol: dict[str, Any]) -> list[Path]:
    return [
        root / "protocol.json",
        root / "identity.json",
        *(unit_path(root, u) for u in protocol["order"]),
    ]


def _report_files(root: Path, protocol: dict[str, Any]) -> list[Path]:
    return [
        *(root / name for name in REPORT_FILES),
        *(root / "cases" / (c + ".html") for c in protocol["case_ids"]),
    ]


def _regular(root: Path, path: Path) -> None:
    if not path.is_file() or path.resolve() != root.resolve() / path.relative_to(root):
        raise ValueError(f"{path}: expected an ordinary file inside this experiment.")


def write_checksums(root: Path, files: list[Path]) -> None:
    lines = []
    for file in sorted(set(files)):
        _regular(root, file)
        lines.append(f"{sha256_file(file)}  {file.relative_to(root).as_posix()}")
    atomic_write_text(root / "SHA256SUMS", "\n".join(lines) + "\n")


def run_checksums(root: Path, protocol: dict[str, Any]) -> None:
    files = _run_files(root, protocol) + _report_files(root, protocol)
    for name in (
        "review-extras.json",
        "review-history.json",
        "review-fixture-example.json",
        "development-checks.json",
    ):
        if (root / name).exists():
            files.append(root / name)
    if (root / "REBUILD.md").is_file() and (root / "runtime").is_dir():
        files.extend(root / "runtime" / "endurance_agent_lab" / rel for rel in _runtime_sources())
        files.extend(
            [root / "runtime" / "LICENSE", root / "runtime" / "NOTICE", root / "REBUILD.md"]
        )
    write_checksums(root, files)


def _runtime_sources() -> list[Path]:
    sources = [
        Path(sub) / (name + ".py")
        for sub, modules in RUNTIME_MODULES.items()
        for name in modules.split()
    ]
    sources.extend(
        Path("rendering/templates") / name
        for name in (
            "paired-report.html.j2",
            "paired-case.html.j2",
            "paired-review.html.j2",
            "run-report.html.j2",
        )
    )
    return sources


def _copy_runtime(stage: Path) -> list[Path]:
    pkg = Path(__file__).resolve().parents[1]
    files = []
    for rel in _runtime_sources():
        _regular(pkg, pkg / rel)
        dest = stage / "runtime" / "endurance_agent_lab" / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(pkg / rel, dest)
        files.append(dest)
    for name in ("LICENSE", "NOTICE"):
        # Resource resolver normally prefers cwd. Copy only the project's own legal notices.
        project = pkg.parents[1]
        if (project / ".git").exists():
            origin = project / name
        elif pkg.parent.name == "runtime" and (pkg.parent / name).is_file():
            origin = pkg.parent / name
        else:
            origin = installed_share_root() / name
        dest = stage / "runtime" / name
        shutil.copyfile(origin, dest)
        files.append(dest)
    return files


def export_bundle(root: Path, protocol: dict[str, Any], output: Path) -> None:
    verify_public_cases(protocol)
    if output.exists():
        raise ValueError(f"{output} exists. Select a new archive filename.")
    if output.resolve().is_relative_to(root.resolve()):
        raise ValueError("Choose an archive destination outside the experiment directory.")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as temp:
        stage = Path(temp) / "run"
        stage.mkdir()
        files = []
        for origin in _run_files(root, protocol):
            _regular(root, origin)
            dest = stage / origin.relative_to(root)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(origin, dest)
            files.append(dest)
        # Rebuild every public-facing report from authorized records. Local report files
        # may contain private reviewer metadata or notes.
        for name in ("review-extras.json", "review-history.json"):
            if (root / name).exists():
                _regular(root, root / name)
        checks = development_checks(root, protocol)
        if checks is not None:
            files.append(dump_data(checks, stage / "development-checks.json"))
        if (root / "review-extras.json").exists():
            files.append(
                dump_data(load_data(root / "review-extras.json"), stage / "review-extras.json")
            )
        public_reviews = exportable_history(root)
        if public_reviews:
            files.append(dump_data(public_reviews, stage / "review-history.json"))
        frozen, records = rebuild(stage)
        export_review(stage, frozen, records)
        if frozen["provider"] == "synthetic":
            from .review import write_fixture_example

            write_fixture_example(stage, frozen, records)
            if (stage / "review-fixture-example.json").exists():
                files.append(stage / "review-fixture-example.json")
        write_report(stage, frozen, records)
        files.extend(_report_files(stage, frozen))
        files.extend(_copy_runtime(stage))
        guide = stage / "REBUILD.md"
        atomic_write_text(
            guide,
            """# Rebuild this public paired experiment

Unpack in a new directory and enter it. Check the original bytes before rebuilding.

```sh
shasum -a 256 -c SHA256SUMS
PYTHONPATH=runtime python -m endurance_agent_lab experiment report .
```

Use the Python and dependencies listed in identity.json. The runtime directory includes
the source used for this export. With the dependencies installed, replay needs no network,
checkout, API key, or current benchmark files. The report and paired table use recorded
attempts and the frozen protocol. The review summary includes only authorized revisions.

To start an independent run from these exact requests, use
`PYTHONPATH=runtime python -m endurance_agent_lab experiment run --from-snapshot . --runs-dir ../runs`.
A real OpenAI run needs the SDK, model access, credentials and call authorization.
Remote responses may differ. A synthetic fixture always generates synthetic responses.
""",
        )
        files.append(guide)
        write_checksums(stage, files)
        archive = Path(temp) / "result.zip"
        with ZipFile(archive, "w", compression=ZIP_DEFLATED) as z:
            for path in sorted([*files, stage / "SHA256SUMS"]):
                z.write(path, path.relative_to(stage))
        # Atomic publication without overwriting a concurrently created file.
        os.link(archive, output)
