"""Exercise native-client account UI with isolated, synthetic Node ports."""
import subprocess
import unittest
from pathlib import Path


class ClientAccountUITests(unittest.TestCase):
    def test_synthetic_account_workflows(self):
        result = subprocess.run(
            ["node", "--test", "tests/test_client_accounts_ui.cjs"],
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True,
            text=True,
            timeout=45,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
