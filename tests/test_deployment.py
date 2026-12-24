import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from personalagent.deployment import verify_deployment
from personalagent.generator import AgentError


class DeploymentVerificationTests(unittest.TestCase):
    def test_waits_for_matching_actions_run_and_checks_application_url(self):
        head_sha = "a" * 40
        runs = [{
            "databaseId": 123,
            "headSha": head_sha,
            "status": "completed",
            "conclusion": "success",
        }]
        with tempfile.TemporaryDirectory() as directory, patch(
            "personalagent.deployment.run_local_command",
            side_effect=[f"{head_sha}\n", json.dumps(runs)],
        ), patch("personalagent.deployment.urllib.request.urlopen") as open_url:
            response = open_url.return_value.__enter__.return_value
            response.getcode.return_value = 200

            result = verify_deployment(
                "owner/repository",
                Path(directory),
                8083,
                require_http_success=True,
            )

        self.assertEqual(result.run_id, 123)
        self.assertEqual(result.url, "http://localhost:8083")
        self.assertEqual(result.http_status, 200)
        open_url.assert_called_once_with("http://localhost:8083", timeout=5)

    def test_reports_failed_actions_run_without_claiming_url_is_verified(self):
        head_sha = "b" * 40
        runs = [{
            "databaseId": 456,
            "headSha": head_sha,
            "status": "completed",
            "conclusion": "failure",
        }]
        with tempfile.TemporaryDirectory() as directory, patch(
            "personalagent.deployment.run_local_command",
            side_effect=[f"{head_sha}\n", json.dumps(runs)],
        ), patch("personalagent.deployment.urllib.request.urlopen") as open_url:
            with self.assertRaisesRegex(AgentError, "completed with failure"):
                verify_deployment("owner/repository", Path(directory), 8083)

        open_url.assert_not_called()


if __name__ == "__main__":
    unittest.main()
