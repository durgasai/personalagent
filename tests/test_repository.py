import subprocess
import tempfile
import unittest
from pathlib import Path

from personalagent.generator import AgentError
from personalagent.repository import (
    publish_repository,
    validate_publish_destination,
    write_project,
)


class RepositoryTests(unittest.TestCase):
    def test_writes_project_files(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "app"
            result = write_project(output, {"src/main.py": "print('ok')\n"})
            self.assertEqual((result / "src/main.py").read_text(encoding="utf-8"), "print('ok')\n")

    def test_refuses_to_overwrite_nonempty_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "app"
            output.mkdir()
            (output / "keep.txt").write_text("keep", encoding="utf-8")
            with self.assertRaisesRegex(AgentError, "not empty"):
                write_project(output, {"src/main.py": "new"})

    def test_refuses_to_publish_inside_an_existing_git_repository(self):
        with tempfile.TemporaryDirectory() as directory:
            repository_root = Path(directory) / "personalagent"
            project = repository_root / "task-tracker"
            repository_root.mkdir()
            project.mkdir()
            subprocess.run(
                ["git", "-C", str(repository_root), "init"],
                check=True,
                capture_output=True,
                text=True,
            )

            with self.assertRaisesRegex(AgentError, "inside existing Git repository"):
                publish_repository(project, "owner/task-tracker")

    def test_allows_publish_destination_outside_a_git_repository(self):
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "task-tracker"
            self.assertEqual(validate_publish_destination(destination), destination.resolve())

    def test_rejects_malformed_repository_name_before_running_commands(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(AgentError, "OWNER/NAME"):
                publish_repository(Path(directory), "owner;rm/repo")


if __name__ == "__main__":
    unittest.main()
