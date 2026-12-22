#!/usr/bin/env python3
"""Orchestrator: runs the blocks listed in a mode's pipeline. Uses zero LLM tokens.

Usage: python orchestrator.py --mode cinematic_vlog --input /path/to/videos
       python orchestrator.py --mode cinematic_vlog --only media_tagger,ai_director,renderer
         (re-runs just those blocks on the cached workspace/media_index.json: no proxies or
          transcription; the tagger and the renderer save what they add to the index themselves)
"""
import argparse
import importlib
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).parent
WORKSPACE = ROOT / "workspace"


def load_json(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def init_index():
    """Create workspace/media_index.json if missing, then load it."""
    WORKSPACE.mkdir(exist_ok=True)
    path = WORKSPACE / "media_index.json"
    if not path.exists():
        path.write_text(json.dumps({"clips": {}}, indent=2), encoding="utf-8")
        print(f"[orchestrator] initialized {path.relative_to(ROOT)}")
    return path, load_json(path)


def save_index(path, index):
    """Atomic write so a kill mid-write never truncates media_index.json."""
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(index, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)



def scan_raw(input_dir):
    """Raw video files of the input folder -> [(resolved_path, size_bytes)]. Only stat(), no copy."""
    from blocks.proxy_maker import VIDEO_EXTS, visible_paths
    out = []
    for p in visible_paths(input_dir):
        if p.suffix.lower() in VIDEO_EXTS:
            try:
                out.append((p.resolve(), p.stat().st_size))
            except OSError:
                pass
    return out


def fmt_size(n):
    return f"{n / 1e9:.1f} GB" if n >= 1e9 else f"{n / 1e6:.0f} MB"


def fmt_duration(sec):
    sec = int(round(sec))
    h, m, s = sec // 3600, sec % 3600 // 60, sec % 60
    return (f"{h} sa {m} dk {s} sn" if h else f"{m} dk {s} sn" if m else f"{s} sn")


def stats_text(raw, index):
    """'18 klip · 4.2 GB · 24 dk 15 sn' (duration from media_index once probed)."""
    by_path = {c.get("path"): c for c in index.get("clips", {}).values()}
    dur = sum(float(by_path.get(str(p), {}).get("duration") or 0) for p, _ in raw)
    parts = [f"{len(raw)} klip", fmt_size(sum(b for _, b in raw))]
    if dur > 0:
        parts.append(fmt_duration(dur))
    return " · ".join(parts)


def load_block(name):
    """Import blocks/<name>.py, or return None if it doesn't exist yet."""
    if not (ROOT / "blocks" / f"{name}.py").exists():
        return None
    return importlib.import_module(f"blocks.{name}")


def main():
    ap = argparse.ArgumentParser(description="AI Video Studio orchestrator")
    ap.add_argument("--mode", required=True, help="mode id, e.g. cinematic_vlog")
    ap.add_argument("--input", help="folder with raw videos (optional with --only)")
    ap.add_argument("--only", help="comma-separated blocks to re-run on the cached "
                                   "media_index.json, e.g. ai_director,renderer")
    ap.add_argument("--keep-ai-plan", action="store_true",
                    help="stop instead of replacing an AI edit with the plain one when the AI does not answer")
    ap.add_argument("--note", default="", help="the creator's wishes for this one video, told to the AI director")
    args = ap.parse_args()

    sys.path.insert(0, str(ROOT))
    mode_file = ROOT / "modes" / f"{args.mode}.json"
    if not mode_file.exists():
        sys.exit(f"[orchestrator] mode not found: {mode_file}")
    only = [b.strip() for b in (args.only or "").split(",") if b.strip()]
    if not args.input and not only:
        sys.exit("[orchestrator] --input is required (unless --only is given)")
    input_dir = Path(args.input).expanduser() if args.input else None
    if input_dir is not None and not input_dir.is_dir():
        sys.exit(f"[orchestrator] input folder not found: {input_dir}")

    settings, mode = load_json(ROOT / "settings.json"), load_json(mode_file)
    if args.note.strip():
        settings.setdefault("ai_director", {})["director_note"] = args.note.strip()
    if args.keep_ai_plan:
        settings.setdefault("ai_director", {})["keep_ai_plan"] = True
    if only:
        return run_only(only, settings, mode, input_dir)
    index_path, index = init_index()
    raw = scan_raw(input_dir)
    stats = stats_text(raw, index)
    print(f"[orchestrator] stats: {stats} ham video bulundu")

    for name in mode["pipeline"]:
        block = load_block(name)
        if block is None:
            print(f"[orchestrator] skipping '{name}' (not implemented yet)")
            continue
        print(f"[orchestrator] running '{name}'")
        index = block.run(settings, mode, input_dir, WORKSPACE, index)
        # Save after each block so progress survives a later failure.
        save_index(index_path, index)
        # Per-clip blocks print "[block] (i/N) ..." while working; this line tells the UI the
        # block reached the end of its progress range (also when every clip was cached).
        print(f"[orchestrator] finished '{name}'")
        new = stats_text(raw, index)
        if new != stats:  # e.g. durations known after proxy_maker
            stats = new
            print(f"[orchestrator] stats: {stats} ham video bulundu")

    print(f"[orchestrator] stats: {stats} ham video işlendi")
    print(f"[orchestrator] done: {len(index['clips'])} clip(s) in media_index.json")


def run_only(blocks, settings, mode, input_dir=None):
    """Re-run selected blocks on the existing media_index.json (e.g. "Retry AI Edit":
    media_tagger -> ai_director -> renderer). The index is not saved here, so cached proxies and
    transcripts stay exactly as they are (the tagger saves the tags of clips that have none yet,
    the renderer its own `luma` fields)."""
    path = WORKSPACE / "media_index.json"
    if not path.is_file():
        sys.exit("[orchestrator] no workspace/media_index.json yet - generate a draft first")
    index = load_json(path)
    if not index.get("clips"):
        sys.exit("[orchestrator] media_index.json has no clips - generate a draft first")
    print(f"[orchestrator] re-running {', '.join(blocks)} on cached media_index.json "
          f"({len(index['clips'])} clip(s))")
    for name in blocks:
        block = load_block(name)
        if block is None:
            sys.exit(f"[orchestrator] unknown block: {name}")
        print(f"[orchestrator] running '{name}'")
        index = block.run(settings, mode, input_dir, WORKSPACE, index)
        print(f"[orchestrator] finished '{name}'")
    print(f"[orchestrator] done: re-ran {', '.join(blocks)}")


if __name__ == "__main__":
    main()
