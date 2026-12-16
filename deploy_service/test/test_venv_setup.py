#!/usr/bin/env python3
"""Regression tests for the shared-venv Pi setup command and device_id guard.

Runs without a Pi, network or pip: a stub `python3` fabricates venv dirs and
the command is executed in a throwaway HOME with bash.

Run from the repo root:
    ~/venvs/scv-deploy/bin/python deploy_service/test/test_venv_setup.py -v
"""
import os
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import main  # noqa: E402


class PiSetupCommandTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = os.path.join(self.tmp.name, "home")
        self.stub_bin = os.path.join(self.tmp.name, "bin")
        os.makedirs(self.home)
        os.makedirs(self.stub_bin)
        # stub python3: `python3 -m venv DIR` fabricates DIR/bin/{python,pip}
        py3 = os.path.join(self.stub_bin, "python3")
        with open(py3, "w") as f:
            f.write(
                "#!/usr/bin/env bash\n"
                'if [ "$1" = "-m" ] && [ "$2" = "venv" ]; then\n'
                '  mkdir -p "$3/bin"\n'
                "  printf '#!/usr/bin/env bash\\nexit 0\\n' > \"$3/bin/python\"\n"
                "  printf '#!/usr/bin/env bash\\nexit 0\\n' > \"$3/bin/pip\"\n"
                '  chmod +x "$3/bin/python" "$3/bin/pip"\n'
                "fi\n"
                "exit 0\n")
        os.chmod(py3, 0o755)
        self.env = dict(os.environ, HOME=self.home,
                        PATH=self.stub_bin + os.pathsep + os.environ["PATH"])

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, device_id):
        cmd = main._pi_setup_command(device_id)
        return subprocess.run(["bash", "-c", cmd], env=self.env,
                              capture_output=True, text=True)

    def test_device_venv_is_a_symlink_to_the_shared_one(self):
        r = self._run("DEV_NEW")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("SETUP_OK", r.stdout)
        link = os.path.join(self.home, "scv_water_sensors", "DEV_NEW", "venv")
        self.assertTrue(os.path.islink(link))
        self.assertEqual(os.readlink(link),
                         os.path.join(self.home, "scv_water_sensors", "venv"))
        # verified imports -> the deps marker is written
        self.assertTrue(os.path.exists(
            os.path.join(self.home, "scv_water_sensors", "venv", ".deps_ok")))

    def test_deps_marker_only_written_after_import_check(self):
        shared_bin = os.path.join(self.home, "scv_water_sensors", "venv", "bin")
        os.makedirs(shared_bin)
        # a python that fails the dependency import check but is otherwise usable
        with open(os.path.join(shared_bin, "python"), "w") as f:
            f.write('#!/usr/bin/env bash\ncase "$*" in *smbus2*) exit 1;; esac\nexit 0\n')
        os.chmod(os.path.join(shared_bin, "python"), 0o755)
        with open(os.path.join(shared_bin, "pip"), "w") as f:
            f.write("#!/usr/bin/env bash\nexit 0\n")
        os.chmod(os.path.join(shared_bin, "pip"), 0o755)

        r = self._run("DEV_4")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("SETUP_OK", r.stdout)
        self.assertIn("deps incomplete", r.stdout)
        self.assertFalse(os.path.exists(
            os.path.join(self.home, "scv_water_sensors", "venv", ".deps_ok")))

    def test_existing_full_venv_is_consolidated(self):
        d = os.path.join(self.home, "scv_water_sensors", "DEV_1")
        os.makedirs(os.path.join(d, "venv", "bin"))
        r = self._run("DEV_1")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(os.path.islink(os.path.join(d, "venv")))

    def test_idempotent(self):
        self._run("DEV_2")
        r = self._run("DEV_2")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("SETUP_OK", r.stdout)

    def test_never_deletes_device_venv_when_shared_is_broken(self):
        d = os.path.join(self.home, "scv_water_sensors", "DEV_3")
        os.makedirs(os.path.join(d, "venv", "bin"))
        keep = os.path.join(d, "venv", "KEEP")
        open(keep, "w").close()
        shared_bin = os.path.join(self.home, "scv_water_sensors", "venv", "bin")
        os.makedirs(shared_bin)
        with open(os.path.join(shared_bin, "python"), "w") as f:
            f.write("#!/usr/bin/env bash\nexit 1\n")
        os.chmod(os.path.join(shared_bin, "python"), 0o755)

        r = self._run("DEV_3")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("SHARED_VENV_BROKEN", r.stdout)
        self.assertFalse(os.path.islink(os.path.join(d, "venv")))
        self.assertTrue(os.path.exists(keep))


class DeviceIdValidationTest(unittest.TestCase):
    def test_accepts_normal_ids(self):
        for ok in ("BH1750_C7D5", "TEMP_DHT22", "pi.sensor-1"):
            self.assertEqual(main._validate_device_id(ok), ok)

    def test_rejects_shell_metacharacters_and_traversal(self):
        from fastapi import HTTPException
        for bad in ("x; rm -rf /", "../../etc", "", "a b", "x$(id)", "-rf"):
            with self.assertRaises(HTTPException):
                main._validate_device_id(bad)


if __name__ == "__main__":
    unittest.main()
