"""New Project must never destroy the previous project.

Run from the project folder:  python -m pytest tests
"""
import hashlib
import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import ui_server  # noqa: E402
from blocks import proxy_maker  # noqa: E402

CLIP = {"path": "/raw/trip/a.mp4", "duration": 12.0, "width": 3840, "height": 2160,
        "tags": ["#sunset"], "transcript": "merhaba İstanbul", "has_speech": True}


@pytest.fixture
def ws(tmp_path, monkeypatch):
    """A workspace holding one finished project: proxy, tags, plan and a final render."""
    w = tmp_path / "workspace"
    (w / "proxies").mkdir(parents=True)
    (w / "outputs" / "reels").mkdir(parents=True)
    (w / "proxies" / "abc1234567_360p30.mp4").write_bytes(b"proxy")
    (w / "outputs" / "final_4k.mp4").write_bytes(b"hours of rendering")
    (w / "outputs" / "reels" / "reel_1.mp4").write_bytes(b"reel")
    (w / "media_index.json").write_text(json.dumps({"clips": {"abc1234567": CLIP}}), encoding="utf-8")
    (w / "edit_plan.json").write_text('{"chapters": []}', encoding="utf-8")
    monkeypatch.setattr(ui_server, "WORKSPACE", w)
    monkeypatch.setattr(ui_server, "OUTPUTS_DIR", w / "outputs")
    monkeypatch.setattr(ui_server, "MEDIA_INDEX", w / "media_index.json")
    monkeypatch.setattr(ui_server.RUN, "input_folder", "/raw/Trip Şubat")
    return w


def reset(body=None):
    r = TestClient(ui_server.app).post("/api/project/reset", json=body or {})
    assert r.status_code == 200, r.text
    return r.json()


def test_proxies_survive(ws):
    reset()
    assert (ws / "proxies" / "abc1234567_360p30.mp4").read_bytes() == b"proxy"


def test_tags_and_transcripts_survive_in_the_clip_cache(ws):
    reset()
    assert not (ws / "media_index.json").exists()  # the next project starts with an empty index
    assert proxy_maker.load_clip_cache(ws)["abc1234567"] == CLIP


def test_renders_and_plan_are_archived_not_deleted(ws):
    out = reset()
    archive = Path(out["archived_to"])
    assert archive.parent == ws / "archive"
    assert archive.name.startswith("trip_subat_")
    assert (archive / "outputs" / "final_4k.mp4").read_bytes() == b"hours of rendering"
    assert (archive / "outputs" / "reels" / "reel_1.mp4").exists()
    assert (archive / "edit_plan.json").exists()
    assert list((ws / "outputs").iterdir()) == []  # clean slate for the next project
    assert not (ws / "edit_plan.json").exists()


def test_two_resets_never_overwrite_each_other(ws):
    first = reset()["archived_to"]
    (ws / "outputs" / "final_4k.mp4").write_bytes(b"second project")
    second = reset()["archived_to"]
    assert first != second
    assert (Path(first) / "outputs" / "final_4k.mp4").read_bytes() == b"hours of rendering"
    assert (Path(second) / "outputs" / "final_4k.mp4").read_bytes() == b"second project"


def test_empty_workspace_archives_nothing(tmp_path, monkeypatch):
    w = tmp_path / "workspace"
    monkeypatch.setattr(ui_server, "WORKSPACE", w)
    monkeypatch.setattr(ui_server, "OUTPUTS_DIR", w / "outputs")
    monkeypatch.setattr(ui_server, "MEDIA_INDEX", w / "media_index.json")
    assert reset()["archived_to"] is None
    assert not (w / "archive").exists()


def _clip_id(src):
    return hashlib.sha1(str(src).encode()).hexdigest()[:10]


def test_returning_to_a_folder_reuses_cached_analysis(tmp_path):
    """Back on an old folder after New Project: no re-encode, no re-tag, no re-transcribe."""
    ws, raw = tmp_path / "workspace", tmp_path / "raw"
    (ws / "proxies").mkdir(parents=True)
    raw.mkdir()
    src = (raw / "a.mp4").resolve()
    src.write_bytes(b"raw")
    cid = _clip_id(src)
    (ws / "proxies" / f"{cid}_360p30.mp4").write_bytes(b"proxy")
    proxy_maker.stash_clips(ws, {cid: {**CLIP, "path": str(src)}})

    index = proxy_maker.run({}, {}, raw, ws, {"clips": {}})

    assert index["clips"][cid]["tags"] == ["#sunset"]
    assert index["clips"][cid]["has_speech"] is True


def test_clips_of_another_folder_leave_the_index_but_stay_cached(tmp_path):
    """Picking a different folder without New Project must not mix two projects."""
    ws, raw = tmp_path / "workspace", tmp_path / "raw"
    (ws / "proxies").mkdir(parents=True)
    raw.mkdir()
    index = {"clips": {"abc1234567": CLIP}}

    index = proxy_maker.run({}, {}, raw, ws, index)

    assert index["clips"] == {}
    assert proxy_maker.load_clip_cache(ws)["abc1234567"] == CLIP


# ---- disk space: the only code path that deletes proxies or archived projects ----------

def test_cache_info_reports_sizes(ws):
    reset()
    info = TestClient(ui_server.app).get("/api/cache").json()
    assert info["proxies"] == {"files": 1, "bytes": 5}
    assert info["archive"]["files"] == 5  # index + plan + final render + reel + project.json


def test_clearing_proxies_keeps_tags_and_archive(ws):
    c = TestClient(ui_server.app)
    r = c.post("/api/cache/clear", json={"what": "proxies"})
    assert r.status_code == 200 and r.json()["freed_bytes"] == 5
    assert list((ws / "proxies").glob("*.mp4")) == []
    clip = json.loads((ws / "media_index.json").read_text(encoding="utf-8"))["clips"]["abc1234567"]
    assert clip["tags"] == ["#sunset"] and clip["transcript"] == "merhaba İstanbul"
    assert (ws / "outputs" / "final_4k.mp4").exists()


def test_clearing_archive_keeps_proxies(ws):
    reset()
    c = TestClient(ui_server.app)
    assert c.post("/api/cache/clear", json={"what": "archive"}).status_code == 200
    assert not (ws / "archive").exists()
    assert (ws / "proxies" / "abc1234567_360p30.mp4").exists()


def test_clear_rejects_unknown_target_and_running_job(ws, monkeypatch):
    c = TestClient(ui_server.app)
    assert c.post("/api/cache/clear", json={"what": "../outputs"}).status_code == 400
    monkeypatch.setattr(ui_server.RUN, "status", "running")
    assert c.post("/api/cache/clear", json={"what": "proxies"}).status_code == 409
    assert (ws / "proxies" / "abc1234567_360p30.mp4").exists()


def test_retry_ai_tags_the_clips_first(tmp_path, monkeypatch):
    """The first run may have had no API key: its clips are still untagged."""
    import json
    (tmp_path / "media_index.json").write_text(json.dumps({"clips": {"a": {"duration": 3}}}), encoding="utf-8")
    monkeypatch.setattr(ui_server, "MEDIA_INDEX", tmp_path / "media_index.json")
    monkeypatch.setattr(ui_server, "EDIT_PLAN", tmp_path / "edit_plan.json")
    monkeypatch.setattr(ui_server, "PYTHON", Path(sys.executable))
    started = []
    monkeypatch.setattr(ui_server, "_start_process", lambda cmd, *a: started.append(cmd))
    r = TestClient(ui_server.app).post("/api/retry-ai-edit", json={"mode": "peaceful_ride"})
    assert r.status_code == 200, r.text
    assert started[0][started[0].index("--only") + 1] == "media_tagger,ai_director,renderer"
    assert "--keep-ai-plan" in started[0]


def test_videos_in_hidden_folders_are_not_footage(tmp_path):
    """.Trashes on an external disk holds clips the user deleted."""
    import orchestrator
    from blocks import proxy_maker
    raw = tmp_path / ".terzi" / "raw"  # a hidden folder above the chosen one does not matter
    for rel in ("a.mp4", "gun1/b.mp4", "._a.mp4", ".Trashes/501/x.mp4"):
        (raw / rel).parent.mkdir(parents=True, exist_ok=True)
        (raw / rel).write_bytes(b"x")
    assert [p.name for p in proxy_maker.visible_paths(raw) if p.suffix] == ["a.mp4", "b.mp4"]
    assert [p.name for p, _ in orchestrator.scan_raw(raw)] == ["a.mp4", "b.mp4"]
