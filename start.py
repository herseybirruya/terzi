#!/usr/bin/env python3
"""Terzi launcher (macOS / Windows / Linux).

    python start.py              # http://127.0.0.1:8000 (or the next free port up to 8010)
    python start.py --port 8080  # preferred port (still falls back to the next free one)
    python start.py --no-browser # don't open the browser

Finds a free port, starts ui_server.py with Uvicorn and opens the browser once the server
answers. The first start makes the project's own .venv and installs the exact versions of
requirements.txt into it; a later start does that again only when that file has changed.
Uses the standard library only until then.
"""
import argparse
import hashlib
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
STAMP = "terzi-installed"  # in .venv: which requirements.txt it was filled from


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


def newer_python():
    """A Python 3.10+ that is installed next to an older one (macOS comes with 3.9), or None."""
    path = os.pathsep.join([os.environ.get("PATH", ""), "/opt/homebrew/bin", "/usr/local/bin"])
    for minor in (12, 13, 14, 11, 10):  # 3.12 first: the version Terzi is made with
        found = shutil.which(f"python3.{minor}", path=path)
        if found:
            return found
    return None


def needs_install():
    """True if .venv does not hold the versions requirements.txt asks for."""
    try:
        return (ROOT / ".venv" / STAMP).read_text(encoding="utf-8") != _wanted()
    except OSError:
        return True


def _wanted():
    data = (ROOT / "requirements.txt").read_bytes().replace(b"\r\n", b"\n")
    return hashlib.sha256(data).hexdigest()


def install(python):
    """Install requirements.txt into .venv with its own Python. False if pip failed."""
    print("[start] installing what Terzi needs into its own folder (.venv). The first time takes a few minutes "
          "and needs the internet...", flush=True)
    done = subprocess.call([str(python), "-m", "pip", "install", "--disable-pip-version-check", "-q",
                            "--progress-bar", "on", "-r", str(ROOT / "requirements.txt")]) == 0
    if done:
        (ROOT / ".venv" / STAMP).write_text(_wanted(), encoding="utf-8")
        print("[start] everything is installed", flush=True)
    return done


def make_venv():
    """Create .venv with a Python that is new enough; return its interpreter."""
    python = sys.executable if sys.version_info >= (3, 10) else newer_python()
    if not python:
        sys.exit(f"Terzi needs Python 3.10+, this is {sys.version.split()[0]}. Get it from "
                 "https://www.python.org/downloads/ and start Terzi again.")
    if subprocess.call([str(python), "-m", "venv", str(ROOT / ".venv")]) != 0 or not venv_python():
        sys.exit("[start] could not create the .venv folder"
                 + (" (on Debian/Ubuntu: sudo apt install python3-venv)" if sys.platform == "linux" else ""))
    return venv_python()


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


def offer_ffmpeg():
    """Install the missing FFmpeg after a yes in the terminal (Homebrew, winget). True if that was done."""
    tool = {"darwin": "brew", "win32": "winget"}.get(sys.platform)
    if not tool or not shutil.which(tool) or not sys.stdin or not sys.stdin.isatty():
        return False
    try:
        answer = input(f"[start] FFmpeg is missing. Install it now with: {ffmpeg_install_hint()} ? [Y/n] ")
    except EOFError:
        return False
    yes = answer.strip().lower() in ("", "y", "yes", "e", "evet")
    return yes and subprocess.call(ffmpeg_install_hint().split()) == 0


def preflight_ffmpeg():
    """Stop if FFmpeg/ffprobe are missing; only warn if no build has libass."""
    missing = not shutil.which("ffmpeg") and not any((d / "ffmpeg").is_file() for d in FFMPEG_FULL)
    if missing and offer_ffmpeg() and os.name == "nt":
        sys.exit("[start] FFmpeg is installed. Close this window and start Terzi again.")  # PATH is read at login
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

    # (not the resolved executables: on macOS/Linux .venv/bin/python is a link to this very Python)
    own = Path(sys.prefix).resolve() == (ROOT / ".venv").resolve()
    if own and sys.version_info < (3, 10):
        sys.exit(f"[start] the .venv folder was made with Python {sys.version.split()[0]}, Terzi needs Python 3.10+. "
                 "Delete the .venv folder and start Terzi again.")
    # never swap the libraries under a server that is running
    if own and needs_install() and not running_copy(args.port) and not install(sys.executable):
        print("[start] WARNING: the install did not finish (no internet?), going on with what is there", flush=True)
    try:
        if sys.version_info < (3, 10):  # e.g. the python3 macOS comes with
            raise ImportError
        import fastapi  # noqa: F401
        import uvicorn
    except ImportError:
        if own:
            sys.exit("[start] Terzi could not be installed. Check the internet connection and start it again.")
        venv = venv_python() or make_venv()
        print(f"[start] re-launching with {venv}", flush=True)
        cmd = [str(venv), str(ROOT / "start.py"), *sys.argv[1:]]
        if os.name == "posix":  # replace this process: Ctrl+C / kill reach the server
            os.execv(cmd[0], cmd)
        sys.exit(subprocess.call(cmd))  # Windows: Ctrl+C reaches the whole console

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
