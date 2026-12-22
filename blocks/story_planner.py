"""Story first, pictures second. Used by ai_director for talking videos.

1. notes   every talk is read on its own: which sentences belong together, what they are about, and
           which are a greeting, a goodbye or camera talk. Cached in workspace/story_notes.json.
2. story   from the notes only: episodes with a beginning, topics in a sensible order and an end.
3. check   the finished text of each episode is read once more; bad starts, jumps and leftovers go.
4. shots   pictures over speech only where they fit the sentence. The face is the default.

The AI never writes a time: sentences and sections are numbered and the code turns numbers into
cuts, so a cut always lies between two sentences. Nothing is ever added to reach a length.
"""
import hashlib
import json
import os
import re
from pathlib import Path

from blocks import visual_notes

NOTES_FILE = "story_notes.json"
NOTES_VERSION = 4
KINDS = ("greeting", "talk", "activity", "banter", "farewell", "behind_camera", "unclear")
NEVER_USED = ("behind_camera", "unclear")
BATCH_SENTENCES = 260      # one notes request; longer talks are split
MAX_SAME_SHOT = 3          # cutaways one clip may give to one episode
MAX_CLIP_MOMENTS = 6       # the same for a clip whose moments are known, each shown once
SCENIC_S = 5.0             # length of a scenery break between two topics
JOIN_GAP_S = 1.5           # consecutive sections closer than this become one scene
SECOND_LOOK_SHARE = 0.8    # a story under this share of the wished length is looked at once more
MAX_CUT_SHARE = 0.25       # the last check may remove at most this share of an episode
DATE_RE = re.compile(r"(20\d{2})[-_]?(\d{2})[-_]?(\d{2})[-_ T]?(\d{2})[-_.]?(\d{2})[-_.]?(\d{2})")

_int, _str = {"type": "integer"}, {"type": "string"}


def _obj(**props):
    return {"type": "object", "properties": props, "required": list(props)}


def _arr(items):
    return {"type": "array", "items": items}


NOTES_SCHEMA = _obj(clips=_arr(_obj(
    id=_str, concept=_str,
    sections=_arr(_obj(**{"from": _int, "to": _int}, kind={"type": "string", "enum": list(KINDS)},
                       topic=_str, quality=_int)))))
STORY_SCHEMA = _obj(episodes=_arr(_obj(
    title=_str, premise=_str, ending=_str,
    parts=_arr(_obj(section=_str, why=_str, scenic_clip_before=_str)))))
CHECK_SCHEMA = _obj(drop=_arr(_obj(**{"from": _int, "to": _int}, why=_str)), opening_ok={"type": "boolean"},
                    ending_ok={"type": "boolean"}, summary=_str)
SHOTS_SCHEMA = _obj(shots=_arr(_obj(line=_int, clip=_str, why=_str)))

NOTES_PROMPT = """You are the assistant editor of a travel vlog. Read the transcripts below and write editing notes.
Each clip has numbered sentences: number|seconds|text. Speech recognition made the text, so some words are wrong: judge
by the context.

Split every clip into consecutive sections. A section is one complete thought or topic that a viewer understands from
its first sentence to its last; put the question and its answer, or the setup and its punchline, in the same section.
Usual size: 4 to 25 sentences. Never start a section in the middle of a thought.
kind:
- greeting: they greet the viewer or say where they are to open a video ("Selamlar", "Merhaba", "Hello, we are in ...").
  It is always its own section, even if it is one or two sentences, and whatever stands before it is behind_camera
- talk: they tell the viewer something (experience, prices, advice, opinion)
- activity: something is happening or being shown (walking somewhere, eating, riding, a room tour)
- banter: jokes or playful talk between them that is fun to watch
- farewell: they close the video (thanks, goodbye, "that's all for today"), with the last tips that belong to it. It ends
  there: what follows about the recording, its sound or music, or copyright is a new behind_camera section
- behind_camera: not meant for the viewer: setting up the camera or sound, "are we recording", what to edit later,
  private talk before the greeting or after the farewell
- unclear: noise, song lyrics, strangers, or text that makes no sense
topic: what is said, max 12 words, in {language}. quality: 1 weak (empty or unclear), 2 fine, 3 a highlight. What a traveller can use (prices, events, parties,
how long to stay, how to get around, warnings) is never 1.
folder= is the name the creator gave to the folder: it usually says where or what they filmed. Talking about another
place does not move them there: name such a section as a memory of that place. name= is what they called this one file:
if it names a place, an activity or a person, trust it more than the picture.
concept: what this clip is as a whole, max 15 words, in {language} (example: "a walk to the shop, told on the way").
Every sentence belongs to exactly one section. Use the given numbers and ids.

CLIPS:
{clips}"""

STORY_PROMPT = """You are the story editor of a travel vlog. Below are notes on everything that was filmed, in filming order.
Build the story FIRST, from what is said; pictures come later.
CHANNEL: {channel}
{footage}

Make {episodes} Each episode is a separate video that a stranger can follow.
- place: the folder name in [] usually says where a clip was filmed, whatever they talk about in it. A title or premise
  names the place where the clips were filmed. named "..." is what the creator called one file: the best hint of what
  it shows. A meal eaten in one place is never told as part of another place.
- subject: decide what the episode is about (one place, one day or one theme) and say it in premise. Talk about an
  earlier trip or another place never opens the episode; it comes later as a comparison, or stays out.
- beginning: open with a greeting section followed by the next sections of the same clip, or with a section that tells
  where they are and what this is about. Never open in the middle of a topic.
- middle: group sections by topic. Sections about the same topic stand next to each other. Keep the order inside one
  clip unless there is a strong reason. The order of filming is the default order of topics.
- end: a farewell section or a real conclusion, as the very last part. A farewell never stands anywhere else, a
  greeting only at the start.
- do not jump back and forth between clips. Go to another place or day only at a topic change.
- length: {length} This is a wish, not a duty. Keep everything that is interesting or useful and belongs to the story;
  leave out weak, repeated and off-topic sections. Inside the main talk of an episode keep the sections that tell
  something about its subject: prices, events, parties, advice. A shorter good episode beats a longer one with filler.
- use every section at most once.
scenic_clip_before: id from PICTURES (a clip, or better one moment of it: clip@second) for a short scenery break before this part, only when place or topic really
changes; otherwise "". About one break per two or three minutes, each time another clip.
title, premise, ending (how it closes) and why: short, in {language}."""

AGAIN_NOTE = """

You already made a first version. It uses {used} of the {all} minutes above:
{before}
These sections were left out:
{left}
Look at them once more. Keep the good parts of the first version. Where a left-out section belongs to an episode, put it
in. Where left-out sections carry a story of their own (a meal, a day on the road, a trip, a market), make another
episode of them if more than one episode is allowed. Leave out what is still weak. Answer with ALL episodes, complete."""

CHECK_PROMPT = """You are the last person to check a vlog episode before it is shown. This is everything that is said in it, in
order: number|text. A line with === marks a cut to another place in the footage.
TITLE: {title}
Find lines that hurt the story and list them in drop (from, to = line numbers, both included):
- an opening that starts in the middle of a thought
- greetings after the opening; goodbyes or closing words before the end, with the sentences that belong to them
- talk that is not meant for the viewer (camera, recording, editing), and noise: repeated words that mean nothing there
- a piece right after a cut that nobody can understand without what was cut away
- sentences after the natural ending; the last line must sound like an end, not like the start of another subject
Keep jokes, laughs and small stumbles: they are the charm of this channel. If it is fine, drop nothing.
opening_ok / ending_ok: would the opening and the ending feel natural after your drops? summary: one sentence in {language}.

{script}"""

SHOTS_PROMPT = """Choose pictures to show over parts of a spoken vlog episode. The speakers' faces are the default and are good to watch.
EPISODE (number|text):
{script}

PICTURES (id|seconds|what is seen):
{pictures}

Add a picture only when
- it shows what that sentence talks about (the same place, object, food or event), or
- the talk is a longer general part about the trip or the island and a scenery shot from that place gives air. When the
  same faces talk for a long time (a sit-down chat), give air this way about every 30 seconds.
Never show something that contradicts the words (a night market while they talk about breakfast). Never cover a joke, a
reaction, the first lines or the last lines, or a line where they show something on camera. Leave at least 4 lines between two
pictures. Look for a fitting picture about every 20 to 30 seconds; where nothing fits, leave the faces: no picture is better
than a wrong one. named "..." is what the creator called the file: when they talk about that place or thing, show it. Take a clip
that was not shown yet before you repeat one, and use one clip at most {same} times. An id with @ is one moment of a clip
(clip@second): take the moment that shows what they say rather than the whole clip, each one once. why: max 6 words."""


def filmed(clip):
    """Sort key and label of when a clip was filmed: the date in its file name, else ''."""
    m = DATE_RE.search(Path(clip.get("path") or "").name)
    return "{}-{}-{} {}:{}".format(*m.groups()[:5]) if m else ""


CAMERA_WORD_RE = re.compile(r"(?:DJI|IMG|VID|MVI|MOV|PXL|DSC[A-Z]*|GOPR|G[XHLP]|CLIP|SAM|C|D|S)?[\d()]*", re.I)
CAMERA_NUMBER_RE = re.compile(r"[a-z]{0,4}\d{3,}[a-z]?", re.I)


def given_name(clip):
    """The words the creator put into the file name ("DJI_20260929123427_zenbeach.MP4" -> "zenbeach"), else ""."""
    words = re.split(r"[_\s]+", Path(clip.get("path") or "").stem)
    return " ".join(w for w in words if not CAMERA_WORD_RE.fullmatch(w) and not CAMERA_NUMBER_RE.fullmatch(w)
                    and re.search(r"[^\W\d_]{2}", w))[:60]


def _picture_lines(index, pictures, seen, label=lambda cid: ""):
    """"id|seconds|what is seen" of every picture: clips, and moments of clips (seen: visual_notes.moments)."""
    out = []
    for pid in pictures:
        cid, at = visual_notes.split_id(pid)
        clip = index["clips"][cid]
        out.append(f"{pid}|{clip['duration']:.0f}|{label(cid)}{_seen(clip)}" if at is None else
                   f"{pid}||{seen.get(pid, '')}")
    return "\n".join(out)


def _seen(clip):
    """What a picture shows, for the AI: the creator's own name for it first."""
    name, seen = given_name(clip), clip.get("visual_summary") or ""
    return f'named "{name}": {seen}' if name else seen


def folders(index):
    """{clip id: folder name} as far as the folders tell the clips apart or name the whole shoot."""
    parents = {cid: Path(c.get("path") or "").parent for cid, c in index["clips"].items()}
    try:
        root = Path(os.path.commonpath([str(p) for p in parents.values()]))
    except ValueError:   # two drives, or no paths
        return {cid: p.name for cid, p in parents.items()}
    return {cid: "/".join([root.name, *p.relative_to(root).parts]).strip("/") for cid, p in parents.items()}


def filming_order(index):
    """Clip ids by the date in the file name. A clip without one keeps its place after the files
    that stand before it in path order."""
    out, last = [], ""
    for cid in sorted(index["clips"], key=lambda c: Path(index["clips"][c].get("path") or "")):
        own = DATE_RE.search(Path(index["clips"][cid].get("path") or "").name)
        key = "".join(own.groups()) if own else last
        last = key
        out.append((key, len(out), cid))
    return [cid for _, _, cid in sorted(out)]


# ---------------------------------------------------------------- 1. notes ------------------
def _signature(segs):
    text = json.dumps([NOTES_VERSION, [[g["start"], g["end"], g["text"]] for g in segs]], ensure_ascii=False)
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:16]


def _batches(speech, order):
    """[[(clip id, first sentence, last sentence + 1)]]: small clips share a request."""
    out, size = [[]], 0
    for cid in order:
        n, parts = len(speech[cid]), max(1, -(-len(speech[cid]) // BATCH_SENTENCES))
        for k in range(parts):
            a, b = n * k // parts, n * (k + 1) // parts
            if out[-1] and size + b - a > BATCH_SENTENCES:
                out.append([])
                size = 0
            out[-1].append((cid, a, b))
            size += b - a
    return [b for b in out if b]


def _sections(raw, a, b):
    """The AI's sections as clean, non-overlapping [from, to] ranges inside [a, b)."""
    out, at = [], a
    for s in sorted((s for s in raw if isinstance(s, dict)), key=lambda s: _num(s.get("from"), b)):
        lo, hi = max(at, _num(s.get("from"), b)), min(b - 1, _num(s.get("to"), -1))
        if lo > hi:
            continue
        kind = s.get("kind") if s.get("kind") in KINDS else "talk"
        out.append({"from": lo, "to": hi, "kind": kind, "topic": str(s.get("topic") or "")[:140],
                    "quality": min(3, max(1, _num(s.get("quality"), 2)))})
        at = hi + 1
    return out


def _num(v, default):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def make_notes(index, speech, ask, workspace, language):
    """{clip id: {"concept", "sections"}}; clips that were read before cost nothing."""
    path = Path(workspace) / NOTES_FILE
    try:
        cache = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cache = {}
    cache = cache if isinstance(cache, dict) else {}
    key = {cid: _signature(segs) for cid, segs in speech.items()}
    todo = [cid for cid in filming_order(index) if cid in speech and key[cid] not in cache]
    batches, folder = _batches(speech, todo), folders(index)
    fresh = {}
    for n, batch in enumerate(batches, 1):
        print(f"[story] ({n}/{len(batches)}) reading {len(batch)} talk(s)")
        text = "\n".join(
            f"## id={cid} filmed={filmed(index['clips'][cid]) or '?'} folder={folder[cid] or '?'} name={given_name(index['clips'][cid]) or '-'} seen: "
            f"{index['clips'][cid].get('visual_summary') or '?'}\n" + "\n".join(
                f"{i}|{speech[cid][i]['start']:.0f}|{speech[cid][i]['text'].strip()}" for i in range(a, b))
            for cid, a, b in batch)
        data = ask(NOTES_PROMPT.format(language=language, clips=text), NOTES_SCHEMA, "notes")
        said = {}
        for c in data.get("clips") or []:
            if isinstance(c, dict):
                said.setdefault(str(c.get("id", "")).replace("id=", "").strip(), c)
        for cid, a, b in batch:
            c = said.get(cid) or {}
            note = fresh.setdefault(cid, {"concept": str(c.get("concept") or "")[:200], "sections": []})
            got = _sections(c.get("sections") or [], a, b)
            if not got:
                raise RuntimeError(f"no usable notes for clip {cid}")
            note["sections"] += got
        for cid in {cid for cid, _, _ in batch}:
            if fresh[cid]["sections"][-1]["to"] >= 0 and not any(cid == c for later in batches[n:] for c, _, _ in later):
                cache[key[cid]] = fresh[cid]
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(cache, indent=1, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    return {cid: cache[key[cid]] for cid in speech}


# ---------------------------------------------------------------- 2. story ------------------
def _mmss(sec):
    return f"{int(sec // 60)}:{int(sec % 60):02d}"


def _footage(index, speech, notes, sections, pictures, seen):
    lines, folder = ["SECTIONS (id|length|kind|quality|topic):"], folders(index)
    for cid in filming_order(index):
        if cid not in notes:
            continue
        mine = [(sid, s) for sid, s in sections.items() if s["clip_id"] == cid]
        if not mine:
            continue
        n = notes[cid]
        lines.append(f"# clip {cid} filmed {filmed(index['clips'][cid]) or '?'} [{folder[cid]}]: {n['concept']}")
        lines += [f"{sid}|{_mmss(s['seconds'])}|{s['kind']}|{s['quality']}|{s['topic']}" for sid, s in mine]
    lines.append("PICTURES (id|seconds|what is seen; clip@second is one moment of that clip, also of a talk while nobody speaks):")
    lines.append(_picture_lines(index, pictures, seen, lambda cid: f"{filmed(index['clips'][cid])} [{folder[cid]}] "))
    return "\n".join(lines)


def _number_sections(index, speech, notes):
    out = {}
    for n, cid in enumerate((c for c in filming_order(index) if c in notes), 1):
        for k, s in enumerate(notes[cid]["sections"], 1):
            if s["kind"] in NEVER_USED:
                continue
            segs = speech[cid][s["from"]:s["to"] + 1]
            if segs:
                out[f"{n}.{k}"] = {**s, "clip_id": cid, "seconds": sum(g["end"] - g["start"] for g in segs)}
    return out


def _tidy(parts, sections):
    """Rules the story must keep even if the AI forgets them: greeting first, farewell last. A greeting
    takes the talk it opens along: "Hello, we are in X" must not stand before another place."""
    kind, clip = (lambda p: sections[p["section"]]["kind"]), (lambda p: sections[p["section"]]["clip_id"])
    byes = [p for p in parts if kind(p) == "farewell"]
    body = [p for p in parts if kind(p) != "farewell"]
    i = next((i for i, p in enumerate(body) if kind(p) == "greeting"), None)
    if i is not None:
        j = i + 1
        while j < len(body) and clip(body[j]) == clip(body[i]) and kind(body[j]) != "greeting":
            j += 1
        body = body[i:j] + [p for p in body[:i] + body[j:] if kind(p) != "greeting"]
    return body + byes[-1:]


def _in_filming_order(parts, sections):
    """Sections of one clip keep their order (nobody finishes a soup before opening it). The places the
    story gave to that clip stay where they are."""
    out = list(parts)
    for cid in {sections[p["section"]]["clip_id"] for p in parts}:
        at = [i for i, p in enumerate(parts) if sections[p["section"]]["clip_id"] == cid]
        for i, p in zip(at, sorted((parts[i] for i in at), key=lambda p: sections[p["section"]]["from"])):
            out[i] = {**p, "scenic": parts[i]["scenic"]}
    return out


def _add_goodbye(parts, sections):
    """An episode that opens with a talk's greeting also closes with that talk's goodbye."""
    if not parts or any(sections[p["section"]]["kind"] == "farewell" for p in parts):
        return parts
    first = sections[parts[0]["section"]]
    bye = [sid for sid, s in sections.items() if s["kind"] == "farewell" and s["clip_id"] == first["clip_id"]]
    if first["kind"] != "greeting" or not bye:
        return parts
    return parts + [{"section": bye[-1], "why": "goodbye of the same talk", "scenic": ""}]


def _minutes(episodes, sections):
    return sum(sections[p["section"]]["seconds"] for ep in episodes for p in ep["parts"]) / 60


def make_story(index, speech, notes, pictures, ask, length_text, episodes_text, channel, language, min_minutes=0,
               seen=None):
    """[{"title", "premise", "parts": [{"section", "scenic"}]}], every section at most once."""
    sections = _number_sections(index, speech, notes)
    if not sections:
        raise RuntimeError("no section worth telling was found in the talks")
    prompt = STORY_PROMPT.format(channel=channel or "-", language=language, length=length_text,
                                 episodes=episodes_text,
                                 footage=_footage(index, speech, notes, sections, pictures, seen or {}))
    out = _episodes(ask(prompt, STORY_SCHEMA, "story"), sections, pictures)
    total, got = sum(s["seconds"] for s in sections.values()) / 60, _minutes(out, sections)
    if got < min(min_minutes, total) * SECOND_LOOK_SHARE:   # a small model likes to stop at the first good talk
        print(f"[story] the first version uses {got:.0f} of {total:.0f} min, looking at the rest once more")
        taken = {p["section"] for ep in out for p in ep["parts"]}
        note = AGAIN_NOTE.format(
            used=f"{got:.0f}", all=f"{total:.0f}",
            before="\n".join(f"{ep['title']}: {', '.join(p['section'] for p in ep['parts'])}" for ep in out) or "-",
            left="\n".join(f"{sid}|{_mmss(s['seconds'])}|{s['kind']}|{s['quality']}|{s['topic']}"
                           for sid, s in sections.items() if sid not in taken))
        try:
            again = _episodes(ask(prompt + note, STORY_SCHEMA, "story"), sections, pictures)
            out = max(out, again, key=lambda eps: _minutes(eps, sections))
        except Exception as e:   # the first version is still a story
            print(f"[story] NOTICE: the second look failed ({type(e).__name__}), the first version is used")
    if not out:
        raise RuntimeError("the story has no usable section")
    return out, sections


def _episodes(data, sections, pictures):
    used, out = set(), []
    for ep in data.get("episodes") or []:
        parts = []
        for p in (ep.get("parts") or [] if isinstance(ep, dict) else []):
            sid = str(p.get("section") or "").strip() if isinstance(p, dict) else ""
            if sid in sections and sid not in used:
                used.add(sid)
                scenic = str(p.get("scenic_clip_before") or "").strip()
                parts.append({"section": sid, "why": str(p.get("why") or "")[:120],
                              "scenic": scenic if scenic in pictures else ""})
        parts = _add_goodbye(_tidy(_in_filming_order(parts, sections), sections), sections)
        if parts:
            out.append({"title": str(ep.get("title") or f"Part {len(out) + 1}")[:100],
                        "premise": str(ep.get("premise") or "")[:300], "parts": parts})
            used.update(p["section"] for p in parts)
    return out


# ---------------------------------------------------------------- 3. check, 4. shots --------
def _lines(ep, sections, speech):
    """Every sentence of the episode: [{"clip_id", "i", "part"}]."""
    return [{"clip_id": sections[p["section"]]["clip_id"], "i": i, "part": k}
            for k, p in enumerate(ep["parts"])
            for i in range(sections[p["section"]]["from"], sections[p["section"]]["to"] + 1)]


def _script(lines, speech):
    out, prev = [], None
    for n, ln in enumerate(lines, 1):
        if prev and (ln["clip_id"] != prev["clip_id"] or ln["i"] != prev["i"] + 1):
            out.append("===")
        out.append(f"{n}|{speech[ln['clip_id']][ln['i']]['text'].strip()}")
        prev = ln
    return "\n".join(out)


def check_story(ep, lines, speech, ask, language, sections):
    """Drop what the last reader found, at most MAX_CUT_SHARE of the episode; a greeting or a goodbye
    may get shorter but never disappears. Returns (lines, report)."""
    data = ask(CHECK_PROMPT.format(title=ep["title"], language=language, script=_script(lines, speech)),
               CHECK_SCHEMA, "check")
    drop = set()
    for d in data.get("drop") or []:
        a, b = _num(d.get("from"), 0), _num(d.get("to"), -1)
        rng = set(range(max(1, a), min(len(lines), b) + 1))
        for k, p in enumerate(ep["parts"]):
            mine = {n for n, ln in enumerate(lines, 1) if ln["part"] == k}
            if sections[p["section"]]["kind"] == "greeting":
                rng -= set(sorted(mine)[:2])   # "Hello. We are in X." is the opening
            elif sections[p["section"]]["kind"] == "farewell" and mine <= drop | rng:
                rng -= mine
        if len(drop | rng) <= max(3, MAX_CUT_SHARE * len(lines)):
            drop |= rng
    kept = [ln for n, ln in enumerate(lines, 1) if n not in drop]
    report = {"dropped": len(drop), "opening_ok": bool(data.get("opening_ok")),
              "ending_ok": bool(data.get("ending_ok")), "summary": str(data.get("summary") or "")[:300]}
    return (kept or lines), report


def choose_shots(lines, index, speech, pictures, ask, seen=None):
    """{line number: picture id} of pictures that fit a sentence."""
    if not pictures or len(lines) < 8:
        return {}
    pics = _picture_lines(index, pictures, seen or {})
    data = ask(SHOTS_PROMPT.format(script=_script(lines, speech), pictures=pics, same=MAX_SAME_SHOT),
               SHOTS_SCHEMA, "shots")
    out, last, count = {}, -9, {}
    for s in sorted((s for s in data.get("shots") or [] if isinstance(s, dict)), key=lambda s: _num(s.get("line"), 0)):
        n, pid = _num(s.get("line"), 0), str(s.get("clip") or "").strip()
        cid, at = visual_notes.split_id(pid)
        if pid not in pictures or not 3 <= n <= len(lines) - 3 or n - last < 4 \
                or count.get(cid, 0) >= (MAX_SAME_SHOT if at is None else MAX_CLIP_MOMENTS) \
                or (at is not None and pid in out.values()):
            continue
        out[n], last = pid, n
        count[cid] = count.get(cid, 0) + 1
    return out


def _scenes(ep, lines, shots, sections, index, speech, whole=(), placed=None):
    """Scenes in ai_director's raw plan format. `shots` of a scene: [[second in the clip, clip id]].
    whole: "useall" clips; one chosen as a scenery break plays whole, once (placed collects them)."""
    placed = set() if placed is None else placed
    scenes, prev, seen = [], None, {}
    for n, ln in enumerate(lines, 1):
        g, cid = speech[ln["clip_id"]][ln["i"]], ln["clip_id"]
        part = ep["parts"][ln["part"]]
        new_part = prev is None or prev["part"] != ln["part"]
        if new_part and part["scenic"] and prev is not None and part["scenic"] in whole:
            if part["scenic"] not in placed:  # "useall": the whole clip, once
                placed.add(part["scenic"])
                scenes.append(_whole(part["scenic"], index))
        elif new_part and part["scenic"] and prev is not None:
            scenic, at = visual_notes.split_id(part["scenic"])
            v, k = index["clips"][scenic], seen.get(scenic, 0)
            seen[scenic] = k + 1
            a = visual_notes.window(v, at, SCENIC_S) if at is not None else min(max(0.0, v["duration"] * (0.3 + 0.25 * k)), max(0.0, v["duration"] - SCENIC_S))
            scenes.append({"clip_id": scenic, "start": round(a, 2), "end": round(min(v["duration"], a + SCENIC_S), 2),
                           "role": "b_roll", "reason": "scenery break"})
        doing = sections[part["section"]]["kind"] == "activity"
        joined = (prev is not None and scenes[-1]["role"] == "a_roll"
                  and prev["clip_id"] == cid and prev["i"] + 1 == ln["i"]
                  and (not new_part or (scenes[-1].get("pauses") == doing
                                        and g["start"] - scenes[-1]["end"] <= JOIN_GAP_S)))
        if joined:
            scenes[-1]["end"] = g["end"]
        else:
            scenes.append({"clip_id": cid, "start": g["start"], "end": g["end"], "role": "a_roll", "shots": [],
                           "pauses": doing,
                           "reason": sections[part["section"]]["topic"]})
        if n in shots:
            scenes[-1]["shots"].append([g["start"], shots[n]])
        prev = ln
    return scenes


def _whole(cid, index):
    """A "useall" clip as one uncut B-roll scene."""
    return {"clip_id": cid, "start": 0.0, "end": round(index["clips"][cid]["duration"], 2),
            "role": "b_roll", "use_all": True, "reason": "whole picture (useall)"}


def _insert_whole(chapters, cid, index):
    """Put a "useall" clip before the talk filmed closest to it, at a topic change (a chapter's
    start only when there is no topic change at all)."""
    order = {c: n for n, c in enumerate(filming_order(index))}
    at = order.get(cid, 0)
    spots = [(k, i) for k, ch in enumerate(chapters) for i, s in enumerate(ch["scenes"])
             if s["role"] == "a_roll" and i > 0 and ch["scenes"][i - 1]["role"] == "a_roll"
             and ch["scenes"][i - 1].get("reason") != s.get("reason")]
    spots = spots or [(k, 0) for k, ch in enumerate(chapters) if ch["scenes"]]
    if not spots:
        return
    k, i = min(spots, key=lambda x: (abs(order.get(chapters[x[0]]["scenes"][x[1]]["clip_id"], 0) - at), x))
    chapters[k]["scenes"].insert(i, _whole(cid, index))


def plan(index, speech, ask, workspace, language="en", length_text="", episodes_text="one episode.", channel="",
         skip_flags=(), min_minutes=0, look=None):
    """The whole story plan: ({"chapters": [...]}, report). look(clip ids) -> visual_notes of them."""
    pictures = [cid for cid in filming_order(index) if not speech.get(cid)
                and index["clips"][cid].get("duration", 0) >= SCENIC_S
                and not set(skip_flags) & set(index["clips"][cid].get("flags", []))]
    whole = [cid for cid in pictures if index["clips"][cid].get("use_all")]
    placed = set()
    notes = make_notes(index, speech, ask, workspace, language)
    moments = {}
    if look:
        usable = [c for c in filming_order(index) if (c in pictures or speech.get(c)) and c not in whole]
        moments = visual_notes.moments(index, look(usable), usable, speech)
        by_clip = {}
        for pid in moments:
            by_clip.setdefault(visual_notes.split_id(pid)[0], []).append(pid)
        # each clip with its moments right after it; of a talk only the moments
        pictures = [p for c in usable for p in ([c] if c in pictures else []) + by_clip.get(c, [])] + whole
        quiet = sum(len(v) for c, v in by_clip.items() if speech.get(c))
        print(f"[story] {len(moments)} moment(s) worth showing, {quiet} of them from quiet parts of the talks")
    print("[story] building the story")
    episodes, sections = make_story(index, speech, notes, pictures, ask, length_text, episodes_text, channel, language,
                                    min_minutes, moments)
    chapters, report = [], []
    for k, ep in enumerate(episodes, 1):
        lines = _lines(ep, sections, speech)
        print(f"[story] checking episode {k}/{len(episodes)}: '{ep['title']}'")
        try:
            lines, rep = check_story(ep, lines, speech, ask, language, sections)
        except Exception as e:   # the story itself is fine: say it and go on
            print(f"[story] NOTICE: episode {k} could not be checked again ({type(e).__name__})")
            rep = {"dropped": 0, "unchecked": True}
        try:
            shots = choose_shots(lines, index, speech, [c for c in pictures if c not in whole], ask, moments)
        except Exception as e:
            print(f"[story] NOTICE: no pictures could be chosen for episode {k} ({type(e).__name__})")
            shots = {}
        rep.update(title=ep["title"], premise=ep["premise"], shots=len(shots))
        print(f"[story] episode {k}: {rep['dropped']} sentence(s) removed, {len(shots)} picture(s) chosen. "
              f"{rep.get('summary', '')}")
        chapters.append({"title": ep["title"], "scenes": _scenes(ep, lines, shots, sections, index, speech, whole, placed)})
        report.append(rep)
    for cid in whole:  # not chosen as a scenery break: at the topic change nearest to when it was filmed
        if cid not in placed:
            _insert_whole(chapters, cid, index)
    if whole:
        print(f"[story] {len(whole)} \"useall\" picture(s) shown whole: "
              + ", ".join(Path(index['clips'][c].get('path') or c).name for c in whole))
    return {"chapters": chapters}, report
