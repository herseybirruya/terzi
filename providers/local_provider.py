"""Pictures looked at on this computer, with Ollama. Optional (settings ai.vision = "local").

It only tags clips and notes what is seen when; the edit is still planned by the main provider.
A small model loses count of many pictures and is slow with them, so 4 frames go in one 2x2 picture.
It writes English: clearly better and faster than its Turkish. Nothing leaves the computer: the
address is fixed to 127.0.0.1.
"""
import atexit
import base64
import json
import os
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from collections import Counter
from pathlib import Path

from .base_provider import QUALITY_FLAGS

DEFAULT_MODEL = "qwen3-vl:4b-instruct"   # the plain "4b" thinks aloud and never gets to the answer
HOST = "127.0.0.1:11434"
CELL = (512, 288)
TIMEOUT_S = 180
START_S = 20

GRID = {1: "The picture is frame 1. ", 2: "The picture shows 2 frames: 1 left, 2 right. ",
        3: "The picture is a 2x2 grid: frame 1 top left, 2 top right, 3 bottom left. ",
        4: "The picture is a 2x2 grid: frame 1 top left, 2 top right, 3 bottom left, 4 bottom right. "}

TAG_SCHEMA = {"type": "object", "required": ["tags", "summary", "flags", "child_visible", "plate_visible"], "properties": {
    "tags": {"type": "array", "items": {"type": "string"}}, "summary": {"type": "string"},
    "flags": {"type": "array", "items": {"type": "string", "enum": QUALITY_FLAGS}},
    "child_visible": {"type": "boolean"}, "plate_visible": {"type": "boolean"}}}

TAG_PROMPT = """All frames are from ONE video clip, in order. Tag it for a video editor's search index:
- tags: 5 to {n} different lowercase English words for what is really there: people, animals, vehicles, food, the place, the
  weather or light, what they do. Like: motorcycle, sunset, talking, cafe, crowd.
- summary: ONE English sentence, max 20 words, what the clip shows. Only what is visible.
- flags: only problems of most frames: blurry, pocket_shot (black, or filmed inside a pocket). Empty list if none.
- child_visible: true only if a child's face can be recognised. plate_visible: true if a licence plate of a car or motorcycle faces the camera."""

SUM_SCHEMA = {"type": "object", "required": ["summary"], "properties": {"summary": {"type": "string"}}}

NOT_TAGS = {"child_visible", "plate_visible", "subjects", "subject", "setting", "mood", "tags"}

_server = None   # the "ollama serve" started here, stopped at exit


class LocalAIError(RuntimeError):
    pass


def _http(path, body=None, timeout=5):
    req = urllib.request.Request(f"http://{HOST}{path}", json.dumps(body).encode() if body is not None else None,
                                 {"Content-Type": "application/json"})
    # no proxy: this address is always this computer
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def _stop():
    global _server
    if _server and _server.poll() is None:
        _server.terminate()
        try:
            _server.wait(10)
        except subprocess.TimeoutExpired:
            _server.kill()
    _server = None


def _models():
    """Names of the downloaded models; starts Ollama if it is installed but not running."""
    global _server
    try:
        return [m["name"] for m in _http("/api/tags")["models"]]
    except (OSError, ValueError, KeyError):
        exe = shutil.which("ollama") or next(
            (p for p in ("/opt/homebrew/bin/ollama", "/usr/local/bin/ollama") if Path(p).exists()), None)
        if not exe:
            raise LocalAIError("Ollama is not installed") from None
    _server = subprocess.Popen([exe, "serve"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               env={**os.environ, "OLLAMA_HOST": HOST, "OLLAMA_FLASH_ATTENTION": "1",
                                    "OLLAMA_KV_CACHE_TYPE": "q8_0", "OLLAMA_NUM_PARALLEL": "1"})
    atexit.register(_stop)
    end = time.time() + START_S
    while time.time() < end:
        try:
            return [m["name"] for m in _http("/api/tags")["models"]]
        except (OSError, ValueError, KeyError):
            time.sleep(0.5)
    _stop()
    raise LocalAIError("Ollama did not start")


def status(model=DEFAULT_MODEL):
    """"ready", "no_ollama" or "no_model"."""
    ours = _server is None
    try:
        return "ready" if model in _models() else "no_model"
    except LocalAIError:
        return "no_ollama"
    finally:
        if ours:
            _stop()


def _grid(jpgs):
    """1 to 4 jpegs as one picture."""
    if len(jpgs) == 1:
        return jpgs[0]
    w, h = CELL
    with tempfile.TemporaryDirectory() as d:
        cmd = ["ffmpeg", "-v", "error"]
        for i, jpg in enumerate(jpgs):
            (Path(d) / f"{i}.jpg").write_bytes(jpg)
            cmd += ["-i", str(Path(d) / f"{i}.jpg")]
        cells = "".join(f"[{i}:v]scale={w}:{h}:force_original_aspect_ratio=decrease,"
                        f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1[v{i}];" for i in range(len(jpgs)))
        spots = "|".join(["0_0", f"{w}_0", f"0_{h}", f"{w}_{h}"][:len(jpgs)])
        r = subprocess.run(cmd + ["-filter_complex", cells + "".join(f"[v{i}]" for i in range(len(jpgs)))
                                  + f"xstack=inputs={len(jpgs)}:layout={spots}:fill=black", "-frames:v", "1",
                                  "-f", "image2pipe", "-c:v", "mjpeg", "-q:v", "4", "-"], capture_output=True)
    if r.returncode or not r.stdout:
        raise LocalAIError("the frames could not be joined")
    return r.stdout


class LocalVision:
    from_frames = True       # no video, only pictures: media_tagger sends frames of short clips too
    max_frames = 16          # for the tags of one clip
    frames_per_call = 16     # visual_notes saves after so many

    def __init__(self, model=DEFAULT_MODEL):
        self.model = model
        if model not in _models():
            raise LocalAIError(f"the local model {model} is not downloaded")

    def _ask(self, prompt, schema, jpg=None):
        message = {"role": "user", "content": prompt}
        if jpg:
            message["images"] = [base64.b64encode(jpg).decode("ascii")]
        body = {"model": self.model, "stream": False, "format": schema, "messages": [message], "keep_alive": "1m",
                "options": {"temperature": 0.2, "num_ctx": 4096, "num_predict": 400}}
        data = json.loads(_http("/api/chat", body, TIMEOUT_S)["message"]["content"])
        if not isinstance(data, dict):
            raise ValueError("not an object")
        return data

    def _each_grid(self, jpgs, prompt_for, schema):
        """[(number of the first frame, answer)]. One unreadable answer is left out; none at all is an error."""
        out, last = [], None
        for i in range(0, len(jpgs), 4):
            part = jpgs[i:i + 4]
            try:
                out.append((i, self._ask(GRID[len(part)] + prompt_for(len(part)), schema, _grid(part))))
            except urllib.error.HTTPError as e:
                raise LocalAIError(f"Ollama answered {e.code}") from None
            except OSError as e:     # stopped, or no answer in time: the next picture would not do better
                raise LocalAIError(f"Ollama does not answer ({type(e).__name__})") from None
            except (ValueError, KeyError, TypeError) as e:
                last = e
        if not out:
            raise LocalAIError(f"the local model gave no readable answer ({type(last).__name__})")
        return out

    def ask_frames(self, jpgs, prompt_for, schema):
        """{"frames": [...]} numbered 1 to len(jpgs). prompt_for(count) = the question for `count` frames."""
        frames = []
        for first, data in self._each_grid(jpgs, prompt_for, schema):
            seen = set()
            for f in data.get("frames") or []:
                n = f.get("n") if isinstance(f, dict) else None
                if isinstance(n, int) and 1 <= n <= min(4, len(jpgs) - first) and n not in seen:
                    seen.add(n)
                    frames.append({**f, "n": first + n})
        return {"frames": frames}

    def analyze_frames(self, frames, max_tags=8):
        """Same answer as GeminiProvider.analyze_frames, but the sentence is English."""
        got = [d for _, d in self._each_grid([jpg for _, jpg in frames], lambda n: TAG_PROMPT.format(n=max_tags), TAG_SCHEMA)]
        count, flags = Counter(), Counter()
        for d in got:
            tags = [str(t).strip().lower().lstrip("#").replace(" ", "_") for t in d.get("tags") or []]
            count.update(list(dict.fromkeys(t for t in tags if t and t not in NOT_TAGS)))
            flags.update({f for f in d.get("flags") or [] if f in QUALITY_FLAGS and f != "shaky"})  # no motion in a still
        says = [" ".join(str(d.get("summary") or "").split()) for d in got]
        says = list(dict.fromkeys(s for s in says if s))
        summary = says[0] if says else ""
        if len(says) > 1:
            try:
                summary = str(self._ask("These sentences describe one video clip in order. Say in ONE English sentence, "
                                        "max 25 words, what the whole clip shows:\n- " + "\n- ".join(says),
                                        SUM_SCHEMA).get("summary") or summary).strip()
            except (OSError, ValueError, KeyError, TypeError):
                pass   # the first sentence is still true
        return {"tags": [t for t, _ in count.most_common(max_tags)]
                        + [p for p in ("child_visible", "plate_visible") if any(d.get(p) is True for d in got)],
                "visual_summary": summary, "flags": [f for f, n in flags.items() if n * 2 > len(got)]}
