"""Every test runs against a throwaway data directory, never the user's own."""
import importlib
import os
import sys
import tempfile
import time
from pathlib import Path

import pytest

os.environ["NOTRA_DATA_DIR"] = tempfile.mkdtemp(prefix="notra-test-")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


@pytest.fixture
def notra(tmp_path, monkeypatch):
    """A fresh copy of the app on an empty data dir, with the slow/paid stages faked."""
    monkeypatch.setenv("NOTRA_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    for name in [m for m in sys.modules if m == "app" or m.startswith("app.")]:
        del sys.modules[name]
    main = importlib.import_module("app.main")
    from app import media, notes, pipeline, transcribe

    class N:
        pass

    n = N()
    n.main, n.pipeline, n.notes, n.transcribe = main, pipeline, notes, transcribe
    n.db, n.config, n.courses, n.latex = main.db, main.config, main.courses, main.latex
    n.calls = {"transcribe": 0, "generate": 0}

    def fake_wav(src, dest):
        dest.write_bytes(b"\0" * (44 + 32000 * 5))
        return dest

    def fake_transcribe(wav, duration, on_progress=None):
        n.calls["transcribe"] += 1
        return {"text": "hello", "language": "en",
                "segments": [{"start": 0, "end": 1, "text": "hello"}]}

    def fake_generate(meta, transcript, on_progress=None):
        n.calls["generate"] += 1
        return "\\section*{Overview} hi", "sum", {"input_tokens": 1, "output_tokens": 1}

    def fake_compile(workdir, tex_name="notes.tex"):
        (workdir / tex_name.replace(".tex", ".pdf")).write_bytes(b"%PDF new")
        return True, ""

    monkeypatch.setattr(media, "to_wav", fake_wav)
    monkeypatch.setattr(transcribe, "transcribe", fake_transcribe)
    monkeypatch.setattr(notes, "generate", fake_generate)
    monkeypatch.setattr(main.latex, "compile_pdf", fake_compile)

    from fastapi.testclient import TestClient
    n.client = TestClient(main.app, base_url="http://127.0.0.1:8000")

    def upload(name="rec.webm", data=b"x" * 5000, **form):
        r = n.client.post("/api/lectures", files={"audio": (name, data)},
                          data={"course": "C1", "topic": "T", "lecture_date": "2026-01-01", **form})
        assert r.status_code == 200, r.text
        return r.json()["id"]

    def wait(lid, *statuses, timeout=8):
        end = time.time() + timeout
        while time.time() < end:
            lec = n.db.get(lid)
            if lec and lec["status"] in (statuses or ("ready", "error")):
                return lec
            time.sleep(0.02)
        raise AssertionError(f"timed out: {n.db.get(lid)}")

    n.upload, n.wait = upload, wait
    yield n
    for ex in (pipeline._transcribe_executor, pipeline._notes_executor):
        ex.shutdown(wait=True, cancel_futures=True)
