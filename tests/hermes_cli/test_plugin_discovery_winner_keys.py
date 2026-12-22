"""Discovery hands every gate the same immutable view of this sweep's winners."""

from unittest.mock import patch

from hermes_cli.plugins import PluginManager, PluginManifest


def test_manifest_gates_share_winner_keys_per_sweep(monkeypatch):
    manager = PluginManager()
    manifests = [PluginManifest(name=name, source="user") for name in ("alpha", "beta")]
    monkeypatch.setattr(manager, "_collect_directory_manifests", lambda: list(manifests))
    monkeypatch.setattr(manager, "_scan_entry_points", lambda: [])

    with patch.object(manager, "_gate_manifest", return_value=False) as gate:
        manager._discover_and_load_inner()
        first, second = gate.call_args_list
        keys = first.args[3]
        assert keys == {"alpha", "beta"}
        assert second.args[3] is keys

        manifests.pop()
        manager._discover_and_load_inner()
        assert gate.call_args.args[3] == {"alpha"}
