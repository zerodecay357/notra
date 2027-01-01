import threading
import types

import pytest


def _stuck(n, status, **fields):
    lid = n.db.create_lecture(course="C1", topic="T", lecture_date="2026-01-01")
    d = n.config.lecture_dir(lid)
    (d / "recording.webm").write_bytes(b"x" * 5000)
    n.db.update(lid, status=status, **fields)
    return lid


# ---- interrupted jobs ----------------------------------------------------

def test_queued_lecture_resumes_after_restart(notra):
    lid = _stuck(notra, "queued")
    notra.pipeline.recover_stuck_jobs()
    assert notra.wait(lid)["status"] == "ready"


def test_resume_does_not_transcribe_again_when_transcript_exists(notra):
    lid = _stuck(notra, "processing", transcript="already done")
    notra.pipeline.recover_stuck_jobs()
    assert notra.wait(lid)["status"] == "ready"
    assert notra.calls["transcribe"] == 0


def test_resume_runs_oldest_first(notra, monkeypatch):
    a, b = _stuck(notra, "processing"), _stuck(notra, "processing")
    order = []
    monkeypatch.setattr(notra.pipeline, "submit", lambda lid, *_: order.append(lid))
    notra.pipeline.recover_stuck_jobs()
    assert order == [a, b]


def test_retry_works_when_transcription_failed(notra, monkeypatch):
    real = notra.transcribe.transcribe
    monkeypatch.setattr(notra.transcribe, "transcribe",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    lid = notra.upload()
    assert notra.wait(lid)["status"] == "error"
    monkeypatch.setattr(notra.transcribe, "transcribe", real)
    assert notra.client.post(f"/api/lectures/{lid}/regenerate", json={}).status_code == 200
    assert notra.wait(lid, "ready")["has_pdf"]


# ---- regenerate ----------------------------------------------------------

def test_failed_regenerate_keeps_the_old_notes(notra, monkeypatch):
    lid = notra.upload()
    notra.wait(lid, "ready")
    monkeypatch.setattr(notra.latex, "compile_pdf", lambda w, tex_name="notes.tex": (
        (w / tex_name.replace(".tex", ".pdf")).unlink(missing_ok=True), (False, "bad"))[1])
    monkeypatch.setattr(notra.notes, "repair", lambda *a: ("still bad", {}))
    notra.client.post(f"/api/lectures/{lid}/regenerate", json={})
    lec = notra.wait(lid, "error")
    assert lec["has_pdf"]
    assert notra.client.get(f"/api/lectures/{lid}/pdf").status_code == 200


def test_double_click_regenerate_pays_once(notra, monkeypatch):
    lid = notra.upload()
    notra.wait(lid, "ready")
    monkeypatch.setattr(notra.pipeline, "submit_regenerate", lambda *_: None)
    first = notra.client.post(f"/api/lectures/{lid}/regenerate", json={})
    second = notra.client.post(f"/api/lectures/{lid}/regenerate", json={})
    assert (first.status_code, second.status_code) == (200, 409)


# ---- delete --------------------------------------------------------------

def test_delete_while_transcribing_does_not_call_the_ai(notra, monkeypatch):
    started, go = threading.Event(), threading.Event()
    real = notra.transcribe.transcribe

    def slow(*a, **k):
        started.set()
        go.wait(5)
        return real(*a, **k)

    monkeypatch.setattr(notra.transcribe, "transcribe", slow)
    lid = notra.upload()
    assert started.wait(5)
    assert notra.client.delete(f"/api/lectures/{lid}").status_code == 200
    go.set()
    notra.pipeline._transcribe_executor.submit(lambda: None).result(5)
    assert notra.calls["generate"] == 0
    assert not (notra.config.LECTURES_DIR / lid).exists()


def test_delete_removes_the_filed_pdf_copy(notra):
    lid = notra.upload()
    notra.wait(lid, "ready")
    assert list(notra.config.COURSES_DIR.glob("*/lectures/*.pdf"))
    notra.client.delete(f"/api/lectures/{lid}")
    assert not list(notra.config.COURSES_DIR.glob("*/lectures/*"))


# ---- storage -------------------------------------------------------------

def test_temporary_wav_is_removed(notra):
    lid = notra.upload()
    notra.wait(lid, "ready")
    assert not (notra.config.LECTURES_DIR / lid / "audio.wav").exists()
    assert notra.client.get(f"/api/lectures/{lid}/audio").status_code == 200


def test_api_key_file_is_private(notra):
    notra.client.post("/api/settings", json={"ANTHROPIC_API_KEY": "sk-secret"})
    assert notra.config.ENV_PATH.stat().st_mode & 0o077 == 0


# ---- courses -------------------------------------------------------------

@pytest.mark.parametrize("a,b", [("C", "C++"), ("गणित", "物理")])
def test_similar_course_names_stay_separate(notra, a, b):
    notra.courses.ensure(a)
    notra.courses.ensure(b)
    assert {c["name"] for c in notra.courses.list_courses()} == {a, b}


def test_course_case_does_not_split_a_course(notra):
    notra.upload(course="Maths")
    lid = notra.upload(course="maths")
    assert notra.db.get(lid)["course"] == "Maths"


# ---- other websites talking to the local server --------------------------

def test_other_websites_cannot_change_things(notra):
    evil = {"origin": "https://evil.example"}
    r = notra.client.post("/api/settings", json={"NOTES_STYLE": "concise"}, headers=evil)
    assert r.status_code == 403
    ok = {"origin": "http://127.0.0.1:8000"}
    assert notra.client.post("/api/settings", json={}, headers=ok).status_code == 200


def test_rebound_hostname_is_refused(notra):
    assert notra.client.get("/api/lectures", headers={"host": "evil.example"}).status_code == 403


def test_uploaded_html_is_never_served_as_a_page(notra):
    lid = notra.upload(name="x.html", data=b"<script>1</script>" * 50)
    r = notra.client.get(f"/api/lectures/{lid}/audio")
    assert "html" not in r.headers["content-type"]


# ---- crash-safe recordings -----------------------------------------------

def test_recording_draft_survives_and_can_be_recovered(notra):
    c = notra.client
    did = c.post("/api/drafts", json={"ext": "webm"}).json()["id"]
    assert c.put(f"/api/drafts/{did}?offset=0", content=b"abc").status_code == 200
    assert c.put(f"/api/drafts/{did}?offset=3", content=b"def").status_code == 200
    assert c.put(f"/api/drafts/{did}?offset=3", content=b"def").status_code == 200  # retried
    assert c.put(f"/api/drafts/{did}?offset=99", content=b"z").status_code == 409
    assert [d["id"] for d in c.get("/api/drafts").json()] == [did]
    assert c.get(f"/api/drafts/{did}").content == b"abcdef"
    assert c.delete(f"/api/drafts/{did}").status_code == 200
    assert c.get("/api/drafts").json() == []
    assert c.get("/api/drafts/..%2f.env").status_code in (404, 405)


# ---- AI output -----------------------------------------------------------

def _fake_claude(monkeypatch, stop_reason):
    from app.providers import claude

    class Stream:
        text_stream = ["\\section{A} half a sen"]
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def get_final_message(self):
            return types.SimpleNamespace(stop_reason=stop_reason, usage=None)

    client = types.SimpleNamespace(messages=types.SimpleNamespace(stream=lambda **k: Stream()))
    monkeypatch.setattr(claude, "_client", lambda: client)
    return claude


def test_cut_off_claude_notes_are_reported(notra, monkeypatch):
    claude = _fake_claude(monkeypatch, "max_tokens")
    with pytest.raises(RuntimeError, match="cut off"):
        claude.stream("s", "u", "claude-opus-5", None)


def test_complete_claude_notes_pass(notra, monkeypatch):
    claude = _fake_claude(monkeypatch, "end_turn")
    assert claude.stream("s", "u", "claude-opus-5", None)[0].startswith("\\section")


@pytest.mark.parametrize("model,cost", [
    ("claude-opus-5", 30), ("claude-sonnet-5", 12), ("claude-haiku-4-5", 6)])
def test_costs_use_current_prices(notra, model, cost):
    from app import costs
    got = costs.estimate(model, {"input_tokens": 10**6, "output_tokens": 10**6})["cost_usd"]
    assert got == cost


def test_wav_is_read_without_pyav(notra, tmp_path):
    import wave
    with wave.open(str(tmp_path / "a.wav"), "wb") as w:
        w.setnchannels(1), w.setsampwidth(2), w.setframerate(16000)
        w.writeframes(b"\x00\x40" * 16000)
    audio = notra.transcribe._load_wav(tmp_path / "a.wav")
    assert audio.dtype == "float32" and len(audio) == 16000 and audio[0] == 0.5
