import hashlib
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from personalagent.cluster import (
    ClusterPlan,
    configure_project_for_cluster,
    plan_cluster,
    setup_cluster,
)
from personalagent.generator import AgentError
from test_generator import valid_files


class ClusterPlanningTests(unittest.TestCase):
    def test_plans_stable_cluster_name_and_uses_available_port(self):
        with tempfile.TemporaryDirectory() as directory, patch(
            "personalagent.cluster.run_local_command",
            return_value="",
        ), patch(
            "personalagent.cluster._first_available_host_port",
            return_value=8082,
        ):
            plan = plan_cluster("owner/task-tracker", Path(directory))

        self.assertRegex(plan.name, re.compile(r"^pa-owner-task-tracker-[0-9a-f]{6}$"))
        self.assertEqual(plan.host_port, 8082)
        self.assertEqual(plan.kubeconfig, Path(directory) / f"{plan.name}-config")

    def test_existing_cluster_reuses_its_mapped_port(self):
        with tempfile.TemporaryDirectory() as directory:
            name = f"pa-owner-app-{hashlib.sha256(b'owner/app').hexdigest()[:6]}"
            kubeconfig = Path(directory) / f"{name}-config"
            kubeconfig.touch()
            with patch(
                "personalagent.cluster.run_local_command",
                side_effect=[f"{name}\n", "127.0.0.1:8084\n"],
            ), patch("personalagent.cluster._first_available_host_port") as choose_port:
                plan = plan_cluster("owner/app", Path(directory))

        self.assertEqual(plan.host_port, 8084)
        choose_port.assert_not_called()

    def test_configures_workflow_readme_and_kind_mapping(self):
        plan = ClusterPlan("pa-owner-app-123456", 8083, Path.home() / ".kube/personalagent/test")
        files = {
            "README.md": "# App\n\nSee http://localhost:<host-port>.\n",
            ".github/workflows/deploy.yml": (
                "jobs:\n  deploy:\n"
                "    steps:\n"
                "      - name: Configure noninteractive Docker access\n"
                "        run: docker context show\n"
            ),
        }

        with patch("personalagent.cluster.validate_files", side_effect=lambda value: value):
            configured = configure_project_for_cluster(files, plan)

        workflow = configured[".github/workflows/deploy.yml"]
        self.assertIn("Use PersonalAgent Kind cluster", workflow)
        self.assertIn('kubeconfig="$HOME/.kube/personalagent/test"', workflow)
        self.assertIn("printf 'cluster=%s\\n'", workflow)
        self.assertIn("localhost:8083", configured["README.md"])
        self.assertIn("containerPort: 30080", configured["personalagent-kind-config.yaml"])
        self.assertIn("hostPort: 8083", configured["personalagent-kind-config.yaml"])

    def test_configured_project_passes_deployable_project_validation(self):
        plan = ClusterPlan(
            "pa-owner-app-123456",
            8083,
            Path.home() / ".kube" / "personalagent" / "pa-owner-app-config",
        )

        configured = configure_project_for_cluster(valid_files(), plan)

        self.assertIn(
            'kubeconfig="$HOME/.kube/personalagent/pa-owner-app-config"',
            configured[".github/workflows/deploy.yml"],
        )


class ClusterSetupTests(unittest.TestCase):
    def test_creates_cluster_and_verifies_its_isolated_kubeconfig(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory) / "project"
            project.mkdir()
            (project / "personalagent-kind-config.yaml").write_text("kind: Cluster\n")
            plan = ClusterPlan(
                "pa-owner-app-123456",
                8082,
                Path(directory) / ".kube" / "personalagent" / "cluster-config",
            )
            calls = []

            def run_command(arguments, cwd=None):
                calls.append(arguments)
                if arguments[:3] == ["kind", "get", "clusters"]:
                    return ""
                if arguments[:3] == ["kind", "create", "cluster"]:
                    kubeconfig = Path(arguments[arguments.index("--kubeconfig") + 1])
                    kubeconfig.write_text("current-context: kind-pa-owner-app-123456\n")
                    return ""
                if arguments[0] == "kubectl" and "current-context" in arguments:
                    return f"kind-{plan.name}\n"
                if arguments[0] == "docker":
                    return "127.0.0.1:8082\n"
                return ""

            with patch("personalagent.cluster.run_local_command", side_effect=run_command):
                result = setup_cluster(project, plan)

            self.assertEqual(result, plan.kubeconfig)
            self.assertEqual(plan.kubeconfig.stat().st_mode & 0o777, 0o600)
            self.assertIn("--kubeconfig", calls[1])
            self.assertTrue(any("cluster-info" in call for call in calls))

    def test_does_not_overwrite_a_stale_kubeconfig(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory) / "project"
            project.mkdir()
            (project / "personalagent-kind-config.yaml").write_text("kind: Cluster\n")
            plan = ClusterPlan("pa-owner-app-123456", 8082, Path(directory) / "existing-config")
            plan.kubeconfig.write_text("existing")

            with patch("personalagent.cluster.run_local_command", return_value=""):
                with self.assertRaisesRegex(AgentError, "refusing to overwrite"):
                    setup_cluster(project, plan)


if __name__ == "__main__":
    unittest.main()
