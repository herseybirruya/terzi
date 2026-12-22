"""The mode without an edit: everything in filming order, only long silences go."""
import csv
import json
from pathlib import Path

from blocks import prepare, proxy_maker

MODE = json.loads((Path(prepare.__file__).parent.parent / "modes" / "prepare_only.json").read_text(encoding="utf-8"))


def _seg(a, b, text="Merhaba."):
    return {"start": a, "end": b, "text": text}


def _clip(name, dur, segs=(), **kw):
    return {"path": f"/raw/{name}", "duration": dur, "transcript_segments": list(segs), "has_speech": bool(segs), **kw}


def test_only_long_silences_of_a_talk_are_left_out():
    talk = _clip("a.mp4", 60, [_seg(10, 20), _seg(22, 30), _seg(40, 50)])
    assert prepare.keep_ranges(talk, 3.0) == [(9.5, 30.5), (39.5, 50.5)]   # the 2 s pause stays
    assert prepare.keep_ranges(talk, 0) == [(0.0, 60.0)]
    short = _clip("b.mp4", 20, [_seg(1, 18)])
    assert prepare.keep_ranges(short, 3.0) == [(0.0, 20.0)]
    walk = _clip("c.mp4", 60, [_seg(30, 32)])   # a word during a walk: the picture is what counts
    assert prepare.keep_ranges(walk, 3.0) == [(0.0, 60.0)]


def test_every_clip_once_in_filming_order_and_the_files_beside_it(tmp_path):
    proxy = tmp_path / "p1.mp4"
    proxy.write_bytes(b"small")
    index = {"clips": {
        "late": _clip("x/DJI_20260102120000_1.MP4", 30, [_seg(0, 10, "Sonra."), _seg(20, 30, "Bitti.")], proxy_path=str(proxy)),
        "early": _clip("y/DJI_20260101120000_1.MP4", 8, proxy_path=str(proxy), tags=["beach"], visual_summary="Deniz, kum")}}
    (tmp_path / "media_index.json").write_text(json.dumps(index), encoding="utf-8")
    (tmp_path / "outputs" / "prepared").mkdir(parents=True)
    (tmp_path / "outputs" / "prepared" / "stale.txt").write_text("x", encoding="utf-8")
    prepare.run({}, MODE, None, tmp_path, index)
    plan = json.loads((tmp_path / "edit_plan.json").read_text(encoding="utf-8"))
    assert [[(s["clip_id"], s["start"], s["end"], s["role"]) for s in c["scenes"]] for c in plan["chapters"]] == [
        [("early", 0.0, 8.0, "b_roll")], [("late", 0.0, 10.5, "a_roll"), ("late", 19.5, 30.0, "a_roll")]]
    assert plan["source"] == "prepared" and plan["music"] is False
    assert not any(s["mute_original_audio"] for c in plan["chapters"] for s in c["scenes"])
    pack = tmp_path / "outputs" / "prepared"
    assert sorted(p.name for p in pack.iterdir()) == ["360p", "clips.csv", "subtitles.srt", "transcript.txt"]
    assert "[0:00:19] Bitti." in (pack / "transcript.txt").read_text(encoding="utf-8")   # 8 + 10.5 + 0.5
    assert "00:00:19,000" in (pack / "subtitles.srt").read_text(encoding="utf-8")
    rows = list(csv.reader(open(pack / "clips.csv", encoding="utf-8-sig", newline="")))
    assert rows[1][:5] == ["DJI_20260101120000_1.MP4", "0:00:00", "0:00:08", "beach", "Deniz, kum"]
    assert len(list((pack / "360p").iterdir())) == 2


def test_two_clips_with_one_name_keep_both_copies(tmp_path):
    proxy = tmp_path / "p.mp4"
    proxy.write_bytes(b"small")
    index = {"clips": {c: _clip(f"{c}/clip.mp4", 5, proxy_path=str(proxy)) for c in ("a", "b")}}
    (tmp_path / "media_index.json").write_text(json.dumps(index), encoding="utf-8")
    prepare.run({}, MODE, None, tmp_path, index)
    assert sorted(p.name for p in (tmp_path / "outputs/prepared/360p").iterdir()) == ["clip.mp4", "clip_2.mp4"]


def test_the_shared_broll_folder_is_not_joined_in(tmp_path):
    (tmp_path / "ortak").mkdir()
    settings = {"general": {"shared_broll_folder": str(tmp_path / "ortak")}}
    assert proxy_maker.shared_folder(settings, MODE, tmp_path) is None
