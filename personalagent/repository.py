"""Safe project writing and explicit GitHub repository publishing."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

from .generator import AgentError

REPOSITORY_NAME = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


def validate_publish_destination(output: Path) -> Path:
    """Resolve an output path and reject publishing inside an existing Git repository."""
    destination = output.expanduser().resolve()
    probe = destination if destination.is_dir() else destination.parent
    while not probe.exists() or not probe.is_dir():
        probe = probe.parent

    try:
        result = subprocess.run(
            ["git", "-C", str(probe), "rev-parse", "--show-toplevel"],
            check=False,
            text=True,
            capture_output=True,
        )
    except FileNotFoundError as error:
        raise AgentError("Required command not found: git. Install Git before publishing.") from error

    if result.returncode == 0:
        repository_root = Path(result.stdout.strip()).resolve()
        try:
            destination.relative_to(repository_root)
        except ValueError:
            pass
        else:
            raise AgentError(
                f"Cannot publish a generated project inside existing Git repository "
                f"{repository_root}. Choose an --output path outside it, such as ../task-tracker."
            )
    elif "not a git repository" not in result.stderr.lower():
        details = result.stderr.strip() or result.stdout.strip()
        raise AgentError(f"Could not check the publish destination: {details}")

    return destination


def write_project(output: Path, files: dict[str, str]) -> Path:
    """Write validated files without overwriting an existing project."""
    destination = output.expanduser().resolve()
    if destination.exists() and (not destination.is_dir() or any(destination.iterdir())):
        raise AgentError(f"Output directory is not empty: {destination}")
    destination.mkdir(parents=True, exist_ok=True)

    for relative_path, content in files.items():
        target = destination.joinpath(*relative_path.split("/"))
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    return destination


def publish_repository(project: Path, repository: str) -> None:
    """Create and push a public GitHub repository using the authenticated gh CLI."""
    if not REPOSITORY_NAME.fullmatch(repository):
        raise AgentError("Repository must use the OWNER/NAME format.")
    if not project.is_dir():
        raise AgentError(f"Project directory does not exist: {project}")
    project = validate_publish_destination(project)

    _run(["gh", "auth", "status"], cwd=project, auth_check=True)
    _run(["git", "init"], cwd=project)
    _run(["git", "branch", "-M", "main"], cwd=project)
    _run(["git", "add", "--all"], cwd=project)
    _run(
        ["git", "-c", "user.name=Personal Agent", "-c",
         "user.email=personalagent@users.noreply.github.com", "commit", "-m",
         "Generate application"],
        cwd=project,
    )
    _run(
        [
            "gh", "repo", "create", repository, "--public",
            "--source", str(project), "--remote", "origin", "--push",
        ],
        cwd=project,
    )


def _run(arguments: list[str], cwd: Path, auth_check: bool = False) -> None:
    try:
        result = subprocess.run(
            arguments,
            cwd=cwd,
            check=False,
            text=True,
            capture_output=True,
        )
    except FileNotFoundError as error:
        executable = arguments[0]
        hint = "Install GitHub CLI (`gh`) and authenticate with `gh auth login`." if executable == "gh" else "Install Git."
        raise AgentError(f"Required command not found: {executable}. {hint}") from error
    if result.returncode:
        if auth_check:
            raise AgentError("GitHub CLI is not authenticated. Run `gh auth login` and try again.")
        details = result.stderr.strip() or result.stdout.strip()
        raise AgentError(f"Command failed ({' '.join(arguments)}): {details}")
