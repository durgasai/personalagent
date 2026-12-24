"""Install and register a verified self-hosted GitHub Actions runner on macOS."""

from __future__ import annotations

import hashlib
import json
import os
import platform
import posixpath
import re
import shutil
import socket
import ssl
import subprocess
import tarfile
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path, PurePosixPath

import certifi

from .generator import AgentError

REPOSITORY_NAME = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
RUNNER_LABEL = "local-k8s"
GITHUB_RUNNER_RELEASES = "repos/actions/runner/releases/latest"


def setup_runner(
    repository: str,
    install_root: Path | None = None,
    *,
    kubeconfig: Path | None = None,
    cluster_name: str | None = None,
) -> Path:
    """Install a checksum-verified runner, register it, and start its macOS service."""
    if not REPOSITORY_NAME.fullmatch(repository):
        raise AgentError("Repository must use the OWNER/NAME format.")
    if platform.system() != "Darwin":
        raise AgentError("Automatic runner service setup currently supports macOS only.")
    asset_suffix = _runner_asset_suffix()
    _run(["gh", "auth", "status"], auth_check=True)
    if (kubeconfig is None) != (cluster_name is None):
        raise AgentError("A dedicated cluster name and kubeconfig must be provided together.")
    if kubeconfig is None:
        context = _run(["kubectl", "config", "current-context"]).strip()
        if not context.startswith("kind-") or len(context) == len("kind-"):
            raise AgentError(
                "Automatic local image deployment currently requires an active Kind context."
            )
        cluster = context.removeprefix("kind-")
    else:
        context = _run(
            ["kubectl", "--kubeconfig", str(kubeconfig), "config", "current-context"]
        ).strip()
        cluster = cluster_name or ""
        if context != f"kind-{cluster}":
            raise AgentError(
                f"Dedicated kubeconfig does not select the expected Kind cluster {cluster!r}."
            )
    clusters = _run(["kind", "get", "clusters"]).splitlines()
    if cluster not in clusters:
        raise AgentError(f"Kind cluster {cluster!r} from the active context is not available.")
    _run(["docker", "info", "--format", "{{.ServerVersion}}"])
    kubectl = ["kubectl"]
    if kubeconfig is not None:
        kubectl.extend(["--kubeconfig", str(kubeconfig)])
    _run([*kubectl, "--context", context, "cluster-info"])

    release = _load_latest_release()
    asset = _find_asset(release, asset_suffix)
    staging: Path | None = None
    try:
        parent = (
            install_root or Path.home() / ".local" / "share" / "personalagent" / "runners"
        ).expanduser().resolve()
        parent.mkdir(parents=True, exist_ok=True)
        slug = repository.replace("/", "-")
        destination = parent / slug
        if destination.exists():
            raise AgentError(f"Runner install directory already exists; refusing to overwrite: {destination}")

        staging = Path(tempfile.mkdtemp(prefix=f".{slug}-", dir=parent))
        archive_path = staging / "runner.tar.gz"
        _download_verified(asset, archive_path)
        package = staging / "package"
        package.mkdir()
        _extract_runner(archive_path, package)
        archive_path.unlink()
        registration_token = _registration_token(repository)
        os.replace(package, destination)
    except OSError as error:
        raise AgentError(f"Could not prepare the runner installation: {error}") from error
    finally:
        if staging is not None and staging.exists():
            shutil.rmtree(staging)

    runner_name = re.sub(r"[^A-Za-z0-9_.-]", "-", socket.gethostname())
    runner_name = f"{runner_name}-{os.getpid()}"
    try:
        _run(
            [
                "./config.sh",
                "--url", f"https://github.com/{repository}",
                "--token", registration_token,
                "--name", runner_name,
                "--labels", RUNNER_LABEL,
                "--work", "_work",
                "--unattended",
            ],
            cwd=destination,
            sensitive=True,
        )
    except AgentError as error:
        raise AgentError(
            f"Runner files are installed at {destination}, but GitHub registration failed. "
            "Remove that directory before retrying."
        ) from error
    finally:
        registration_token = ""

    try:
        _run(["./svc.sh", "install"], cwd=destination)
        _run(["./svc.sh", "start"], cwd=destination)
        _run(["./svc.sh", "status"], cwd=destination)
    except AgentError as error:
        raise AgentError(
            f"Runner is registered at {destination}, but its macOS service did not start. "
            "Inspect the runner directory and run `./svc.sh status` there."
        ) from error
    return destination


def _runner_asset_suffix() -> str:
    machine = platform.machine().lower()
    if machine in {"x86_64", "amd64"}:
        architecture = "x64"
    elif machine in {"arm64", "aarch64"}:
        architecture = "arm64"
    else:
        raise AgentError(f"Unsupported macOS runner architecture: {machine}")
    return f"actions-runner-osx-{architecture}-"


def _load_latest_release() -> dict:
    output = _run(["gh", "api", GITHUB_RUNNER_RELEASES])
    try:
        release = json.loads(output)
    except json.JSONDecodeError as error:
        raise AgentError("GitHub returned invalid runner release metadata.") from error
    if not isinstance(release, dict) or not isinstance(release.get("assets"), list):
        raise AgentError("GitHub runner release metadata is missing its asset list.")
    return release


def _find_asset(release: dict, prefix: str) -> dict:
    assets = [
        asset for asset in release["assets"]
        if isinstance(asset, dict)
        and isinstance(asset.get("name"), str)
        and asset["name"].startswith(prefix)
        and asset["name"].endswith(".tar.gz")
    ]
    if len(assets) != 1:
        raise AgentError(f"Could not identify one official runner package for {prefix}.")
    asset = assets[0]
    digest = asset.get("digest")
    url = asset.get("browser_download_url")
    parsed_url = urllib.parse.urlparse(url or "")
    if (
        not isinstance(digest, str)
        or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest)
        or parsed_url.scheme != "https"
        or parsed_url.hostname != "github.com"
    ):
        raise AgentError("Runner release asset is missing a trusted HTTPS URL or SHA-256 digest.")
    return asset


def _download_verified(asset: dict, destination: Path) -> None:
    request = urllib.request.Request(
        asset["browser_download_url"],
        headers={"User-Agent": "personalagent-runner-setup"},
    )
    ca_bundle = os.environ.get("SSL_CERT_FILE") or certifi.where()
    context = ssl.create_default_context(cafile=ca_bundle)
    hasher = hashlib.sha256()
    try:
        with urllib.request.urlopen(request, timeout=120, context=context) as response:
            final_url = urllib.parse.urlparse(response.geturl())
            if final_url.scheme != "https" or final_url.hostname not in {
                "github.com",
                "release-assets.githubusercontent.com",
            }:
                raise AgentError("Runner download redirected to an untrusted host.")
            with destination.open("wb") as file:
                while chunk := response.read(1024 * 1024):
                    hasher.update(chunk)
                    file.write(chunk)
    except urllib.error.HTTPError as error:
        raise AgentError(f"Runner download failed with HTTP {error.code}.") from error
    except (urllib.error.URLError, TimeoutError) as error:
        raise AgentError(f"Could not download the GitHub runner: {error}") from error
    expected = asset["digest"].removeprefix("sha256:")
    if hasher.hexdigest() != expected:
        destination.unlink(missing_ok=True)
        raise AgentError("Runner package checksum did not match GitHub release metadata.")


def _extract_runner(archive_path: Path, destination: Path) -> None:
    try:
        with tarfile.open(archive_path, mode="r:gz") as archive:
            members = archive.getmembers()
            normalized: list[tuple[tarfile.TarInfo, PurePosixPath]] = []
            seen: set[str] = set()
            for member in members:
                path = PurePosixPath(member.name)
                if (
                    path.is_absolute()
                    or any(part == ".." for part in path.parts)
                    or "\\" in member.name
                    or "\x00" in member.name
                ):
                    raise AgentError(f"Runner archive contains an unsafe path: {member.name!r}")
                if not path.parts or path.as_posix() == ".":
                    continue
                if not (member.isdir() or member.isfile() or member.issym() or member.islnk()):
                    raise AgentError(f"Runner archive contains an unsupported file type: {member.name!r}")
                normalized_path = path.as_posix()
                if normalized_path in seen:
                    raise AgentError(f"Runner archive contains duplicate paths: {normalized_path}")
                seen.add(normalized_path)
                if member.issym():
                    link = PurePosixPath(member.linkname)
                    resolved_link = posixpath.normpath((path.parent / link).as_posix())
                    if (
                        link.is_absolute()
                        or "\\" in member.linkname
                        or "\x00" in member.linkname
                        or resolved_link == ".."
                        or resolved_link.startswith("../")
                    ):
                        raise AgentError(f"Runner archive contains an unsafe symlink: {member.name!r}")
                if member.islnk():
                    link = PurePosixPath(member.linkname)
                    if (
                        link.is_absolute()
                        or not link.parts
                        or any(part == ".." for part in link.parts)
                        or "\\" in member.linkname
                        or "\x00" in member.linkname
                        or link.as_posix() == "."
                    ):
                        raise AgentError(f"Runner archive contains an unsafe hard link: {member.name!r}")
                normalized.append((member, path))

            archive_members = {path.as_posix(): member for member, path in normalized}
            hard_links: list[tuple[PurePosixPath, PurePosixPath]] = []
            for member, path in normalized:
                if member.islnk():
                    link = PurePosixPath(member.linkname)
                    link_member = archive_members.get(link.as_posix())
                    if link_member is None or not (link_member.isfile() or link_member.islnk()):
                        raise AgentError(f"Runner archive hard link has an invalid target: {member.name!r}")
                    hard_links.append((path, link))

            for member, path in normalized:
                if member.issym() or member.islnk():
                    continue
                target = destination.joinpath(*path.parts)
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                    target.chmod(member.mode & 0o777)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                source = archive.extractfile(member)
                if source is None:
                    raise AgentError(f"Could not read runner archive file: {member.name}")
                with source, target.open("wb") as output:
                    shutil.copyfileobj(source, output)
                target.chmod(member.mode & 0o777)
            pending_links = hard_links
            while pending_links:
                unresolved: list[tuple[PurePosixPath, PurePosixPath]] = []
                linked = 0
                for path, link in pending_links:
                    source = destination.joinpath(*link.parts)
                    target = destination.joinpath(*path.parts)
                    if source.is_file() and not source.is_symlink():
                        target.parent.mkdir(parents=True, exist_ok=True)
                        os.link(source, target)
                        linked += 1
                    else:
                        unresolved.append((path, link))
                if not linked:
                    path, link = unresolved[0]
                    raise AgentError(
                        f"Runner archive hard link target could not be resolved: {link.as_posix()!r}"
                    )
                pending_links = unresolved
            for member, path in normalized:
                if member.issym():
                    target = destination.joinpath(*path.parts)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    os.symlink(member.linkname, target)
    except tarfile.TarError as error:
        raise AgentError("GitHub runner package is not a valid tar archive.") from error


def _registration_token(repository: str) -> str:
    try:
        output = _run(
            [
                "gh", "api", "--method", "POST",
                f"repos/{repository}/actions/runners/registration-token",
            ]
        )
        token = json.loads(output)["token"]
    except (json.JSONDecodeError, KeyError, TypeError) as error:
        raise AgentError("GitHub did not return a runner registration token.") from error
    if not isinstance(token, str) or not token:
        raise AgentError("GitHub returned an empty runner registration token.")
    return token


def _run(
    arguments: list[str],
    cwd: Path | None = None,
    *,
    auth_check: bool = False,
    sensitive: bool = False,
) -> str:
    environment = os.environ.copy()
    existing_paths = environment.get("PATH", "").split(os.pathsep)
    tool_paths = [
        str(Path.home() / ".local" / "bin"),
        str(Path.home() / ".docker" / "bin"),
        "/Applications/Docker.app/Contents/Resources/bin",
        "/opt/homebrew/bin",
        "/usr/local/bin",
    ]
    environment["PATH"] = os.pathsep.join(
        dict.fromkeys(path for path in [*tool_paths, *existing_paths] if path)
    )
    try:
        result = subprocess.run(
            arguments,
            cwd=cwd,
            env=environment,
            check=False,
            text=True,
            capture_output=True,
        )
    except FileNotFoundError as error:
        executable = arguments[0]
        if executable in {"gh", "kubectl", "kind", "docker"}:
            raise AgentError(f"Required command not found: {executable}.") from error
        raise AgentError(f"Runner command not found: {executable}.") from error
    if result.returncode:
        if auth_check:
            raise AgentError("GitHub CLI is not authenticated. Run `gh auth login` and try again.")
        if sensitive:
            raise AgentError("GitHub runner registration failed; check repository permissions and runner logs.")
        details = result.stderr.strip() or result.stdout.strip()
        raise AgentError(f"Command failed ({' '.join(arguments)}): {details}")
    return result.stdout


def run_local_command(arguments: list[str], cwd: Path | None = None) -> str:
    """Run a local Kind/Docker/Kubernetes command with the runner's PATH setup."""
    return _run(arguments, cwd)
