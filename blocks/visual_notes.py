"""What is seen when: one short line for a moment of every clip about each 10 seconds.

media_tagger says one sentence about a whole clip, even about 14 minutes. The story maker needs more:
"2:10 he jumps into the sea". Every clip is looked at once, as small frames; the notes stay in
workspace/visual_notes.json for every later draft. Without them the story still works, with less to show.

A moment is offered to the AI as "<clip id>@<second>". Moments of a talk are offered only where
nobody speaks around them.
"""
import json
import os
from pathlib import Path

NOTES_FILE = "visual_notes.json"
NOTES_VERSION = 1
EVERY_S = 10.0
FRAMES_PER_CLIP = 60      # a longer clip is looked at less often
FRAMES_PER_CALL = 60
GOOD = 3                  # of 5; weaker moments are never offered
MOMENTS_PER_CLIP = 10     # the best ones, so one long clip does not fill the list
QUIET_S = 3.0             # nobody speaks this long before and after an offered moment

SCHEMA = {"type": "object", "required": ["frames"], "properties": {"frames": {"type": "array", "items": {
    "type": "object", "required": ["n", "seen", "quality"], "properties": {
        "n": {"type": "integer"}, "seen": {"type": "string"}, "quality": {"type": "integer"}}}}}}

PROMPT = """These are {count} frames of travel clips, numbered 1 to {count}. Return one entry for each number.
- seen: what is happening and where, max 12 words, in {language}. Name what makes this moment different from the ones
  around it (jumps into the sea, food arrives, a dog comes closer). Only what is visible; guess no names or places.
- quality, 1 to 5, as a picture to show in a video: 5 = beautiful, funny or surprising. 4 = clear and interesting. 3 = fine.
  2 = dull or partly blocked. 1 = blurred, black, the ground, the inside of a pocket."""


def _load(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data["clips"] if data.get("version") == NOTES_VERSION else {}
    except (OSError, ValueError, KeyError, AttributeError):
        return {}


def _save(path, notes):
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps({"version": NOTES_VERSION, "clips": notes}, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def look(provider, index, cids, workspace, language="English"):
    """provider: the AI, or a function that returns it. {clip id: [{"t", "seen", "quality"}]}. A clip that was looked at before costs nothing. Never
    raises: what could not be looked at is missing, and the log says so."""
    from blocks.media_tagger import _frames
    path = Path(workspace) / NOTES_FILE
    notes = _load(path)
    key = lambda cid: f"{cid}|{index['clips'][cid].get('sig', '')}"
    todo = [cid for cid in cids if key(cid) not in notes and index["clips"][cid].get("proxy_path")]
    batch, failed = [], []
    if todo and callable(provider):   # made only when there is something to look at
        try:
            provider = provider()
        except Exception as e:
            print(f"[visual_notes] nobody to look at the clips: {e}")
            failed, todo = todo, []
    per_call = getattr(provider, "frames_per_call", FRAMES_PER_CALL)

    def ask(n_done):
        shots, parts = [jpg for _, fr in batch for _, jpg in fr], []
        for n, jpg in enumerate(shots, 1):   # without its number next to it the AI loses count
            parts += [f"Frame {n}:", jpg]
        print(f"[visual_notes] ({n_done}/{len(todo)}) looking at {len(shots)} moments of {len(batch)} clip(s)")
        try:
            if hasattr(provider, "ask_frames"):   # the local model: few frames at a time, and its English is better
                data = provider.ask_frames(shots, lambda n: PROMPT.format(count=n, language="English"), SCHEMA)
            else:
                data, _ = provider.ask_json([*parts, PROMPT.format(count=len(shots), language=language)], SCHEMA, low_res=True)
            said = {f.get("n"): f for f in data.get("frames") or [] if isinstance(f, dict)}
            if len(said) < len(shots) / 2:
                raise RuntimeError("too few moments in the answer")
        except Exception as e:
            print(f"[visual_notes] {len(batch)} clip(s) could not be looked at ({type(e).__name__})")
            failed.extend(cid for cid, _ in batch)
            batch.clear()
            return
        n = 0
        for cid, frames in batch:
            out = []
            for t, _ in frames:
                n += 1
                f = said.get(n) or {}
                seen = " ".join(str(f.get("seen") or "").replace("|", " ").split())[:140]
                if seen and isinstance(f.get("quality"), int):
                    out.append({"t": round(t, 1), "seen": seen, "quality": f["quality"]})
            notes[key(cid)] = out
        _save(path, notes)
        batch.clear()

    for i, cid in enumerate(todo, 1):
        c = index["clips"][cid]
        frames = _frames(c["proxy_path"], c.get("duration") or 0, EVERY_S, FRAMES_PER_CLIP)
        if not frames:
            continue
        if batch and sum(len(f) for _, f in batch) + len(frames) > per_call:
            ask(i - 1)
        batch.append((cid, frames))
    if batch:
        ask(len(todo))
    if failed:
        print(f"[ai_director] NOTICE: {len(failed)} video(s) could not be looked at closely, "
              f"the story knows them only by one sentence; the next draft tries again")
    return {cid: notes[key(cid)] for cid in cids if key(cid) in notes}


def split_id(pid):
    """("clip", second) of "clip@125"; second is None for a plain clip id."""
    cid, at, t = str(pid).partition("@")
    try:
        return cid, float(t) if at else None
    except ValueError:
        return cid, None


def window(clip, t, length):
    """Start of a `length` seconds long piece around second t."""
    return round(min(max(0.0, t - length / 2), max(0.0, clip["duration"] - length)), 2)


def moments(index, notes, cids, segs=None):
    """{"clip@second": what is seen} of the best moments, clip by clip in time order. segs = {clip id:
    speech}: a moment with talk around it belongs to the talk and is left out."""
    out = {}
    for cid in cids:
        said = (segs or {}).get(cid) or []
        free = [m for m in notes.get(cid) or [] if m["quality"] >= GOOD
                and not any(s["start"] < m["t"] + QUIET_S and s["end"] > m["t"] - QUIET_S for s in said)]
        best = sorted(free, key=lambda m: (-m["quality"], m["t"]))[:MOMENTS_PER_CLIP]
        for m in sorted(best, key=lambda m: m["t"]):
            out[f"{cid}@{m['t']:g}"] = m["seen"]
    return out
