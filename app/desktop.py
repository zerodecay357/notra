"""Native desktop entrypoint — runs Notra as a windowed app instead of a
browser tab.

This starts the same FastAPI app (app.main:app) via uvicorn in a background
thread, then opens a Qt WebEngine window pointed at it. Closing the window
shuts the server down cleanly, including any in-flight ffmpeg/tectonic
subprocess the pipeline may have started.

This is the entrypoint PyInstaller packages (see notra.spec), not run.sh —
run.sh (plain browser tab) still works unchanged for development.
"""

from __future__ import annotations

import os
import socket
import sys
import threading
import time
from pathlib import Path

import uvicorn

from . import config, pipeline

APP_TITLE = "Notra"
WINDOW_SIZE = (1280, 860)


def _free_port(preferred: int = 8000) -> int:
    """Preferred port if free, otherwise let the OS pick one."""
    for port in (preferred, 0):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            try:
                probe.bind(("127.0.0.1", port))
            except OSError:
                continue
            return probe.getsockname()[1]
    raise RuntimeError("could not find a free port")


class _ServerThread(threading.Thread):
    """Runs uvicorn in the background and can be told to stop cleanly."""

    def __init__(self, port: int) -> None:
        super().__init__(daemon=True)
        # Pass the app object directly rather than the "app.main:app" import
        # string uvicorn would otherwise resolve at startup — that string
        # form fails inside a PyInstaller-frozen build.
        from .main import app as asgi_app

        config_ = uvicorn.Config(asgi_app, host="127.0.0.1", port=port, log_level="warning")
        self.server = uvicorn.Server(config_)

    def run(self) -> None:
        self.server.run()

    def stop(self) -> None:
        self.server.should_exit = True


def main() -> int:
    # Imported lazily: only needed for the desktop build, not run.sh/tests.
    from PySide6.QtCore import QStandardPaths, QTimer, QUrl
    from PySide6.QtGui import QCloseEvent, QDesktopServices
    from PySide6.QtWebEngineCore import (
        QWebEnginePage,
        QWebEnginePermission,
        QWebEngineSettings,
    )
    from PySide6.QtWebEngineWidgets import QWebEngineView
    from PySide6.QtWidgets import QApplication, QFileDialog, QMainWindow, QMessageBox

    port = _free_port()
    server = _ServerThread(port)
    server.start()
    deadline = time.monotonic() + 15
    while not server.server.started and server.is_alive() and time.monotonic() < deadline:
        time.sleep(0.02)  # loading the page before this shows a connection error

    app = QApplication(sys.argv)
    app.setApplicationName(APP_TITLE)

    class Window(QMainWindow):
        """Asks before closing would interrupt something. Qt does not run the
        page's own "leave this page?" check when a window is closed."""

        _closing = False
        _asking = False

        def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802 (Qt override)
            if self._closing:
                event.accept()
                return
            event.ignore()
            if self._asking:
                return
            self._asking = True
            answered = []

            def decide(unsaved) -> None:
                if answered:
                    return
                answered.append(True)
                if self._confirm(unsaved):
                    self._closing = True
                    self.close()
                self._asking = False

            view.page().runJavaScript("window.notraUnsaved ? notraUnsaved() : ''", decide)
            QTimer.singleShot(2000, lambda: decide(""))  # page not responding

        def _confirm(self, unsaved: str) -> bool:
            if unsaved == "recording":
                text = "A recording is in progress. Closing will stop it."
                note = "What you have so far is saved and can be used next time."
            elif unsaved == "pending":
                text = "Your recording has not been turned into notes yet."
                note = "If you recorded it here, it is saved for next time."
            elif pipeline.busy():
                text = "Notes are still being made."
                note = "If you close now, Notra will continue the next time you open it."
            else:
                return True
            box = QMessageBox(QMessageBox.Icon.Question, APP_TITLE, text, parent=self)
            box.setInformativeText(note)
            leave = box.addButton("Close anyway", QMessageBox.ButtonRole.DestructiveRole)
            stay = box.addButton("Keep open", QMessageBox.ButtonRole.RejectRole)
            box.setDefaultButton(stay)
            box.exec()
            return box.clickedButton() is leave

    window = Window()
    window.setWindowTitle(APP_TITLE)
    window.resize(*WINDOW_SIZE)

    class Page(QWebEnginePage):
        """Keeps the app itself in this window, but hands anything pointing
        elsewhere (the bug tracker, the API-key consoles) to the user's real
        browser — an embedded view has no tabs, back button or password
        manager, so it is the wrong place to land on an external site."""

        def acceptNavigationRequest(self, url, nav_type, is_main_frame):  # noqa: N802
            if url.host() not in ("127.0.0.1", "localhost"):
                QDesktopServices.openUrl(url)
                return False
            return super().acceptNavigationRequest(url, nav_type, is_main_frame)

        def createWindow(self, _window_type):  # noqa: N802
            # target="_blank" asks for a new window; route it externally too.
            popup = QWebEnginePage(self)
            popup.urlChanged.connect(
                lambda url: (QDesktopServices.openUrl(url), popup.deleteLater())
            )
            return popup

    # Capturing audio needs an explicit answer here. A browser would show its
    # own "Allow microphone?" prompt; an embedded view has none, so an
    # unanswered request simply hangs and the record button looks dead.
    # Notra exists to record, and the page is our own local UI, so the
    # capture permissions are granted outright.
    _ALLOWED = {
        QWebEnginePermission.PermissionType.MediaAudioCapture,
        QWebEnginePermission.PermissionType.MediaAudioVideoCapture,
        QWebEnginePermission.PermissionType.DesktopAudioVideoCapture,
        QWebEnginePermission.PermissionType.DesktopVideoCapture,
    }

    def on_permission(permission) -> None:
        if permission.permissionType() in _ALLOWED:
            permission.grant()
        else:
            permission.deny()

    view = QWebEngineView()
    view.setPage(Page(view))
    view.page().permissionRequested.connect(on_permission)

    # The notes tab is an <iframe> pointing at /api/lectures/<id>/pdf, and
    # Chromium's built-in PDF viewer is a plugin. PdfViewerEnabled is on by
    # default but is inert while PluginsEnabled — off by default — stays off,
    # so the iframe renders a dead "Open" placeholder instead of the notes.
    # A browser tab has plugins on already, which is why run.sh never showed
    # this and only the packaged app looked broken.
    settings = view.settings()
    settings.setAttribute(QWebEngineSettings.WebAttribute.PluginsEnabled, True)
    settings.setAttribute(QWebEngineSettings.WebAttribute.PdfViewerEnabled, True)

    # "Download PDF" (and the viewer's own save button) send a download
    # request, which Qt drops on the floor unless the embedder accepts it —
    # the button did nothing at all. Ask where to put the file, the way a
    # browser would, so the save is visible rather than silent.
    def on_download(download) -> None:
        downloads = QStandardPaths.writableLocation(
            QStandardPaths.StandardLocation.DownloadLocation
        )
        target, _ = QFileDialog.getSaveFileName(
            window, "Save PDF", f"{downloads}/{download.downloadFileName()}"
        )
        if not target:
            download.cancel()
            return
        path = Path(target)
        download.setDownloadDirectory(str(path.parent))
        download.setDownloadFileName(path.name)
        download.accept()

    view.page().profile().downloadRequested.connect(on_download)
    # "System audio" goes through getDisplayMedia, which asks the embedder
    # which screen or window to share. Pick the primary screen so the call
    # resolves instead of hanging the way the mic did.
    view.page().desktopMediaRequested.connect(
        lambda request: request.selectScreen(request.screensModel().index(0, 0))
    )
    view.load(QUrl(f"http://127.0.0.1:{port}"))
    window.setCentralWidget(view)
    window.show()

    code = app.exec()
    server.stop()
    server.join(timeout=5)
    # A normal exit would wait, windowless, for the whole transcription queue.
    # Every stage is safe to interrupt and resumes on the next start.
    sys.stdout and sys.stdout.flush()
    os._exit(code)


if __name__ == "__main__":
    sys.exit(main())
