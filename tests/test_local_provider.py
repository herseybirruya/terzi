"""The optional model on this computer: small groups of frames, and never Gemini behind the user's back."""
import json

import pytest
from fastapi.testclient import TestClient

import providers
import ui_server
from blocks import media_tagger, visual_notes as vn
from providers import local_provider as lp


@pytest.fixture
def ollama(monkeypatch):
    """A pretend Ollama: answers are taken from the list, an exception in it is raised."""
    asked, answers = [], []

    def http(path, body=None, timeout=5):
        if path == "/api/tags":
            return {"models": [{"name": lp.DEFAULT_MODEL}]}
        asked.append(body)
        a = answers.pop(0) if answers else {}
        if isinstance(a, Exception):
            raise a
        return {"message": {"content": a if isinstance(a, str) else json.dumps(a)}}

    monkeypatch.setattr(lp, "_http", http)
    monkeypatch.setattr(lp, "_grid", lambda jpgs: b"+".join(jpgs))
    return asked, answers


def _seen(*ns):
    return {"frames": [{"n": n, "seen": f"s{n}", "quality": 4} for n in ns]}


def test_four_frames_a_picture_and_the_numbers_go_on(ollama):
    asked, answers = ollama
    answers += [_seen(1, 2, 3, 4), '{"frames": [{"n": 1, "se', _seen(1, 2, 2, 7)]
    got = lp.LocalVision().ask_frames([b"x"] * 10, lambda n: f"{n} frames", vn.SCHEMA)
    assert [f["n"] for f in got["frames"]] == [1, 2, 3, 4, 9, 10]   # an unreadable answer costs only its own four
    assert "2 frames: 1 left" in asked[2]["messages"][0]["content"]
    answers += ["", ""]
    with pytest.raises(lp.LocalAIError):
        lp.LocalVision().ask_frames([b"x"] * 8, str, vn.SCHEMA)


def test_a_stopped_ollama_is_not_asked_again_and_again(ollama):
    asked, answers = ollama
    answers += [ConnectionRefusedError()]
    with pytest.raises(lp.LocalAIError):
        lp.LocalVision().ask_frames([b"x"] * 40, str, vn.SCHEMA)
    assert len(asked) == 1


def test_tags_of_a_long_clip_are_joined(ollama):
    _, answers = ollama
    one = {"tags": ["#Beach", "dog"], "summary": "A dog.", "flags": ["blurry"], "child_visible": False, "plate_visible": True}
    two = {"tags": ["beach", "night market"], "summary": "A market.", "flags": ["shaky"], "child_visible": False, "plate_visible": False}
    answers += [one, two, {"summary": "A dog, then a market."}]
    got = lp.LocalVision().analyze_frames([(i, b"x") for i in range(8)], max_tags=2)
    assert got["tags"][0] == "beach" and len(got["tags"]) == 3 and got["tags"][-1] == "plate_visible"
    assert got["visual_summary"] == "A dog, then a market." and got["flags"] == []


def _index(tmp_path):
    (tmp_path / "p.mp4").write_bytes(b"x")
    return {"clips": {"a": {"duration": 40, "proxy_path": str(tmp_path / "p.mp4"), "sig": "s"}}}


def test_without_the_local_model_nothing_goes_to_gemini(monkeypatch, tmp_path, capsys):
    def missing(*a, **k):
        raise lp.LocalAIError("Ollama is not installed")

    monkeypatch.setattr(lp, "_models", missing)
    monkeypatch.setattr(providers, "get_provider", lambda *a, **k: pytest.fail("Gemini was asked"))
    settings, index = {"ai": {"vision": "local"}}, _index(tmp_path)
    media_tagger.run(settings, {}, "", tmp_path, index)
    assert "tags" not in index["clips"]["a"]
    assert vn.look(lambda: providers.get_vision_provider(settings, "gemini"), index, ["a"], tmp_path) == {}
    out = capsys.readouterr().out
    assert "[media_tagger] NOTICE: the AI on this computer could not start, 1 video(s)" in out
    assert "[ai_director] NOTICE: 1 video(s) could not be looked at closely" in out
    assert providers.get_vision_provider({}, "gemini") == "gemini"


def test_tagger_and_notes_use_the_local_model(ollama, monkeypatch, tmp_path):
    asked, answers = ollama
    monkeypatch.setattr(media_tagger, "_frames", lambda p, d, every, limit: [(i, b"x") for i in range(min(limit, int(d / every)))])
    answers += [{"tags": ["sea"], "summary": "The sea.", "flags": []}, _seen(1, 2, 3, 4)]
    settings, index = {"ai": {"vision": "local"}}, _index(tmp_path)
    media_tagger.run(settings, {}, "", tmp_path, index)
    assert index["clips"]["a"]["tags"] == ["sea"] and index["clips"]["a"]["visual_summary"] == "The sea."
    eyes = lambda: providers.get_vision_provider(settings)
    assert len(vn.look(eyes, index, ["a"], tmp_path, "Turkish")["a"]) == 4
    assert "in English" in asked[-1]["messages"][0]["content"]
    vn.look(lambda: pytest.fail("notes are kept"), index, ["a"], tmp_path)


@pytest.mark.parametrize("models,state", [([lp.DEFAULT_MODEL], "ready"), (["other"], "no_model"), (None, "no_ollama")])
def test_the_page_can_ask_whether_it_is_ready(monkeypatch, tmp_path, models, state):
    def found():
        if models is None:
            raise lp.LocalAIError("x")
        return models

    monkeypatch.setattr(lp, "_models", found)
    monkeypatch.setattr(ui_server, "SETTINGS_FILE", tmp_path / "settings.json")
    got = TestClient(ui_server.app).get("/api/local-ai-status").json()
    assert got == {"state": state, "model": lp.DEFAULT_MODEL}
