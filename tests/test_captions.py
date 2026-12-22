"""On-screen text of a scene: validated by the server, prices in the speech are offered, not added."""
import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import ui_server  # noqa: E402
from blocks import currency  # noqa: E402

client = TestClient(ui_server.app)


@pytest.fixture
def plan(tmp_path, monkeypatch):
    monkeypatch.setattr(ui_server, "RUN", ui_server.RunState())
    monkeypatch.setattr(ui_server, "WORKSPACE", tmp_path)
    for name, file in (("EDIT_PLAN", "edit_plan.json"), ("EDIT_PLAN_BAK", "edit_plan.bak.json"),
                       ("MEDIA_INDEX", "media_index.json")):
        monkeypatch.setattr(ui_server, name, tmp_path / file)
    segments = [{"start": 1, "end": 4, "text": "Burada motor kiralamak 250 baht."},
                {"start": 11, "end": 14, "text": "Sonra üç gün kaldık."}]
    (tmp_path / "media_index.json").write_text(json.dumps({"clips": {"a": {
        "path": "a.mp4", "duration": 60.0, "transcript_segments": segments}}}), encoding="utf-8")
    scenes = [{"scene_id": f"s{i}", "clip_id": "a", "start": i * 10.0, "end": i * 10.0 + 8, "role": "a_roll"}
              for i in range(2)]
    (tmp_path / "edit_plan.json").write_text(json.dumps(
        {"mode": "m", "chapters": [{"chapter_id": "c1", "scenes": scenes}]}), encoding="utf-8")
    return lambda: json.loads((tmp_path / "edit_plan.json").read_text(encoding="utf-8"))["chapters"][0]["scenes"]


def _edit(**body):
    return client.post("/api/scene-edit", json={"chapter_idx": 0, "scene_idx": 0, **body})


def test_caption_is_cleaned_saved_listed_and_removed(plan):
    assert _edit(caption={"text": "  Phuket'e\n varış  ", "style": "title"}).status_code == 200
    want = {"text": "Phuket'e varış", "style": "title"}
    assert plan()[0]["caption"] == want
    assert client.get("/api/edit-plan").json()["chapters"][0]["scenes"][0]["caption"] == want
    assert client.get("/api/scene-context/0/0").json()["caption"] == want
    _edit(clip_end=7)  # another edit leaves it alone
    assert plan()[0]["caption"] == want
    _edit(caption=None)
    assert "caption" not in plan()[0]


@pytest.mark.parametrize("bad", [{"text": "x" * 81, "style": "title"}, {"text": "x", "style": "huge"}, "x"])
def test_bad_caption_is_refused(plan, bad):
    assert _edit(caption=bad).status_code == 400


def test_a_split_scene_shows_its_text_once(plan):
    _edit(caption={"text": "Merhaba", "style": "title"})
    client.post("/api/scene-split", json={"chapter_idx": 0, "scene_idx": 0, "split_sec": 4})
    assert ["caption" in s for s in plan()] == [True, False, False]
    _edit(cut_range=[1, 2])
    assert ["caption" in s for s in plan()] == [True, False, False, False]


def test_a_misheard_sentence_is_corrected_everywhere(plan):
    fix = lambda **kw: client.post("/api/transcript", json={"clip_id": "a", "index": 1, "old": "Sonra üç gün kaldık.",
                                                            "text": " Sonra  Phuket'te kaldık, 300 baht. ", **kw})
    assert client.get("/api/scene-context/0/1").json()["said"] == [
        {"index": 1, "start": 11, "end": 14, "text": "Sonra üç gün kaldık."}]
    assert fix().json() == {"text": "Sonra Phuket'te kaldık, 300 baht."}
    clip = json.loads(ui_server.MEDIA_INDEX.read_text(encoding="utf-8"))["clips"]["a"]
    assert clip["transcript"] == "Burada motor kiralamak 250 baht. Sonra Phuket'te kaldık, 300 baht."
    scene = client.get("/api/edit-plan").json()["chapters"][0]["scenes"][1]
    assert scene["price"] == "300 baht" and "Phuket" in json.dumps(scene)
    assert fix().status_code == 409                         # another tab changed it meanwhile
    assert fix(old="Sonra Phuket'te kaldık, 300 baht.", text="").json() == {"text": ""}  # nobody said that
    assert client.get("/api/scene-context/0/1").json()["said"][0]["text"] == ""          # can be typed in again


@pytest.mark.parametrize("bad, code", [({"clip_id": "zz"}, 404), ({"index": 9}, 404), ({"index": "x"}, 400),
                                       ({"index": -1}, 404), ({"text": "x" * 501}, 400), ({"text": None}, 400)])
def test_bad_sentence_corrections_are_refused(plan, bad, code):
    body = {"clip_id": "a", "index": 1, "old": "Sonra üç gün kaldık.", "text": "x", **bad}
    assert client.post("/api/transcript", json=body).status_code == code


@pytest.mark.parametrize("text", ["3 milyon 500 bin dong verdik", "$5 bin ödedik",
                                  "iki milyon beş yüz bin dong", "bir milyon iki yüz bin dong"])
def test_a_price_read_only_in_part_is_not_offered(text):
    assert ui_server._price_said(text) == ""


def test_scenes_carry_all_they_say_for_the_search(plan):
    index = json.loads(ui_server.MEDIA_INDEX.read_text(encoding="utf-8"))
    index["clips"]["a"]["transcript_segments"][0]["text"] = "uzun " * 40 + "fil"
    ui_server.MEDIA_INDEX.write_text(json.dumps(index), encoding="utf-8")
    scene = client.get("/api/edit-plan").json()["chapters"][0]["scenes"][0]
    assert scene["said"].endswith("fil") and not scene["preview"].endswith("fil")


def test_a_spoken_price_is_offered(plan):
    scenes = client.get("/api/edit-plan").json()["chapters"][0]["scenes"]
    assert [s["price"] for s in scenes] == ["250 baht", ""]
    assert client.get("/api/scene-context/0/0").json()["price"] == "250 baht"


USD = {"USD": 1.0, "TRY": 42.0, "THB": 42 / 1.3, "EUR": 42 / 49, "GBP": 0.75, "VND": 26250.0}


@pytest.mark.parametrize("price, to, want", [
    ("250 baht", ["TRY"], "250 baht (325 TL)"), ("250 baht", ["TRY", "USD"], "250 baht (325 TL · 7,7 $)"),
    ("250 baht", ["EUR"], "250 baht (6,6 €)"), ("250 baht", [], "250 baht"), ("250 baht", ["THB"], "250 baht"),
    ("10 dolar", ["TRY", "USD"], "10 dolar (420 TL)"), ("2 avro", ["TRY"], "2 avro (98 TL)"), ("$20", ["TRY"], "$20 (840 TL)"),
    ("1.200 baht", ["TRY", "USD"], "1.200 baht (1.560 TL · 37 $)"), ("2 bin 500 baht", ["TRY"], "2 bin 500 baht (3.250 TL)"),
    ("1,5 avro", ["TRY"], "1,5 avro (74 TL)"), ("3 milyon dong", ["TRY"], "3 milyon dong (4.800 TL)"),
    ("250 lira", ["TRY", "USD"], "250 lira (6 $)"), ("2 baht", ["TRY", "USD"], "2 baht (2,6 TL · 0,06 $)"),
    ("50 rupi", ["TRY"], "50 rupi"), ("1.200.50 baht", ["TRY"], "1.200.50 baht"), ("", ["TRY"], "")])
def test_price_in_the_chosen_currencies(price, to, want):
    assert currency.convert(price, to, USD) == want


def test_offered_price_uses_the_ticked_currencies(plan, tmp_path, monkeypatch):
    monkeypatch.setattr(ui_server, "SETTINGS_FILE", tmp_path / "settings.json")
    monkeypatch.setattr(currency, "known", lambda ws: USD)
    for visuals, want in (({"price_currencies": ["TRY"]}, "250 baht (325 TL)"), ({"price_currencies": []}, "250 baht"),
                          ({"lira_rates": "baht 1,3 dolar 42"}, "250 baht (325 TL · 7,7 $)"), ({}, "250 baht")):
        (tmp_path / "settings.json").write_text(json.dumps({"visuals": visuals}), encoding="utf-8")
        assert client.get("/api/edit-plan").json()["chapters"][0]["scenes"][0]["price"] == want


def test_rates_are_kept_for_a_day_without_internet(tmp_path, monkeypatch):
    monkeypatch.setattr(ui_server, "WORKSPACE", tmp_path)

    def offline():
        raise OSError("offline")
    monkeypatch.setattr(currency, "_get", offline)
    r = client.post("/api/rates")
    assert r.status_code == 502 and " / " in r.json()["detail"]
    monkeypatch.setattr(currency, "_get", lambda: [{"date": "2026-12-22", "quote": k, "rate": v} for k, v in USD.items()])
    assert client.post("/api/rates").json() == {"date": "2026-12-22", "old": False}
    monkeypatch.setattr(currency, "_get", offline)
    assert client.post("/api/rates").json()["old"] is True
    assert currency.known(tmp_path)["TRY"] == 42


@pytest.mark.parametrize("said, price", [
    ("Gecesi 1.500 liraya geldi", "1.500 lira"), ("3 bin dolar verdik", "3 bin dolar"),
    ("sadece 12,5 euro", "12,5 euro"), ("$20 ödedik", "$20"), ("20₺ tuttu", "20₺"),
    ("günlük üç yüz baht", "300 baht"), ("Yüz elli liraya aldık", "150 lira"), ("bin iki yüz dolar", "1.200 dolar"),
    ("iki bin beş yüz on lira", "2.510 lira"), ("bir lira", "1 lira"), ("yüzü asıktı, lira yoktu", ""),
    ("3 gün 2 gece", ""), ("5 bahçe gezdik", ""), ("10 TL'ye aldık", "10 TL"),
    ("50 european people", ""), ("iki buçuk lira", "2,5 lira"), ("iki buçuk bin baht", "2.500 baht"),
    ("onbeş baht", "15 baht"), ("ikiyüz elli baht", "250 baht"), ("yüz euroya aldık", "100 euro"),
    ("2 bin 500 baht", "2 bin 500 baht"), ("iki bin 500 baht", ""),  # better none than a wrong one
    ("beş altı yüz baht", ""), ("altı yedi lira", ""), ("beş yüz altı yüz lira", "")])
def test_price_words(said, price):
    assert ui_server._price_said(said) == price


def test_scenes_carry_their_file_name_without_the_folder(plan, tmp_path):
    index = {"clips": {"a": {"path": "D:\\Tatil\\gün 1\\plaj.mp4", "duration": 60.0}}}
    (tmp_path / "media_index.json").write_text(json.dumps(index), encoding="utf-8")
    assert client.get("/api/edit-plan").json()["chapters"][0]["scenes"][0]["file"] == "plaj.mp4"
