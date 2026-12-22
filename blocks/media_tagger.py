"""media_tagger: tag each clip ONCE via the AI provider on its 360p proxy; cache forever.

media_index.json is rewritten atomically after EVERY tagged clip, so a crash or an exhausted
API quota never loses finished work; a re-run only tags the clips that are still untagged.

A long clip is sent as still frames: a whole 18-minute proxy took minutes to upload and was often
never answered."""
import json
import os
import re
import subprocess
from pathlib import Path

# Auto-rendered by the UI settings drawer. Read from settings["media_tagger"].
SETTINGS_SCHEMA = {
    "enabled": {"type": "bool", "default": True, "label": "Enable AI visual tagging"},
    "max_tags": {"type": "number", "default": 8, "label": "Max tags per clip"},
}

LONG_CLIP_S = 300        # clips longer than this are tagged from frames
FRAME_EVERY_S = 20       # close enough to see every place, and a child or a plate (privacy tags)
MAX_FRAMES = 60

# Quota / rate-limit errors (the provider already rotated keys + backed off before raising).
_QUOTA_RE = re.compile(r"\b429\b|RESOURCE_EXHAUSTED|quota|rate.?limit", re.I)


def _cfg(settings):
    user = settings.get("media_tagger", {})
    return {k: user.get(k, v["default"]) for k, v in SETTINGS_SCHEMA.items()}


def _save(workspace, index):
    """Atomic write: a kill mid-write can never leave a truncated media_index.json."""
    path = Path(workspace) / "media_index.json"
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(index, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def _tagged(clip):
    return bool(clip.get("tags")) or "visual_summary" in clip


def _is_quota(e):
    return getattr(e, "code", None) == 429 or bool(_QUOTA_RE.search(str(e)))


def _frames(proxy, duration, every=FRAME_EVERY_S, limit=MAX_FRAMES):
    """[(second, jpeg bytes)] spread evenly over the clip; frames that cannot be read are left out."""
    n = min(limit, max(1, int(duration / every)))
    out = []
    for i in range(n):
        t = duration * (i + 0.5) / n
        r = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{t:.2f}", "-i", str(proxy), "-frames:v", "1",
                            "-f", "image2pipe", "-c:v", "mjpeg", "-q:v", "5", "-"], capture_output=True)
        if r.returncode == 0 and r.stdout:
            out.append((t, r.stdout))
    return out


def _analyze(provider, clip, max_tags):
    duration = clip.get("duration") or 0
    if getattr(provider, "from_frames", False):   # the local model sees pictures only
        every = min(FRAME_EVERY_S, max(duration, 1) / 4)
        frames = _frames(clip["proxy_path"], duration, every, provider.max_frames)
        if not frames:
            raise RuntimeError("no frame could be read")
        return provider.analyze_frames(frames, max_tags=max_tags)
    if duration > LONG_CLIP_S and hasattr(provider, "analyze_frames"):
        frames = _frames(clip["proxy_path"], duration)
        if frames:
            print(f"[media_tagger] long clip ({duration / 60:.0f} min): looking at {len(frames)} frames")
            return provider.analyze_frames(frames, max_tags=max_tags)
    return provider.analyze_clip(clip["proxy_path"], max_tags=max_tags)


def run(settings, mode, input_dir, workspace, index):
    cfg = _cfg(settings)
    if not cfg["enabled"]:
        print("[media_tagger] disabled in settings, skipping")
        return index

    taggable = [(cid, c) for cid, c in index["clips"].items()
                if c.get("proxy_path") and Path(c["proxy_path"]).exists()]
    # "visual_summary" marks an analysed clip: one the AI found no tags for is NOT sent again
    todo = [(cid, c) for cid, c in taggable if not _tagged(c)]
    total = len(taggable)
    print(f"[media_tagger] {len(todo)} untagged clip(s)"
          + (f" ({total - len(todo)}/{total} already tagged, cached)" if total > len(todo) else ""))
    if not todo:
        return index

    from providers import get_vision_provider  # lazy: no API client unless there is work
    try:
        provider = get_vision_provider(settings)
    except Exception as e:   # no key yet: the director still has its fallback edit
        print(f"[media_tagger] AI tagging skipped: {e}")
        if settings.get("ai", {}).get("vision") == "local":
            print(f"[media_tagger] NOTICE: the AI on this computer could not start, {len(todo)} video(s) have no tags; "
                  f"the next draft tries again")
        return index

    for n, (cid, clip) in enumerate(todo, 1):
        print(f"[media_tagger] ({n}/{len(todo)}) tagging {cid}")  # "(i/N)" drives the UI bar
        try:
            res = _analyze(provider, clip, int(cfg["max_tags"]))
        except Exception as e:
            if _is_quota(e):
                _quota_summary(index, taggable, e)
                return index  # everything tagged so far is already on disk
            print(f"[media_tagger] FAILED {cid}: {e}")
            continue
        # privacy tags (child_visible / plate_visible) come from the same single Gemini call
        clip["tags"] = res["tags"]
        clip["visual_summary"] = res["visual_summary"]
        clip["flags"] = sorted(set(clip.get("flags", [])) | set(res["flags"]))
        _save(workspace, index)  # incremental: survives a quota stop / crash on the next clip
    return index


def _quota_summary(index, taggable, err):
    """Stop tagging and print a resume summary (the UI shows the RESUME line as status text)."""
    done = sum(1 for _, c in taggable if _tagged(c))
    left = len(taggable) - done
    first = (str(err).splitlines() or [type(err).__name__])[0][:200]
    print(f"[media_tagger] quota/rate limit: {first}")
    print(f"[media_tagger] RESUME: Gemini API kotası/limiti doldu · {done}/{len(taggable)} klip "
          f"etiketlendi ve kaydedildi, {left} klip kaldı. Yeni/yedek API key ekleyip tekrar "
          f"çalıştırınca kaldığı yerden devam eder (etiketli klipler tekrar gönderilmez).")
