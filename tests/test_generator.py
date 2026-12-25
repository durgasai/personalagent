import json
import os
import ssl
import unittest
from unittest.mock import patch

from personalagent.generator import (
    AgentError,
    _enforce_nodeport_summary,
    _has_nodeport_summary,
    _job_block,
    generate_project,
    validate_files,
)


def valid_files():
    return {
        "README.md": "# Sample\n\nAccess through the NodePort URL, such as http://localhost:8080.\n",
        ".github/workflows/deploy.yml": (
            "jobs:\n  test:\n    runs-on: ubuntu-latest\n"
            "    steps:\n      - run: pytest\n"
            "  deploy:\n    needs: test\n    runs-on: [self-hosted, local-k8s]\n"
            "    if: github.event_name == 'push' && github.ref == 'refs/heads/main'\n"
            "    steps:\n      - run: echo \"$HOME/.local/bin\" >> \"$GITHUB_PATH\"\n"
            "      - run: echo \"$HOME/.docker/bin\" >> \"$GITHUB_PATH\"\n"
            "      - run: docker context inspect \"$docker_context\"\n"
            "      - run: echo \"DOCKER_HOST=$docker_host\" >> \"$GITHUB_ENV\"\n"
            "      - run: echo \"DOCKER_CONFIG=$RUNNER_TEMP/docker-config\" >> \"$GITHUB_ENV\"\n"
            "      - run: docker build -t sample:${GITHUB_SHA} .\n"
            "      - run: kind load docker-image sample:${GITHUB_SHA} --name cluster\n"
            "      - run: kubectl apply -f k8s/namespace.yaml\n"
            "      - run: |\n"
            "          namespace=\"sample\"\n"
            "          app_name=\"sample\"\n"
            "          own_service=\"${namespace}/${app_name}\"\n"
            "          services=\"$(kubectl get services --all-namespaces -o jsonpath='{range .items[*]}{.metadata.namespace}{\"/\"}{.metadata.name}{\" \"}{range .spec.ports[*]}{.nodePort}{\" \"}{end}{\"\\n\"}{end}')\"\n"
            "          if printf '%s\\n' \"$services\" | awk -v own_service=\"$own_service\" '$1 != own_service { for (i=2; i<=NF; i++) if ($i == \"30080\") found=1 } END { exit !found }'; then\n"
            "            echo 'NodePort 30080 is already assigned' >&2\n"
            "            exit 1\n"
            "          fi\n"
            "      - run: kubectl apply -f k8s/deployment.yaml -f k8s/service.yaml\n"
            "      - run: kubectl set image deployment/sample app=sample:${GITHUB_SHA} --namespace sample\n"
            "      - run: kubectl rollout status deployment/sample --namespace sample\n"
            "      - run: host_port=\"$(docker port \"$cluster-control-plane\" 30080/tcp | awk -F: 'END {print $NF}')\"\n"
            "      - run: echo \"http://localhost:${host_port}\" >> \"$GITHUB_STEP_SUMMARY\"\n"
        ),
        "k8s/namespace.yaml": (
            "apiVersion: v1\nkind: Namespace\nmetadata:\n  name: sample\n"
        ),
        "k8s/deployment.yaml": (
            "apiVersion: apps/v1\nkind: Deployment\n"
            "metadata:\n  name: sample\n  namespace: sample\n"
            "spec:\n  template:\n    spec:\n      containers:\n"
            "      - name: app\n        imagePullPolicy: IfNotPresent\n"
        ),
        "k8s/service.yaml": (
            "apiVersion: v1\nkind: Service\n"
            "metadata:\n  name: sample\n  namespace: sample\n"
            "spec:\n  type: NodePort\n  ports:\n"
            "    - port: 80\n      targetPort: 8000\n      nodePort: 30080\n"
        ),
        "Dockerfile": "FROM python:3.11-slim\nCMD app --host 0.0.0.0\n",
        "app.py": "print('hello')\n",
    }


class ValidateFilesTests(unittest.TestCase):
    def test_accepts_minimal_deployable_project(self):
        self.assertEqual(validate_files(valid_files()), valid_files())

    def test_requires_deployment_and_service_to_use_dedicated_namespace(self):
        files = valid_files()
        files["k8s/service.yaml"] = files["k8s/service.yaml"].replace(
            "  namespace: sample", "  namespace: default"
        )
        with self.assertRaisesRegex(AgentError, "dedicated Namespace"):
            validate_files(files)

    def test_requires_nodeport_service(self):
        files = valid_files()
        files["k8s/service.yaml"] = files["k8s/service.yaml"].replace(
            "type: NodePort", "type: ClusterIP"
        )
        with self.assertRaisesRegex(AgentError, "NodePort Service"):
            validate_files(files)

    def test_requires_namespace_before_application_manifests(self):
        files = valid_files()
        workflow = files[".github/workflows/deploy.yml"].replace(
            "kubectl apply -f k8s/namespace.yaml", "echo namespace step"
        )
        files[".github/workflows/deploy.yml"] = workflow.replace(
            "      - run: kubectl apply -f k8s/deployment.yaml -f k8s/service.yaml\n",
            "      - run: kubectl apply -f k8s/deployment.yaml -f k8s/service.yaml\n"
            "      - run: kubectl apply -f k8s/namespace.yaml\n",
        )
        with self.assertRaisesRegex(AgentError, "namespace before the application"):
            validate_files(files)

    def test_requires_nodeport_url_in_workflow_summary(self):
        files = valid_files()
        files[".github/workflows/deploy.yml"] = files[
            ".github/workflows/deploy.yml"
        ].replace("GITHUB_STEP_SUMMARY", "GITHUB_OUTPUT")
        with self.assertRaisesRegex(AgentError, "local NodePort URL"):
            validate_files(files)

    def test_nodeport_summary_is_added_when_rollout_step_indentation_is_unusual(self):
        workflow = valid_files()[".github/workflows/deploy.yml"].replace(
            "      - run: kubectl rollout status deployment/sample --namespace sample\n",
            "        - run: kubectl rollout status deployment/sample --namespace sample\n",
        )

        normalized = _enforce_nodeport_summary(workflow)
        deploy_job = _job_block(normalized, "deploy")

        self.assertIsNotNone(deploy_job)
        self.assertTrue(_has_nodeport_summary(deploy_job))

    def test_requires_nodeport_availability_check_before_service_apply(self):
        files = valid_files()
        files[".github/workflows/deploy.yml"] = files[
            ".github/workflows/deploy.yml"
        ].replace("kubectl get services --all-namespaces", "kubectl get services")
        with self.assertRaisesRegex(AgentError, "check NodePort 30080 availability"):
            validate_files(files)

    def test_nodeport_check_must_ignore_this_apps_service(self):
        files = valid_files()
        files[".github/workflows/deploy.yml"] = files[
            ".github/workflows/deploy.yml"
        ].replace("$1 != own_service", "$1 == own_service")
        with self.assertRaisesRegex(AgentError, "check NodePort 30080 availability"):
            validate_files(files)

    def test_rejects_path_traversal(self):
        files = valid_files()
        files["../outside.txt"] = "not allowed"
        with self.assertRaisesRegex(AgentError, "not allowed"):
            validate_files(files)

    def test_rejects_workflow_without_self_hosted_runner(self):
        files = valid_files()
        files[".github/workflows/deploy.yml"] = (
            files[".github/workflows/deploy.yml"].replace(
                "[self-hosted, local-k8s]", "ubuntu-latest"
            )
        )
        with self.assertRaisesRegex(AgentError, "self-hosted"):
            validate_files(files)

    def test_rejects_workflow_without_local_kubernetes_runner_label(self):
        files = valid_files()
        files[".github/workflows/deploy.yml"] = files[
            ".github/workflows/deploy.yml"
        ].replace("[self-hosted, local-k8s]", "self-hosted")
        with self.assertRaisesRegex(AgentError, "labeled local-k8s"):
            validate_files(files)

    def test_rejects_workflow_without_tests(self):
        files = valid_files()
        files[".github/workflows/deploy.yml"] = (
            files[".github/workflows/deploy.yml"].replace("pytest", "echo tests skipped")
        )
        with self.assertRaisesRegex(AgentError, "test command"):
            validate_files(files)

    def test_requires_deployment_to_wait_for_tests(self):
        files = valid_files()
        files[".github/workflows/deploy.yml"] = files[
            ".github/workflows/deploy.yml"
        ].replace("    needs: test\n", "")
        with self.assertRaisesRegex(AgentError, "depend on the test job"):
            validate_files(files)

    def test_requires_self_hosted_deployment_to_run_only_on_main_pushes(self):
        files = valid_files()
        files[".github/workflows/deploy.yml"] = files[
            ".github/workflows/deploy.yml"
        ].replace(
            "    if: github.event_name == 'push' && github.ref == 'refs/heads/main'\n",
            "",
        )
        with self.assertRaisesRegex(AgentError, "restricted to pushes to main"):
            validate_files(files)

    def test_requires_deploy_job_to_load_image_and_wait_for_rollout(self):
        files = valid_files()
        workflow = files[".github/workflows/deploy.yml"].replace(
            "kind load docker-image sample:${GITHUB_SHA} --name cluster\n", ""
        )
        files[".github/workflows/deploy.yml"] = workflow
        with self.assertRaisesRegex(AgentError, "load its image"):
            validate_files(files)

    def test_requires_deploy_job_to_use_the_built_image(self):
        files = valid_files()
        workflow = files[".github/workflows/deploy.yml"].replace(
            "kubectl set image deployment/sample app=sample:${GITHUB_SHA} --namespace sample\n",
            "",
        )
        files[".github/workflows/deploy.yml"] = workflow
        with self.assertRaisesRegex(AgentError, "use its built image"):
            validate_files(files)

    def test_requires_image_update_and_rollout_to_use_the_dedicated_namespace(self):
        files = valid_files()
        workflow = files[".github/workflows/deploy.yml"].replace(
            " --namespace sample\n",
            "\n",
        )
        files[".github/workflows/deploy.yml"] = workflow
        with self.assertRaisesRegex(AgentError, "dedicated namespace"):
            validate_files(files)

    def test_requires_noninteractive_docker_configuration(self):
        files = valid_files()
        workflow = files[".github/workflows/deploy.yml"].replace(
            "docker context inspect \"$docker_context\"\n",
            "",
        )
        files[".github/workflows/deploy.yml"] = workflow
        with self.assertRaisesRegex(AgentError, "noninteractive Docker access"):
            validate_files(files)

    def test_requires_local_image_pull_policy(self):
        files = valid_files()
        files["k8s/deployment.yaml"] = "apiVersion: apps/v1\nkind: Deployment\n"
        with self.assertRaisesRegex(AgentError, "imagePullPolicy"):
            validate_files(files)

    def test_rejects_file_and_directory_path_collision(self):
        files = valid_files()
        files["app.py/main.py"] = "not valid"
        with self.assertRaisesRegex(AgentError, "conflicts with a parent file"):
            validate_files(files)

    @patch("personalagent.generator.urllib.request.urlopen")
    def test_api_request_uses_verified_tls_context(self, mock_urlopen):
        response_data = {"choices": [{"message": {"content": json.dumps({"files": valid_files()})}}]}
        mock_response = mock_urlopen.return_value.__enter__.return_value
        mock_response.read.return_value = json.dumps(response_data).encode("utf-8")
        with patch.dict(os.environ, {"OPENAI_API_KEY": "test-key"}, clear=False):
            generate_project("A test app")

        context = mock_urlopen.call_args.kwargs["context"]
        self.assertIsInstance(context, ssl.SSLContext)
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)

    @patch("personalagent.generator.urllib.request.urlopen")
    def test_generation_normalizes_the_deploy_job_guard(self, mock_urlopen):
        files = valid_files()
        workflow_path = ".github/workflows/deploy.yml"
        files[workflow_path] = files[workflow_path].replace(
            "    if: github.event_name == 'push' && github.ref == 'refs/heads/main'\n",
            "    if: >-\n      github.ref == 'refs/heads/main'\n",
        )
        response_data = {"choices": [{"message": {"content": json.dumps({"files": files})}}]}
        mock_response = mock_urlopen.return_value.__enter__.return_value
        mock_response.read.return_value = json.dumps(response_data).encode("utf-8")

        with patch.dict(os.environ, {"OPENAI_API_KEY": "test-key"}, clear=False):
            generated = generate_project("A test app")

        self.assertIn(
            "    if: github.event_name == 'push' && github.ref == 'refs/heads/main'",
            generated[workflow_path],
        )

    @patch("personalagent.generator.urllib.request.urlopen")
    def test_generation_targets_the_local_kubernetes_runner(self, mock_urlopen):
        files = valid_files()
        workflow_path = ".github/workflows/deploy.yml"
        files[workflow_path] = files[workflow_path].replace(
            "    runs-on: [self-hosted, local-k8s]\n",
            "    runs-on:\n"
            "      group: local\n"
            "      labels: [self-hosted]\n",
        ).replace(
            "  deploy:\n",
            "  deploy: # deploy on the local runner\n",
        )

        response_data = {"choices": [{"message": {"content": json.dumps({"files": files})}}]}
        mock_response = mock_urlopen.return_value.__enter__.return_value
        mock_response.read.return_value = json.dumps(response_data).encode("utf-8")

        with patch.dict(os.environ, {"OPENAI_API_KEY": "test-key"}, clear=False):
            generated = generate_project("A test app")

        workflow = generated[workflow_path]
        self.assertIn("    runs-on: [self-hosted, local-k8s]", workflow)
        self.assertNotIn("group: local", workflow)

    @patch("personalagent.generator.urllib.request.urlopen")
    def test_generation_normalizes_test_job_aliases(self, mock_urlopen):
        files = valid_files()
        workflow_path = ".github/workflows/deploy.yml"
        files[workflow_path] = files[workflow_path].replace(
            "  test:\n",
            "  tests: # unit tests\n",
        ).replace(
            "    needs: test\n",
            "    needs: tests\n",
        )

        response_data = {"choices": [{"message": {"content": json.dumps({"files": files})}}]}
        mock_response = mock_urlopen.return_value.__enter__.return_value
        mock_response.read.return_value = json.dumps(response_data).encode("utf-8")

        with patch.dict(os.environ, {"OPENAI_API_KEY": "test-key"}, clear=False):
            generated = generate_project("A test app")

        workflow = generated[workflow_path]
        self.assertIn("  test: # unit tests", workflow)
        self.assertIn("    needs: test", workflow)

    @patch("personalagent.generator.urllib.request.urlopen")
    def test_generation_uses_supported_python_action_and_runtime(self, mock_urlopen):
        files = valid_files()
        workflow_path = ".github/workflows/deploy.yml"
        files[workflow_path] = files[workflow_path].replace(
            "      - run: pytest\n",
            "      - uses: actions/setup-python@v2\n"
            "        with:\n"
            "          python-version: '3.9'\n"
            "      - run: pytest\n",
        )
        response_data = {"choices": [{"message": {"content": json.dumps({"files": files})}}]}
        mock_response = mock_urlopen.return_value.__enter__.return_value
        mock_response.read.return_value = json.dumps(response_data).encode("utf-8")

        with patch.dict(os.environ, {"OPENAI_API_KEY": "test-key"}, clear=False):
            generated = generate_project("A Python app")

        workflow = generated[workflow_path]
        self.assertIn("actions/setup-python@v5", workflow)
        self.assertIn("python-version: 3.11", workflow)
        self.assertNotIn("python-version: '3.9'", workflow)

    @patch("personalagent.generator.urllib.request.urlopen")
    def test_generation_loads_image_into_the_active_kind_cluster(self, mock_urlopen):
        files = valid_files()
        workflow_path = ".github/workflows/deploy.yml"
        files[workflow_path] = files[workflow_path].replace(
            "kind load docker-image sample:${GITHUB_SHA} --name cluster",
            "kind load docker-image sample:${GITHUB_SHA}",
        )
        response_data = {"choices": [{"message": {"content": json.dumps({"files": files})}}]}
        mock_response = mock_urlopen.return_value.__enter__.return_value
        mock_response.read.return_value = json.dumps(response_data).encode("utf-8")

        with patch.dict(os.environ, {"OPENAI_API_KEY": "test-key"}, clear=False):
            generated = generate_project("A Python app")

        workflow = generated[workflow_path]
        self.assertIn(
            'kind load docker-image sample:${GITHUB_SHA} --name "$cluster"',
            workflow,
        )

    @patch("personalagent.generator.urllib.request.urlopen")
    def test_generation_replaces_truncated_kind_context_cluster_name(self, mock_urlopen):
        files = valid_files()
        workflow_path = ".github/workflows/deploy.yml"
        files[workflow_path] = files[workflow_path].replace(
            "kind load docker-image sample:${GITHUB_SHA} --name cluster",
            "kind load docker-image sample:${GITHUB_SHA} "
            "--name $(kubectl config current-context | cut -d '-' -f 2)",
        )
        response_data = {"choices": [{"message": {"content": json.dumps({"files": files})}}]}
        mock_response = mock_urlopen.return_value.__enter__.return_value
        mock_response.read.return_value = json.dumps(response_data).encode("utf-8")

        with patch.dict(os.environ, {"OPENAI_API_KEY": "test-key"}, clear=False):
            generated = generate_project("A Python app")

        workflow = generated[workflow_path]
        self.assertIn(
            'kind load docker-image sample:${GITHUB_SHA} --name "$cluster"',
            workflow,
        )
        self.assertNotIn("cut -d '-' -f 2", workflow)

    @patch("personalagent.generator.urllib.request.urlopen")
    def test_generation_upgrades_incompatible_flask_and_werkzeug_requirements(self, mock_urlopen):
        files = valid_files()
        files["requirements.txt"] = (
            "Flask==2.2.2\n"
            "Werkzeug==2.2.2\n"
            "pytest==8.4.2\n"
        )
        response_data = {"choices": [{"message": {"content": json.dumps({"files": files})}}]}
        mock_response = mock_urlopen.return_value.__enter__.return_value
        mock_response.read.return_value = json.dumps(response_data).encode("utf-8")

        with patch.dict(os.environ, {"OPENAI_API_KEY": "test-key"}, clear=False):
            generated = generate_project("A Python task tracker")

        self.assertEqual(
            generated["requirements.txt"],
            "Flask==3.1.2\nWerkzeug>=3.1,<4\npytest==8.4.2\n",
        )

    @patch("personalagent.generator.urllib.request.urlopen")
    def test_generation_removes_an_obsolete_extra_host_port_step(self, mock_urlopen):
        files = valid_files()
        workflow_path = ".github/workflows/deploy.yml"
        files[workflow_path] += (
            "      - name: Get the host port\n"
            "        run: |\n"
            "          HOST_PORT=$(docker port task-tracker 5000 | cut -d ':' -f 2)\n"
            "          echo \"http://localhost:\")HOST_PORT\" > \"$GITHUB_STEP_SUMMARY\"\n"
        )
        response_data = {"choices": [{"message": {"content": json.dumps({"files": files})}}]}
        mock_response = mock_urlopen.return_value.__enter__.return_value
        mock_response.read.return_value = json.dumps(response_data).encode("utf-8")

        with patch.dict(os.environ, {"OPENAI_API_KEY": "test-key"}, clear=False):
            generated = generate_project("A Python app")

        workflow = generated[workflow_path]
        self.assertIn("GITHUB_STEP_SUMMARY", workflow)
        self.assertNotIn("name: Get the host port", workflow)

    @patch("personalagent.generator.urllib.request.urlopen")
    def test_generation_removes_duplicate_url_step_with_unrecognized_name(self, mock_urlopen):
        files = valid_files()
        workflow_path = ".github/workflows/deploy.yml"
        files[workflow_path] += (
            "      - name: Writing summary\n"
            "        run: |\n"
            "          host_port=$(docker port task-tracker 5000 | cut -d ':' -f 2)\n"
            '          echo "http://localhost:${host_port}" >> "$GITHUB_STEP_SUMMARY"\n'
        )
        response_data = {"choices": [{"message": {"content": json.dumps({"files": files})}}]}
        mock_response = mock_urlopen.return_value.__enter__.return_value
        mock_response.read.return_value = json.dumps(response_data).encode("utf-8")

        with patch.dict(os.environ, {"OPENAI_API_KEY": "test-key"}, clear=False):
            generated = generate_project("A Python app")

        workflow = generated[workflow_path]
        self.assertIn('docker port "$cluster-control-plane" 30080/tcp', workflow)
        self.assertNotIn("name: Writing summary", workflow)
        self.assertNotIn("docker port task-tracker 5000", workflow)

    @patch("personalagent.generator.urllib.request.urlopen")
    def test_generation_restores_summary_after_removing_obsolete_host_port_step(self, mock_urlopen):
        files = valid_files()
        workflow_path = ".github/workflows/deploy.yml"
        workflow = files[workflow_path].replace(
            '      - run: host_port="$(docker port "$cluster-control-plane" 30080/tcp | awk -F: \'END {print $NF}\')"\n'
            '      - run: echo "http://localhost:${host_port}" >> "$GITHUB_STEP_SUMMARY"\n',
            "      - name: Get host port\n"
            "        run: |\n"
            '          host_port="$(docker port "$cluster-control-plane" 30080/tcp | awk -F: \'END {print $NF}\')"\n'
            '          echo "http://localhost:${host_port}" >> "$GITHUB_STEP_SUMMARY"\n',
        )
        files[workflow_path] = workflow
        response_data = {"choices": [{"message": {"content": json.dumps({"files": files})}}]}
        mock_response = mock_urlopen.return_value.__enter__.return_value
        mock_response.read.return_value = json.dumps(response_data).encode("utf-8")

        with patch.dict(os.environ, {"OPENAI_API_KEY": "test-key"}, clear=False):
            generated = generate_project("A Python app")

        workflow = generated[workflow_path]
        self.assertNotIn("name: Get host port", workflow)
        self.assertIn("name: Summarize local NodePort URL", workflow)
        self.assertIn("GITHUB_STEP_SUMMARY", workflow)

    @patch("personalagent.generator.urllib.request.urlopen")
    def test_generation_adds_a_test_command_from_python_tests(self, mock_urlopen):
        files = valid_files()
        workflow_path = ".github/workflows/deploy.yml"
        files[workflow_path] = files[workflow_path].replace(
            "      - run: pytest\n",
            "",
        )
        files["tests/test_sample.py"] = (
            "import unittest\n\n"
            "class SampleTests(unittest.TestCase):\n"
            "    def test_example(self):\n"
            "        self.assertTrue(True)\n"
        )

        response_data = {"choices": [{"message": {"content": json.dumps({"files": files})}}]}
        mock_response = mock_urlopen.return_value.__enter__.return_value
        mock_response.read.return_value = json.dumps(response_data).encode("utf-8")

        with patch.dict(os.environ, {"OPENAI_API_KEY": "test-key"}, clear=False):
            generated = generate_project("A test app")

        workflow = generated[workflow_path]
        self.assertIn("name: Run project tests", workflow)
        self.assertIn("run: python -m unittest discover", workflow)

    @patch("personalagent.generator.urllib.request.urlopen")
    def test_generation_creates_a_test_job_when_missing(self, mock_urlopen):
        files = valid_files()
        workflow_path = ".github/workflows/deploy.yml"
        workflow = files[workflow_path]
        deploy_start = workflow.index("  deploy:")
        files[workflow_path] = "jobs:\n" + workflow[deploy_start:].replace(
            "  deploy:\n",
            '  "deploy":\n',
            1,
        )
        files["tests/test_sample.py"] = (
            "import unittest\n\n"
            "class TestSample(unittest.TestCase):\n"
            "    def test_example(self):\n"
            "        self.assertTrue(True)\n"
        )

        response_data = {"choices": [{"message": {"content": json.dumps({"files": files})}}]}
        mock_response = mock_urlopen.return_value.__enter__.return_value
        mock_response.read.return_value = json.dumps(response_data).encode("utf-8")

        with patch.dict(os.environ, {"OPENAI_API_KEY": "test-key"}, clear=False):
            generated = generate_project("A test app")

        workflow = generated[workflow_path]
        self.assertIn("  test:\n", workflow)
        self.assertIn("  deploy:\n", workflow)
        self.assertIn("actions/checkout@v4", workflow)
        self.assertIn("python -m unittest discover", workflow)
        self.assertIn("    needs: test", workflow)

    @patch("personalagent.generator.urllib.request.urlopen")
    def test_generation_infers_javascript_test_runner(self, mock_urlopen):
        files = valid_files()
        workflow_path = ".github/workflows/deploy.yml"
        files[workflow_path] = files[workflow_path].replace(
            "      - run: pytest\n",
            "",
        )
        files["package.json"] = json.dumps({"devDependencies": {"vitest": "^1.0.0"}})
        files["tests/task-tracker.test.js"] = (
            'import { test, expect } from "vitest";\n'
            'test("example", () => expect(true).toBe(true));\n'
        )

        response_data = {"choices": [{"message": {"content": json.dumps({"files": files})}}]}
        mock_response = mock_urlopen.return_value.__enter__.return_value
        mock_response.read.return_value = json.dumps(response_data).encode("utf-8")

        with patch.dict(os.environ, {"OPENAI_API_KEY": "test-key"}, clear=False):
            generated = generate_project("A test app")

        self.assertIn(
            "run: npx vitest run",
            generated[workflow_path],
        )

    @patch("personalagent.generator.urllib.request.urlopen")
    def test_generation_inserts_a_nodeport_availability_check(self, mock_urlopen):
        files = valid_files()
        workflow_path = ".github/workflows/deploy.yml"
        workflow = files[workflow_path].replace(
            "  deploy:\n",
            "  deploy: # local Kubernetes deploy\n",
        )
        check_step = workflow.index("      - run: |\n")
        service_apply_step = workflow.index(
            "      - run: kubectl apply -f k8s/deployment.yaml",
            check_step,
        )
        workflow = workflow[:check_step] + workflow[service_apply_step:]
        deploy_start = workflow.index("  deploy:")
        workflow = workflow[:deploy_start] + "".join(
            "  " + line if line.startswith("      ") else line
            for line in workflow[deploy_start:].splitlines(keepends=True)
        )
        files[workflow_path] = workflow

        response_data = {"choices": [{"message": {"content": json.dumps({"files": files})}}]}
        mock_response = mock_urlopen.return_value.__enter__.return_value
        mock_response.read.return_value = json.dumps(response_data).encode("utf-8")

        with patch.dict(os.environ, {"OPENAI_API_KEY": "test-key"}, clear=False):
            generated = generate_project("A test app")

        deploy_workflow = generated[workflow_path]
        check_index = deploy_workflow.index("kubectl get services --all-namespaces")
        service_apply_index = deploy_workflow.index("k8s/service.yaml")
        self.assertLess(check_index, service_apply_index)
        self.assertIn('own_service="sample/sample"', deploy_workflow)
        self.assertIn('$1 != own_service', deploy_workflow)
        self.assertIn("NodePort 30080 is already assigned", deploy_workflow)
        self.assertIn("        - name: Check NodePort availability", deploy_workflow)

    @patch("personalagent.generator.urllib.request.urlopen")
    def test_generation_removes_nodeport_check_after_service_apply(self, mock_urlopen):
        files = valid_files()
        workflow_path = ".github/workflows/deploy.yml"
        files[workflow_path] += (
            "      - name: Check NodePort availability\n"
            "        run: |\n"
            "          if kubectl get services --all-namespaces | grep 30080; then\n"
            "            echo 'NodePort 30080 is already assigned' >&2\n"
            "            exit 1\n"
            "          fi\n"
        )
        response_data = {"choices": [{"message": {"content": json.dumps({"files": files})}}]}
        mock_response = mock_urlopen.return_value.__enter__.return_value
        mock_response.read.return_value = json.dumps(response_data).encode("utf-8")

        with patch.dict(os.environ, {"OPENAI_API_KEY": "test-key"}, clear=False):
            generated = generate_project("A Python app")

        workflow = generated[workflow_path]
        self.assertIn('own_service="${namespace}/${app_name}"', workflow)
        self.assertNotIn("name: Check NodePort availability", workflow)

    @patch("personalagent.generator.urllib.request.urlopen")
    def test_generation_publishes_the_nodeport_url_after_rollout(self, mock_urlopen):
        files = valid_files()
        workflow_path = ".github/workflows/deploy.yml"
        workflow = files[workflow_path].replace(
            "      - run: host_port=\"$(docker port \"$cluster-control-plane\" 30080/tcp | awk -F: 'END {print $NF}')\"\n",
            "",
        ).replace(
            "      - run: echo \"http://localhost:${host_port}\" >> \"$GITHUB_STEP_SUMMARY\"\n",
            "",
        )
        files[workflow_path] = workflow

        response_data = {"choices": [{"message": {"content": json.dumps({"files": files})}}]}
        mock_response = mock_urlopen.return_value.__enter__.return_value
        mock_response.read.return_value = json.dumps(response_data).encode("utf-8")

        with patch.dict(os.environ, {"OPENAI_API_KEY": "test-key"}, clear=False):
            generated = generate_project("A test app")

        workflow = generated[workflow_path]
        rollout_index = workflow.index("kubectl rollout status")
        summary_index = workflow.index("GITHUB_STEP_SUMMARY")
        self.assertLess(rollout_index, summary_index)
        self.assertIn("docker port", workflow[rollout_index:])
        self.assertIn("No host-port mapping found for NodePort 30080", workflow)
        self.assertIn("http://localhost:%s", workflow)

    @patch("personalagent.generator.urllib.request.urlopen")
    def test_generation_adds_nodeport_access_instructions_to_readme(self, mock_urlopen):
        files = valid_files()
        files["README.md"] = "# Task tracker\n\nManage tasks here.\n"

        response_data = {"choices": [{"message": {"content": json.dumps({"files": files})}}]}
        mock_response = mock_urlopen.return_value.__enter__.return_value
        mock_response.read.return_value = json.dumps(response_data).encode("utf-8")

        with patch.dict(os.environ, {"OPENAI_API_KEY": "test-key"}, clear=False):
            generated = generate_project("A test app")

        readme = generated["README.md"]
        self.assertIn("Manage tasks here.", readme)
        self.assertIn("NodePort", readme)
        self.assertIn("localhost:<host-port>", readme)
        self.assertIn("GitHub Actions run summary", readme)

    @patch("personalagent.generator.urllib.request.urlopen")
    def test_generation_sets_docker_host_when_missing(self, mock_urlopen):
        files = valid_files()
        files["Dockerfile"] = "FROM python:3.11-slim\nCMD python app.py\n"

        response_data = {"choices": [{"message": {"content": json.dumps({"files": files})}}]}
        mock_response = mock_urlopen.return_value.__enter__.return_value
        mock_response.read.return_value = json.dumps(response_data).encode("utf-8")

        with patch.dict(os.environ, {"OPENAI_API_KEY": "test-key"}, clear=False):
            generated = generate_project("A test app")

        dockerfile = generated["Dockerfile"]
        self.assertIn("ENV HOST=0.0.0.0", dockerfile)
        self.assertLess(dockerfile.index("ENV HOST=0.0.0.0"), dockerfile.index("CMD python app.py"))

    @patch("personalagent.generator.urllib.request.urlopen")
    def test_generation_replaces_loopback_docker_bind(self, mock_urlopen):
        files = valid_files()
        files["Dockerfile"] = (
            "FROM python:3.11-slim\n"
            "CMD [\"uvicorn\", \"app:app\", \"--host\", \"127.0.0.1\"]\n"
        )

        response_data = {"choices": [{"message": {"content": json.dumps({"files": files})}}]}
        mock_response = mock_urlopen.return_value.__enter__.return_value
        mock_response.read.return_value = json.dumps(response_data).encode("utf-8")

        with patch.dict(os.environ, {"OPENAI_API_KEY": "test-key"}, clear=False):
            generated = generate_project("A test app")

        dockerfile = generated["Dockerfile"]
        self.assertIn('"--host", "0.0.0.0"', dockerfile)
        self.assertNotIn("127.0.0.1", dockerfile)

    @patch("personalagent.generator.urllib.request.urlopen")
    def test_generation_moves_namespace_apply_before_application_manifests(self, mock_urlopen):
        files = valid_files()
        workflow_path = ".github/workflows/deploy.yml"
        workflow = files[workflow_path].replace(
            "      - run: kubectl apply -f k8s/namespace.yaml\n",
            "",
        )
        workflow = workflow.replace(
            "      - run: kubectl apply -f k8s/deployment.yaml -f k8s/service.yaml\n",
            "      - run: kubectl apply -f k8s/deployment.yaml -f k8s/service.yaml\n"
            "      - run: kubectl apply -f k8s/namespace.yaml\n",
        )
        files[workflow_path] = workflow

        response_data = {"choices": [{"message": {"content": json.dumps({"files": files})}}]}
        mock_response = mock_urlopen.return_value.__enter__.return_value
        mock_response.read.return_value = json.dumps(response_data).encode("utf-8")

        with patch.dict(os.environ, {"OPENAI_API_KEY": "test-key"}, clear=False):
            generated = generate_project("A test app")

        deploy_workflow = generated[workflow_path]
        namespace_apply = deploy_workflow.index("kubectl apply -f k8s/namespace.yaml")
        deployment_apply = deploy_workflow.index("kubectl apply -f k8s/deployment.yaml")
        service_apply = deploy_workflow.index("k8s/service.yaml")
        self.assertLess(namespace_apply, deployment_apply)
        self.assertLess(namespace_apply, service_apply)

    @patch("personalagent.generator.urllib.request.urlopen")
    def test_generation_updates_deployment_to_the_built_image(self, mock_urlopen):
        files = valid_files()
        workflow_path = ".github/workflows/deploy.yml"
        files[workflow_path] = files[workflow_path].replace(
            "      - run: kubectl set image deployment/sample app=sample:${GITHUB_SHA} --namespace sample\n",
            "",
        )

        response_data = {"choices": [{"message": {"content": json.dumps({"files": files})}}]}
        mock_response = mock_urlopen.return_value.__enter__.return_value
        mock_response.read.return_value = json.dumps(response_data).encode("utf-8")

        with patch.dict(os.environ, {"OPENAI_API_KEY": "test-key"}, clear=False):
            generated = generate_project("A test app")

        workflow = generated[workflow_path]
        self.assertIn('image="sample:${GITHUB_SHA}"', workflow)
        self.assertIn('kind load docker-image "$image" --name "$cluster"', workflow)
        self.assertIn(
            'kubectl set image deployment/sample app="$image" --namespace sample',
            workflow,
        )
        self.assertLess(
            workflow.index("kubectl set image deployment/sample"),
            workflow.index("kubectl rollout status"),
        )

    @patch("personalagent.generator.urllib.request.urlopen")
    def test_generation_adds_image_update_when_rollout_step_is_missing(self, mock_urlopen):
        files = valid_files()
        workflow_path = ".github/workflows/deploy.yml"
        workflow = files[workflow_path].replace(
            "      - run: kubectl set image deployment/sample app=sample:${GITHUB_SHA} --namespace sample\n",
            "",
        ).replace(
            "      - run: kubectl rollout status deployment/sample --namespace sample\n",
            "",
        )
        files[workflow_path] = workflow

        response_data = {"choices": [{"message": {"content": json.dumps({"files": files})}}]}
        mock_response = mock_urlopen.return_value.__enter__.return_value
        mock_response.read.return_value = json.dumps(response_data).encode("utf-8")

        with patch.dict(os.environ, {"OPENAI_API_KEY": "test-key"}, clear=False):
            generated = generate_project("A test app")

        workflow = generated[workflow_path]
        apply_index = workflow.index("kubectl apply -f k8s/deployment.yaml")
        image_index = workflow.index(
            'kubectl set image deployment/sample app="$image" --namespace sample'
        )
        rollout_index = workflow.index(
            "kubectl rollout status deployment/sample --namespace sample"
        )
        self.assertLess(apply_index, image_index)
        self.assertLess(image_index, rollout_index)

    @patch("personalagent.generator.urllib.request.urlopen")
    def test_generation_builds_an_image_for_buildx_workflows(self, mock_urlopen):
        files = valid_files()
        workflow_path = ".github/workflows/deploy.yml"
        files[workflow_path] = files[workflow_path].replace(
            "docker build -t sample:${GITHUB_SHA} .",
            "docker buildx build -t sample:${GITHUB_SHA} .",
        )

        response_data = {"choices": [{"message": {"content": json.dumps({"files": files})}}]}
        mock_response = mock_urlopen.return_value.__enter__.return_value
        mock_response.read.return_value = json.dumps(response_data).encode("utf-8")

        with patch.dict(os.environ, {"OPENAI_API_KEY": "test-key"}, clear=False):
            generated = generate_project("A test app")

        workflow = generated[workflow_path]
        build_index = workflow.index('docker build --tag "$image" .')
        load_index = workflow.index("kind load docker-image sample:${GITHUB_SHA}")
        self.assertLess(build_index, load_index)
        self.assertIn("docker buildx build -t sample:${GITHUB_SHA} .", workflow)

    @patch("personalagent.generator.urllib.request.urlopen")
    def test_generation_adds_local_kind_and_docker_paths(self, mock_urlopen):
        files = valid_files()
        workflow_path = ".github/workflows/deploy.yml"
        workflow = files[workflow_path].replace(
            '      - run: echo "$HOME/.local/bin" >> "$GITHUB_PATH"\n',
            "",
        ).replace(
            '      - run: echo "$HOME/.docker/bin" >> "$GITHUB_PATH"\n',
            "",
        )
        files[workflow_path] = workflow

        response_data = {"choices": [{"message": {"content": json.dumps({"files": files})}}]}
        mock_response = mock_urlopen.return_value.__enter__.return_value
        mock_response.read.return_value = json.dumps(response_data).encode("utf-8")

        with patch.dict(os.environ, {"OPENAI_API_KEY": "test-key"}, clear=False):
            generated = generate_project("A test app")

        workflow = generated[workflow_path]
        path_step = workflow.index("Add local tools to PATH")
        build_step = workflow.index("docker build -t sample:${GITHUB_SHA}")
        self.assertIn('echo "$HOME/.local/bin" >> "$GITHUB_PATH"', workflow)
        self.assertIn('echo "$HOME/.docker/bin" >> "$GITHUB_PATH"', workflow)
        self.assertLess(path_step, build_step)

    @patch("personalagent.generator.urllib.request.urlopen")
    def test_generation_configures_noninteractive_docker_access(self, mock_urlopen):
        files = valid_files()
        workflow_path = ".github/workflows/deploy.yml"
        workflow = files[workflow_path].replace(
            "      - run: docker build -t sample:${GITHUB_SHA} .\n",
            "      - run: >\n"
            "          docker\n"
            "          build -t sample:${GITHUB_SHA} .\n",
        ).replace(
            "  deploy:\n",
            "  deploy: # generated deployment job\n",
        )
        for line in (
            '      - run: docker context inspect "$docker_context"\n',
            '      - run: echo "DOCKER_HOST=$docker_host" >> "$GITHUB_ENV"\n',
            '      - run: echo "DOCKER_CONFIG=$RUNNER_TEMP/docker-config" >> "$GITHUB_ENV"\n',
        ):
            workflow = workflow.replace(line, "")
        files[workflow_path] = workflow

        response_data = {"choices": [{"message": {"content": json.dumps({"files": files})}}]}
        mock_response = mock_urlopen.return_value.__enter__.return_value
        mock_response.read.return_value = json.dumps(response_data).encode("utf-8")

        with patch.dict(os.environ, {"OPENAI_API_KEY": "test-key"}, clear=False):
            generated = generate_project("A test app")

        workflow = generated[workflow_path]
        setup_index = workflow.index("Configure noninteractive Docker access")
        build_index = workflow.index("build -t sample")
        self.assertLess(setup_index, build_index)
        self.assertIn("docker context inspect \"$docker_context\"", workflow)
        self.assertIn("DOCKER_HOST=%s", workflow)
        self.assertIn("DOCKER_CONFIG=%s", workflow)
        self.assertIn('mktemp -d "$RUNNER_TEMP/docker-config.XXXXXX"', workflow)

    @patch("personalagent.generator.urllib.request.urlopen")
    def test_generation_adds_the_namespace_to_image_and_rollout_commands(self, mock_urlopen):
        files = valid_files()
        workflow_path = ".github/workflows/deploy.yml"
        files[workflow_path] = files[workflow_path].replace(" --namespace sample\n", "\n")

        response_data = {"choices": [{"message": {"content": json.dumps({"files": files})}}]}
        mock_response = mock_urlopen.return_value.__enter__.return_value
        mock_response.read.return_value = json.dumps(response_data).encode("utf-8")

        with patch.dict(os.environ, {"OPENAI_API_KEY": "test-key"}, clear=False):
            generated = generate_project("A test app")

        workflow = generated[workflow_path]
        self.assertIn(
            "kubectl set image deployment/sample app=sample:${GITHUB_SHA} --namespace sample",
            workflow,
        )
        self.assertIn(
            "kubectl rollout status deployment/sample --namespace sample",
            workflow,
        )


if __name__ == "__main__":
    unittest.main()
