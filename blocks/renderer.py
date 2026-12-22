"""renderer: renders edit_plan.json chapters with FFmpeg + VideoToolbox (Apple Silicon).

A/V sync: every scene is rendered frame-exact at a strict constant frame rate (timestamps reset,
audio resampled from pts 0, padded/trimmed to exactly frames/fps seconds) into an intermediate
.mov with H.264 + uncompressed PCM audio (32-bit float: headroom, no clipping before
loudnorm). PCM has no encoder priming/padding, so dozens of
`concat -c copy` cuts add up to exactly the video length. AAC is encoded ONCE per output
(chapter_XX.mp4 and final_draft.mp4), never per scene, so nothing accumulates across cuts.

Draft mode reads the 360p proxies and writes outputs/final_draft.mp4; final mode reads the raw
files (read-only, never copied) and writes outputs/final_4k.mp4, so a final render never
overwrites the light draft used for UI preview and reel prototyping.
Original audio is kept on every scene not marked mute_original_audio (a_roll and the settings
intro/outro bumpers). a_roll `overlays` (B-roll cutaways) are composited over the speaker while
the speech audio continues untouched.
Music (one track per chapter, rotating through the audio_plan.json playlist) is decoded once
(kept in the chapter cache for later renders) and looped to cover the whole chapter. It plays
under musical B-roll blocks: back-to-back muted B-roll scenes form one continuous span, isolated
spans shorter than MUSIC_MIN_S stay dry, and each span gets a J-cut fade-in (starting MUSIC_LEAD_S before the block) and an
L-cut fade-out across the cut back to speech; fades shrink with short spans. Under speech the
music is off (audio.music_during_speech = "off") or ducked ("duck").
a_roll gets a speech cleanup (highpass + gentle compressor) and every chapter is loudness-
normalized (two-pass loudnorm to audio.target_lufs). The final story scene fades out unless an
outro bumper closes the video.

Music balance: each chapter's music bed is loudness-matched to that chapter's own dialogue
(integrated LUFS of its a_roll audio, measured locally) before mixing, then played at
audio.broll_music_volume on musical B-roll (1.0 = as loud as the dialogue), so a hot mastered
track can never blast over the speech around it.
Auto-exposure (video.auto_exposure): each clip's average luminance (signalstats YAVG on key
frames, cached per clip in media_index.json) is compared with the length-weighted median of all
normal-light footage (independent of the plan's cut); clips off by more than a dead band get a
gentle, clamped eq gamma/brightness correction. Night/party/animated clips (tags) or low-light
footage (baseline YAVG < NIGHT_Y) are never corrected, so they keep their mood.

Colour look (visuals.lut_preset, one of LOOKS): applied to the footage after the exposure
correction and before the padding (bars stay black); never to intro/outro or memes.

Music silence trim: each track's leading/trailing silence is detected once (FFmpeg silencedetect,
cached per file in workspace/outputs/.music_silence.json) and cut from the decoded bed, so a
short B-roll span never opens on a silent intro and the loop seam has no dead air. With beat
sync on, the lead trim is rounded up to a whole number of beats so cuts stay on the beat.

Mixed phone + camera folders: every scene/overlay/meme is first resampled to the constant
target fps (renderer.fps, default 30; VFR phone clips included), converted to square pixels at
its display aspect and fitted with scale + pad, so a 9:16 phone clip in the 16:9 project is
pillarboxed, never stretched.
Cross-platform: the H.264 encoder is probed once per run - h264_videotoolbox (macOS hardware)
when it actually works, otherwise libx264 (Windows/Linux); the CFR flag is -fps_mode cfr, or
-vsync cfr on FFmpeg builds older than 5.1. Optional settings intro/outro
bumpers that are disabled or whose file is missing are quietly left out of the render.

Chapter render cache (fast re-renders): every chapter gets a deterministic hash of exactly what
it renders from - its scene jobs (clip, in/out, role, mute, fade, overlays, exposure filter),
source file signatures (path, size, mtime), its music track, the render geometry and every
audio/video setting (draft_mode, broll_music_volume, auto_exposure, mastering, target LUFS...).
Hashes live in workspace/outputs/.chapter_cache.json and each chapter's mastered PCM audio in
workspace/outputs/.chapter_cache/. An unchanged chapter whose chapter_XX.mp4 + cached audio still
exist is skipped ("[renderer] chapter X cached (unchanged)"); the output is re-assembled
(video stream-copied from the chapter files + the cached PCM audio, ONE AAC encode, so no
generation loss) only when a chapter changed. Final (4K) renders keep their own chapters
(chapter_XX_4k.mp4) and manifest (.chapter_cache_4k.json), so a draft edit never costs finished
4K chapters. Inside a changed draft chapter only the changed scenes are rendered: finished scene
parts are kept in .chapter_cache/scenes/ under a hash of all their inputs until no chapter uses
them. Every chapter has one file per mode, replaced in place; a chapter that left the plan
is removed by the next render of that mode.

Comedy effects (optional, per scene): `"effects": ["punch_in", "bw_dramatic", "voice_distort",
"cat_walk", "cat_like"]`
(or a dict {name: true}), freely combinable. punch_in = 1.2x centre zoom cropped back to the
output size; bw_dramatic = high-contrast black & white; voice_distort = pitch-down + light
vibrato/bass on the original audio, tempo restored and sample-trimmed so A/V sync is exact;
cat_walk = the mascot (assets/mascot/walk_00..11.png) crosses the bottom of the picture once, in
the middle of the scene and above everything else, untouched by the other effects; cat_like =
a like button pops up in the bottom right corner and her paw presses it (assets/mascot/like.apng).
Meme cutaways (optional, per scene): `"meme_after": {"file": "assets/memes/x.mp4",
"max_sec": 3.0}` (alias `meme_insert`, or a bare path) plays the clip right after the scene,
normalized like every scene (resolution, fps, 48 kHz PCM, loudness matched to target_lufs) and
trimmed to min(max_sec, renderer.meme_max_sec = 3.0 s by default); a clip that had to be cut
gets a short audio fade-out so it never ends on a click. A still-image meme (.png/.jpg/.jpeg/
.webp) is not a cutaway: it is composited with the `overlay` filter over the last
renderer.image_meme_sec (2.5 s) of its scene, aspect ratio kept, fitted into a small box in the
lower-right corner with a soft alpha fade in/out (the scene's audio is untouched). A sound-
effect meme (.mp3/.wav/.m4a) is not a cutaway either: the video is never cut and the speech is
kept; the effect (capped at renderer.meme_max_sec, ~0.25 s fade-out at its end) is loudness-
matched to SFX_REL_DB under target_lufs and mixed with `amix` (normalize=0) over the last
seconds of the scene's own audio, followed by a delay-compensated peak limiter so the sum never
clips; if that mix fails the scene is rendered without the effect. A missing
file is warned about and skipped; an empty assets/memes/ changes nothing. Both are part of the chapter
cache hash only when set, so existing plans keep their cache and toggling an effect / meme
re-renders only that chapter. Meme files are managed by blocks/meme_library.py.

On-screen text (optional, per scene): `"caption": {"text": "...", "style": "title"|"price"}`, at
most 80 characters. title = large centred text near the top (the bottom
belongs to subtitles, Reels buttons and the cat; wraps to two lines), price =
small solid label in the upper right corner. Drawn with Pillow into a transparent PNG (so no
FFmpeg text filter is needed) and overlaid above everything else of the scene, from 0.3 s after
its start for at most 4 s, with a soft fade. Ignored on intro/outro. Without Pillow or a font the
scene is rendered without its text and listed under "rendered without".
"""
import hashlib
import math
import json
import os
import re
import shutil
import subprocess
import sys
import time
import unicodedata
from pathlib import Path

from blocks import color, filler_counter

# Colour looks (settings visuals.lut_preset), FFmpeg's own filters only. The single list: the UI
# reads it from GET /api/looks. Kept mild on purpose so skin stays natural.
# (saturation through vibrance: eq's saturation rounds neutral greys towards green; tints
# through per-channel curves: colorbalance looks the same and is about 8x slower in 4K)
LOOKS = {
    "none": {"tr": "Yok (orijinal renkler)", "en": "None (original colours)", "filter": ""},
    "warm_sunset": {
        "tr": "Sıcak gün batımı", "en": "Warm sunset",
        "filter": "eq=contrast=1.03,"
                  "curves=r='0/0 0.45/0.475 1/1':g='0/0 1/0.985':b='0/0 0.45/0.42 1/0.955',"
                  "format=yuv420p"},
    "cool_night": {
        "tr": "Serin gece", "en": "Cool night",
        "filter": "eq=contrast=1.05,vibrance=intensity=-0.08,"
                  "curves=r='0/0 0.45/0.435 1/0.985':b='0/0.025 0.45/0.465 1/1',format=yuv420p"},
    "vivid_travel": {
        "tr": "Canlı gezi", "en": "Vivid travel",
        "filter": "eq=contrast=1.06,vibrance=intensity=0.15,format=yuv420p"},
    "soft_film": {
        "tr": "Yumuşak film", "en": "Soft film",
        "filter": "vibrance=intensity=-0.15,"
                  "curves=r='0/0.045 0.25/0.262 0.75/0.758 1/0.97':"
                  "g='0/0.045 0.25/0.26 0.75/0.75 1/0.96':"
                  "b='0/0.06 0.25/0.265 0.75/0.738 1/0.94',format=yuv420p"},
}

# Auto-rendered by the UI settings drawer. Read from settings["renderer"].
SETTINGS_SCHEMA = {
    "draft_mode": {"type": "bool", "default": True,
                   "label": "Draft mode (fast 360p preview from proxies)"},
    "final_resolution": {"type": "choice", "options": ["720p", "1080p", "2160p"],
                         "default": "1080p", "label": "Final render resolution"},
    "fps": {"type": "choice", "options": [24, 25, 30, 60], "default": 30, "label": "Frame rate"},
    "music_during_speech": {"type": "choice", "options": ["off", "duck"], "default": "off",
                            "section": "audio",
                            "label": "Music under speech (off = only on B-roll, duck = lowered)"},
    "mastering_enabled": {"type": "bool", "default": True, "section": "audio",
                          "label": "Speech cleanup + loudness normalization"},
    "target_lufs": {"type": "number", "default": -14, "section": "audio",
                    "label": "Target loudness (LUFS)"},
    "broll_music_volume": {"type": "number", "default": 0.42, "section": "audio",
                           "label": "Music level on B-roll (0 = no music, 1.0 = as loud as the dialogue)"},
    "auto_exposure": {"type": "bool", "default": True, "section": "video",
                      "label": "Even out brightness across clips (night/party clips protected)"},
    "lut_preset": {"type": "choice", "options": list(LOOKS), "default": "none",
                   "section": "visuals", "label": "Colour look (footage only, not intro/outro/memes)"},
    "meme_max_sec": {"type": "number", "default": 3.0,
                     "label": "Meme clips longer than this are cut (seconds, short fade-out)"},
    "image_meme_sec": {"type": "number", "default": 2.5,
                       "label": "Image memes stay on screen this long (seconds)"},
}
ROOT = Path(__file__).resolve().parent.parent
SR = 48000
BUMPERS = ("intro", "outro")
MUSIC_MIN_S = 3.0       # isolated musical B-roll shorter than this gets no music
MUSIC_LEAD_S = 0.5      # J-cut: music starts this long before the B-roll block
MUSIC_FADE_IN_S = 0.6
MUSIC_FADE_OUT_S = 0.9  # L-cut: fade centred on the cut back to speech
MIN_RAMP_S = 0.25
TRUE_PEAK_DB, LRA = -1.5, 11
SPEECH_CLEAN = ("highpass=f=80,acompressor=threshold=-20dB:ratio=2.5:attack=15:release=250:"
                "makeup=2")
FADE_IN_S, FADE_OUT_S = 2.0, 3.0  # music bed fade at chapter start/end
OUTRO_FADE_S = 0.8    # video + original-audio fade at the very end of the draft
BITRATE = {360: "1500k", 720: "6M", 1080: "12M", 2160: "40M"}
MUSIC_GAIN_DB = (-30.0, 12.0)  # clamp of the bed -> dialogue loudness match
# Auto-exposure (8-bit YAVG, 0-255).
NIGHT_TAGS = {"night", "party", "concert", "club", "nightlife", "evening", "dark", "moonlight",
              "sunset", "fireworks", "neon", "candle", "campfire", "animated", "animation",
              "cartoon"}
NIGHT_Y = 70.0                # baseline below this = low-light footage, never corrected
EXPO_REF = (100.0, 135.0)     # clamp of the reference (median normal-light) luminance
EXPO_DEADBAND = 6.0           # differences smaller than this are left alone
EXPO_GAMMA = (0.85, 1.20)     # eq gamma clamp (>1 brightens)
EXPO_BRIGHT = 0.03            # eq brightness clamp (+-, of full scale)
PCM = ["-c:a", "pcm_f32le", "-ar", str(SR), "-ac", "2"]
# pictures drawn over the video (RGB) need the video's matrix, not FFmpeg's BT.601 default
RGBA_709 = f"scale={color.TO_709},format=yuva420p"
AAC = ["-c:a", "aac", "-b:a", "192k", "-ar", str(SR), "-ac", "2"]
# Chapter render cache (bump CACHE_VERSION whenever the render pipeline changes its output).
CACHE_VERSION = 3  # 2: fps-first CFR + SAR-safe (no-stretch) framing, 3: uniform BT.709
CACHE_MANIFEST = ".chapter_cache.json"        # draft chapters: chapter_XX.mp4
CACHE_MANIFEST_4K = ".chapter_cache_4k.json"  # final chapters: chapter_XX_4k.mp4
CACHE_DIR = ".chapter_cache"
SCENE_DIR = "scenes"  # draft scene parts inside CACHE_DIR, named by the hash of their inputs
DRAFT_OUTPUT = "final_draft.mp4"   # draft_mode=True  (360p from proxies)
FINAL_OUTPUT = "final_4k.mp4"      # draft_mode=False (final_resolution from the raw files)
# Music silence trim (dead air at the start/end of a track).
SILENCE_DB = -50.0          # quieter than this (dBFS) counts as silence
SILENCE_MIN_S = 0.05        # shortest silence silencedetect reports
SILENCE_EDGE_S = 0.05       # a silence this close to the file start/end touches the edge
SILENCE_MAX_TRIM_S = 15.0   # never trim more than this from either end
SILENCE_CACHE = ".music_silence.json"
_ENCODER = None             # probed once per process: "h264_videotoolbox" or "libx264"
_CFR = None                 # probed once per process: -fps_mode cfr, or -vsync cfr (old FFmpeg)
# Comedy effects (per scene, edit_plan.json `effects`). Pure FFmpeg, applied at the output
# resolution, so 360p drafts and 4K finals look the same. Canonical order = filter order.
PUNCH_IN_ZOOM = 1.2
BW_DRAMATIC = "hue=s=0,eq=contrast=1.18:brightness=-0.04"
VOICE_PITCH = 0.86          # pitch-down factor (asetrate), tempo restored with atempo
VOICE_DISTORT = (f"asetrate={round(SR * VOICE_PITCH)},aresample={SR},atempo={1 / VOICE_PITCH:.6f},"
                 # vibrato starts on uninitialised memory (now and then NaN, which then kills the
                 # AAC encode): let it warm up on 20 ms of silence that is cut off again
                 "adelay=20:all=1,vibrato=f=6:d=0.12,atrim=start=0.02,asetpts=PTS-STARTPTS,"
                 "bass=g=5:f=110,highpass=f=70,lowpass=f=6500")
EFFECTS = ("punch_in", "bw_dramatic", "voice_distort", "cat_walk", "cat_like")
MASCOT_DIR = ROOT / "assets" / "mascot"
CAT_WALK = (12, 12, 5.0, 0.16)  # drawings, drawings per second, seconds, width (of the frame's)
CAT_LIKE = (2.5, 0.2)  # seconds, width (of the frame's)
# On-screen text. Sizes are fractions of the frame's short side: same look in 360p, 4K, vertical.
CAPTION_STYLES = ("title", "price")
CAPTION_MAX_CHARS = 80
CAPTION_S = (0.3, 4.0, 0.25)  # gap to both scene ends, longest time on screen, fade
CAPTION_TOP = 0.12          # upper edge of a title, fraction of the frame height
CAPTION_SIZE = {"title": 0.1, "price": 0.06}
# filler-word counter (blocks/filler_counter.py): a small badge in the top-left corner
COUNTER_S = (1.8, 0.08, 0.3)  # longest time on screen, fade in, fade out
COUNTER_LEAD_S = 0.1          # shown this much before the guessed time of the word
COUNTER_SIZE = {"count": 0.055, "note": 0.07}  # text height, fraction of the shorter side
# tried after publish_kit's bold fonts: older macOS bold fonts may lack newer signs like the lira
CAPTION_EXTRA_FONTS = ("/System/Library/Fonts/HelveticaNeue.ttc", "/System/Library/Fonts/SFNS.ttf",
                       "C:/Windows/Fonts/segoeuib.ttf")
# Meme cutaways (edit_plan.json `meme_after` / `meme_insert`) played right after a scene.
MEME_MAX_S = 3.0            # default cap of a meme cutaway (renderer.meme_max_sec)
MEME_GAIN_DB = (-20.0, 12.0)  # clamp of the meme -> target loudness match
MEME_FADE_S = 0.3           # audio fade-out of a meme clip that was cut at its cap
IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp")
IMAGE_MEME_S = 2.5          # default on-screen time of an image meme (renderer.image_meme_sec)
STICKER_BOX = (0.34, 0.42)  # image meme max width / height (share of the frame), aspect kept
STICKER_MARGIN = 0.05       # gap to the lower-right frame edge (share of the frame height)
STICKER_FADE_S = 0.2        # alpha fade in / out of an image meme
AUDIO_EXTS = (".mp3", ".wav", ".m4a")
SFX_FADE_S = 0.25           # audio fade-out at the end of a sound-effect meme
SFX_REL_DB = -4.0           # sound effect loudness relative to target_lufs (sits under speech)
SFX_GAIN_DB = (-24.0, 9.0)  # clamp of the sound effect -> target loudness match
SFX_FALLBACK_DB = -6.0      # gain when a very short effect cannot be measured (loudnorm needs ~0.4 s)
SFX_LIMIT = 0.89            # peak limiter ceiling after the mix (~ -1 dBFS, no clipping)


def _cfg(settings):
    return {k: settings.get(v.get("section", "renderer"), {}).get(k, v["default"])
            for k, v in SETTINGS_SCHEMA.items()}


def _run(cmd):
    return subprocess.run(["ffmpeg", "-y", "-v", "error", *map(str, cmd)]).returncode == 0


def _h264_encoder():
    """Hardware H.264 (VideoToolbox) on macOS when a real test encode succeeds, else libx264.
    Probed once per process, so Windows/Linux (or a Mac FFmpeg without VideoToolbox) render
    out of the box."""
    global _ENCODER
    if _ENCODER is None:
        _ENCODER = "libx264"
        if sys.platform == "darwin":
            test = subprocess.run(["ffmpeg", "-hide_banner", "-v", "error", "-f", "lavfi", "-i",
                                   "color=c=black:s=256x144:r=30:d=0.2", "-frames:v", "3",
                                   "-c:v", "h264_videotoolbox", "-b:v", "500k", "-f", "null", "-"],
                                  capture_output=True)
            if test.returncode == 0:
                _ENCODER = "h264_videotoolbox"
    return _ENCODER


def _cfr_args():
    """Constant-frame-rate output flag: -fps_mode on modern FFmpeg (>= 5.1), the legacy -vsync
    on older Windows/Linux builds. Probed once per process."""
    global _CFR
    if _CFR is None:
        ok = subprocess.run(["ffmpeg", "-hide_banner", "-v", "error", "-f", "lavfi", "-i",
                             "color=c=black:s=64x64:r=30:d=0.1", "-fps_mode", "cfr",
                             "-f", "null", "-"], capture_output=True).returncode == 0
        _CFR = ["-fps_mode", "cfr"] if ok else ["-vsync", "cfr"]
    return _CFR


def _vcodec(bitrate, draft):
    """Video encoder args (same for every scene of a run, so `concat -c copy` stays valid)."""
    if _h264_encoder() == "h264_videotoolbox":
        return ["-c:v", "h264_videotoolbox", "-b:v", bitrate, "-profile:v", "high", "-bf", 0,
                *color.TAG_ARGS]
    return ["-c:v", "libx264", "-preset", "veryfast" if draft else "medium", "-b:v", bitrate,
            "-profile:v", "high", "-bf", 0, *color.TAG_ARGS]


def _concat_list(paths):
    """FFmpeg concat-demuxer file list (forward slashes work on every OS, incl. Windows)."""
    return "".join("file '{}'\n".format(Path(p).resolve().as_posix().replace("'", r"'\''"))
                   for p in paths)


def _has_audio(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a",
                          "-show_entries", "stream=index", "-of", "csv=p=0", str(path)],
                         capture_output=True, encoding="utf-8", errors="replace").stdout
    return bool(out.strip())


def _duration(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                          "-of", "csv=p=0", str(path)], capture_output=True, encoding="utf-8", errors="replace").stdout
    try:
        return float(out.strip())
    except ValueError:
        return 0.0


def _source(clip_id, index, settings, draft):
    if clip_id in BUMPERS:  # relative bumper paths are relative to the project folder
        p = str(settings.get(clip_id, {}).get("file_path") or "").strip()
        p = p and str(ROOT / Path(p).expanduser())  # (absolute paths are kept as-is)
    else:
        clip = index["clips"].get(clip_id, {})
        proxy = clip.get("proxy_path")
        p = proxy if draft and proxy and Path(proxy).exists() else clip.get("path")
    return Path(p).expanduser() if p and Path(p).expanduser().is_file() else None


# ---------------------------------------------------------------- auto-exposure ------------
def _measure_luma(path):
    """Average luminance (signalstats YAVG, 0-255) over the clip's key frames, or None."""
    out = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-skip_frame", "nokey",
                          "-i", str(path), "-an", "-sn", "-dn", "-vf",
                          (color.sdr_filter(path) or "format=yuv420p") +
                          ",signalstats,metadata=print:key=lavfi.signalstats.YAVG:file=-",
                          "-f", "null", "-"], capture_output=True, encoding="utf-8", errors="replace").stdout
    vals = []
    for line in out.splitlines():
        if "YAVG=" in line:
            try:
                vals.append(float(line.split("=", 1)[1]))
            except ValueError:
                pass
    return sum(vals) / len(vals) if vals else None


def _clip_luma(cid, index):
    """Cached YAVG of a clip (measured on its proxy when available: fast, same exposure).
    The cache lives in media_index.json and is invalidated when the measured file changes."""
    clip = index["clips"].get(cid, {})
    proxy = clip.get("proxy_path")
    src = Path(proxy if proxy and Path(proxy).is_file() else clip.get("path") or "")
    if not src.is_file():
        return None
    st = src.stat()
    key = {"src": str(src), "size": st.st_size, "mtime": round(st.st_mtime, 3)}
    cached = clip.get("luma") or {}
    if all(cached.get(k) == v for k, v in key.items()) and cached.get("yavg") is not None:
        return cached["yavg"]
    yavg = _measure_luma(src)
    if yavg is not None:
        yavg = round(yavg, 1)  # as it is read back later: the correction stays the same
        clip["luma"] = {**key, "yavg": yavg}
    return yavg


def _save_luma(workspace, index):
    """Keep new measurements in media_index.json, whoever started the render. The file is read
    again and only the `luma` fields are copied, so nothing else in it can be overwritten."""
    path = Path(workspace) / "media_index.json"
    try:
        disk = json.loads(path.read_text(encoding="utf-8"))
        new = {cid: c["luma"] for cid, c in index["clips"].items()
               if c.get("luma") and cid in disk["clips"]
               and disk["clips"][cid].get("luma") != c["luma"]}
        if not new:
            return
        for cid, luma in new.items():
            disk["clips"][cid]["luma"] = luma
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(disk, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)
    except (OSError, ValueError, KeyError) as e:  # only costs a new measurement next time
        print(f"[renderer] brightness cache not saved: {e}")


def _exposure_plan(chapters, index):
    """{clip_id: eq filter} evening out the plan's normal-light clips around the median
    luminance of the whole footage (weighted by clip length). Not the plan's own median: that
    moves with every removed chapter and would re-render all the others. Night/party/animated
    (tags) or low-light clips are protected."""
    scenes = [s for ch in chapters for s in ch["scenes"]]
    used = {x["clip_id"] for s in scenes for x in
            (s, *(s.get("overlays", []) if s.get("role") == "a_roll" else []))} - set(BUMPERS)
    luma, protected = {}, set()
    for cid in index["clips"]:
        y = _clip_luma(cid, index)
        if y is None:
            continue
        luma[cid] = y
        tags = {str(t).lower() for t in index["clips"].get(cid, {}).get("tags", [])}
        if NIGHT_TAGS & tags or y < NIGHT_Y:
            protected.add(cid)
    normal = sorted((luma[c], float(index["clips"][c].get("duration") or 1)) for c in luma
                    if c not in protected)
    if not normal:
        return {}, None, protected & used
    half, acc, ref = sum(w for _, w in normal) / 2, 0.0, normal[-1][0]
    for y, wgt in normal:  # time-weighted median
        acc += wgt
        if acc >= half:
            ref = y
            break
    ref = min(max(ref, EXPO_REF[0]), EXPO_REF[1])
    eqs = {}
    for cid, y in luma.items():
        if cid not in used or cid in protected or abs(ref - y) < EXPO_DEADBAND:
            continue
        x, t = min(max(y, 1.0), 254.0) / 255, ref / 255
        gamma = min(max(math.log(x) / math.log(t), EXPO_GAMMA[0]), EXPO_GAMMA[1])
        after = 255 * x ** (1 / gamma)
        bright = min(max((ref - after) / 255, -EXPO_BRIGHT), EXPO_BRIGHT)
        eqs[cid] = f"eq=gamma={gamma:.3f}:brightness={bright:.3f}"
    return eqs, ref, protected & used


# ---------------------------------------------------------------- scenes -------------------
def _scene_effects(scene):
    """Canonical effect list of a scene: `effects` may be a list of names or a dict
    {name: truthy}. Unknown names are warned about and ignored; [] when absent."""
    raw = scene.get("effects") or []
    names = [k for k, v in raw.items() if v] if isinstance(raw, dict) else \
        [raw] if isinstance(raw, str) else list(raw)
    names = {str(n).strip().lower() for n in names}
    for bad in sorted(names - set(EFFECTS)):
        print(f"[renderer] WARNING: unknown effect '{bad}' on {scene.get('scene_id')}, ignored")
    return [e for e in EFFECTS if e in names]


def _effect_filters(effects, w, h):
    """(video filter chain, audio filter chain) for the scene's effects ("" = none)."""
    v = []
    if "punch_in" in effects:  # centre zoom, cropped back to exactly w x h
        zw = round(w * PUNCH_IN_ZOOM / 2) * 2
        zh = round(h * PUNCH_IN_ZOOM / 2) * 2
        v.append(f"scale={zw}:{zh}:flags=bicubic,crop={w}:{h}:(iw-{w})/2:(ih-{h})/2,setsar=1")
    if "bw_dramatic" in effects:
        v.append(BW_DRAMATIC)
    return ",".join(v), (VOICE_DISTORT if "voice_distort" in effects else "")


def _is_image(path):
    return Path(str(path)).suffix.lower() in IMAGE_EXTS


def _is_audio(path):
    return Path(str(path)).suffix.lower() in AUDIO_EXTS


def _pos(value, default):
    """Positive float setting, else the default."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    return v if v > 0 and math.isfinite(v) else default


def _scene_meme(scene, max_cap=MEME_MAX_S, image_sec=IMAGE_MEME_S):
    """(path, seconds) of a scene's meme, or None. Accepts `meme_after` or `meme_insert` as
    {"file": ..., "max_sec": ...} or a bare path string. Relative paths are relative to the
    project folder. Clips: seconds = min(max_sec, max_cap) (the global meme_max_sec cap);
    still images: seconds on screen = min(max_sec, image_sec). A missing file is warned about
    and skipped."""
    m = scene.get("meme_after") or scene.get("meme_insert")
    if not m:
        return None
    m = {"file": m} if isinstance(m, str) else m if isinstance(m, dict) else {}
    f = str(m.get("file") or "").strip()
    cap = _pos(m.get("max_sec"), max_cap)
    p = Path(f).expanduser() if f else None
    p = p if p is None or p.is_absolute() else ROOT / p
    if not p or not p.is_file():
        print(f"[renderer] WARNING: meme '{f or '?'}' after {scene.get('scene_id')} not found, "
              f"skipped")
        return None
    return p, round(max(0.1, min(cap, image_sec if _is_image(p) else max_cap)), 3)


def _like_file():
    """The animated paw on the like button, None when it is missing."""
    f = MASCOT_DIR / "like.apng"
    return f if f.is_file() else None


def _cat_frames():
    """The drawings of the walking mascot, () when one is missing."""
    frames = tuple(MASCOT_DIR / f"walk_{i:02d}.png" for i in range(CAT_WALK[0]))
    return frames if all(f.is_file() for f in frames) else ()


def _scene_caption(scene):
    """(text, style) of a scene's on-screen text, or None. Intro and outro never have one."""
    c = scene.get("caption")
    text = c.get("text") if isinstance(c, dict) else None
    if not isinstance(text, str) or {scene.get("role"), scene.get("clip_id")} & set(BUMPERS):
        return None
    text = " ".join(unicodedata.normalize("NFC", text).split())[:CAPTION_MAX_CHARS].strip()
    style = c.get("style") or "title"
    if style not in CAPTION_STYLES:
        print(f"[renderer] WARNING: unknown caption style '{style}' on {scene.get('scene_id')}, "
              f"using title")
        style = "title"
    return (text, style) if text else None


def _caption_font(text):
    """Font file that covers `text` (else one that covers Turkish), None without Pillow/font."""
    try:
        from blocks.publish_kit import find_font
        for extra in (None, *CAPTION_EXTRA_FONTS):
            # (a preferred font is tried first, so the bold display fonts get their turn alone)
            found = find_font(text, extra)
            if found:
                return found
        print(f"[renderer] WARNING: no font has every character of '{text}'")
        return find_font()
    except ImportError:
        return None


def _caption_image(caption, dst, w, h):
    """Draw caption = (text, style, font file) for a w x h frame into a transparent PNG as small
    as the text. Returns its (x, y) in the frame."""
    from PIL import Image, ImageDraw, ImageFilter, ImageFont
    from blocks.publish_kit import _wrap_lines
    text, style, font_file = caption
    title, side = style == "title", min(w, h)
    size = round(side * CAPTION_SIZE[style])
    while True:  # one line, else two, else smaller
        font = ImageFont.truetype(font_file, size)
        for lines in ([text], _wrap_lines(text.split())) if title else ([text],):
            widths = [font.getlength(ln) for ln in lines]
            if max(widths) <= w * (0.86 if title else 0.5):
                break
        else:
            if size > 2:
                size -= max(1, size // 20)
                continue
        break
    top, bottom = font.getbbox("ĞÜŞİÖÇgy")[1::2]  # same line height whatever the letters are
    line_h, tw = bottom - top, math.ceil(max(widths))
    pad = math.ceil(size * (0.35 if title else 0.4))
    gap = round(size * 0.15)
    img = Image.new("RGBA", (tw + 2 * pad, line_h * len(lines) + gap * (len(lines) - 1) + 2 * pad))
    if title:  # white with a dark outline and a soft shadow: readable on any picture
        stroke, shift = max(1, size // 14), max(1, size // 16)
        spots = [(pad + (tw - lw) / 2, pad - top + i * (line_h + gap))
                 for i, lw in enumerate(widths)]
        d = ImageDraw.Draw(img)
        for (x, y), ln in zip(spots, lines):
            d.text((x + shift, y + shift), ln, font=font, fill=(0, 0, 0, 200), stroke_width=stroke,
                   stroke_fill=(0, 0, 0, 200))
        img = img.filter(ImageFilter.GaussianBlur(shift))
        d = ImageDraw.Draw(img)
        for (x, y), ln in zip(spots, lines):
            d.text((x, y), ln, font=font, fill="white", stroke_width=stroke, stroke_fill=(15, 15, 15))
        pos = (w - img.width) // 2, round(h * CAPTION_TOP)
    else:
        d = ImageDraw.Draw(img)
        d.rounded_rectangle((0, 0, img.width - 1, img.height - 1), radius=pad, fill=(255, 205, 40))
        d.text((pad, pad - top), text, font=font, fill=(20, 20, 20))
        margin = round(side * 0.05)
        pos = w - img.width - margin, margin
    img.save(dst)
    return pos


def _badge_image(text, font_file, kind, dst, w, h):
    """Draw a counter badge ("count": small, top-left) or its summary ("note": larger, low in the
    middle) into a transparent PNG as small as the text. Returns its (x, y) in the frame."""
    from PIL import Image, ImageDraw, ImageFont
    side = min(w, h)
    size = max(8, round(side * COUNTER_SIZE[kind]))
    font = ImageFont.truetype(font_file, size)
    while font.getlength(text) + 2 * math.ceil(size * 0.4) > w * 0.9 and size > 8:
        size -= max(1, size // 20)
        font = ImageFont.truetype(font_file, size)
    top, bottom = font.getbbox("ĞÜŞİÖÇgy")[1::2]
    pad = math.ceil(size * 0.4)
    img = Image.new("RGBA", (math.ceil(font.getlength(text)) + 2 * pad, bottom - top + 2 * pad))
    d = ImageDraw.Draw(img)
    note = kind == "note"
    d.rounded_rectangle((0, 0, img.width - 1, img.height - 1), radius=pad,
                        fill=(255, 205, 40, 235) if note else (15, 15, 15, 185))
    d.text((pad, pad - top), text, font=font, fill=(20, 20, 20) if note else (255, 215, 60))
    img.save(dst)
    margin = round(side * 0.05)
    return ((w - img.width) // 2, round(h * 0.72)) if note else (margin, margin)


def _sticker_chain(k, path, off, dur, w, h, fps):
    """(ffmpeg input args, filter for input k -> [s{k}], overlay x, y) of an image meme: aspect
    kept, fitted into STICKER_BOX of the frame, alpha fade in/out, shown from `off` for `dur`."""
    bw, bh = round(w * STICKER_BOX[0] / 2) * 2, round(h * STICKER_BOX[1] / 2) * 2
    m = max(2, round(h * STICKER_MARGIN))
    fd = min(STICKER_FADE_S, dur / 4)
    inputs = ["-loop", "1", "-framerate", fps, "-t", f"{dur + 0.2:.3f}", "-i", path]
    flt = (f"[{k}:v]format=rgba,scale={bw}:{bh}:force_original_aspect_ratio=decrease:"
           f"force_divisible_by=2,setsar=1,trim=duration={dur:.3f},"
           f"fade=t=in:st=0:d={fd:.3f}:alpha=1,fade=t=out:st={dur - fd:.3f}:d={fd:.3f}:alpha=1,"
           f"{RGBA_709},setpts=PTS-STARTPTS+{off:.3f}/TB[s{k}]")
    return inputs, flt, f"W-w-{m}", f"H-h-{m}"


def _render_scene(src, start, length, dst, w, h, fps, bitrate, mute=False, fade_out=0.0,
                  clean_speech=False, overlays=(), eq="", draft=True, effects=(), gain_db=0.0,
                  stickers=(), afade_out=0.0, sfx=None, caption=None, cat=(), like=None,
                  counter=(), note=None):
    """Cut + normalize one scene into H.264 + PCM .mov, exactly round(length*fps) frames long
    with the same duration of audio. mute=True replaces the original audio with silence;
    fade_out>0 fades video and audio at the end; overlays = [(src, clip_start, offset, dur,
    eq)] are composited over the picture; eq = exposure filter of the main clip ("" = none);
    effects = comedy effects (EFFECTS) on the composited picture / original audio; gain_db =
    static gain on the original audio (meme loudness match); stickers = [(image, offset, dur)]
    image memes overlaid last (never zoomed / desaturated by the effects); afade_out>0 = an
    extra audio-only fade at the end (meme clip cut at its cap); sfx = (sound file, seconds,
    gain_db): a sound-effect meme mixed (amix, normalize=0 + peak limiter) over the last
    `seconds` of the scene audio with a SFX_FADE_S fade-out; the sample count stays exact.
    caption = (text, style, font file): on-screen text above the whole picture.
    cat = drawings of the mascot that walks by above all that (effect cat_walk);
    like = animation of her paw on a like button (effect cat_like), faster in a shorter scene.
    counter = [(seconds, label, font file)]: filler-word counter badges in the top-left corner;
    note = (text, font file): the counter's summary over the last seconds of the scene.
    Returns the exact duration, or None on failure."""
    frames = max(1, round(length * fps))
    exact = frames / fps
    samples = round(exact * SR)
    # fps first: VFR phone / 25-60 fps camera clips -> constant target fps before anything else.
    # Square pixels at the display aspect (rotation already applied by FFmpeg), then fit inside
    # w x h and pad: a 9:16 clip in a 16:9 project is pillarboxed, never stretched.
    # Colour: converted to SDR BT.709 and labelled so, before anything is drawn or corrected.
    fit = lambda e, s: (f"fps={fps},scale=trunc(ih*dar/2)*2:ih,setsar=1,"
                        f"scale={w}:{h}:force_original_aspect_ratio=decrease:force_divisible_by=2,"
                        f"{''.join(f + ',' for f in (color.sdr_filter(s), e) if f)}"
                        f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,{color.TAG}")
    inputs = ["-ss", f"{start:.3f}", "-t", f"{exact + 1:.3f}", "-i", src]
    fc, last = [f"[0:v]setpts=PTS-STARTPTS,{fit(eq, src)}[base]"], "base"
    for k, (osrc, ostart, off, dur, oeq) in enumerate(overlays, 1):
        inputs += ["-ss", f"{ostart:.3f}", "-t", f"{dur + 0.5:.3f}", "-i", osrc]
        fc += [f"[{k}:v]setpts=PTS-STARTPTS,{fit(oeq, osrc)},trim=duration={dur:.3f},"
               f"setpts=PTS-STARTPTS+{off:.3f}/TB[o{k}]",
               f"[{last}][o{k}]overlay=eof_action=pass:"
               f"enable='between(t,{off:.3f},{off + dur:.3f})'[v{k}]"]
        last = f"v{k}"
    vfx, afx = _effect_filters(effects, w, h)
    if vfx:  # after the overlays: the whole composited frame gets the look / zoom
        fc.append(f"[{last}]{vfx}[fx]")
        last = "fx"
    for n, (spath, soff, sdur) in enumerate(stickers):  # image memes: on top of everything
        soff = min(max(0.0, soff), max(0.0, exact - 0.2))
        sdur = min(sdur, exact - soff)
        if sdur < 0.2:
            continue
        k = sum(1 for x in inputs if x == "-i")
        s_in, s_flt, sx, sy = _sticker_chain(k, spath, soff, sdur, w, h, fps)
        inputs += s_in
        if like:  # its corner is taken: the picture goes to the left
            sx = f"W-w-({sx})"
        fc += [s_flt, f"[{last}][s{k}]overlay=x={sx}:y={sy}:eof_action=pass:"
                      f"enable='between(t,{soff:.3f},{soff + sdur:.3f})'[st{n}]"]
        last = f"st{n}"
    gap, longest, fd = CAPTION_S
    cdur = min(longest, exact - 2 * gap)
    if caption and cdur >= 2 * fd:  # (in a shorter scene nobody could read it)
        png = Path(dst).with_suffix(".png")
        try:
            x, y = _caption_image(caption, png, w, h)
        except (ImportError, OSError, ValueError) as e:
            print(f"[renderer] caption could not be drawn: {e}")
            return None
        k = sum(1 for a in inputs if a == "-i")
        inputs += ["-loop", "1", "-framerate", fps, "-t", f"{cdur + 0.2:.3f}", "-i", png]
        fc += [f"[{k}:v]format=rgba,trim=duration={cdur:.3f},fade=t=in:st=0:d={fd}:alpha=1,"
               f"fade=t=out:st={cdur - fd:.3f}:d={fd}:alpha=1,{RGBA_709},"
               f"setpts=PTS-STARTPTS+{gap}/TB[ci]",
               f"[{last}][ci]overlay=x={x}:y={y}:eof_action=pass:"
               f"enable='between(t,{gap:.3f},{gap + cdur:.3f})'[cap]"]
        last = "cap"
    badges = []  # (png, offset, duration, fade in, fade out, "count" | "note")
    for i, (t, label, font) in enumerate(counter):
        off = min(max(0.0, t - COUNTER_LEAD_S), exact)
        nxt = counter[i + 1][0] - COUNTER_LEAD_S if i + 1 < len(counter) else exact
        badges.append((label, font, off, min(COUNTER_S[0], nxt - off, exact - off), "count"))
    if note:
        off = max(0.0, exact - filler_counter.SUMMARY_S)
        badges.append((*note, off, exact - off, "note"))
    for n, (label, font, off, bdur, kind) in enumerate(badges):
        if bdur < 0.2:
            continue
        png = Path(dst).with_name(f"{Path(dst).stem}_{kind}{n}.png")
        try:
            x, y = _badge_image(label, font, kind, png, w, h)
        except (ImportError, OSError, ValueError) as e:
            print(f"[renderer] counter could not be drawn: {e}")
            return None
        fi, fo = COUNTER_S[1], min(COUNTER_S[2], bdur / 3)
        k = sum(1 for a in inputs if a == "-i")
        inputs += ["-loop", "1", "-framerate", fps, "-t", f"{bdur + 0.2:.3f}", "-i", png]
        fc += [f"[{k}:v]format=rgba,trim=duration={bdur:.3f},fade=t=in:st=0:d={fi}:alpha=1,"
               f"fade=t=out:st={bdur - fo:.3f}:d={fo:.3f}:alpha=1,{RGBA_709},"
               f"setpts=PTS-STARTPTS+{off:.3f}/TB[bd{n}]",
               f"[{last}][bd{n}]overlay=x={x}:y={y}:eof_action=pass:"
               f"enable='between(t,{off:.3f},{off + bdur:.3f})'[bo{n}]"]
        last = f"bo{n}"
    if cat:
        _, rate, cdur, width = CAT_WALK
        cdur = min(cdur, exact)
        off = (exact - cdur) / 2
        k = sum(1 for a in inputs if a == "-i")
        pattern = str(Path(cat[0]).parent).replace("%", "%%") + "/walk_%02d.png"
        inputs += ["-loop", "1", "-framerate", rate, "-t", f"{cdur + 0.2:.3f}", "-i", pattern]
        fc += [f"[{k}:v]format=rgba,scale={round(w * width / 2) * 2}:-2,setsar=1,{RGBA_709},"
               f"setpts=PTS-STARTPTS+{off:.3f}/TB[kitty]",
               f"[{last}][kitty]overlay=x='-w+(W+w)*(t-{off:.3f})/{cdur:.3f}':y=H-h:"
               f"eof_action=pass:enable='between(t,{off:.3f},{off + cdur:.3f})'[cat]"]
        last = "cat"
    if like:
        full, width = CAT_LIKE
        cdur = min(full, exact)
        off = (exact - cdur) / 2
        k = sum(1 for a in inputs if a == "-i")
        inputs += ["-i", like]
        fc += [f"[{k}:v]format=rgba,scale={round(w * width / 2) * 2}:-2,setsar=1,{RGBA_709},"
               f"setpts=(PTS-STARTPTS)*{cdur / full:.4f}+{off:.3f}/TB[paw]",
               f"[{last}][paw]overlay=x=W-w:y=H-h:eof_action=pass:"
               f"enable='between(t,{off:.3f},{off + cdur:.3f})'[like]"]
        last = "like"
    vfade = afade = ""
    if fade_out > 0:
        st = max(0.0, exact - fade_out)
        vfade = f",fade=t=out:st={st:.3f}:d={fade_out:.3f}"
        afade = f",afade=t=out:st={st:.3f}:d={fade_out:.3f}"
    elif afade_out > 0:
        afade_out = min(afade_out, exact / 2)
        afade = f",afade=t=out:st={max(0.0, exact - afade_out):.3f}:d={afade_out:.3f}"
    # tpad + trim: exact frame count even if the source ends a little early
    fc.append(f"[{last}]tpad=stop_mode=clone:stop=-1,trim=end_frame={frames},"
              f"setpts=PTS-STARTPTS{vfade},format=yuv420p,{color.TAG}[v]")
    if not mute and _has_audio(src):
        a_in, clean = "0:a:0", (f",{SPEECH_CLEAN}" if clean_speech else "")
        # pitch/tempo effects run BEFORE apad+atrim, so the sample count stays exact
        clean += (f",volume={gain_db:.2f}dB" if gain_db else "") + (f",{afx}" if afx else "")
    else:  # silent track so every segment has identical streams
        a_in, clean = f"{sum(1 for x in inputs if x == '-i')}:a", ""
        inputs += ["-f", "lavfi", "-i", f"anullsrc=r={SR}:cl=stereo"]
    fmt = "aformat=sample_fmts=flt:channel_layouts=stereo"
    base = (f"[{a_in}]asetpts=PTS-STARTPTS,aresample={SR}:async=1:first_pts=0{clean},"
            f"apad,atrim=end_sample={samples}")
    if sfx:  # sound-effect meme: mixed BEFORE the scene's fade so a closing fade covers both
        xpath, xdur, xgain = sfx
        xdur = min(float(xdur), exact)
        xf = min(SFX_FADE_S, xdur / 2)
        delay = round(max(0.0, exact - xdur) * SR)  # the effect ends with the scene
        k = sum(1 for x in inputs if x == "-i")
        inputs += ["-t", f"{xdur + 0.2:.3f}", "-i", xpath]
        fc += [f"{base},{fmt}[ab]",
               f"[{k}:a:0]asetpts=PTS-STARTPTS,aresample={SR}:first_pts=0,{fmt},"
               f"atrim=duration={xdur:.3f},volume={xgain:.2f}dB,"
               f"afade=t=out:st={xdur - xf:.3f}:d={xf:.3f},adelay={delay}S:all=1[sx]",
               f"[ab][sx]amix=inputs=2:duration=first:dropout_transition=0:normalize=0,"
               f"alimiter=limit={SFX_LIMIT}:level=false:latency=true,"
               f"apad,atrim=end_sample={samples}{afade},{fmt}[a]"]
    else:
        fc.append(f"{base}{afade},{fmt}[a]")
    ok = _run([*inputs, "-filter_complex", ";".join(fc), "-map", "[v]", "-map", "[a]",
               *_cfr_args(), "-r", fps, "-t", f"{exact:.6f}",
               *_vcodec(bitrate, draft), *PCM, "-map_metadata", -1, "-dn", dst])  # drop DJI timecode/data tracks
    return exact if ok else None


def _cached_scene(scene_dir, used, src, start, length, dst, w, h, fps, *args, **kw):
    """_render_scene, but a part whose inputs did not change comes from scene_dir (None = no
    cache). Returns (part path, exact duration or None). The key hashes every argument, files as
    (path, size, mtime), plus the codec and the constants behind the filters."""
    key = hashlib.sha256(json.dumps(
        [CACHE_VERSION, src, start, length, w, h, fps, args, kw, _vcodec("", False),
         PCM, SPEECH_CLEAN, PUNCH_IN_ZOOM, BW_DRAMATIC, VOICE_DISTORT, STICKER_BOX, STICKER_MARGIN,
         STICKER_FADE_S, SFX_FADE_S, SFX_LIMIT,
         *([CAPTION_S, CAPTION_SIZE, CAPTION_TOP] if kw.get("caption") else []),
         *([CAT_WALK] if kw.get("cat") else []), *([CAT_LIKE] if kw.get("like") else []),
         *([COUNTER_S, COUNTER_LEAD_S, COUNTER_SIZE, filler_counter.SUMMARY_S]
           if kw.get("counter") or kw.get("note") else [])],
        sort_keys=True, default=_file_sig).encode()).hexdigest()[:20]
    keep = scene_dir / f"{key}.mov" if scene_dir else None
    if keep and keep.is_file():
        used.add(keep.name)
        return keep, max(1, round(length * fps)) / fps
    dur = _render_scene(src, start, length, dst, w, h, fps, *args, **kw)
    if keep and dur is not None and _move(dst, keep):  # only finished parts get in
        used.add(keep.name)
        return keep, dur
    return dst, dur


def _render_meme(job, seg_dir, scene_dir, used, w, h, fps, bitrate, draft, target_lufs):
    """Render a scene's meme cutaway (job["meme"] = (path, cap)) as its own normalized
    segment: same geometry / fps / codec / PCM rate as every scene, cut to its first `cap`
    seconds (with a short MEME_FADE_S audio fade-out when it was longer), its loudness matched
    to target_lufs (the chapter is mastered afterwards anyway). Takes the scene's final fade
    when it closes the video. Returns (part, exact duration) or (None, None)."""
    path, cap = job["meme"]
    full = _duration(path)
    length = min(full, cap) if full > 0 else cap
    cut = full <= 0 or full > cap + 0.05
    lufs = _loudness(["-t", f"{length:.3f}", "-i", path]) if _has_audio(path) else None
    gain = 0.0 if lufs is None else min(max(target_lufs - lufs, MEME_GAIN_DB[0]),
                                        MEME_GAIN_DB[1])
    fade = min(job["fade"], length / 2) if job["fade"] else 0.0
    part = seg_dir / f"{job['scene_id']}_meme.mov"
    part, dur = _cached_scene(scene_dir, used, path, 0.0, length, part, w, h, fps, bitrate, False,
                              fade, False, (), "", draft, (), gain,
                              afade_out=MEME_FADE_S if cut else 0.0)
    if dur is None:
        print(f"[renderer] WARNING: meme {path.name} after {job['scene_id']} failed to render, "
              f"skipped")
        return None, None
    print(f"[renderer] meme cutaway after {job['scene_id']}: {path.name} ({dur:.2f}s"
          + (f", cut from {full:.1f}s + fade-out" if cut and full > 0 else "")
          + (f", {gain:+.1f} dB" if lufs is not None else ", silent") + ")")
    return part, dur


def _sfx_gain(path, length, target_lufs):
    """Static gain (dB) that puts a sound-effect meme SFX_REL_DB under target_lufs, measured on
    the part that is actually used; SFX_FALLBACK_DB when it is too short to measure."""
    lufs = _loudness(["-t", f"{length:.3f}", "-i", path])
    if lufs is None:
        return SFX_FALLBACK_DB, None
    return min(max(target_lufs + SFX_REL_DB - lufs, SFX_GAIN_DB[0]), SFX_GAIN_DB[1]), lufs


def _concat(parts, dst):
    """Lossless concat of identically encoded files."""
    lst = dst.with_suffix(".txt")
    lst.write_text(_concat_list(parts), encoding="utf-8")
    # -xerror: without it a damaged part ends the video there and FFmpeg still reports success
    ok = _run(["-xerror", "-f", "concat", "-safe", 0, "-i", lst, "-map", "0:v:0", "-map", "0:a:0",
               "-c", "copy", dst])
    lst.unlink(missing_ok=True)
    return ok


# ---------------------------------------------------------------- music --------------------
def _load_tracks(workspace):
    """Playlist from audio_plan.json (falls back to the single legacy "track")."""
    try:
        plan = json.loads((Path(workspace) / "audio_plan.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    names = [t.get("track") for t in plan.get("tracks", [])] or [plan.get("track")]
    paths = [Path(n).expanduser() for n in names if n]
    for p in paths:
        if not p.is_file():
            print(f"[renderer] WARNING: music file {p} not found, skipped")
    return [p for p in paths if p.is_file()]


def _load_beat_grids(settings, workspace):
    """{resolved track path: sorted beat times} from audio_plan.json (only with beat sync on:
    the director snapped B-roll cuts to these, so a silence trim must keep their phase)."""
    if not settings.get("audio", {}).get("beat_sync_enabled"):
        return {}
    try:
        plan = json.loads((Path(workspace) / "audio_plan.json").read_text(encoding="utf-8"))
        grids = {}
        for t in plan.get("tracks") or [plan]:
            if t.get("track") and t.get("beats"):
                grids[str(Path(t["track"]).expanduser().resolve())] = sorted(
                    float(b) for b in t["beats"])
        return grids
    except (OSError, ValueError, AttributeError, TypeError):
        return {}


def _detect_silence(track):
    """(lead, tail): seconds of silence at the very start / end of an audio file."""
    dur = _duration(track)
    err = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-i", str(track), "-vn", "-af",
                          f"silencedetect=noise={SILENCE_DB:g}dB:d={SILENCE_MIN_S:g}",
                          "-f", "null", "-"], capture_output=True, encoding="utf-8", errors="replace").stderr
    runs, start = [], None
    for kind, val in re.findall(r"silence_(start|end): (-?[\d.]+)", err):
        if kind == "start":
            start = float(val)
        elif start is not None:
            runs.append((start, float(val)))
            start = None
    if start is not None:  # silence running into the end of the file
        runs.append((start, dur))
    if not dur:
        return 0.0, 0.0
    lead = next((e for s, e in runs if s <= SILENCE_EDGE_S), 0.0)
    tail = next((dur - s for s, e in reversed(runs) if e >= dur - SILENCE_EDGE_S), 0.0)
    lead, tail = min(max(lead, 0.0), SILENCE_MAX_TRIM_S), min(max(tail, 0.0), SILENCE_MAX_TRIM_S)
    if dur - lead - tail < 2.0:  # (nearly) silent file: leave it alone
        return 0.0, 0.0
    return round(lead, 3), round(tail, 3)


def _track_silence(track, out_dir):
    """Cached _detect_silence per audio file (invalidated when the file changes)."""
    path, key, sig = out_dir / SILENCE_CACHE, str(Path(track).resolve()), _file_sig(track)
    try:
        cache = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cache = {}
    hit = cache.get(key) or {}
    params = [SILENCE_DB, SILENCE_MIN_S, SILENCE_EDGE_S, SILENCE_MAX_TRIM_S]
    if hit.get("sig") == sig and hit.get("params") == params:
        return hit["lead"], hit["tail"]
    lead, tail = _detect_silence(track)
    cache[key] = {"sig": sig, "params": params, "lead": lead, "tail": tail}
    try:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(cache, indent=2), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        pass
    return lead, tail


def _music_trim(track, out_dir, grids):
    """(start, end) of the playable part of a track: leading/trailing silence removed. With a
    beat grid the lead cut is a whole number of beats (>= the silence), so beat-snapped cuts
    still land on the beat. end None = to the end of the file."""
    lead, tail = _track_silence(track, out_dir)
    beats = grids.get(str(Path(track).resolve()), [])
    if lead > 0 and len(beats) > 1:
        lead = next((b - beats[0] for b in beats if b - beats[0] >= lead - 1e-3), lead)
    end = None
    if tail > 0:
        dur = _duration(track)
        end = round(dur - tail, 3) if dur - tail - lead >= 2.0 else None
    return round(lead, 3), end


def _bed_path(track, cache_dir, trim):
    """Cached bed of a track; another name when the audio file or its trim changes."""
    return cache_dir / f"bed_{_digest([_file_sig(track), *trim])}.wav"


def _music_bed(track, cache_dir, seg_dir, trim=(0.0, None)):
    """Decode a track once to 48 kHz stereo PCM WAV (loops gaplessly and reliably, unlike
    compressed formats with priming/VBR seek issues), cut to `trim` = (start, end) so silent
    intros/tails never reach a B-roll span or the loop seam. The WAV stays in cache_dir for
    later renders (draft and final share it). Returns the WAV path or None."""
    start, end = trim
    dst = _bed_path(track, cache_dir, trim)
    tmp = seg_dir / dst.name  # decoded aside: a cancelled render leaves no half bed in the cache
    cut = []
    if start > 0 or end:
        cut = ["-af", f"atrim=start={start:.3f}" + (f":end={end:.3f}" if end else "")
               + ",asetpts=PTS-STARTPTS"]
    if dst.is_file() or (_run(["-i", track, "-vn", "-map", "0:a:0", *cut, *PCM, tmp])
                         and _move(tmp, dst)):
        return dst if _duration(dst) > 1.0 else None
    return None


def _music_spans(timeline):
    """timeline = [(t0, t1, musical)]. Back-to-back musical scenes merge into one continuous
    span; spans shorter than MUSIC_MIN_S are skipped. Returns (spans, skipped_count)."""
    spans = []
    for a, b, musical in timeline:
        if not musical:
            continue
        if spans and a - spans[-1][1] <= 1e-3:
            spans[-1][1] = b
        else:
            spans.append([a, b])
    keep = [(a, b) for a, b in spans if b - a >= MUSIC_MIN_S - 1e-3]
    return keep, len(spans) - len(keep)


def _music_gain(spans, total, floor, level=1.0):
    """Music volume over time: `floor` under speech (0 = off, else ducked level), `level` over
    each span. J-cut: fade-in starts MUSIC_LEAD_S before the span; L-cut: fade-out centred on
    the span end. Ramps scale down for short spans and are clamped to [0, total]."""
    envs = []
    for a, b in spans:
        length = b - a
        x0 = max(0.0, a - MUSIC_LEAD_S)
        x1 = max(x0 + MIN_RAMP_S, min(x0 + MUSIC_FADE_IN_S, a + 0.25 * length))
        fo = max(MIN_RAMP_S, min(MUSIC_FADE_OUT_S, 0.3 * length))
        y1 = min(total, b + fo / 2)
        y0 = max(x1, y1 - fo)
        y1 = max(y1, y0 + MIN_RAMP_S)
        envs.append(f"clip(min((t-{x0:.3f})/{x1 - x0:.3f},({y1:.3f}-t)/{y1 - y0:.3f}),0,1)")
    floor = min(floor, level)
    if not envs:
        return f"{floor:.3f}"
    env = envs[0]
    for e in envs[1:]:
        env = f"max({env},{e})"
    return f"{floor:.3f}+{level - floor:.3f}*{env}"


def _measure_audio(inputs, peak=False):
    """EBU R128 numbers of ffmpeg `inputs`' audio: {"I", "Threshold", "LRA"[, "Peak"]}, or None if
    silent / failed. The ebur128 filter instead of loudnorm: same numbers, but loudnorm works at
    192 kHz and takes a minute for a 20-minute chapter."""
    err = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", *map(str, inputs), "-vn", "-af",
                          "ebur128=framelog=verbose" + (":peak=true" if peak else ""), "-f", "null", "-"],
                         capture_output=True, encoding="utf-8", errors="replace").stderr
    found = {}
    for key, val in re.findall(r"^ +(I|Threshold|LRA|Peak): +(\S+) (?:LUFS|LU|dBFS)", err, re.M):
        found.setdefault(key, float(val))  # (the second Threshold belongs to the loudness range)
    ok = {"I", "Threshold", "LRA", *(["Peak"] if peak else [])} <= found.keys()
    return found if ok and all(map(math.isfinite, found.values())) and found["I"] > -70 else None


def _loudness(inputs):
    """Integrated loudness (LUFS) of ffmpeg `inputs`' audio, or None if silent / failed."""
    m = _measure_audio(inputs)
    return m["I"] if m else None


def _dialogue_lufs(parts, seg_dir, stem):
    """Loudness of a chapter's spoken (a_roll) audio: the reference the music is matched to."""
    if not parts:
        return None
    lst = seg_dir / f"{stem}_dialogue.txt"
    lst.write_text(_concat_list(parts), encoding="utf-8")
    val = _loudness(["-f", "concat", "-safe", 0, "-i", lst])
    lst.unlink(missing_ok=True)
    return val


def _mix_music(video, bed, spans, total, floor, dst, level=1.0, gain_db=0.0):
    """Mix the looped music bed under the chapter (PCM out, video copied). The bed is looped
    indefinitely and trimmed to the exact chapter length, so it never runs out. gain_db
    loudness-matches the bed to the dialogue; `level` is the music volume on B-roll spans."""
    n = round(total * SR)
    fi, fo = min(FADE_IN_S, total / 4), min(FADE_OUT_S, total / 4)
    fc = (f"[1:a]asetpts=PTS-STARTPTS,apad,atrim=end_sample={n},volume={gain_db:.2f}dB,"
          f"volume='{_music_gain(spans, total, floor, level)}':eval=frame,"
          f"afade=t=in:d={fi:.2f},afade=t=out:st={total - fo:.3f}:d={fo:.2f}[m];"
          f"[0:a][m]amix=inputs=2:duration=first:normalize=0,"
          f"aformat=sample_fmts=flt:channel_layouts=stereo[a]")
    return _run(["-i", video, "-stream_loop", -1, "-i", bed, "-filter_complex", fc,
                 "-map", "0:v:0", "-map", "[a]", "-c:v", "copy", *PCM, dst])


# ---------------------------------------------------------------- mastering / encode -------
def _measure_loudnorm(video, target):
    """loudnorm's own measurement as options for its second pass, "" if silent / failed. Slow, but
    its target_offset is needed: without it a chapter with loud knocks ends up to 6 LU too quiet."""
    err = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-i", str(video), "-vn", "-af",
                          f"{target}:print_format=json", "-f", "null", "-"],
                         capture_output=True, encoding="utf-8", errors="replace").stderr
    try:
        m = json.loads(err[err.rindex("{"):err.rindex("}") + 1])
        if float(m["input_i"]) <= -70:
            return ""
        return (f":measured_I={m['input_i']}:measured_TP={m['input_tp']}:measured_LRA={m['input_lra']}:"
                f"measured_thresh={m['input_thresh']}:offset={m['target_offset']}:linear=true")
    except (ValueError, KeyError):
        return ""


def _master(video, lufs, dst):
    """Bring a chapter to the target loudness, the same for every chapter regardless of its
    speech/music balance: a plain gain when its peaks and range allow it, else two-pass loudnorm
    (which would itself pick that same gain, only much slower). Single-pass if measuring fails. PCM out."""
    target = f"loudnorm=I={lufs:g}:TP={TRUE_PEAK_DB}:LRA={LRA}"
    m = _measure_audio(["-i", video], peak=True)
    if m and m["LRA"] <= LRA and m["Peak"] + lufs - m["I"] <= TRUE_PEAK_DB:
        flt = f"volume={lufs - m['I']:.2f}dB"
    else:
        flt = f"{target}{_measure_loudnorm(video, target) if m else ''},aresample={SR}"
    return _run(["-i", video, "-map", "0:v:0", "-map", "0:a:0", "-c:v", "copy",
                 "-af", flt, *PCM, dst])


def _encode(src, dst):
    """The single AAC encode of an output file (video stream copied)."""
    return _run(["-i", src, "-map", "0:v:0", "-map", "0:a:0", "-c:v", "copy", *AAC,
                 "-movflags", "+faststart", dst])


def _delete(files):
    """Drop intermediates that are no longer needed (a 4K chapter is several GB per step)."""
    for f in files:
        try:
            f.unlink(missing_ok=True)
        except OSError:  # still open somewhere: the whole folder goes at the end of the run
            pass


def _stage(cur, nxt, step, label):
    """Run one PCM processing step; keep the previous file if it fails."""
    if step(nxt):
        _delete([cur])
        return nxt
    nxt.unlink(missing_ok=True)
    print(f"[renderer] {label} failed, continuing without it")
    return cur


def _move(src, dst):
    """Put a finished file in place of the old one; False (old file kept) if that fails, e.g.
    the old file is open in a player on Windows."""
    for wait in (0.2, 0.5, 1.0, None):  # a virus scanner lets go of a fresh file in a moment
        try:
            src.replace(dst)
            return True
        except OSError as e:
            if wait is None or not isinstance(e, PermissionError):
                print(f"[renderer] could not replace {dst.name}: {e}")
                return False
            time.sleep(wait)


# ---------------------------------------------------------------- chapter cache ------------
def _file_sig(path):
    """(path, size, mtime) of a source file: any re-export/re-proxy invalidates the chapter.
    A converted file (HDR, BT.601) adds its colour filter, which names the table version."""
    if not path:
        return None
    try:
        st = Path(path).stat()
    except OSError:
        return [str(path), None, None]
    sdr = color.sdr_filter(path)
    return [str(path), st.st_size, round(st.st_mtime, 3), *([sdr] if sdr else [])]


def _digest(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str).encode()).hexdigest()[:20]


def _chapter_hash(jobs, track, render_key):
    """Deterministic hash of everything a chapter's output depends on. Optional job keys
    (`effects`, `meme`) only exist when set, so plans without them keep their old hashes."""
    return _digest({
        "render": render_key,
        "track": _file_sig(track),
        "scenes": [{**{k: v for k, v in j.items() if k not in ("src", "overlays", "part", "meme")},
                    "src": _file_sig(j["src"]),
                    "overlays": [[_file_sig(o[0]), *o[1:]] for o in j["overlays"]],
                    **({"fx": [PUNCH_IN_ZOOM, BW_DRAMATIC, VOICE_DISTORT]} if j.get("effects")
                       else {}),
                    **({"cap": [CAPTION_S, CAPTION_SIZE, CAPTION_TOP]} if j.get("caption") else {}),
                    **({"counter_v": [COUNTER_S, COUNTER_LEAD_S, COUNTER_SIZE, filler_counter.SUMMARY_S]}
                       if j.get("counter") or j.get("note") else {}),
                    **({"cat": [CAT_WALK, [_file_sig(f) for f in _cat_frames()]]}
                       if "cat_walk" in j.get("effects", ()) else {}),
                    **({"like": [CAT_LIKE, _file_sig(_like_file())]}
                       if "cat_like" in j.get("effects", ()) and _like_file() else {}),
                    **({"meme": [_file_sig(j["meme"][0]), j["meme"][1], MEME_GAIN_DB,
                                 [STICKER_BOX, STICKER_MARGIN, STICKER_FADE_S]
                                 if _is_image(j["meme"][0]) else
                                 ["sfx", SFX_FADE_S, SFX_REL_DB, SFX_GAIN_DB, SFX_FALLBACK_DB,
                                  SFX_LIMIT] if _is_audio(j["meme"][0]) else MEME_FADE_S]}
                       if j.get("meme") else {})}
                   for j in jobs],
    })


def _read_manifest(out_dir, draft):
    try:
        return json.loads((out_dir / (CACHE_MANIFEST if draft else CACHE_MANIFEST_4K))
                          .read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _adopt_old_4k(out_dir):
    """Older versions had one cache for both modes: after a 4K render the plain chapter names
    held 4K. Give those files their 4K names instead of letting a draft overwrite them."""
    man = _read_manifest(out_dir, True)
    if not man or man.get("draft_mode") is not False:
        return
    for old in [*out_dir.glob("chapter_*.mp4"), *(out_dir / CACHE_DIR).glob("chapter_*.wav")]:
        if not old.stem.endswith("_4k"):
            _move(old, old.with_name(f"{old.stem}_4k{old.suffix}"))
    man["chapters"] = {f"{stem}_4k": v for stem, v in man.get("chapters", {}).items()}
    _save_manifest(out_dir, man)
    (out_dir / CACHE_MANIFEST).unlink(missing_ok=True)


def _load_manifest(out_dir, draft):
    """Cache manifest of this render mode; empty (full re-render) when the format changed."""
    _adopt_old_4k(out_dir)
    man = _read_manifest(out_dir, draft)
    if man and man.get("version") == CACHE_VERSION:
        return man
    if man:
        print("[renderer] chapter cache outdated: full re-render")
    return {"version": CACHE_VERSION, "draft_mode": draft, "chapters": {}, "final": None,
            # (older versions listed both modes in one manifest)
            "degraded": (man or _read_manifest(out_dir, not draft) or {}).get("degraded", [])}


def _save_manifest(out_dir, man):
    path = out_dir / (CACHE_MANIFEST if man["draft_mode"] else CACHE_MANIFEST_4K)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(man, indent=2), encoding="utf-8")
    tmp.replace(path)


def _assemble(chapters, dst, seg_dir):
    """final_draft.mp4 from [(chapter mp4, cached PCM audio)]: video stream-copied from the
    chapter files, the lossless PCM masters concatenated, ONE AAC encode. A single chapter is the
    whole video already: the same file under a second name, so a long 4K video is on disk once."""
    if len(chapters) == 1:
        try:
            os.link(chapters[0][0], dst)
            os.utime(dst)  # a cached chapter is older than the plan, the video made of it is not
            return True
        except OSError:  # a disk without hard links: write it
            pass
    lists = []
    for k, files in enumerate(zip(*chapters)):
        lst = seg_dir / f"final_{k}.txt"
        lst.write_text(_concat_list(files), encoding="utf-8")
        lists.append(lst)
    ok = _run(["-xerror", "-f", "concat", "-safe", 0, "-i", lists[0], "-f", "concat", "-safe", 0,
               "-i", lists[1], "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy", *AAC,
               "-movflags", "+faststart", dst])
    for lst in lists:
        lst.unlink(missing_ok=True)
    return ok


# ---------------------------------------------------------------- run ----------------------
def run(settings, mode, input_dir, workspace, index):
    cfg = _cfg(settings)
    plan_path = Path(workspace) / "edit_plan.json"
    if not plan_path.exists():
        print("[renderer] FAILED: no edit_plan.json, nothing rendered")
        raise RuntimeError("renderer: no edit_plan.json")
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
        print("[renderer] FAILED: FFmpeg/ffprobe not found on PATH. Install FFmpeg "
              "(see README.md) and run again.")
        raise RuntimeError("renderer: FFmpeg/ffprobe not found")

    draft = bool(cfg["draft_mode"])
    fps = int(cfg["fps"])
    h = 360 if draft else int(str(cfg["final_resolution"]).rstrip("p"))
    w = (h * 16 // 9 + 1) // 2 * 2
    bitrate = BITRATE.get(h, "12M")
    out_dir = Path(workspace) / "outputs"
    seg_dir = out_dir / ".segments"
    cache_dir = out_dir / CACHE_DIR
    shutil.rmtree(seg_dir, ignore_errors=True)
    seg_dir.mkdir(parents=True, exist_ok=True)
    man = _load_manifest(out_dir, draft)
    # shortcut: scene parts are kept for drafts only (~2 GB per hour of video); in 4K they would
    # add another ~16 GB per hour next to the chapters and the final. Revisit if 4K edits get slow
    scene_dir = cache_dir / SCENE_DIR if draft else None
    (scene_dir or cache_dir).mkdir(parents=True, exist_ok=True)
    used = set()  # scene parts this run reads
    meme_cap = _pos(cfg["meme_max_sec"], MEME_MAX_S)
    image_sec = _pos(cfg["image_meme_sec"], IMAGE_MEME_S)
    print(f"[renderer] {'draft' if draft else 'final'} render at {w}x{h}@{fps}fps CFR, "
          f"{_h264_encoder()} (PCM intermediates, single AAC encode per output)")

    level = min(max(float(cfg["broll_music_volume"]), 0.0), 1.0)
    tracks = _load_tracks(workspace) if level and plan.get("music", True) else []  # 0 = no music: scenery keeps its own sound
    grids = _load_beat_grids(settings, workspace)
    duck_level = settings.get("audio", {}).get("ducking_level_percent", 20) / 100
    music_mode = cfg["music_during_speech"] if cfg["music_during_speech"] in ("off", "duck") \
        else "off"
    floor = 0.0 if music_mode == "off" else duck_level
    if tracks:
        print(f"[renderer] music playlist ({len(tracks)}): {', '.join(t.name for t in tracks)} "
              f"| under speech: {music_mode}")
    if cfg["mastering_enabled"]:
        print(f"[renderer] mastering on: speech cleanup + {cfg['target_lufs']:g} LUFS per chapter")
    chapters = plan.get("chapters", [])
    # optional settings intro/outro: disabled or no file -> quietly left out of the render
    # (no UI switch any more: a missing "enabled" key counts as on, the file decides)
    off = {b for b in BUMPERS if not settings.get(b, {}).get("enabled", True)
           or _source(b, index, settings, draft) is None}
    if any(s["clip_id"] in off for ch in chapters for s in ch.get("scenes", [])):
        print(f"[renderer] {' & '.join(sorted(off))} disabled or no file set: "
              f"rendering without it (optional)")
    chapters = [{**ch, "scenes": [s for s in ch.get("scenes", []) if s["clip_id"] not in off]}
                for ch in chapters]
    chapters = [ch for ch in chapters if ch["scenes"]]
    # a video somebody cuts elsewhere gets no badges
    fillers, notes, _ = filler_counter.marks([] if plan.get("source") == "prepared" else chapters, index, settings)
    if not chapters:
        raise RuntimeError("the plan has no scene to render, the previous video is kept")
    eqs = {}
    if cfg["auto_exposure"]:
        eqs, ref, protected = _exposure_plan(chapters, index)
        _save_luma(workspace, index)
        print(f"[renderer] auto-exposure: reference YAVG "
              f"{'-' if ref is None else f'{ref:.0f}'} | {len(eqs)} clip(s) corrected"
              + (f" ({', '.join(f'{c} {e[3:]}' for c, e in eqs.items())})" if eqs else "")
              + f" | {len(protected)} night/low-light clip(s) protected")
    look = str(cfg["lut_preset"] or "none")
    if look not in LOOKS:
        print(f"[renderer] WARNING: unknown colour look '{look}', rendering without one")
        look = "none"
    if LOOKS[look]["filter"]:  # travels with the exposure filter, so it is in the chapter hash too
        eqs = {c: ",".join(f for f in (eqs.get(c), LOOKS[look]["filter"]) if f)
               for c in index["clips"]}
        print(f"[renderer] colour look: {look}")
    # everything besides the scenes that shapes a chapter's pixels/samples
    render_key = {"v": CACHE_VERSION, "draft_mode": draft, "w": w, "h": h, "fps": fps,
                  "bitrate": bitrate, "encoder": _h264_encoder(), "broll_music_volume": level, "music_floor": floor,
                  "music_during_speech": music_mode, "auto_exposure": bool(cfg["auto_exposure"]),
                  "mastering_enabled": bool(cfg["mastering_enabled"]),
                  "target_lufs": float(cfg["target_lufs"]),
                  "consts": [SR, MUSIC_MIN_S, MUSIC_LEAD_S, MUSIC_FADE_IN_S, MUSIC_FADE_OUT_S,
                             MIN_RAMP_S, TRUE_PEAK_DB, LRA, SPEECH_CLEAN, FADE_IN_S, FADE_OUT_S,
                             OUTRO_FADE_S, MUSIC_GAIN_DB]}
    final_scene = chapters[-1]["scenes"][-1] if chapters and chapters[-1]["scenes"] else None
    tag = "" if draft else "_4k"
    stems = {f"chapter_{ch['chapter_id']:02d}{tag}" for ch in chapters}
    # chapters no longer in the plan (only this mode's: Undo may bring a 4K one back)
    _delete(f for f in [*out_dir.glob("chapter_*.mp4"), *cache_dir.glob("chapter_*.wav")]
            if f.stem not in stems and f.stem.endswith("_4k") != draft)
    for stem in [k for k in man["chapters"] if k not in stems]:
        man["chapters"].pop(stem)
    # draft and final outputs live side by side: a 4K/final render never overwrites the light
    # final_draft.mp4 the UI previews and reels_maker prototypes from
    final = out_dir / (DRAFT_OUTPUT if draft else FINAL_OUTPUT)
    # a previous complete video of this kind exists (one written without a scene is listed
    # in the manifest as degraded and is not worth protecting)
    had_final = final.is_file() and final.name not in man.get("degraded", [])
    # rotate: no immediate repeats. By chapter id (= the order ai_director snapped the beats in),
    # so removing or moving a chapter keeps the song of every other one
    picks = [tracks[(ch["chapter_id"] - 1) % len(tracks)] if tracks else None
             for ch in chapters]
    trims = {t: _music_trim(t, out_dir, grids) for t in set(picks) if t}
    beds = {_bed_path(t, cache_dir, trim) for t, trim in trims.items()}
    for old in cache_dir.glob("bed_*.wav"):  # songs no chapter uses any more
        if old not in beds:
            old.unlink(missing_ok=True)
    rendered, cached = [], 0  # [(chapter mp4, cached PCM audio, chapter hash)]
    total, seen = sum(len(ch["scenes"]) for ch in chapters), 0
    fails, warns = [], []  # what is missing (fails: no usable output; warns: degraded output)
    for ch, track in zip(chapters, picks):
        stem = f"chapter_{ch['chapter_id']:02d}{tag}"
        dst, audio = out_dir / f"{stem}.mp4", cache_dir / f"{stem}.wav"
        jobs = []  # one render job per scene: the single source of truth for render + hash
        for s in ch["scenes"]:
            length = s["end"] - s["start"]
            overlays = []
            for o in s.get("overlays", []) if s.get("role") == "a_roll" else []:
                osrc = _source(o["clip_id"], index, settings, draft)
                if osrc:
                    overlays.append((osrc, o["clip_start"], o["offset_sec"], o["duration"],
                                     eqs.get(o["clip_id"], "")))
                else:
                    print(f"[renderer] WARNING: B-roll overlay {o['clip_id']} on "
                          f"{s['scene_id']} not found, skipped")
            job = {
                "scene_id": s["scene_id"], "clip_id": s["clip_id"], "role": s.get("role"),
                "src": _source(s["clip_id"], index, settings, draft),
                "start": s["start"], "length": length,
                # no song in this chapter: the scenery keeps its own sound, not silence
                "mute": bool(s.get("mute_original_audio")) and s.get("role") == "b_roll" and track is not None,
                "fade": (min(OUTRO_FADE_S, length / 2)
                         if s is final_scene and s.get("role") != "outro" else 0.0),
                "clean": bool(cfg["mastering_enabled"] and s.get("role") == "a_roll"),
                "eq": eqs.get(s["clip_id"], ""), "overlays": overlays}
            fx, meme = _scene_effects(s), _scene_meme(s, meme_cap, image_sec)
            if fx:    # optional keys only when set: old plans keep their cache hashes
                job["effects"] = fx
            if meme:
                job["meme"] = meme
            caption = _scene_caption(s)
            if caption:
                job["caption"] = (*caption, _caption_font(caption[0]))
            if s["scene_id"] in fillers:  # optional keys again: off = the old hashes
                word = filler_counter._cfg(settings)[1]
                job["counter"] = [(t, f"{word}: {n}", _caption_font(f"{word}: {n}"))
                                  for t, n in fillers[s["scene_id"]]]
            if s["scene_id"] in notes:
                job["note"] = (notes[s["scene_id"]], _caption_font(notes[s["scene_id"]]))
            jobs.append(job)
        run = []
        for j in [*jobs, None]:  # scenery too short for music (_music_spans) keeps its own sound too
            if j and j["mute"]:
                run.append(j)
            if run and (not j or not j["mute"] or j.get("meme")):
                if sum(x["length"] for x in run) < MUSIC_MIN_S - 1e-3:
                    for x in run:
                        x["mute"] = False
                run = []
        trim = trims.get(track, (0.0, None))
        key = _chapter_hash([{k: v for k, v in j.items() if k != "scene_id"} for j in jobs],
                            track, {**render_key, "music_trim": trim})
        entry = man["chapters"].get(stem) or {}
        if entry.get("hash") == key and dst.is_file() and audio.is_file():
            print(f"[renderer] chapter {ch['chapter_id']} cached (unchanged)")
            rendered.append((dst, audio, key))
            cached += 1
            seen += len(jobs)
            continue
        n_fails, n_warns = len(fails), len(warns)

        parts, timeline, t, spoken = [], [], 0.0, []
        for j in jobs:
            seen += 1
            print(f"[renderer] ({seen}/{total}) scene {j['scene_id']}")  # drives the UI bar
            src, part = j["src"], seg_dir / f"{j['scene_id']}.mov"
            meme = j.get("meme") if src else None
            image = bool(meme) and _is_image(meme[0])
            sound = bool(meme) and _is_audio(meme[0])
            # image meme: overlaid on the last seconds of the scene itself (no extra segment)
            stickers = [(meme[0], j["length"] - meme[1], meme[1])] if image else []
            sfx, sfx_info = None, ""
            if sound:  # sound effect: mixed over the scene's own audio (no extra segment)
                full = _duration(meme[0])
                xlen = min(full, meme[1]) if full > 0 else meme[1]
                xgain, xlufs = _sfx_gain(meme[0], xlen, float(cfg["target_lufs"]))
                sfx = (meme[0], xlen, xgain)
                sfx_info = (f"{min(xlen, j['length']):.2f}s"
                            + (f", cut from {full:.1f}s" if full > xlen + 0.05 else "")
                            + f", {xgain:+.1f} dB" + ("" if xlufs is not None else " (unmeasured)"))
            meme_part, meme_dur = (_render_meme(j, seg_dir, scene_dir, used, w, h, fps, bitrate, draft,
                                                float(cfg["target_lufs"]))
                                   if meme and not image and not sound else (None, None))
            if meme and not image and not sound and meme_dur is None:
                warns.append(f"meme after {j['scene_id']}")
            fade = 0.0 if meme_dur else j["fade"]  # a closing meme carries the final fade
            args = (w, h, fps, bitrate, j["mute"], fade, j["clean"])
            fx = [e for e in j.get("effects", ()) if e not in ("cat_walk", "cat_like")]
            above = {"caption": j["caption"]} if j.get("caption") else {}
            if above and not j["caption"][2]:
                print(f"[renderer] WARNING: no Pillow or no usable font, {j['scene_id']} is "
                      f"rendered without its on-screen text")
                warns.append(f"caption on {j['scene_id']}")
                above = {}
            for kw in ("counter", "note"):
                if not j.get(kw):
                    continue
                if all(x[-1] for x in (j[kw] if kw == "counter" else [j[kw]])):
                    above[kw] = j[kw]
                else:
                    print(f"[renderer] WARNING: no Pillow or no usable font, {j['scene_id']} is "
                          f"rendered without the filler counter")
                    warns.append(f"filler counter on {j['scene_id']}")
            for name, kw, art in (("cat_walk", "cat", _cat_frames), ("cat_like", "like", _like_file)):
                if name not in j.get("effects", ()):
                    continue
                if art():
                    above[kw] = art()
                else:
                    print(f"[renderer] WARNING: drawings missing in {MASCOT_DIR}, "
                          f"{j['scene_id']} is rendered without the cat")
                    warns.append(f"{name} on {j['scene_id']}")
            dur = None
            if src:
                part, dur = _cached_scene(scene_dir, used, src, j["start"], j["length"], part, *args,
                                          j["overlays"], j["eq"], draft, fx, stickers=stickers,
                                          sfx=sfx, **above)
            # (the fallbacks below are never cached: the next render tries the full scene again)
            if dur is None and src and above:  # first, so a bad drawing costs nothing else
                dur = _render_scene(src, j["start"], j["length"], part, *args, j["overlays"],
                                    j["eq"], draft, fx, stickers=stickers, sfx=sfx)
                if dur is not None:
                    lost = " and ".join({"cat": "cat_walk", "like": "cat_like"}.get(k, k) for k in above)
                    print(f"[renderer] {lost} failed on {j['scene_id']}, rendered without")
                    warns += [f"{x} on {j['scene_id']}" for x in lost.split(" and ")]
            if dur is None and src and sfx:
                print(f"[renderer] WARNING: sound effect {meme[0].name} failed on "
                      f"{j['scene_id']}, rendering the scene without it")
                warns.append(f"sound effect on {j['scene_id']}")
                dur = _render_scene(src, j["start"], j["length"], part, *args, j["overlays"],
                                    j["eq"], draft, fx, **above)
            elif dur is not None and sfx:
                print(f"[renderer] sound effect on {j['scene_id']}: {meme[0].name} "
                      f"({sfx_info}, amix over the scene end)")
            if dur is None and src and stickers:
                print(f"[renderer] WARNING: image meme {meme[0].name} failed on "
                      f"{j['scene_id']}, rendering without it")
                warns.append(f"image meme on {j['scene_id']}")
                dur = _render_scene(src, j["start"], j["length"], part, *args, j["overlays"],
                                    j["eq"], draft, fx, **above)
            elif dur is not None and stickers:
                print(f"[renderer] image meme on {j['scene_id']}: {meme[0].name} "
                      f"(last {min(meme[1], dur):.1f}s, overlay)")
            if dur is None and src and j["overlays"]:
                print(f"[renderer] overlays failed on {j['scene_id']}, rendering without them")
                warns.append(f"B-roll overlays on {j['scene_id']}")
                dur = _render_scene(src, j["start"], j["length"], part, *args, (), j["eq"],
                                    draft, fx, **above)
            if dur is None and src and fx:
                print(f"[renderer] effects failed on {j['scene_id']}, rendering without them")
                warns.append(f"effects on {j['scene_id']}")
                dur = _render_scene(src, j["start"], j["length"], part, *args, (), j["eq"],
                                    draft, **above)
            if dur is None:
                print(f"[renderer] FAILED scene {j['scene_id']} ({j['clip_id']}), skipping")
                # an older good chapter / final is kept instead; with none to protect (first
                # render) the scene is only missed, so a draft is still produced
                (fails if man["chapters"].get(stem) or had_final else warns).append(f"scene {j['scene_id']} ({j['clip_id']})")
                continue
            parts.append(part)
            if j["role"] == "a_roll":
                spoken.append(part)
            timeline.append((t, t + dur, j["mute"]))  # muted B-roll = musical B-roll
            t += dur
            if meme_dur:  # cutaway right after the scene: its own audio, no music under it
                parts.append(meme_part)
                timeline.append((t, t + meme_dur, False))
                t += meme_dur
        cur = seg_dir / f"{stem}.mov"
        print("[renderer] joining the scenes")  # the UI says so instead of "scene N/N"
        # a chapter with a lost scene is not written: the previous good one stays in place
        joined = len(fails) == n_fails and parts and _concat(parts, cur)
        if not joined:
            if len(fails) == n_fails:  # a damaged cached part must not fail every later render
                _delete(parts)
            print(f"[renderer] chapter {ch['chapter_id']} failed")
            fails.append(f"chapter {ch['chapter_id']}")
            _delete(seg_dir.iterdir())
            continue
        bed = _music_bed(track, cache_dir, seg_dir, trim) if track else None
        if track and not bed:
            print(f"[renderer] music {track.name} could not be decoded, "
                  f"chapter {ch['chapter_id']} has no music")
            warns.append(f"music in chapter {ch['chapter_id']}")
        dialogue = _dialogue_lufs(spoken, seg_dir, stem) if bed else None
        _delete(p for p in parts if p.parent == seg_dir)  # (cached scene parts stay)
        if bed:
            spans, skipped = _music_spans(timeline)
            # loudness-match the bed to this chapter's dialogue before mixing
            bed_i = _loudness(["-i", bed])
            ref_i = dialogue or float(cfg["target_lufs"])
            gain = 0.0 if bed_i is None else min(max(ref_i - bed_i, MUSIC_GAIN_DB[0]),
                                                 MUSIC_GAIN_DB[1])
            print(f"[renderer] chapter {ch['chapter_id']} music: {track.name} | "
                  f"{len(spans)} musical span(s), {sum(b - a for a, b in spans):.0f}s"
                  + (f", {skipped} short B-roll snippet(s) < {MUSIC_MIN_S:g}s left dry"
                     if skipped else "")
                  + (f" | bed {bed_i:.1f} LUFS -> dialogue {ref_i:.1f} LUFS ({gain:+.1f} dB)"
                     if bed_i is not None else " | bed loudness unknown")
                  + f", b-roll level {level:g}"
                  + (f" | silence trimmed: {trim[0]:.2f}s intro" if trim[0] else "")
                  + (f"{',' if trim[0] else ' | silence trimmed:'} tail after {trim[1]:.1f}s"
                     if trim[1] else ""))
            nxt = seg_dir / f"{stem}_mix.mov"
            cur = _stage(cur, nxt,
                         lambda d: _mix_music(cur, bed, spans, t, floor, d, level, gain),
                         "music mix")
            if cur != nxt:
                warns.append(f"music in chapter {ch['chapter_id']}")
        if cfg["mastering_enabled"]:
            nxt = seg_dir / f"{stem}_master.mov"
            cur = _stage(cur, nxt,
                         lambda d: _master(cur, float(cfg["target_lufs"]), d),
                         "loudness normalization")
            if cur != nxt:
                warns.append(f"loudness normalization of chapter {ch['chapter_id']}")
        # keep the lossless master audio for later re-assembly, then the single AAC encode;
        # both are written in seg_dir and moved into place only when both succeeded
        new_audio, new_dst = seg_dir / audio.name, seg_dir / dst.name
        ok = _run(["-i", cur, "-map", "0:a:0", *PCM, new_audio]) and _encode(cur, new_dst)
        if ok:  # changed: invalidate before touching the files (a failed run keeps the entry)
            man["chapters"].pop(stem, None)
            _save_manifest(out_dir, man)
        if ok and _move(new_audio, audio) and _move(new_dst, dst):
            rendered.append((dst, audio, key))
            if len(warns) == n_warns:  # a degraded chapter is never cached as complete
                man["chapters"][stem] = {"hash": key, "seconds": round(t, 3),
                                         "parts": [p.name for p in parts if p.name in used]}
                _save_manifest(out_dir, man)
            print(f"[renderer] wrote {dst.relative_to(Path(workspace).parent)}")
        else:
            print(f"[renderer] chapter {ch['chapter_id']} encode failed")
            _delete(parts)  # cached ones too: they may be the reason
            fails.append(f"chapter {ch['chapter_id']}")
        _delete(seg_dir.iterdir())

    final_key = _digest([k for _, _, k in rendered])
    if cached:
        print(f"[renderer] chapter cache: {cached}/{len(chapters)} chapter(s) reused, "
              f"{len(rendered) - cached} re-rendered")
    if not rendered or len(rendered) < len(chapters):  # never a shortened final
        fails.append(f"{final.name} not updated ({len(rendered)}/{len(chapters)} chapter(s) "
                     f"rendered, the previous {final.name} is kept)")
    elif final.is_file() and man.get("final") == final_key:
        print(f"[renderer] {final.name} cached (unchanged)")
        try:
            os.utime(final)  # it is up to date with a newer plan file: others compare the dates
        except OSError:
            pass
    else:
        man["final"] = None
        _save_manifest(out_dir, man)
        new_final = seg_dir / final.name
        if _assemble([(v, a) for v, a, _ in rendered], new_final, seg_dir) \
                and _move(new_final, final):
            man["degraded"] = [n for n in man.get("degraded", []) if n != final.name]
            if warns:  # degraded chapters inside: rebuild the final next time
                man["degraded"].append(final.name)
            else:
                man["final"] = final_key
            _save_manifest(out_dir, man)
            print(f"[renderer] wrote {final.relative_to(Path(workspace).parent)}")
        else:
            fails.append(f"{final.name} assembly (the previous {final.name} is kept)")
    if scene_dir:  # drop the parts no chapter of the plan uses any more
        used.update(p for entry in man["chapters"].values() for p in entry.get("parts", []))
        _delete(p for p in scene_dir.iterdir() if p.name not in used)
    shutil.rmtree(seg_dir, ignore_errors=True)
    if warns:
        print(f"[renderer] WARNING: rendered without: {'; '.join(warns)}")
    if fails:
        print(f"[renderer] FAILED: {'; '.join(fails)}")
        raise RuntimeError(f"renderer failed: {'; '.join(fails)}")
    return index
