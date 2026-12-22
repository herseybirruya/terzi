"""The mode without an edit ("prepare" in its pipeline, modes/prepare_only.json): for people who cut
the video themselves. Uses no AI.

1. edit_plan.json with every clip in filming order, one chapter per clip. Long silences are left
   out of the talks; a clip with little talking (scenery, a walk) stays whole.
2. outputs/prepared/ for another editing program: subtitles.srt and transcript.txt of the joined
   video, clips.csv (tags, length, what is seen) and 360p/ copies under the clips' own names.
"""
import csv
import json
import os
import shutil
import time
from pathlib import Path

from blocks import reels_maker, story_planner

PACK_DIR = "prepared"
MAX_SILENCE_S = 3.0   # mode file: prepare.max_silence_sec; 0 keeps every silence
PAD_S = 0.5           # kept on both sides of the talking
MIN_TALK_SHARE = 0.4  # less talking than this: the clip is about its picture, nothing is cut


def keep_ranges(clip, max_silence):
    """[(start, end)] of a clip without its long silences."""
    dur, talk = float(clip["duration"]), clip.get("transcript_segments") or []
    if not max_silence or not talk or sum(g["end"] - g["start"] for g in talk) < MIN_TALK_SHARE * dur:
        return [(0.0, dur)]
    out, at = [], 0.0   # `at`: end of the talking so far
    for g in sorted(talk, key=lambda g: g["start"]):
        if not out or g["start"] - at > max_silence:
            start = max(0.0, g["start"] - PAD_S) if g["start"] - at > max_silence else 0.0
            if out:
                out[-1][1] = at + PAD_S
            out.append([start, dur])
        at = max(at, g["end"])
    if dur - at > max_silence:
        out[-1][1] = at + PAD_S
    return [(round(a, 2), round(min(b, dur), 2)) for a, b in out]


def make_plan(index, mode):
    max_silence = float((mode.get("prepare") or {}).get("max_silence_sec", MAX_SILENCE_S))
    chapters, cut = [], 0.0
    for cid in story_planner.filming_order(index):
        clip = index["clips"][cid]
        if not clip.get("duration") or not (clip.get("proxy_path") or clip.get("path")):
            continue
        n, ranges = len(chapters) + 1, keep_ranges(clip, max_silence)
        cut += clip["duration"] - sum(b - a for a, b in ranges)
        chapters.append({"chapter_id": n, "title": Path(clip["path"]).stem, "scenes": [
            {"scene_id": f"c{n}_s{i:02d}", "clip_id": cid, "start": a, "end": b,
             "role": "a_roll" if clip.get("has_speech") else "b_roll", "tags": clip.get("tags", []),
             "reason": "", "mute_original_audio": False} for i, (a, b) in enumerate(ranges, 1)]})
    if not chapters:
        raise RuntimeError("[prepare] no usable clip in this folder")
    print(f"[prepare] {len(chapters)} clip(s) in filming order, {cut:.0f}s of silence left out")
    return {"mode": mode.get("id"), "source": "prepared", "music": False, "planned_at": int(time.time()),
            "chapters": chapters}


def _clock(sec):
    return f"{int(sec) // 3600:d}:{int(sec) % 3600 // 60:02d}:{int(sec) % 60:02d}"


def write_pack(plan, index, workspace, settings):
    """outputs/prepared/, written next to the old one and then put in its place."""
    out = Path(workspace) / "outputs"
    new, dst = out / f".{PACK_DIR}.new", out / PACK_DIR
    shutil.rmtree(new, ignore_errors=True)
    (new / "360p").mkdir(parents=True)
    text, rows, taken, t = [], [], set(), 0.0
    for ch in plan["chapters"]:
        clip = index["clips"][ch["scenes"][0]["clip_id"]]
        src, begin = Path(clip["path"]), t
        text.append(f"## {src.name}  ({_clock(begin)})")
        for s in ch["scenes"]:
            text += [f"[{_clock(t + max(0.0, g['start'] - s['start']))}] {g['text']}"
                     for g in clip.get("transcript_segments") or [] if s["start"] <= g["start"] < s["end"]]
            t += s["end"] - s["start"]
        text.append("")
        rows.append([src.name, _clock(begin), _clock(clip["duration"]), " ".join(clip.get("tags", [])),
                     clip.get("visual_summary", ""), " ".join(clip.get("flags", []))])
        proxy = Path(clip.get("proxy_path") or "")
        if proxy.is_file():
            name, n = src.stem, 2
            while name.lower() in taken:  # two cards can hold the same file name
                name, n = f"{src.stem}_{n}", n + 1
            taken.add(name.lower())
            try:
                os.link(proxy, new / "360p" / f"{name}{proxy.suffix}")  # the same file, no second copy on disk
            except OSError:
                shutil.copy2(proxy, new / "360p" / f"{name}{proxy.suffix}")
    (new / "transcript.txt").write_text("\n".join(text), encoding="utf-8")
    (new / "subtitles.srt").write_text(reels_maker.video_captions(workspace, settings), encoding="utf-8")
    with open(new / "clips.csv", "w", encoding="utf-8-sig", newline="") as f:  # -sig: Excel reads the letters right
        csv.writer(f).writerows([["file", "at", "length", "tags", "seen", "flags"], *rows])
    old = out / f".{PACK_DIR}.old"
    shutil.rmtree(old, ignore_errors=True)
    if dst.exists():
        os.replace(dst, old)
    os.replace(new, dst)
    shutil.rmtree(old, ignore_errors=True)
    print(f"[prepare] subtitles, transcript, clip list and {len(taken)} 360p copies in outputs/{PACK_DIR}/")


def run(settings, mode, input_dir, workspace, index):
    plan = make_plan(index, mode)
    path = Path(workspace) / "edit_plan.json"
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(plan, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)
    write_pack(plan, index, workspace, settings)
    return index
