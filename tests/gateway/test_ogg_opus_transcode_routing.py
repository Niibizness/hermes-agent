"""``transcode_to_ogg_opus`` in-place repair never destroys the source on failure."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace


def test_failed_in_place_repair_keeps_the_source(monkeypatch, tmp_path):
    from gateway.platforms.base import transcode_to_ogg_opus

    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/ffmpeg")
    monkeypatch.setattr("gateway.platforms.base.subprocess.run",
                        lambda argv, **kw: SimpleNamespace(returncode=1, stderr=b"boom"))
    bad = tmp_path / "bad.ogg"
    bad.write_bytes(b"ID3")
    assert transcode_to_ogg_opus(str(bad), output_path=str(bad)) is None
    assert bad.read_bytes() == b"ID3" and not (tmp_path / "bad.ogg.tmp.ogg").exists()


def test_occupied_derived_output_is_neither_overwritten_nor_unlinked(monkeypatch, tmp_path):
    from gateway.platforms.base import transcode_to_ogg_opus

    source = tmp_path / "notes.mp3"
    source.write_bytes(b"ID3source")
    existing = tmp_path / "notes.ogg"
    existing.write_bytes(b"user audio")
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/ffmpeg")

    def fail(argv, **kw):
        return SimpleNamespace(returncode=1, stderr=b"boom")

    monkeypatch.setattr("gateway.platforms.base.subprocess.run", fail)
    assert transcode_to_ogg_opus(str(source), output_path=str(existing)) is None
    assert existing.read_bytes() == b"user audio"

    def succeed(argv, **kw):
        Path(argv[-1]).write_bytes(b"encoded")
        return SimpleNamespace(returncode=0, stderr=b"")

    monkeypatch.setattr("gateway.platforms.base.subprocess.run", succeed)
    written = transcode_to_ogg_opus(str(source), output_path=str(existing))
    assert written is not None and written != str(existing)
    assert Path(written).read_bytes() == b"encoded"
    assert existing.read_bytes() == b"user audio"
