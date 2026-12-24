"""Provision isolated Kind clusters for generated deployments."""

from __future__ import annotations

import hashlib
import re
import socket
from dataclasses import dataclass
from pathlib import Path

from .generator import AgentError, validate_files
from .runner import REPOSITORY_NAME, run_local_command


@dataclass(frozen=True)
class ClusterPlan:
    name: str
    host_port: int
    kubeconfig: Path


def plan_cluster(repository: str, kube_dir: Path | None = None) -> ClusterPlan:
    """Choose a stable cluster identity and a currently unused local host port."""
    if not REPOSITORY_NAME.fullmatch(repository):
        raise AgentError("Repository must use the OWNER/NAME format.")

    slug = re.sub(r"[^a-z0-9]+", "-", repository.lower()).strip("-") or "repo"
    suffix = hashlib.sha256(repository.lower().encode("utf-8")).hexdigest()[:6]
    name = f"pa-{slug[:22].rstrip('-')}-{suffix}"
    kubeconfig = (
        (kube_dir or Path.home() / ".kube" / "personalagent").expanduser()
        / f"{name}-config"
    )
    existing_clusters = set(run_local_command(["kind", "get", "clusters"]).splitlines())
    if name in existing_clusters:
        if not kubeconfig.is_file():
            raise AgentError(
                f"Kind cluster {name!r} exists, but its dedicated kubeconfig is missing: "
                f"{kubeconfig}"
            )
        host_port = _mapped_host_port(name)
    else:
        if kubeconfig.exists():
            raise AgentError(
                f"A kubeconfig already exists for the planned cluster; refusing to overwrite: "
                f"{kubeconfig}"
            )
        host_port = _first_available_host_port()
    return ClusterPlan(name=name, host_port=host_port, kubeconfig=kubeconfig)


def configure_project_for_cluster(
    files: dict[str, str],
    plan: ClusterPlan,
) -> dict[str, str]:
    """Add the dedicated cluster config and workflow selection step to a project."""
    workflow_path = ".github/workflows/deploy.yml"
    workflow = files.get(workflow_path)
    readme = files.get("README.md")
    if not isinstance(workflow, str) or not isinstance(readme, str):
        raise AgentError("A deploy workflow and README are required for cluster setup.")
    if "Use PersonalAgent Kind cluster" in workflow:
        raise AgentError("The workflow already contains a PersonalAgent cluster selection step.")
    try:
        kubeconfig_relative = plan.kubeconfig.expanduser().relative_to(Path.home())
    except ValueError as error:
        raise AgentError("The dedicated kubeconfig must be stored under the user's home directory.") from error
    kubeconfig_reference = f"$HOME/{kubeconfig_relative.as_posix()}"

    cluster_step = (
        "      - name: Use PersonalAgent Kind cluster\n"
        "        run: |\n"
        f'          cluster="{plan.name}"\n'
        f'          kubeconfig="{kubeconfig_reference}"\n'
        '          if ! kind get clusters | grep -Fx "$cluster" >/dev/null; then\n'
        '            echo "Kind cluster $cluster is not available" >&2\n'
        "            exit 1\n"
        "          fi\n"
        '          if [ ! -f "$kubeconfig" ]; then\n'
        '            echo "Dedicated kubeconfig not found at $kubeconfig" >&2\n'
        "            exit 1\n"
        "          fi\n"
        '          KUBECONFIG="$kubeconfig" kubectl --context "kind-$cluster" cluster-info\n'
        '          printf \'KUBECONFIG=%s\\n\' "$kubeconfig" >> "$GITHUB_ENV"\n'
        '          printf \'KIND_CLUSTER=%s\\n\' "$cluster" >> "$GITHUB_ENV"\n'
        '          printf \'cluster=%s\\n\' "$cluster" >> "$GITHUB_ENV"\n'
    )
    insertion_point = workflow.find("      - name: Configure noninteractive Docker access\n")
    if insertion_point < 0:
        docker_setup = workflow.find("docker context inspect")
        insertion_point = workflow.rfind("      - ", 0, docker_setup) if docker_setup >= 0 else -1
    if insertion_point < 0:
        raise AgentError("Could not locate the Docker setup step in the deploy workflow.")
    workflow = workflow[:insertion_point] + cluster_step + workflow[insertion_point:]

    readme = readme.replace(
        "localhost:<host-port>",
        f"localhost:{plan.host_port}",
    )
    if "## PersonalAgent local Kind cluster" not in readme:
        readme = readme.rstrip() + (
            "\n\n## PersonalAgent local Kind cluster\n\n"
            "Create this dedicated cluster once before its first deployment. "
            "It uses a separate kubeconfig and leaves the current kubectl context unchanged:\n\n"
            "```bash\n"
            'mkdir -p "$HOME/.kube/personalagent"\n'
            f"kind create cluster --name {plan.name} "
            "--config personalagent-kind-config.yaml "
            f'--kubeconfig "{kubeconfig_reference}"\n'
            "```\n\n"
            f"The application URL on the Kind host is `http://localhost:{plan.host_port}`. "
            "The workflow selects this cluster explicitly using its dedicated kubeconfig.\n"
        )

    configured = {
        **files,
        workflow_path: workflow,
        "README.md": readme,
        "personalagent-kind-config.yaml": _kind_config(plan),
    }
    return validate_files(configured)


def setup_cluster(project: Path, plan: ClusterPlan) -> Path:
    """Create the planned Kind cluster without changing the user's active context."""
    config_path = project / "personalagent-kind-config.yaml"
    if not config_path.is_file():
        raise AgentError(f"Kind cluster configuration is missing: {config_path}")

    clusters = set(run_local_command(["kind", "get", "clusters"]).splitlines())
    if plan.name in clusters:
        if not plan.kubeconfig.is_file():
            raise AgentError(
                f"Kind cluster {plan.name!r} exists, but its dedicated kubeconfig is missing: "
                f"{plan.kubeconfig}"
            )
    else:
        if plan.kubeconfig.exists():
            raise AgentError(
                f"A kubeconfig already exists for the planned cluster; refusing to overwrite: "
                f"{plan.kubeconfig}"
            )
        try:
            plan.kubeconfig.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            run_local_command(
                [
                    "kind",
                    "create",
                    "cluster",
                    "--name",
                    plan.name,
                    "--config",
                    str(config_path),
                    "--kubeconfig",
                    str(plan.kubeconfig),
                ]
            )
            if not plan.kubeconfig.is_file():
                raise AgentError("Kind completed without creating the requested kubeconfig.")
            plan.kubeconfig.chmod(0o600)
        except OSError as error:
            raise AgentError(f"Could not prepare the dedicated kubeconfig: {error}") from error

    context = run_local_command(
        ["kubectl", "--kubeconfig", str(plan.kubeconfig), "config", "current-context"]
    ).strip()
    if context != f"kind-{plan.name}":
        raise AgentError(
            f"Dedicated kubeconfig does not select the expected Kind cluster {plan.name!r}."
        )
    run_local_command(
        ["kubectl", "--kubeconfig", str(plan.kubeconfig), "--context", context, "cluster-info"]
    )
    actual_port = _mapped_host_port(plan.name)
    if actual_port != plan.host_port:
        raise AgentError(
            f"Kind cluster {plan.name!r} maps NodePort 30080 to host port {actual_port}, "
            f"not the planned port {plan.host_port}."
        )
    return plan.kubeconfig


def _kind_config(plan: ClusterPlan) -> str:
    return (
        "kind: Cluster\n"
        "apiVersion: kind.x-k8s.io/v1alpha4\n"
        f"name: {plan.name}\n"
        "nodes:\n"
        "  - role: control-plane\n"
        "    extraPortMappings:\n"
        "      - containerPort: 30080\n"
        f"        hostPort: {plan.host_port}\n"
        "        protocol: TCP\n"
    )


def _first_available_host_port(start: int = 8080, stop: int = 8180) -> int:
    for port in range(start, stop + 1):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            try:
                listener.bind(("0.0.0.0", port))
            except OSError:
                continue
            return port
    raise AgentError(f"No free host port is available in the range {start}-{stop}.")


def _mapped_host_port(cluster: str) -> int:
    mapping = run_local_command(
        ["docker", "port", f"{cluster}-control-plane", "30080/tcp"]
    ).strip()
    port_text = mapping.rsplit(":", 1)[-1]
    if not port_text.isdigit():
        raise AgentError(f"Could not determine the mapped host port for Kind cluster {cluster!r}.")
    return int(port_text)
