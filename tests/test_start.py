"""start.py: a second launch must reuse the running server instead of starting a twin that
writes the same workspace."""
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import start  # noqa: E402


@pytest.fixture
def fake_server():
    """A local HTTP server answering /api/status with whatever `root` the test sets."""
    state = {"root": ""}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps({"status": "idle", "root": state["root"]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    srv = HTTPServer((start.HOST, 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_address[1], state
    srv.shutdown()
    srv.server_close()


def test_finds_a_server_already_serving_this_folder(fake_server):
    port, state = fake_server
    state["root"] = str(start.ROOT)
    assert start.running_copy(port, span=0) == f"http://{start.HOST}:{port}"


def test_ignores_another_app_or_another_terzi_folder(fake_server):
    port, state = fake_server
    state["root"] = str(start.ROOT.parent / "another-copy")
    assert start.running_copy(port, span=0) is None


def test_a_non_http_service_on_a_busy_port_is_skipped(monkeypatch):
    import http.client

    def not_http(*a, **k):
        raise http.client.BadStatusLine("SSH-2.0-OpenSSH")
    monkeypatch.setattr(start, "port_free", lambda port: False)
    monkeypatch.setattr(start.urllib.request, "urlopen", not_http)
    assert start.running_copy(8000, 1) is None


@pytest.mark.parametrize("reason", ["no dependencies", "old python"])
def test_goes_on_with_the_venv_even_when_its_python_is_a_link_to_this_one(monkeypatch, tmp_path, reason):
    """macOS/Linux: .venv/bin/python is a link to the Python that created it."""
    ran = []

    def run(*a):
        ran.append(a[-1])
        raise SystemExit(0)
    monkeypatch.setattr(sys, "argv", ["start.py", "--no-browser"])
    monkeypatch.setattr(start, "ROOT", tmp_path)
    monkeypatch.setattr(start, "venv_python", lambda: Path(sys.executable))
    monkeypatch.setattr(start.os, "execv", run)
    monkeypatch.setattr(start.subprocess, "call", run)
    if reason == "old python":
        monkeypatch.setattr(sys, "version_info", (3, 9, 6))
    else:
        monkeypatch.setitem(sys.modules, "fastapi", None)
    with pytest.raises(SystemExit):
        start.main()
    assert ran and ran[0][1:] == [str(tmp_path / "start.py"), "--no-browser"]
    monkeypatch.setattr(sys, "prefix", str(tmp_path / ".venv"))  # already there: no endless loop
    (tmp_path / ".venv").mkdir()
    (tmp_path / "requirements.txt").write_text("a==1\n", encoding="utf-8")
    monkeypatch.setattr(start.subprocess, "call", lambda cmd, **k: ran.append(cmd) or 1)   # pip fails
    ran.clear()
    with pytest.raises(SystemExit) as stop:
        start.main()
    assert ("3.10" if reason == "old python" else "could not be installed") in str(stop.value)
    assert not any(str(tmp_path / "start.py") in str(c) for c in ran)


@pytest.fixture
def fresh(monkeypatch, tmp_path):
    """A folder with a requirements.txt, and a pip / venv that only note what they were asked."""
    calls, state = [], {"code": 0}
    (tmp_path / "requirements.txt").write_text("a==1\n", encoding="utf-8")
    (tmp_path / ".venv").mkdir()
    monkeypatch.setattr(start, "ROOT", tmp_path)
    monkeypatch.setattr(start.subprocess, "call", lambda cmd, **k: calls.append(cmd) or state["code"])
    return tmp_path, calls, state


def test_installs_once_and_again_only_when_the_list_changes(fresh):
    root, calls, state = fresh
    assert start.needs_install() and start.install("py") and not start.needs_install()
    assert calls[0][:4] == ["py", "-m", "pip", "install"] and str(root / "requirements.txt") in calls[0]
    (root / "requirements.txt").write_bytes(b"a==1\r\n")   # the same list with Windows line ends
    assert not start.needs_install()
    (root / "requirements.txt").write_text("a==2\n", encoding="utf-8")
    assert start.needs_install()
    state["code"] = 1   # no internet: asked again next time
    assert not start.install("py") and start.needs_install()


def test_libraries_are_not_changed_under_a_running_server(fresh, monkeypatch):
    root, calls, _ = fresh
    monkeypatch.setattr(sys, "argv", ["start.py", "--no-browser"])
    monkeypatch.setattr(sys, "prefix", str(root / ".venv"))
    monkeypatch.setattr(start, "running_copy", lambda port: "http://127.0.0.1:8000")
    monkeypatch.setattr(start, "preflight_ffmpeg", lambda: None)
    start.main()
    assert calls == []


def test_every_version_is_exact():
    root = Path(start.__file__).parent
    rows = [r for r in (root / "requirements.txt").read_text(encoding="utf-8").splitlines() if r and r[0] != "#"]
    assert rows and all("==" in r.split(";")[0] for r in rows)
    locked = {r.split("==")[0] for r in rows}
    asked = [r for r in (root / "requirements.in").read_text(encoding="utf-8").splitlines() if r.strip() and r[0] != "#"]
    assert {r.split(";")[0].split(">=")[0].strip().lower() for r in asked} <= locked


def test_a_port_is_free_again_after_its_server_closes(monkeypatch):
    import socket
    monkeypatch.setattr(start, "POSIX", True)
    with socket.socket() as s:
        s.bind((start.HOST, 0))
        s.listen()
        port = s.getsockname()[1]
        assert not start.port_free(port)
    assert start.port_free(port)


def test_ffmpeg_full_is_found_although_homebrew_does_not_link_it(tmp_path, monkeypatch):
    monkeypatch.setattr(start.sys, "platform", "darwin")
    monkeypatch.setattr(start, "FFMPEG_FULL", (tmp_path / "none", tmp_path))
    for name in ("ffmpeg", "ffprobe"):
        (tmp_path / name).write_bytes(b"")
    monkeypatch.setenv("PATH", "")
    monkeypatch.setattr(start.shutil, "which",
                        lambda n: n if str(tmp_path) in start.os.environ["PATH"] else None)
    monkeypatch.setattr(start, "has_libass", lambda c: True)
    start.preflight_ffmpeg()
    assert start.os.environ["PATH"].startswith(str(tmp_path))
