#!/usr/bin/env python3
"""Local web UI backend: a thin layer over orchestrator.py, settings.json,
modes/*.json and workspace/outputs/. Contains no pipeline logic.

Run: python start.py   (or: python ui_server.py)   (http://127.0.0.1:8000)
"""
import asyncio
import contextlib
import functools
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

import uvicorn
from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse

ROOT = Path(__file__).resolve().parent
MODES_DIR = ROOT / "modes"
SETTINGS_FILE = ROOT / "settings.json"
OUTPUTS_DIR = ROOT / "workspace" / "outputs"
WORKSPACE = ROOT / "workspace"
MEDIA_INDEX = WORKSPACE / "media_index.json"
KEY_SHOTS = WORKSPACE / "key_shots.json"
EDIT_PLAN = WORKSPACE / "edit_plan.json"
EDIT_PLAN_BAK = WORKSPACE / "edit_plan.bak.json"
INDEX_HTML = ROOT / "ui" / "index.html"
ENV_FILE = ROOT / ".env"
PYTHON = Path(sys.executable)  # same interpreter that runs the UI (any OS / venv)
IS_WIN = os.name == "nt"
MAX_LOG_LINES = 5000
# Progress bar (%): per-clip analysis blocks advance inside their range on every
# "[block] (i/N) ..." log line; the rest sit at a fixed point.
STAGE_RANGES = {"proxy_maker": (5, 25), "transcriber": (25, 40), "media_tagger": (40, 52),
                "beat_detector": (52, 56), "renderer": (60, 98)}
STAGE_FIXED = {"ai_director": 57, "prepare": 57}
CLIP_PROGRESS_RE = re.compile(r"\[(\w+)\] \((\d+)/(\d+)\)(?: (\d{1,3})% )?")  # N% = how far clip i is
TARGET_LENGTHS = ("short", "medium", "long", "series")
MAX_NOTE = 500

app = FastAPI(title="AI Video Studio UI")

# CSRF / DNS-rebinding guard for state-changing requests. "testserver" is the Host that
# FastAPI's TestClient sends; it is not resolvable from a browser.
LOCAL_HOSTS = {"127.0.0.1", "localhost", "testserver"}
UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def _hostname(value, is_url):
    """'127.0.0.1:8000' / 'http://localhost:8001/x' -> lowercase hostname, or None."""
    from urllib.parse import urlsplit
    try:
        return urlsplit(value if is_url else "//" + value).hostname
    except ValueError:
        return None


class LocalOriginGuard:
    """Pure ASGI middleware (keeps SSE streaming untouched): rejects every request whose Host
    is not local (a DNS-rebinding page could otherwise GET the user's footage, transcripts
    and settings), and POST/PUT/PATCH/DELETE whose Origin / Referer is not local either."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
            ok = _hostname(headers.get("host", ""), False) in LOCAL_HOSTS
            for name in ("origin", "referer") if scope["method"].upper() in UNSAFE_METHODS else ():
                if ok and name in headers:
                    ok = _hostname(headers[name], True) in LOCAL_HOSTS
            if not ok:
                resp = JSONResponse({"detail": "Forbidden: non-local origin"}, status_code=403)
                await resp(scope, receive, send)
                return
        await self.app(scope, receive, send)


app.add_middleware(LocalOriginGuard)

# Sync endpoints run in a thread pool: two requests at once (double click, drag + split)
# would both read the same plan and the second write would silently drop the first edit.
PLAN_LOCK = threading.RLock()


def _locked(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with PLAN_LOCK:
            return fn(*args, **kwargs)
    return wrapper


# --------------------------------------------------------------------------
# Run state (single background orchestrator process)
# --------------------------------------------------------------------------
class RunState:
    def __init__(self):
        self.lock = threading.Lock()
        self.proc = None
        self.status = "idle"  # idle | running | done | error
        self.mode = None
        self.input_folder = None
        self.started_at = None
        self.finished_at = None
        self.exit_code = None
        self.lines = []  # list of strings
        self.base = 0  # absolute index of lines[0] (after trimming)
        # stage = block currently running, sub = 0..1 share of it done (per-clip "(i/N)" log lines),
        # step = [i, N] of its last such line, peak = progress never moves backwards within a run
        self.reset_progress()
        self.cancelled = False
        self.stats = None   # "18 klip · 4.2 GB · 24 dk 15 sn ham video işlendi" (orchestrator)
        self.unread = None  # files proxy_maker / transcriber could not read
        self.notice = None  # quota stop / resume summary (media_tagger RESUME line)
        self.reason = None  # last "SomeError: ..." line: why a failed run stopped

    def reset_progress(self, stage=None):
        self.peak = 0
        self._enter(stage)

    def _enter(self, stage):
        self.stage, self.sub, self.step = stage, 0.0, None
        self.began = self.seen_at = time.time()
        self.joining = False
        self.worked = 0.0  # share of the block that took time (not what was ready from before)

    def _advance(self, i, total, inside):
        """The "(i/N)" line is printed when clip i starts: i-1 clips are done."""
        now, sub = time.time(), (i - 1 + inside / 100) / total
        self.joining = False
        if self.step is None:  # loading a model, measuring light...: not the pace of the clips
            self.began = self.seen_at = now
        if sub > self.sub:
            if inside or now - self.seen_at >= 0.2:
                self.worked += min(sub - self.sub, 1 / total)  # a longer jump = unchanged chapter
            self.sub, self.seen_at = sub, now
        self.step = [i, total] + ([inside] if inside else [])

    def _step_left(self):
        """Seconds the current block still needs at the pace so far; None = no honest guess."""
        if self.status != "running" or self.joining or not self.worked or self.seen_at - self.began < 15:
            return None
        left = (self.seen_at - self.began) / self.worked * (1 - self.sub) - (time.time() - self.seen_at)
        return round(left) if left >= 20 else None

    def _percent(self):
        """Progress estimate: per-clip blocks advance through their range with every
        "(i/N)" log line (STAGE_RANGES), other blocks sit at a fixed point."""
        if self.status == "done":
            return 100
        if self.status == "idle" or self.stage is None:
            return 0 if self.status != "running" else 3
        if self.stage in STAGE_RANGES:
            lo, hi = STAGE_RANGES[self.stage]
            if self.mode in ("rerender", "render_final"):  # nothing runs before the renderer
                lo = 3
            pct = lo + int((hi - lo) * min(1.0, self.sub))
        elif self.stage in STAGE_FIXED:
            pct = STAGE_FIXED[self.stage]
        else:  # unknown analysis block (custom mode): keep the last known position
            pct = max(self.peak, 5)
        self.peak = max(self.peak, pct)
        return self.peak

    def _stage_group(self):
        if self.status == "done":
            return "done"
        if self.stage == "renderer":
            return "join" if self.joining else "render"
        if self.stage == "ai_director":
            return "director"
        return "analysis" if self.stage else ("starting" if self.status == "running" else None)

    def append(self, line):
        with self.lock:
            m = re.match(r"\[orchestrator\] running '([\w]+)'", line)
            if m:
                self._enter(m.group(1))
            m = re.match(r"\[orchestrator\] finished '([\w]+)'", line)
            if m and m.group(1) == self.stage:
                self.sub = 1.0
            m = CLIP_PROGRESS_RE.match(line)
            if m and m.group(1) == self.stage and int(m.group(3)) > 0:
                self._advance(int(m.group(2)), int(m.group(3)), int(m.group(4) or 0))
            if line.startswith("[renderer] joining"):
                self.joining = True
            m = re.match(r"\[orchestrator\] stats: (.+)$", line)
            if m:
                self.stats = m.group(1).strip()
            m = re.match(r"\[media_tagger\] RESUME: (.+)$", line)
            if m:
                self.notice = m.group(1).strip()
            m = re.match(r"\[(?:proxy_maker|media_tagger|transcriber|beat_detector|ai_director)\] NOTICE: (.+)$", line)
            if m:
                self.unread = " · ".join(filter(None, (self.unread, m.group(1).strip())))
            m = re.match(r"\[renderer\] ((?:WARNING: rendered without|FAILED): .+)$", line)
            if m:  # a degraded or failed render is said on screen, not only in the log
                self.notice = m.group(1).strip()
            m = re.match(r"[\w.]*(?:Error|Exception|Expired): (?:\[\w+\] )?(.+)$", line)
            if m:
                self.reason = m.group(1).strip()[:300]
            self.lines.append(line)
            if len(self.lines) > MAX_LOG_LINES:
                drop = len(self.lines) - MAX_LOG_LINES
                del self.lines[:drop]
                self.base += drop

    def snapshot(self, since):
        with self.lock:
            start = max(since, self.base)
            return self.base + len(self.lines), self.lines[start - self.base:], self.status

    def info(self):
        with self.lock:
            end = time.time() if self.status == "running" else self.finished_at
            return {
                "status": self.status,
                "mode": self.mode,
                "input_folder": self.input_folder,
                "started_at": self.started_at,
                "finished_at": self.finished_at,
                "elapsed": round(end - self.started_at, 1) if self.started_at and end else None,
                "elapsed_sec": int(end - self.started_at) if self.started_at and end else None,
                "server_time": time.time(),
                "cancelled": self.cancelled,
                "exit_code": self.exit_code,
                "log_count": self.base + len(self.lines),
                "stage": self._stage_group(),
                "step": self.step if self.status == "running" and not self.joining else None,
                "step_left": self._step_left(),
                "percent": self._percent(),
                "output": _latest_output(self.mode) if self.status == "done" else None,
                "project_stats": self.stats,
                "notice": " · ".join(filter(None, (self.unread, self.notice or (
                    self.reason if self.status == "error" else None)))) or None,
            }


RUN = RunState()


def _latest_output(mode=None):
    """Output of the job that just finished: a 4K final render (mode render_final) reports
    final_4k.mp4, everything else final_draft.mp4; falls back to the other / newest mp4."""
    try:
        names = ("final_4k.mp4", "final_draft.mp4") if mode == "render_final" else ("final_draft.mp4", "final_4k.mp4")
        f = next((OUTPUTS_DIR / n for n in names if (OUTPUTS_DIR / n).is_file()), None)
        if f is None:
            f = max(OUTPUTS_DIR.glob("*.mp4"), key=lambda p: p.stat().st_mtime)
        st = f.stat()
        return {"name": f.name, "size": st.st_size, "mtime": int(st.st_mtime)}
    except (OSError, ValueError):
        return None


def _killpg(proc, force=False):
    """Stop the job and its children. POSIX: signal the process group.
    Windows: taskkill /T kills the whole tree."""
    if IS_WIN:
        try:
            cmd = ["taskkill", "/T", "/PID", str(proc.pid)] + (["/F"] if force else [])
            subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
        except (OSError, subprocess.SubprocessError):
            try:
                proc.kill() if force else proc.terminate()
            except OSError:
                pass
        return
    try:
        os.killpg(proc.pid, signal.SIGKILL if force else signal.SIGTERM)  # proc leads its own group
    except OSError:  # ProcessLookupError / PermissionError are subclasses
        pass


def _read_stdout(proc):
    """Drain merged stdout/stderr; never decides job state."""
    try:
        for raw in iter(proc.stdout.readline, ""):
            RUN.append(raw.rstrip("\n"))
    except (ValueError, OSError):
        pass  # pipe closed under us


def _pump(proc, mode, look, sound):
    """Monitor one job. State is driven by proc.wait(), NOT by pipe EOF, so a
    grandchild (ffmpeg) holding the pipe open can't leave the job 'running'.
    `running` is always cleared in the finally block."""
    code = -1
    reader = threading.Thread(target=_read_stdout, args=(proc,), daemon=True)
    reader.start()
    try:
        code = proc.wait()
        _killpg(proc)   # reap stray children that kept the pipe open
        reader.join(timeout=2)
        if reader.is_alive():
            _killpg(proc, force=True)
            try:
                proc.stdout.close()
            except Exception:
                pass
            reader.join(timeout=1)
    except Exception as e:  # monitoring itself failed
        RUN.append(f"[ui] monitor error: {e}")
    finally:
        # before the status changes: the UI reads the plan as soon as the job is over
        if code == 0 and not RUN.cancelled:
            _set_state(unseen_plan=None, cut_from=None)
            if mode == "render_final":
                _keep_plan(EDIT_PLAN, OUTPUTS_DIR / PLAN_4K)
            # the shown video now is this plan: the draft, or the 4K video when there is no draft
            if mode != "render_final" or not (OUTPUTS_DIR / "final_draft.mp4").is_file():
                _keep_plan(EDIT_PLAN, WORKSPACE / RENDERED_PLAN)
                _set_state(rendered_look=look, rendered_sound=sound)
        elif mode not in ("rerender", "render_final") and EDIT_PLAN_BAK.is_file() \
                and _read_dict(EDIT_PLAN) == _read_dict(EDIT_PLAN_BAK):
            # it ended before a new plan: Undo leads where it led before, not to this same plan
            _restore_backup()
        elif mode not in ("rerender", "render_final") and _pending():
            _set_state(unseen_plan=_plan_mark())
        if mode not in ("rerender", "render_final"):
            _set_state(cut_from=None)
        with RUN.lock:
            cancelled = RUN.cancelled
            RUN.exit_code = code
            RUN.finished_at = time.time()
            RUN.proc = None
            RUN.status = "idle" if cancelled else ("done" if code == 0 else "error")
        RUN.append("[ui] cancelled by user" if cancelled else f"[ui] process finished with exit code {code}")


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------
def read_json(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def deep_merge(base, patch):
    """Merge patch into base recursively; keys absent from patch are preserved."""
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            deep_merge(base[key], value)
        else:
            base[key] = value
    return base


def _check_sections(base, patch):
    for k, v in patch.items():
        if isinstance(base.get(k), dict):
            if not isinstance(v, dict):
                raise HTTPException(400, f"settings section {k} must be an object")
            _check_sections(base[k], v)


def safe_output(filename):
    """Resolve a .mp4 inside OUTPUTS_DIR or raise 404 (blocks path traversal)."""
    if "/" in filename or "\\" in filename or not filename.lower().endswith(".mp4"):
        raise HTTPException(404, "Dosya bulunamadı / File not found")
    path = (OUTPUTS_DIR / filename).resolve()
    if path.parent != OUTPUTS_DIR.resolve() or not path.is_file():
        raise HTTPException(404, "Dosya bulunamadı / File not found")
    return path


# --------------------------------------------------------------------------
# Routes
# --------------------------------------------------------------------------
@app.get("/")
def index():
    if not INDEX_HTML.exists():
        raise HTTPException(404, "ui/index.html missing")
    return FileResponse(INDEX_HTML, media_type="text/html")


@app.get("/api/modes")
def get_modes():
    modes = []
    for f in sorted(MODES_DIR.glob("*.json")):
        try:
            data = read_json(f)
        except (OSError, json.JSONDecodeError):
            continue
        modes.append({
            "id": data.get("id", f.stem),
            "name": data.get("title") or data.get("name") or f.stem,
            "description": data.get("description", ""),
            "name_en": data.get("title_en", ""),
            "description_en": data.get("description_en", ""),
            # a music video and the mode without an edit are cut by rules, not by a typed wish
            "takes_note": {"transcriber", "ai_director"} <= set(data.get("pipeline", [])),
        })
    return modes


@app.get("/api/looks")
def get_looks():
    """Colour looks for settings visuals.lut_preset: [{"id", "tr", "en"}], "none" first."""
    from blocks.renderer import LOOKS
    return [{"id": k, "tr": v["tr"], "en": v["en"]} for k, v in LOOKS.items()]


@app.get("/api/settings")
def get_settings():
    return read_json(SETTINGS_FILE)


@app.post("/api/settings")
@_locked
def update_settings(patch: dict = Body(...)):
    """Deep-merge a partial settings object; unknown keys are preserved."""
    current = read_json(SETTINGS_FILE)
    _check_sections(current, patch)
    merged = deep_merge(current, patch)
    if EDIT_PLAN.is_file() and "rendered_sound" not in _read_dict(WORKSPACE / PROJECT_META):
        _set_state(rendered_sound=_sound())  # a project of an older version: the video has the sound up to now
    tmp = SETTINGS_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(merged, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, SETTINGS_FILE)
    return merged


# --------------------------------------------------------------------------
# State of the current project: workspace/project.json (moves to the archive with it)
# --------------------------------------------------------------------------
# name           shown name, set by a rename in the project list
# input_folder   the folder the draft was made from
# look           colour look chosen for this project (written when it is archived)
# rendered_look  colour look of the shown draft
# rendered_sound sound settings of the shown draft
# director_note  what the creator asked for in this video, typed before the draft
# unseen_plan    _plan_mark() of a new AI cut whose render did not finish
# cut_from       _plan_mark() at the start of a new AI cut; left behind when the computer went off
PROJECT_META = "project.json"
PLAN_4K = ".final_4k_plan.json"  # the same for final_4k.mp4, next to it in outputs/
RENDERED_PLAN = "rendered_plan.json"  # copy of the plan the shown draft was rendered from


def _set_state(**changes):
    path = WORKSPACE / PROJECT_META
    state = _read_dict(path)
    if any(state.get(k) != v for k, v in changes.items()):
        try:
            _write_json(path, {**state, **changes})
        except OSError as e:  # never stops an edit or a render that is already saved
            print(f"[ui] {PROJECT_META} not written: {e}")


def _keep_plan(src, dst):
    """Copy a plan, whole or not at all. Never raises: the job that calls it is already over."""
    try:
        if src.is_file():
            _write_json(dst, read_json(src))
    except (OSError, ValueError) as e:
        print(f"[ui] {dst.name} not written: {e}")


def _pending():
    """The plan holds edits the shown video does not have. The backup then is an older plan worth
    more than this one, so further edits must not overwrite it."""
    if not EDIT_PLAN.is_file():
        return False
    rendered = _read_dict(WORKSPACE / RENDERED_PLAN)
    if rendered:
        return rendered != _read_dict(EDIT_PLAN)
    # made by an older version. The draft is what is shown; a 4K video may be newer than it
    draft = OUTPUTS_DIR / "final_draft.mp4"
    videos = [f.stat().st_mtime for f in ([draft] if draft.is_file() else OUTPUTS_DIR.glob("final_*.mp4"))]
    return not videos or EDIT_PLAN.stat().st_mtime > max(videos) + 1


def _back_up_plan():
    """Before the first edit after a render. Later edits keep that backup."""
    pending = _pending()
    if not pending and not (WORKSPACE / RENDERED_PLAN).is_file():  # made by an older version
        _keep_plan(EDIT_PLAN, WORKSPACE / RENDERED_PLAN)
    if not (pending and EDIT_PLAN_BAK.is_file()):
        shutil.copyfile(EDIT_PLAN, EDIT_PLAN_BAK)


OLDER_BAK = None  # content of the backup before the running job replaced it


def _can_undo():
    """False too when the backup is this same plan (an edit that was taken back)."""
    return EDIT_PLAN_BAK.is_file() and not (
        EDIT_PLAN.is_file() and _read_dict(EDIT_PLAN_BAK) == _read_dict(EDIT_PLAN))


def _plan_mark():
    """The content, not the file time: taking an edit back gives the same plan again."""
    return hashlib.sha1(EDIT_PLAN.read_bytes()).hexdigest()


def _start_new_cut(*job):
    """Start a job that writes a new plan."""
    if not EDIT_PLAN.is_file():
        return _start_process(*job)
    _back_up_for_new_cut()
    before = _read_dict(WORKSPACE / PROJECT_META).get("cut_from")
    _set_state(cut_from=before or _plan_mark())
    try:
        _start_process(*job)
    except Exception:
        _set_state(cut_from=before)
        _restore_backup()
        raise


def _back_up_for_new_cut():
    """ai_director is about to overwrite the plan: Undo -> this cut, never one nobody saw."""
    global OLDER_BAK
    OLDER_BAK = EDIT_PLAN_BAK.read_bytes() if EDIT_PLAN_BAK.is_file() else None
    _back_up_plan()
    state, mark = _read_dict(WORKSPACE / PROJECT_META), _plan_mark()
    if state.get("unseen_plan") != mark and state.get("cut_from") in (None, mark):
        shutil.copyfile(EDIT_PLAN, EDIT_PLAN_BAK)


def _restore_backup():
    """No new cut came. Never raises, see _keep_plan."""
    global OLDER_BAK
    try:
        if OLDER_BAK is not None:
            EDIT_PLAN_BAK.write_bytes(OLDER_BAK)
        elif _pending() and _read_dict(WORKSPACE / RENDERED_PLAN):
            _keep_plan(WORKSPACE / RENDERED_PLAN, EDIT_PLAN_BAK)
        else:
            EDIT_PLAN_BAK.unlink()
    except OSError as e:
        print(f"[ui] {EDIT_PLAN_BAK.name} not restored: {e}")
    OLDER_BAK = None


STEPS = []        # (plan before an edit, plan after it) as bytes, newest last; gone with the server
STEPS_MAX = 50


def _write_edit(plan):
    """Every edit made on the page is saved here: backup, the plan itself, one step for Ctrl+Z."""
    _back_up_plan()
    cut_from = _read_dict(WORKSPACE / PROJECT_META).get("cut_from")
    if cut_from and cut_from != _plan_mark():  # a cut the computer went off in: a step back can lead to it again
        _set_state(unseen_plan=_plan_mark())
    before = EDIT_PLAN.read_bytes()
    if STEPS and STEPS[-1][1] != before:  # another plan since then (new draft, opened project)
        STEPS.clear()
    _write_json(EDIT_PLAN, plan)
    _set_state(cut_from=None)
    STEPS.append((before, EDIT_PLAN.read_bytes()))
    del STEPS[:-STEPS_MAX]


def _can_step_back():
    return bool(STEPS) and EDIT_PLAN.is_file() and EDIT_PLAN.read_bytes() == STEPS[-1][1]


def _shown_plan():
    """File of the plan the shown video was made from."""
    if not _pending():
        return EDIT_PLAN
    return next((f for f in (WORKSPACE / RENDERED_PLAN, EDIT_PLAN_BAK) if _read_dict(f)), EDIT_PLAN)


def _look():
    visuals = _read_dict(SETTINGS_FILE).get("visuals")
    return (isinstance(visuals, dict) and visuals.get("lut_preset")) or "none"


def _sound():
    """The sound settings a render uses, as chosen in the Settings drawer (and the filler counter)."""
    audio = _read_dict(SETTINGS_FILE).get("audio")
    audio = audio if isinstance(audio, dict) else {}
    sound = [audio.get("music_during_speech", "off"), audio.get("mastering_enabled", True),
             audio.get("broll_music_volume", 0.42)]
    # the filler-word counter is drawn at render time too; only listed when on, so the projects
    # made before it keep their list
    counter = _read_dict(SETTINGS_FILE).get("filler_counter")
    if isinstance(counter, dict) and counter.get("enabled"):
        sound.append(["filler_counter", str(counter.get("word") or "").strip().casefold()])
    return sound


def _needs_render():
    """The plan, the colour look or the sound has changes the shown draft does not have."""
    if not EDIT_PLAN.is_file():
        return False
    state, sound = _read_dict(WORKSPACE / PROJECT_META), _sound()
    return (_pending() or not any(OUTPUTS_DIR.glob("final_*.mp4"))
            or state.get("rendered_look", "none") != _look() or state.get("rendered_sound", sound) != sound)


@app.post("/api/run")
@_locked
def run_pipeline(payload: dict = Body(...)):
    mode = str(payload.get("mode", "")).strip()
    folder = str(payload.get("input_folder", "")).strip()
    if len(folder) > 2 and folder[0] == folder[-1] and folder[0] in "\"'":  # "Copy as path" adds quotes
        folder = folder[1:-1]
    if not mode or "/" in mode or "\\" in mode or not (MODES_DIR / f"{mode}.json").is_file():
        raise HTTPException(400, f"Unknown mode: {mode!r}")
    folder_path = Path(folder).expanduser()
    if not folder or not folder_path.is_dir():
        raise HTTPException(400, "Çekim klasörü bulunamadı, yolu kontrol et / "
                            "Footage folder not found, check the path")
    try:
        os.listdir(folder_path)
    except OSError as e:  # on a Mac: access to Desktop, Documents or a disk was not allowed
        raise HTTPException(400, f"Bu klasör okunamıyor ({e.strerror}). Mac'te Sistem Ayarları > Gizlilik ve Güvenlik > "
                                 f"Dosyalar ve Klasörler bölümünden Terminal'e izin ver / This folder cannot be read "
                                 f"({e.strerror}). On a Mac, allow Terminal in System Settings > Privacy & Security > "
                                 f"Files and Folders")
    if not PYTHON.exists():
        raise HTTPException(500, f"Python bulunamadı, kurulumu yinele: {PYTHON} / "
                            f"Python is missing, run the install again: {PYTHON}")
    length = str(payload.get("target_length") or "").strip().lower()
    if length:  # Target Length picker: persisted so ai_director (and the next session) use it
        if length not in TARGET_LENGTHS:
            raise HTTPException(400, f"Unknown target_length: {length!r} "
                                     f"(expected one of {', '.join(TARGET_LENGTHS)})")
        if RUN.status != "running":  # never rewrite settings under a running job
            update_settings({"ai_director": {"target_length": length}})

    note = " ".join(str(payload.get("director_note") or "").split())
    if len(note) > MAX_NOTE:
        raise HTTPException(400, f"Not çok uzun, en fazla {MAX_NOTE} harf / The note is too long, {MAX_NOTE} characters at most")
    _need_free_outputs()
    _need_idle()
    has_project = EDIT_PLAN.is_file() or any(OUTPUTS_DIR.glob("final_*.mp4"))
    last, switch = _project_folder() if has_project else None, False
    if last:
        same = _same_project_folder(last, folder_path, above=not _known_folder())
        switch, folder_path = same is None, same or folder_path
    cmd = [str(PYTHON), "-u", "orchestrator.py", "--mode", mode, "--input", str(folder_path)]
    if note:
        cmd.append(f"--note={note}")
    if switch:
        archived = _switch_project(folder_path, lambda: _start_process(cmd, mode, str(folder_path)))
        _keep_note(note)
        return {"started": True, "archived_id": archived, **RUN.info()}
    _start_new_cut(cmd, mode, str(folder_path))
    _keep_note(note)
    return {"started": True, "archived_id": None, **RUN.info()}


def _note():
    return str(_read_dict(WORKSPACE / PROJECT_META).get("director_note") or "")


def _keep_note(note):
    if note != _note():
        _set_state(director_note=note)


def _same_project_folder(last, new, above):
    """`last` when `new` is that folder however it is spelled, else None. The known spelling is
    returned because clip ids are made from the path text. above: a folder above counts as the
    same project too, for a `last` that is only the common parent of the indexed clips. A
    subfolder never does: its siblings' clips leave the index."""
    last = last.resolve()
    for p in (last, *last.parents) if above else (last,):
        try:
            if os.path.samefile(p, new):
                return p
        except OSError:  # the old folder is gone or its drive is unplugged
            pass
    return None


def _switch_project(new_folder, start):
    """Another folder without New Project: archive the whole current project (its clips leave the
    index and the new draft would overwrite its renders), then start(). If the job cannot start,
    the project comes back. Returns the archive id."""
    from blocks.proxy_maker import VIDEO_EXTS, visible_paths
    if not any(p.suffix.lower() in VIDEO_EXTS for p in visible_paths(new_folder)):
        raise HTTPException(400, "Bu klasörde kullanılabilir video yok (.mp4, .mov, .mkv gibi), hiçbir şey değişmedi / "
                                 "No usable video in this folder (such as .mp4, .mov, .mkv), nothing was changed")
    with _project_locks():
        items, temps, skipped = _current_items(new_folder)
        if skipped:
            raise HTTPException(409, f"Şu anki proje arşivlenemiyor, taslak başlatılmadı / The current project "
                                     f"cannot be archived, the draft was not started: {', '.join(skipped)}")
        folder = _known_folder()
        put = _put_away(items)
        _write_project_meta(put, folder)
        OUTPUTS_DIR.mkdir(parents=True, exist_ok=True)
        try:
            start()
        except HTTPException:
            _bring_back(items, put)
            raise
        for name in temps:
            shutil.rmtree(WORKSPACE / name, ignore_errors=True)
    return put.name


def _spawn_kwargs():
    if IS_WIN:
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


def _start_process(cmd, mode, folder=None):
    with RUN.lock:
        if RUN.status == "running":
            raise HTTPException(409, "Şu an bir iş çalışıyor, bitmesini bekle / "
                                "A job is already running, wait for it")
        # PYTHONUTF8: the child prints Turkish text and emoji; the Windows ANSI code page cannot
        env = {**os.environ, "PYTHONUNBUFFERED": "1", "PYTHONUTF8": "1"}
        try:
            proc = subprocess.Popen(
                cmd, cwd=ROOT, env=env, encoding="utf-8", errors="replace", bufsize=1,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL, **_spawn_kwargs(),
            )
        except OSError as e:
            raise HTTPException(500, f"İş başlatılamadı: {e} / The job could not be started by the app: {e}")
        RUN.cancelled = False
        RUN.proc = proc
        RUN.status = "running"
        RUN.mode = mode
        if folder is not None:  # render-only jobs keep the project's folder
            RUN.input_folder = folder
        RUN.started_at = time.time()
        RUN.finished_at = None
        RUN.exit_code = None
        RUN.lines = []
        RUN.base = 0
        RUN.unread = RUN.notice = RUN.reason = None  # never the previous job's error
        if mode not in ("rerender", "render_final", "retry_ai"):  # partial jobs keep the project summary
            RUN.stats = None
        # renderer-only jobs never print the orchestrator banner
        RUN.reset_progress("renderer" if mode in ("rerender", "render_final") else None)
    if folder is not None:
        _set_state(input_folder=folder)
    RUN.append(f"[ui] $ {' '.join(cmd[1:3])} ...")
    threading.Thread(target=_pump, args=(proc, mode, _look(), _sound()), daemon=True).start()


# Renderer-only stage. Settings are overridden IN MEMORY, settings.json is never touched.
RENDER_SNIPPET = (
    "import json,sys\n"
    "from pathlib import Path\n"
    "sys.path.insert(0,'.')\n"
    "from blocks import renderer\n"
    "ws=Path('workspace')\n"
    "settings=json.loads(Path('settings.json').read_text(encoding='utf-8'))\n"
    "if sys.argv[1]=='final':\n"
    "    settings.setdefault('renderer',{}).update(draft_mode=False,final_resolution='2160p')\n"
    "# any other mode ('draft'): honour settings.json renderer.draft_mode as-is (UI label mirrors it)\n"
    "index=json.loads((ws/'media_index.json').read_text(encoding='utf-8'))\n"
    "renderer.run(settings,{},Path('.'),ws,index)\n"
    "print('[ui] render complete')\n"
)


def _write_json(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _read_or(path, default):
    try:
        return read_json(path)
    except (OSError, json.JSONDecodeError):
        return default


@functools.lru_cache(maxsize=64)
def _parse_clip_files(path, mtime_ns, size):
    return {cid: {"path": c.get("path"), "proxy_path": c.get("proxy_path")}
            for cid, c in (read_json(path).get("clips") or {}).items()}


def _clip_files(path):
    """{clip_id: {path, proxy_path}} of a media_index.json, parsed again only when the file changes:
    every thumbnail asks for it, and the index of a long trip holds all transcripts. Read only."""
    try:
        st = path.stat()
        return _parse_clip_files(path, st.st_mtime_ns, st.st_size)
    except (OSError, ValueError, AttributeError):
        return {}


@app.get("/api/clips")
def get_clips():
    return _clip_list(_read_or(MEDIA_INDEX, {}), _read_or(SETTINGS_FILE, {}))


def _clip_list(index, settings):
    """Clips of the index without the intro/outro files."""
    clips = index.get("clips", {})
    stars = _read_or(KEY_SHOTS, {}).get("key_shots", {})
    bump_paths, bump_names, bump_stems = set(), set(), set()
    for k in ("intro", "outro"):
        fp = (settings.get(k) or {}).get("file_path")
        if not fp:
            continue
        pp = Path(str(fp)).expanduser()
        bump_names.add(pp.name.lower())
        bump_stems.add(pp.stem.lower())
        for cand in (pp, Path(__file__).resolve().parent / pp):
            try:
                bump_paths.add(str(cand.resolve()))
            except OSError:
                pass
    out = []
    for cid, c in clips.items():
        if cid in ("intro", "outro") or "intro" in c.get("tags", []) or "outro" in c.get("tags", []):
            continue
        cp = c.get("path")
        names = {Path(str(cid)).stem.lower()}
        if cp:
            cpp = Path(str(cp)).expanduser()
            names.add(cpp.stem.lower())
            if cpp.name.lower() in bump_names:
                continue
            if str(cpp) in bump_paths:  # proxy_maker stores resolved paths
                continue
        if names & bump_stems:
            continue
        out.append({
            "id": cid,
            "filename": Path(c.get("path", cid)).name,
            "duration": c.get("duration"),
            "tags": c.get("tags", []),
            "flags": c.get("flags", []),
            "summary": c.get("visual_summary", ""),
            "starred": cid in stars,
            "placement": (stars.get(cid) or {}).get("placement", "auto"),
        })
    out.sort(key=lambda c: c["filename"])
    return out


@app.post("/api/key-shots")
@_locked
def save_key_shots(payload: dict = Body(...)):
    """Body: {"key_shots": [{"clip_id": "...", "placement": "auto|hook|outro"}, ...]}
    Replaces the whole starred set."""
    known = _read_or(MEDIA_INDEX, {}).get("clips", {})
    if payload.get("key_shots") and not known:  # index unreadable right now: keep the stars
        raise HTTPException(409, "media_index.json okunamadı, tekrar dene / could not read "
                                 "media_index.json, try again")
    shots = {}
    for item in payload.get("key_shots", []):
        cid = str(item.get("clip_id", ""))
        if cid not in known:
            continue
        pl = item.get("placement", "auto")
        shots[cid] = {"placement": pl if pl in ("auto", "hook", "outro") else "auto"}
    _write_json(KEY_SHOTS, {"key_shots": shots})
    return {"saved": len(shots)}


def _said(clip, start, end):
    words = [s.get("text", "") for s in clip.get("transcript_segments", [])
             if s.get("start", 0) >= start - 0.05 and s.get("start", 0) < end]
    return " ".join(w.strip() for w in words).strip()


def _preview(clip, start, end):
    text = _said(clip, start, end)
    return text[:110] + ("…" if len(text) > 110 else "")


COMEDY_EFFECTS = ("punch_in", "bw_dramatic", "voice_distort", "cat_walk", "cat_like")
MEME_MIN_S, MEME_MAX_S = 0.5, 10.0
MEME_REL = "assets/memes"


def _clean_effects(raw):
    """Canonical, ordered subset of COMEDY_EFFECTS (accepts list / dict / str / None)."""
    if isinstance(raw, dict):
        raw = [k for k, v in raw.items() if v]
    elif isinstance(raw, str):
        raw = [raw]
    names = {str(x).strip().lower() for x in (raw or [])}
    return [e for e in COMEDY_EFFECTS if e in names]


CAPTION_STYLES, CAPTION_MAX = ("title", "price"), 80


def _clean_caption(raw):
    """Validate a `caption` payload -> {"text", "style"}, or None for an empty text."""
    if not isinstance(raw, dict) or raw.get("style") not in CAPTION_STYLES:
        raise HTTPException(400, "caption must be {text, style: title|price} or null")
    text = " ".join(str(raw.get("text") or "").split())
    if len(text) > CAPTION_MAX:
        raise HTTPException(400, f"Ekran yazısı en çok {CAPTION_MAX} karakter olabilir / "
                            f"On-screen text can have {CAPTION_MAX} characters at most")
    return {"text": text, "style": raw["style"]} if text else None


_WORD_NUM = {w: n for n, w in enumerate("sıfır bir iki üç dört beş altı yedi sekiz dokuz".split())} | {
    w: n * 10 for n, w in enumerate("on yirmi otuz kırk elli altmış yetmiş seksen doksan".split(), 1)}
_NUM_WORDS_RE = re.compile(rf"\b(?:(?:{'|'.join(_WORD_NUM)}|buçuk|yüz|bin)\s?)+\b\s?", re.I)  # also "onbeş"
_NUM_WORD_RE = re.compile("|".join([*_WORD_NUM, "buçuk", "yüz", "bin"]))


def _digits(m):
    """Regex callback: spoken Turkish number ("iki bin beş yüz ") -> "2.500 "."""
    total = part = 0
    for w in _NUM_WORD_RE.findall(m.group(0).replace("İ", "i").replace("I", "ı").lower()):
        if w == "bin":
            if total:
                return m.group(0)  # two numbers in a row ("beş altı yüz"): which one is the price?
            total, part = total + int((part or 1) * 1000), 0
        elif w == "buçuk":
            part += 0.5
        elif w == "yüz":
            if part >= 10:
                return m.group(0)
            part = (part or 1) * 100
        else:
            n = _WORD_NUM.get(w, 0)
            if part % (10 if n < 10 else 100):
                return m.group(0)
            part += n
    return f"{total + part:,} ".translate({44: ".", 46: ","})


_NUM = r"\d[\d.,]*(?:\s(?:bin|milyon)(?:\s\d{1,3})?)?"
_PRICE_RE = re.compile(rf"([$€₺£฿]\s?\d[\d.,]*\d|[$€₺£฿]\s?\d|{_NUM}\s?[$€₺£฿]|{_NUM}\s"
                       r"(?:baht(?!iyar)|dolar|euro(?!p)|avro|lira|tl\b|sterlin|rupi|dong|yen\b|won\b))", re.I)


def _price_said(text):
    """First price in a spoken text ("250 baht"), number words as digits; "" when there is none."""
    text = text or ""
    m = _PRICE_RE.search(text)
    if not m:
        text = _NUM_WORDS_RE.sub(_digits, text)
        m = _PRICE_RE.search(text)
    if not m or re.search(r"(?:\d|yüz|bin|milyon)\s$", text[:m.start()], re.I) \
            or re.match(r"\s(?:bin|milyon)\b", text[m.end():], re.I):  # "iki bin 500 baht" is not 500
        return ""
    return m.group(1)


_CURRENCY = {"$": "dolar", "€": "euro", "avro": "euro", "£": "sterlin", "฿": "baht", "₺": "lira", "tl": "lira"}


def _with_lira(price, rates):
    """"250 baht" -> "250 baht (325 TL · 7,7 $)" with the rates the user typed in Settings ("baht 1,3 dolar 42"):
    lira, and dollars too when a dollar rate is given (lira loses its value within months). A price in lira gets
    only the dollars. Unchanged without a rate for that currency."""
    rates, num = re.sub(r"(\d)\s+([.,]\d)", r"\1\2", str(rates or "").strip()), r"(\d+(?:[.,]\d+)?)"
    if len(re.findall(num, rates)) > len(re.findall(r"(?!(?:tl|lira)\b)\b[^\W\d_]+", rates, re.I)):  # "1 baht = 1,3 TL"
        rates = re.sub(r"(?<![\d.,])1\s+(?=[^\W\d_]+[\s:=]+\d)", "", rates)
    pairs = [(k, v) for v, k in re.findall(num + r"[\s:=]*([^\W\d_]+)", rates)] if rates[:1].isdigit() \
        else re.findall(r"([^\W\d_]+)[\s:=]*" + num, rates)
    rates = {_CURRENCY.get(k.lower(), k.lower()): float(v.replace(",", ".")) for k, v in pairs}
    m = re.search(r"(\d[\d.,]*)(?:\s(bin|milyon)(?:\s(\d{1,3}))?)?", price, re.I)
    word = re.search(r"[$€£฿₺]|[^\W\d_]+$", price)
    if not m or not word:
        return price
    cur = _CURRENCY.get(word.group(0).lower(), word.group(0).lower())
    rate, usd = (1.0 if cur == "lira" else rates.get(cur)), rates.get("dolar")
    if not rate or (cur == "lira" and not usd):
        return price
    num = m.group(1).strip(".,")
    num = re.sub(r"[.,]", "", num) if re.fullmatch(r"\d{1,3}([.,]\d{3})+", num) else num.replace(",", ".")
    try:
        lira = float(num) * {"bin": 1e3, "milyon": 1e6}.get((m.group(2) or "").lower(), 1) + int(m.group(3) or 0)
    except ValueError:  # "1.200.50"
        return price
    lira *= rate
    fmt = lambda x: (f"{x:,.0f}" if x >= 10 else f"{x:.1f}".removesuffix(".0") if x >= 1
                     else f"{x:.2f}").translate({44: ".", 46: ","})
    said = [] if cur == "lira" else [f"{fmt(lira)} TL"]
    if usd and cur != "dolar":
        said.append(f"{fmt(lira / usd)} $")
    return f"{price} ({' · '.join(said)})"


def _price_tag(clip, start, end):
    price = _price_said(_said(clip, start, end))
    return price and _with_lira(price, (_read_dict(SETTINGS_FILE).get("visuals") or {}).get("lira_rates"))


def _clean_meme(raw):
    """Validate a `meme_after` payload -> {"file", "max_sec"} (file confined to assets/memes/)."""
    if not isinstance(raw, dict):
        raise HTTPException(400, "meme_after must be an object or null")
    f = str(raw.get("file") or "").replace("\\", "/").strip()
    parts = f.split("/")
    if len(parts) != 3 or "/".join(parts[:2]) != MEME_REL or not parts[2] or parts[2].startswith("."):
        raise HTTPException(400, "meme_after.file must be assets/memes/<file>")
    _safe_media(ROOT / MEME_REL, parts[2], MEME_EXTS)  # exists + no traversal, else 404
    try:
        sec = float(raw.get("max_sec", 3.0))
    except (TypeError, ValueError):
        raise HTTPException(400, "Invalid meme max_sec")
    return {"file": f, "max_sec": round(min(max(sec, MEME_MIN_S), MEME_MAX_S), 2)}


def _clean_suggestions(raw):
    """Sanitized `suggested_effects` of a scene: known effects + memes that still exist."""
    out = []
    for x in raw if isinstance(raw, list) else []:
        if not isinstance(x, dict):
            continue
        base = {"kind": str(x.get("kind") or "")[:20]}
        if x.get("type") == "effect" and x.get("effect") in COMEDY_EFFECTS:
            try:
                at = round(float(x.get("at_sec", 0)), 2)
            except (TypeError, ValueError):
                at = 0.0
            out.append({**base, "type": "effect", "effect": x["effect"], "at_sec": at,
                        "quote": str(x.get("quote") or "")[:80]})
        elif x.get("type") == "meme":
            f = str(x.get("file") or "").replace("\\", "/")
            parts = f.split("/")
            if (len(parts) == 3 and "/".join(parts[:2]) == MEME_REL and parts[2]
                    and not parts[2].startswith(".") and Path(parts[2]).suffix.lower() in MEME_EXTS
                    and (ROOT / MEME_REL / parts[2]).is_file()):
                out.append({**base, "type": "meme", "file": f,
                            "label": str(x.get("label") or Path(f).stem)[:60],
                            "media": _meme_media(f)})
    return out


def _meme_media(f):
    """"image" | "audio" | "video" of a meme file (by extension)."""
    ext = Path(str(f)).suffix.lower()
    return "image" if ext in MEME_IMAGE_EXTS else "audio" if ext in MEME_AUDIO_EXTS else "video"


def _plan_suggestions(plan, clips):
    """{scene_id: suggestions}. Plans written by the current ai_director carry them; older
    plans get them computed in memory (0 tokens, nothing written, caches untouched)."""
    src = plan
    if "effect_suggestions" not in plan:
        try:
            from blocks import ai_director, meme_library
            src = {"chapters": json.loads(json.dumps(plan.get("chapters", [])))}
            ai_director.suggest_effects(src["chapters"], {"clips": clips},
                                        meme_library.meme_catalog(ROOT, WORKSPACE))
        except Exception as e:
            print(f"[ui] effect suggestions unavailable: {e}")
            return {}
    out = {}
    for ch in src.get("chapters", []):
        for sc in ch.get("scenes", []):
            ss = _clean_suggestions(sc.get("suggested_effects"))
            if ss:
                out[sc.get("scene_id")] = ss
    return out


def _plan_origin(plan):
    """Who cut the plan. `source` != "ai" is NEVER hidden: the UI shows a warning band with the
    (key-free, from ai_director) fallback_reason and a "Retry AI Edit" button."""
    source = str(plan.get("source") or "unknown")
    out = {"source": source, "mode": plan.get("mode"), "ai_model": plan.get("ai_model")}
    if source != "ai":
        out["fallback_reason"] = str(plan.get("fallback_reason") or "")[:400]
    elif plan.get("ai_model"):  # cut by the backup model: the main one did not answer
        wanted = plan.get("ai_model_wanted")
        if not wanted:  # plans from before this was saved
            from providers.gemini_provider import DEFAULT_MODEL
            wanted = _read_or(SETTINGS_FILE, {}).get("ai", {}).get("gemini_model", DEFAULT_MODEL)
        out["ai_backup"] = plan["ai_model"] != wanted
    return out


def _untagged(clips):
    """Clips whose AI tagging failed: the AI director saw no picture of them."""
    if not _read_or(SETTINGS_FILE, {}).get("media_tagger", {}).get("enabled", True):
        return 0
    return sum(1 for c in clips.values()
               if c.get("proxy_path") and not c.get("tags") and "visual_summary" not in c)


@app.get("/api/edit-plan")
def get_edit_plan(shown: bool = False):
    """The current plan; shown: the plan of the draft on screen, without un-rendered edits."""
    if not EDIT_PLAN.is_file():
        return {"chapters": [], "can_undo": _can_undo(), "can_step_back": False, "needs_render": False,
                "director_note": _note()}
    plan = read_json(_shown_plan() if shown else EDIT_PLAN)
    clips = _read_or(MEDIA_INDEX, {}).get("clips", {})
    suggestions = _plan_suggestions(plan, clips)
    chapters = []
    t_total = 0.0
    for ch in plan.get("chapters", []):
        scenes = []
        ch_t = 0.0
        ch_global_start = t_total
        for sc in ch.get("scenes", []):
            role = sc.get("role", "b_roll")
            dur = max(0.0, float(sc.get("end", 0)) - float(sc.get("start", 0)))
            scenes.append({
                "timeline_start": round(t_total, 3),
                "timeline_end": round(t_total + dur, 3),
                "chapter_start": round(ch_t, 3),
                "chapter_end": round(ch_t + dur, 3),
                "chapter_id": ch.get("chapter_id"),
                "scene_id": sc.get("scene_id"),
                "clip_id": sc.get("clip_id"),
                "role": role,
                "type": {"a_roll": "A-Roll", "b_roll": "B-Roll"}.get(role, role.capitalize()),
                "duration": round(sc.get("end", 0) - sc.get("start", 0), 1),
                "cutaways": len(sc.get("overlays") or []),
                "tags": sc.get("tags", [])[:4],
                "file": re.split(r"[/\\]", str(clips.get(sc.get("clip_id"), {}).get("path") or ""))[-1],
                "preview": _preview(clips.get(sc.get("clip_id"), {}), sc.get("start", 0), sc.get("end", 0))
                           if role == "a_roll" else "",
                "said": _said(clips.get(sc.get("clip_id"), {}), sc.get("start", 0), sc.get("end", 0))
                        if role == "a_roll" else "",
                "muted": bool(sc.get("mute_original_audio")),
                "clip_start": sc.get("start", 0),
                "clip_end": sc.get("end", 0),
                "effects": _clean_effects(sc.get("effects")),
                "caption": sc.get("caption"),
                "price": _price_tag(clips.get(sc.get("clip_id"), {}), sc.get("start", 0), sc.get("end", 0))
                         if role == "a_roll" else "",
                "meme_after": sc.get("meme_after") if isinstance(sc.get("meme_after"), dict) else None,
                "suggested_effects": suggestions.get(sc.get("scene_id"), []),
            })
            t_total += dur
            ch_t += dur
        chapters.append({"chapter_id": ch.get("chapter_id"), "title": ch.get("title", ""), "scenes": scenes,
                         "timeline_start": round(ch_global_start, 3), "timeline_end": round(t_total, 3)})
    return {"chapters": chapters, "total_duration": round(t_total, 3), "can_undo": _can_undo(),
            "can_step_back": _can_step_back(),
            "needs_render": _needs_render(), "director_note": _note(), "untagged": _untagged(clips),
            "planned_at": plan.get("planned_at"), **_plan_origin(plan)}


def _locate_scene(plan, ci, si):
    try:
        if ci < 0 or si < 0:  # would silently pick a scene from the end
            raise IndexError
        return plan["chapters"][ci]["scenes"][si]
    except (IndexError, KeyError, TypeError):
        raise HTTPException(404, "Sahne bulunamadı, sayfayı yenile / Scene not found, refresh the page")


def _next_scene_id(plan, sc):
    """Free id for the second half of a cut / split scene: s1 -> s1b, s1b2, s1b3..."""
    taken = {s.get("scene_id") for c in plan["chapters"] for s in c["scenes"]}
    sid, n = f"{sc.get('scene_id')}b", 2
    while sid in taken:
        sid = f"{sc.get('scene_id')}b{n}"
        n += 1
    return sid


SENTENCE_MAX = 500


@app.post("/api/transcript")
@_locked
def fix_transcript(payload: dict = Body(...)):
    """Body: {clip_id, index, old, text}. Corrects one misheard sentence of a clip ("" = nobody said it).
    The times stay. Cards, prices, subtitles and the next titles / Reels are made from the new text."""
    text, index = payload.get("text"), payload.get("index")
    if not isinstance(text, str) or not isinstance(index, int) or len(text) > SENTENCE_MAX:
        raise HTTPException(400, f"Cümle en çok {SENTENCE_MAX} karakter olabilir / "
                                 f"A sentence can have {SENTENCE_MAX} characters at most")
    _check_idle_and_plan()
    data = read_json(MEDIA_INDEX)
    clip = data["clips"].get(str(payload.get("clip_id"))) or {}
    segs = clip.get("transcript_segments", [])
    if not 0 <= index < len(segs):
        raise HTTPException(404, "Cümle bulunamadı, sayfayı yenile / Sentence not found, refresh the page")
    if payload.get("old") != (segs[index].get("text") or "").strip():
        raise HTTPException(409, "Bu cümle bu arada değişmiş, pencereyi kapatıp yeniden aç / "
                                 "This sentence has changed meanwhile, close the window and open it again")
    segs[index]["text"] = text = " ".join(text.split())
    clip["transcript"] = " ".join(s["text"] for s in segs if s["text"])
    _write_json(MEDIA_INDEX, data)
    return {"text": text}


@app.get("/api/scene-context/{chapter_idx}/{scene_idx}")
def scene_context(chapter_idx: int, scene_idx: int):
    if chapter_idx < 0 or scene_idx < 0 or not EDIT_PLAN.is_file():
        raise HTTPException(404, "Sahne bulunamadı / Scene not found")
    plan = read_json(EDIT_PLAN)
    sc = _locate_scene(plan, chapter_idx, scene_idx)
    clips = _read_or(MEDIA_INDEX, {}).get("clips", {})
    clip = clips.get(sc.get("clip_id"))
    if not clip:
        raise HTTPException(400, "Bu sahnenin ham klibi bulunamadı / The raw clip of this scene was not found")
    window = 15.0
    start, end = float(sc.get("start", 0)), float(sc.get("end", 0))
    dur = clip.get("duration")
    win_start = max(0.0, start - window)
    win_end = min(float(dur), end + window) if dur else end + window
    segs = clip.get("transcript_segments", [])

    # ranges of the same raw clip already used by OTHER scenes
    used = []
    for ci, ch in enumerate(plan.get("chapters", [])):
        for si, o in enumerate(ch.get("scenes", [])):
            if (ci, si) == (chapter_idx, scene_idx) or o.get("clip_id") != sc.get("clip_id"):
                continue
            us, ue = float(o.get("start", 0)), float(o.get("end", 0))
            if ue > us:
                used.append((us, ue))

    def used_ratio(x):
        s0, e0 = float(x.get("start", 0)), float(x.get("end", 0))
        if e0 < s0:
            s0, e0 = e0, s0
        d = max(e0 - s0, 0.05)
        ov = max((max(0.0, min(e0, ue) - max(s0, us)) for us, ue in used), default=0.0)
        return ov / d

    def seg(x):
        return {"start": x.get("start", 0), "end": x.get("end", 0), "text": (x.get("text") or "").strip()}

    before = [seg(x) for x in segs
              if x.get("end", 0) > win_start and x.get("start", 0) < start and used_ratio(x) <= 0.4]
    after = [seg(x) for x in segs
             if x.get("start", 0) < win_end and x.get("end", 0) > end and used_ratio(x) <= 0.4]
    prev_used_end = max((ue for us, ue in used if ue <= start + 0.05), default=None)
    next_used_start = min((us for us, ue in used if us >= end - 0.05), default=None)
    overlays = []
    for i, o in enumerate(sc.get("overlays", []) or []):
        overlays.append({**o, "index": i})
    return {
        "scene_id": sc.get("scene_id"), "clip_id": sc.get("clip_id"), "role": sc.get("role"),
        "clip_start": start, "clip_end": end, "clip_duration": dur,
        "win_start": win_start, "win_end": win_end,
        "prev_used_end": prev_used_end, "next_used_start": next_used_start, "used_ranges": used,
        "said": [{"index": i, **seg(x)} for i, x in enumerate(segs) if x.get("end", 0) > start and x.get("start", 0) < end],
        "before_segments": before, "after_segments": after, "overlays": overlays,
        "effects": _clean_effects(sc.get("effects")),
        "caption": sc.get("caption"), "price": _price_tag(clip, start, end),
        "meme_after": sc.get("meme_after") if isinstance(sc.get("meme_after"), dict) else None,
        "suggested_effects": _plan_suggestions(plan, clips).get(sc.get("scene_id"), []),
    }


def _fit_overlays(overlays, length):
    """Keep overlays (scene-relative offsets) that fit inside [0, length]; trim the tail."""
    out = []
    for o in overlays:
        off = max(0.0, float(o.get("offset_sec", 0)))
        dur = min(float(o.get("duration", 0)), length - off)
        if dur >= 0.5:
            out.append({**o, "offset_sec": round(off, 3), "duration": round(dur, 3)})
    return out


PREVIEW_FX_DIR = WORKSPACE / "tmp_fx_preview"


@app.post("/api/scene-effect-preview")
def scene_effect_preview(payload: dict = Body(...)):
    """Body: {clip_id, at_sec, effect?: "voice_distort", duration?: 3}. Renders a short audio-only
    snippet from the 360p proxy with the effect filter into a temp file; returns {url}."""
    effect = payload.get("effect", "voice_distort")
    if effect != "voice_distort":
        raise HTTPException(400, "Only voice_distort has an audio preview")
    try:
        at = max(0.0, float(payload.get("at_sec", 0)))
        dur = min(max(float(payload.get("duration", 3)), 0.5), 5.0)
    except (TypeError, ValueError):
        raise HTTPException(400, "Invalid at_sec / duration")
    src = _resolve_clip_file(str(payload.get("clip_id", "")))
    ff = shutil.which("ffmpeg")
    if not ff:
        raise HTTPException(500, "ffmpeg not found")
    from blocks.renderer import VOICE_DISTORT
    PREVIEW_FX_DIR.mkdir(parents=True, exist_ok=True)
    now = time.time()
    for old in PREVIEW_FX_DIR.glob("fx_*.m4a"):  # keep the temp dir tiny
        try:
            if now - old.stat().st_mtime > 600:
                old.unlink()
        except OSError:
            pass
    name = f"fx_{int(now * 1000)}.m4a"
    out = PREVIEW_FX_DIR / name
    cmd = [ff, "-y", "-v", "error", "-ss", f"{at:.3f}", "-t", f"{dur:.2f}", "-i", str(src),
           "-vn", "-af", f"aresample=48000,{VOICE_DISTORT}", "-c:a", "aac", "-b:a", "128k", str(out)]
    try:
        r = subprocess.run(cmd, capture_output=True, encoding="utf-8", errors="replace", timeout=30)
    except subprocess.TimeoutExpired:
        raise HTTPException(504, "Önizleme çok uzun sürdü, yeniden dene / The preview took too long, try again")
    if r.returncode != 0 or not out.is_file() or out.stat().st_size < 200:
        raise HTTPException(500, "Preview failed: " + (r.stderr or "no audio in clip")[-200:])
    return {"url": f"/api/scene-effect-preview/{name}", "duration": dur}


@app.get("/api/scene-effect-preview/{name}")
def scene_effect_preview_file(name: str):
    if not re.fullmatch(r"fx_\d+\.m4a", name) or not (PREVIEW_FX_DIR / name).is_file():
        raise HTTPException(404, "Preview not found")
    return FileResponse(PREVIEW_FX_DIR / name, media_type="audio/mp4", headers={"Cache-Control": "no-store"})


@app.post("/api/scene-edit")
@_locked
def scene_edit(payload: dict = Body(...)):
    """Body: {chapter_idx, scene_idx, scene_id?, clip_start?, clip_end?,
    cut_range?: [a, b] (absolute raw-clip seconds), overlays?: [...],
    render_now?: bool (default false)}.
    Backs up the plan (once per pending batch) and writes it. Only starts the
    fast renderer when render_now is true; otherwise returns the updated plan."""
    render_now = bool(payload.get("render_now", False))
    if render_now and not PYTHON.exists():
        raise HTTPException(500, f"Python bulunamadı, kurulumu yinele: {PYTHON} / "
                            f"Python is missing, run the install again: {PYTHON}")
    if RUN.info()["status"] == "running":
        raise HTTPException(409, "Şu an bir iş çalışıyor, bitmesini bekle / A job is already running, wait for it")
    if payload.get("render_now"):
        _need_free_outputs()
    if not EDIT_PLAN.is_file():
        raise HTTPException(400, "Henüz kurgu yok, önce taslak oluştur / No edit yet, generate a draft first")
    try:
        ci, si = int(payload["chapter_idx"]), int(payload["scene_idx"])
    except (KeyError, TypeError, ValueError):
        raise HTTPException(400, "chapter_idx / scene_idx required")
    plan = read_json(EDIT_PLAN)
    sc = _locate_scene(plan, ci, si)
    if payload.get("scene_id") and payload["scene_id"] != sc.get("scene_id"):
        raise HTTPException(409, "Kurgu bu arada değişmiş, sayfayı yenile / "
                            "The edit has changed meanwhile, refresh the page")
    clip = _read_or(MEDIA_INDEX, {}).get("clips", {}).get(sc.get("clip_id"))
    if not clip or not clip.get("duration"):
        raise HTTPException(400, "Bu sahne düzenlenemez, ham klibi bulunamadı / "
                            "This scene cannot be edited, its raw clip was not found")
    dur = float(clip["duration"])
    old_start, old_end = float(sc["start"]), float(sc["end"])

    try:
        start = float(payload.get("clip_start", old_start))
        end = float(payload.get("clip_end", old_end))
    except (TypeError, ValueError):
        raise HTTPException(400, "Invalid clip_start / clip_end")
    start = min(max(start, 0.0), dur)
    end = min(max(end, 0.0), dur)
    if end - start < 0.5:
        raise HTTPException(400, "Sahne en az yarım saniye olmalı, biraz uzat / "
                            "A scene must be at least half a second long")

    if isinstance(payload.get("overlays"), list):
        overlays = [dict(o) for o in payload["overlays"] if isinstance(o, dict)]
        for o in overlays:
            o.pop("index", None)
    else:
        overlays = [dict(o) for o in sc.get("overlays", []) or []]
    # Offsets are relative to scene start: moving the start shifts them.
    shift = old_start - start
    overlays = [{**o, "offset_sec": float(o.get("offset_sec", 0)) + shift} for o in overlays]
    overlays = _fit_overlays(overlays, end - start)

    cut = payload.get("cut_range")
    scenes_out = []
    base = {k: v for k, v in sc.items() if k not in ("overlays",)}
    cut_a = cut_b = None
    if cut:
        try:
            cut_a, cut_b = sorted(float(x) for x in cut)
        except (TypeError, ValueError):
            raise HTTPException(400, "Invalid cut_range")
        cut_a, cut_b = max(cut_a, start), min(cut_b, end)
        if cut_b - cut_a < 0.1:
            cut_a = cut_b = None

    if cut_a is None:
        scenes_out.append({**base, "start": round(start, 3), "end": round(end, 3),
                           **({"overlays": overlays} if overlays else {})})
    else:
        ca, cb = cut_a - start, cut_b - start  # scene-relative
        left_len, right_len = ca, end - cut_b
        left_ov, right_ov = [], []
        for o in overlays:
            o_a, o_b = o["offset_sec"], o["offset_sec"] + o["duration"]
            if o_b <= ca:
                left_ov.append(o)
            elif o_a >= cb:
                right_ov.append({**o, "offset_sec": round(o_a - cb, 3)})
            else:  # straddles the cut: keep whichever side still has >=0.5s
                if ca - o_a >= 0.5:
                    left_ov.append({**o, "duration": round(ca - o_a, 3)})
                elif o_b - cb >= 0.5:
                    right_ov.append({**o, "offset_sec": 0.0, "duration": round(o_b - cb, 3),
                                     "clip_start": round(float(o.get("clip_start", 0)) + (cb - o_a), 3)})
        if left_len >= 0.3:
            scenes_out.append({**base, "start": round(start, 3), "end": round(cut_a, 3),
                               **({"overlays": left_ov} if left_ov else {})})
        if right_len >= 0.3:
            b2 = {**base, "start": round(cut_b, 3), "end": round(end, 3),
                  **({"overlays": right_ov} if right_ov else {})}
            if scenes_out:
                b2["scene_id"] = _next_scene_id(plan, sc)
            scenes_out.append(b2)
        if not scenes_out:
            raise HTTPException(400, "Kesim bütün sahneyi siliyor, onun yerine sahneyi çıkar / "
                                "The cut removes the whole scene, remove the scene instead")

    if "effects" in payload:
        fx = _clean_effects(payload["effects"])
        for o in scenes_out:
            o.pop("effects", None)
            if fx:
                o["effects"] = fx
    if "meme_after" in payload:
        meme = None if payload["meme_after"] in (None, False) else _clean_meme(payload["meme_after"])
        for o in scenes_out:
            o.pop("meme_after", None)
        if meme:
            scenes_out[-1]["meme_after"] = meme
    if "caption" in payload:
        cap = _clean_caption(payload["caption"]) if payload["caption"] else None
        scenes_out[0].pop("caption", None)
        if cap:
            scenes_out[0]["caption"] = cap
    for o in scenes_out[1:]:  # the text belongs to the scene's first seconds
        o.pop("caption", None)
    for o in scenes_out[:-1]:  # a cut splits the scene: the cutaway plays after the LAST piece only
        o.pop("meme_after", None)

    plan["chapters"][ci]["scenes"][si:si + 1] = scenes_out
    _write_edit(plan)
    if render_now:
        _start_process([str(PYTHON), "-u", "-c", RENDER_SNIPPET, "draft"], "rerender")
        return {"started": True, "scenes": len(scenes_out), "can_undo": True, **RUN.info()}
    return {"started": False, "saved": True, "scenes": len(scenes_out), **get_edit_plan()}



@app.post("/api/scene-split")
@_locked
def scene_split(payload: dict = Body(...)):
    """Body: {chapter_idx, scene_idx, scene_id?, split_sec} (split_sec = absolute raw-clip seconds).
    Non-destructive: [start, end] -> [start, split] + [split, end], >= 0.5s each side.
    Overlays are re-based onto the half they play in, meme_after stays on the second half only.
    Backs up the plan for Undo; never renders."""
    _check_idle_and_plan()
    try:
        ci, si = int(payload["chapter_idx"]), int(payload["scene_idx"])
        split = float(payload["split_sec"])
    except (KeyError, TypeError, ValueError):
        raise HTTPException(400, "chapter_idx / scene_idx / split_sec required")
    if split != split or split in (float("inf"), float("-inf")):
        raise HTTPException(400, "Invalid split_sec")
    plan = read_json(EDIT_PLAN)
    sc = _locate_scene(plan, ci, si)
    if payload.get("scene_id") and payload["scene_id"] != sc.get("scene_id"):
        raise HTTPException(409, "Kurgu bu arada değişmiş, sayfayı yenile / "
                            "The edit has changed meanwhile, refresh the page")
    if _is_locked(sc):
        raise HTTPException(400, LOCKED_MSG)
    start, end = float(sc.get("start", 0)), float(sc.get("end", 0))
    if split < start + 0.5 or split > end - 0.5:
        raise HTTPException(400, f"split_sec must be within [{start + 0.5:.2f}, {end - 0.5:.2f}] (>=0.5s each side)")
    rel = split - start
    base = {k: v for k, v in sc.items() if k not in ("overlays", "meme_after")}
    left_ov, right_ov = [], []
    for o in sc.get("overlays", []) or []:
        o_a = max(0.0, float(o.get("offset_sec", 0)))
        o_b = o_a + float(o.get("duration", 0))
        if o_b <= rel:
            left_ov.append(dict(o))
        elif o_a >= rel:
            right_ov.append({**o, "offset_sec": round(o_a - rel, 3)})
        elif rel - o_a >= o_b - rel:   # straddles the split: keep the longer part on its side
            left_ov.append({**o, "offset_sec": round(o_a, 3), "duration": round(rel - o_a, 3)})
        else:
            right_ov.append({**o, "offset_sec": 0.0, "duration": round(o_b - rel, 3),
                             "clip_start": round(float(o.get("clip_start", 0)) + (rel - o_a), 3)})
    left_ov, right_ov = _fit_overlays(left_ov, rel), _fit_overlays(right_ov, end - split)
    first = {**base, "start": round(start, 3), "end": round(split, 3), **({"overlays": left_ov} if left_ov else {})}
    second = {**base, "scene_id": _next_scene_id(plan, sc), "start": round(split, 3), "end": round(end, 3),
              **({"overlays": right_ov} if right_ov else {})}
    second.pop("caption", None)  # shown once, at the start
    if isinstance(sc.get("meme_after"), dict):
        second["meme_after"] = sc["meme_after"]
    plan["chapters"][ci]["scenes"][si:si + 1] = [first, second]
    _write_edit(plan)
    return {"started": False, "saved": True, "scenes": 2, **get_edit_plan()}


def _move_dir(payload):
    d = str(payload.get("direction", "")).lower()
    if d not in ("before", "after"):
        raise HTTPException(400, "direction must be 'before' or 'after'")
    return -1 if d == "before" else 1


FIXED_ROLES = ("intro", "outro")
LOCKED_MSG = "Intro/Outro taşınamaz / Intro/outro scenes cannot be moved"


def _is_locked(sc):
    return sc.get("role") in FIXED_ROLES


def _check_idle_and_plan():
    if RUN.info()["status"] == "running":
        raise HTTPException(409, "Şu an bir iş çalışıyor, bitmesini bekle / A job is already running, wait for it")
    if not EDIT_PLAN.is_file():
        raise HTTPException(400, "Henüz kurgu yok, önce taslak oluştur / No edit yet, generate a draft first")


@app.post("/api/scene-move")
@_locked
def scene_move(payload: dict = Body(...)):
    """Body: {chapter_idx, scene_idx, scene_id?, direction: "before"|"after"}.
    Moves the scene ONE slot earlier/later. At a chapter edge it crosses into the
    neighbouring chapter (end of previous / start of next). Intro/outro scenes are
    fixed and nothing can be moved across them. Saved to the plan only."""
    _check_idle_and_plan()
    step = _move_dir(payload)
    try:
        ci, si = int(payload["chapter_idx"]), int(payload["scene_idx"])
    except (KeyError, TypeError, ValueError):
        raise HTTPException(400, "chapter_idx / scene_idx required")
    plan = read_json(EDIT_PLAN)
    sc = _locate_scene(plan, ci, si)
    if payload.get("scene_id") and payload["scene_id"] != sc.get("scene_id"):
        raise HTTPException(409, "Kurgu bu arada değişmiş, sayfayı yenile / "
                            "The edit has changed meanwhile, refresh the page")
    if _is_locked(sc):
        raise HTTPException(400, LOCKED_MSG)
    chapters = plan["chapters"]
    scenes = chapters[ci]["scenes"]
    sj = si + step
    if 0 <= sj < len(scenes):  # same chapter: plain swap
        if _is_locked(scenes[sj]):
            raise HTTPException(400, LOCKED_MSG)
        scenes[si], scenes[sj] = scenes[sj], scenes[si]
        new_ci, new_si = ci, sj
    else:  # cross a chapter boundary
        cj = ci + step
        if cj < 0 or cj >= len(chapters):
            raise HTTPException(400, "Bu ilk/son sahne, daha öteye taşınamaz / "
                                "Scene is already at the very start/end of the video")
        if len(scenes) <= 1:
            raise HTTPException(400, "Bölümdeki tek sahne taşınamaz / Cannot move the only scene of a chapter")
        target = chapters[cj]["scenes"]
        edge = target[-1] if step < 0 else (target[0] if target else None)
        if edge is not None and _is_locked(edge):
            raise HTTPException(400, LOCKED_MSG)
        scenes.pop(si)
        new_si = len(target) if step < 0 else 0
        target.insert(new_si, sc)
        new_ci = cj
    _write_edit(plan)
    return {"saved": True, "moved_to": new_si, "moved_chapter_idx": new_ci,
            "scene_id": sc.get("scene_id"),
            "direction": "before" if step < 0 else "after", **get_edit_plan()}


@app.post("/api/scene-reorder")
@_locked
def scene_reorder(payload: dict = Body(...)):
    """Body: {from_chapter, from_scene, to_chapter, to_scene, from_scene_id?}.
    Indices are positions in edit_plan.json. The scene ends up at index `to_scene`
    of chapter `to_chapter` (to_scene may equal the chapter length to append in a
    different chapter). Intro/outro can neither be moved nor be displaced."""
    _check_idle_and_plan()
    try:
        fc, fs = int(payload["from_chapter"]), int(payload["from_scene"])
        tc, ts = int(payload["to_chapter"]), int(payload["to_scene"])
    except (KeyError, TypeError, ValueError):
        raise HTTPException(400, "from_chapter / from_scene / to_chapter / to_scene required")
    plan = read_json(EDIT_PLAN)
    sc = _locate_scene(plan, fc, fs)
    if payload.get("from_scene_id") and payload["from_scene_id"] != sc.get("scene_id"):
        raise HTTPException(409, "Kurgu bu arada değişmiş, sayfayı yenile / "
                            "The edit has changed meanwhile, refresh the page")
    if _is_locked(sc):
        raise HTTPException(400, LOCKED_MSG)
    chapters = plan["chapters"]
    if tc < 0 or tc >= len(chapters):
        raise HTTPException(404, "Kurgu bu arada değişmiş, sayfayı yenile / "
                            "The edit has changed meanwhile, refresh the page")
    src, dst = chapters[fc]["scenes"], chapters[tc]["scenes"]
    same = fc == tc
    if ts < 0 or ts > len(dst) - (1 if same else 0):
        raise HTTPException(400, "Sahne oraya taşınamaz, sayfayı yenile / "
                            "The scene cannot go there, refresh the page")
    if same and ts == fs:
        return {"saved": True, "unchanged": True, "moved_to": fs, "moved_chapter_idx": tc, **get_edit_plan()}
    if not same and len(src) <= 1:
        raise HTTPException(400, "Bölümdeki tek sahne taşınamaz / Cannot move the only scene of a chapter")
    # the slot we land on (before removal) and the scene it displaces must not be locked
    if same:
        lo, hi = (ts, fs - 1) if ts < fs else (fs + 1, ts)   # scenes that shift by one
        if any(_is_locked(x) for x in dst[lo:hi + 1]):
            raise HTTPException(400, LOCKED_MSG)
    else:
        if ts < len(dst) and _is_locked(dst[ts]):
            raise HTTPException(400, LOCKED_MSG)
        if ts == len(dst) and dst and _is_locked(dst[-1]):
            raise HTTPException(400, LOCKED_MSG)
    src.pop(fs)
    dst.insert(ts, sc)
    _write_edit(plan)
    return {"saved": True, "moved_to": ts, "moved_chapter_idx": tc, "scene_id": sc.get("scene_id"), **get_edit_plan()}


def _edit_context():
    """Clips and settings for blocks/revision_agent.py; intro/outro files are never offered."""
    from blocks import revision_agent
    index, settings = _read_or(MEDIA_INDEX, {}), _read_or(SETTINGS_FILE, {})
    return revision_agent, revision_agent.context(
        index, settings, {c["id"] for c in _clip_list(index, settings)})


@app.get("/api/scene-swap-options/{chapter_idx}/{scene_idx}")
def scene_swap_options(chapter_idx: int, scene_idx: int, tag: str = "", overlay_idx: int = 0):
    """Unused footage that can replace a B-roll scene, or the cutaway shown over a talking scene."""
    _check_idle_and_plan()
    if chapter_idx < 0 or scene_idx < 0:
        raise HTTPException(404, "Sahne bulunamadı / Scene not found")
    agent, ctx = _edit_context()
    plan = read_json(EDIT_PLAN)
    sc = _locate_scene(plan, chapter_idx, scene_idx)
    try:
        return {"scene_id": sc.get("scene_id"),
                **agent.swap_options(plan, chapter_idx, scene_idx, ctx, tag, overlay_idx)}
    except agent.EditError as e:
        raise HTTPException(400, str(e))


@app.post("/api/scene-swap")
@_locked
def scene_swap(payload: dict = Body(...)):
    """Body: {chapter_idx, scene_idx, clip_id, start, scene_id?, overlay_idx?}. Shows another clip
    for exactly as long as before. Saved to the plan only."""
    _check_idle_and_plan()
    try:
        ci, si = int(payload["chapter_idx"]), int(payload["scene_idx"])
        clip_id, start = str(payload["clip_id"]), float(payload["start"])
        overlay_idx = int(payload.get("overlay_idx") or 0)
    except (KeyError, TypeError, ValueError, OverflowError):
        raise HTTPException(400, "chapter_idx / scene_idx / clip_id / start required")
    if ci < 0 or si < 0:
        raise HTTPException(404, "Sahne bulunamadı / Scene not found")
    agent, ctx = _edit_context()
    plan = read_json(EDIT_PLAN)
    sc = _locate_scene(plan, ci, si)
    if payload.get("scene_id") and payload["scene_id"] != sc.get("scene_id"):
        raise HTTPException(409, "Kurgu bu arada değişmiş, sayfayı yenile / "
                            "The edit has changed meanwhile, refresh the page")
    try:
        swapped = agent.swap_clip(plan, ci, si, clip_id, start, ctx, overlay_idx)
    except agent.EditError as e:
        raise HTTPException(400, str(e))
    _write_edit(plan)
    return {"saved": True, "swapped": swapped, "scene_id": sc.get("scene_id"), **get_edit_plan()}


def _plan_snapshot():
    """(plan, revision) from one read: an edit proposed for one revision never lands on another."""
    import hashlib
    raw = EDIT_PLAN.read_bytes()
    return json.loads(raw.decode("utf-8")), hashlib.sha256(raw).hexdigest()[:16]


@app.post("/api/revise")
def revise(payload: dict = Body(...)):
    """Body: {text, language?}. Proposes changes for a one-line request; the plan is not touched.
    No PLAN_LOCK: an AI answer can take minutes, and /api/revise/apply checks the revision."""
    _check_idle_and_plan()
    text = " ".join(str(payload.get("text") or "").split())
    if not text or len(text) > 500:
        raise HTTPException(400, "İstediğin değişikliği yaz, en çok 500 karakter / Write what to change, 500 characters at most")
    agent, ctx = _edit_context()
    plan, rev = _plan_snapshot()

    def provider():
        from providers import get_provider
        try:
            return get_provider(_read_or(SETTINGS_FILE, {}))
        except Exception as e:
            if "API_KEY missing" not in str(e):
                raise
            raise HTTPException(400, "Bu istek yapay zekâ gerektiriyor ama Gemini anahtarı yok. Anahtar ekle "
                                     "ya da daha basit yaz: \"3. sahneyi sil\" / This request needs AI but there "
                                     "is no Gemini key. Add one or use simpler words: \"remove scene 3\"")

    try:
        out = agent.propose(text, plan, ctx, provider, "en" if payload.get("language") == "en" else "tr")
    except HTTPException:
        raise
    except Exception as e:
        from blocks.ai_director import _safe_reason
        raise HTTPException(502, f"Yapay zekâ yanıt veremedi / The AI could not answer: {_safe_reason(e)}")
    return {"plan_rev": rev, **out}


@app.post("/api/revise/apply")
@_locked
def revise_apply(payload: dict = Body(...)):
    """Body: {plan_rev, patches}: the `patch` of every accepted change from /api/revise. All of
    them are one plan edit. Saved to the plan only."""
    _check_idle_and_plan()
    patches = payload.get("patches")
    if not isinstance(patches, list) or not 0 < len(patches) <= 2000:
        raise HTTPException(400, "patches required")
    agent, ctx = _edit_context()
    plan, rev = _plan_snapshot()
    if payload.get("plan_rev") != rev:
        raise HTTPException(409, "Plan bu öneriden sonra değişti, isteği yeniden gönder / "
                                 "The plan changed after this proposal, send the request again")
    plan, applied, skipped = agent.apply_patches(plan, patches, ctx)
    if not applied:
        why = " ".join(" / ".join(s["text"]) for s in skipped[:3])
        raise HTTPException(400, f"Hiçbir değişiklik uygulanamadı / Nothing could be applied: {why}")
    _write_edit(plan)
    return {"saved": True, "applied": applied, "skipped": skipped, **get_edit_plan()}


def _mask_key(key):
    if not key:
        return ""
    return (key[:4] + "…" + key[-4:]) if len(key) > 12 else "••••••••"


# provider -> env var name (music block reads JAMENDO_CLIENT_ID when music_source is api/hybrid)
KEY_VARS = {"gemini": "GEMINI_API_KEY", "music": "JAMENDO_CLIENT_ID"}


def _read_env_key(var="GEMINI_API_KEY"):
    try:
        for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
            m = re.match(r"\s*(?:export\s+)?" + re.escape(var) + r"\s*=\s*(.*)$", line)
            if m:
                return m.group(1).strip().strip("'\"")
    except OSError:
        pass
    return ""


def _key_info(var):
    key = _read_env_key(var) or os.environ.get(var, "")
    return {"set": bool(key), "masked": _mask_key(key), "var": var}


@app.get("/api/api-key-status")
def api_key_status():
    g = _key_info(KEY_VARS["gemini"])
    return {**g, "music": _key_info(KEY_VARS["music"])}


@app.get("/api/local-ai-status")
def local_ai_status():
    """{"state": "ready" | "no_ollama" | "no_model"}: can this computer look at the pictures itself?"""
    from providers.local_provider import DEFAULT_MODEL, status
    model = (_read_or(SETTINGS_FILE, {}).get("ai") or {}).get("local_vision_model") or DEFAULT_MODEL
    return {"state": status(model), "model": model}


@app.post("/api/save-api-key")
def save_api_key(payload: dict = Body(...)):
    """Body: {"key": "...", "provider": "gemini"|"music" (default gemini)}.
    Writes/updates the matching variable in .env (other lines preserved, file
    chmod 600) and in this process's environment. The secret is never echoed."""
    provider = str(payload.get("provider", "gemini")).lower()
    var = KEY_VARS.get(provider)
    if not var:
        raise HTTPException(400, f"Unknown key provider: {provider!r}")
    key = str(payload.get("key", "")).strip().strip("'\"")
    min_len = 20 if provider == "gemini" else 6
    if not key or re.search(r"\s", key) or len(key) < min_len or len(key) > 256:
        raise HTTPException(400, "Anahtarın biçimi yanlış, eksiksiz kopyala / "
                            "The key has a wrong format, copy all of it")
    lines = []
    try:
        lines = ENV_FILE.read_text(encoding="utf-8").splitlines()
    except OSError:
        pass
    out, done = [], False
    for line in lines:
        if re.match(r"\s*(?:export\s+)?" + re.escape(var) + r"\s*=", line):
            if not done:
                out.append(f"{var}={key}")
                done = True
        else:
            out.append(line)
    if not done:
        out.append(f"{var}={key}")
    tmp = ENV_FILE.with_name(".env.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write("\n".join(out) + "\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, ENV_FILE)
    os.environ[var] = key
    return {"set": True, "masked": _mask_key(key), "var": var}


@app.get("/api/can-undo")
def can_undo():
    return {"can_undo": _can_undo()}


@app.post("/api/undo-plan")
@_locked
def undo_plan():
    """Restore edit_plan.bak.json -> edit_plan.json and run the fast renderer."""
    if not _can_undo():
        raise HTTPException(400, "Geri alınacak bir şey yok / There is nothing to undo")
    if not PYTHON.exists():
        raise HTTPException(500, f"Python bulunamadı, kurulumu yinele: {PYTHON} / "
                            f"Python is missing, run the install again: {PYTHON}")
    if RUN.info()["status"] == "running":
        raise HTTPException(409, "Şu an bir iş çalışıyor, bitmesini bekle / A job is already running, wait for it")
    _need_free_outputs()
    os.replace(EDIT_PLAN_BAK, EDIT_PLAN)
    _start_process([str(PYTHON), "-u", "-c", RENDER_SNIPPET, "draft"], "rerender")
    return {"started": True, "can_undo": False, **RUN.info()}


@app.post("/api/step-back")
@_locked
def step_back():
    """Take back only the last edit. Nothing is rendered; returns the plan like /api/edit-plan."""
    _check_idle_and_plan()
    if not _can_step_back():
        raise HTTPException(400, "Geri alınacak bir değişiklik yok / There is no change to take back")
    _back_up_plan()
    tmp = EDIT_PLAN.with_suffix(".tmp")
    tmp.write_bytes(STEPS[-1][0])
    os.replace(tmp, EDIT_PLAN)
    STEPS.pop()
    return get_edit_plan()


@app.post("/api/rerender")
@_locked
def rerender(payload: dict = Body(...)):
    """Body: {"excluded": [scene_id, ...], "final": bool}. Runs ONLY the renderer stage."""
    final = bool(payload.get("final"))
    excluded = {str(x) for x in payload.get("excluded", [])}
    if not PYTHON.exists():
        raise HTTPException(500, f"Python bulunamadı, kurulumu yinele: {PYTHON} / "
                            f"Python is missing, run the install again: {PYTHON}")
    if not EDIT_PLAN.is_file() or not MEDIA_INDEX.is_file():
        raise HTTPException(400, "Henüz kurgu yok, önce taslak oluştur / No edit yet, generate a draft first")
    if RUN.info()["status"] == "running":
        raise HTTPException(409, "Şu an bir iş çalışıyor, bitmesini bekle / A job is already running, wait for it")
    _need_free_outputs()
    if excluded:
        try:
            plan = read_json(EDIT_PLAN)
        except (OSError, json.JSONDecodeError) as e:
            raise HTTPException(500, f"Kurgu dosyası okunamadı: {e} / "
                                f"The edit file (edit_plan.json) could not be read: {e}")
        known = {s.get("scene_id") for ch in plan.get("chapters", []) for s in ch.get("scenes", [])}
        missing = excluded - {str(k) for k in known}
        if missing == excluded:
            raise HTTPException(400, "Seçilen sahneler artık kurguda yok, sayfayı yenile / "
                                "The chosen scenes are no longer in the edit, refresh the page")
        chapters = []
        for ch in plan.get("chapters", []):
            ch["scenes"] = [s for s in ch.get("scenes", []) if str(s.get("scene_id")) not in excluded]
            if ch["scenes"]:
                chapters.append(ch)
        if not chapters:
            raise HTTPException(400, "Bütün sahneler çıkarılamaz, en az biri kalmalı / "
                                "Not every scene can be removed, keep at least one")
        plan["chapters"] = chapters
        _write_edit(plan)
    cmd = [str(PYTHON), "-u", "-c", RENDER_SNIPPET, "final" if final else "draft"]
    _start_process(cmd, "render_final" if final else "rerender")
    return {"started": True, "final": final, **RUN.info()}


# media_tagger only sends clips without tags (the first run may have had no API key yet)
RETRY_AI_BLOCKS = ("media_tagger", "ai_director", "renderer")


@app.post("/api/retry-ai-edit")
@_locked
def retry_ai_edit(payload: dict = Body(default={})):
    """"🔄 Retry AI Edit": re-run ONLY media_tagger -> ai_director -> renderer on the cached
    media_index.json (no proxies or transcription; existing tags are never rewritten). The current
    plan is backed up first, so Undo brings the previous (fallback) cut back."""
    if not PYTHON.exists():
        raise HTTPException(500, f"Python bulunamadı, kurulumu yinele: {PYTHON} / "
                            f"Python is missing, run the install again: {PYTHON}")
    if RUN.info()["status"] == "running":
        raise HTTPException(409, "Şu an bir iş çalışıyor, bitmesini bekle / A job is already running, wait for it")
    _need_free_outputs()
    clips = _read_or(MEDIA_INDEX, {}).get("clips") or {}
    if not clips:
        raise HTTPException(400, "Henüz çözümlenmiş klip yok, önce taslak oluştur / "
                                 "No analysed clips yet, generate a draft first")
    plan = _read_or(EDIT_PLAN, {}) if EDIT_PLAN.is_file() else {}
    mode = str(payload.get("mode") or plan.get("mode") or RUN.mode or "").strip()
    if not mode or "/" in mode or "\\" in mode or not (MODES_DIR / f"{mode}.json").is_file():
        raise HTTPException(400, f"Unknown mode: {mode!r}")
    if "ai_director" not in read_json(MODES_DIR / f"{mode}.json").get("pipeline", []):
        raise HTTPException(400, "Bu mod kurgu yapmıyor, yinelenecek bir AI kurgusu yok / "
                                 "This mode makes no edit, there is no AI edit to retry")
    if missing := [b for b in RETRY_AI_BLOCKS if not (ROOT / "blocks" / f"{b}.py").is_file()]:
        raise HTTPException(500, f"Missing block(s): {', '.join(missing)}")
    cmd = [str(PYTHON), "-u", "orchestrator.py", "--mode", mode, "--only", ",".join(RETRY_AI_BLOCKS),
           "--keep-ai-plan"]
    if RUN.input_folder and Path(RUN.input_folder).is_dir():
        cmd += ["--input", RUN.input_folder]
    if _note():
        cmd.append(f"--note={_note()}")
    _start_new_cut(cmd, "retry_ai", RUN.input_folder)
    return {"started": True, "mode": mode, **RUN.info()}


@app.post("/api/cancel")
def cancel_run():
    """Terminate the running job's whole process group (SIGTERM, then SIGKILL)."""
    with RUN.lock:
        proc = RUN.proc
        if RUN.status != "running" or proc is None:
            raise HTTPException(409, "Çalışan bir iş yok / There is no running job")
        RUN.cancelled = True
    _killpg(proc)
    try:
        proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        _killpg(proc, force=True)
    for _ in range(40):  # let the monitor thread finalize state
        if RUN.info()["status"] != "running":
            break
        time.sleep(0.05)
    return {"cancelled": True, **RUN.info()}


@app.get("/api/status")
async def get_status():  # async: polled every second, never queues behind busy worker threads
    return {**RUN.info(), "root": str(ROOT)}  # root: lets start.py recognise its own server


@app.get("/api/logs")
async def stream_logs(request: Request, since: int = 0):
    """Server-Sent Events: one `data:` message per log line, with heartbeats."""
    async def gen():
        cursor = since
        idle = 0
        while True:
            if await request.is_disconnected():
                return
            cursor, new, status = RUN.snapshot(cursor)
            for line in new:
                yield f"data: {json.dumps(line, ensure_ascii=False)}\n\n"
            if new:
                idle = 0
            else:
                idle += 1
                if idle % 20 == 0:  # ~every 10s keep connection alive
                    yield ": heartbeat\n\n"
            await asyncio.sleep(0.5)

    return StreamingResponse(
        gen(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/api/outputs")
def list_outputs():
    if not OUTPUTS_DIR.is_dir():
        return []
    items = []
    from blocks.publish_kit import final_is_old
    # older versions kept 4K chapters as chapter_XX.mp4 (manifest draft_mode false) until the next render
    final_chapters = _read_or(OUTPUTS_DIR / ".chapter_cache.json", {}).get("draft_mode") is False
    folder = _project_folder()
    slug = _slug(folder.name) if folder else ""
    for f in OUTPUTS_DIR.glob("*.mp4"):
        st = f.stat()
        final = f.name.endswith("_4k.mp4") or (final_chapters and f.name.startswith("chapter_"))
        items.append({"name": f.name, "size": st.st_size, "modified": st.st_mtime, "mtime": int(st.st_mtime),
                      "final": final, "old": f.name == "final_4k.mp4" and final_is_old(OUTPUTS_DIR), "download_name": f"{slug}_{f.name}" if slug else f.name})
    items.sort(key=lambda i: i["modified"], reverse=True)
    return items


def _ranged_response(path, request, media_type="video/mp4"):
    """Serve a file honoring HTTP Range (206 Partial Content)."""
    size = path.stat().st_size
    headers = {"Accept-Ranges": "bytes", "Cache-Control": "no-cache"}
    range_header = request.headers.get("range")

    if not range_header:
        headers["Content-Length"] = str(size)
        return StreamingResponse(_iter_file(path, 0, size - 1), media_type=media_type, headers=headers)

    try:
        unit, _, spec = range_header.partition("=")
        if unit.strip().lower() != "bytes" or "," in spec:
            raise ValueError
        start_s, _, end_s = spec.strip().partition("-")
        if start_s == "":  # suffix range: last N bytes
            length = int(end_s)
            start, end = max(size - length, 0), size - 1
        else:
            start = int(start_s)
            end = int(end_s) if end_s else size - 1
        end = min(end, size - 1)
        if start > end or start >= size:
            raise ValueError
    except ValueError:
        return JSONResponse(
            {"detail": "Range not satisfiable"}, status_code=416,
            headers={"Content-Range": f"bytes */{size}"},
        )

    headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    headers["Content-Length"] = str(end - start + 1)
    return StreamingResponse(
        _iter_file(path, start, end), status_code=206, media_type=media_type, headers=headers,
    )


@app.get("/api/video/{filename}")
def stream_video(filename: str, request: Request):
    return _ranged_response(safe_output(filename), request)


_TR_ASCII = str.maketrans({"ı": "i", "İ": "I", "ğ": "g", "Ğ": "G", "ş": "s", "Ş": "S", "ß": "ss"})


def _slug(name):
    """'Test Videolar/ Şubat' -> 'test_videolar_subat' (ASCII, safe in any header / filesystem)."""
    s = unicodedata.normalize("NFKD", str(name).translate(_TR_ASCII))
    s = s.encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "_", s).strip("_")[:60].strip("_")


def _known_folder():
    """The folder the current project was made from, or None (made by an older version)."""
    folder = RUN.info().get("input_folder") or _read_dict(WORKSPACE / PROJECT_META).get("input_folder")
    return Path(folder) if isinstance(folder, str) and folder else None


def _project_folder():
    """Input folder of the current project, else the common parent of the raw clips in
    media_index.json."""
    return _known_folder() or _common_folder(_clip_files(MEDIA_INDEX))


def _common_folder(clips):
    paths = [c.get("path") for c in clips.values() if c.get("path")]
    try:
        common = Path(os.path.commonpath(paths)) if paths else None
    except ValueError:  # mixed drives (Windows)
        return None
    return common.parent if common and len(paths) == 1 else common  # one clip: its own path


@app.get("/api/download/{filename}")
def download_video(filename: str):
    """Same file as /api/video/, but as an attachment named '<folder_slug>_<file>.mp4'
    (e.g. test_videolar_final_4k.mp4). Files on disk keep their fixed names."""
    path = safe_output(filename)
    folder = _project_folder()
    slug = _slug(folder.name) if folder else ""
    return FileResponse(path, media_type="video/mp4", filename=f"{slug}_{path.name}" if slug else path.name)


CLIP_EXTS = {".mp4", ".mov", ".m4v", ".mkv", ".webm"}  # never serve settings.json / .env as a "clip"


def _resolve_clip_file(clip_id):
    """clip_id -> playable file: proxy, else original; intro/outro from settings."""
    candidates = []
    if clip_id in ("intro", "outro"):
        candidates.append((_read_or(SETTINGS_FILE, {}).get(clip_id) or {}).get("file_path"))
    else:
        c = _clip_files(MEDIA_INDEX).get(clip_id)
        if c:
            candidates += [c.get("proxy_path"), c.get("path")]
    for cand in candidates:
        if cand:
            p = Path(cand).expanduser()
            if not p.is_absolute():
                p = ROOT / p
            if p.is_file() and p.suffix.lower() in CLIP_EXTS:
                return p
    raise HTTPException(404, "Klip dosyası bulunamadı, disk takılı mı? / "
                        "Clip file not found, is the drive connected?")


@app.get("/api/proxy/{clip_id}")
def stream_proxy(clip_id: str, request: Request):
    return _ranged_response(_resolve_clip_file(clip_id), request)


FRAME_SLOTS = threading.Semaphore(3)  # a long plan asks for dozens of frames at once


def _grab_frame(src, t, dst, look=""):
    """One small JPEG at `t` seconds, through the `look` filter. False when ffmpeg is missing or fails."""
    from blocks.color import frame_filter
    cmd = ["ffmpeg", "-nostdin", "-y", "-v", "error", "-ss", f"{t:.1f}", "-i", str(src), "-frames:v", "1",
           "-vf", frame_filter(src, "scale=320:180:force_original_aspect_ratio=increase,crop=320:180", look),
           "-q:v", "5", "-f", "image2", str(dst)]
    try:
        return subprocess.run(cmd, capture_output=True, timeout=30).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


@app.get("/api/frame/{clip_id}")
def clip_frame(clip_id: str, t: float = 0.0, look: str = "none"):
    """Scene card thumbnail, made once. Kept under proxies/ so the same cleanup removes it."""
    from blocks.renderer import LOOKS
    if look not in LOOKS:
        raise HTTPException(400, "Unknown look")
    if not 0 <= t < 1e6:  # also false for nan
        raise HTTPException(400, "Invalid time")
    src, t = _resolve_clip_file(clip_id), round(t, 1)
    folder = WORKSPACE / "proxies" / "frames"
    dst = folder / f"{clip_id}_{int(src.stat().st_mtime)}_{int(round(t * 10))}{'' if look == 'none' else '_' + look}.jpg"
    if not dst.is_file():
        folder.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_name(f"{dst.stem}.{threading.get_ident()}.tmp")
        with FRAME_SLOTS:
            ok = _grab_frame(src, t, tmp, LOOKS[look]["filter"]) and tmp.is_file()
        if not ok:
            tmp.unlink(missing_ok=True)
            raise HTTPException(404, "Bu anda görüntü karesi yok / There is no frame at this time")
        os.replace(tmp, dst)
    return FileResponse(dst, media_type="image/jpeg", headers={"Cache-Control": "no-cache"})


def _iter_file(path, start, end, chunk=1024 * 512):
    """The file is opened per chunk: a paused player would otherwise hold it, and Windows can
    neither move nor replace a held file. A file that changed in between ends the stream."""
    version = None
    while start <= end:
        try:
            with open(path, "rb") as f:
                st = os.fstat(f.fileno())
                if version not in (None, (st.st_size, st.st_mtime_ns)):
                    return
                version = (st.st_size, st.st_mtime_ns)
                f.seek(start)
                data = f.read(min(chunk, end - start + 1))
        except OSError:
            return
        if not data:
            return
        start += len(data)
        yield data



# --------------------------------------------------------------------------
# Phase 4B: Publish Kit & Reels (thin wrappers over blocks/publish_kit + reels_maker)
# --------------------------------------------------------------------------
THUMBS_DIR = OUTPUTS_DIR / "thumbnails"
REELS_DIR = OUTPUTS_DIR / "reels"
KIT_FILE = OUTPUTS_DIR / "publish_kit.json"
REELS_FILE = OUTPUTS_DIR / "reels_candidates.json"
KIT_LOCK = threading.Lock()     # one kit generation at a time
REELS_LOCK = threading.Lock()   # one reel suggest/render at a time
REELS_FILE_LOCK = threading.Lock()  # guards read-modify-write of reels_candidates.json
MEDIA_TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".mp4": "video/mp4"}


def _safe_media(folder, filename, exts):
    """Resolve a bare filename inside `folder` (no separators / traversal) or 404."""
    if (not filename or filename != Path(filename).name or "\\" in filename or filename.startswith(".")
            or Path(filename).suffix.lower() not in exts):
        raise HTTPException(404, "Dosya bulunamadı / File not found")
    base = folder.resolve()
    path = (folder / filename).resolve()
    if path.parent != base or not path.is_file():
        raise HTTPException(404, "Dosya bulunamadı / File not found")
    return path


@app.get("/api/like-paw")
def like_paw():
    """The animation of the cat_like effect, for the preview in Fine-Tune."""
    return FileResponse(_safe_media(ROOT / "assets" / "mascot", "like.apng", (".apng",)), media_type="image/apng")


@app.get("/api/outputs/thumbnails/{filename}")
def get_thumbnail(filename: str):
    path = _safe_media(THUMBS_DIR, filename, (".jpg", ".jpeg", ".png"))
    return FileResponse(path, media_type=MEDIA_TYPES[path.suffix.lower()], headers={"Cache-Control": "no-cache"})


@app.get("/api/outputs/reels/{filename}")
def get_reel_file(filename: str, request: Request):
    path = _safe_media(REELS_DIR, filename, (".mp4",))
    return _ranged_response(path, request)  # honors HTTP Range -> seekable <video>


def _need_free_outputs():
    """Renders rewrite outputs/: refuse while a reel or publish-kit job is still reading it."""
    if KIT_LOCK.locked() or REELS_LOCK.locked():
        raise HTTPException(409, "Reels ya da yayın paketinde bir iş sürüyor (altyazı çevirisi de olabilir), bitmesini bekle / "
                                 "A Reels or publish-kit job is running (maybe the subtitles), wait for it")


def _need_idle():
    if RUN.info()["status"] == "running":
        raise HTTPException(409, "Bir taslak/render işi çalışıyor, bitmesini bekle / "
                            "A pipeline job is running, wait for it")


def _enrich_kit(kit):
    from blocks.publish_kit import thumb_name
    thumbs = []
    for th in kit.get("thumbnails") or []:
        name = thumb_name(th)
        f = THUMBS_DIR / name
        if name and f.is_file():
            thumbs.append({**th, "name": name, "url": f"/api/outputs/thumbnails/{name}?t={int(f.stat().st_mtime)}"})
    kit["thumbnails"] = thumbs
    designed = []
    for d in kit.get("designed_thumbnails") or []:
        name = thumb_name(d)
        f = THUMBS_DIR / name
        if name and f.is_file():
            designed.append({**d, "name": name, "url": f"/api/outputs/thumbnails/{name}?t={int(f.stat().st_mtime)}"})
    kit["designed_thumbnails"] = designed
    return kit


@app.get("/api/publish-kit")
def get_publish_kit():
    if not KIT_FILE.is_file():
        return {"exists": False}
    try:
        kit = read_json(KIT_FILE)
    except (OSError, json.JSONDecodeError) as e:
        raise HTTPException(500, f"Yayın paketi dosyası okunamadı: {e} / The publish kit file could not be read: {e}")
    from blocks.publish_kit import kit_is_old
    return {"exists": True, **_enrich_kit(kit), "old": kit_is_old(WORKSPACE, _read_or(SETTINGS_FILE, {}), kit)}


@app.get("/api/captions")
def get_captions():
    """Subtitle file of the whole video for YouTube: {filename, text, stale}. stale = the plan
    was edited after the last render of the draft or the 4K, so the times belong to the next video."""
    from blocks import publish_kit, reels_maker
    settings = _read_or(SETTINGS_FILE, {})
    return _captions(settings, publish_kit.primary_language(settings),
                     lambda: reels_maker.video_captions(WORKSPACE, settings))


@app.post("/api/captions/translate")
def translate_captions():
    """The same file in English, plus `missing`: sentences the AI did not translate."""
    from blocks import publish_kit
    settings, missing = _read_or(SETTINGS_FILE, {}), 0

    def make():
        nonlocal missing
        text, missing = publish_kit.translated_captions(WORKSPACE, settings, "en")
        return text
    if not KIT_LOCK.acquire(blocking=False):
        raise HTTPException(409, "Yayın paketinde bir iş sürüyor (kapak, altyazı çevirisi ya da paket), bitmesini bekle / "
                                 "The publish kit is busy (cover, subtitles or the kit), wait for it")
    try:
        return {**_captions(settings, "en", make), "missing": missing}
    except HTTPException:
        raise
    except Exception as e:
        if "API_KEY missing" in str(e):
            raise HTTPException(400, "Çeviri için Gemini anahtarı gerekiyor, Ayarlar'dan gir / "
                                "Translating needs a Gemini key, add it in Settings")
        raise HTTPException(502, f"Altyazı çevrilemedi, biraz sonra yeniden dene: {str(e)[:200]} / "
                            f"The subtitles could not be translated, try again later: {str(e)[:200]}")
    finally:
        KIT_LOCK.release()


def _captions(settings, lang, make):
    from blocks import publish_kit
    try:
        text = make()
        plan = read_json(WORKSPACE / "edit_plan.json")
    except FileNotFoundError as e:
        raise HTTPException(400, f"Önce bir taslak oluştur / Generate a draft first: {e}")
    timeline = publish_kit.build_timeline(plan, settings)
    video, notes = publish_kit.kit_video(WORKSPACE, timeline)  # notes: the 4K belongs to another cut
    stale = bool(notes or publish_kit.sync_notes(timeline, video, publish_kit.ffprobe_duration(video)
                                        if video.is_file() else None))
    folder = _project_folder()
    slug = _slug(folder.name) if folder else ""
    return {"filename": f"{slug or 'video'}_{lang}.srt", "text": text, "stale": stale}


@app.post("/api/publish-kit/description")
def save_description(payload: dict = Body(...)):
    """Body: {text, generated_at}. Keeps the description as the user rewrote it in the box."""
    from blocks import publish_kit
    with KIT_LOCK:
        if not KIT_FILE.is_file() or _read_or(KIT_FILE, {}).get("generated_at") != payload.get("generated_at"):
            raise HTTPException(409, "Yayın paketi bu arada değişti; sayfayı yenile / "
                                "The publish kit has changed meanwhile; reload the page")
        publish_kit._update_kit(WORKSPACE, lambda kit: kit.update(
            description=str(payload.get("text") or "")[:20000], description_edited=True))
    return {"ok": True}


@app.post("/api/publish-kit/generate")
def generate_publish_kit_route():
    """Runs blocks.publish_kit in the worker threadpool (event loop stays free)."""
    _need_idle()
    if not KIT_LOCK.acquire(blocking=False):
        raise HTTPException(409, "Yayın paketinde bir iş sürüyor (kapak, altyazı çevirisi ya da paket), bitmesini bekle / "
                                 "The publish kit is busy (cover, subtitles or the kit), wait for it")
    try:
        from blocks import publish_kit
        publish_kit.generate_publish_kit(WORKSPACE, _read_or(SETTINGS_FILE, {}))
    except FileNotFoundError as e:
        raise HTTPException(400, f"Önce bir taslak oluştur / Generate a draft first: {e}")
    except Exception as e:
        raise HTTPException(500, f"Yayın paketi oluşturulamadı: {e} / The publish kit could not be made here: {e}")
    finally:
        KIT_LOCK.release()
    return get_publish_kit()


def _file_info(f):
    st = f.stat()
    return {"url": f"/api/outputs/reels/{f.name}?t={int(st.st_mtime)}", "mtime": int(st.st_mtime), "size": st.st_size}


def _reel_stem(cid):
    return re.sub(r"[^\w.-]+", "_", str(cid)).strip("._") or "reel"  # same rule as render_reel


def _epoch(iso):
    try:
        return datetime.fromisoformat(str(iso)).timestamp()
    except (TypeError, ValueError):
        return None


def _enrich_reels(data):
    generated = _epoch(data.get("generated_at"))
    for c in data.get("candidates", []):
        stem = _reel_stem(c.get("id"))
        pv, fn = REELS_DIR / f"{stem}_preview.mp4", REELS_DIR / f"{stem}.mp4"
        # a render older than its candidate belongs to a previous suggestion with the same id
        born = _epoch(c.get("created_at")) or generated
        for key, f in (("preview", pv), ("final", fn)):
            fresh = f.is_file() and (born is None or f.stat().st_mtime >= born - 1)
            info = _file_info(f) if fresh else None
            c[f"{key}_url"] = info["url"] if info else None
            c[f"{key}_mtime"] = info["mtime"] if info else None
            c[f"{key}_size"] = info["size"] if info else None
        if c.get("subtitle_cues") is None:
            c["subtitle_cues"] = []
        c["hook_banner"] = c.get("hook_banner") or ""
        c["framing"] = c.get("framing") or "crop"
    return data


@app.get("/api/reels")
def get_reels():
    if not REELS_FILE.is_file():
        return {"exists": False, "candidates": []}
    try:
        data = read_json(REELS_FILE)
    except (OSError, json.JSONDecodeError) as e:
        raise HTTPException(500, f"Reels önerileri dosyası okunamadı: {e} / "
                            f"The reels suggestions could not be read: {e}")
    return {"exists": True, **_enrich_reels(data)}


@app.post("/api/reels/suggest")
def suggest_reels_route():
    _need_idle()
    if not REELS_LOCK.acquire(blocking=False):
        raise HTTPException(409, "Başka bir reels işi çalışıyor / Another reels job is running")
    try:
        from blocks import reels_maker
        with REELS_FILE_LOCK:
            res = reels_maker.suggest_reels(WORKSPACE, _read_or(SETTINGS_FILE, {}))
        # candidates carried over from the previous list (they have created_at) keep their previews
        removed = _clear_stale_previews({c.get("id") for c in res.get("candidates", [])
                                         if c.get("created_at")})
    except FileNotFoundError as e:
        raise HTTPException(400, f"Önce bir taslak oluştur / Generate a draft first: {e}")
    except Exception as e:
        raise HTTPException(500, f"Reels önerileri hazırlanamadı: {e} / The reels suggestions could not be made: {e}")
    finally:
        REELS_LOCK.release()
    return {**get_reels(), "stale_previews_removed": removed}


STALE_PREVIEW_RE = re.compile(r"^reel_\d+_preview\.(mp4|ass|srt)$")  # never reel_custom_*


def _clear_stale_previews(keep=()):
    """Fresh suggestions may reuse a free reel_NN id: delete old preview renders (+ .ass/.srt
    sidecars) so no candidate shows a video of a different clip. Previews of the candidate ids
    in `keep`, manual reel_custom_* files and final renders are left alone."""
    removed = 0
    if REELS_DIR.is_dir():
        for f in REELS_DIR.iterdir():
            if f.is_file() and STALE_PREVIEW_RE.match(f.name) \
                    and f.name.split("_preview.")[0] not in keep:
                try:
                    f.unlink()
                    removed += f.suffix == ".mp4"
                except OSError:
                    pass
    return removed


MANUAL_MIN_SEC, MANUAL_SOFT_MAX_SEC = 3.0, 60.0


def _is_manual(c):
    return c.get("source") == "manual" or str(c.get("id", "")).startswith("reel_custom_")


def _shows(plan_file, a, b, wanted):
    """Does [a, b) of a video made from this plan show the `wanted` footage? True when unknown."""
    from blocks.publish_kit import same_footage
    found = _footage(plan_file, a, b)
    return found is None or wanted is None or same_footage(found, wanted)


def _footage(plan_file, a, b):
    from blocks.publish_kit import build_timeline, footage
    try:
        return footage(build_timeline(_read_dict(plan_file), _read_or(SETTINGS_FILE, {})), a, b)
    except (KeyError, TypeError, ValueError, AttributeError):  # a plan written by hand
        return None


@app.post("/api/reels/custom")
def add_custom_reel(payload: dict = Body(...)):
    """Body: {start_sec, end_sec, title?}. Adds a manual reel candidate (In/Out marker on the
    main preview player) with auto-extracted editable subtitle cues."""
    _need_idle()
    try:
        a, b = float(payload.get("start_sec")), float(payload.get("end_sec"))
    except (TypeError, ValueError):
        raise HTTPException(400, "start_sec / end_sec gerekli / required (seconds)")
    if not (a == a and b == b) or a < 0:  # NaN / negative
        raise HTTPException(400, "Geçersiz zaman / Invalid time")
    if b <= a:
        raise HTTPException(400, "Bitiş başlangıçtan sonra olmalı / end_sec must be after start_sec")
    if b - a < MANUAL_MIN_SEC:
        raise HTTPException(400, f"Kesit en az {MANUAL_MIN_SEC:.0f} sn olmalı / Clip must be at least "
                                 f"{MANUAL_MIN_SEC:.0f}s (got {b - a:.1f}s)")
    if not EDIT_PLAN.is_file():
        raise HTTPException(400, "Önce bir taslak oluştur / Generate a draft first")
    from blocks import reels_maker
    from blocks.publish_kit import ffprobe_duration, fmt_ts
    settings = _read_or(SETTINGS_FILE, {})
    src, _ = reels_maker.reel_source(WORKSPACE, "preview")
    total = ffprobe_duration(src) if src.is_file() else None
    if total and a >= total - MANUAL_MIN_SEC:
        raise HTTPException(400, f"Başlangıç videonun sonunda / Start is past the end of the video ({total:.1f}s)")
    if total and b > total:
        b = total  # marked on the last frame: clamp
    if not _shows(EDIT_PLAN, a, b, _footage(_shown_plan(), a, b)):  # marked on a video the plan has moved on from
        raise HTTPException(409, "Bu kesitin yeri, henüz renderlanmamış değişikliklerle kaydı: önce Değişiklikleri Renderla'ya bas, "
                            "sonra kesiti yeniden seç / Edits that are not rendered yet moved this part: press Render Changes "
                            "first, then mark the cut again")
    warnings = []
    try:
        win = reels_maker.clean_reel_window(WORKSPACE, a, b, settings, min_sec=MANUAL_MIN_SEC)
        a, b = win["start_sec"], win["end_sec"]
        cues = reels_maker.extract_reel_cues(WORKSPACE, a, b, settings)
    except FileNotFoundError as e:
        raise HTTPException(400, f"Önce bir taslak oluştur / Generate a draft first: {e}")
    except Exception as e:
        raise HTTPException(500, f"Reels kesiti oluşturulamadı / Could not create reel: {e}")
    if win["trimmed_lead"] or win["trimmed_tail"]:
        warnings.append({"code": "broll_trimmed", "lead": win["trimmed_lead"], "tail": win["trimmed_tail"]})
    if win["broll_inside"]:
        warnings.append({"code": "broll_inside", "spans": win["broll_inside"]})
    dur = b - a
    if b - a < MANUAL_MIN_SEC:  # clamped to the video end
        raise HTTPException(400, f"Kesit en az {MANUAL_MIN_SEC:.0f} sn olmalı / "
                            f"Clip must be at least {MANUAL_MIN_SEC:.0f}s")
    if dur > MANUAL_SOFT_MAX_SEC:
        warnings.append({"code": "long", "sec": round(dur, 1)})
    text = " ".join(c["text"] for c in cues).strip()
    title = " ".join(str(payload.get("title") or "").split())[:80]
    first = re.split(r"(?<=[.!?…])\s+", text)[0] if text else ""
    with REELS_FILE_LOCK:
        data = _read_or(REELS_FILE, None) if REELS_FILE.is_file() else None
        if not isinstance(data, dict) or not isinstance(data.get("candidates"), list):
            data = {"status": "manual", "model": None, "candidates": [], "notes": []}
        nums = [int(m.group(1)) for c in data["candidates"]
                if (m := re.match(r"^reel_custom_(\d+)$", str(c.get("id", ""))))]
        cid = f"reel_custom_{max(nums, default=0) + 1:02d}"
        cand = {
            "id": cid, "title": title or " ".join(first.split()[:8]).rstrip(",;:") or f"{fmt_ts(a)}–{fmt_ts(b)}",
            "hook": first, "reason": "", "score": None, "vibe_tags": ["#manuel"],
            "start_sec": round(a, 2), "end_sec": round(b, 2), "duration_sec": round(dur, 2),
            "start_ts": fmt_ts(a), "end_ts": fmt_ts(b),
            "footage": _footage(EDIT_PLAN, round(a, 2), round(b, 2)),
            "recommended_framing": "crop", "framing": "crop",
            "transcript_excerpt": text[:320], "source": "manual",
            "subtitle_cues": cues, "cues_edited": False,
            "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        cand["hook_banner"] = reels_maker.fallback_hook_banner(
            {**cand, "title": title or first, "vibe_tags": []})
        if win["broll_inside"]:
            cand["broll_inside"] = win["broll_inside"]
        data["candidates"].append(cand)
        _write_json(REELS_FILE, data)
    out = next(c for c in _enrich_reels({"candidates": [dict(cand)]})["candidates"])
    return {"ok": True, "candidate": out, "warnings": warnings}


@app.delete("/api/reels/{candidate_id}")
def delete_reel(candidate_id: str):
    """Delete a candidate and its preview/final renders (+ .ass/.srt sidecars). Any candidate:
    edited and rendered ones survive a re-suggest, so this is the only way to drop them."""
    if not re.fullmatch(r"[\w.-]+", candidate_id):
        raise HTTPException(400, "Geçersiz aday / Invalid candidate id")
    if not REELS_LOCK.acquire(blocking=False):
        raise HTTPException(409, "Başka bir reels işi çalışıyor / Another reels job is running")
    try:
        with REELS_FILE_LOCK:
            if not REELS_FILE.is_file():
                raise HTTPException(404, f"Aday bulunamadı / Candidate not found: {candidate_id}")
            data = read_json(REELS_FILE)
            c = next((x for x in data.get("candidates", []) if x.get("id") == candidate_id), None)
            if c is None:
                raise HTTPException(404, f"Aday bulunamadı / Candidate not found: {candidate_id}")
            data["candidates"] = [x for x in data["candidates"] if x is not c]
            _write_json(REELS_FILE, data)
        stem, removed = _reel_stem(candidate_id), 0
        for name in (f"{stem}{sfx}{ext}" for sfx in ("", "_preview") for ext in (".mp4", ".ass", ".srt")):
            f = REELS_DIR / name
            if f.is_file():
                try:
                    f.unlink()
                    removed += 1
                except OSError:
                    pass
    finally:
        REELS_LOCK.release()
    return {"ok": True, "deleted": candidate_id, "files_removed": removed}


def _save_reel_edits(cid, cues=None, hook_banner=None, framing=None):
    """Persist user edits into the candidate entry of reels_candidates.json."""
    from blocks import reels_maker
    with REELS_FILE_LOCK:
        if not REELS_FILE.is_file():
            raise HTTPException(404, "Henüz reels adayı yok / No reel candidates yet")
        try:
            if isinstance(cues, list):
                reels_maker.save_reel_cues(WORKSPACE, cid, [
                    {"start": float(c["start"]), "end": float(c["end"]), "text": str(c.get("text", ""))}
                    for c in cues if isinstance(c, dict)])
        except StopIteration:
            raise HTTPException(404, f"Aday bulunamadı / Candidate not found: {cid}")
        except (KeyError, TypeError, ValueError):
            raise HTTPException(400, "Geçersiz altyazı satırı / Invalid subtitle cue")
        data = read_json(REELS_FILE)
        c = next((x for x in data.get("candidates", []) if x.get("id") == cid), None)
        if c is None:
            raise HTTPException(404, f"Aday bulunamadı / Candidate not found: {cid}")
        if hook_banner is not None:
            c["hook_banner"] = str(hook_banner).strip()
        if framing in ("crop", "blur_fill"):
            c["framing"] = framing
        _write_json(REELS_FILE, data)
        return c


@app.post("/api/reels/cues")
def save_reel_cues_route(payload: dict = Body(...)):
    """Body: {candidate_id, subtitle_cues?, hook_banner?, framing?}."""
    cid = str(payload.get("candidate_id", ""))
    if not cid:
        raise HTTPException(400, "candidate_id required")
    c = _save_reel_edits(cid, payload.get("subtitle_cues"), payload.get("hook_banner"), payload.get("framing"))
    return {"ok": True, "candidate_id": cid, "subtitle_cues": c.get("subtitle_cues") or [],
            "hook_banner": c.get("hook_banner", ""), "framing": c.get("framing", "crop")}


@app.post("/api/reels/render")
def render_reel_route(payload: dict = Body(...)):
    """Body: {candidate_id, quality, framing, burn_subtitles, banner_text, custom_cues?}."""
    _need_idle()
    cid = str(payload.get("candidate_id", ""))
    quality = payload.get("quality", "final")
    framing = payload.get("framing", "crop")
    if quality not in ("preview", "final"):
        raise HTTPException(400, "quality must be 'preview' or 'final'")
    if framing not in ("crop", "blur_fill"):
        raise HTTPException(400, "framing must be 'crop' or 'blur_fill'")
    banner = str(payload.get("banner_text") or "").strip()
    banner_duration = payload.get("banner_duration", "full")
    if banner_duration not in ("full", "intro"):
        raise HTTPException(400, "banner_duration must be 'full' or 'intro'")
    old = next((c for c in _read_or(REELS_FILE, {}).get("candidates", []) if c.get("id") == cid), {})
    if old.get("footage"):  # (missing in lists of older versions)
        from blocks import reels_maker
        a, b = old["start_sec"], old["end_sec"]
        src, _ = reels_maker.reel_source(WORKSPACE, quality)  # the draft and the 4K may come from different plans
        plan_file = OUTPUTS_DIR / PLAN_4K if src.name == "final_4k.mp4" else _shown_plan()
        # no plan, or one older than the 4K (made from the command line): what it shows is unknown
        known = plan_file.is_file() and (plan_file.name != PLAN_4K or plan_file.stat().st_mtime >= src.stat().st_mtime)
        if not _shows(plan_file, a, b, old["footage"] if known else None):  # its place in the video now shows something else
            raise HTTPException(409, "Bu Reel, videonun henüz renderlanmamış yeni haline göre: önce Değişiklikleri Renderla'ya bas / "
                                     "This Reel fits the edit that is not rendered yet: press Render Changes first"
                                if _shows(EDIT_PLAN, a, b, old["footage"]) else
                                "Kurgu değişti, bu Reel'in yerinde artık başka görüntü var: yeniden öneri al ya da kesiti yeniden seç / "
                                "The edit changed and this Reel's place now shows other footage: get new suggestions or mark the cut again")
    cues = payload.get("custom_cues")
    cand = _save_reel_edits(cid, cues if isinstance(cues, list) else None, banner, framing)
    if not REELS_LOCK.acquire(blocking=False):
        raise HTTPException(409, "Başka bir reels işi çalışıyor / Another reels job is running")
    try:
        from blocks import reels_maker
        res = reels_maker.render_reel(
            WORKSPACE, cand["start_sec"], cand["end_sec"], cid, framing=framing,
            burn_subtitles=bool(payload.get("burn_subtitles", True)), settings=_read_or(SETTINGS_FILE, {}),
            quality=quality, custom_cues=cand.get("subtitle_cues") or None, banner_text=banner,
            banner_duration=banner_duration)
    except Exception as e:
        raise HTTPException(500, f"Reel hazırlanamadı, yeniden dene: {e} / "
                            f"The reel could not be rendered, try again: {e}")
    finally:
        REELS_LOCK.release()
    if not res.get("ok"):
        raise HTTPException(500, res.get("error") or "Reel render failed")
    f = Path(res["path"])
    return {"ok": True, "video_url": f"/api/outputs/reels/{f.name}?t={int(f.stat().st_mtime)}",
            "quality": res.get("quality", quality), "duration_sec": res.get("duration_sec"),
            "warning": " · ".join(res.get("warnings") or []) or None}


@app.post("/api/publish-kit/capture-frame")
def capture_frame_route(payload: dict = Body(...)):
    """Body: {timestamp_sec}. Grabs the exact paused frame into the Publish Kit thumbnails."""
    try:
        ts = float(payload.get("timestamp_sec"))
    except (TypeError, ValueError):
        raise HTTPException(400, "timestamp_sec required / geçersiz zaman")
    try:
        from blocks import publish_kit
        with KIT_LOCK:  # serialised with kit generation: both rewrite publish_kit.json
            res = publish_kit.capture_thumbnail_frame(WORKSPACE, ts)
    except Exception as e:
        raise HTTPException(500, f"Kare yakalanamadı / Capture failed: {e}")
    if not res.get("ok"):
        raise HTTPException(400, res.get("error") or "Capture failed")
    return {"ok": True, "name": res.get("name"), "timestamp": res.get("timestamp"),
            "url": f"/api/outputs/thumbnails/{res.get('name')}?t={int(time.time())}"}


@app.post("/api/publish-kit/design-thumbnail")
def design_thumbnail_route(payload: dict = Body(...)):
    """Body: {frame_filename, overlay_text, mode?}. May take a while with AI mode (threadpool)."""
    frame = str(payload.get("frame_filename") or "")
    mode = payload.get("mode") or None
    if mode not in (None, "ai_design", "local_styled", "raw"):
        raise HTTPException(400, "mode must be ai_design, local_styled or raw")
    if not frame:
        raise HTTPException(400, "frame_filename required")
    try:
        from blocks import publish_kit
        with KIT_LOCK:
            res = publish_kit.design_thumbnail(WORKSPACE, frame, payload.get("overlay_text") or "", mode,
                                               settings=_read_or(SETTINGS_FILE, {}))
    except Exception as e:
        raise HTTPException(500, f"Kapak tasarlanamadı / Design failed: {e}")
    if not res.get("ok"):
        raise HTTPException(400, res.get("error") or "Design failed")
    name = Path(str(res.get("path", ""))).name
    return {"ok": True, "name": name, "url": f"/api/outputs/thumbnails/{name}?t={int(time.time())}",
            "mode_used": res.get("mode_used"), "mode_requested": res.get("mode_requested"),
            "fallback_note": res.get("fallback_note"), "overlay_text": res.get("overlay_text")}


MEME_IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp")
MEME_AUDIO_EXTS = (".mp3", ".wav", ".m4a")  # sound effects (mixed over the scene audio)
MEME_EXTS = (".mp4", ".mov", ".webm", ".gif") + MEME_IMAGE_EXTS + MEME_AUDIO_EXTS
MEME_MEDIA = {".mp4": "video/mp4", ".mov": "video/quicktime", ".webm": "video/webm", ".gif": "image/gif",
              ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp",
              ".mp3": "audio/mpeg", ".wav": "audio/wav", ".m4a": "audio/mp4"}
MEMES_LOCK = threading.Lock()


def _memes_payload(items):
    from urllib.parse import quote
    return {"memes": [{**m, "url": "/api/memes/file/" + quote(m["name"])} for m in items],
            "folder": MEME_REL}


@app.get("/api/memes")
def get_memes():
    from blocks import meme_library
    try:
        return _memes_payload(meme_library.list_memes(ROOT, WORKSPACE))
    except Exception as e:
        raise HTTPException(500, f"Meme klasörü okunamadı: {e} / The folder of the memes could not be read: {e}")


@app.get("/api/memes/file/{filename}")
def get_meme_file(filename: str, request: Request):
    path = _safe_media(ROOT / MEME_REL, filename, MEME_EXTS)
    return _ranged_response(path, request, MEME_MEDIA.get(path.suffix.lower(), "application/octet-stream"))


@app.post("/api/memes/index")
def index_memes_route():
    from blocks import meme_library
    if not MEMES_LOCK.acquire(blocking=False):
        raise HTTPException(409, "Meme listesi zaten hazırlanıyor / The memes are already being indexed")
    try:
        items = meme_library.index_memes(ROOT, WORKSPACE, _read_or(SETTINGS_FILE, {}))
        return _memes_payload(items)
    except Exception as e:
        raise HTTPException(500, f"Meme listesi hazırlanamadı: {e} / The list of memes could not be prepared: {e}")
    finally:
        MEMES_LOCK.release()


@app.post("/api/memes/open-folder")
def open_memes_folder():
    from blocks import meme_library
    folder = meme_library.ensure_meme_folder(ROOT)
    try:
        if sys.platform == "darwin":
            subprocess.Popen(["open", str(folder)])
        elif IS_WIN:
            os.startfile(str(folder))  # noqa: S606 (Windows only)
        else:
            subprocess.Popen(["xdg-open", str(folder)])
    except (OSError, AttributeError) as e:
        raise HTTPException(500, f"Klasör açılamadı: {e} / The folder could not be opened on this computer: {e}")
    return {"opened": str(folder)}


@app.post("/api/pick-folder")
def pick_folder(payload: dict = Body(default={})):
    """Open a native folder picker on the server machine (UI runs locally)."""
    lang = str((payload or {}).get("lang", "tr"))
    broll = bool((payload or {}).get("broll"))
    prompt = (("Ortak B-roll klasörünü seç" if broll else "Girdi klasörünü seç") if lang == "tr"
              else ("Choose the shared B-roll folder" if broll else "Choose the input folder"))
    if sys.platform == "darwin":
        script = f'POSIX path of (choose folder with prompt "{prompt}")'
        try:
            r = subprocess.run(["osascript", "-e", script], capture_output=True, encoding="utf-8", errors="replace", timeout=600)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise HTTPException(500, f"Klasör seçme penceresi açılamadı, yolu elle yaz: {e} / "
                                f"The folder window could not be opened, type the path: {e}")
        if r.returncode != 0:
            if "-128" in r.stderr or "cancel" in r.stderr.lower():
                return {"cancelled": True, "path": ""}
            raise HTTPException(500, f"Klasör seçme penceresi açılamadı, yolu elle yaz: {r.stderr.strip()} / "
                                f"The folder window could not be opened, type the path: {r.stderr.strip()}")
        path = r.stdout.strip()
        if len(path) > 1:
            path = path.rstrip("/")
        return {"cancelled": not path, "path": path}
    # Windows/Linux: tkinter fallback, run in a subprocess (Tk needs its own main thread)
    code = (
        "import sys\n"
        "try:\n"
        "    import tkinter\n"
        "    from tkinter import filedialog\n"
        "except Exception:\n"
        "    sys.exit(3)\n"
        "r = tkinter.Tk(); r.withdraw()\n"
        "try: r.attributes('-topmost', True)\n"
        "except Exception: pass\n"
        "print(filedialog.askdirectory(title=sys.argv[1]) or '')\n"
    )
    try:
        r = subprocess.run([sys.executable, "-c", code, prompt], capture_output=True, timeout=600,
                           encoding="utf-8", errors="replace",  # the child prints the chosen path
                           env={**os.environ, "PYTHONUTF8": "1"})
    except (OSError, subprocess.TimeoutExpired) as e:
        raise HTTPException(500, f"Klasör seçme penceresi açılamadı, yolu elle yaz: {e} / "
                            f"The folder window could not be opened, type the path: {e}")
    if r.returncode == 3:
        raise HTTPException(501, "Klasör seçme penceresi bu bilgisayarda açılamıyor, yolu elle yaz / "
                            "The folder window is not available here, type the path")
    if r.returncode != 0:
        raise HTTPException(500, f"Klasör seçme penceresi açılamadı, yolu elle yaz: {r.stderr.strip()} / "
                            f"The folder window could not be opened, type the path: {r.stderr.strip()}")
    path = r.stdout.strip()
    return {"cancelled": not path, "path": path}


@app.post("/api/reveal-output")
def reveal_output(payload: dict = Body(...)):
    """Body: {name}. Opens the file manager with workspace/outputs/<name> selected (macOS
    `open -R`, Windows `explorer /select,`, Linux: the containing folder via xdg-open).
    Nothing is copied: the file stays in its output folder."""
    path = safe_output(str((payload or {}).get("name", "")))
    try:
        if sys.platform == "darwin":
            subprocess.Popen(["open", "-R", str(path)])
        elif IS_WIN:
            subprocess.Popen(["explorer", f"/select,{path}"])
        else:
            subprocess.Popen(["xdg-open", str(path.parent)])
    except OSError as e:
        raise HTTPException(500, f"Klasör açılamadı: {e} / The folder could not be opened on this computer: {e}")
    folder = _project_folder()
    slug = _slug(folder.name) if folder else ""
    return {"revealed": str(path), "download_name": f"{slug}_{path.name}" if slug else path.name}


@app.post("/api/open-outputs")
def open_outputs():
    OUTPUTS_DIR.mkdir(parents=True, exist_ok=True)
    try:
        if sys.platform == "darwin":
            subprocess.Popen(["open", str(OUTPUTS_DIR)])
        elif IS_WIN:
            os.startfile(str(OUTPUTS_DIR))  # noqa: S606 (Windows only)
        else:
            subprocess.Popen(["xdg-open", str(OUTPUTS_DIR)])
    except (OSError, AttributeError) as e:
        raise HTTPException(500, f"Klasör açılamadı: {e} / The folder could not be opened on this computer: {e}")
    return {"opened": str(OUTPUTS_DIR)}


# --------------------------------------------------------------------------
# New Project: put the finished project away so the next folder starts clean
# --------------------------------------------------------------------------
# Nothing the user paid for (encode time, API tokens, render time) is deleted:
# - plan, index and renders MOVE to workspace/archive/<folder>_<time>/
# - proxies stay where they are (their names are already unique per source file)
# - per-clip analysis (tags, transcripts) goes to the cross-project clip cache, so a later
#   run on the same footage finds it again (blocks/proxy_maker.py: load_clip_cache)
# Library-level caches (memes_index.json, music_analysis.json), raw footage, settings.json,
# assets/ and playbooks are never touched. Disk space is freed only by /api/cache/clear.
ARCHIVE_ITEMS = ("media_index.json", "edit_plan.json", "edit_plan.bak.json", "key_shots.json",
                 "audio_plan.json", "last_run.log", "outputs", RENDERED_PLAN, PROJECT_META)
IN_USE_TR = ("Bir dosya kullanımda olabilir: sayfayı yenile, videoyu açan başka program varsa kapat, "
             "sonra tekrar dene.")
IN_USE_EN = "A file may be in use: reload the page, close any other program showing the video, then try again."
TEMP_DIRS = ("tmp_fx_preview",)  # throwaway effect previews: safe to delete


def _tree_size(p):
    try:
        if p.is_symlink() or p.is_file():
            return 1, p.lstat().st_size
        n, b, todo = 0, 0, [p]
        while todo:
            with os.scandir(todo.pop()) as entries:  # fast with thousands of files; links not followed
                for e in entries:
                    if e.is_dir(follow_symlinks=False):
                        if not getattr(e, "is_junction", bool)():  # Python 3.12+, Windows
                            todo.append(e.path)
                    elif e.is_file(follow_symlinks=False):
                        n, b = n + 1, b + e.stat(follow_symlinks=False).st_size
        return n, b
    except OSError:
        return 0, 0


def _new_archive_dir():
    """workspace/archive/<project folder slug>_<timestamp>, never an existing folder."""
    folder = _project_folder()
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    base = "_".join(x for x in (_slug(folder.name) if folder else "", stamp) if x)
    path, n = WORKSPACE / "archive" / base, 1
    while path.exists():
        n += 1
        path = WORKSPACE / "archive" / f"{base}_{n}"
    return path


def _read_dict(path):
    try:
        data = read_json(path)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_project_meta(archive, folder):
    """project.json travels with the project: complete it for the time in the archive."""
    meta = {**_read_dict(archive / PROJECT_META), "look": _look(),
            "input_folder": str(folder) if folder else None}
    try:
        _write_json(archive / PROJECT_META, meta)
    except OSError as e:  # optional data: the project itself is already safe
        print(f"[ui] {PROJECT_META} not written: {e}")


@contextlib.contextmanager
def _project_locks():
    """Idle and no kit / reels / memes job: workspace/ may be swapped."""
    _need_idle()
    locks = [lk for lk in (KIT_LOCK, REELS_LOCK, MEMES_LOCK, REELS_FILE_LOCK) if lk.acquire(blocking=False)]
    try:
        if len(locks) != 4:
            raise HTTPException(409, "Başka bir iş çalışıyor, bitmesini bekle / Another job is running, wait for it")
        yield
    finally:
        for lk in locks:
            lk.release()


def _current_items(input_folder=None):
    """(items of the current project, temp dirs, skipped names) in workspace/."""
    ws = WORKSPACE.resolve()
    protected = [SETTINGS_FILE, ROOT / "assets", ROOT / "music", ROOT / "modes", ROOT / "blocks",
                 ROOT / "providers", ROOT / "ui", ENV_FILE, *ROOT.glob("*.md"), *ROOT.glob("*.mp4")]
    for raw in (input_folder, RUN.info().get("input_folder")):
        if raw:
            protected.append(Path(str(raw)).expanduser())
    protected = [p.resolve() for p in protected]
    items, temps, skipped = [], [], []
    for name in (*ARCHIVE_ITEMS, *TEMP_DIRS):
        target = WORKSPACE / name
        if not (target.exists() or target.is_symlink()):
            continue
        real = target.resolve()
        # never follow a symlink out of workspace/, never move anything holding a protected path
        inside = target.is_symlink() or real == ws or ws in real.parents
        if not inside or real == ws or any(p == real or real in p.parents for p in protected):
            skipped.append(name)
        elif name in TEMP_DIRS:
            temps.append(name)
        elif target.is_symlink() or not target.is_dir() or any(target.iterdir()):  # else: nothing rendered yet
            items.append(name)
    return ([] if items == [PROJECT_META] else items), temps, skipped


def _move_items(names, src, dst):
    """Move all of `names` from src/ to dst/, or none. Never overwrites."""
    done = []
    try:
        for name in names:
            if os.path.lexists(dst / name):  # os.rename would replace a file silently on macOS
                raise FileExistsError(f"{name} already exists in {dst}")
            # rename, not shutil.move: no copy+delete fallback that could stop half-way
            os.rename(src / name, dst / name)
            done.append(name)
    except OSError:
        for name in reversed(done):  # a file is in use (Windows: the player): put everything back
            os.rename(dst / name, src / name)
        raise


def _put_away(items):
    """Move the current project into a new archive folder and return it. All or nothing."""
    from blocks import proxy_maker
    archive = _new_archive_dir()  # named after the project: resolve before the index moves
    proxy_maker.stash_clips(WORKSPACE, _read_or(MEDIA_INDEX, {}).get("clips", {}))
    archive.mkdir(parents=True)
    try:
        _move_items(items, WORKSPACE, archive)
    except OSError as e:
        archive.rmdir()
        raise HTTPException(409, f"Şu anki proje arşivlenemedi, hiçbir şey değişmedi. {IN_USE_TR} / Could not "
                                 f"archive the current project, nothing was changed. {IN_USE_EN} ({e})")
    return archive


def _bring_back(items, archive):
    """Undo _put_away."""
    if PROJECT_META not in items:
        (archive / PROJECT_META).unlink(missing_ok=True)
    if OUTPUTS_DIR.is_dir() and "outputs" in items:
        OUTPUTS_DIR.rmdir()  # the empty one made for the next project
    _move_items(items, archive, WORKSPACE)
    archive.rmdir()


def _forget_run():
    """Forget the previous run so the UI does not re-show its output/log."""
    with RUN.lock:
        RUN.status, RUN.mode, RUN.input_folder = "idle", None, None
        RUN.started_at = RUN.finished_at = RUN.exit_code = None
        RUN.reset_progress()
        RUN.cancelled = False
        RUN.stats = RUN.unread = RUN.notice = RUN.reason = None
        RUN.base += len(RUN.lines)
        RUN.lines = []


@app.post("/api/project/reset")
@_locked  # the plan is moved: no scene edit may write it meanwhile
def reset_project(payload: dict = Body(default={})):
    """Archive the current project (plan, index, renders) and start clean. Proxies and the
    per-clip analysis are kept. Body (optional): {"input_folder": str} - extra guard so the
    user's raw folder is never inside anything we move."""
    with _project_locks():
        items, temps, skipped = _current_items(payload.get("input_folder"))
        sizes = [_tree_size(WORKSPACE / name) for name in items]
        folder, archive = _known_folder(), None
        if items:
            archive = _put_away(items)
            _write_project_meta(archive, folder)
        for name in temps:
            shutil.rmtree(WORKSPACE / name, ignore_errors=True)
        (WORKSPACE / PROJECT_META).unlink(missing_ok=True)  # left alone by a first run without a result
        OUTPUTS_DIR.mkdir(parents=True, exist_ok=True)
        _forget_run()
    return {"ok": True, "archived_to": str(archive) if archive else None,
            "archived_files": sum(n for n, _ in sizes), "archived_bytes": sum(b for _, b in sizes),
            "skipped": skipped}


# --------------------------------------------------------------------------
# Archived projects: list, rename, go back to one
# --------------------------------------------------------------------------
BUMPER_IDS = ("intro", "outro")  # files from settings.json, never in the media index


def _archived_projects():
    """Real folders in workspace/archive/ that hold a cut or a video (no links, no strays)."""
    root = WORKSPACE / "archive"
    if not root.is_dir():
        return []
    return [d for d in root.iterdir() if not d.is_symlink() and d.is_dir()
            and d.resolve().parent == root.resolve()  # a Windows junction is not a symlink
            and ((d / "edit_plan.json").is_file() or any((d / "outputs").glob("*.mp4")))]


def _archived_project(pid):
    """Archive id -> folder. Compared with the real folder names, so no path can be smuggled in."""
    if not isinstance(pid, str) or not pid.strip():
        raise HTTPException(400, "Proje seçilmedi / No project id given")
    d = next((d for d in _archived_projects() if d.name == pid), None)
    if d is None:
        raise HTTPException(404, "Proje arşivde bulunamadı / Project not found in the archive")
    return d


def _plan_clip_scenes(plan):
    """{clip_id: [scene ids]} of every raw clip the plan shows, B-roll overlays included."""
    out = {}
    for sc in _plan_scenes(plan):
        for c in (sc, *(o for o in sc.get("overlays") or [] if isinstance(o, dict))):
            cid = c.get("clip_id")
            if isinstance(cid, str) and cid not in BUMPER_IDS:
                ids = out.setdefault(cid, [])
                if sc.get("scene_id") not in ids:
                    ids.append(sc.get("scene_id"))
    return out


def _plan_scenes(plan):
    """Every readable scene of a plan that may be broken."""
    listed = lambda x: x if isinstance(x, list) else []
    return [s for ch in listed(plan.get("chapters")) if isinstance(ch, dict)
            for s in listed(ch.get("scenes")) if isinstance(s, dict)]


def _archived_clips(d, plan, pool):
    """Index of an archived project: its own media_index.json, completed for the clips of the
    plan from `pool` (the cross-project clip cache), proxies re-linked by clip id."""
    clips = dict(_read_dict(d / "media_index.json").get("clips") or {})
    for cid in _plan_clip_scenes(plan):
        if cid not in clips and cid in pool:
            clips[cid] = pool[cid]
    for cid, c in clips.items():
        if not Path(c.get("proxy_path") or "?").is_file():  # re-encoded at another size, or moved
            proxy = next((p for p in (WORKSPACE / "proxies").glob(f"{cid}_*.mp4")
                          if not p.name.endswith(".part.mp4")), None)
            if proxy:
                clips[cid] = {**c, "proxy_path": str(proxy)}
    return clips


def _archived_folder(d, clips):
    """Raw folder of an archived project; older archives have no project.json: guess from the clips."""
    folder = _read_dict(d / PROJECT_META).get("input_folder")
    return Path(folder) if isinstance(folder, str) and folder else _common_folder(clips)


def _cover_file(d):
    """Cover of an archived project: the latest designed thumbnail, else a captured / picked frame."""
    from blocks.publish_kit import thumb_name
    kit, thumbs = _read_dict(d / "outputs" / "publish_kit.json"), d / "outputs" / "thumbnails"
    entries = [*reversed(kit.get("designed_thumbnails") or []), *(kit.get("thumbnails") or [])]
    names = [thumb_name(e) for e in entries if isinstance(e, dict)]
    names += sorted(f.name for f in thumbs.glob("*.jpg"))
    return next((thumbs / n for n in names if n and (thumbs / n).is_file()), None)


def _project_info(d, cache):
    plan = _read_dict(d / "edit_plan.json")
    scenes = _plan_scenes(plan)
    clips = _clip_files(d / "media_index.json") or {
        cid: cache[cid] for cid in _plan_clip_scenes(plan) if cid in cache}
    folder, cover = _archived_folder(d, clips), _cover_file(d)
    stamp = re.search(r"_?(\d{8}_\d{6})(_\d+)?$", d.name)
    try:
        archived = datetime.strptime(stamp.group(1), "%Y%m%d_%H%M%S").timestamp()
    except (AttributeError, ValueError):  # renamed by hand in the file manager
        archived = d.stat().st_mtime
    try:
        duration = sum(max(0.0, float(s.get("end", 0)) - float(s.get("start", 0))) for s in scenes)
    except (TypeError, ValueError):
        duration = 0.0
    return {
        "id": d.name,
        "name": _read_dict(d / PROJECT_META).get("name") or (folder.name if folder else "")
                or (stamp and d.name[:stamp.start()]) or d.name,
        "archived_at": int(archived),
        "size": _tree_size(d)[1],
        "chapters": len(plan["chapters"]) if isinstance(plan.get("chapters"), list) else 0, "scenes": len(scenes), "duration": round(duration, 1),
        "has_draft": (d / "outputs" / "final_draft.mp4").is_file(),
        "has_final": (d / "outputs" / "final_4k.mp4").is_file(),
        "cover_url": f"/api/projects/{quote(d.name)}/cover?t={int(cover.stat().st_mtime)}" if cover else None,
        "input_folder": str(folder) if folder else None,
        "input_folder_exists": bool(folder and folder.is_dir()),
    }


@app.get("/api/projects")
@_locked  # never lists a project that is being moved
def list_projects():
    from blocks import proxy_maker
    dirs = _archived_projects()
    indexed = all(_clip_files(d / "media_index.json") for d in dirs)
    cache = {} if indexed else proxy_maker.load_clip_cache(WORKSPACE)
    out = [_project_info(d, cache) for d in dirs]
    return {"projects": sorted(out, key=lambda p: p["archived_at"], reverse=True)}


@app.get("/api/projects/{pid}/cover")
def project_cover(pid: str):
    cover = _cover_file(_archived_project(pid))
    if cover is None:
        raise HTTPException(404, "Dosya bulunamadı / File not found")
    path = _safe_media(cover.parent, cover.name, (".jpg", ".jpeg", ".png"))
    return FileResponse(path, media_type=MEDIA_TYPES[path.suffix.lower()], headers={"Cache-Control": "no-cache"})


@app.post("/api/projects/rename")
@_locked
def rename_project(payload: dict = Body(...)):
    """Body: {id, name}. Only the shown name changes (project.json); the folder keeps its name."""
    d, name = _archived_project(payload.get("id")), payload.get("name")
    name = " ".join(name.split()) if isinstance(name, str) else ""
    if not 1 <= len(name) <= 100:
        raise HTTPException(400, "Proje adı 1-100 karakter olmalı / The project name must be 1-100 characters")
    _write_json(d / PROJECT_META, {**_read_dict(d / PROJECT_META), "name": name})
    return {"ok": True, "id": d.name, "name": name}


@app.post("/api/projects/open")
@_locked
def open_project(payload: dict = Body(...)):
    """Body: {id}. Archives the current project (if any), then moves the archived one back into
    workspace/. Everything is read and prepared first, so what can fail afterwards is a rename,
    and renames are undone: neither project is ever lost."""
    from blocks import proxy_maker
    with _project_locks():
        d = _archived_project(payload.get("id"))
        plan = _read_dict(d / "edit_plan.json")
        if (d / "edit_plan.json").is_file() and not isinstance(plan.get("chapters"), list):
            raise HTTPException(409, "Bu projenin kurgu planı okunamıyor, açılmadı / This project's edit "
                                     "plan is unreadable, not opened")
        meta = _read_dict(d / PROJECT_META)
        info = _project_info(d, {})
        own = _read_dict(d / "media_index.json").get("clips") or {}
        clips = _archived_clips(d, plan, {**proxy_maker.load_clip_cache(WORKSPACE),
                                          **(_read_or(MEDIA_INDEX, {}).get("clips") or {})})
        folder = _archived_folder(d, clips)
        if clips != own:
            _write_json(d / "media_index.json", {**_read_dict(d / "media_index.json"), "clips": clips})

        items, temps, skipped = _current_items()
        if skipped:
            raise HTTPException(409, f"Şu anki proje arşivlenemiyor, proje açılmadı / The current project "
                                     f"cannot be archived, nothing was opened: {', '.join(skipped)}")
        current_folder, put = _known_folder(), _put_away(items) if items else None
        try:
            if not items:  # at most a project.json left alone by a first run without a result
                (WORKSPACE / PROJECT_META).unlink(missing_ok=True)
            if OUTPUTS_DIR.is_dir():  # empty by now; Windows cannot rename onto an existing folder
                OUTPUTS_DIR.rmdir()
            _move_items([n for n in ARCHIVE_ITEMS if os.path.lexists(d / n)], d, WORKSPACE)
        except OSError as e:
            if put:
                _bring_back(items, put)
            OUTPUTS_DIR.mkdir(parents=True, exist_ok=True)
            raise HTTPException(409, f"Proje açılamadı, hiçbir şey değişmedi. {IN_USE_TR} / Could not open the "
                                     f"project, nothing was changed. {IN_USE_EN} ({e})")
        if put:
            _write_project_meta(put, current_folder)
        for name in temps:
            shutil.rmtree(WORKSPACE / name, ignore_errors=True)
        try:
            d.rmdir()
        except OSError:
            pass  # holds a file that is not ours: leave it
        OUTPUTS_DIR.mkdir(parents=True, exist_ok=True)
        _forget_run()
        if meta.get("input_folder") and folder.is_dir():  # (a guess is not written down as known)
            RUN.input_folder = str(folder)
        try:
            update_settings({"visuals": {"lut_preset": str(meta.get("look") or "none")}})
        except (OSError, ValueError) as e:  # the project is open: only its colour look is not set
            print(f"[ui] colour look of {d.name} not set: {e}")

    missing = []
    for cid, scenes in _plan_clip_scenes(plan).items():
        c = clips.get(cid, {})
        has = {k: bool(c.get(key) and Path(c[key]).is_file()) for k, key in (("source", "path"), ("proxy", "proxy_path"))}
        if not all(has.values()):
            missing.append({"clip_id": cid, "name": Path(c.get("path") or cid).name, "path": c.get("path"),
                            "known": cid in clips, **has, "scenes": scenes})
    return {"ok": True, "id": d.name, "name": info["name"], "archived_id": put.name if put else None,
            "input_folder": str(folder) if folder else None,
            "input_folder_exists": bool(folder and folder.is_dir()),
            "needs_render": _needs_render(),
            "missing_clips": missing}


# Disk space. The ONLY code path that deletes cached proxies or archived projects; tags and
# transcripts live in the index / clip cache and survive both.
CACHE_KINDS = ("proxies", "archive")


@app.get("/api/cache")
def cache_info():
    out = {}
    for kind in CACHE_KINDS:
        n, b = _tree_size(WORKSPACE / kind) if (WORKSPACE / kind).is_dir() else (0, 0)
        out[kind] = {"files": n, "bytes": b}
    return out


@app.post("/api/cache/clear")
@_locked  # a project may be on its way into or out of the archive
def cache_clear(payload: dict = Body(...)):
    kind = payload.get("what")
    if kind not in CACHE_KINDS:
        raise HTTPException(400, f"Unknown cache: {kind!r} (expected one of {', '.join(CACHE_KINDS)})")
    _need_idle()
    target = WORKSPACE / kind
    n, b = _tree_size(target) if target.is_dir() else (0, 0)
    try:
        if kind == "proxies":
            from blocks import proxy_maker
            proxy_maker.cleanup(WORKSPACE)
        elif target.is_dir() and not target.is_symlink():
            shutil.rmtree(target)
    except OSError as e:
        raise HTTPException(500, f"Silinemedi, dosya başka programda açık olabilir: {e} / "
                            f"Could not delete, a file may be open in another program: {e}")
    return {"ok": True, "removed_files": n, "freed_bytes": b}


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=8000, log_level="info")
