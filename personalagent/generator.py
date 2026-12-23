"""OpenAI-backed application generation and output validation."""

from __future__ import annotations

import json
import os
import re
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
Give the Namespace a DNS-label name derived from the app name, use that same
name for the Deployment and Service, and set the same metadata.namespace on the
Deployment and Service. The Service must use type NodePort and the stable
nodePort 30080. The Dockerfile must build the app, expose its port, and run it
listening on 0.0.0.0. Set imagePullPolicy: IfNotPresent in the Deployment.
The workflow must define a
"test" job and a "deploy" job; deploy must depend on test and run on a
self-hosted runner labeled "local-k8s", and deploy must run only when
github.event_name is "push" and github.ref is "refs/heads/main" so pull-request
code cannot execute on the local runner. In deploy, apply namespace.yaml before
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
image, load it into the local Kind cluster with "kind load docker-image", apply
the Kubernetes manifests, update the Deployment to use the built image, and
wait with "kubectl rollout status". Determine the Kind cluster name from the
active "kind-<cluster-name>" kubectl context. Never include secrets,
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
    nodeport_check = deploy_job.find("kubectl get services --all-namespaces")
    check_block = deploy_job[nodeport_check:service_apply] if nodeport_check >= 0 else ""
    if (
        nodeport_check < 0
        or nodeport_check > service_apply
        or "30080" not in check_block
        or "own_service" not in check_block
        or "awk" not in check_block
        or '$i == "30080"' not in check_block
        or "already assigned" not in check_block
        or ".metadata.namespace" not in check_block
        or ".metadata.name" not in check_block
        or ".nodePort" not in check_block
        or not re.search(r"\$1\s*!=\s*own_service", check_block)
    ):
        raise AgentError("The workflow must check NodePort 30080 availability before applying the Service.")
    if not re.search(r"\bdocker\s+build\b", deploy_job):
        raise AgentError("The deploy workflow must build the application Docker image.")
    if not re.search(r"\bkind\s+load\s+docker-image\b", deploy_job):
        raise AgentError("The deploy workflow must load its image into the local Kind cluster.")
    if not re.search(r"\bkubectl\s+set\s+image\b", deploy_job):
        raise AgentError("The deploy workflow must update the Deployment to use its built image.")
    if not re.search(r"\bkubectl\s+rollout\s+status\b", deploy_job):
        raise AgentError("The deploy workflow must wait for the Kubernetes rollout.")
    if "--namespace" not in deploy_job:
        raise AgentError("The deploy job must operate on the application in its dedicated namespace.")
    if "$HOME/.local/bin" not in deploy_job or "$HOME/.docker/bin" not in deploy_job:
        raise AgentError("The deploy workflow must add the local Kind and Docker tool directories to PATH.")
    if (
        "docker context inspect" not in deploy_job
        or "DOCKER_HOST" not in deploy_job
        or "DOCKER_CONFIG" not in deploy_job
        or "RUNNER_TEMP" not in deploy_job
    ):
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
        or len(namespace_name) > 63
        or not re.fullmatch(r"[a-z0-9](?:[-a-z0-9]*[a-z0-9])?", namespace_name)
    ):
        raise AgentError("k8s/namespace.yaml must define a Namespace with a valid DNS-label name.")
    if (
        _manifest_field(files["k8s/deployment.yaml"], "Deployment", "name") != namespace_name
        or _manifest_field(files["k8s/deployment.yaml"], "Deployment", "namespace") != namespace_name
        or _manifest_field(files["k8s/service.yaml"], "Service", "name") != namespace_name
        or _manifest_field(files["k8s/service.yaml"], "Service", "namespace") != namespace_name
    ):
        raise AgentError("The Deployment and Service must share the app name and dedicated Namespace.")
    if not re.search(r"(?m)^[ \t]{2}type:\s*NodePort\s*$", files["k8s/service.yaml"]):
        raise AgentError("k8s/service.yaml must expose the application as a NodePort Service.")
    if not re.search(r"(?m)^[ \t]+nodePort:\s*30080\s*$", files["k8s/service.yaml"]):
        raise AgentError("The NodePort Service must use the stable port 30080.")
    rollout_position = deploy_job.find("kubectl rollout status")
    summary_position = deploy_job.find("GITHUB_STEP_SUMMARY")
    if (
        "docker port" not in deploy_job
        or "30080/tcp" not in deploy_job
        or summary_position < 0
        or summary_position < rollout_position
        or "localhost" not in deploy_job
        or "host_port" not in deploy_job
    ):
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
    return validate_files(response_data.get("files"))
