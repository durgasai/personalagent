import json
import os
import ssl
import unittest
from unittest.mock import patch

from personalagent.generator import AgentError, generate_project, validate_files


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


if __name__ == "__main__":
    unittest.main()
