"""UI strings (ui/index.html): every key exists in both languages, raw values never reach the page."""
import ast
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

HTML = (Path(__file__).resolve().parent.parent / "ui" / "index.html").read_text(encoding="utf-8")
TABLE = HTML[HTML.index("const L = {"):HTML.index("let LANG =")]
node = pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")


def run_js(code):
    out = subprocess.run(["node", "-"], input=code, capture_output=True, encoding="utf-8", timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def func(name):
    """Source of a top-level `function name(...) {...}` or `const name = ...` of the page."""
    m = re.search(rf"^(?:function {name}\(.*?^}}|const {name} = .*?;)$", HTML, re.S | re.M)
    assert m, f"{name} not found in ui/index.html"
    return m.group(0)


def test_every_used_key_is_defined():
    defined = set(re.findall(r"(?:^|[,{\s])(\w+): \[", TABLE))
    used = set(re.findall(r"""\bt\("(\w+)"\s*[,)]""", HTML))
    used |= set(re.findall(r'data-i(?:-title|-aria|-ph|html)?="(\w+)"', HTML))
    assert used - defined == set()


@node
def test_every_text_has_two_languages():
    bad = run_js(TABLE + "\nconsole.log(JSON.stringify(Object.keys(L).filter(k => "
                 "!(Array.isArray(L[k]) && L[k].length === 2 && L[k].every(x => typeof x === 'string' && x)))))")
    assert bad == []


@node
@pytest.mark.parametrize("raw,key", [
    ("GEMINI_API_KEY missing (add it to .env)", "aw_r_nokey"),
    ("AI edit plan failed: m: 400 INVALID_ARGUMENT. API key not valid.", "aw_r_badkey"),
    ("AI edit plan failed: m: 403 PERMISSION_DENIED", "aw_r_badkey"),
    ("Gemini quota/rate limit reached on all 1 API key(s) for m (429 RESOURCE_EXHAUSTED).", "aw_r_quota"),
    ("AI edit plan failed: m: 503 UNAVAILABLE", "aw_r_busy"),
    ("AI edit plan failed: m: [Errno 11001] getaddrinfo failed", "aw_r_net"),
    ("AI edit plan failed: m: JSON cut off at max_output_tokens (9,000 chars)", "aw_r_answer"),
    ("something nobody has seen before", "aw_r_other"),
])
def test_fallback_reason_is_explained(raw, key):
    assert run_js(func("awReasonKey") + f"\nconsole.log(JSON.stringify(awReasonKey({json.dumps(raw)})))") == key


NOTES = [
    "only 1 chapter(s): YouTube needs >= 3 timestamps to show chapters",
    "AI metadata unavailable (GEMINI_API_KEY missing (add it to .env)). Add GEMINI_API_KEY in Settings and re-run. "
    "Titles and thumbnail texts left empty; chapters, description skeleton, deterministic tags and thumbnails are ready.",
    "final_draft.mp4 is 120.0s but edit_plan.json adds up to 124.5s - re-render so timestamps match exactly",
    "edit_plan.json is newer than final_draft.mp4 - re-render before publishing",
    "edit_plan.json is newer than final_draft.mp4 - re-render it so reel timestamps and subtitles match the current edit",
    "only 3 usable thumbnail frame(s) found",
    "only 9 tag(s) available (target 15-20)",
    "privacy: a child's face or a readable plate may be visible at 00:00, 1:00:35 and 4 more; blur it before publishing",
    "reel is 74s; Reels/Shorts perform best under 60s",
    "no transcript speech in this range - rendered without subtitles",
    "playbook-banned phrase(s) slipped through, edit before publishing: title: 'x'",
    "AI design unavailable (quota exhausted (429)). Try again later. Used local styling instead.",
]


@node
def test_notes_are_turkish_on_the_turkish_page_and_unknown_ones_survive():
    js = (TABLE + "\nlet LANG = 'tr';\n" + func("t") + "\n" + func("awReasonKey") + "\n" + func("NOTE_TR") + "\n"
          + func("sayNote") + f"\nconst N = {json.dumps(NOTES)};\n"
          "const out = {tr: N.map(sayNote), joined: sayNote(N[7] + ' · ' + N[8]), odd: sayNote('brand new note')};\n"
          "LANG = 'en'; out.en = N.map(sayNote); console.log(JSON.stringify(out))")
    out = run_js(js)
    for raw, tr in zip(NOTES, out["tr"]):
        assert tr != raw and not re.search(r"\b(the|render before|needs|only|found)\b", tr), tr
    assert "74" in out["joined"] and " · " in out["joined"] and "speech" not in out["joined"]
    assert out["odd"] == "brand new note"
    for raw, en in zip(NOTES, out["en"]):  # only the AI notes are reworded: their raw text is for programmers
        assert en == raw if not raw.startswith("AI ") else "unavailable (" not in en and ".env" not in en, en


def _server_messages():
    """Text of every HTTPException in ui_server.py, "9" in place of what is filled in."""
    tree = ast.parse((Path(__file__).resolve().parent.parent / "ui_server.py").read_text(encoding="utf-8"))
    for n in ast.walk(tree):
        if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "HTTPException" and len(n.args) > 1:
            parts = getattr(n.args[1], "values", [n.args[1]])
            yield "".join(getattr(p, "value", "") if isinstance(p, ast.Constant) else "9" for p in parts)


@node
def test_server_errors_are_shown_in_one_language():
    msgs = [m for m in _server_messages() if m]  # ("9": made elsewhere)
    js = func("oneLang") + f"\nlet LANG = 'tr';\nconst M = {json.dumps(msgs)}, tr = M.map(oneLang);\n" \
        "LANG = 'en'; console.log(JSON.stringify([tr, M.map(oneLang)]))"
    tr, en = run_js(js)
    # only a wrong request of a program, never a click in the UI, is answered in one language
    ours = re.compile(r"^9|_|must be|required|[Mm]issing|Unknown|Invalid|not found$|Only voice")
    assert [m for m, a, b in zip(msgs, tr, en) if a == b and not ours.search(m)] == []
    assert [b for a, b in zip(tr, en) if a != b and re.search("[çğıöşüÇĞİÖŞÜ]", b)] == []


@node
def test_what_the_run_says_is_turkish_on_the_turkish_page():
    said = ["the cut is 164 min, you chose 45-70 min. To shorten it, remove scenes or choose a shorter length",
            "the cut is 17 min, you chose 45-70 min. About 18 min of usable speech was found in the footage",
            "the cut is 17 min, you chose 45-70 min. There was not enough usable footage",
            "The AI did not answer, the edit you have is kept: AI edit plan failed: m: 503 UNAVAILABLE",
            "2 video(s) could not be looked at closely, the story knows them only by one sentence; the next draft tries again",
            "the AI on this computer could not start, 3 video(s) have no tags; the next draft tries again"]
    js = (TABLE + "\nlet LANG = 'tr';\n" + func("t") + "\n" + func("awReasonKey") + "\n" + func("RUN_TR") + "\n"
          + func("sayRun") + f"\nconsole.log(JSON.stringify({json.dumps(said)}.map(sayRun)))")
    for tr in run_js(js):
        assert not re.search(r"\b(the|The|min|edit)\b", tr), tr
