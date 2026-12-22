"""proxy_maker: scan input folder, build 360p proxies, record metadata in media_index.json.

Raw files are only read, never copied. Proxies go to workspace/proxies/.

Mixed phone + camera folders: every proxy is normalized to a constant frame rate (the render
fps, settings["renderer"]["fps"], default 30) so variable-frame-rate phone clips stay in A/V
sync, and to square pixels at the clip's display aspect (rotation applied, never stretched).
Encoder: h264_videotoolbox when a real test encode works (macOS), else libx264 (Windows/Linux);
a file that fails on VideoToolbox is retried once with libx264.
"""
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

from blocks import color

VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".mkv", ".webm", ".avi"}  # matched case-insensitively
OTHER_VIDEO_EXTS = {".mts", ".m2ts", ".3gp", ".wmv", ".mpg", ".mpeg", ".insv"}  # named, not used
DEFAULT_FPS = 30
USE_ALL_RE = re.compile(r"(?<![^\W\d_])use[_ -]?all(?![^\W\d_])", re.I)  # in a file name: show this picture whole, uncut
PROGRESS_EVERY_S = 3  # a big file says how far it is this often
_ENCODER = None    # probed once per process: "h264_videotoolbox" or "libx264"
_CFR = None        # ["-fps_mode", "cfr"] (FFmpeg >= 5.1) or the legacy ["-vsync", "cfr"]

# Auto-rendered by the UI settings drawer. "key" is read from settings["storage"].
SETTINGS_SCHEMA = {
    "proxy_resolution": {"type": "choice", "options": ["240p", "360p", "480p"],
                         "default": "360p", "label": "Proxy resolution"},
    "auto_flag_bad_clips": {"type": "bool", "default": True,
                            "label": "Flag bad clips (e.g. too_short)"},
    "min_clip_seconds": {"type": "number", "default": 1.5,
                         "label": "Clips shorter than this are flagged too_short"},
}


def _cfg(settings):
    """Merge schema defaults with user values from settings['storage']."""
    user = settings.get("storage", {})
    return {k: user.get(k, v["default"]) for k, v in SETTINGS_SCHEMA.items()}


def _probe(path):
    """Return (duration_s, width, height) using ffprobe, or None if unreadable."""
    cmd = ["ffprobe", "-v", "error", "-select_streams", "v:0",
           "-show_entries", "stream=width,height:stream_side_data=rotation:format=duration",
           "-of", "json", str(path)]
    try:
        out = json.loads(subprocess.run(cmd, capture_output=True, encoding="utf-8", errors="replace", check=True).stdout)
        st = out["streams"][0]
        w, h = st["width"], st["height"]
        rot = next((abs(int(d["rotation"])) for d in st.get("side_data_list", [])
                    if "rotation" in d), 0)
        if rot in (90, 270):  # phone portrait clips: swap to display orientation
            w, h = h, w
        return float(out["format"].get("duration") or 0), w, h  # 0: not written (a live recording)
    except (subprocess.CalledProcessError, KeyError, IndexError, ValueError):
        return None


def _ffmpeg_ok(args):
    """True if a tiny lavfi test encode with `args` succeeds (feature/encoder probe)."""
    cmd = ["ffmpeg", "-hide_banner", "-v", "error", "-f", "lavfi", "-i",
           "color=c=black:s=256x144:r=30:d=0.2", "-frames:v", "3", *args, "-f", "null", "-"]
    try:
        return subprocess.run(cmd, capture_output=True).returncode == 0
    except OSError:
        return False


def _h264_encoder():
    """h264_videotoolbox on macOS when a real test encode succeeds, else libx264."""
    global _ENCODER
    if _ENCODER is None:
        _ENCODER = "libx264"
        if sys.platform == "darwin" and _ffmpeg_ok(["-c:v", "h264_videotoolbox", "-b:v", "500k"]):
            _ENCODER = "h264_videotoolbox"
    return _ENCODER


def _cfr_args():
    """Constant-frame-rate output flag: -fps_mode on modern FFmpeg, -vsync on older builds."""
    global _CFR
    if _CFR is None:
        _CFR = ["-fps_mode", "cfr"] if _ffmpeg_ok(["-fps_mode", "cfr"]) else ["-vsync", "cfr"]
    return _CFR


def _vcodec(encoder):
    if encoder == "h264_videotoolbox":
        return ["-c:v", "h264_videotoolbox", "-b:v", "800k"]
    return ["-c:v", "libx264", "-preset", "veryfast", "-crf", "26"]


def _encode(cmd, duration, step, name):
    """Run an ffmpeg command, printing "(i/N) 45% name" for the UI bar. Returns True on success."""
    said, at = 0, time.monotonic()
    with subprocess.Popen([*cmd[:-1], "-progress", "pipe:1", "-nostats", cmd[-1]],
                          stdout=subprocess.PIPE, encoding="utf-8", errors="replace") as p:
        try:
            for line in p.stdout:
                key, _, value = line.strip().partition("=")
                if key != "out_time_us" or not value.isdigit() or not duration:
                    continue
                pct = min(99, int(int(value) / 1e4 / duration))
                if pct > said and time.monotonic() - at >= PROGRESS_EVERY_S:
                    said, at = pct, time.monotonic()
                    print(f"[proxy_maker] {step} {pct}% {name}", flush=True)
        except BaseException:  # nobody reads the output any more: do not finish a long encode
            p.kill()
            raise
    return p.returncode == 0


def _make_proxy(src, dst, height, fps=DEFAULT_FPS, step="(1/1)"):
    """Low-res constant-frame-rate proxy (VideoToolbox, libx264 fallback). Returns True on
    success."""
    duration = (_probe(src) or (0,))[0]
    tmp = dst.with_suffix(".part.mp4")  # avoid leaving a corrupt proxy that looks cached
    # fps first (fewer frames to scale); width from the display aspect ratio (dar includes SAR
    # and the auto-applied rotation), square pixels out -> portrait/anamorphic never stretch
    sdr = color.sdr_filter(src)
    vf = (f"fps={fps},scale=trunc({height}*dar/2)*2:{height},setsar=1,"
          f"{sdr + ',' if sdr else ''}format=yuv420p,{color.TAG}")
    enc = _h264_encoder()
    tries = [([], enc)] + ([([], "libx264")] if enc != "libx264" else [])
    if sys.platform == "darwin":  # the Mac's video chip also reads 4K about twice as fast
        tries.insert(0, (["-hwaccel", "videotoolbox"], enc))
    for n, (decode, enc) in enumerate(tries):
        cmd = ["ffmpeg", "-y", "-v", "error", *decode, "-i", str(src), "-map", "0:v:0", "-map", "0:a:0?",
               "-vf", vf, *_cfr_args(), "-r", str(fps), *_vcodec(enc), *color.TAG_ARGS,
               "-c:a", "aac", "-b:a", "64k", "-af", "aresample=async=1",
               "-map_metadata", "-1", "-movflags", "+faststart", str(tmp)]
        if _encode(cmd, duration, step, Path(src).name):
            tmp.replace(dst)
            return True
        tmp.unlink(missing_ok=True)
        if n + 1 < len(tries):
            print(f"[proxy_maker] {'hardware decoding' if decode else enc} failed on {Path(src).name}, "
                  f"retrying with {'software decoding' if decode else tries[n + 1][1]}")
    return False


def load_clip_cache(workspace):
    """Analysed clips of every project so far (clip_id -> index entry), so going back to an
    old folder never re-encodes, re-transcribes or re-tags (Tag Once, Cache Forever)."""
    try:
        return json.loads((Path(workspace) / "clip_cache.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def stash_clips(workspace, clips):
    """Add index entries to the cross-project clip cache (atomic write)."""
    if not clips:
        return
    path = Path(workspace) / "clip_cache.json"
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps({**load_clip_cache(workspace), **clips}, indent=2,
                              ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def _sig(src):
    """What tells a re-recorded file from the one already analysed: its size. The modified time
    is left out on purpose: FAT drives shift it by an hour on a DST change and copy tools rewrite
    it, and a false "changed" would throw paid tags away."""
    try:
        return src.stat().st_size
    except OSError:
        return None


def visible_paths(folder):
    """Every path below `folder`, without hidden ones (._x.mp4) and hidden folders (.Trashes)."""
    folder = Path(folder).expanduser()
    return [p for p in sorted(folder.rglob("*"))
            if not any(part.startswith(".") for part in p.relative_to(folder).parts)]


def shared_folder(settings, mode, input_dir):
    """The shared B-roll folder (settings general.shared_broll_folder) when this draft uses it,
    else None. Only talking modes take it: a music video cuts its own folder. Its clips are
    pictures only, never a talk of the story (index entry "shared": true)."""
    raw = str((settings.get("general") or {}).get("shared_broll_folder") or "").strip()
    blocks = (mode or {}).get("pipeline", [])
    if not raw or "transcriber" not in blocks or "prepare" in blocks:
        return None
    folder = Path(raw).expanduser()
    if not folder.is_dir():
        print(f"[proxy_maker] NOTICE: shared B-roll folder not found, continuing without it: {raw}")
        return None
    if input_dir and Path(input_dir).expanduser().resolve() == folder.resolve():
        return None
    return folder


def run(settings, mode, input_dir, workspace, index):
    """Block entry point. Mutates and returns `index` (the media_index dict)."""
    cfg = _cfg(settings)
    height = int(str(cfg["proxy_resolution"]).rstrip("p"))
    try:  # proxies share the render frame rate, so drafts never re-time a clip
        fps = int(settings.get("renderer", {}).get("fps") or DEFAULT_FPS)
    except (TypeError, ValueError):
        fps = DEFAULT_FPS
    proxy_dir = Path(workspace) / "proxies"
    proxy_dir.mkdir(parents=True, exist_ok=True)

    found = visible_paths(input_dir)
    files = [p for p in found if p.suffix.lower() in VIDEO_EXTS]
    shared, extra = shared_folder(settings, mode, input_dir), set()
    if shared:  # after the folder's own files: a file that is in both belongs to the folder
        own = {p.resolve() for p in files}
        extra = {p.resolve() for p in visible_paths(shared) if p.suffix.lower() in VIDEO_EXTS} - own
        files += sorted(extra)
        print(f"[proxy_maker] shared B-roll folder: {len(extra)} video(s), used as B-roll only "
              f"({shared.name})")
    other = [p.name for p in found if p.suffix.lower() in OTHER_VIDEO_EXTS]
    if other:  # (the UI shows this line)
        print(f"[proxy_maker] NOTICE: {len(other)} video(s) in an unsupported format: "
              + ", ".join(other[:5]) + (f" +{len(other) - 5}" if len(other) > 5 else ""))
    print(f"[proxy_maker] {len(files)} video file(s) found | {height}p @ {fps}fps CFR, "
          f"{_h264_encoder()}")

    total = len(files)
    cache, seen, unread, short = load_clip_cache(workspace), set(), [], []
    for i, src in enumerate(files, 1):
        shown, src = src.name, src.resolve()  # shown: the name in the folder (a shortcut's own)
        step = f"({i}/{total})"  # parsed by the UI progress bar
        # Stable ID from the absolute path so re-runs hit the cache.
        clip_id = hashlib.sha1(str(src).encode()).hexdigest()[:10]
        seen.add(clip_id)
        entry = index["clips"].setdefault(clip_id, cache.get(clip_id, {}))
        sig = _sig(src)
        if sig is None:  # broken link, or removed since the folder was listed
            print(f"[proxy_maker] {step} unreadable, skipped: {src.name}")
            unread.append(src.name)
            seen.discard(clip_id)  # its analysis goes back to the cache below
            continue
        old = entry.get("sig", sig)
        old = old[0] if isinstance(old, list) and old else old  # earlier builds stored [size, mtime_ns]
        if old != sig:  # a different recording under the same name
            print(f"[proxy_maker] {step} changed on disk, analysing again: {src.name}")
            entry.clear()
            for stale in proxy_dir.glob(f"{clip_id}_*.mp4"):
                stale.unlink(missing_ok=True)
        entry["sig"] = sig
        # fps in the name: re-proxy on change. HDR ones are marked, so that those from before the
        # SDR conversion (and no others) are made again
        if "hdr" not in entry:
            entry["hdr"] = color.hdr_kind(src)
        proxy = proxy_dir / f"{clip_id}_{height}p{fps}{'_sdr' if entry['hdr'] else ''}.mp4"

        if not proxy.exists():
            print(f"[proxy_maker] {step} encoding {src.name}")
            for stale in proxy_dir.glob(f"{clip_id}_*.mp4"):  # legacy VFR / other-fps proxies
                stale.unlink(missing_ok=True)
            if not _make_proxy(src, proxy, height, fps, step):
                print(f"[proxy_maker] FAILED {src.name}, skipping")
                unread.append(src.name)
                seen.discard(clip_id)
                continue
        else:
            print(f"[proxy_maker] {step} cached  {src.name}")

        if "duration" not in entry:  # metadata is also cached
            meta = _probe(src)
            if meta is None:
                print(f"[proxy_maker] unreadable metadata for {src.name}, skipping")
                unread.append(src.name)
                seen.discard(clip_id)
                continue
            entry["duration"], entry["width"], entry["height"] = meta
            readable = (_probe(proxy) or (meta[0],))[0]
            entry["duration"] = meta[0] or readable
            if readable < meta[0] * 0.95 - 1:  # a file cut off while it was copied
                entry["duration"] = readable
                short.append(src.name)

        entry.update(path=str(src), proxy_path=str(proxy))
        if src in extra:
            entry["shared"] = True
        else:
            entry.pop("shared", None)
        if USE_ALL_RE.search(shown) or USE_ALL_RE.search(src.name):  # "useall" in the name: one whole picture
            entry["use_all"] = True
        else:
            entry.pop("use_all", None)
        entry.setdefault("tags", [])  # filled later by media_tagger
        flags = set(entry.get("flags", []))
        if cfg["auto_flag_bad_clips"]:
            (flags.add if entry["duration"] < cfg["min_clip_seconds"] else flags.discard)("too_short")
        entry["flags"] = sorted(flags)
    if short:  # (the UI shows this line)
        more = f" +{len(short) - 5}" if len(short) > 5 else ""
        print(f"[proxy_maker] NOTICE: only the first part of {len(short)} file(s) is readable: "
              f"{', '.join(short[:5])}{more}")
    if unread:  # (the UI shows this line)
        more = f" +{len(unread) - 5}" if len(unread) > 5 else ""
        print(f"[proxy_maker] NOTICE: could not read {len(unread)} file(s): "
              f"{', '.join(unread[:5])}{more}")
    # clips of another folder, deleted files and clips that failed just now are not part of
    # this draft: out of the index, into the cache so their analysis is not lost
    stash_clips(workspace, {cid: index["clips"].pop(cid)
                            for cid in list(index["clips"]) if cid not in seen})
    return index


def cleanup(workspace):
    """One-click proxy cleanup: delete proxies and drop their paths from the index."""
    proxy_dir = Path(workspace) / "proxies"
    for p in [*proxy_dir.glob("*.mp4"), *proxy_dir.glob("frames/*.jpg")]:  # + scene card frames
        p.unlink()
    idx_path = Path(workspace) / "media_index.json"
    if idx_path.exists():
        idx = json.loads(idx_path.read_text(encoding="utf-8"))
        for c in idx.get("clips", {}).values():
            c.pop("proxy_path", None)
        tmp = idx_path.with_suffix(".json.tmp")  # atomic: a kill mid-write never truncates it
        tmp.write_text(json.dumps(idx, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, idx_path)
