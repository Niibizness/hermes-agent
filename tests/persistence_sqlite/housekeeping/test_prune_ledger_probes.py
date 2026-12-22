"""Pruning a whole idle conversation probes each distinct segment once."""

import json

from persistence.conversation.sessions import NewSession
from persistence.sqlite.conversation._store.local import POLICY_PREFIX
from persistence.sqlite.conversation._store.retirement import retire_prunable


def test_prune_checks_each_segment_once_even_when_owner_and_tip_repeat(backend, scope_a, tmp_path):
    store = backend.open(scope_a)
    ids = ["root", "middle", "tip"]
    for sid in ids:
        store.sessions.create(NewSession(sid, "cli"))
    receipt = {"session_id": ids[0], "lineage": ids, "entry": {"session_id": ids[-1]}}
    statements = []

    def sweep(conn):
        conn.execute("INSERT INTO state_meta(key, value) VALUES (?, ?)",
                     (POLICY_PREFIX + ids[0], json.dumps(receipt)))
        conn.set_trace_callback(statements.append)
        try:
            return retire_prunable(conn, ids, media_root=str(tmp_path))
        finally:
            conn.set_trace_callback(None)

    assert store.holder()._execute_write(sweep) == ids
    probes = [sql for sql in statements if "FROM session_admissions" in sql and "FROM worker_executions" in sql]
    assert len(probes) == len(ids)
