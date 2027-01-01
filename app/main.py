"""Notra — FastAPI app. Serves the UI and the lecture API."""

from __future__ import annotations

import mimetypes
import re
import shutil
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, Form, HTTPException, Request, UploadFile, File
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles

from . import config, courses, db, latex, media, notes, pipeline

app = FastAPI(title="Notra", docs_url=None, redoc_url=None)

db.init()
courses.migrate_existing()
pipeline.recover_stuck_jobs()

_LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}


@app.middleware("http")
async def local_only(request: Request, call_next):
    """Notra has no login because only this computer can reach it. Any website
    open in the browser can too, though, so refuse requests that come from
    another site or arrive under another site's hostname."""
    origin = request.headers.get("origin")
    if request.url.hostname not in _LOCAL_HOSTS or (
        origin and urlsplit(origin).netloc != request.headers.get("host")
    ):
        return JSONResponse(status_code=403, content={"detail": "Blocked: not a local request."})
    return await call_next(request)


app.mount("/static", StaticFiles(directory=config.STATIC_DIR), name="static")


# ---------------------------------------------------------------- UI --------

@app.get("/", response_class=HTMLResponse)
def index() -> HTMLResponse:
    return HTMLResponse((config.STATIC_DIR / "index.html").read_text(encoding="utf-8"))


# ------------------------------------------------------------ health --------

@app.get("/api/health")
def health() -> dict:
    settings = config.load_settings()
    return {
        "ffmpeg": media.ffmpeg_available(),
        "latex_engine": latex.engine_name(),  # 'tectonic' | 'pdflatex' | ''
        "pdflatex": latex.pdflatex_available(),  # legacy: any engine present
        "api_key": notes.credentials_available(),
        "whisper_model": settings.get("WHISPER_MODEL"),
        "claude_model": notes.active_model(),  # active provider's model
    }


# ---------------------------------------------------------- settings --------

@app.get("/api/settings")
def get_settings() -> dict:
    settings = config.load_settings()
    out = dict(settings)
    for key_name, flag in (("ANTHROPIC_API_KEY", "anthropic_key_set"),
                           ("GEMINI_API_KEY", "gemini_key_set")):
        key = settings.get(key_name, "")
        out[key_name] = f"…{key[-4:]}" if key else ""
        out[flag] = bool(key)
    # Legacy field: does the *active* provider have credentials?
    out["api_key_set"] = out["gemini_key_set"] if settings.get("AI_PROVIDER") == "gemini" \
        else out["anthropic_key_set"]
    out["data_dir"] = str(config.DATA_DIR)  # read-only: where everything is stored
    return out


@app.post("/api/open-data-folder")
def open_data_folder() -> dict:
    """Open the data directory in the OS file manager."""
    import subprocess
    try:
        subprocess.Popen(
            ["xdg-open", str(config.DATA_DIR)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except OSError as exc:
        raise HTTPException(500, f"Could not open the folder: {exc}")
    return {"ok": True}


@app.post("/api/settings")
async def post_settings(payload: dict) -> dict:
    updates = {k: v for k, v in payload.items() if k in config.DEFAULTS}
    # An empty key field means "leave it alone", not "erase it".
    for secret in config.SECRET_KEYS:
        if not str(updates.get(secret, "")).strip():
            updates.pop(secret, None)
    config.save_settings(updates)
    return get_settings()


# ----------------------------------------------------------- courses --------

@app.get("/api/courses")
def list_courses() -> list[dict]:
    return courses.list_courses()


@app.post("/api/courses")
async def create_course(payload: dict) -> list[dict]:
    name = str(payload.get("name", "")).strip()
    if not name:
        raise HTTPException(400, "Course name is required.")
    courses.ensure(name)
    return courses.list_courses()


# ---------------------------------------------------------- lectures --------

@app.get("/api/lectures")
def list_lectures() -> list[dict]:
    return db.list_lectures()


@app.post("/api/lectures")
async def create_lecture(
    audio: UploadFile = File(...),
    course: str = Form(""),
    topic: str = Form(""),
    lecture_date: str = Form(""),
    instructor: str = Form(""),
    extra_notes: str = Form(""),
) -> dict:
    course = courses.canonical(course)
    courses.ensure(course)
    lecture_id = db.create_lecture(
        course=course.strip(),
        topic=topic.strip(),
        lecture_date=lecture_date.strip(),
        instructor=instructor.strip(),
        extra_notes=extra_notes.strip(),
    )

    workdir = config.lecture_dir(lecture_id)
    suffix = Path(audio.filename or "").suffix.lower()
    if not re.fullmatch(r"\.[a-z0-9]{1,8}", suffix):
        suffix = ".webm"
    raw_path = workdir / f"recording{suffix}"

    with raw_path.open("wb") as fh:
        while chunk := await audio.read(1 << 20):
            fh.write(chunk)
    await audio.close()

    if raw_path.stat().st_size == 0:
        db.delete(lecture_id)
        shutil.rmtree(workdir, ignore_errors=True)
        raise HTTPException(400, "The uploaded recording was empty.")

    pipeline.submit(lecture_id, raw_path)
    return {"id": lecture_id}


def _require(lecture_id: str) -> dict:
    lecture = db.get(lecture_id)
    if lecture is None:
        raise HTTPException(404, "Lecture not found.")
    return lecture


@app.get("/api/lectures/{lecture_id}")
def get_lecture(lecture_id: str) -> dict:
    lecture = _require(lecture_id)
    # The segment list can be thousands of entries and the UI never reads it;
    # the transcript endpoint serves the formatted text instead.
    lecture.pop("segments", None)
    return lecture


@app.post("/api/lectures/{lecture_id}")
async def update_lecture(lecture_id: str, payload: dict) -> dict:
    _require(lecture_id)
    allowed = {"course", "topic", "lecture_date", "instructor", "extra_notes"}
    updates = {k: str(v).strip() for k, v in payload.items() if k in allowed}
    if updates:
        db.update(lecture_id, **updates)
    return _require(lecture_id)


@app.post("/api/lectures/{lecture_id}/regenerate")
async def regenerate(lecture_id: str, payload: dict | None = None) -> dict:
    lecture = _require(lecture_id)
    if lecture["status"] in ("processing", "queued"):
        raise HTTPException(409, "This lecture is still being processed.")
    if payload:
        allowed = {"course", "topic", "lecture_date", "instructor", "extra_notes"}
        updates = {k: str(v).strip() for k, v in payload.items() if k in allowed}
        if updates:
            db.update(lecture_id, **updates)
    db.update(lecture_id, status="queued", stage="queued", progress=0.0, error="")
    pipeline.resume(lecture_id)  # transcribes first if that is what failed
    return {"ok": True}


@app.delete("/api/lectures/{lecture_id}")
def delete_lecture(lecture_id: str) -> dict:
    _require(lecture_id)
    db.delete(lecture_id)
    shutil.rmtree(config.LECTURES_DIR / lecture_id, ignore_errors=True)
    courses.unfile_lecture(lecture_id)
    return {"ok": True}


# ------------------------------------------------------------ drafts --------
# A recording is written here every few seconds while it is being made, so a
# crash or a closed window loses seconds, not the whole lecture.

def _draft(draft_id: str) -> Path:
    if re.fullmatch(r"[0-9a-f]{12}", draft_id):
        for path in config.DRAFTS_DIR.glob(f"{draft_id}.*"):
            return path
    raise HTTPException(404, "Recording not found.")


@app.get("/api/drafts")
def list_drafts() -> list[dict]:
    out = []
    for path in config.DRAFTS_DIR.iterdir():
        info = path.stat()
        if info.st_size:
            out.append({"id": path.stem, "ext": path.suffix[1:], "size": info.st_size,
                        "updated_at": info.st_mtime, "idle_sec": time.time() - info.st_mtime})
    return sorted(out, key=lambda d: d["updated_at"])


@app.post("/api/drafts")
async def create_draft(payload: dict) -> dict:
    ext = payload.get("ext")
    draft_id = uuid.uuid4().hex[:12]
    (config.DRAFTS_DIR / f"{draft_id}.{ext if ext in ('webm', 'ogg', 'm4a') else 'webm'}").touch()
    return {"id": draft_id}


@app.put("/api/drafts/{draft_id}")
async def append_draft(draft_id: str, offset: int, request: Request) -> dict:
    path = _draft(draft_id)
    data = await request.body()
    # Writing at an explicit offset makes a retried chunk harmless.
    if not 0 <= offset <= path.stat().st_size:
        raise HTTPException(409, "Recording chunk out of order.")
    with path.open("r+b") as fh:
        fh.seek(offset)
        fh.write(data)
    return {"size": offset + len(data)}


@app.get("/api/drafts/{draft_id}")
def get_draft(draft_id: str):
    return FileResponse(_draft(draft_id), media_type="application/octet-stream")


@app.delete("/api/drafts/{draft_id}")
def delete_draft(draft_id: str) -> dict:
    _draft(draft_id).unlink(missing_ok=True)
    return {"ok": True}


# ------------------------------------------------------------- files --------

def _slug(lecture: dict) -> str:
    parts = [lecture.get("course") or "", lecture.get("topic") or "notes"]
    raw = "-".join(p for p in parts if p)
    safe = "".join(c if c.isalnum() or c in " -_" else "" for c in raw).strip()
    return (safe.replace(" ", "_") or "lecture_notes")[:80]


@app.get("/api/lectures/{lecture_id}/pdf")
def get_pdf(lecture_id: str, download: int = 0):
    lecture = _require(lecture_id)
    path = config.LECTURES_DIR / lecture_id / "notes.pdf"
    if not path.exists():
        raise HTTPException(404, "No PDF has been generated for this lecture yet.")
    return FileResponse(
        path,
        media_type="application/pdf",
        filename=f"{_slug(lecture)}.pdf" if download else None,
    )


@app.get("/api/lectures/{lecture_id}/tex")
def get_tex(lecture_id: str):
    lecture = _require(lecture_id)
    path = config.LECTURES_DIR / lecture_id / "notes.tex"
    if not path.exists():
        raise HTTPException(404, "No LaTeX source for this lecture yet.")
    return FileResponse(path, media_type="text/plain", filename=f"{_slug(lecture)}.tex")


@app.get("/api/lectures/{lecture_id}/transcript")
def get_transcript(lecture_id: str):
    lecture = _require(lecture_id)
    path = config.LECTURES_DIR / lecture_id / "transcript.txt"
    if path.exists():
        return PlainTextResponse(path.read_text(encoding="utf-8"))
    return PlainTextResponse(lecture.get("transcript") or "")


@app.get("/api/lectures/{lecture_id}/audio")
def get_audio(lecture_id: str):
    _require(lecture_id)
    folder = config.LECTURES_DIR / lecture_id
    for candidate in sorted(folder.glob("recording.*")):
        kind = mimetypes.guess_type(candidate.name)[0] or ""
        if not kind.startswith(("audio/", "video/")):
            kind = "application/octet-stream"  # never let an upload run as a page
        return FileResponse(candidate, media_type=kind)
    wav = folder / "audio.wav"
    if wav.exists():
        return FileResponse(wav, media_type="audio/wav")
    raise HTTPException(404, "No audio stored for this lecture.")


@app.exception_handler(RuntimeError)
async def runtime_error_handler(_request, exc: RuntimeError):
    return JSONResponse(status_code=500, content={"detail": str(exc)})
