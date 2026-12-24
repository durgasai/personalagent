import contextlib
import io
import unittest
from pathlib import Path
from unittest.mock import patch

from personalagent.cluster import ClusterPlan
from personalagent.cli import main
from personalagent.deployment import DeploymentResult
from personalagent.generator import AgentError


class GenerateAndPublishTests(unittest.TestCase):
    @patch("personalagent.cli.generate_project")
    @patch(
        "personalagent.cli.validate_publish_destination",
        side_effect=AgentError("Cannot publish inside an existing Git repository."),
    )
    def test_nested_publish_output_is_rejected_before_generation(self, validate, generate):
        with contextlib.redirect_stderr(io.StringIO()):
            result = main([
                "Build an app",
                "--publish",
                "--repo",
                "owner/repository",
                "--confirm-publish",
            ])

        self.assertEqual(result, 1)
        validate.assert_called_once_with(Path("generated-app"))
        generate.assert_not_called()

    @patch("personalagent.cli.generate_project")
    def test_runner_setup_requires_publishing(self, generate):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            main(["Build an app", "--setup-runner"])
        generate.assert_not_called()

    @patch("personalagent.cli.generate_project")
    def test_cluster_setup_requires_runner_setup(self, generate):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            main(["Build an app", "--publish", "--repo", "owner/repository", "--setup-cluster"])
        generate.assert_not_called()

    @patch("personalagent.cli.sys.stdin.isatty", return_value=False)
    @patch("personalagent.cli.generate_project", return_value={"README.md": "sample"})
    @patch("personalagent.cli.validate_publish_destination", return_value=Path("/tmp/task-tracker"))
    @patch("personalagent.cli.write_project", return_value=Path("/tmp/task-tracker"))
    @patch("personalagent.cli.publish_repository")
    @patch("personalagent.cli.setup_runner")
    def test_combined_flow_publishes_before_installing_runner(
        self, setup, publish, write, validate, generate, _isatty
    ):
        events = []
        publish.side_effect = lambda *args: events.append("publish")
        setup.side_effect = lambda *_args: events.append("runner") or Path("runner-dir")

        result = main([
            "Build an app",
            "--output",
            "/tmp/task-tracker",
            "--publish",
            "--repo",
            "owner/repository",
            "--confirm-publish",
            "--setup-runner",
            "--confirm-security-risk",
        ])

        self.assertEqual(result, 0)
        self.assertEqual(events, ["publish", "runner"])
        validate.assert_called_once_with(Path("/tmp/task-tracker"))
        publish.assert_called_once_with(Path("/tmp/task-tracker"), "owner/repository")
        setup.assert_called_once_with("owner/repository")
        write.assert_called_once()
        generate.assert_called_once()

    @patch("personalagent.cli.sys.stdin.isatty", return_value=False)
    @patch("personalagent.cli.generate_project", return_value={"README.md": "sample"})
    @patch("personalagent.cli.validate_publish_destination", return_value=Path("/tmp/task-tracker"))
    @patch("personalagent.cli.write_project", return_value=Path("/tmp/task-tracker"))
    @patch("personalagent.cli.plan_cluster")
    @patch("personalagent.cli.configure_project_for_cluster")
    @patch("personalagent.cli.publish_repository")
    @patch("personalagent.cli.setup_cluster")
    @patch("personalagent.cli.setup_runner")
    @patch("personalagent.cli.verify_deployment")
    def test_cluster_flow_publishes_then_creates_cluster_then_registers_runner(
        self, verify, setup_runner_mock, setup_cluster_mock, publish, configure, plan,
        write, validate, generate, _isatty,
    ):
        cluster_plan = ClusterPlan(
            "pa-owner-repository-123456",
            8082,
            Path.home() / ".kube/personalagent/pa-owner-repository-123456-config",
        )
        plan.return_value = cluster_plan
        setup_cluster_mock.return_value = cluster_plan.kubeconfig
        setup_runner_mock.return_value = Path("runner-dir")
        events = []
        publish.side_effect = lambda *_args: events.append("publish")
        setup_cluster_mock.side_effect = lambda *_args: events.append("cluster") or cluster_plan.kubeconfig
        setup_runner_mock.side_effect = lambda *_args, **_kwargs: events.append("runner") or Path("runner-dir")
        verify.side_effect = lambda *_args, **_kwargs: events.append("verify") or DeploymentResult(
            123,
            "http://localhost:8082",
            200,
        )

        result = main([
            "Build an app",
            "--output",
            "/tmp/task-tracker",
            "--publish",
            "--repo",
            "owner/repository",
            "--confirm-publish",
            "--setup-cluster",
            "--confirm-cluster-setup",
            "--setup-runner",
            "--confirm-security-risk",
        ])

        self.assertEqual(result, 0)
        self.assertEqual(events, ["publish", "cluster", "runner", "verify"])
        configure.assert_called_once_with({"README.md": "sample"}, cluster_plan)
        setup_runner_mock.assert_called_once_with(
            "owner/repository",
            kubeconfig=cluster_plan.kubeconfig,
            cluster_name=cluster_plan.name,
        )
        verify.assert_called_once_with(
            "owner/repository",
            Path("/tmp/task-tracker"),
            cluster_plan.host_port,
            require_http_success=False,
        )
        plan.assert_called_once_with("owner/repository")

    @patch("builtins.input", return_value="n")
    @patch("personalagent.cli.sys.stdin.isatty", return_value=True)
    @patch("personalagent.cli.generate_project", return_value={"README.md": "sample"})
    @patch("personalagent.cli.validate_publish_destination", return_value=Path("/tmp/task-tracker"))
    @patch("personalagent.cli.write_project", return_value=Path("/tmp/task-tracker"))
    @patch("personalagent.cli.plan_cluster")
    @patch("personalagent.cli.configure_project_for_cluster", return_value={"README.md": "sample"})
    @patch("personalagent.cli.publish_repository")
    @patch("personalagent.cli.setup_cluster")
    @patch("personalagent.cli.setup_runner")
    def test_declining_cluster_setup_does_not_register_runner(
        self, setup_runner_mock, setup_cluster_mock, publish, _configure, plan, _write,
        _validate, _generate, _isatty, _input,
    ):
        plan.return_value = ClusterPlan(
            "pa-owner-repository-123456",
            8082,
            Path.home() / ".kube/personalagent/pa-owner-repository-123456-config",
        )

        result = main([
            "Build an app",
            "--publish",
            "--repo",
            "owner/repository",
            "--confirm-publish",
            "--setup-cluster",
            "--setup-runner",
            "--confirm-security-risk",
        ])

        self.assertEqual(result, 0)
        publish.assert_called_once()
        setup_cluster_mock.assert_not_called()
        setup_runner_mock.assert_not_called()


class RunnerCommandTests(unittest.TestCase):
    @patch("personalagent.cli.setup_runner")
    @patch("personalagent.cli.sys.stdin.isatty", return_value=False)
    def test_runner_requires_explicit_noninteractive_confirmation(self, _isatty, setup):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            main(["setup-runner", "--repo", "owner/repository"])
        setup.assert_not_called()

    @patch("personalagent.cli.setup_runner")
    @patch("personalagent.cli.sys.stdin.isatty", return_value=False)
    def test_confirmed_runner_command_calls_setup(self, _isatty, setup):
        setup.return_value = "/Users/test/.local/share/personalagent/runners/owner-repository"
        self.assertEqual(
            main([
                "setup-runner",
                "--repo",
                "owner/repository",
                "--confirm-security-risk",
            ]),
            0,
        )
        setup.assert_called_once()


if __name__ == "__main__":
    unittest.main()
