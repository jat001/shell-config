import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / "ansible/roles/linux/files/nu-plugins.py"
CORE = ["formats", "gstat", "inc", "polars", "query"]

FAKE_NU = r"""#!/usr/bin/env python3
import json
import os
from pathlib import Path
import sys

args = sys.argv[1:]
code = args[args.index("-c") + 1] if "-c" in args else ""
state_path = Path(os.environ["FAKE_NU_STATE"])
state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {
    "entries": [], "add_calls": 0, "smoke": []
}
version = os.environ.get("FAKE_NU_VERSION", "0.118.0")
plugin_version = os.environ.get("FAKE_PLUGIN_VERSION", version)


def save():
    state_path.write_text(json.dumps(state), encoding="utf-8")


if code == "(version).version":
    print(version)
elif code == "$nu.plugin-path":
    print(os.environ["FAKE_PLUGIN_CONFIG"])
elif code.startswith("plugin list"):
    print(json.dumps(state["entries"]))
elif code.startswith("plugin add"):
    plugin = Path(os.environ["SHELL_NU_PLUGIN_PATH"])
    name = plugin.name.removeprefix("nu_plugin_")
    state["entries"] = [entry for entry in state["entries"] if entry["name"] != name]
    state["entries"].append({"name": name, "version": plugin_version, "filename": os.path.realpath(plugin)})
    state["add_calls"] += 1
    save()
elif "--plugins" in args:
    plugin = json.loads(args[args.index("--plugins") + 1])[0]
    name = Path(plugin).name.removeprefix("nu_plugin_")
    state["smoke"].append(name)
    save()
    if "from ini" in code:
        print('"value"')
    elif "gstat |" in code:
        print('"no_repository"')
    elif "query json" in code:
        print("42")
    elif "polars into-df" in code:
        print('"NuDataFrame"')
    elif "41 | inc" in code:
        print("42")
    else:
        print(f"unexpected smoke command: {code}", file=sys.stderr)
        sys.exit(1)
else:
    print(f"unexpected command: {args!r}", file=sys.stderr)
    sys.exit(1)
"""


class NuPluginTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.fake_nu = self.root / "fake-nu"
        self.fake_nu.write_text(FAKE_NU, encoding="utf-8")
        self.fake_nu.chmod(0o755)
        self.plugin_dir = self.root / "plugins-a"
        self.plugin_dir.mkdir()
        self.make_plugins(self.plugin_dir)
        self.state_path = self.root / "state.json"
        self.registry = self.root / "config/nushell/plugin.msgpackz"
        self.environment = {
            **os.environ,
            "FAKE_NU_STATE": str(self.state_path),
            "FAKE_PLUGIN_CONFIG": str(self.registry),
        }
        self.write_state(
            [
                {
                    "name": "example",
                    "version": "0.118.0",
                    "filename": str(self.root / "custom/nu_plugin_example"),
                }
            ]
        )

    def make_plugins(self, directory):
        directory.mkdir(parents=True, exist_ok=True)
        for name in CORE:
            path = directory / f"nu_plugin_{name}"
            path.write_bytes(b"fake")
            path.chmod(0o755)

    def write_state(self, entries, add_calls=0):
        self.state_path.write_text(
            json.dumps({"entries": entries, "add_calls": add_calls, "smoke": []}),
            encoding="utf-8",
        )

    def read_state(self):
        return json.loads(self.state_path.read_text(encoding="utf-8"))

    def run_helper(self, verify=False, success=True, plugin_dir=None, version=None, plugin_version=None):
        environment = dict(self.environment)
        if version:
            environment["FAKE_NU_VERSION"] = version
        environment["FAKE_PLUGIN_VERSION"] = plugin_version or version or "0.118.0"
        command = [
            sys.executable,
            str(HELPER),
            "--nu",
            str(self.fake_nu),
            "--plugin-dir",
            str(plugin_dir or self.plugin_dir),
        ]
        if verify:
            command.append("--verify")
        completed = subprocess.run(command, capture_output=True, text=True, env=environment, timeout=30)
        if success and completed.returncode != 0:
            self.fail(completed.stderr)
        if not success and completed.returncode == 0:
            self.fail(f"Expected failure, got {completed.stdout}")
        return json.loads(completed.stdout) if completed.returncode == 0 else None

    def test_registration_is_idempotent_and_preserves_unmanaged_entries(self):
        first = self.run_helper()
        self.assertTrue(first["changed"])
        self.assertEqual(first["added"], CORE)
        state = self.read_state()
        self.assertEqual(state["add_calls"], 5)
        names = [entry["name"] for entry in state["entries"]]
        self.assertCountEqual(names, CORE + ["example"])
        self.assertNotIn("custom_values", names)
        self.assertNotIn("stress_internals", names)

        second = self.run_helper()
        self.assertFalse(second["changed"])
        self.assertEqual(self.read_state()["add_calls"], 5)
        smoke_count = len(state["smoke"])
        self.run_helper(verify=True)
        self.assertGreater(len(self.read_state()["smoke"]), smoke_count)
        self.assertEqual(self.read_state()["add_calls"], 5)

    def test_version_upgrade_rewrites_all_core_entries(self):
        self.run_helper()
        upgraded = self.run_helper(version="0.119.0", plugin_version="0.119.0")
        self.assertTrue(upgraded["changed"])
        entries = self.read_state()["entries"]
        self.assertTrue(all(entry["version"] == "0.119.0" for entry in entries if entry["name"] in CORE))
        self.assertFalse(self.run_helper(version="0.119.0")["changed"])

    def test_new_plugin_directory_replaces_old_filenames(self):
        self.run_helper()
        second_dir = self.root / "plugins-b"
        self.make_plugins(second_dir)
        moved = self.run_helper(plugin_dir=second_dir)
        self.assertTrue(moved["changed"])
        entries = self.read_state()["entries"]
        for name in CORE:
            entry = next(item for item in entries if item["name"] == name)
            self.assertEqual(entry["filename"], str((second_dir / f"nu_plugin_{name}").resolve()))

    def test_verify_does_not_write_missing_registrations_and_missing_plugins_fail(self):
        before = self.read_state()
        self.run_helper(verify=True, success=False)
        self.assertEqual(self.read_state(), before)
        self.assertFalse(self.registry.parent.exists())

        self.run_helper()
        after = self.read_state()
        (self.plugin_dir / "nu_plugin_polars").unlink()
        self.run_helper(success=False)
        self.run_helper(verify=True, success=False)
        self.assertEqual(self.read_state(), after)

    def test_ansible_skips_registration_in_preview(self):
        account = (ROOT / "ansible/roles/linux/tasks/account.yml").read_text(encoding="utf-8")
        packages = (ROOT / "ansible/roles/windows/tasks/packages.yml").read_text(encoding="utf-8")
        self.assertIn("when: not ansible_check_mode", account)
        self.assertIn("when: not ansible_check_mode", packages)
        definitions = (ROOT / "ansible/group_vars/all/packages.yml").read_text(encoding="utf-8")
        for package in ("nushell-plugin_formats", "nushell-plugin_gstat", "nushell-plugin_inc"):
            self.assertIn(package, definitions)
        self.assertNotIn("nushell-plugin_example", definitions)
        self.assertNotIn("nushell-plugin_custom_values", definitions)
        self.assertNotIn("nushell-plugin_stress_internals", definitions)


if __name__ == "__main__":
    unittest.main()
