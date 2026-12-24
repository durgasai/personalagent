"""Wait for a generated GitHub Actions deployment and verify its local URL."""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from .generator import AgentError
from .runner import run_local_command


@dataclass(frozen=True)
class DeploymentResult:
    run_id: int
    url: str
    http_status: int


def verify_deployment(
    repository: str,
    project: Path,
    host_port: int,
    *,
    require_http_success: bool = False,
    timeout_seconds: int = 900,
) -> DeploymentResult:
    """Wait for this project's Actions run, then check its local application URL."""
    head_sha = run_local_command(["git", "rev-parse", "HEAD"], cwd=project).strip()
    if not re.fullmatch(r"[0-9a-fA-F]{40,64}", head_sha):
        raise AgentError("Could not identify the published project commit to verify.")

    run_id = _wait_for_actions_run(
        repository,
        head_sha,
        time.monotonic() + timeout_seconds,
    )
    url = f"http://localhost:{host_port}"
    status = _wait_for_http_response(
        url,
        time.monotonic() + 60,
        require_http_success,
    )
    return DeploymentResult(run_id=run_id, url=url, http_status=status)


def _wait_for_actions_run(repository: str, head_sha: str, deadline: float) -> int:
    while time.monotonic() < deadline:
        output = run_local_command(
            [
                "gh",
                "run",
                "list",
                "--repo",
                repository,
                "--limit",
                "20",
                "--json",
                "databaseId,headSha,status,conclusion",
            ]
        )
        try:
            runs = json.loads(output)
        except json.JSONDecodeError as error:
            raise AgentError("GitHub returned invalid Actions run data.") from error
        if not isinstance(runs, list):
            raise AgentError("GitHub Actions run data was not a list.")
        matching = next(
            (
                run
                for run in runs
                if isinstance(run, dict) and run.get("headSha") == head_sha
            ),
            None,
        )
        if matching is not None:
            run_id = matching.get("databaseId")
            status = matching.get("status")
            if not isinstance(run_id, int):
                raise AgentError("GitHub did not return an ID for the deployment run.")
            if status == "completed":
                if matching.get("conclusion") != "success":
                    raise AgentError(
                        f"GitHub Actions run {run_id} completed with "
                        f"{matching.get('conclusion') or 'no conclusion'}."
                    )
                return run_id
        time.sleep(3)
    raise AgentError(
        "Timed out waiting for the published commit's GitHub Actions deployment to finish."
    )


def _wait_for_http_response(url: str, deadline: float, require_success: bool) -> int:
    last_error = "no HTTP response"
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=5) as response:
                status = response.getcode()
            if 200 <= status < 400 or (not require_success and 400 <= status < 500):
                return status
            last_error = f"HTTP {status}"
        except urllib.error.HTTPError as error:
            if not require_success and 400 <= error.code < 500:
                return error.code
            last_error = f"HTTP {error.code}"
        except (urllib.error.URLError, TimeoutError) as error:
            last_error = str(error)
        time.sleep(2)
    raise AgentError(f"Deployment URL {url} did not respond successfully: {last_error}.")
