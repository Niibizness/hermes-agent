"""Short recordings, producer cancellation and per-request Whisper settings."""

import json
import queue
import threading
from pathlib import Path
from unittest.mock import Mock

from speech.synthesis.speaker import _StreamerPlayback
from speech.transcription import chunking, streaming, transcriber


def test_full_sentence_keeps_all_audio_while_waiting_for_eof():
    playback = object.__new__(_StreamerPlayback)
    playback.stop_event = threading.Event()
    playback._prefetch_sem = threading.Semaphore(0)
    audio = [bytes([i]) for i in range(playback._CHUNK_QUEUE_MAX)]
    chunks = queue.Queue(maxsize=len(audio))
    worker = threading.Thread(target=playback._consume_to_queue, args=(iter(audio), chunks), daemon=True)
    worker.start()
    try:
        assert playback._prefetch_sem.acquire(timeout=3)
        assert [chunks.get_nowait() for _ in audio] == audio
        assert chunks.get_nowait() is None
    finally:
        playback.stop_event.set()
        if chunks.full():
            chunks.get_nowait()
        worker.join(timeout=3)


def test_full_sentence_queue_releases_prefetch_slot_on_stop():
    playback = object.__new__(_StreamerPlayback)
    playback.stop_event = threading.Event()
    playback._prefetch_sem = threading.Semaphore(0)
    chunks = queue.Queue(maxsize=1)
    chunks.put(b"buffered")
    playback.stop_event.set()
    worker = threading.Thread(target=playback._consume_to_queue, args=(iter(()), chunks), daemon=True)
    worker.start()
    try:
        assert playback._prefetch_sem.acquire(timeout=3)
    finally:
        if not chunks.empty():
            chunks.get_nowait()
        worker.join(timeout=3)


def test_split_excludes_reencoded_participant_and_orders_indices(tmp_path, monkeypatch):
    for name in ("participant-stt.m4a", "part999.m4a", "part1000.m4a", "part002.m4a"):
        (tmp_path / name).touch()
    monkeypatch.setattr(chunking, "_run_quiet", Mock())
    paths = chunking._split("ffmpeg", "participant-stt.m4a", str(tmp_path), [1, 2])
    assert [Path(p).name for p in paths] == ["part002.m4a", "part999.m4a", "part1000.m4a"]


def test_xai_end_before_created_flushes_audio_before_done():
    session = streaming.XAIStreamingSession("k", "https://example.test", "model", None)
    session.push_audio(b"first")
    session.push_audio(b"last")
    session.end_audio()
    ws = Mock()
    ws.recv.side_effect = [json.dumps({"type": t}) for t in ("transcript.created", "transcript.done")]
    assert session._loop(ws)["success"]
    sent = [call.args[0] for call in ws.send.call_args_list]
    assert sent[:2] == [b"first", b"last"]
    assert json.loads(sent[2]) == {"type": "audio.done"}


def test_xai_missing_created_times_out_without_sending_audio(monkeypatch):
    session = streaming.XAIStreamingSession("k", "https://example.test", "model", None)
    session.push_audio(b"speech")
    session.end_audio()
    monkeypatch.setattr(streaming, "_CONNECT_TIMEOUT_S", 0)
    ws = Mock()
    result = session._loop(ws)
    assert not result["success"] and "ready" in result["error"]
    ws.send.assert_not_called()


def test_whisper_reloads_only_when_requested_settings_change(monkeypatch):
    monkeypatch.setattr(transcriber, "_local_model", None)
    monkeypatch.setattr(transcriber, "_local_model_name", None)
    load = Mock(side_effect=lambda *a, **kw: object())
    monkeypatch.setattr(transcriber, "_load_local_whisper_model", load)
    try:
        get = transcriber._get_or_load_local_model
        first = get("base", {"device": "cpu"})
        assert get("base", {"device": "cpu", "compute_type": "auto"}) is first
        second = get("base", {"device": "cuda"})
        assert second is not first
        assert get("base", {"device": "cuda", "compute_type": "float16"}) is not second
    finally:
        transcriber._unload_local_model()
