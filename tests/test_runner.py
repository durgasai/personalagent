import io
import os
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from personalagent.generator import AgentError
from personalagent.runner import (
    _extract_runner,
    _find_asset,
    _runner_asset_suffix,
    _run,
    setup_runner,
)


class RunnerTests(unittest.TestCase):
    def test_selects_macos_x64_asset(self):
        with patch("personalagent.runner.platform.machine", return_value="x86_64"):
            self.assertEqual(_runner_asset_suffix(), "actions-runner-osx-x64-")

    def test_runner_commands_include_common_macos_tool_paths(self):
        with patch("personalagent.runner.subprocess.run") as run:
            run.return_value.returncode = 0
            run.return_value.stdout = "Docker version\n"

            self.assertEqual(_run(["docker", "--version"]), "Docker version\n")

        child_path = run.call_args.kwargs["env"]["PATH"].split(os.pathsep)
        self.assertIn(str(Path.home() / ".docker" / "bin"), child_path)
        self.assertIn("/Applications/Docker.app/Contents/Resources/bin", child_path)
        self.assertIn("/opt/homebrew/bin", child_path)

    def test_rejects_runner_asset_without_checksum(self):
        release = {
            "assets": [{
                "name": "actions-runner-osx-x64-2.0.0.tar.gz",
                "browser_download_url": "https://github.com/actions/runner/releases/download/file.tar.gz",
            }]
        }
        with self.assertRaisesRegex(AgentError, "SHA-256 digest"):
            _find_asset(release, "actions-runner-osx-x64-")

    def test_extracts_regular_runner_files(self):
        with tempfile.TemporaryDirectory() as directory:
            archive_path = Path(directory) / "runner.tar.gz"
            destination = Path(directory) / "runner"
            destination.mkdir()
            with tarfile.open(archive_path, "w:gz") as archive:
                content = b"runner"
                member = tarfile.TarInfo("bin/Runner.Listener")
                member.size = len(content)
                member.mode = 0o755
                archive.addfile(member, io.BytesIO(content))
                target = tarfile.TarInfo("bin/runner")
                target.type = tarfile.SYMTYPE
                target.linkname = "Runner.Listener"
                archive.addfile(target)

            _extract_runner(archive_path, destination)

            self.assertEqual((destination / "bin/Runner.Listener").read_bytes(), b"runner")
            self.assertTrue((destination / "bin/Runner.Listener").stat().st_mode & 0o100)
            self.assertTrue((destination / "bin/runner").is_symlink())

    def test_extracts_hard_links_to_runner_files(self):
        with tempfile.TemporaryDirectory() as directory:
            archive_path = Path(directory) / "runner.tar.gz"
            destination = Path(directory) / "runner"
            destination.mkdir()
            with tarfile.open(archive_path, "w:gz") as archive:
                content = b"runner"
                member = tarfile.TarInfo("externals/node24/bin/node")
                member.size = len(content)
                archive.addfile(member, io.BytesIO(content))
                link = tarfile.TarInfo("externals/node24/bin/corepack")
                link.type = tarfile.LNKTYPE
                link.linkname = "externals/node24/bin/node"
                archive.addfile(link)

            _extract_runner(archive_path, destination)

            node = destination / "externals/node24/bin/node"
            corepack = destination / "externals/node24/bin/corepack"
            self.assertEqual(corepack.read_bytes(), b"runner")
            self.assertEqual(corepack.stat().st_ino, node.stat().st_ino)

    def test_rejects_hard_link_path_traversal(self):
        with tempfile.TemporaryDirectory() as directory:
            archive_path = Path(directory) / "runner.tar.gz"
            destination = Path(directory) / "runner"
            destination.mkdir()
            with tarfile.open(archive_path, "w:gz") as archive:
                member = tarfile.TarInfo("bin/corepack")
                member.type = tarfile.LNKTYPE
                member.linkname = "../../outside"
                archive.addfile(member)

            with self.assertRaisesRegex(AgentError, "unsafe hard link"):
                _extract_runner(archive_path, destination)

    def test_rejects_archive_path_traversal(self):
        with tempfile.TemporaryDirectory() as directory:
            archive_path = Path(directory) / "runner.tar.gz"
            destination = Path(directory) / "runner"
            destination.mkdir()
            with tarfile.open(archive_path, "w:gz") as archive:
                content = b"not allowed"
                member = tarfile.TarInfo("../outside")
                member.size = len(content)
                archive.addfile(member, io.BytesIO(content))

            with self.assertRaisesRegex(AgentError, "unsafe path"):
                _extract_runner(archive_path, destination)

    def test_rejects_symlink_outside_runner_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            archive_path = Path(directory) / "runner.tar.gz"
            destination = Path(directory) / "runner"
            destination.mkdir()
            with tarfile.open(archive_path, "w:gz") as archive:
                member = tarfile.TarInfo("bin/escape")
                member.type = tarfile.SYMTYPE
                member.linkname = "../../../../outside"
                archive.addfile(member)

            with self.assertRaisesRegex(AgentError, "unsafe symlink"):
                _extract_runner(archive_path, destination)

    def test_rejects_non_macos_before_running_commands(self):
        with patch("personalagent.runner.platform.system", return_value="Linux"), patch(
            "personalagent.runner.subprocess.run"
        ) as run:
            with self.assertRaisesRegex(AgentError, "macOS only"):
                setup_runner("owner/repository")
        run.assert_not_called()

    def test_rejects_a_dedicated_kubeconfig_for_the_wrong_cluster(self):
        with patch("personalagent.runner.platform.system", return_value="Darwin"), patch(
            "personalagent.runner._run",
            side_effect=["", "kind-another-cluster\n"],
        ) as run:
            with self.assertRaisesRegex(AgentError, "expected Kind cluster"):
                setup_runner(
                    "owner/repository",
                    kubeconfig=Path("/tmp/task-tracker-config"),
                    cluster_name="task-tracker",
                )

        self.assertEqual(run.call_count, 2)


if __name__ == "__main__":
    unittest.main()
