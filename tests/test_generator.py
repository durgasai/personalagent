import unittest

from personalagent.generator import AgentError, validate_files


def valid_files():
    return {
        "README.md": "# Sample\n",
        ".github/workflows/deploy.yml": (
            "jobs:\n  test:\n    runs-on: ubuntu-latest\n"
            "    steps:\n      - run: pytest\n"
            "  deploy:\n    needs: test\n    runs-on: [self-hosted, linux]\n"
            "    steps:\n      - run: kubectl apply -f k8s/\n"
        ),
        "k8s/deployment.yaml": "apiVersion: apps/v1\nkind: Deployment\n",
        "app.py": "print('hello')\n",
    }


class ValidateFilesTests(unittest.TestCase):
    def test_accepts_minimal_deployable_project(self):
        self.assertEqual(validate_files(valid_files()), valid_files())

    def test_rejects_path_traversal(self):
        files = valid_files()
        files["../outside.txt"] = "not allowed"
        with self.assertRaisesRegex(AgentError, "not allowed"):
            validate_files(files)

    def test_rejects_workflow_without_self_hosted_runner(self):
        files = valid_files()
        files[".github/workflows/deploy.yml"] = (
            "jobs:\n  test:\n    runs-on: ubuntu-latest\n"
            "    steps:\n      - run: pytest\n"
            "  deploy:\n    needs: test\n    runs-on: ubuntu-latest\n"
            "    steps:\n      - run: kubectl apply -f k8s/\n"
        )
        with self.assertRaisesRegex(AgentError, "self-hosted"):
            validate_files(files)

    def test_rejects_workflow_without_tests(self):
        files = valid_files()
        files[".github/workflows/deploy.yml"] = (
            "jobs:\n  test:\n    runs-on: ubuntu-latest\n"
            "  deploy:\n    needs: test\n    runs-on: self-hosted\n"
            "    steps:\n      - run: kubectl apply -f k8s/\n"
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

    def test_rejects_file_and_directory_path_collision(self):
        files = valid_files()
        files["app.py/main.py"] = "not valid"
        with self.assertRaisesRegex(AgentError, "conflicts with a parent file"):
            validate_files(files)


if __name__ == "__main__":
    unittest.main()
