"""Moments of a clip: looked at once, offered to the story, shown at the right second."""
import json

import pytest

from blocks import ai_director, media_tagger, story_planner as sp, visual_notes as vn
from tests.test_story_planner import _ask, footage  # noqa: F401 (fixture)


@pytest.fixture
def frames(monkeypatch):
    monkeypatch.setattr(media_tagger, "_frames", lambda proxy, dur, every, limit: [
        (dur * (i + 0.5) / max(1, int(dur / every)), b"jpg") for i in range(min(limit, int(dur / every)))])


class Eyes:
    def __init__(self, fail_on=()):
        self.calls, self.fail_on = 0, fail_on

    def ask_json(self, prompt, schema, models=None, low_res=False):
        self.calls += 1
        if self.calls in self.fail_on:
            raise RuntimeError("busy")
        n = sum(isinstance(p, bytes) for p in prompt)
        return {"frames": [{"n": i, "seen": f"an | {i}", "quality": 1 if i == 2 else 4} for i in range(1, n + 1)]}, "m"


def _index(**dur):
    return {"clips": {c: {"duration": d, "proxy_path": c, "sig": "s", "path": f"/v/{c}.mp4"} for c, d in dur.items()}}


def test_a_clip_is_looked_at_once_and_a_failure_is_said_and_tried_again(tmp_path, frames, capsys):
    index, eyes = _index(a=600, b=600, c=30), Eyes(fail_on=(2,))
    got = vn.look(eyes, index, ["a", "b", "c"], tmp_path)
    assert set(got) == {"a", "c"} and len(got["a"]) == 60 and got["a"][0] == {"t": 5.0, "seen": "an 1", "quality": 4}
    assert "NOTICE: 1 video(s) could not" in capsys.readouterr().out
    got = vn.look(eyes, index, ["a", "b", "c"], tmp_path)
    assert set(got) == {"a", "b", "c"}
    calls = eyes.calls
    vn.look(eyes, index, ["a", "b", "c"], tmp_path)
    assert eyes.calls == calls


def test_only_good_moments_where_nobody_speaks_are_offered():
    notes = {"a": [{"t": t, "seen": str(t), "quality": q} for t, q in ((5, 4), (15, 2), (25, 5), (35, 3), (45, 4))]}
    index = _index(a=50)
    assert list(vn.moments(index, notes, ["a"])) == ["a@5", "a@25", "a@35", "a@45"]
    assert list(vn.moments(index, notes, ["a"], {"a": [{"start": 7, "end": 23}, {"start": 40, "end": 44}]})) == ["a@35"]
    many = {"a": [{"t": t, "seen": "x", "quality": 3 + (t == 390)} for t in range(0, 400, 10)]}
    got = list(vn.moments(_index(a=400), many, ["a"]))
    assert len(got) == vn.MOMENTS_PER_CLIP and got[-1] == "a@390"


def _director(index, monkeypatch, tmp_path, shots, log, scenic="sea@25"):
    story = {"episodes": [{"title": "Ada", "premise": "", "ending": "", "parts": [
        {"section": s, "why": "", "scenic_clip_before": p} for s, p in
        (("1.2", ""), ("1.3", ""), ("2.1", scenic), ("1.4", ""))]}]}

    class Provider(Eyes):
        def ask_json(self, prompt, schema, models=None, low_res=False):
            if schema is vn.SCHEMA:
                return super().ask_json(prompt, schema)
            step = {id(sp.NOTES_SCHEMA): "notes", id(sp.STORY_SCHEMA): "story",
                    id(sp.CHECK_SCHEMA): "check", id(sp.SHOTS_SCHEMA): "shots"}[id(schema)]
            data = _ask(shots=shots, log=log)(prompt, schema, step)
            return (story if step == "story" else data), "m"
    monkeypatch.setattr("providers.get_provider", lambda settings, name=None: Provider())
    ai_director.run({"ai_director": {"target_length": "series"}},
                    {"id": "m", "speech_dominant": True, "pipeline": ["transcriber"]}, None, tmp_path, index)
    plan = json.loads((tmp_path / "edit_plan.json").read_text(encoding="utf-8"))
    assert plan["source"] == "ai"
    return [s for ch in plan["chapters"] for s in ch["scenes"]]


def test_the_story_shows_the_very_moment_it_asked_for(footage, tmp_path, monkeypatch, frames):  # noqa: F811
    index, log = footage[0], []
    index["clips"]["talk"]["duration"] = 220          # it goes on for a minute after the last word
    for cid, c in index["clips"].items():
        c.update(proxy_path=cid, sig="s")
    scenes = _director(index, monkeypatch, tmp_path, [
        {"line": 6, "clip": "talk@195"}, {"line": 12, "clip": "sea@45"}, {"line": 18, "clip": "sea@45"}], log)
    told = {step: prompt for step, prompt in log}
    assert "\nsea@25||an" in told["story"] and "\ntalk@195||an" in told["shots"]
    assert "talk@5|" not in told["story"] and "bad@" not in told["story"]    # spoken over; pocket shot
    scenic = [s for s in scenes if s["role"] == "b_roll"]
    assert [(s["clip_id"], s["start"], s["end"]) for s in scenic] == [("sea", 22.5, 27.5)]
    shown = [(o["clip_id"], o["clip_start"] + o["duration"] / 2) for s in scenes for o in s.get("overlays", [])]
    assert shown == [("talk", pytest.approx(195, abs=.1)), ("sea", pytest.approx(45, abs=.1))]   # each once


def test_without_eyes_the_story_is_told_as_before(footage, tmp_path, monkeypatch, frames, capsys):  # noqa: F811
    index, log = footage[0], []
    for cid, c in index["clips"].items():
        c.update(proxy_path=cid, sig="s")
    monkeypatch.setattr(Eyes, "ask_json", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("busy")))
    scenes = _director(index, monkeypatch, tmp_path, [{"line": 12, "clip": "sea"}], log, scenic="sea")
    assert [s["clip_id"] for s in scenes if s["role"] == "b_roll"] == ["sea"]
    assert "could not be looked at closely" in capsys.readouterr().out
