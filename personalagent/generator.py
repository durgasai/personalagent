"""OpenAI-backed application generation and output validation."""

from __future__ import annotations

import json
import os
import re
import shlex
import ssl
import urllib.error
import urllib.request
from pathlib import PurePosixPath
from typing import Any

import certifi


class AgentError(Exception):
    """An expected, user-actionable agent failure."""


MAX_FILES = 100
MAX_FILE_BYTES = 1_000_000
MAX_TOTAL_BYTES = 5_000_000
REQUIRED_FILES = {
    "README.md",
    "Dockerfile",
    ".github/workflows/deploy.yml",
    "k8s/namespace.yaml",
    "k8s/deployment.yaml",
    "k8s/service.yaml",
}
TEST_COMMAND = re.compile(
    r"\b(pytest|tox|unittest|npm\s+(?:run\s+)?test|"
    r"pnpm\s+(?:run\s+)?test|yarn\s+(?:run\s+)?test|bun\s+test|"
    r"npx\s+(?:jest|vitest|playwright)(?:\s+(?:run|test))?|"
    r"node\s+--test|npx\s+mocha|phpunit|bundle\s+exec\s+rspec|"
    r"go\s+test|cargo\s+test|mvn\s+test|gradle\s+test|"
    r"dotnet\s+test|make\s+test)\b",
    re.IGNORECASE,
)

SYSTEM_PROMPT = """\
You generate complete, runnable application repositories from user requirements.
Return only a JSON object with one property, "files", mapping relative file paths
to UTF-8 text contents. Do not include markdown fences or explanations.
Include application source code, meaningful tests, a Dockerfile, README.md,
k8s/namespace.yaml with a dedicated Namespace, k8s/deployment.yaml with a
Deployment, k8s/service.yaml with a Service, and .github/workflows/deploy.yml.
For task or todo trackers, implement stable task IDs, GET/POST/PUT/DELETE
endpoints, including GET by task ID with a 404 for missing IDs. Keep the API
paths, data fields, and status codes consistent across the app, tests, browser
UI, and README curl examples. Tests must verify fetching an updated task by ID
and fetching a deleted task returns 404. Keep tests independent by resetting
in-memory state between tests or using unique fixtures, and use the ID returned
by each POST instead of assuming an ID such as 1. Make the browser UI
interactive: add tasks, edit them, mark them complete, and delete them through
the API.
For Python projects, use Python 3.11 and actions/setup-python@v5 in GitHub
Actions. When using Flask, pin Flask 3.1.2 for compatibility with current
Werkzeug releases.
Give the Namespace a DNS-label name derived from the app name, use that same
name for the Deployment and Service, and set the same metadata.namespace on the
Deployment and Service. The Service must use type NodePort and the stable
nodePort 30080. The Dockerfile must build the app, expose its port, and run it
listening on 0.0.0.0. Set imagePullPolicy: IfNotPresent in the Deployment.
The workflow must define a
"test" job and a "deploy" job; deploy must depend on test and run on a
self-hosted runner labeled "local-k8s", and deploy must run only when
github.event_name is "push" and github.ref is "refs/heads/main" so pull-request
code cannot execute on the local runner. Set this job-level condition exactly:
if: github.event_name == 'push' && github.ref == 'refs/heads/main'. In deploy,
apply namespace.yaml before
the other manifests, then set the image and wait for rollout with
"--namespace <namespace-name>". After a successful rollout, discover the host
port mapped to 30080/tcp on "${cluster}-control-plane" with "docker port" and
write "http://localhost:<host-port>" to GITHUB_STEP_SUMMARY; fail clearly if
the cluster has no such host-port mapping. This URL is for access from the Mac
running Kind; NodePort is not a public internet endpoint by itself. Explain
that the host binding and firewall determine whether other LAN devices can
also reach it. Before applying the Service, query Services across all
namespaces and check whether another Service already owns NodePort 30080,
excluding `own_service="${namespace}/${app_name}"` so redeploys work. List
namespace/name and each service port's nodePort with kubectl jsonpath, then use
awk to detect 30080 only on rows whose service name differs from own_service.
If it is occupied, fail with the message "NodePort 30080 is already assigned"
instead of picking another port because the Kind host mapping is pinned to
30080. Kubernetes remains the final authority and may reject an assignment if
a concurrent deployment claims the port. The test job must run a recognizable
test command (pytest, npm test, go test, cargo test, mvn test, gradle test,
dotnet test, tox, unittest, or make test). The deploy job must build the Docker
image, load it into the local Kind cluster with "kind load docker-image
<image> --name \"$cluster\"", apply the Kubernetes manifests, update the
Deployment to use the built image, and wait with "kubectl rollout status".
Determine the Kind cluster name from the active "kind-<cluster-name>"
kubectl context. Never include secrets,
credentials, or real personal data. Add "$HOME/.local/bin" and
"$HOME/.docker/bin" to the deploy job's GITHUB_PATH for this macOS runner.
Configure noninteractive Docker access by reading the current context's Docker
endpoint into DOCKER_HOST and using an empty DOCKER_CONFIG under RUNNER_TEMP,
so public base-image pulls do not try to unlock a user's keychain. Include
README instructions for accessing the app through the NodePort URL shown in
the workflow summary, and explain that it targets the Kind host rather than a
public endpoint, with LAN accessibility depending on host binding and firewall.
Do not include absolute paths or files outside the project. Make the workflow
match the app's stack.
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
    deploy_condition = re.search(r"(?m)^\s{4}if:\s*(.+)$", deploy_job)
    if (
        deploy_condition is None
        or not re.search(r"github\.event_name\s*==\s*['\"]push['\"]", deploy_condition.group(1))
        or not re.search(
            r"github\.ref\s*==\s*['\"]refs/heads/main['\"]",
            deploy_condition.group(1),
        )
    ):
        raise AgentError(
            "The deploy job must be restricted to pushes to main to protect the self-hosted runner."
        )
    runner_selector = re.search(r"(?m)^\s{4}runs-on:\s*(.+)$", deploy_job)
    if (
        runner_selector is None
        or not re.search(r"\bself-hosted\b", runner_selector.group(1), re.IGNORECASE)
        or not re.search(r"\blocal-k8s\b", runner_selector.group(1), re.IGNORECASE)
    ):
        raise AgentError("The deploy workflow must target a self-hosted runner labeled local-k8s.")
    if not re.search(r"\bkubectl\s+apply\b", deploy_job):
        raise AgentError("The deploy workflow must apply Kubernetes manifests with kubectl.")
    namespace_apply = deploy_job.find("kubectl apply -f k8s/namespace.yaml")
    deployment_apply = deploy_job.find("kubectl apply -f k8s/deployment.yaml")
    service_apply = deploy_job.find("k8s/service.yaml")
    if (
        namespace_apply < 0
        or deployment_apply < 0
        or service_apply < 0
        or namespace_apply > deployment_apply
        or namespace_apply > service_apply
    ):
        raise AgentError("The workflow must apply the namespace before the application manifests.")
    if not _has_nodeport_availability_check(deploy_job):
        raise AgentError("The workflow must check NodePort 30080 availability before applying the Service.")
    if not re.search(r"\bdocker\s+build\b", deploy_job):
        raise AgentError("The deploy workflow must build the application Docker image.")
    if not re.search(r"\bkind\s+load\s+docker-image\b", deploy_job):
        raise AgentError("The deploy workflow must load its image into the local Kind cluster.")
    if not re.search(r"\bkubectl\s+set\s+image\b", deploy_job):
        raise AgentError("The deploy workflow must update the Deployment to use its built image.")
    if not re.search(r"\bkubectl\s+rollout\s+status\b", deploy_job):
        raise AgentError("The deploy workflow must wait for the Kubernetes rollout.")
    if "$HOME/.local/bin" not in deploy_job or "$HOME/.docker/bin" not in deploy_job:
        raise AgentError("The deploy workflow must add the local Kind and Docker tool directories to PATH.")
    if not _has_noninteractive_docker_access(deploy_job):
        raise AgentError("The deploy workflow must configure noninteractive Docker access for the self-hosted runner.")
    if not TEST_COMMAND.search(test_job):
        raise AgentError("The deploy workflow must include a recognizable test command.")
    if not re.search(r"(?m)^\s*kind:\s*Deployment\s*$", files["k8s/deployment.yaml"]):
        raise AgentError("k8s/deployment.yaml must define a Kubernetes Deployment.")
    if not re.search(
        r"(?m)^\s*imagePullPolicy:\s*IfNotPresent\s*$",
        files["k8s/deployment.yaml"],
    ):
        raise AgentError("The Deployment must use imagePullPolicy: IfNotPresent for local Kind images.")
    if not re.search(r"(?m)^\s*kind:\s*Service\s*$", files["k8s/service.yaml"]):
        raise AgentError("k8s/service.yaml must define a Kubernetes Service.")
    namespace_name = _manifest_field(files["k8s/namespace.yaml"], "Namespace", "name")
    if (
        namespace_name is None
        or not _valid_dns_label(namespace_name)
    ):
        raise AgentError("k8s/namespace.yaml must define a Namespace with a valid DNS-label name.")
    if (
        _manifest_field(files["k8s/deployment.yaml"], "Deployment", "name") != namespace_name
        or _manifest_field(files["k8s/deployment.yaml"], "Deployment", "namespace") != namespace_name
        or _manifest_field(files["k8s/service.yaml"], "Service", "name") != namespace_name
        or _manifest_field(files["k8s/service.yaml"], "Service", "namespace") != namespace_name
    ):
        raise AgentError("The Deployment and Service must share the app name and dedicated Namespace.")
    if (
        not _command_uses_namespace(deploy_job, r"set\s+image", namespace_name)
        or not _command_uses_namespace(deploy_job, r"rollout\s+status", namespace_name)
    ):
        raise AgentError("The deploy job must operate on the application in its dedicated namespace.")
    if not re.search(r"(?m)^[ \t]{2}type:\s*NodePort\s*$", files["k8s/service.yaml"]):
        raise AgentError("k8s/service.yaml must expose the application as a NodePort Service.")
    if not re.search(r"(?m)^[ \t]+nodePort:\s*30080\s*$", files["k8s/service.yaml"]):
        raise AgentError("The NodePort Service must use the stable port 30080.")
    if not _has_nodeport_summary(deploy_job):
        raise AgentError("The workflow must publish the local NodePort URL in its run summary.")
    if "NodePort" not in files["README.md"] or "localhost" not in files["README.md"]:
        raise AgentError("README.md must explain how to access the application through its local NodePort URL.")
    if not re.search(r"(?m)^FROM\s+\S+", files["Dockerfile"]) or "0.0.0.0" not in files["Dockerfile"]:
        raise AgentError("Dockerfile must define a base image and bind the app to 0.0.0.0.")
    return files


def _manifest_field(manifest: str, kind: str, field: str) -> str | None:
    resource = re.search(
        rf"(?ms)^kind:\s*{re.escape(kind)}\s*$.*?(?=^---\s*$|\Z)",
        manifest,
    )
    if resource is None:
        return None

    lines = resource.group(0).splitlines()
    metadata_start = next(
        (index for index, line in enumerate(lines) if re.fullmatch(r"metadata:\s*", line)),
        None,
    )
    if metadata_start is None:
        return None
    for line in lines[metadata_start + 1:]:
        if line and not line[0].isspace():
            break
        match = re.fullmatch(rf"  {re.escape(field)}:\s*([^\s#]+)\s*(?:#.*)?", line)
        if match:
            return match.group(1).strip("'\"")
    return None


def _valid_dns_label(value: str) -> bool:
    return len(value) <= 63 and re.fullmatch(
        r"[a-z0-9](?:[-a-z0-9]*[a-z0-9])?",
        value,
    ) is not None


def _job_block(workflow: str, name: str) -> str | None:
    match = re.search(
        rf"(?ms)^  {re.escape(name)}:[ \t]*(?:\#[^\r\n]*)?\r?\n(.*?)(?=^  [A-Za-z0-9_-]+:[ \t]*(?:\#[^\r\n]*)?\r?$|\Z)",
        workflow,
    )
    return match.group(1) if match else None


def _job_bounds(lines: list[str], name: str) -> tuple[int, int] | None:
    job_header = re.compile(rf"  {re.escape(name)}:[ \t]*(?:#[^\r\n]*)?\r?")
    job_index = next(
        (index for index, line in enumerate(lines) if job_header.fullmatch(line.rstrip("\n"))),
        None,
    )
    if job_index is None:
        return None
    job_end = next(
        (
            index
            for index in range(job_index + 1, len(lines))
            if re.fullmatch(r"  [A-Za-z0-9_-]+:[ \t]*(?:#[^\r\n]*)?", lines[index].rstrip("\r\n"))
        ),
        len(lines),
    )
    return job_index, job_end


def _workflow_jobs(workflow: str) -> list[tuple[str, str]]:
    jobs_header = re.search(r"(?m)^jobs:[ \t]*(?:#.*)?\r?$", workflow)
    if jobs_header is None:
        return []
    jobs_start = workflow.find("\n", jobs_header.end()) + 1
    headers = list(
        re.finditer(
            r"(?m)^  ([A-Za-z0-9_-]+):[ \t]*(?:#.*)?\r?$",
            workflow[jobs_start:],
        )
    )
    return [
        (
            header.group(1),
            workflow[
                jobs_start + header.end():
                jobs_start + (headers[index + 1].start() if index + 1 < len(headers) else len(workflow) - jobs_start)
            ],
        )
        for index, header in enumerate(headers)
    ]


def _enforce_workflow_job_names(workflow: str) -> str:
    workflow = re.sub(
        r"""(?m)^  (["'])([A-Za-z0-9_-]+)\1:""",
        r"  \2:",
        workflow,
    )
    jobs = _workflow_jobs(workflow)
    names = {name for name, _ in jobs}
    if "test" not in names:
        test_aliases = {
            "tests",
            "testing",
            "unit-test",
            "unit-tests",
            "unit_tests",
            "test-job",
            "ci-tests",
        }
        test_candidates = [
            name
            for name, block in jobs
            if name != "deploy"
            and (name in test_aliases or TEST_COMMAND.search(block))
            and not re.search(r"\b(kubectl\s+apply|kind\s+load)\b", block)
        ]
        if test_candidates:
            candidate = next(
                (name for name in ("tests", "testing", "unit-tests", "test-job", "build")
                 if name in test_candidates),
                test_candidates[0],
            )
            workflow = re.sub(
                rf"(?m)^  {re.escape(candidate)}:",
                "  test:",
                workflow,
                count=1,
            )

    jobs = _workflow_jobs(workflow)
    names = {name for name, _ in jobs}
    if "deploy" not in names:
        deploy_candidates = [
            name
            for name, block in jobs
            if name != "test" and re.search(r"\b(kubectl\s+apply|kind\s+load)\b", block)
        ]
        if deploy_candidates:
            candidate = next(
                (name for name in ("deployment", "release", "publish", "deploy-job")
                 if name in deploy_candidates),
                deploy_candidates[0],
            )
            workflow = re.sub(
                rf"(?m)^  {re.escape(candidate)}:",
                "  deploy:",
                workflow,
                count=1,
            )
    return workflow


def _infer_test_command(files: dict[str, str]) -> str | None:
    package_content = files.get("package.json")
    package_data: dict[str, Any] = {}
    if package_content is not None:
        try:
            parsed_package = json.loads(package_content)
        except json.JSONDecodeError as error:
            raise AgentError("Generated package.json is invalid; cannot infer its test command.") from error
        package_data = parsed_package if isinstance(parsed_package, dict) else {}
        scripts = package_data.get("scripts", {})
        if isinstance(scripts, dict) and scripts.get("test"):
            return "npm test"
        dependencies = {
            **(package_data.get("dependencies", {}) if isinstance(package_data.get("dependencies"), dict) else {}),
            **(package_data.get("devDependencies", {}) if isinstance(package_data.get("devDependencies"), dict) else {}),
        }
        javascript_tests = {
            path: content
            for path, content in files.items()
            if re.search(r"\.(?:test|spec)\.[cm]?[jt]sx?$", path)
            or (path.startswith(("tests/", "test/")) and path.endswith((".js", ".cjs", ".mjs")))
        }
        test_sources = "\n".join(javascript_tests.values())
        if javascript_tests:
            if "vitest" in dependencies or "from 'vitest'" in test_sources or 'from "vitest"' in test_sources:
                return "npx vitest run"
            if "jest" in dependencies or "@jest/globals" in test_sources:
                return "npx jest"
            if "playwright" in dependencies or "@playwright/test" in test_sources:
                return "npx playwright test"
            if "mocha" in dependencies or "from 'mocha'" in test_sources or 'from "mocha"' in test_sources:
                return "npx mocha"
            return "node --test"

    if "go.mod" in files:
        return "go test ./..."
    if "Cargo.toml" in files:
        return "cargo test"
    if "pom.xml" in files:
        return "mvn test"
    if any(path in files for path in ("gradlew", "build.gradle", "build.gradle.kts")):
        return "./gradlew test" if "gradlew" in files else "gradle test"
    if any(path.endswith((".csproj", ".sln")) for path in files):
        return "dotnet test"
    if re.search(r"(?m)^test\s*:", files.get("Makefile", "")):
        return "make test"

    python_tests = {
        path: content
        for path, content in files.items()
        if path.endswith(".py")
        and (
            path.startswith(("tests/", "test/"))
            or PurePosixPath(path).name.startswith("test")
            or PurePosixPath(path).name.endswith("_test.py")
        )
    }
    if python_tests:
        test_sources = "\n".join(python_tests.values())
        dependency_files = "\n".join(
            content
            for path, content in files.items()
            if path.endswith((".txt", ".toml", ".cfg"))
        )
        if "pytest" in test_sources or re.search(r"(?im)^\s*pytest(?:[<=>~!].*)?$", dependency_files):
            return "pytest"
        if "unittest" in test_sources or re.search(r"\bclass\s+Test\w+\s*\(", test_sources):
            return "python -m unittest discover"
        if re.search(r"(?m)^\s*def\s+test_\w+\s*\(", test_sources):
            return "pytest"
        return "python -m unittest discover"
    return None


def _enforce_test_job_exists(workflow: str, files: dict[str, str]) -> str:
    if _job_block(workflow, "test") is not None:
        return workflow
    test_command = _infer_test_command(files)
    if test_command is None:
        match = TEST_COMMAND.search(workflow)
        if match is None:
            return workflow
        test_command = match.group(0)

    setup_steps = "      - uses: actions/checkout@v4\n"
    if "package.json" in files:
        setup_steps += (
            "      - uses: actions/setup-node@v4\n"
            "        with:\n"
            "          node-version: 20\n"
        )
        setup_steps += (
            "      - run: npm ci\n"
            if "package-lock.json" in files
            else "      - run: npm install\n"
        )
    elif any(path.endswith(".py") for path in files):
        setup_steps += (
            "      - uses: actions/setup-python@v5\n"
            "        with:\n"
            '          python-version: "3.x"\n'
        )
        if "requirements.txt" in files:
            setup_steps += "      - run: python -m pip install -r requirements.txt\n"
        elif "pyproject.toml" in files:
            setup_steps += "      - run: python -m pip install -e .\n"
        if test_command.startswith("pytest"):
            setup_steps += "      - run: python -m pip install pytest\n"
    elif "go.mod" in files:
        setup_steps += (
            "      - uses: actions/setup-go@v5\n"
            "        with:\n"
            "          go-version-file: go.mod\n"
        )

    test_job = (
        "  test:\n"
        "    runs-on: ubuntu-latest\n"
        "    steps:\n"
        + setup_steps
        + f"      - name: Run project tests\n        run: {test_command}\n"
    )
    lines = workflow.splitlines(keepends=True)
    jobs_index = next(
        (
            index
            for index, line in enumerate(lines)
            if re.fullmatch(r"jobs:[ \t]*(?:#.*)?\r?", line.rstrip("\n"))
        ),
        None,
    )
    if jobs_index is None:
        return workflow
    deploy_index = next(
        (
            index
            for index in range(jobs_index + 1, len(lines))
            if re.fullmatch(r"  deploy:[ \t]*(?:#.*)?\r?", lines[index].rstrip("\r\n"))
        ),
        None,
    )
    if deploy_index is not None:
        insert_index = deploy_index
    else:
        jobs_end = next(
            (
                index
                for index in range(jobs_index + 1, len(lines))
                if lines[index].strip() and not lines[index][0].isspace()
            ),
            len(lines),
        )
        insert_index = jobs_end
    lines.insert(insert_index, test_job)
    return "".join(lines)


def _enforce_test_job_command(workflow: str, files: dict[str, str]) -> str:
    test_job = _job_block(workflow, "test")
    if test_job is None or TEST_COMMAND.search(test_job):
        return workflow
    test_command = _infer_test_command(files)
    if test_command is None:
        return workflow

    lines = workflow.splitlines(keepends=True)
    test_index = next(
        (
            index
            for index, line in enumerate(lines)
            if re.fullmatch(r"  test:[ \t]*(?:#[^\r\n]*)?\r?", line.rstrip("\n"))
        ),
        None,
    )
    if test_index is None:
        return workflow
    job_end = next(
        (
            index
            for index in range(test_index + 1, len(lines))
            if re.fullmatch(
                r"  [A-Za-z0-9_-]+:[ \t]*(?:#[^\r\n]*)?",
                lines[index].rstrip("\r\n"),
            )
        ),
        len(lines),
    )
    test_step = (
        "      - name: Run project tests\n"
        f"        run: {test_command}\n"
    )
    steps_index = next(
        (
            index
            for index in range(test_index + 1, job_end)
            if re.match(r"^ {4}steps:", lines[index])
        ),
        None,
    )
    if steps_index is None:
        lines.insert(test_index + 1, "    steps:\n" + test_step)
        return "".join(lines)
    if re.fullmatch(r" {4}steps:[ \t]*\[\][ \t]*(?:#.*)?\r?\n?", lines[steps_index]):
        lines[steps_index:steps_index + 1] = ["    steps:\n" + test_step]
        return "".join(lines)

    lines.insert(job_end, test_step)
    return "".join(lines)


def _enforce_python_runtime(workflow: str, files: dict[str, str]) -> str:
    """Keep generated Python CI on a supported runtime and setup action."""
    is_python_project = any(
        path.endswith(".py")
        or path in {"requirements.txt", "pyproject.toml", "Pipfile"}
        for path in files
    )
    if not is_python_project:
        return workflow

    workflow = re.sub(
        r"(?m)^(\s*-\s*uses:\s*actions/setup-python)@v\d+",
        r"\1@v5",
        workflow,
    )
    return re.sub(
        r"(?m)^(\s*python-version:\s*)['\"]?3\.\d+['\"]?\s*$",
        r"\g<1>3.11",
        workflow,
    )


def _enforce_python_dependencies(files: dict[str, str]) -> dict[str, str]:
    """Avoid known Flask/Werkzeug version combinations that fail at import time."""
    requirements = files.get("requirements.txt")
    if not isinstance(requirements, str) or not any(
        path.endswith(".py") for path in files
    ):
        return files

    normalized_lines: list[str] = []
    flask_found = False
    werkzeug_found = False
    for line in requirements.splitlines():
        requirement = line.split("#", 1)[0].strip()
        if re.match(r"(?i)^flask(?:\[[^\]]+\])?(?:\s|[<>=!~]|$)", requirement):
            if not flask_found:
                normalized_lines.append("Flask==3.1.2")
            flask_found = True
        elif re.match(r"(?i)^werkzeug(?:\s|[<>=!~]|$)", requirement):
            if not werkzeug_found:
                normalized_lines.append("Werkzeug>=3.1,<4")
            werkzeug_found = True
        else:
            normalized_lines.append(line)
    if not flask_found:
        return files
    normalized = "\n".join(normalized_lines)
    if requirements.endswith("\n"):
        normalized += "\n"
    return {**files, "requirements.txt": normalized}


def _enforce_deploy_needs_test(workflow: str) -> str:
    if _job_block(workflow, "test") is None or _job_block(workflow, "deploy") is None:
        return workflow
    lines = workflow.splitlines(keepends=True)
    deploy_index = next(
        (
            index
            for index, line in enumerate(lines)
            if re.match(r"^  deploy:[ \t]*(?:#.*)?(?:\r?\n)?$", line)
        ),
        None,
    )
    if deploy_index is None:
        return workflow
    job_end = next(
        (
            index
            for index in range(deploy_index + 1, len(lines))
            if re.fullmatch(r"  [A-Za-z0-9_-]+:[ \t]*(?:#.*)?\r?", lines[index].rstrip("\n"))
        ),
        len(lines),
    )
    needs_index = next(
        (
            index
            for index in range(deploy_index + 1, job_end)
            if re.match(r"^ {4}needs:", lines[index])
        ),
        None,
    )
    needs_line = "    needs: test\n"
    if needs_index is None:
        lines.insert(deploy_index + 1, needs_line)
        return "".join(lines)
    needs_end = needs_index + 1
    if re.fullmatch(r" {4}needs:[ \t]*(?:#.*)?\r?\n?", lines[needs_index]):
        while needs_end < job_end and (
            not lines[needs_end].strip() or lines[needs_end].startswith("     ")
        ):
            needs_end += 1
    lines[needs_index:needs_end] = [needs_line]
    return "".join(lines)


def _has_nodeport_availability_check(deploy_job: str) -> bool:
    nodeport_check = deploy_job.find("kubectl get services --all-namespaces")
    service_apply = deploy_job.find("k8s/service.yaml")
    check_block = deploy_job[nodeport_check:service_apply] if nodeport_check >= 0 else ""
    return (
        nodeport_check >= 0
        and service_apply >= 0
        and nodeport_check < service_apply
        and "30080" in check_block
        and "own_service" in check_block
        and "awk" in check_block
        and '$i == "30080"' in check_block
        and "already assigned" in check_block
        and ".metadata.namespace" in check_block
        and ".metadata.name" in check_block
        and ".nodePort" in check_block
        and re.search(r"\$1\s*!=\s*own_service", check_block) is not None
    )


def _has_noninteractive_docker_access(deploy_job: str) -> bool:
    return (
        "docker context inspect" in deploy_job
        and "DOCKER_HOST" in deploy_job
        and "DOCKER_CONFIG" in deploy_job
        and "RUNNER_TEMP" in deploy_job
    )


def _enforce_local_kubernetes_runner(workflow: str) -> str:
    lines = workflow.splitlines(keepends=True)
    deploy_index = next(
        (
            index
            for index, line in enumerate(lines)
            if re.fullmatch(r"  deploy:[ \t]*(?:#[^\r\n]*)?\r?", line.rstrip("\n"))
        ),
        None,
    )
    if deploy_index is None:
        return workflow
    job_end = next(
        (
            index
            for index in range(deploy_index + 1, len(lines))
            if re.fullmatch(
                r"  [A-Za-z0-9_-]+:[ \t]*(?:#[^\r\n]*)?",
                lines[index].rstrip("\r\n"),
            )
        ),
        len(lines),
    )
    selector_index = next(
        (
            index
            for index in range(deploy_index + 1, job_end)
            if re.match(r"^ {4}runs-on:", lines[index])
        ),
        None,
    )
    runner_selector = "    runs-on: [self-hosted, local-k8s]\n"
    if selector_index is None:
        lines.insert(deploy_index + 1, runner_selector)
        return "".join(lines)

    selector_end = selector_index + 1
    if re.fullmatch(r" {4}runs-on:[ \t]*(?:#[^\r\n]*)?\r?\n?", lines[selector_index]):
        while selector_end < job_end and (
            not lines[selector_end].strip() or lines[selector_end].startswith("     ")
        ):
            selector_end += 1
    lines[selector_index:selector_end] = [runner_selector]
    return "".join(lines)


def _enforce_local_tool_path(workflow: str) -> str:
    lines = workflow.splitlines(keepends=True)
    bounds = _job_bounds(lines, "deploy")
    if bounds is None:
        return workflow
    deploy_index, job_end = bounds
    deploy_job = "".join(lines[deploy_index + 1:job_end])
    missing_paths = [
        path
        for path in ("$HOME/.local/bin", "$HOME/.docker/bin")
        if path not in deploy_job
    ]
    if not missing_paths:
        return workflow

    path_commands = "".join(
        f'          echo "{path}" >> "$GITHUB_PATH"\n'
        for path in missing_paths
    )
    path_step = (
        "      - name: Add local tools to PATH\n"
        "        run: |\n"
        + path_commands
    )
    step_index = next(
        (
            index
            for index in range(deploy_index + 1, job_end)
            if lines[index].startswith("      - ")
        ),
        None,
    )
    if step_index is not None:
        lines.insert(step_index, path_step)
        return "".join(lines)

    steps_index = next(
        (
            index
            for index in range(deploy_index + 1, job_end)
            if re.match(r"^ {4}steps:", lines[index])
        ),
        None,
    )
    if steps_index is None:
        lines.insert(deploy_index + 1, "    steps:\n" + path_step)
    elif re.fullmatch(r" {4}steps:[ \t]*\[\][ \t]*(?:#.*)?\r?\n?", lines[steps_index]):
        lines[steps_index:steps_index + 1] = ["    steps:\n" + path_step]
    else:
        lines.insert(steps_index + 1, path_step)
    return "".join(lines)


def _has_nodeport_summary(deploy_job: str) -> bool:
    rollout_position = deploy_job.find("kubectl rollout status")
    if rollout_position < 0:
        return False
    post_rollout = deploy_job[rollout_position:]
    return (
        "docker port" in post_rollout
        and "30080/tcp" in post_rollout
        and "GITHUB_STEP_SUMMARY" in post_rollout
        and "localhost" in post_rollout
        and "host_port" in post_rollout
    )


def _enforce_readme_nodeport_access(readme: str) -> str:
    if "NodePort" in readme and "localhost" in readme:
        return readme

    access_instructions = """\
## Accessing the application

After deployment, open the local URL printed in the GitHub Actions run summary
(for example, `http://localhost:<host-port>`). The application is exposed by a
Kubernetes NodePort Service on port 30080; the workflow reports the host port
mapped by Kind. This URL targets the Mac running Kind, not a public internet
endpoint. Other devices on the LAN can reach it only if the host binding and
firewall allow access.
"""
    separator = ""
    if readme and not readme.endswith("\n\n"):
        separator = "\n"
    if readme and not readme.endswith("\n"):
        separator = "\n\n"
    return readme + separator + access_instructions


def _enforce_dockerfile_bind_address(dockerfile: str) -> str:
    dockerfile = re.sub(
        r"""(?i)(--host|--bind)(?:["']?\s*,\s*["']?|[=\s]+["']?)(localhost|127\.0\.0\.1)""",
        lambda match: match.group(0)[:-len(match.group(2))] + "0.0.0.0",
        dockerfile,
    )
    dockerfile = re.sub(
        r"(?i)(-b\s+)(localhost|127\.0\.0\.1)(?=[:\s,\"']|$)",
        r"\g<1>0.0.0.0",
        dockerfile,
    )
    if "0.0.0.0" in dockerfile:
        return dockerfile

    lines = dockerfile.splitlines(keepends=True)
    insertion_index = next(
        (
            index
            for index, line in enumerate(lines)
            if re.match(r"^(?:CMD|ENTRYPOINT)\b", line)
        ),
        len(lines),
    )
    if insertion_index == len(lines) and lines and not lines[-1].endswith(("\n", "\r")):
        lines[-1] += "\n"
    lines.insert(insertion_index, "ENV HOST=0.0.0.0\n")
    return "".join(lines)


def _command_uses_namespace(deploy_job: str, command: str, namespace: str) -> bool:
    namespace_flag = re.compile(
        r"(?:--namespace|-n)(?:[ \t]+|=)(?:\"([^\"]+)\"|'([^']+)'|([^\s\\]+))"
    )
    matches = list(re.finditer(rf"\bkubectl\s+{command}\b([^\r\n]*)", deploy_job))
    if not matches:
        return False
    for match in matches:
        flag = namespace_flag.search(match.group(1))
        if flag is None or next(value for value in flag.groups() if value is not None) != namespace:
            return False
    return True


def _enforce_deployment_namespace_flags(workflow: str, namespace: str) -> str:
    if not _valid_dns_label(namespace):
        return workflow
    lines = workflow.splitlines(keepends=True)
    bounds = _job_bounds(lines, "deploy")
    if bounds is None:
        return workflow
    deploy_index, job_end = bounds
    namespace_flag = re.compile(
        r"(?:--namespace|-n)(?:[ \t]+|=)(?:\"[^\"]*\"|'[^']*'|[^\s\\]+)"
    )
    commands = re.compile(r"\bkubectl\s+(?:set\s+image|rollout\s+status)\b")
    for index in range(deploy_index + 1, job_end):
        if not commands.search(lines[index]):
            continue
        command_end = index
        while (
            command_end + 1 < job_end
            and lines[command_end].rstrip("\r\n").rstrip().endswith("\\")
        ):
            command_end += 1
        flag_line = next(
            (line_index for line_index in range(index, command_end + 1)
             if namespace_flag.search(lines[line_index])),
            None,
        )
        if flag_line is not None:
            lines[flag_line] = namespace_flag.sub(
                f"--namespace {namespace}",
                lines[flag_line],
                count=1,
            )
        else:
            line = lines[index]
            newline = "\n" if line.endswith("\n") else ""
            content = line.rstrip("\r\n")
            if content.rstrip().endswith("\\"):
                content = content.rstrip()[:-1].rstrip() + f" --namespace {namespace} \\"
            else:
                content += f" --namespace {namespace}"
            lines[index] = content + newline
    return "".join(lines)


def _enforce_noninteractive_docker_access(workflow: str) -> str:
    lines = workflow.splitlines(keepends=True)
    bounds = _job_bounds(lines, "deploy")
    if bounds is None:
        return workflow
    deploy_index, job_end = bounds
    deploy_job = "".join(lines[deploy_index + 1:job_end])
    if _has_noninteractive_docker_access(deploy_job):
        return workflow

    docker_build = re.search(r"\bdocker\s+build\b", deploy_job)
    if docker_build is None:
        return workflow
    docker_build_line = (
        deploy_index
        + 1
        + deploy_job[:docker_build.start()].count("\n")
    )
    step_start = next(
        (
            index
            for index in range(docker_build_line, deploy_index, -1)
            if lines[index].startswith("      - ")
        ),
        None,
    )
    if step_start is None:
        return workflow

    setup_step = """\
      - name: Configure noninteractive Docker access
        run: |
          docker_context="$(docker context show)"
          docker_host="$(docker context inspect "$docker_context" --format '{{.Endpoints.docker.Host}}')"
          if [ -z "$docker_host" ]; then echo "Docker context has no endpoint" >&2; exit 1; fi
          docker_config="$(mktemp -d "$RUNNER_TEMP/docker-config.XXXXXX")"
          printf 'DOCKER_HOST=%s\\n' "$docker_host" >> "$GITHUB_ENV"
          printf 'DOCKER_CONFIG=%s\\n' "$docker_config" >> "$GITHUB_ENV"
"""
    lines.insert(step_start, setup_step)
    return "".join(lines)


def _enforce_namespace_apply_order(workflow: str) -> str:
    lines = workflow.splitlines(keepends=True)
    bounds = _job_bounds(lines, "deploy")
    if bounds is None:
        return workflow
    deploy_index, job_end = bounds
    deploy_job = "".join(lines[deploy_index + 1:job_end])
    namespace_apply = deploy_job.find("kubectl apply -f k8s/namespace.yaml")
    deployment_apply = deploy_job.find("kubectl apply -f k8s/deployment.yaml")
    service_apply = deploy_job.find("k8s/service.yaml")
    if (
        namespace_apply >= 0
        and deployment_apply >= 0
        and service_apply >= 0
        and namespace_apply < deployment_apply
        and namespace_apply < service_apply
    ):
        return workflow

    application_manifest_line = next(
        (
            index
            for index in range(deploy_index + 1, job_end)
            if "k8s/deployment.yaml" in lines[index] or "k8s/service.yaml" in lines[index]
        ),
        None,
    )
    if application_manifest_line is None:
        return workflow
    step_start = next(
        (
            index
            for index in range(application_manifest_line, deploy_index, -1)
            if lines[index].startswith("      - ")
        ),
        None,
    )
    if step_start is None:
        return workflow

    namespace_step = (
        "      - name: Apply Kubernetes namespace\n"
        "        run: kubectl apply -f k8s/namespace.yaml\n"
    )
    lines.insert(step_start, namespace_step)
    return "".join(lines)


def _enforce_nodeport_availability_check(
    workflow: str,
    service_name: str,
    namespace: str,
) -> str:
    if not _valid_dns_label(service_name) or not _valid_dns_label(namespace):
        return workflow

    lines = workflow.splitlines(keepends=True)
    bounds = _job_bounds(lines, "deploy")
    if bounds is None:
        return workflow
    deploy_index, job_end = bounds
    deploy_job = "".join(lines[deploy_index + 1:job_end])
    if _has_nodeport_availability_check(deploy_job):
        return workflow

    service_apply_line = next(
        (
            index
            for index in range(deploy_index + 1, job_end)
            if "k8s/service.yaml" in lines[index]
        ),
        None,
    )
    if service_apply_line is None:
        return workflow
    steps_index = next(
        (
            index
            for index in range(deploy_index + 1, service_apply_line)
            if re.match(r"^ +steps:", lines[index])
        ),
        None,
    )
    step_indent = 6
    if steps_index is not None:
        steps_indent = len(lines[steps_index]) - len(lines[steps_index].lstrip(" "))
        first_step = next(
            (
                index
                for index in range(steps_index + 1, service_apply_line + 1)
                if (
                    match := re.match(r"^( +)-\s+", lines[index])
                )
                and len(match.group(1)) > steps_indent
            ),
            None,
        )
        if first_step is not None:
            step_indent = len(lines[first_step]) - len(lines[first_step].lstrip(" "))
    step_start = next(
        (
            index
            for index in range(service_apply_line, deploy_index, -1)
            if lines[index].startswith(" " * step_indent + "- ")
        ),
        None,
    )
    if step_start is None:
        return workflow

    own_service = f"{namespace}/{service_name}"
    step_prefix = " " * step_indent
    child_prefix = " " * (step_indent + 2)
    preflight = (
        f"{step_prefix}- name: Check NodePort availability\n"
        f"{child_prefix}run: |\n"
        f'{child_prefix}  own_service="{own_service}"\n'
        f"{child_prefix}  services=\"$(kubectl get services --all-namespaces -o jsonpath='{{range .items[*]}}{{.metadata.namespace}}{{\"/\"}}{{.metadata.name}}{{\" \"}}{{range .spec.ports[*]}}{{.nodePort}}{{\" \"}}{{end}}{{\"\\n\"}}{{end}}')\"\n"
        f"""{child_prefix}  if printf '%s\\n' "$services" | awk -v own_service="$own_service" '$1 != own_service {{ for (i=2; i<=NF; i++) if ($i == "30080") found=1 }} END {{ exit !found }}'; then\n"""
        f"{child_prefix}    echo 'NodePort 30080 is already assigned' >&2\n"
        f"{child_prefix}    exit 1\n"
        f"{child_prefix}  fi\n"
    )
    lines.insert(step_start, preflight)
    return "".join(lines)


def _remove_post_apply_nodeport_checks(workflow: str) -> str:
    lines = workflow.splitlines(keepends=True)
    bounds = _job_bounds(lines, "deploy")
    if bounds is None:
        return workflow
    deploy_index, job_end = bounds
    service_apply_line = next(
        (
            index
            for index in range(deploy_index + 1, job_end)
            if "kubectl apply" in lines[index] and "k8s/service.yaml" in lines[index]
        ),
        None,
    )
    if service_apply_line is None:
        return workflow
    service_apply_step = next(
        (
            index
            for index in range(service_apply_line, deploy_index, -1)
            if lines[index].startswith("      - ")
        ),
        None,
    )
    if service_apply_step is None:
        return workflow

    duplicate_steps = [
        index
        for index in range(service_apply_step + 1, job_end)
        if re.match(r"^ {6}- name: Check NodePort availability\b", lines[index])
    ]
    for start in reversed(duplicate_steps):
        end = next(
            (
                index
                for index in range(start + 1, job_end)
                if lines[index].startswith("      - ")
                or (
                    lines[index].strip()
                    and len(lines[index]) - len(lines[index].lstrip(" ")) <= 4
                )
            ),
            job_end,
        )
        del lines[start:end]
    return "".join(lines)


def _enforce_nodeport_summary(workflow: str) -> str:
    deploy_job = _job_block(workflow, "deploy")
    if deploy_job is None or _has_nodeport_summary(deploy_job):
        return workflow

    lines = workflow.splitlines(keepends=True)
    bounds = _job_bounds(lines, "deploy")
    if bounds is None:
        return workflow
    deploy_index, job_end = bounds
    summary_step_end = job_end
    rollout_line = next(
        (
            index
            for index in range(deploy_index + 1, job_end)
            if "kubectl rollout status" in lines[index]
        ),
        None,
    )
    if rollout_line is not None:
        rollout_step = next(
            (
                index
                for index in range(rollout_line, deploy_index, -1)
                if lines[index].startswith("      - ")
            ),
            None,
        )
        if rollout_step is not None:
            summary_step_end = next(
                (
                    index
                    for index in range(rollout_step + 1, job_end)
                    if lines[index].startswith("      - ")
                ),
                job_end,
            )
    summary_step = """\
      - name: Summarize local NodePort URL
        run: |
          context="$(kubectl config current-context)"
          case "$context" in
            kind-*) cluster="${context#kind-}" ;;
            *) echo "Expected a Kind context, got $context" >&2; exit 1 ;;
          esac
          if ! mapping="$(docker port "${cluster}-control-plane" 30080/tcp)"; then
            echo "Could not read the Kind host-port mapping for NodePort 30080" >&2
            exit 1
          fi
          host_port="$(printf '%s\\n' "$mapping" | awk -F: 'NF { port=$NF } END { print port }')"
          if [ -z "$host_port" ]; then
            echo "No host-port mapping found for NodePort 30080" >&2
            exit 1
          fi
          printf 'http://localhost:%s\\n' "$host_port" >> "$GITHUB_STEP_SUMMARY"
"""
    if summary_step_end > 0 and not lines[summary_step_end - 1].endswith(("\n", "\r")):
        lines[summary_step_end - 1] += "\n"
    lines.insert(summary_step_end, summary_step)
    return "".join(lines)


def _remove_duplicate_host_port_step(workflow: str) -> str:
    """Remove obsolete extra URL steps when the verified summary step exists."""
    deploy_job = _job_block(workflow, "deploy")
    if deploy_job is None or not _has_nodeport_summary(deploy_job):
        return workflow

    lines = workflow.splitlines(keepends=True)
    bounds = _job_bounds(lines, "deploy")
    if bounds is None:
        return workflow
    deploy_index, job_end = bounds
    step_starts = [
        index
        for index in range(deploy_index + 1, job_end)
        if lines[index].startswith("      - ")
    ]
    redundant_steps: list[tuple[int, int]] = []
    for position, start in enumerate(step_starts):
        end = step_starts[position + 1] if position + 1 < len(step_starts) else job_end
        step = "".join(lines[start:end])
        is_named_host_port_step = re.match(
            r"^ {6}- name: Get (?:the )?host port\b",
            lines[start],
        ) is not None
        is_duplicate_url_step = (
            "docker port" in step
            and "30080/tcp" not in step
            and "GITHUB_STEP_SUMMARY" in step
            and "localhost" in step
        )
        if is_named_host_port_step or is_duplicate_url_step:
            redundant_steps.append((start, end))
    for start, end in reversed(redundant_steps):
        del lines[start:end]
    return "".join(lines)


def _enforce_kind_load_cluster(workflow: str) -> str:
    deploy_job = _job_block(workflow, "deploy")
    bounds = _job_bounds(workflow.splitlines(keepends=True), "deploy")
    if deploy_job is None or bounds is None:
        return workflow

    lines = workflow.splitlines(keepends=True)
    deploy_index, job_end = bounds
    name_option = re.compile(
        r"""--name(?:[ \t]*=[ \t]*|[ \t]+)(?:"[^"]*"|'[^']*'|\$\([^()\r\n]*\)|[^\s\\]+)"""
    )
    for index in range(deploy_index + 1, job_end):
        if not re.search(r"\bkind\s+load\s+docker-image\b", lines[index]):
            continue
        step_end = next(
            (
                step_index
                for step_index in range(index + 1, job_end)
                if lines[step_index].startswith("      - ")
            ),
            job_end,
        )
        step = "".join(lines[index:step_end])
        name_match = name_option.search(step)
        if name_match is not None:
            if name_match.group(0) == '--name "$cluster"':
                continue
            normalized_step = name_option.sub('--name "$cluster"', step, count=1)
            lines[index:step_end] = normalized_step.splitlines(keepends=True)
            continue
        line = lines[index]
        newline = "\n" if line.endswith("\n") else ""
        command = line.rstrip("\r\n")
        if command.rstrip().endswith("\\"):
            command = command.rstrip()[:-1].rstrip() + ' --name "$cluster" \\'
        else:
            command += ' --name "$cluster"'
        lines[index] = command + newline
    return "".join(lines)


def _docker_build_image(deploy_job: str) -> str | None:
    build_start = deploy_job.find("docker build")
    if build_start < 0:
        return None
    step_end = re.search(r"(?m)^      - ", deploy_job[build_start:])
    build_step = (
        deploy_job[build_start:build_start + step_end.start()]
        if step_end
        else deploy_job[build_start:]
    )
    build_step = re.sub(r"\\\r?\n[ \t]*", " ", build_step)
    try:
        tokens = shlex.split(build_step)
    except ValueError:
        return None
    if len(tokens) < 2 or tokens[0] != "docker" or tokens[1] != "build":
        return None

    image = None
    following_token = 0
    for index, token in enumerate(tokens):
        if token in {"-t", "--tag"} and index + 1 < len(tokens):
            image = tokens[index + 1]
            following_token = index + 2
        elif token.startswith("--tag="):
            image = token.partition("=")[2]
            following_token = index + 1
        elif token.startswith("-t") and len(token) > 2:
            image = token[2:]
            following_token = index + 1
        if image is not None:
            break
    if image is None:
        return None

    if "${{" in image and "}}" not in image:
        for token in tokens[following_token:]:
            image += " " + token
            if "}}" in token:
                break
    safe_image = re.sub(
        r"\$\{GITHUB_SHA\}|\$GITHUB_SHA|\$\{\{\s*github\.sha\s*\}\}",
        "",
        image,
    )
    if (
        len(image) > 255
        or not re.fullmatch(r"[A-Za-z0-9._/:@-]+", safe_image)
        or "$" in safe_image
    ):
        return None
    return image


def _kind_load_image(deploy_job: str) -> str | None:
    load_start = deploy_job.find("kind load docker-image")
    if load_start < 0:
        return None
    step_end = re.search(r"(?m)^      - ", deploy_job[load_start:])
    load_step = (
        deploy_job[load_start:load_start + step_end.start()]
        if step_end
        else deploy_job[load_start:]
    )
    try:
        tokens = shlex.split(re.sub(r"\\\r?\n[ \t]*", " ", load_step))
    except ValueError:
        return None
    if len(tokens) < 4 or tokens[:3] != ["kind", "load", "docker-image"]:
        return None

    image = tokens[3]
    if "${{" in image and "}}" not in image:
        for token in tokens[4:]:
            image += " " + token
            if "}}" in token:
                break
    safe_image = re.sub(
        r"\$\{GITHUB_SHA\}|\$GITHUB_SHA|\$\{\{\s*github\.sha\s*\}\}",
        "",
        image,
    )
    if (
        len(image) > 255
        or not re.fullmatch(r"[A-Za-z0-9._/:@-]+", safe_image)
        or "$" in safe_image
    ):
        return None
    return image


def _deployment_container_name(manifest: str) -> str | None:
    match = re.search(
        r"(?ms)^[ \t]*containers:[ \t]*\n[ \t]+-[ \t]+name:[ \t]*([A-Za-z0-9.-]+)",
        manifest,
    )
    return match.group(1) if match else None


def _enforce_deployment_rollout(
    workflow: str,
    deployment_name: str,
    namespace: str,
) -> str:
    deploy_job = _job_block(workflow, "deploy")
    if (
        deploy_job is None
        or re.search(r"\bkubectl\s+rollout\s+status\b", deploy_job)
        or not re.search(r"\bkubectl\s+set\s+image\b", deploy_job)
        or not _valid_dns_label(deployment_name)
        or not _valid_dns_label(namespace)
    ):
        return workflow

    lines = workflow.splitlines(keepends=True)
    bounds = _job_bounds(lines, "deploy")
    if bounds is None:
        return workflow
    deploy_index, job_end = bounds
    image_line = next(
        (
            index
            for index in range(deploy_index + 1, job_end)
            if "kubectl set image" in lines[index]
        ),
        None,
    )
    if image_line is None:
        return workflow
    image_step = next(
        (
            index
            for index in range(image_line, deploy_index, -1)
            if lines[index].startswith("      - ")
        ),
        None,
    )
    if image_step is None:
        return workflow
    rollout_step_index = next(
        (
            index
            for index in range(image_step + 1, job_end)
            if lines[index].startswith("      - ")
        ),
        job_end,
    )
    lines.insert(
        rollout_step_index,
        "      - name: Wait for deployment rollout\n"
        f"        run: kubectl rollout status deployment/{deployment_name} "
        f"--namespace {namespace}\n",
    )
    return "".join(lines)


def _enforce_deploy_image_update(
    workflow: str,
    deployment_manifest: str,
    deployment_name: str,
    namespace: str,
) -> str:
    deploy_job = _job_block(workflow, "deploy")
    if deploy_job is None:
        return workflow
    image = _docker_build_image(deploy_job)
    if image is not None and re.search(r"\bkubectl\s+set\s+image\b", deploy_job):
        return workflow

    container_name = _deployment_container_name(deployment_manifest)
    if (
        container_name is None
        or not _valid_dns_label(container_name)
        or not _valid_dns_label(deployment_name)
        or not _valid_dns_label(namespace)
    ):
        return workflow

    needs_build = image is None
    if image is None:
        image = _kind_load_image(deploy_job) or f"personalagent/{namespace}:${{GITHUB_SHA}}"

    lines = workflow.splitlines(keepends=True)
    bounds = _job_bounds(lines, "deploy")
    if bounds is None:
        return workflow
    deploy_index, job_end = bounds
    rollout_line = next(
        (
            index
            for index in range(deploy_index + 1, job_end)
            if "kubectl rollout status" in lines[index]
        ),
        None,
    )
    if rollout_line is not None:
        step_start = next(
            (
                index
                for index in range(rollout_line, deploy_index, -1)
                if lines[index].startswith("      - ")
            ),
            None,
        )
        if step_start is None:
            return workflow
    else:
        apply_line = next(
            (
                index
                for index in range(deploy_index + 1, job_end)
                if "kubectl apply" in lines[index]
                and "k8s/deployment.yaml" in lines[index]
            ),
            None,
        )
        if apply_line is None:
            return workflow
        apply_step = next(
            (
                index
                for index in range(apply_line, deploy_index, -1)
                if lines[index].startswith("      - ")
            ),
            None,
        )
        if apply_step is None:
            return workflow
        step_start = next(
            (
                index
                for index in range(apply_step + 1, job_end)
                if lines[index].startswith("      - ")
            ),
            job_end,
        )

    context_setup = (
        '          context="$(kubectl config current-context)"\n'
        '          case "$context" in\n'
        '            kind-*) cluster="${context#kind-}" ;;\n'
        '            *) echo "Expected a Kind context, got $context" >&2; exit 1 ;;\n'
        "          esac\n"
    )
    image_commands = (
        f'          image="{image}"\n'
        + "          kind load docker-image \"$image\" --name \"$cluster\"\n"
        + f"          kubectl set image deployment/{deployment_name} "
        + f'{container_name}="$image" --namespace {namespace}\n'
    )
    update_step = (
        "      - name: Use the built image\n"
        "        run: |\n"
        + context_setup
        + image_commands
    )
    lines.insert(step_start, update_step)
    if needs_build:
        bounds = _job_bounds(lines, "deploy")
        if bounds is not None:
            deploy_index, job_end = bounds
            load_line = next(
                (
                    index
                    for index in range(deploy_index + 1, job_end)
                    if "kind load docker-image" in lines[index]
                ),
                None,
            )
            build_anchor = load_line if load_line is not None else step_start
            build_step_start = next(
                (
                    index
                    for index in range(build_anchor, deploy_index, -1)
                    if lines[index].startswith("      - ")
                ),
                None,
            )
            if build_step_start is not None:
                build_step = (
                    "      - name: Build application Docker image\n"
                    "        run: |\n"
                    f'          image="{image}"\n'
                    '          docker build --tag "$image" .\n'
                )
                lines.insert(build_step_start, build_step)
    return "".join(lines)


def _enforce_deploy_push_guard(workflow: str) -> str:
    lines = workflow.splitlines(keepends=True)
    bounds = _job_bounds(lines, "deploy")
    if bounds is None:
        return workflow
    deploy_index, job_end = bounds
    condition_index = next(
        (
            index
            for index in range(deploy_index + 1, job_end)
            if re.match(r"^ {4}if:[ \t]*", lines[index])
        ),
        None,
    )
    guard = "    if: github.event_name == 'push' && github.ref == 'refs/heads/main'\n"
    if condition_index is None:
        lines.insert(deploy_index + 1, guard)
    else:
        condition_end = condition_index + 1
        while condition_end < job_end and (
            not lines[condition_end].strip() or lines[condition_end].startswith("     ")
        ):
            condition_end += 1
        lines[condition_index:condition_end] = [guard]
    return "".join(lines)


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
        ca_bundle = os.environ.get("SSL_CERT_FILE") or certifi.where()
        tls_context = ssl.create_default_context(cafile=ca_bundle)
        with urllib.request.urlopen(request, timeout=120, context=tls_context) as response:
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
    raw_files = response_data.get("files")
    workflow_path = ".github/workflows/deploy.yml"
    service_path = "k8s/service.yaml"
    if (
        isinstance(raw_files, dict)
        and isinstance(raw_files.get(workflow_path), str)
        and isinstance(raw_files.get(service_path), str)
    ):
        workflow = _enforce_workflow_job_names(raw_files[workflow_path])
        project_files = {
            path: content
            for path, content in raw_files.items()
            if isinstance(path, str) and isinstance(content, str)
        }
        project_files = _enforce_python_dependencies(project_files)
        workflow = _enforce_test_job_exists(workflow, project_files)
        workflow = _enforce_test_job_command(workflow, project_files)
        workflow = _enforce_python_runtime(workflow, project_files)
        workflow = _enforce_deploy_needs_test(workflow)
        workflow = _enforce_local_kubernetes_runner(workflow)
        workflow = _enforce_local_tool_path(workflow)
        workflow = _enforce_deploy_push_guard(workflow)
        workflow = _enforce_namespace_apply_order(workflow)
        service_name = _manifest_field(raw_files[service_path], "Service", "name")
        namespace = _manifest_field(raw_files[service_path], "Service", "namespace")
        if service_name is not None and namespace is not None:
            workflow = _enforce_nodeport_availability_check(workflow, service_name, namespace)
        workflow = _remove_post_apply_nodeport_checks(workflow)
        deployment_path = "k8s/deployment.yaml"
        if isinstance(raw_files.get(deployment_path), str):
            deployment_name = _manifest_field(
                raw_files[deployment_path],
                "Deployment",
                "name",
            )
            deployment_namespace = _manifest_field(
                raw_files[deployment_path],
                "Deployment",
                "namespace",
            )
            if deployment_name is not None and deployment_namespace is not None:
                workflow = _enforce_deploy_image_update(
                    workflow,
                    raw_files[deployment_path],
                    deployment_name,
                    deployment_namespace,
                )
                workflow = _enforce_deployment_rollout(
                    workflow,
                    deployment_name,
                    deployment_namespace,
                )
                workflow = _enforce_deployment_namespace_flags(
                    workflow,
                    deployment_namespace,
                )
        workflow = _enforce_noninteractive_docker_access(workflow)
        workflow = _enforce_kind_load_cluster(workflow)
        workflow = _enforce_nodeport_summary(workflow)
        workflow = _remove_duplicate_host_port_step(workflow)
        workflow = _enforce_nodeport_summary(workflow)
        raw_files = {
            **raw_files,
            **project_files,
            workflow_path: workflow,
        }
        readme = raw_files.get("README.md")
        if isinstance(readme, str):
            raw_files = {
                **raw_files,
                "README.md": _enforce_readme_nodeport_access(readme),
            }
        dockerfile = raw_files.get("Dockerfile")
        if isinstance(dockerfile, str):
            raw_files = {
                **raw_files,
                "Dockerfile": _enforce_dockerfile_bind_address(dockerfile),
            }
    return validate_files(raw_files)
