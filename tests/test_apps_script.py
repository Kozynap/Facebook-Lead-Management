import os
import shutil
import subprocess
import unittest

SCRIPT_TESTS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "apps_script")


class GoogleAppsScriptTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node.js is not installed")
    def test_script_logic_passes_in_node(self):
        result = subprocess.run(["node", "--test", SCRIPT_TESTS], capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
