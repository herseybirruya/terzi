#!/usr/bin/env python3
"""Terzi launcher (macOS / Windows / Linux).

    python start.py              # http://127.0.0.1:8000 (or the next free port up to 8010)
    python start.py --port 8080  # preferred port (still falls back to the next free one)
    python start.py --no-browser # don't open the browser

Finds a free port, starts ui_server.py with Uvicorn and opens the browser once the server
answers. If the dependencies are missing from the current interpreter but the project's
.venv has them, it re-launches itself with the .venv Python.
"""
import argparse
import http.client
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parent
HOST = "127.0.0.1"
DEFAULT_PORT, PORT_SPAN = 8000, 10  # tries 8000..8010


POSIX = os.name == "posix"
# Homebrew does not link ffmpeg-full into PATH (Apple Silicon, Intel)
FFMPEG_FULL = (Path("/opt/homebrew/opt/ffmpeg-full/bin"), Path("/usr/local/opt/ffmpeg-full/bin"))


def port_free(port, host=HOST):
    """True if nothing listens on host:port. Bind test; SO_REUSEADDR only where it does not hide
    a listener. Without it a Mac calls the port busy for a while after Terzi was closed, and the
    browser keeps the remembered choices per port."""
    if POSIX:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.5)
            if s.connect_ex((host, port)) == 0:
                return False
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        if POSIX:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind((host, port))
            return True
        except OSError:
            return False


def pick_port(start):
    for port in range(start, start + PORT_SPAN + 1):
        if port_free(port):
            return port
    return None


def running_copy(first, span=PORT_SPAN):
    """URL of a Terzi server that already serves THIS folder, or None. A second server on
    the same workspace would race the first one on media_index.json and the proxy files."""
    for port in range(first, first + span + 1):
        if port_free(port):
            continue
        try:
            with urllib.request.urlopen(f"http://{HOST}:{port}/api/status", timeout=1) as r:
                if Path(json.load(r).get("root") or "?") == ROOT:
                    return f"http://{HOST}:{port}"
        except (OSError, ValueError, AttributeError, http.client.HTTPException):  # another app, or not JSON
            pass
    return None


def venv_python():
    for rel in (("Scripts", "python.exe"), ("bin", "python")):  # Windows, then macOS/Linux
        p = ROOT / ".venv" / Path(*rel)
        if p.is_file():
            return p
    return None


def open_when_ready(url, port, timeout=30.0):
    """Open the browser as soon as the server accepts connections."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection((HOST, port), timeout=0.5):
                break
        except OSError:
            time.sleep(0.25)
    try:
        webbrowser.open(url)
    except Exception:  # headless machine: the URL is printed anyway
        pass


def ffmpeg_install_hint():
    """One-line, OS-specific FFmpeg install command."""
    if sys.platform == "darwin":
        return "brew install ffmpeg ffmpeg-full"
    if os.name == "nt":
        return "winget install --id Gyan.FFmpeg -e"
    for mgr, cmd in (("apt-get", "sudo apt-get install -y ffmpeg"),
                     ("dnf", "sudo dnf install -y ffmpeg"),
                     ("pacman", "sudo pacman -S ffmpeg"),
                     ("zypper", "sudo zypper install ffmpeg")):
        if shutil.which(mgr):
            return cmd
    return "install FFmpeg with your package manager (https://ffmpeg.org/download.html)"


def has_libass(ffmpeg):
    """True if this FFmpeg build lists the libass-backed 'ass' or 'subtitles' filter."""
    try:
        out = subprocess.run([ffmpeg, "-hide_banner", "-filters"], capture_output=True,
                             encoding="utf-8", errors="replace", timeout=15).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    names = {p[1] for p in (ln.split() for ln in out.splitlines()) if len(p) > 2}
    return bool(names & {"ass", "subtitles"})


def preflight_ffmpeg():
    """Stop if FFmpeg/ffprobe are missing; only warn if no build has libass."""
    full = [d for d in FFMPEG_FULL if sys.platform == "darwin" and (d / "ffmpeg").is_file()]
    if full and not shutil.which("ffmpeg"):
        os.environ["PATH"] = str(full[0]) + os.pathsep + os.environ.get("PATH", "")
    if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
        sys.exit("[start] FFmpeg (ffmpeg + ffprobe) was not found on PATH - proxies and "
                 "renders need it. Install it with:\n    " + ffmpeg_install_hint())
    # reels_maker uses ffmpeg-full for subtitles even when another ffmpeg is on PATH
    candidates = ["ffmpeg"] + [str(d / "ffmpeg") for d in full]
    if not any(has_libass(c) for c in candidates):
        print("[start] WARNING: no FFmpeg build with libass ('ass'/'subtitles' filter) was "
              "found - Reels burned-in subtitles may not work.\n"
              "        Fix: " + ffmpeg_install_hint(), flush=True)


def main():
    ap = argparse.ArgumentParser(description="Start the Terzi UI")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT, help="preferred port (default 8000)")
    ap.add_argument("--no-browser", action="store_true", help="don't open a browser tab")
    args = ap.parse_args()

    old = sys.version_info < (3, 10)  # e.g. the python3 macOS comes with
    try:
        if old:
            raise ImportError
        import fastapi  # noqa: F401
        import uvicorn
    except ImportError:
        venv = venv_python()
        # (not the resolved executables: on macOS/Linux .venv/bin/python is a link to this very Python)
        if venv and Path(sys.prefix).resolve() != (ROOT / ".venv").resolve():
            print(f"[start] re-launching with {venv}", flush=True)
            cmd = [str(venv), str(ROOT / "start.py"), *sys.argv[1:]]
            if os.name == "posix":  # replace this process: Ctrl+C / kill reach the server
                os.execv(cmd[0], cmd)
            sys.exit(subprocess.call(cmd))  # Windows: Ctrl+C reaches the whole console
        if old:
            sys.exit(f"Terzi needs Python 3.10+, this is {sys.version.split()[0]}.")
        sys.exit("[start] missing dependencies. Install them with:\n"
                 "    python -m pip install -r requirements.txt")

    preflight_ffmpeg()

    url = running_copy(args.port)
    if url:
        print(f"[start] Terzi is already running at {url} - using it instead of starting a "
              "second copy on the same workspace")
        if not args.no_browser:
            webbrowser.open(url)
        return

    port = pick_port(args.port)
    if port is None:
        sys.exit(f"[start] ports {args.port}-{args.port + PORT_SPAN} are all busy. "
                 f"Close another app or run: python start.py --port 9000")
    if port != args.port:
        print(f"[start] port {args.port} is busy, using {port} instead")

    os.chdir(ROOT)  # ui_server and the blocks use project-relative paths
    sys.path.insert(0, str(ROOT))
    url = f"http://{HOST}:{port}"
    print(f"[start] Terzi is starting at {url}  (Ctrl+C to stop)")
    if not args.no_browser:
        threading.Thread(target=open_when_ready, args=(url, port), daemon=True).start()
    uvicorn.run("ui_server:app", host=HOST, port=port, log_level="info")


if __name__ == "__main__":
    main()
