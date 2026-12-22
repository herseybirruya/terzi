"""Story first: the AI only picks numbered sentences, and nothing is added to reach a length."""
import json

import pytest

from blocks import ai_director, story_planner as sp


def _speech(n, text="Burada kahvaltı gerçekten çok ucuz"):
    return [{"start": i * 4.0, "end": i * 4.0 + 3.5, "text": f"{text} {i}"} for i in range(n)]


def _clip(name, dur, segs=()):
    return {"path": f"/v/{name}.mp4", "duration": dur, "tags": [], "flags": [], "visual_summary": name,
            "transcript_segments": list(segs)}


@pytest.fixture
def footage():
    a, b = _speech(40), _speech(20, "Motor kiralamak da kolay oldu")
    index = {"clips": {"talk": _clip("DJI_20260929101559_a", 160, a), "ride": _clip("DJI_20260930101559_b", 80, b),
                       "sea": _clip("DJI_20260929120000_c", 60), "bad": _clip("DJI_20260929130000_d", 60)}}
    index["clips"]["bad"]["flags"] = ["pocket_shot"]
    return index, {"talk": a, "ride": b}


NOTES = {"clips": [
    {"id": "talk", "concept": "sohbet", "sections": [
        {"from": 0, "to": 3, "kind": "behind_camera", "topic": "kamera", "quality": 1},
        {"from": 4, "to": 7, "kind": "greeting", "topic": "selam", "quality": 2},
        {"from": 8, "to": 25, "kind": "talk", "topic": "kahvaltı", "quality": 3},
        {"from": 26, "to": 30, "kind": "farewell", "topic": "veda", "quality": 2},
        {"from": 31, "to": 39, "kind": "behind_camera", "topic": "kurgu", "quality": 1}]},
    {"id": "ride", "concept": "motor", "sections": [{"from": 0, "to": 19, "kind": "talk", "topic": "motor", "quality": 2}]}]}
part = lambda sid, scenic="": {"section": sid, "why": "", "scenic_clip_before": scenic}
STORY = {"episodes": [{"title": "Ada", "premise": "", "ending": "", "parts": [   # the goodbye stands too early
    part("1.2"), part("1.4"), part("1.3"), part("2.1", "sea"), part("2.1"), part("9.9"), part("1.1")]}]}


def _ask(check=None, shots=None, log=None):
    def ask(prompt, schema, step):
        if log is not None:
            log.append((step, prompt))
        return {"notes": NOTES, "story": STORY, "check": check or {"drop": [], "opening_ok": True, "ending_ok": True},
                "shots": {"shots": shots or []}}[step]
    return ask


def test_the_story_opens_with_the_greeting_ends_with_the_goodbye_and_leaves_camera_talk_out(footage, tmp_path):
    raw, _ = sp.plan(*footage, _ask(), tmp_path, skip_flags={"pocket_shot"})
    scenes = raw["chapters"][0]["scenes"]
    assert [(s["clip_id"], s["role"]) for s in scenes] == [
        ("talk", "a_roll"), ("sea", "b_roll"), ("ride", "a_roll"), ("talk", "a_roll")]
    assert (scenes[0]["start"], scenes[0]["end"]) == (16.0, 103.5)   # greeting and topic, uncut
    assert (scenes[-1]["start"], scenes[-1]["end"]) == (104.0, 123.5)


def test_a_talk_is_read_once_and_unusable_pictures_are_never_offered(footage, tmp_path):
    log = []
    sp.plan(*footage, _ask(log=log), tmp_path, skip_flags={"pocket_shot"})
    sp.plan(*footage, _ask(log=log), tmp_path, skip_flags={"pocket_shot"})
    assert [s for s, _ in log].count("notes") == 1
    story = next(p for s, p in log if s == "story")
    assert "\nsea|" in story and "\nbad|" not in story and "kamera" not in story


def test_the_last_check_may_not_take_the_episode_apart(footage, tmp_path):
    raw, rep = sp.plan(*footage, _ask({"drop": [{"from": 1, "to": 40}, {"from": 5, "to": 6}]}), tmp_path)
    assert rep[0]["dropped"] == 2


def test_pictures_stay_rare_and_off_the_first_and_last_lines(footage, tmp_path):
    index, speech = footage
    lines = [{"clip_id": "talk", "i": i, "part": 0} for i in range(40)]
    shots = [{"line": n, "clip": "sea"} for n in (1, 10, 11, 20, 30, 35, 40)] + [{"line": 15, "clip": "nope"}]
    assert sp.choose_shots(lines, index, speech, ["sea"], _ask(shots=shots)) == {10: "sea", 20: "sea", 30: "sea"}


def test_files_are_ordered_by_the_date_in_their_name_not_by_folder():
    clips = {"late": {"path": "/v/DJI_20260927102608_x.mp4"}, "night": {"path": "/v/KP_night.mp4"},
             "first": {"path": "/v/z_party/DJI_20260926165256_y.mp4"}}
    assert sp.filming_order({"clips": clips}) == ["first", "late", "night"]


def test_a_short_story_is_not_filled_up_and_shows_only_the_pictures_it_asked_for(footage, tmp_path, monkeypatch, capsys):
    index, _ = footage

    class Provider:
        def ask_json(self, prompt, schema, models=None):
            step = {id(sp.NOTES_SCHEMA): "notes", id(sp.STORY_SCHEMA): "story",
                    id(sp.CHECK_SCHEMA): "check", id(sp.SHOTS_SCHEMA): "shots"}[id(schema)]
            return _ask(shots=[{"line": 12, "clip": "sea"}])(prompt, schema, step), (models or ["lite"])[0]
    monkeypatch.setattr("providers.get_provider", lambda settings, name=None: Provider())
    ai_director.run({"ai_director": {"target_length": "series"}},
                    {"id": "m", "speech_dominant": True, "pipeline": ["transcriber"]}, None, tmp_path, index)
    plan = json.loads((tmp_path / "edit_plan.json").read_text(encoding="utf-8"))
    scenes = [s for ch in plan["chapters"] for s in ch["scenes"]]
    said = [s for s in scenes if s["role"] == "a_roll"]
    assert plan["source"] == "ai" and plan["ai_model"] == ai_director.STORY_MODEL
    assert said[0]["start"] >= 15 and said[-1]["end"] < 124.5   # no camera talk at either end
    assert [o["clip_id"] for s in scenes for o in s.get("overlays", [])] == ["sea"]
    assert all("shots" not in s for s in scenes)


def test_a_slow_greeting_before_the_first_sentence_is_heard():
    said = [{"start": 10.0, "end": 14.4, "text": "Selamlar."}, {"start": 14.4, "end": 16.4, "text": "Adadayız."},
            {"start": 16.4, "end": 20.0, "text": "Burası adanın en sakin yeri galiba."}]
    clip = _clip("a", 20, [{"start": 1.0, "end": 5.0, "text": "Tamam."}, *said])
    assert ai_director._usable_speech(clip) == said


def test_a_greeting_moves_to_the_front_together_with_its_talk():
    sec = lambda cid, kind="talk": {"clip_id": cid, "kind": kind}
    sections = {"1.1": sec("pai"), "2.1": sec("isle", "greeting"), "2.2": sec("isle"), "2.3": sec("isle", "farewell"),
                "3.1": sec("boat")}
    order = [{"section": s} for s in ("1.1", "2.1", "2.2", "2.3", "3.1")]
    assert [p["section"] for p in sp._tidy(order, sections)] == ["2.1", "2.2", "1.1", "3.1", "2.3"]


def test_silence_stays_while_something_is_shown():
    segs = [{"start": 0, "end": 4, "text": "a"}, {"start": 7, "end": 11, "text": "b"}]
    cfg = {"max_speech_gap_sec": 1.2, "min_scene_duration_sec": 2}
    cut = lambda **k: [{"scenes": [{"clip_id": "c", "start": 0, "end": 11, "role": "a_roll", **k}]}]
    talk, eating = cut(), cut(pauses=True)
    ai_director._tighten_speech(talk, {"c": segs}, cfg), ai_director._tighten_speech(eating, {"c": segs}, cfg)
    assert (len(talk[0]["scenes"]), len(eating[0]["scenes"])) == (2, 1)


def test_the_ai_is_told_in_which_folder_a_clip_was_filmed(footage, tmp_path):
    index, speech = footage
    for cid, where in (("talk", "Island"), ("ride", "Island"), ("sea", "Island/party"), ("bad", "Island")):
        index["clips"][cid]["path"] = f"/v/{where}/" + index["clips"][cid]["path"].split("/")[-1]
    log = []
    sp.plan(index, speech, _ask(log=log), tmp_path)
    said = dict(reversed(log))
    assert "folder=Island name=- seen" in said["notes"] and "/v/" not in said["notes"]
    assert "[Island/party] DJI_20260929120000_c" in said["story"] and "[Island]: sohbet" in said["story"]


def test_the_last_check_never_removes_the_hello_or_the_whole_goodbye(footage, tmp_path):
    check = {"drop": [{"from": 1, "to": 4, "why": ""}], "opening_ok": True, "ending_ok": True}
    raw, _ = sp.plan(*footage, _ask(check=check), tmp_path)
    assert raw["chapters"][0]["scenes"][0]["start"] == 16.0


def test_an_episode_closes_with_the_goodbye_of_the_talk_that_opened_it():
    sec = lambda kind, cid="a": {"clip_id": cid, "kind": kind}
    sections = {"1.1": sec("greeting"), "1.2": sec("talk"), "1.3": sec("farewell"), "2.1": sec("talk", "b")}
    add = lambda *ids: [p["section"] for p in sp._add_goodbye([{"section": i} for i in ids], sections)]
    assert add("1.1", "1.2") == ["1.1", "1.2", "1.3"]
    assert add("2.1") == ["2.1"] and add("1.1", "1.3") == ["1.1", "1.3"]


def test_a_story_that_uses_little_is_looked_at_once_more(footage, tmp_path):
    log, small = [], {"episodes": [{"title": "Ada", "premise": "", "ending": "", "parts": [part("1.2")]}]}
    def ask(prompt, schema, step):
        log.append(step)
        return small if step == "story" and log.count("story") == 1 else _ask()(prompt, schema, step)
    raw, _ = sp.plan(*footage, ask, tmp_path, min_minutes=8)
    assert log.count("story") == 2 and {s["clip_id"] for s in raw["chapters"][0]["scenes"]} >= {"talk", "ride"}
    log.clear()
    sp.plan(*footage, ask, tmp_path)   # no length wished: one request
    assert log.count("story") == 1


def test_one_clip_is_told_in_the_order_it_was_filmed():
    sections = {"1.1": {"clip_id": "a", "from": 0}, "1.2": {"clip_id": "a", "from": 9}, "2.1": {"clip_id": "b", "from": 0}}
    parts = [{"section": "1.2", "scenic": ""}, {"section": "2.1", "scenic": ""}, {"section": "1.1", "scenic": "sea"}]
    assert [(p["section"], p["scenic"]) for p in sp._in_filming_order(parts, sections)] == [
        ("1.1", ""), ("2.1", ""), ("1.2", "sea")]


@pytest.mark.parametrize("name, words", [
    ("DJI_20260929123427_walkfromseasta_PHANGAN.MP4", "walkfromseasta PHANGAN"), ("DJI_20260930134707_0024_D.MP4", ""),
    ("GX010123.MP4", ""), ("IMG_1234.mov", ""), ("PXL_20260101_101010123.mp4", ""), ("C0001.MP4", ""),
    ("7-eleven kahvaltı.mp4", "7-eleven kahvaltı"), ("KP_motorbike.MP4", "KP motorbike"), ("Full Moon (2).mp4", "Full Moon")])
def test_the_words_in_a_file_name_are_told_from_camera_numbers(name, words):
    assert sp.given_name({"path": "/v/" + name}) == words


def test_the_ai_sees_the_name_of_a_picture(footage, tmp_path):
    index, speech = footage
    index["clips"]["sea"]["path"] = "/v/DJI_20260929120000_zenbeach.MP4"
    log = []
    sp.plan(index, speech, _ask(log=log), tmp_path, skip_flags={"pocket_shot"})
    said = dict(log)
    assert 'named "zenbeach"' in said["story"] and 'named "zenbeach"' in said["shots"]


def _run_director(index, monkeypatch, tmp_path, shots=(), log=None, note=""):
    class Provider:
        def ask_json(self, prompt, schema, models=None):
            step = {id(sp.NOTES_SCHEMA): "notes", id(sp.STORY_SCHEMA): "story",
                    id(sp.CHECK_SCHEMA): "check", id(sp.SHOTS_SCHEMA): "shots"}[id(schema)]
            return _ask(shots=list(shots), log=log)(prompt, schema, step), (models or ["lite"])[0]
    monkeypatch.setattr("providers.get_provider", lambda settings, name=None: Provider())
    ai_director.run({"ai_director": {"target_length": "series", "director_note": note}},
                    {"id": "m", "speech_dominant": True, "pipeline": ["transcriber"]}, None, tmp_path, index)
    plan = json.loads((tmp_path / "edit_plan.json").read_text(encoding="utf-8"))
    return [s for ch in plan["chapters"] for s in ch["scenes"]]


def test_a_useall_picture_plays_whole_once_and_is_never_cut_into_cutaways(footage, tmp_path, monkeypatch):
    index, _ = footage
    walk = _clip("DJI_20260929110000_sahil_useall", 42, [{"start": 3, "end": 6, "text": "bak bak deniz çok güzel"}] * 1)
    index["clips"]["walk"] = {**walk, "use_all": True}   # (a few words in it: still a picture)
    log = []
    scenes = _run_director(index, monkeypatch, tmp_path, [{"line": 12, "clip": "walk"}], log)
    whole = [s for s in scenes if s["clip_id"] == "walk"]
    assert len(whole) == 1 and whole[0]["role"] == "b_roll"
    assert (whole[0]["start"], whole[0]["end"]) == (0.0, 42.0)          # longer than the 18 s B-roll cap
    assert not [o for s in scenes for o in s.get("overlays", []) if o["clip_id"] == "walk"]
    shots_prompt = next(p for s, p in log if s == "shots")
    assert "\nwalk|" not in shots_prompt


def test_a_useall_picture_the_story_chose_as_a_break_is_not_shown_twice(footage, tmp_path):
    index, speech = footage
    index["clips"]["sea"]["use_all"] = True
    raw, _ = sp.plan(index, speech, _ask(), tmp_path, skip_flags={"pocket_shot"})
    sea = [s for s in raw["chapters"][0]["scenes"] if s["clip_id"] == "sea"]
    assert len(sea) == 1 and (sea[0]["start"], sea[0]["end"]) == (0.0, 60.0) and sea[0]["use_all"]


def test_the_note_for_this_video_reaches_every_choice_but_not_the_cached_notes(footage, tmp_path, monkeypatch):
    log, wish, index = [], "sahili {uzun} tut", footage[0]
    _run_director(index, monkeypatch, tmp_path, log=log, note=wish)
    told = {step: wish in prompt for step, prompt in log}
    assert told["notes"] is False and told["story"] and told["check"]
    log.clear()
    _run_director(index, monkeypatch, tmp_path, log=log)
    assert log and not any("CREATOR'S NOTE" in prompt for _, prompt in log)
