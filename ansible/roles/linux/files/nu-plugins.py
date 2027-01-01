#!/usr/bin/env python3
"""Install core plugin registrations for one Linux Nushell user."""

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

CORE_PLUGINS = ("formats", "gstat", "inc", "polars", "query")
ANSI = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-?]*[ -/]*[@-~]")
ERROR = re.compile(r"(?m)^\s*(?:Error|error):")


class NuRunner:
    def __init__(self, executable, temporary):
        self.executable = executable
        self.temporary = Path(temporary)
        self.empty_config = self.temporary / "config.nu"
        self.empty_config.write_text("", encoding="utf-8")
        self.cwd = self.temporary / "empty-cwd"
        self.cwd.mkdir()

    def run(self, code, extra=None, registry=None, no_config=False, plugin=None, cwd=None):
        if no_config:
            argv = [self.executable, "--no-config-file"]
        else:
            argv = [self.executable, "--config", self.empty_config, "--env-config", self.empty_config]
        if registry is not None:
            argv += ["--plugin-config", str(registry)]
        if plugin is not None:
            argv += ["--plugins", json.dumps([str(plugin)])]
        argv += ["-c", code]
        environment = dict(os.environ, NO_COLOR="1")
        environment.update(extra or {})
        completed = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
            cwd=cwd or self.cwd,
            env=environment,
            check=False,
        )
        output = (completed.stdout or "").strip()
        plain = ANSI.sub("", (completed.stdout or "") + "\n" + (completed.stderr or ""))
        if completed.returncode != 0 or ERROR.search(plain):
            raise RuntimeError(f"Nushell command failed ({completed.returncode}): {code}\n{plain.strip()}")
        return output

    def read_registry(self, registry):
        if not Path(registry).parent.is_dir():
            return []
        raw = self.run(
            "plugin list | select name version filename | to json",
            registry=registry,
        )
        entries = json.loads(raw)
        if not isinstance(entries, list) or not all(isinstance(entry, dict) for entry in entries):
            raise RuntimeError(f"Unexpected Nushell plugin registry output: {raw}")
        return entries

    def add_plugin(self, registry, plugin):
        self.run(
            "plugin add --plugin-config $env.SHELL_NU_PLUGIN_CONFIG $env.SHELL_NU_PLUGIN_PATH",
            extra={
                "SHELL_NU_PLUGIN_CONFIG": str(registry),
                "SHELL_NU_PLUGIN_PATH": str(plugin),
            },
        )


def plugin_path(plugin_dir, name):
    return Path(plugin_dir) / f"nu_plugin_{name}"


def ensure_plugin_files(plugin_dir):
    paths = {}
    for name in CORE_PLUGINS:
        path = plugin_path(plugin_dir, name)
        if not path.is_file() or not os.access(path, os.X_OK):
            raise RuntimeError(f"Missing executable Nushell plugin: {path}")
        paths[name] = path.resolve()
    return paths


def has_current(entries, name, version, path):
    return any(
        entry.get("name") == name
        and entry.get("version") == version
        and os.path.realpath(str(entry.get("filename", ""))) == str(path)
        for entry in entries
    )


def smoke_test(runner, paths):
    checks = (
        ("inc", "41 | inc | to json", ("42",), {}),
        (
            "formats",
            "$env.SHELL_NU_SMOKE_INPUT | from ini | get section.key | to json",
            ('"value"',),
            {"SHELL_NU_SMOKE_INPUT": "[section]\nkey = value\n"},
        ),
        ("gstat", "gstat | get repo_name | to json", ('"no_repository"',), {}),
        (
            "query",
            "$env.SHELL_NU_SMOKE_INPUT | query json answer | to json",
            ("42",),
            {"SHELL_NU_SMOKE_INPUT": '{"answer": 42}'},
        ),
        (
            "polars",
            "[{a: 1}] | polars into-df | describe | to json",
            ('"NuDataFrame"', '"polars_dataframe"'),
            {},
        ),
    )
    for name, code, accepted, extra in checks:
        output = runner.run(code, extra=extra, no_config=True, plugin=paths[name])
        if output not in accepted:
            raise RuntimeError(f"Unexpected {name} plugin output: {output}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--nu", default="nu")
    parser.add_argument("--plugin-dir", required=True)
    parser.add_argument("--plugin-config")
    parser.add_argument("--verify", action="store_true")
    args = parser.parse_args()

    try:
        paths = ensure_plugin_files(args.plugin_dir)
        with tempfile.TemporaryDirectory(prefix="shell-nu-plugins-") as temporary:
            runner = NuRunner(args.nu, temporary)
            version = runner.run("(version).version")
            registry = args.plugin_config or runner.run("$nu.plugin-path")
            if not registry or not os.path.isabs(registry):
                raise RuntimeError(f"Invalid Nushell plugin registry path: {registry!r}")

            entries = runner.read_registry(registry)
            pending = [name for name in CORE_PLUGINS if not has_current(entries, name, version, paths[name])]
            if args.verify and pending:
                raise RuntimeError(f"Core Nushell plugins not registered correctly: {', '.join(pending)}")

            added = []
            for name in pending:
                if args.verify:
                    continue
                Path(registry).parent.mkdir(parents=True, exist_ok=True)
                runner.add_plugin(registry, paths[name])
                entries = runner.read_registry(registry)
                if not has_current(entries, name, version, paths[name]):
                    raise RuntimeError(f"Nushell did not register plugin correctly: {name}")
                added.append(name)

            smoke_test(runner, paths)
            print(
                json.dumps(
                    {
                        "changed": bool(added),
                        "added": added,
                        "verified": [name for name in CORE_PLUGINS if name not in added],
                        "plugin_config": registry,
                    }
                )
            )
        return 0
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        print(f"Nushell plugin registration failed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
