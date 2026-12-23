"""OpenAI-backed application generation and output validation."""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from pathlib import PurePosixPath
from typing import Any


class AgentError(Exception):
    """An expected, user-actionable agent failure."""


MAX_FILES = 100
MAX_FILE_BYTES = 1_000_000
MAX_TOTAL_BYTES = 5_000_000
REQUIRED_FILES = {
    "README.md",
    ".github/workflows/deploy.yml",
    "k8s/deployment.yaml",
}
TEST_COMMAND = re.compile(
    r"\b(pytest|tox|unittest|npm\s+(?:run\s+)?test|"
    r"go\s+test|cargo\s+test|mvn\s+test|gradle\s+test|"
    r"dotnet\s+test|make\s+test)\b",
    re.IGNORECASE,
)

SYSTEM_PROMPT = """\
You generate complete, runnable application repositories from user requirements.
Return only a JSON object with one property, "files", mapping relative file paths
to UTF-8 text contents. Do not include markdown fences or explanations.
Include application source code, meaningful tests, README.md, k8s/deployment.yaml
with a Kubernetes Deployment, and .github/workflows/deploy.yml. The workflow
must define a "test" job and a "deploy" job; deploy must depend on test, run on
a self-hosted runner, and apply the Kubernetes manifests with kubectl. The test
job must run a recognizable test command (pytest, npm test, go test, cargo test,
mvn test, gradle test, dotnet test, tox, unittest, or make test). Never include
secrets, credentials, or real personal data. Do not include absolute paths or
files outside the project. Make the workflow match the app's stack.
"""


def validate_files(raw_files: Any) -> dict[str, str]:
    """Validate generated paths, sizes, and minimum deployable project shape."""
    if not isinstance(raw_files, dict) or not raw_files:
        raise AgentError('The model response must contain a non-empty "files" object.')
    if len(raw_files) > MAX_FILES:
        raise AgentError(f"Generated project exceeds the {MAX_FILES}-file limit.")

    files: dict[str, str] = {}
    total_bytes = 0
    for raw_path, content in raw_files.items():
        if not isinstance(raw_path, str) or not isinstance(content, str):
            raise AgentError("Generated file paths and contents must be strings.")
        if "\\" in raw_path:
            raise AgentError(f"Generated file path is not a safe relative path: {raw_path!r}")

        path = PurePosixPath(raw_path)
        if (
            path.is_absolute()
            or not path.parts
            or any(part in {"", ".", ".."} for part in path.parts)
            or ".git" in path.parts
            or "\x00" in raw_path
        ):
            raise AgentError(f"Generated file path is not allowed: {raw_path!r}")

        normalized = path.as_posix()
        if normalized in files:
            raise AgentError(f"Duplicate generated file path: {normalized}")
        if any(normalized.startswith(existing + "/") for existing in files):
            raise AgentError(f"Generated file conflicts with a parent file: {normalized}")
        if any(existing.startswith(normalized + "/") for existing in files):
            raise AgentError(f"Generated file conflicts with a child path: {normalized}")
        encoded = content.encode("utf-8")
        if len(encoded) > MAX_FILE_BYTES:
            raise AgentError(f"Generated file exceeds the 1 MB limit: {normalized}")
        total_bytes += len(encoded)
        if total_bytes > MAX_TOTAL_BYTES:
            raise AgentError("Generated project exceeds the 5 MB total size limit.")
        files[normalized] = content

    missing = REQUIRED_FILES - files.keys()
    if missing:
        raise AgentError("Generated project is missing required files: " + ", ".join(sorted(missing)))

    workflow = files[".github/workflows/deploy.yml"]
    test_job = _job_block(workflow, "test")
    deploy_job = _job_block(workflow, "deploy")
    if test_job is None or deploy_job is None:
        raise AgentError("The deploy workflow must define separate test and deploy jobs.")
    if not re.search(r"(?m)^\s{4}needs:\s*test\s*$", deploy_job):
        raise AgentError("The deploy job must depend on the test job.")
    if not re.search(
        r"(?m)^\s{4}runs-on:\s*(?:self-hosted\b|\[[^\]]*\bself-hosted\b[^\]]*\])",
        deploy_job,
        re.IGNORECASE,
    ):
        raise AgentError("The deploy workflow must target a self-hosted runner.")
    if not re.search(r"\bkubectl\s+apply\b", deploy_job):
        raise AgentError("The deploy workflow must apply Kubernetes manifests with kubectl.")
    if not TEST_COMMAND.search(test_job):
        raise AgentError("The deploy workflow must include a recognizable test command.")
    if not re.search(r"(?m)^\s*kind:\s*Deployment\s*$", files["k8s/deployment.yaml"]):
        raise AgentError("k8s/deployment.yaml must define a Kubernetes Deployment.")
    return files


def _job_block(workflow: str, name: str) -> str | None:
    match = re.search(
        rf"(?ms)^  {re.escape(name)}:[ \t]*\n(.*?)(?=^  [A-Za-z0-9_-]+:[ \t]*$|\Z)",
        workflow,
    )
    return match.group(1) if match else None


def generate_project(requirements: str, model: str | None = None) -> dict[str, str]:
    """Request a project from the OpenAI Chat Completions API."""
    api_key = os.environ.get("OPENAI_API_KEY")
    if not api_key:
        raise AgentError("Set OPENAI_API_KEY before generating an application.")

    selected_model = model or os.environ.get("OPENAI_MODEL", "gpt-4o-mini")
    payload = {
        "model": selected_model,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": requirements},
        ],
    }
    request = urllib.request.Request(
        "https://api.openai.com/v1/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            result = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        detail = error.read().decode("utf-8", errors="replace")
        raise AgentError(f"OpenAI API returned HTTP {error.code}: {detail}") from error
    except (urllib.error.URLError, TimeoutError) as error:
        raise AgentError(f"Could not reach the OpenAI API: {error}") from error
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise AgentError("OpenAI returned an invalid JSON response.") from error

    try:
        content = result["choices"][0]["message"]["content"]
        response_data = json.loads(content)
    except (KeyError, IndexError, TypeError, json.JSONDecodeError) as error:
        raise AgentError("OpenAI response did not contain the expected JSON file map.") from error
    return validate_files(response_data.get("files"))
