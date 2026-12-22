"""project.json in the workspace: what the shown video was made from survives cancels, failures,
page reloads, server restarts and a trip to the archive."""
import json
import os
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import ui_server  # noqa: E402

START = ui_server._start_process  # the fixtures below replace it
from test_projects import archive, client, make_project, ws  # noqa: E402,F401


def _save(end):
    ui_server.EDIT_PLAN.write_text(json.dumps({"chapters": [{"chapter_id": 1, "scenes": [
        {"scene_id": "s1", "clip_id": "a", "start": 0, "end": end, "role": "a_roll"}]}]}), encoding="utf-8")


def _edit(end):
    r = client.post("/api/scene-edit", json={"chapter_idx": 0, "scene_idx": 0, "clip_end": end})
    assert r.status_code == 200, r.text


def _job(monkeypatch, code, mode):
    """Run a real child process as the job and wait for its end."""
    monkeypatch.setattr(ui_server, "_start_process", START)
    START([sys.executable, "-c", code], mode, None)
    for _ in range(200):
        if ui_server.RUN.info()["status"] != "running":
            return ui_server.RUN.info()
        time.sleep(0.05)
    raise AssertionError("job did not end")


@pytest.fixture
def proj(ws, monkeypatch):  # noqa: F811
    monkeypatch.setattr(ui_server, "OLDER_BAK", None)  # left by the job of another test
    make_project(ws, "a", "a")
    _save(10)
    (ui_server.OUTPUTS_DIR / "final_draft.mp4").write_bytes(b"video of 10 s")
    return ws


def _needs():
    return client.get("/api/edit-plan").json()["needs_render"]


def test_undo_reaches_the_shown_video_after_a_failed_render(proj, monkeypatch):
    assert not _needs()
    _edit(9)
    assert _needs()
    assert _job(monkeypatch, "raise SystemExit(1)", "rerender")["status"] == "error"
    assert _needs()
    _edit(8)
    bak = json.loads(ui_server.EDIT_PLAN_BAK.read_text(encoding="utf-8"))
    assert bak["chapters"][0]["scenes"][0]["end"] == 10  # what the video shows, not 9
    shown = client.get("/api/edit-plan?shown=1").json()
    assert shown["total_duration"] == 10  # "now playing" follows the video
    assert _job(monkeypatch, "pass", "render_final")["status"] == "done"
    assert _needs()  # a 4K render does not touch the shown draft
    assert _job(monkeypatch, "pass", "rerender")["status"] == "done"
    assert not _needs()


def test_undone_edit_needs_no_render_however_old_the_video_file_is(proj, monkeypatch):
    _job(monkeypatch, "pass", "rerender")
    _edit(9)
    assert _needs()
    monkeypatch.setattr(ui_server, "_start_process", lambda *a, **k: None)
    assert client.post("/api/undo-plan").status_code == 200  # the plan file is now newer than the video
    assert not _needs()


def test_without_draft_mode_the_final_video_counts(proj, monkeypatch):
    (ui_server.OUTPUTS_DIR / "final_draft.mp4").rename(ui_server.OUTPUTS_DIR / "final_4k.mp4")
    assert not _needs()
    _edit(9)
    assert _needs()
    _job(monkeypatch, "pass", "rerender")
    assert not _needs()


def test_a_stopped_new_draft_does_not_lose_the_plan_of_the_shown_video(proj, monkeypatch):
    _job(monkeypatch, "pass", "rerender")
    _edit(9)
    ui_server.EDIT_PLAN_BAK.write_bytes(ui_server.EDIT_PLAN.read_bytes())  # what a new draft does first
    _job(monkeypatch, "raise SystemExit(1)", "cinematic_vlog")  # ended before it wrote a plan
    assert client.get("/api/edit-plan?shown=1").json()["total_duration"] == 10
    assert json.loads(ui_server.EDIT_PLAN_BAK.read_text(encoding="utf-8"))["chapters"][0]["scenes"][0]["end"] == 10


def _plan_job(end, code=1):
    """Child that writes a new plan and then ends with `code` (the render failed)."""
    plan = json.loads(ui_server.EDIT_PLAN.read_text(encoding="utf-8"))
    plan["chapters"][0]["scenes"][0]["end"] = end
    return (f"import pathlib; pathlib.Path({str(ui_server.EDIT_PLAN)!r}).write_text({json.dumps(plan)!r},"
            f" encoding='utf-8'); raise SystemExit({code})")


def _backed_up():
    return json.loads(ui_server.EDIT_PLAN_BAK.read_text(encoding="utf-8"))["chapters"][0]["scenes"][0]["end"]


def test_retrying_ai_twice_keeps_the_edit_made_by_hand(proj, monkeypatch):
    def retry(code):
        monkeypatch.setattr(ui_server, "_start_process", lambda *a: None)
        assert client.post("/api/retry-ai-edit", json={"mode": "cinematic_vlog"}).status_code == 200
        _job(monkeypatch, code, "retry_ai")
    _edit(9)
    retry(_plan_job(5))             # new cut written, its render failed
    assert _backed_up() == 9
    retry(_plan_job(4))             # tried again without touching it
    assert _backed_up() == 9
    _edit(3)                        # but work on top of that cut counts
    retry(_plan_job(2))
    assert _backed_up() == 3


@pytest.mark.parametrize("old_project", [False, True])
@pytest.mark.parametrize("edited", [False, True])
def test_a_new_cut_that_never_came_leaves_undo_as_it_was(proj, monkeypatch, edited, old_project):
    _save(9)
    _edit(8)
    _job(monkeypatch, "pass", "rerender")        # Undo -> 9
    if edited:
        _edit(7)                                 # Undo -> 8
        os.utime(ui_server.EDIT_PLAN, (time.time() + 9,) * 2)
    if old_project:
        (ui_server.WORKSPACE / ui_server.RENDERED_PLAN).unlink()
    before = _backed_up()
    monkeypatch.setattr(ui_server, "_start_process", lambda *a, **k: None)
    assert client.post("/api/retry-ai-edit", json={"mode": "cinematic_vlog"}).status_code == 200
    _job(monkeypatch, "raise SystemExit(1)", "retry_ai")
    assert _backed_up() == before


def test_a_failed_second_draft_offers_no_empty_undo(proj, monkeypatch):
    ui_server.EDIT_PLAN_BAK.unlink(missing_ok=True)
    _job(monkeypatch, "pass", "rerender")
    monkeypatch.setattr(ui_server, "_start_process", lambda *a, **k: None)
    client.post("/api/retry-ai-edit", json={"mode": "cinematic_vlog"})
    _job(monkeypatch, "raise SystemExit(1)", "retry_ai")
    assert client.get("/api/can-undo").json() == {"can_undo": False}


@pytest.mark.parametrize("first, second", [("run", "run"), ("run", "retry"), ("retry", "run")])
def test_two_failed_cuts_in_a_row_keep_the_edit_made_by_hand(proj, monkeypatch, first, second):
    folder = ui_server.WORKSPACE.parent / "a"
    folder.mkdir(exist_ok=True)
    (folder / "a.mp4").write_bytes(b"x")
    monkeypatch.setattr(ui_server, "_project_folder", lambda: folder)
    monkeypatch.setattr(ui_server, "_known_folder", lambda: folder)

    def go(kind, code):
        monkeypatch.setattr(ui_server, "_start_process", lambda *a: None)
        url, body = ("/api/run", {"input_folder": str(folder)}) if kind == "run" else ("/api/retry-ai-edit", {})
        assert client.post(url, json={"mode": "cinematic_vlog", **body}).status_code == 200
        _job(monkeypatch, code, "cinematic_vlog" if kind == "run" else "retry_ai")
    _edit(9)
    go(first, _plan_job(5))
    go(second, _plan_job(4))
    assert _backed_up() == 9
    _job(monkeypatch, "pass", "render_final")    # this cut was watched in 4K: now it counts
    go(second, _plan_job(3))
    assert _backed_up() == 4


def test_an_edit_on_top_of_an_unseen_cut_survives_a_job_that_made_nothing(proj, monkeypatch):
    def retry(code):
        monkeypatch.setattr(ui_server, "_start_process", lambda *a: None)
        client.post("/api/retry-ai-edit", json={"mode": "cinematic_vlog"})
        _job(monkeypatch, code, "retry_ai")
    _job(monkeypatch, "pass", "rerender")
    _edit(9)
    retry(_plan_job(5))
    _edit(3)
    retry("raise SystemExit(1)")
    assert _backed_up() == 9


def test_a_step_back_on_an_unseen_cut_keeps_the_edit_made_by_hand(proj, monkeypatch):
    def retry(code):
        monkeypatch.setattr(ui_server, "_start_process", lambda *a: None)
        client.post("/api/retry-ai-edit", json={"mode": "cinematic_vlog"})
        _job(monkeypatch, code, "retry_ai")
    _job(monkeypatch, "pass", "rerender")
    _edit(9)
    retry(_plan_job(5))
    _edit(3)
    assert client.post("/api/step-back", json={}).status_code == 200
    retry(_plan_job(4))
    assert _backed_up() == 9


def test_a_job_that_cannot_start_leaves_undo_as_it_was(proj, monkeypatch):
    _job(monkeypatch, "pass", "rerender")
    _edit(9)
    _job(monkeypatch, "pass", "rerender")
    before = _backed_up()

    def fails(*a):
        raise ui_server.HTTPException(500, "x")
    monkeypatch.setattr(ui_server, "_start_process", fails)
    client.post("/api/retry-ai-edit", json={"mode": "cinematic_vlog"})
    assert before != 9 and _backed_up() == before


def test_edits_are_taken_back_one_by_one(proj, monkeypatch):
    back = lambda: client.post("/api/step-back", json={})
    end = lambda: json.loads(ui_server.EDIT_PLAN.read_text(encoding="utf-8"))["chapters"][0]["scenes"][0]["end"]
    assert client.get("/api/edit-plan").json()["can_step_back"] is False and back().status_code == 400
    _job(monkeypatch, "pass", "rerender")
    for e in (9, 8, 7):
        _edit(e)
    assert client.get("/api/edit-plan").json()["can_step_back"] is True
    for left in (8, 9):
        r = back()
        assert r.status_code == 200 and r.json()["needs_render"] is True and end() == left
    r = back().json()
    assert end() == 10 and r["needs_render"] is False and r["can_step_back"] is False  # the shown video again
    _edit(6)
    _save(5)                                     # a new draft: steps of the old one lead nowhere
    assert client.get("/api/edit-plan").json()["can_step_back"] is False and back().status_code == 400
    _edit(4)
    assert back().status_code == 200 and end() == 5 and back().status_code == 400


def test_a_step_back_after_a_render_can_be_undone_to_the_video(proj, monkeypatch):
    _edit(9)
    _job(monkeypatch, "pass", "rerender")
    assert client.post("/api/step-back", json={}).json()["needs_render"] is True
    assert _backed_up() == 9                     # what the video shows


def test_archive_keeps_the_plan_of_the_shown_video(proj, monkeypatch):
    _job(monkeypatch, "pass", "rerender")
    _edit(9)
    monkeypatch.setattr(ui_server, "_start_process", lambda *a, **k: None)
    pid = archive(proj)
    assert (proj / "archive" / pid / ui_server.RENDERED_PLAN).is_file()
    r = client.post("/api/projects/open", json={"id": pid})
    assert r.json()["needs_render"] is True
    assert client.get("/api/edit-plan?shown=1").json()["total_duration"] == 10


def test_a_cancelled_render_does_not_count_as_shown(proj, monkeypatch):
    _job(monkeypatch, "pass", "rerender")
    _edit(9)
    monkeypatch.setattr(ui_server, "_start_process", START)
    START([sys.executable, "-c", "import time; time.sleep(0.5)"], "rerender", None)
    ui_server.RUN.cancelled = True  # stopped just as it ended by itself
    while ui_server.RUN.info()["status"] == "running":
        time.sleep(0.05)
    assert _needs()


def test_first_edit_keeps_the_backup_when_the_plan_is_newer_than_the_video(proj):
    """Server died after the planner, or a project of an older version with un-rendered edits."""
    ui_server.EDIT_PLAN_BAK.write_bytes(ui_server.EDIT_PLAN.read_bytes())
    _save(9)
    os.utime(ui_server.OUTPUTS_DIR / "final_draft.mp4", (1, 1))
    _edit(8)
    assert json.loads(ui_server.EDIT_PLAN_BAK.read_text(encoding="utf-8"))["chapters"][0]["scenes"][0]["end"] == 10


def test_a_4k_video_does_not_hide_edits_the_draft_lacks(proj):
    """Older version: edited, then rendered in 4K. The draft on screen still is the old one."""
    ui_server.EDIT_PLAN_BAK.write_bytes(ui_server.EDIT_PLAN.read_bytes())
    _save(9)
    (ui_server.OUTPUTS_DIR / "final_4k.mp4").write_bytes(b"video of 9 s")
    os.utime(ui_server.OUTPUTS_DIR / "final_draft.mp4", (1, 1))
    assert _needs()
    _edit(8)
    assert json.loads(ui_server.EDIT_PLAN_BAK.read_text(encoding="utf-8"))["chapters"][0]["scenes"][0]["end"] == 10


def test_a_damaged_copy_of_the_shown_plan_is_passed_over(proj):
    ui_server.EDIT_PLAN_BAK.write_bytes(ui_server.EDIT_PLAN.read_bytes())
    _save(9)
    os.utime(ui_server.OUTPUTS_DIR / "final_draft.mp4", (1, 1))
    (ui_server.WORKSPACE / ui_server.RENDERED_PLAN).write_text("{broken", encoding="utf-8")
    r = client.get("/api/edit-plan?shown=1")
    assert r.status_code == 200 and r.json()["total_duration"] == 10


def test_opening_survives_settings_that_cannot_be_written(proj, monkeypatch):
    pid = archive(proj)
    ui_server.RUN.input_folder = str(proj.parent / "b")
    monkeypatch.setattr(ui_server, "update_settings", lambda patch: (_ for _ in ()).throw(OSError("locked")))
    r = client.post("/api/projects/open", json={"id": pid})
    assert r.status_code == 200 and ui_server._project_folder() == proj.parent / "a"


def test_a_guessed_folder_is_not_written_down_as_known(proj):
    ui_server.RUN.input_folder = None
    pid = archive(proj)
    assert json.loads((proj / "archive" / pid / "project.json").read_text(encoding="utf-8"))["input_folder"] is None
    r = client.post("/api/projects/open", json={"id": pid})
    assert r.json()["input_folder"] and ui_server._known_folder() is None
    ui_server.RUN.input_folder = None                # put away by a draft from another folder: the same
    other = proj.parent / "other"
    other.mkdir()
    (other / "x.mp4").write_bytes(b"x")
    pid = client.post("/api/run", json={"mode": "cinematic_vlog", "input_folder": str(other)}).json()["archived_id"]
    assert json.loads((proj / "archive" / pid / "project.json").read_text(encoding="utf-8"))["input_folder"] is None


def test_a_new_cut_without_its_video_is_pending(proj, monkeypatch):
    _job(monkeypatch, "pass", "rerender")
    code = (f"p = r'{ui_server.EDIT_PLAN}'; s = open(p).read(); open(p, 'w').write(s.replace('10', '7')); "
            "raise SystemExit(1)")
    _job(monkeypatch, code, "cinematic_vlog")  # planner done, renderer failed
    assert _needs() and ui_server._pending()


def test_old_errors_are_not_shown_again(proj, monkeypatch):
    bad = _job(monkeypatch, "print('[renderer] FAILED: scene c1_s02'); raise SystemExit(1)", "rerender")
    assert "c1_s02" in bad["notice"]
    assert _job(monkeypatch, "pass", "rerender")["notice"] is None
    full = _job(monkeypatch, "raise OSError('No space left on device')", "render_final")
    assert full["notice"] == "No space left on device"


def test_sound_settings_reach_the_video_without_a_new_draft(proj, monkeypatch):
    sound = lambda **kw: client.post("/api/settings", json={"audio": kw})
    assert not _needs()                          # a project of an older version: not known, no alarm
    sound(music_during_speech="duck")
    assert _needs()                              # but from now on a change is seen
    assert _job(monkeypatch, "pass", "rerender")["status"] == "done"
    assert not _needs()
    for change, back in (({"music_during_speech": "off"}, {"music_during_speech": "duck"}),
                         ({"mastering_enabled": False}, {"mastering_enabled": True}),
                         ({"broll_music_volume": 0.25}, {"broll_music_volume": 0.42})):
        sound(**change)
        assert _needs(), change
        sound(**back)
        assert not _needs(), back
    sound(music_source="local")                  # only a new draft picks music
    assert not _needs()


def test_filler_counter_switch_asks_for_a_new_render(proj, monkeypatch):
    counter = lambda **kw: client.post("/api/settings", json={"filler_counter": kw})
    counter(enabled=False, word="şey")
    _job(monkeypatch, "pass", "rerender")
    assert not _needs()
    counter(word="um")                           # off: the word does not matter
    assert not _needs()
    counter(enabled=True)
    assert _needs()
    _job(monkeypatch, "pass", "rerender")
    assert not _needs()
    counter(word="UM ")                          # the same word
    assert not _needs()
    counter(word="şey")
    assert _needs()


def test_colour_look_belongs_to_the_project(proj, monkeypatch):
    look = lambda v: client.post("/api/settings", json={"visuals": {"lut_preset": v}})
    look("warm_sunset")
    _job(monkeypatch, "pass", "rerender")
    assert not _needs()
    look("cool_night")
    assert _needs()  # chosen, but not in the video yet
    look("warm_sunset")
    monkeypatch.setattr(ui_server, "_start_process", lambda *a, **k: None)
    pid = archive(proj)
    look("cool_night")
    r = client.post("/api/projects/open", json={"id": pid})
    assert r.status_code == 200 and r.json()["needs_render"] is False
    assert client.get("/api/settings").json()["visuals"]["lut_preset"] == "warm_sunset"


def test_parent_folder_is_another_project_once_the_folder_is_known(proj, monkeypatch):
    raw = proj.parent / "a"
    _job(monkeypatch, "pass", "rerender")
    START([sys.executable, "-c", "pass"], "cinematic_vlog", str(raw))
    while ui_server.RUN.info()["status"] == "running":
        time.sleep(0.05)
    ui_server.RUN = ui_server.RunState()  # server restart
    assert ui_server._project_folder() == raw
    monkeypatch.setattr(ui_server, "_start_process", lambda *a, **k: None)
    r = client.post("/api/run", json={"mode": "cinematic_vlog", "input_folder": str(proj.parent)})
    assert r.status_code == 200 and r.json()["archived_id"]


def test_video_without_a_plan_is_archived_too(proj):
    ui_server.EDIT_PLAN.unlink()
    other = proj.parent / "b"
    other.mkdir()
    (other / "b.mp4").write_bytes(b"raw")
    r = client.post("/api/run", json={"mode": "cinematic_vlog", "input_folder": str(other)})
    old = proj / "archive" / r.json()["archived_id"]
    assert (old / "outputs" / "final_draft.mp4").read_bytes() == b"video of 10 s"


def test_open_works_when_only_project_json_is_left(proj):
    pid = archive(proj)
    (proj / "project.json").write_text("{}", encoding="utf-8")
    assert client.post("/api/projects/open", json={"id": pid}).status_code == 200


def test_one_broken_archive_does_not_hide_the_others(proj):
    good = archive(proj)
    for i, text in enumerate(('{"chapters": 3}', '{"chapters": [{"scenes": 3}]}', '{"chapters": [7]}')):
        bad = proj / "archive" / f"bad_{i}"
        bad.mkdir()
        (bad / "edit_plan.json").write_text(text, encoding="utf-8")
    r = client.get("/api/projects")
    assert r.status_code == 200 and good in {p["id"] for p in r.json()["projects"]}


def test_a_cut_shown_as_a_draft_is_not_unseen_any_more(proj, monkeypatch):
    _job(monkeypatch, _plan_job(5), "retry_ai")
    _job(monkeypatch, "raise SystemExit(1)", "retry_ai")
    ui_server._set_state(unseen_plan=ui_server._plan_mark())
    _job(monkeypatch, "pass", "rerender")
    assert not ui_server._read_dict(ui_server.WORKSPACE / ui_server.PROJECT_META).get("unseen_plan")


def test_previous_plan_is_not_offered_when_it_is_this_same_plan(proj, monkeypatch):
    _job(monkeypatch, "pass", "rerender")
    _edit(9)
    assert client.get("/api/edit-plan").json()["can_undo"]
    client.post("/api/step-back")
    assert client.get("/api/edit-plan").json()["can_undo"] is False
    assert client.get("/api/can-undo").json() == {"can_undo": False}
    assert client.post("/api/undo-plan").status_code == 400
    _edit(8)
    assert client.get("/api/edit-plan").json()["can_undo"]


def test_a_project_with_only_a_4k_video_is_up_to_date_after_its_4k_render(proj, monkeypatch):
    draft = ui_server.OUTPUTS_DIR / "final_draft.mp4"
    draft.replace(ui_server.OUTPUTS_DIR / "final_4k.mp4")
    _edit(9)
    assert _needs()
    _job(monkeypatch, "pass", "render_final")
    assert not _needs()


def test_hand_edit_survives_a_computer_that_went_off_during_a_new_cut(proj, monkeypatch):
    mine = json.loads((proj / "edit_plan.json").read_text(encoding="utf-8"))

    def power_cut(*job):  # ai_director wrote its plan, then everything stopped: nobody saw that cut
        (proj / "edit_plan.json").write_text(json.dumps({"chapters": [], "by": "ai"}), encoding="utf-8")
        future = time.time() + 60
        os.utime(proj / "edit_plan.json", (future, future))
    monkeypatch.setattr(ui_server, "_start_process", power_cut)
    ui_server._start_new_cut()
    ui_server._start_new_cut()  # after the restart
    monkeypatch.setattr(ui_server, "_start_process", lambda *job: None)  # off again, before a new plan came
    ui_server._start_new_cut()
    ui_server._start_new_cut()
    assert json.loads((proj / "edit_plan.bak.json").read_text(encoding="utf-8")) == mine


def test_a_settings_section_cannot_be_replaced_by_something_else(proj, monkeypatch):
    path = proj / "settings.json"
    path.write_text('{"audio": {"a": 1}}', encoding="utf-8")
    monkeypatch.setattr(ui_server, "SETTINGS_FILE", path)
    assert client.post("/api/settings", json={"audio": "x"}).status_code == 400
    assert client.post("/api/settings", json={"audio": {"b": 2}}).json() == {"audio": {"a": 1, "b": 2}}


def _cut_off(monkeypatch, end):
    """A new AI cut whose computer went off after the plan was written."""
    def power_cut(*job):
        plan = json.loads(ui_server.EDIT_PLAN.read_text(encoding="utf-8"))
        plan["chapters"][0]["scenes"][0]["end"] = end
        ui_server.EDIT_PLAN.write_text(json.dumps(plan), encoding="utf-8")
    monkeypatch.setattr(ui_server, "_start_process", power_cut)
    ui_server._start_new_cut()


def test_a_step_back_after_a_power_cut_keeps_the_edit_made_by_hand(proj, monkeypatch):
    _job(monkeypatch, "pass", "rerender")
    _edit(9)
    _cut_off(monkeypatch, 5)
    _edit(3)
    assert client.post("/api/step-back", json={}).status_code == 200
    _cut_off(monkeypatch, 4)
    assert _backed_up() == 9


def test_a_job_that_cannot_start_after_a_power_cut_keeps_the_edit_made_by_hand(proj, monkeypatch):
    _job(monkeypatch, "pass", "rerender")
    _edit(9)
    _cut_off(monkeypatch, 5)

    def fails(*a):
        raise ui_server.HTTPException(500, "x")
    monkeypatch.setattr(ui_server, "_start_process", fails)
    with pytest.raises(ui_server.HTTPException):
        ui_server._start_new_cut()
    _cut_off(monkeypatch, 4)
    assert _backed_up() == 9


def test_a_nested_settings_section_cannot_be_replaced_either(proj, monkeypatch):
    path = proj / "settings.json"
    path.write_text('{"audio": {"a": {"b": 1}}}', encoding="utf-8")
    monkeypatch.setattr(ui_server, "SETTINGS_FILE", path)
    assert client.post("/api/settings", json={"audio": {"a": "x"}}).status_code == 400
    assert json.loads(path.read_text(encoding="utf-8")) == {"audio": {"a": {"b": 1}}}


def _scenes(*spans):
    ui_server.EDIT_PLAN.write_text(json.dumps({"chapters": [{"chapter_id": 1, "title": "A", "scenes": [
        {"scene_id": f"s{i}", "clip_id": c, "start": a, "end": b, "role": "a_roll"}
        for i, (c, a, b) in enumerate(spans)]}]}), encoding="utf-8")


def test_a_reel_whose_place_shows_other_footage_is_not_rendered(proj, monkeypatch):
    from blocks import reels_maker
    made = []
    monkeypatch.setattr(reels_maker, "render_reel", lambda *a, **k: made.append(a) or {"ok": False, "error": "stop"})
    monkeypatch.setattr(reels_maker, "extract_reel_cues", lambda *a, **k: [])
    monkeypatch.setattr(reels_maker, "clean_reel_window", lambda ws_, a, b, *x, **k: {
        "start_sec": a, "end_sec": b, "trimmed_lead": 0, "trimmed_tail": 0, "broll_inside": []})
    shown = ui_server.WORKSPACE / ui_server.RENDERED_PLAN
    a, b, c = ("a", 0, 10), ("b", 5, 15), ("c", 0, 10)
    _scenes(a, b, c)
    shown.write_bytes(ui_server.EDIT_PLAN.read_bytes())
    cid = client.post("/api/reels/custom", json={"start_sec": 12, "end_sec": 18}).json()["candidate"]["id"]

    def ask():
        r = client.post("/api/reels/render", json={"candidate_id": cid, "quality": "preview"})
        return r.status_code, r.json()["detail"]
    assert ask() == (500, "stop") and made
    _scenes(b, c)  # edited, not rendered: the video still shows the old edit
    assert ask() == (500, "stop")
    assert client.post("/api/reels/custom", json={"start_sec": 12, "end_sec": 18}).status_code == 409  # marked on the old video
    shown.write_bytes(ui_server.EDIT_PLAN.read_bytes())
    made.clear()
    code, text = ask()
    assert code == 409 and "Kurgu değişti" in text and not made
    four_k = ui_server.OUTPUTS_DIR / "final_4k.mp4"  # made from the first edit, as the Reel was
    four_k.write_bytes(b"4k")
    monkeypatch.setattr(reels_maker, "ffprobe_duration", lambda p: 30.0)
    _scenes(a, b, c)
    (ui_server.OUTPUTS_DIR / ui_server.PLAN_4K).write_bytes(ui_server.EDIT_PLAN.read_bytes())
    r = client.post("/api/reels/render", json={"candidate_id": cid, "quality": "final"})
    assert (r.status_code, r.json()["detail"]) == (500, "stop")
    _scenes(b, c)
    plan_4k = ui_server.OUTPUTS_DIR / ui_server.PLAN_4K
    plan_4k.write_bytes(ui_server.EDIT_PLAN.read_bytes())
    final = lambda: client.post("/api/reels/render", json={"candidate_id": cid, "quality": "final"}).status_code
    assert final() == 409
    os.utime(plan_4k, (1000, 1000))  # the 4K was remade without the app: its plan is unknown
    assert final() == 500
    four_k.unlink()
    _scenes(a, b)  # only what comes after the Reel changed
    shown.write_bytes(ui_server.EDIT_PLAN.read_bytes())
    assert ask() == (500, "stop")


def test_a_kit_says_when_its_chapter_times_are_those_of_an_earlier_edit(proj):
    from blocks import publish_kit
    _scenes(("a", 0, 30), ("b", 0, 30))
    plan = json.loads(ui_server.EDIT_PLAN.read_text(encoding="utf-8"))
    tl = publish_kit.build_timeline(plan, {})
    ui_server.KIT_FILE.parent.mkdir(parents=True, exist_ok=True)
    ui_server.KIT_FILE.write_text(json.dumps({"generated_at": "t", "language": "tr", "video": {
        "duration_sec": 60, "plan_duration_sec": 60.0}, "chapters_text": publish_kit.chapters_text(
            publish_kit.youtube_chapters(tl, 60, "tr"))}), encoding="utf-8")
    old = lambda: client.get("/api/publish-kit").json()["old"]
    assert old() is False
    _scenes(("a", 0, 30))
    assert old() is True


def test_a_4k_video_older_than_the_draft_is_marked(proj):
    k4, draft = ui_server.OUTPUTS_DIR / "final_4k.mp4", ui_server.OUTPUTS_DIR / "final_draft.mp4"
    k4.write_bytes(b"4k")
    old = lambda: {f["name"]: f["old"] for f in client.get("/api/outputs").json()}
    os.utime(draft, (1000, 1000))
    assert old() == {"final_4k.mp4": False, "final_draft.mp4": False}
    os.utime(k4, (500, 500))
    assert old() == {"final_4k.mp4": True, "final_draft.mp4": False}


def test_the_note_belongs_to_one_project(proj, monkeypatch):
    cmds = []
    monkeypatch.setattr(ui_server, "_start_process", lambda cmd, *a: cmds.append(cmd))
    folders = [proj.parent / n for n in ("a", "other")]
    for f in folders:
        f.mkdir(exist_ok=True)
        (f / "x.mp4").write_bytes(b"x")
    run = lambda folder, note: client.post("/api/run", json={
        "mode": "cinematic_vlog", "input_folder": str(folder), "director_note": note})
    shown = lambda: client.get("/api/edit-plan").json()["director_note"]
    monkeypatch.setattr(ui_server, "_project_folder", lambda: folders[0])
    monkeypatch.setattr(ui_server, "_known_folder", lambda: folders[0])
    assert run(folders[0], "--sahili\n uzun tut").status_code == 200
    assert cmds[-1][-1] == "--note=--sahili uzun tut" and shown() == "--sahili uzun tut"
    client.post("/api/retry-ai-edit", json={"mode": "cinematic_vlog"})
    assert cmds[-1][-1] == "--note=--sahili uzun tut"           # the same wish when the AI is asked again
    assert run(folders[0], "x" * 501).status_code == 400 and shown() == "--sahili uzun tut"
    pid = run(folders[1], "").json()["archived_id"]             # another folder: another video
    assert not any(c.startswith("--note") for c in cmds[-1]) and shown() == ""
    kept = json.loads((proj / "archive" / pid / "project.json").read_text(encoding="utf-8"))
    assert kept["director_note"] == "--sahili uzun tut"


def test_only_talking_modes_take_a_note():
    assert {m["id"] for m in client.get("/api/modes").json() if m["takes_note"]} == {"cinematic_vlog"}
