"""The plugin host child module must import before the managed YAML dependency env is active."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path


def test_plugin_host_child_imports_without_ruamel():
    """Bootstrap runs with the base interpreter, which has no ruamel.yaml; the child module
    must import cleanly then so the host can start before hermes_bootstrap selects the env."""
    code = "\n".join([
        "import importlib.abc, sys",
        "class _BlockRuamel(importlib.abc.MetaPathFinder):",
        "    def find_spec(self, fullname, path, target=None):",
        "        if fullname == 'ruamel' or fullname.startswith('ruamel.'):",
        "            raise ModuleNotFoundError(\"No module named 'ruamel'\", name='ruamel')",
        "sys.meta_path.insert(0, _BlockRuamel())",
        "import hermes_cli.plugin_host_child",
        "print('IMPORT_OK')",
    ])
    repo_root = Path(__file__).resolve().parents[2]
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "IMPORT_OK" in proc.stdout
