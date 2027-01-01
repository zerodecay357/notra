import shutil
import subprocess

import pytest

from app import binaries, latex

needs_engine = pytest.mark.skipif(latex.engine() is None or not shutil.which("pdftotext"),
                                  reason="needs a LaTeX engine and pdftotext")


def compile_text(tmp_path, body, **meta):
    (tmp_path / "notes.tex").write_text(latex.build_document(meta, body), encoding="utf-8")
    ok, log = latex.compile_pdf(tmp_path)
    assert ok, log
    return subprocess.run(["pdftotext", str(tmp_path / "notes.pdf"), "-"],
                          capture_output=True, text=True).stdout


@needs_engine
def test_symbols_inside_math_compile(tmp_path):
    compile_text(tmp_path, "$α ≤ β$ and \\[ x² → ∞ \\] and prose ≤ α")


@needs_engine
def test_accented_names_survive(tmp_path):
    out = compile_text(tmp_path, "Paul Erdős, Łukasz, Čech, Strauß, Poincaré, §3")
    for word in ("ukasz", "Strauß", "Poincaré", "§3"):
        assert word in out
    assert "Erds" not in out and "ech" in out


@needs_engine
def test_symbols_in_the_title_compile(tmp_path):
    out = compile_text(tmp_path, "x", course="C & D", topic="α-decay – Schrödinger’s ≤")
    assert "decay" in out and "Schrödinger" in out


def test_undecodable_engine_output_does_not_crash(tmp_path, monkeypatch):
    fake = tmp_path / "tectonic"
    fake.write_bytes(b"#!/bin/sh\nprintf 'error: bad \\351\\n' >&2\nexit 1\n")
    fake.chmod(0o755)
    monkeypatch.setattr(binaries, "find", lambda n: str(fake) if n == "tectonic" else None)
    (tmp_path / "notes.tex").write_text("x")
    ok, log = latex.compile_pdf(tmp_path)
    assert not ok and "bad" in log
