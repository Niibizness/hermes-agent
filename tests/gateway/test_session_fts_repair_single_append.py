"""FTS-repair retry must append the recovered message exactly once (GHSA bug hunt: duplicate row)."""

from types import SimpleNamespace

from tests.fixtures.storage_read import conversation
from tests.fixtures.storage_seed import seed_session
from tests.gateway.fixtures.storage_handles import storage_handle
from tests.gateway.test_session import _bare_store


def test_fts_repair_retry_appends_the_message_once(tmp_path):
    db = storage_handle(tmp_path)
    seed_session(db, "sess", "telegram")
    store = _bare_store(db, entries={"route": SimpleNamespace(session_id="sess")}, fts_at=None)
    real_append = store._append_transcript_message
    attempts = []
    rebuilds = []

    def flaky(session_id, message):
        attempts.append(dict(message))
        if len(attempts) == 1:
            raise RuntimeError('fts5: corrupt structure record for table "messages_fts"')
        real_append(session_id, message)

    store._append_transcript_message = flaky
    store._rebuild_fts_once = lambda: rebuilds.append(1) or True
    try:
        store.append_to_transcript("sess", {"role": "user", "content": "hello"})

        assert rebuilds == [1]
        assert attempts == [{"role": "user", "content": "hello"}] * 2  # failed once, retried once
        assert [m["content"] for m in conversation(db, "sess")] == ["hello"]
    finally:
        db.close()
