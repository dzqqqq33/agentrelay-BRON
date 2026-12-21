"""End-to-end test of zero-API-key offline `relay demo` and zero-install `bin/relay`."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from agent_relay import config, demo


class DemoE2ETest(unittest.TestCase):
    def test_offline_demo_passes(self):
        res = demo.run_demo(keep=False)
        self.assertTrue(res["ok"])
        self.assertTrue(res["landed"]["committed"])
        self.assertTrue(res["landed"]["cleaned"])

    def test_zero_install_bin_relay_demo_without_pythonpath(self):
        repo_root = Path(__file__).resolve().parent.parent
        launcher = repo_root / "bin" / "relay"
        self.assertTrue(launcher.is_file())
        self.assertTrue(os.access(launcher, os.X_OK))

        clean_env = dict(os.environ)
        clean_env.pop("PYTHONPATH", None)
        clean_env.pop("RELAY_TMPDIR", None)
        temp = tempfile.TemporaryDirectory(dir=str(config.temp_dir()))
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        (base / "private/var/folders").mkdir(parents=True)
        (base / "var").symlink_to(base / "private/var", target_is_directory=True)
        clean_env["TMPDIR"] = str(base / "var/folders")
        proc = subprocess.run(
            [str(launcher), "demo"],
            env=clean_env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(proc.returncode, 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
        self.assertIn("DEMO PASSED", proc.stdout)

        # Verify symlink-safe invocation on Linux/macOS
        with tempfile.TemporaryDirectory(dir=str(config.temp_dir())) as td:
            link = Path(td) / "relay"
            link.symlink_to(launcher)
            ver = subprocess.run(
                [str(link), "--version"],
                env=clean_env,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(ver.returncode, 0, ver.stderr)
            self.assertIn("agent-relay", ver.stdout)
