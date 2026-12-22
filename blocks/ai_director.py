"""ai_director: turns media_index.json into workspace/edit_plan.json (chapters of scene cards).

The LLM only sees a compact text summary (tags, flags, usable speech timestamps) -- never video.
Deterministic code then enforces the hard rules: valid ranges, sentence-safe cuts, no reused
footage, shaky trimming, too_short exclusion, speech padding, beat-snapped B-roll cuts and
per-scene audio muting (a_roll is NEVER muted). Speech-dominant modes (`"speech_dominant": true`
in modes/<mode>.json) build each chapter around a_roll speech, cap consecutive B-roll and
interleave it between spoken passages. Every plan ends on a closing line or a clean visual.

B-roll comes in two types (editing_playbook.md, which is also sent to the LLM):
- Type A, cutaway overlay: `overlays` on an a_roll scene ([{clip_id, clip_start, offset_sec,
  duration}]). The speaker's audio runs on uninterrupted; the visual covers the talking head
  whenever it would stay on screen longer than talking_head_max_sec.
- Type B, musical transition: standalone `b_roll` scenes, kept only as a short cold open, at a
  genuine topic/location shift (chapter start, new talking clip or a big jump in the recording)
  or as the outro. Any other B-roll is folded into overlays near where it was placed.
Optional settings intro/outro bumpers are kept out of the clip pool and added once
(intro first, outro last). `validate_edit_plan` (0 tokens) auto-repairs and reports the plan.
If the AI call fails (after the provider's 503/429 backoff retries), a deterministic plan is
used so a draft is always produced; the key-free reason is saved as `fallback_reason`.

Phase 1C polish:
- Micro-cut floor: no scene below min_scene_duration_sec, no B-roll shot/cutaway below
  min_broll_duration_sec (extended to the next beat / free footage, else dropped).
- channel_dna.md is sent with editing_playbook.md so the cut keeps the creator's voice.
- Key Shots (workspace/key_shots.json, starred in the UI) are protected standalone B-roll:
  "hook" = cold open, "outro" = closing shot, "auto" = climax hero shot before the last line.
- Topic-to-visual matching (0 tokens): sentences naming a distinctive tagged subject
  (topic_keywords maps spoken words in any language to tags) steer cutaways onto that sentence
  with matching footage; a topic that never got one becomes the climax hero shot.

Phase 1D narrative rules (channel_dna.md section 3, 0 tokens):
- Opening context: an a_roll scene that opens with a continuation/discourse marker ("evet",
  "yani", "ama", "so", "anyway"...) gets its unused setup sentence back (within
  opening_lookback_sec in the same clip, never overlapping other kept footage); if that is
  impossible the scene is flagged ("starts mid-topic").
- Reactions: laughs, screams, exclamations and short reaction bursts ("aaa", "oha", "haha",
  "vay", "!") get a reaction_buffer_sec no-cutaway zone, so the speaker's face stays on screen.
- Final beat: the last spoken scene must be a wrap-up (farewell / takeaway / verdict / laugh),
  never a mid-detail tangent (prices, numbers). The tail is trimmed back to a wrap-up sentence,
  an unused wrap-up from later in the same clip is appended, or the plan is flagged. The final
  beat is marked `final_beat`, its last sentence never gets a cutaway, and an "auto" key shot is
  placed before the whole final beat (an "outro" key shot after it).

Target length (settings ai_director.target_length, LENGTH_PROFILES): "short" (~8-12 min, tight
3-6 min chapters, target is a ceiling), "medium" (~15-25 min, 6-8 min chapters), "long"
(~30-45 min, 10-15 min chapters, whole conversations kept) and "series" (2-3 standalone
YouTube episodes of ~15-25 min; extra chapters are merged into at most 3 episodes).

Story first (blocks/story_planner.py): with speech and an AI provider that has ask_json, the story
plan replaces the one-shot plan. Then no talk is added to reach the length, and B-roll appears only
where the story asked for it. The fills and topic matching above serve the plans without a story.
"""
import json
import math
import os
import re
import subprocess
import time
from collections import Counter
from pathlib import Path

from blocks import story_planner, visual_notes
from blocks.transcriber import CREDIT_RE

ROOT = Path(__file__).resolve().parent.parent
CHANNEL_DNA_EXAMPLE = "channel_dna.example.md"  # shipped template (personal file is git-ignored)
DEFAULT_CHANNEL_DNA = (  # last-resort fallback when neither file exists
    "Channel DNA (built-in defaults)\n"
    "- Viewers should feel they are hanging out with a real person, not watching an ad.\n"
    "- Authenticity over perfection: keep natural reactions, laughs and small stumbles.\n"
    "- Be informative without preaching: keep useful practical details, cut repetition.\n"
    "- Never keep spoken 'like, comment, subscribe' requests.\n"
    "- Keep dialogue clean: music belongs to B-roll transitions, not under speech.\n"
    "- Never drop the viewer mid-topic: keep the setup sentence of a new topic.\n"
    "- End on a natural wrap-up (takeaway, verdict, joke or farewell), never mid-tangent."
)

# Auto-rendered by the UI settings drawer. Read from settings["ai_director"].
SETTINGS_SCHEMA = {
    "target_length": {"type": "choice", "options": ["short", "medium", "long", "series"],
                      "default": "short",
                      "label": "Target length: short ~8-12 min | medium ~15-25 min | long vlog "
                               "~30-45 min | series 2-3 episodes of ~15-25 min"},
    "target_chapter_minutes": {"type": "number", "default": 5,
                               "label": "Target chapter length (minutes; clamped to the "
                                        "target-length profile's chapter range)"},
    "max_shaky_clip_seconds": {"type": "number", "default": 4,
                               "label": "Max length of a shaky/blurry B-roll shot (s)"},
    "speech_pad_before_sec": {"type": "number", "default": 0.15,
                              "label": "Extra time kept before each spoken sentence (s)"},
    "speech_pad_after_sec": {"type": "number", "default": 0.40,
                             "label": "Extra time kept after each spoken sentence (s)"},
    "max_consecutive_broll_sec": {"type": "number", "default": 18,
                                  "label": "Max consecutive B-roll in speech modes (s)"},
    "max_speech_gap_sec": {"type": "number", "default": 0.7,
                           "label": "Trim silent gaps longer than this between spoken sentences (s)"},
    "min_speech_ratio": {"type": "number", "default": 0.6,
                         "label": "Target share of spoken content in speech modes (0-1)"},
    "talking_head_max_sec": {"type": "number", "default": 11,
                             "label": "Max talking head on screen before a B-roll cutaway (s)"},
    "overlay_sec": {"type": "number", "default": 3.5,
                    "label": "Length of a B-roll cutaway over speech (s)"},
    "playbook_path": {"type": "path", "default": "editing_playbook.md",
                      "label": "Editing playbook sent to the AI (relative to project)"},
    "channel_dna_path": {"type": "path", "default": "channel_dna.md",
                         "label": "Channel DNA (voice & identity) sent to the AI (relative to project)"},
    "min_broll_duration_sec": {"type": "number", "default": 2.5,
                               "label": "Shortest B-roll shot or cutaway (s); shorter ones are "
                                        "extended to the next beat/free footage or dropped"},
    "min_scene_duration_sec": {"type": "number", "default": 2.0,
                               "label": "Shortest scene of any kind (s)"},
    "topic_keywords": {"type": "dict", "default": {},
                       "label": "Topic -> spoken keywords (any language) matched to clip tags, "
                                "e.g. {\"moon\": [\"full moon\", \"dolunay\"]}"},
    "opening_lookback_sec": {"type": "number", "default": 5.0,
                             "label": "Pull back a scene opening with 'evet/yani/so...' to its "
                                      "setup sentence if it is this close (s)"},
    "reaction_buffer_sec": {"type": "number", "default": 0.75,
                            "label": "No B-roll cutaway this close to a laugh/scream/reaction (s)"},
}
SKIP_FLAGS = {"too_short", "pocket_shot"}   # never used
SHAKY_FLAGS = {"shaky", "blurry"}           # used sparingly, trimmed as B-roll
ROLES = ("intro", "a_roll", "b_roll")
MIN_SCENE_S = 1.0
MUTE_TAGS = {"music", "party"}              # B-roll only: a_roll is never muted
RELAXED_SHAKY_S = 8.0     # cap used when most of the folder is handheld/shaky
SHAKY_MAJORITY = 0.5
FILL_SEG_S = 4.5          # default B-roll segment length when filling
FILL_GAP_S = 2.0          # natural spacing between segments of the same clip
BALANCE_STRETCH_S = 15.0  # the fallback plan picks about this much from each stretch of footage
SMALL_TARGET_S = (30, 90)   # single-chapter draft length range (tight pacing)
SMALL_KEEP = 0.45           # share of raw footage a small draft keeps
SMALL_FOLDER_RANGE = (3, 6)  # minutes: folders shorter than this (+1) become one chapter
# Target-length profiles (settings ai_director.target_length). chapter = (min, max) minutes per
# chapter (target_chapter_minutes is used when inside it, else `default` / clamp for "short"),
# total = whole-video goal (minutes) for the AI, episodes = (min, max) chapters for "series"
# (each chapter is one standalone YouTube episode), gap = floor for max_speech_gap_sec so long
# formats keep natural pauses, keep = share of a small folder kept in a single-chapter draft.
LENGTH_PROFILES = {
    "short": {"chapter": (3, 6), "default": 5, "total": (8, 12), "episodes": None,
              "gap": 0.0, "keep": SMALL_KEEP, "pacing": "tight_fast"},
    "medium": {"chapter": (6, 8), "default": 7, "total": (15, 25), "episodes": None,
               "gap": 0.0, "keep": 0.6, "pacing": "balanced"},
    "long": {"chapter": (10, 15), "default": 12, "total": (30, 45), "episodes": None,
             "gap": 1.0, "keep": 0.8, "pacing": "relaxed_conversational"},
    "series": {"chapter": (15, 25), "default": 20, "total": (45, 70), "episodes": (2, 3),
               "gap": 1.2, "keep": 0.9, "pacing": "full_story_episodes"},
}
INTRO_ANIM_TAGS = {"cartoon", "animated", "animation"}  # marks an animated intro clip
# Usable-speech filter (drops Whisper hallucinations such as repeated credits over music).
MIN_WPS = 1.0             # words per second of a real spoken segment
MIN_WORDS_PER_SEG = 2.0   # clip average; single-word noise streams are not speech
SLOW_WORD_MAX_S = 2.1      # a lone word slower than MIN_WPS still counts next to a sentence
MIN_SPEECH_COVERAGE = 0.15  # share of the clip that must be speech
GREETING_MAX_S = 6.0       # ... and a greeting may be slower still: the recogniser stretches it over the pause
GREETING_RE = re.compile(r"(?i)\b(selam\w*|merhaba\w*|hoş ?geldiniz|hello|hi|hey|welcome)\b")
MAX_REPEATS = 2           # the same sentence more often than this = hallucination loop
# Speech blocks = complete thoughts: consecutive sentences with short pauses.
BLOCK_GAP_S = 0.8
ACTIVITY_GAP_S = 4.0      # silence kept while something is shown (eating, walking, riding)
BLOCK_MAX_S = 30.0
MIN_BLOCK_S = 2.0
BROLL_SPEECH_SHARE = 0.5  # b_roll that is mostly usable speech is really a_roll
JUMP_BONUS_S = 5.0        # prefer placing B-roll over jump cuts
OUTRO_S = (10.0, 15.0)    # reserved closing length
OUTRO_TAIL_S = 0.8        # extra room after the final line for the fade-out
BUMPERS = ("intro", "outro")  # settings files, not media_index clips
# Musical (standalone) B-roll vs cutaway overlays.
MUSIC_MIN_S = 3.0         # the renderer only plays music under B-roll blocks this long
TRANSITION_MIN_S = 3.5    # shorter standalone blocks become overlays (margin for beat snapping)
COLD_OPEN_S = 6.0         # playbook: 3-6s visual teaser
TOPIC_JUMP_S = 45.0       # skipping this much of a talking clip = topic shift
TRANSITION_SPACING_S = 60.0  # min speech between two mid-chapter musical transitions
STORY_SHOT_S = 4.5        # a picture the story chose stays this long (a filled cutaway: overlay_sec)
OVERLAY_EDGE_S = 1.0      # speaker stays visible at least this long at a run's start/end
OVERLAY_MIN_S = 2.5       # shortest cutaway worth showing
OVERLAY_PIECE_S = 0.75    # min part of a cutaway on either side of a jump cut
JUMP_SNAP_S = 1.5         # cutaways move up to this far to hide a jump cut
# User-starred Key Shots (workspace/key_shots.json, written by the UI).
STORY_MODEL = "gemini-3.5-flash"   # settings ai.gemini_story_model
KEY_SHOTS_FILE = "key_shots.json"
KEY_PLACEMENTS = ("auto", "hook", "outro")
KEY_HOOK_S = COLD_OPEN_S  # hook = cold-open teaser length
KEY_HERO_S = 8.0          # climax / closing hero shot length
BUMPER_DUR_TOL = 0.3      # a starred animated clip this close to a bumper's length IS that bumper
# Topic-to-visual matching (transcript mention -> tagged footage).
TOPIC_MAX_SHARE = 0.4     # tags on more than this share of B-roll clips are too generic
TOPIC_PREFIX_MIN = 4      # keywords this long also match suffixed forms (motor -> motorla)
# Phase 1D narrative rules (multilingual cue lists; matched on _norm()-ed transcript text).
CONTINUATION_MARKERS = ("evet", "yani", "ama", "fakat", "ancak", "çünkü", "bu yüzden",
                        "o yüzden", "ondan sonra", "neyse", "zaten", "hani", "so", "yeah",
                        "anyway", "but", "because", "and so")
OPENING_SNAP_S = 0.25     # a sentence this close to a scene's start opens that scene
REACTION_TAIL_S = 1.5     # a long sentence with only "!" is protected on its last seconds
REACTION_LONG_S = 3.0     # ... "long" = longer than this
REACTION_SHIFT_S = 4.0    # a cutaway moves at most this far to clear a reaction
REACTION_RE = re.compile(r"(?<!\w)(a{3,}h*|o+ha+|h?a?(ha){2,}h?|(he){2,}|(hi){2,}|va+y+|"
                         r"wo+w|yu+h+|vo+v|oh my god|omg|lol|yok artık|"
                         r"\w*(?P<ch>[^\W\d_])(?P=ch){2,}\w*)(?!\w)")  # + elongated: çoook
REACTION_TAG_RE = re.compile(r"[\[(*][^\])*]*(laugh|gül|kahkaha|scream|çığlık|bağır)")
CLOSING_CUES = {
    "farewell": ("görüşürüz", "görüşmek üzere", "hoşça kal", "hoşçakal", "kendinize iyi bakın",
                 "sonraki videoda", "teşekkür", "bye", "see you", "take care", "next video",
                 "thanks for watching"),
    "takeaway": ("sonuç olarak", "kısacası", "özetle", "genel olarak", "toparlarsak",
                 "overall", "in the end", "all in all", "to sum up"),
    "verdict": ("bence", "kesinlikle", "tavsiye", "değer", "iyi ki", "pişman", "harika",
                "muhteşem", "çok güzel", "çok saçma", "açıkçası", "dürüst olmak", "maalesef",
                "worth", "recommend", "honestly", "loved", "overrated"),
}
# Sign-off lines: allowed only in the last spoken scene of the last chapter (_strip_early_farewells).
FAREWELL_CUES = ("görüşürüz", "görüşmek üzere", "hoşça kal", "hoşçakal", "kendinize iyi bakın",
                 "kendine iyi bak", "sonraki videoda", "bye", "see you", "take care",
                 "next video", "thanks for watching")
TANGENT_RE = re.compile(r"\d|(?<!\w)(lira|tl|baht|dolar|dollar|euro|usd|fiyat|ücret|price|cost|"
                        r"bucket|bakıt|baket|kova|bu arada|by the way)")
FINAL_TRIM_MAX_S = 15.0   # final-beat repair drops at most this much tangent tail
FINAL_PIECE_GAP_S = 3.0   # final-beat pieces (split by dead-air trimming) stay together
FINAL_BEAT_MAX_S = 20.0
FINAL_DROP_MAX = 2        # lone trailing tangent scenes dropped at most this many times
# Effect suggestions (0 tokens, never applied automatically; see suggest_effects).
SUGGEST_LAUGH_RE = re.compile(r"(?<!\w)(h?a?(ha){2,}h?|(he){2,}|(hi){2,}|lol|lmao|kahkaha\w*|"
                              r"gül\w*|laugh\w*)(?!\w)")
SUGGEST_MISHAP_RE = re.compile(r"(?<!\w)(eyvah\w*|olamaz|hay aksi|ups+|oops+|rezil\w*|fail|bruh|"
                               r"of ya|tüh|yazık|no way|oh no)(?!\w)")
SUGGEST_LIKE_RE = re.compile(r"(?<!\w)(beğenmeyi|beğenin|beğenirseniz|beğeni\w* (?:at|bırak|unut)\w*|"
                             r"like (?:at|bırak)\w*|abone ol\w*|(?:hit|smash|press) (?:the )?like|"
                             r"subscribe)(?!\w)")
SUGGEST_SCORE = {"like": 4, "laugh": 3, "wow": 3, "mishap": 2, "emphasis": 1}
SUGGEST_FX = {"like": "cat_like", "laugh": "punch_in", "wow": "punch_in", "mishap": "bw_dramatic",
              "emphasis": "punch_in"}
SUGGEST_MOODS = {"laugh": ("laugh", "celebrate", "win", "funny", "applause", "sarcastic"),
                 "wow": ("shock", "wow", "dramatic", "suspense", "panic", "confused"),
                 "mishap": ("fail", "facepalm", "awkward", "cringe", "sad", "nope", "deadpan"),
                 # plain "!" emphasis: only a short sound-effect sting fits (never a cutaway)
                 "emphasis": ("dramatic", "shock", "wow", "suspense", "win")}
SUGGEST_MEDIA = {"emphasis": ("audio",)}  # moment kind -> allowed meme kinds (default: all)
SUGGEST_EVERY_S = 45.0    # at most one suggested moment per this much plan time
SUGGEST_MIN = 2


def _cfg(settings):
    user = settings.get("ai_director", {})
    return {k: user.get(k, v["default"]) for k, v in SETTINGS_SCHEMA.items()}


_SECRET_RE = re.compile(r"AIza[0-9A-Za-z_\-]{20,}|sk-[0-9A-Za-z_\-]{16,}|"
                        r"(?i:((?:api[_-]?)?key|token|secret)=)[^&\s'\"]+")
FALLBACK_REASON_MAX = 400


def _safe_reason(e):
    """One-line, secret-free failure reason for edit_plan.json `fallback_reason`."""
    text = " ".join(str(e).split()) or type(e).__name__
    for var in ("GEMINI_API_KEYS", "GEMINI_API_KEY", "ANTHROPIC_API_KEY"):
        for k in re.split(r"[,;\s]+", os.getenv(var) or ""):
            k = k.strip().strip("'\"")
            if len(k) >= 8:
                text = text.replace(k, "***")
    text = _SECRET_RE.sub(lambda m: f"{m.group(1)}=***" if m.group(1) else "***", text)
    return text[:FALLBACK_REASON_MAX]


def _duration(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                          "-of", "csv=p=0", str(path)], capture_output=True, encoding="utf-8", errors="replace").stdout
    try:
        return float(out.strip())
    except ValueError:
        return None


def _secs(scenes, role=None):
    return sum(s["end"] - s["start"] for s in scenes if role is None or s["role"] == role)


def _overlap(a, b, segs):
    return sum(max(0.0, min(b, g["end"]) - max(a, g["start"])) for g in segs)


def _used(chapters):
    """Footage ranges per clip, including B-roll cutaway overlays."""
    used = {}
    for ch in chapters:
        for s in ch["scenes"]:
            used.setdefault(s["clip_id"], []).append((s["start"], s["end"]))
            for o in s.get("overlays", []):
                used.setdefault(o["clip_id"], []).append(
                    (o["clip_start"], o["clip_start"] + o["duration"]))
    return used


# ---------------------------------------------------------------- speech -------------------
def _usable_speech(clip):
    """Transcript segments that look like real speech; [] for noise/hallucination clips."""
    words = lambda s: len(s.get("text", "").split())
    norm = lambda s: re.sub(r"\W+", " ", s.get("text", "").lower()).strip()
    segs = [s for s in clip.get("transcript_segments", [])
            if s["end"] > s["start"] and norm(s) and not CREDIT_RE.match(s["text"])]
    counts = Counter(norm(s) for s in segs)
    heard = [s for s in segs if counts[norm(s)] <= MAX_REPEATS]
    segs = [s for s in heard if words(s) / (s["end"] - s["start"]) >= MIN_WPS]
    if not segs or not clip.get("duration"):
        return []
    avg_words = sum(map(words, segs)) / len(segs)
    coverage = sum(s["end"] - s["start"] for s in segs) / clip["duration"]
    if avg_words < MIN_WORDS_PER_SEG or coverage < MIN_SPEECH_COVERAGE:
        return []
    # one slow word right before or after a real sentence belongs to it ("... Hoşça kalın."); the
    # second round catches the word before that word ("Selamlar." "Adadayız." "Burada ...")
    for _ in range(2):
        segs = [s for s in heard if s in segs or s["end"] - s["start"] <= (
            GREETING_MAX_S if GREETING_RE.search(s["text"]) else SLOW_WORD_MAX_S) and any(
            -BLOCK_GAP_S <= g["start"] - s["end"] <= BLOCK_GAP_S
            or -BLOCK_GAP_S <= s["start"] - g["end"] <= BLOCK_GAP_S for g in segs)]
    return segs


def _blocks(segs, used=()):
    """Group sentences into complete thoughts (short pauses, <= BLOCK_MAX_S, no used gap)."""
    out = []
    for g in sorted(segs, key=lambda g: g["start"]):
        if out and (g["start"] - out[-1][1] <= BLOCK_GAP_S
                    and g["end"] - out[-1][0] <= BLOCK_MAX_S
                    and not any(out[-1][1] <= u < g["start"] for u, _ in used)):
            out[-1][1] = g["end"]
        else:
            out.append([g["start"], g["end"]])
    return [tuple(b) for b in out]


def _recorded(index):
    """Clip ids in filming order: the date in the file name, else the place in the folder."""
    return story_planner.filming_order(index)


def _summary(index, speech):
    """Compact, token-cheap view of usable clips (no paths, no video)."""
    clips = []
    for cid in _recorded(index):
        c = index["clips"][cid]
        if SKIP_FLAGS & set(c.get("flags", [])) or "duration" not in c:
            continue
        item = {"id": cid, "dur": round(c["duration"], 1), "tags": c.get("tags", []),
                "flags": c.get("flags", []), "summary": c.get("visual_summary", "")}
        if speech.get(cid):
            item["speech"] = [[s["start"], s["end"], s["text"]] for s in speech[cid]]
        clips.append(item)
    return clips


def _balanced(items, budget):
    """Subset of time-ordered (seconds, priority, item) tuples that adds up to about `budget`
    seconds and represents the whole list evenly: the list is cut into equal stretches and each
    one spends its own share on its highest-priority, then longest items. Order is kept."""
    total = sum(n for n, _, _ in items)
    if total <= budget:
        return [x for _, _, x in items]
    count = max(1, round(budget / BALANCE_STRETCH_S))
    stretches, at = [[] for _ in range(count)], 0.0
    for i, (n, priority, _) in enumerate(items):
        stretches[min(count - 1, int((at + n / 2) / total * count))].append((priority, n, -i))
        at += n
    chosen, left = [], 0.0
    for stretch in stretches:
        left += budget / count  # what one stretch over- or underspends moves to the next
        for _, n, i in sorted(stretch, reverse=True):
            if n / 2 <= left:
                chosen.append(-i)
                left -= n
    return [items[i][2] for i in sorted(chosen)]


def _fallback(summary, cfg, preferred, chapter_s, n_chapters=1, speech_only=False):
    """Deterministic plan in recording order: speech as a_roll thoughts, windows of the rest as
    b_roll (speech_only: B-roll is left to _fill, which interleaves it between spoken passages).
    More footage than n_chapters * chapter_s is thinned evenly over the whole folder."""
    budget = chapter_s * n_chapters
    floor = max(MIN_SCENE_S, cfg["min_scene_duration_sec"] - cfg["speech_pad_before_sec"]
                - cfg["speech_pad_after_sec"])  # padding is added later
    talk = {c["id"]: [(a, b) for a, b in _blocks([{"start": s, "end": e} for s, e, _ in c["speech"]])
                      if b - a >= floor] for c in summary if c.get("speech")}

    def candidates(per_clip):
        out = []
        for c in summary:
            shaky, dur = bool(SHAKY_FLAGS & set(c["flags"])), c["dur"]
            if c["id"] in talk:
                ranges, role = talk[c["id"]], "a_roll"
            elif speech_only:
                continue
            else:  # evenly spaced windows; a single one sits in the middle of the clip
                win, role = min(dur, cfg["max_shaky_clip_seconds"] if shaky else 8), "b_roll"
                k = max(1, min(per_clip, int((dur + FILL_GAP_S) // (win + FILL_GAP_S))))
                ranges = [(m - win / 2, m + win / 2) for m in (dur * (j + .5) / k for j in range(k))]
            rank = len(set(c["tags"]) & preferred) - shaky
            # a clip's middle window goes before any clip's extra windows: no clip is skipped early
            out += [(b - a, (role == "a_roll" or j == len(ranges) // 2, rank),
                     {"clip_id": c["id"], "start": a, "end": b, "role": role, "reason": "auto"})
                    for j, (a, b) in enumerate(ranges)]
        return out

    per_clip, items = 1, candidates(1)
    while sum(n for n, _, _ in items) < budget:
        more = candidates(per_clip + 1)
        if len(more) == len(items):
            break  # every clip is used up
        per_clip, items = per_clip + 1, more
    scenes = _balanced(items, budget)
    total = _secs(scenes)
    if not total:
        return {"chapters": []}
    n_chapters = min(n_chapters, max(1, round(total / chapter_s)))
    chapters, at = [[] for _ in range(n_chapters)], 0.0
    for s in scenes:
        length = s["end"] - s["start"]
        chapters[min(n_chapters - 1, int((at + length / 2) / total * n_chapters))].append(s)
        at += length
    return {"chapters": [{"title": f"Chapter {n}", "scenes": ch}
                         for n, ch in enumerate(filter(None, chapters), 1)]}


def _length_profile(cfg):
    """(name, profile, chapter minutes) of the selected target length. "short" keeps the old
    behaviour (target_chapter_minutes clamped to 3-6); longer profiles use
    target_chapter_minutes only when it lies inside their chapter range, else their default."""
    name = str(cfg.get("target_length") or "short").strip().lower()
    if name not in LENGTH_PROFILES:
        print(f"[ai_director] unknown target_length '{name}', using 'short'")
        name = "short"
    prof = LENGTH_PROFILES[name]
    lo, hi = prof["chapter"]
    try:
        want = float(cfg["target_chapter_minutes"])
    except (TypeError, ValueError):
        want = prof["default"]
    if name == "short":
        minutes = min(max(want, lo), hi)
    else:
        minutes = want if lo <= want <= hi else prof["default"]
    return name, prof, minutes


def _target_seconds(footage_s, single, chapter_min, prof):
    """Draft length goal per chapter. Small folders (single chapter): 30-90s at the short
    profile's tight pacing, a larger share of the footage (up to one chapter) for longer
    profiles. Full folders: the profile's chapter length (B-roll fill never pads past it)."""
    if single:
        if prof is LENGTH_PROFILES["short"]:
            return min(max(footage_s * SMALL_KEEP, SMALL_TARGET_S[0]), SMALL_TARGET_S[1])
        return min(max(footage_s * prof["keep"], SMALL_TARGET_S[0]), chapter_min * 60)
    return chapter_min * 60


def _say_if_length_is_off(chapters, prof, footage_min=0.0, talk_min=None):
    """Say a cut far from the chosen length before it is watched or rendered in 4K. Footage shorter
    than the chosen length needs no explanation; footage with little speech in it does."""
    (lo, hi), minutes = prof["total"], sum(_secs(ch["scenes"]) for ch in chapters) / 60
    said = f"[ai_director] NOTICE: the cut is {minutes:.0f} min, you chose {lo}-{hi} min. "
    if minutes > hi * 1.2:
        print(said + "To shorten it, remove scenes or choose a shorter length")
    elif minutes < lo * 0.8 and footage_min >= lo:
        print(said + (f"About {talk_min:.0f} min of usable speech was found in the footage"
                      if talk_min is not None else "There was not enough usable footage"))


def _merge_episodes(chapters, max_n):
    """Series profile: fold the plan into at most max_n chapters (= YouTube episodes) by
    merging the adjacent pair with the shortest combined length (chronology is preserved)."""
    merged = 0
    while max_n and len(chapters) > max_n:
        k = min(range(len(chapters) - 1),
                key=lambda i: _secs(chapters[i]["scenes"]) + _secs(chapters[i + 1]["scenes"]))
        a, b = chapters[k], chapters.pop(k + 1)
        a["scenes"] = a["scenes"] + b["scenes"]
        merged += 1
    for n, ch in enumerate(chapters, 1):
        ch["chapter_id"] = n
    return merged


def _pacing_rules(length, chapter_min, prof, footage_min, talk_min=None):
    """Profile-specific PACING / runtime rules sent to the AI (target_chapter_minutes is a
    ceiling only for "short"; longer profiles treat it as a goal and protect whole
    conversations so hours of footage are never squeezed into a ~10 minute cut). talk_min: minutes
    of usable speech when speech carries the video; what is left over is judged by it, because two
    hours of filming can hold 45 minutes of talk."""
    lo, hi = prof["total"]
    c_lo, c_hi = prof["chapter"]
    no_pad = ("Never pad with filler, dead air or repeated takes: if the footage holds less "
              "good material than the target, a shorter cut is correct.")
    if length == "short":
        return ["PACING: make it punchy, tight and fast. Cut repetitive, rambling, hesitant or "
                "off-topic passages and keep only the best take of each point; every scene must "
                "earn its place.",
                "Do NOT pad runtime: a shorter, denser chapter beats a stretched one. "
                "target_chapter_minutes is a ceiling, not a goal.",
                f"TARGET LENGTH (short): the whole video should be about {lo}-{hi} minutes."]
    if length == "medium":
        return ["PACING: balanced. Cut repetition, false starts, hesitations and off-topic "
                "detours, but keep each story complete with its setup, context and payoff.",
                f"TARGET LENGTH (medium): aim for ~{chapter_min:g} min chapters "
                f"({c_lo}-{c_hi} min) and about {lo}-{hi} minutes in total when the "
                f"{footage_min:.0f} min of footage allows it. target_chapter_minutes is a goal, "
                "not a hard ceiling. " + no_pad]
    keep_talk = ("CONVERSATIONS: keep spoken passages whole - complete conversations, stories "
                 "and explanations from setup to punchline, including natural back-and-forth, "
                 "short pauses and reactions. Only cut true dead air, repeated takes, false starts "
                 "and clearly off-topic chatter; never trim a conversation down to its highlights.")
    much = (footage_min if talk_min is None else talk_min) > hi * 1.5
    select = (f"TOO MUCH FOOTAGE FOR THE LENGTH: {footage_min:.0f} min were filmed. Choose: stay under {hi} "
              "minutes in total, keep the best conversations and stories whole and leave weaker "
              "topics out completely instead of shortening everything. ")
    if length == "long":
        return ["PACING: relaxed, conversational long-form vlog; let scenes breathe.", keep_talk,
                f"TARGET LENGTH (long vlog): ~{chapter_min:g} min chapters ({c_lo}-{c_hi} min), "
                f"about {lo}-{hi} minutes in total. " + (select if much else
                "target_chapter_minutes is a goal, NOT a "
                f"ceiling: do NOT compress {footage_min:.0f} min of footage into a ~10 minute "
                "cut; keep every meaningful spoken passage. ") + no_pad]
    e_lo, e_hi = prof["episodes"]
    return ["PACING: full edit / series. Viewers watch each episode on its own; keep the full "
            "story and let scenes breathe.", keep_talk,
            f"SERIES: return {e_lo}-{e_hi} chapters; EACH chapter is a standalone YouTube episode "
            f"of ~{chapter_min:g} min ({c_lo}-{c_hi} min), about {lo}-{hi} minutes in total. "
            "Split episodes at the strongest day/location/topic break, in recording order; every "
            "episode opens with a hook or clear setup and ends on a natural closing beat.",
            (select if much else "target_chapter_minutes is a goal, NOT a ceiling: do NOT squeeze "
             f"{footage_min:.0f} min of footage into a short video; keep nearly all meaningful "
             "speech. ") + no_pad]


def _load_beats(settings, workspace):
    """Beat grids of the music playlist (one list per track; chapter n uses n % len)."""
    if not settings.get("audio", {}).get("beat_sync_enabled"):
        return []
    path = Path(workspace) / "audio_plan.json"
    try:
        plan = json.loads(path.read_text(encoding="utf-8"))
        tracks = plan.get("tracks") or [plan]
        grids = [sorted(float(b) for b in t.get("beats", [])) for t in tracks]
        return [g for g in grids if g]
    except (OSError, ValueError, AttributeError):
        return []


def _is_bumper_clip(cid, clip, bumper_path, animated=False):
    """True if this raw clip is a settings intro/outro file (same file/name); with
    animated=True (intro) an animated clip also counts."""
    for p in (clip.get("path"), clip.get("proxy_path")):
        if not p:
            continue
        q = Path(p)
        try:
            if bumper_path.is_file() and q.is_file() and q.samefile(bumper_path):
                return True
        except OSError:
            pass
        if bumper_path.name and q.name == bumper_path.name:
            return True
    stem = bumper_path.stem.lower()
    names = {str(cid).lower(), Path(clip.get("path") or "").stem.lower()}
    if stem and stem in names:
        return True
    return animated and bool(INTRO_ANIM_TAGS & set(clip.get("tags", [])))


def _load_doc(value, label, quiet=False):
    """A markdown guide (playbook / channel DNA) as compact text for the LLM ("" if missing).
    HTML comments (template instructions) are stripped so they never cost tokens."""
    if not value:
        return ""
    path = Path(value).expanduser()
    path = path if path.is_absolute() else ROOT / path
    try:
        text = re.sub(r"<!--.*?-->", "", path.read_text(encoding="utf-8"), flags=re.S)
    except OSError:
        if not quiet:
            print(f"[ai_director] {label} not found ({path}), planning without it")
        return ""
    return "\n".join(ln.strip() for ln in text.splitlines() if ln.strip())


def _load_channel_dna(value):
    """The creator's channel DNA: the configured file (personal, git-ignored channel_dna.md),
    else the shipped channel_dna.example.md template, else built-in neutral defaults - so a
    fresh clone plans cleanly without any personal file."""
    dna = _load_doc(value, "channel DNA", quiet=True)
    if dna:
        return dna
    dna = _load_doc(CHANNEL_DNA_EXAMPLE, "channel DNA template", quiet=True)
    src = CHANNEL_DNA_EXAMPLE if dna else "built-in defaults"
    print(f"[ai_director] no personal channel DNA ('{value or 'channel_dna.md'}'), using {src} "
          f"(see README to create your own)")
    return dna or DEFAULT_CHANNEL_DNA


def _load_key_shots(workspace, index):
    """{clip_id: placement} from workspace/key_shots.json ({} if missing/empty/broken)."""
    try:
        raw = json.loads((Path(workspace) / KEY_SHOTS_FILE).read_text(encoding="utf-8")).get("key_shots") or {}
    except (OSError, ValueError, AttributeError):
        return {}
    if isinstance(raw, list):  # tolerate [{"clip_id", "placement"}]
        raw = {i.get("clip_id"): i for i in raw if isinstance(i, dict)}
    shots = {}
    for cid, v in raw.items():
        pl = v.get("placement", "auto") if isinstance(v, dict) else "auto"
        if cid in index["clips"]:
            shots[cid] = pl if pl in KEY_PLACEMENTS else "auto"
        else:
            print(f"[ai_director] key shot {cid} not in media_index, ignored")
    return shots


# ---------------------------------------------------------------- topics -------------------
def _norm(text):
    text = str(text).replace("İ", "i")  # casefold() would split the dotted capital I
    return " ".join(re.sub(r"[\W_]+", " ", text.casefold()).split())


def _topic_lexicon(cfg, index, speech):
    """{concept: (patterns, clip ids)} for distinctive tags of speech-free footage. A tag maps to
    a topic_keywords concept when it equals/starts with the concept or one of its keywords
    (moonlight -> moon); unmapped tags are their own concept, matched literally."""
    groups = {}
    for k, words in (cfg.get("topic_keywords") or {}).items():
        groups[_norm(k)] = {_norm(w) for w in ([k, *words] if isinstance(words, list) else [k])}
    pool = {cid: c for cid, c in index["clips"].items() if "duration" in c
            and not SKIP_FLAGS & set(c.get("flags", [])) and not speech.get(cid)}
    concepts = {}
    for cid, c in pool.items():
        for tag in c.get("tags", []):
            t = _norm(tag)
            hits = [k for k, words in groups.items() if t in words or t.startswith(k)]
            for k in hits or [t]:
                concepts.setdefault(k, set()).add(cid)
    limit = max(1.0, TOPIC_MAX_SHARE * len(pool))
    lex = {}
    for k, cids in concepts.items():
        if not k or len(cids) > limit:
            continue
        pats = [re.compile(r"(?<!\w)" + re.escape(w) + ("" if len(w) >= TOPIC_PREFIX_MIN
                                                        else r"(?!\w)"))
                for w in groups.get(k, {k}) if w]
        lex[k] = (pats, cids)
    return lex


def _topic_mentions(lex, speech):
    """{(clip_id, sentence start): [concepts]} for every usable sentence naming a topic."""
    out = {}
    for cid, segs in speech.items():
        for g in segs:
            text = _norm(g.get("text", ""))
            ks = [k for k, (pats, _) in lex.items() if any(p.search(text) for p in pats)]
            if ks:
                out[(cid, g["start"])] = ks
    return out


def _snap(start, end, segs, role):
    """Never cut mid-sentence: a_roll/intro grow to full sentences, b_roll shrinks to avoid them."""
    for g in segs:
        if g["start"] < start < g["end"]:
            start = g["end"] if role == "b_roll" else g["start"]
        if g["start"] < end < g["end"]:
            end = g["start"] if role == "b_roll" else g["end"]
    return start, end


def _clean(raw, index, cfg, speech, use_speech, single_chapter, external_intro=False):
    """Validate the raw plan against media_index and the hard editing rules."""
    raw_chapters = raw.get("chapters", [])
    if single_chapter and len(raw_chapters) > 1:
        raw_chapters = [{"title": raw_chapters[0].get("title"),
                         "scenes": [s for ch in raw_chapters for s in ch.get("scenes", [])]}]
    used, chapters = {}, []
    for ch in raw_chapters:
        scenes = []
        for s in ch.get("scenes", []):
            cid, clip = s.get("clip_id"), index["clips"].get(s.get("clip_id"))
            if not clip or SKIP_FLAGS & set(clip.get("flags", [])):
                continue
            role = s.get("role") if s.get("role") in ROLES else "b_roll"
            if role == "intro" and external_intro:
                role = "b_roll"  # the settings intro already opens the video
            dur = clip["duration"]
            start = min(max(0.0, float(s.get("start", 0))), dur)
            end = min(max(start, float(s.get("end", dur))), dur)
            segs = speech.get(cid, [])
            if use_speech and role == "a_roll" and not _overlap(start, end, segs):
                role = "b_roll"  # no real speech in range (noise/music) -> it's B-roll
            if role == "b_roll" and SHAKY_FLAGS & set(clip.get("flags", [])):
                end = min(end, start + cfg["max_shaky_clip_seconds"])
            start, end = _snap(start, end, segs, role)
            end = min(end, dur)
            if role == "b_roll":
                floor = cfg["min_broll_duration_sec"]
                if end - start < floor:  # micro B-roll: try to grow it, else drop it
                    start, end = _snap(start, min(dur, start + floor), segs, role)
            elif role == "a_roll":  # padding is added later
                floor = max(MIN_SCENE_S, cfg["min_scene_duration_sec"]
                            - cfg["speech_pad_before_sec"] - cfg["speech_pad_after_sec"])
            else:
                floor = cfg["min_scene_duration_sec"]
            if end - start < floor - 1e-6:
                continue
            if any(start < e and end > b for b, e in used.get(cid, [])):
                continue  # footage already used elsewhere
            used.setdefault(cid, []).append((start, end))
            scenes.append({"scene_id": f"c{len(chapters) + 1}_s{len(scenes) + 1:02d}",
                           "clip_id": cid, "start": round(start, 2), "end": round(end, 2),
                           "role": role, "tags": clip.get("tags", []),
                           "reason": s.get("reason", "")})
            if s.get("shots"):
                scenes[-1]["shots"] = s["shots"]
            if s.get("pauses"):
                scenes[-1]["pauses"] = True
            if s.get("use_all") and role == "b_roll":  # "useall" in the file name: kept whole
                scenes[-1]["use_all"] = True
        if scenes:
            n = len(chapters) + 1
            chapters.append({"chapter_id": n, "title": ch.get("title") or f"Chapter {n}",
                             "scenes": scenes})
    return chapters


# ---------------------------------------------------------------- vlog brain ---------------
def _add_a_roll(ch, cid, a, b, index, reason):
    """Insert a speech block chronologically next to the same clip's a_roll (merge if adjacent)."""
    scenes = ch["scenes"]
    same = [i for i, s in enumerate(scenes) if s["role"] == "a_roll" and s["clip_id"] == cid]
    before = [i for i in same if scenes[i]["start"] < a]
    if before:
        j = before[-1]
        prev = scenes[j]
        if a - prev["end"] <= BLOCK_GAP_S and b - prev["start"] <= BLOCK_MAX_S:
            prev["end"] = round(b, 2)
            return
        pos = j + 1
    else:
        pos = same[0] if same else len(scenes)
    scenes.insert(pos, {"scene_id": "", "clip_id": cid, "start": round(a, 2), "end": round(b, 2),
                        "role": "a_roll", "tags": index["clips"][cid].get("tags", []),
                        "reason": reason})


def _speech_topup(chapters, index, speech, goal_s):
    """Raise each chapter's spoken content to goal_s with unused complete thoughts taken from
    the chapter's own time window of the talking clip (keeps topics and chronology intact)."""
    for cid, segs in speech.items():
        dur = index["clips"][cid]["duration"]
        spans = [(i, min(s["start"] for s in ch["scenes"] if s["clip_id"] == cid and s["role"] == "a_roll"),
                  max(s["end"] for s in ch["scenes"] if s["clip_id"] == cid and s["role"] == "a_roll"))
                 for i, ch in enumerate(chapters)
                 if any(s["clip_id"] == cid and s["role"] == "a_roll" for s in ch["scenes"])]
        for k, (i, lo, hi) in enumerate(spans):
            ch = chapters[i]
            need = goal_s - _secs(ch["scenes"], "a_roll")
            if need <= 0:
                continue
            wlo = min(lo, spans[k - 1][2]) if k else 0.0
            whi = max(hi, spans[k + 1][1]) if k + 1 < len(spans) else dur
            used = _used(chapters).get(cid, [])
            free = [g for g in segs if wlo <= g["start"] and g["end"] <= whi
                    and not any(g["start"] < e and g["end"] > b for b, e in used)]
            mine = [(s["start"], s["end"]) for s in ch["scenes"]
                    if s["clip_id"] == cid and s["role"] == "a_roll"]
            near = lambda a, b: any(abs(a - e) <= BLOCK_GAP_S or abs(s - b) <= BLOCK_GAP_S
                                    for s, e in mine)
            cands = [(a, b) for a, b in _blocks(free, used) if b - a >= MIN_BLOCK_S]
            cands.sort(key=lambda x: -((x[1] - x[0]) + (BLOCK_MAX_S if near(*x) else 0)))
            for a, b in cands:
                if need <= 0:
                    break
                _add_a_roll(ch, cid, a, b, index, "speech top-up")
                need -= b - a


def _insert_broll(scenes, sc, cap):
    """Place a B-roll shot in the middle of the longest spoken stretch without exceeding cap."""
    if not any(s["role"] == "a_roll" for s in scenes):
        scenes.append(sc)
        return True
    length, best, best_score = sc["end"] - sc["start"], None, -1.0
    for k in range(len(scenes) + 1):
        run, j = 0.0, k - 1
        while j >= 0 and scenes[j]["role"] == "b_roll":
            run, j = run + scenes[j]["end"] - scenes[j]["start"], j - 1
        before = 0.0
        while j >= 0 and scenes[j]["role"] != "b_roll":
            before, j = before + scenes[j]["end"] - scenes[j]["start"], j - 1
        j = k
        while j < len(scenes) and scenes[j]["role"] == "b_roll":
            run, j = run + scenes[j]["end"] - scenes[j]["start"], j + 1
        after = 0.0
        while j < len(scenes) and scenes[j]["role"] != "b_roll":
            after, j = after + scenes[j]["end"] - scenes[j]["start"], j + 1
        if run + length > cap:
            continue
        score = min(before, after)
        if 0 < k < len(scenes) and scenes[k - 1]["clip_id"] == scenes[k]["clip_id"] \
                and scenes[k - 1]["role"] == scenes[k]["role"] == "a_roll":
            score += JUMP_BONUS_S  # hides a jump cut inside the same talking clip
        if score > best_score:
            best, best_score = k, score
    if best is None:
        return False
    scenes.insert(best, sc)
    return True


def _fill(chapters, index, cfg, speech, target_s, preferred, vlog=None):
    """Top up short chapters with extra, well-spaced B-roll segments from unused footage.

    Clean (non-shaky) and preferred-tag clips go first; windows nearest a clip's center win.
    Each pass takes at most one segment per clip, so shots from one clip are spread apart.
    vlog={"ratio", "cap"}: B-roll is limited to (1-ratio) of the chapter, never contains usable
    speech, and is interleaved between spoken passages with runs <= cap.
    """
    used = _used(chapters)
    clips = [(cid, c) for cid, c in index["clips"].items()
             if "duration" in c and not SKIP_FLAGS & set(c.get("flags", []))]
    clips.sort(key=lambda x: (bool(SHAKY_FLAGS & set(x[1].get("flags", []))),
                              -len(set(x[1].get("tags", [])) & preferred)))

    def pick(cid, c):
        dur = c["duration"]
        shaky = bool(SHAKY_FLAGS & set(c.get("flags", [])))
        seg = min(cfg["max_shaky_clip_seconds"] if shaky else FILL_SEG_S, dur)
        starts = [i * (seg + FILL_GAP_S) for i in range(int(dur // (seg + FILL_GAP_S)) + 1)
                  if i * (seg + FILL_GAP_S) + seg <= dur + 1e-6] or [0.0]
        starts.sort(key=lambda t: abs(t + seg / 2 - dur / 2))
        segs = speech.get(cid, [])
        for t in starts:
            a, b = t, min(dur, t + seg)
            if vlog and _overlap(a, b, segs):
                continue  # never hide usable speech under muted B-roll
            a, b = _snap(a, b, segs, "b_roll")
            if b - a < cfg["min_broll_duration_sec"]:
                continue
            if any(a < e + FILL_GAP_S and b > u - FILL_GAP_S for u, e in used.get(cid, [])):
                continue
            return a, b
        return None

    for ch in chapters:
        speech_s = _secs(ch["scenes"], "a_roll")
        goal = min(target_s, speech_s / vlog["ratio"]) if vlog and speech_s else target_s
        total = _secs(ch["scenes"])
        while total < goal:
            added = False
            for cid, c in clips:
                if total >= goal:
                    break
                w = pick(cid, c)
                if not w:
                    continue
                sc = {"scene_id": "", "clip_id": cid, "start": round(w[0], 2),
                      "end": round(w[1], 2), "role": "b_roll", "tags": c.get("tags", []),
                      "reason": "duration fill"}
                if vlog and speech_s:
                    if not _insert_broll(ch["scenes"], sc, vlog["cap"]):
                        continue
                else:
                    ch["scenes"].append(sc)
                used.setdefault(cid, []).append(w)
                total += w[1] - w[0]
                added = True
            if not added:
                break


def _outro(chapters, index, speech, cfg, preferred):
    """End the last chapter on a closing spoken line or the strongest non-shaky visual."""
    if not chapters or not chapters[-1]["scenes"]:
        return None
    ch = chapters[-1]
    scenes = ch["scenes"]
    clean = lambda cid: not SHAKY_FLAGS & set(index["clips"].get(cid, {}).get("flags", []))
    last = scenes[-1]
    if last["role"] == "a_roll" or (last["role"] == "b_roll" and clean(last["clip_id"])):
        last["reason"] = (last.get("reason") or "") + " | outro"
        return "kept"
    used = _used(chapters)
    a_idx = [i for i, s in enumerate(scenes) if s["role"] == "a_roll"]
    if a_idx:  # spoken closing: the final unused words of the talking clip, 10-15 s
        cid = scenes[a_idx[-1]]["clip_id"]
        after = scenes[a_idx[-1]]["end"]
        free = [g for g in speech.get(cid, []) if g["start"] >= after
                and not any(g["start"] < e and g["end"] > b for b, e in used.get(cid, []))]
        tail = []
        for g in reversed(free):
            if tail and (tail[0]["start"] - g["end"] > BLOCK_GAP_S
                         or tail[-1]["end"] - g["start"] > OUTRO_S[1]):
                break
            tail.insert(0, g)
            if tail[-1]["end"] - tail[0]["start"] >= OUTRO_S[0]:
                break
        if tail and tail[-1]["end"] - tail[0]["start"] >= MIN_BLOCK_S:
            scenes.append({"scene_id": "", "clip_id": cid, "start": round(tail[0]["start"], 2),
                           "end": round(tail[-1]["end"], 2), "role": "a_roll",
                           "tags": index["clips"][cid].get("tags", []),
                           "reason": "outro: closing line"})
            return "closing line"
        # otherwise end on the last spoken line: move trailing B-roll before it
        trailing = scenes[a_idx[-1] + 1:]
        del scenes[a_idx[-1] + 1:]
        scenes[a_idx[-1]:a_idx[-1]] = trailing
        scenes[-1]["reason"] = (scenes[-1].get("reason") or "") + " | outro"
        return "last line"
    best = None  # no speech: strongest clean visual (preferred tags, longest clip)
    for cid, c in index["clips"].items():
        if "duration" not in c or SKIP_FLAGS & set(c.get("flags", [])) or not clean(cid):
            continue
        seg = min(OUTRO_S[0] + 2, c["duration"])
        a = max(0.0, c["duration"] / 2 - seg / 2)
        b = a + seg
        if seg < MIN_BLOCK_S or _overlap(a, b, speech.get(cid, [])) or any(
                a < e and b > u for u, e in used.get(cid, [])):
            continue
        score = (len(set(c.get("tags", [])) & preferred), c["duration"])
        if best is None or score > best[0]:
            best = (score, cid, a, b)
    if best:
        _, cid, a, b = best
        scenes.append({"scene_id": "", "clip_id": cid, "start": round(a, 2), "end": round(b, 2),
                       "role": "b_roll", "tags": index["clips"][cid].get("tags", []),
                       "reason": "outro: strongest visual"})
        return "visual"
    return None


def _tighten_speech(chapters, speech, cfg):
    """Cut dead air: split an a_roll scene wherever consecutive sentences are separated by more
    than max_speech_gap_sec, keeping only the speech spans (padding is re-added by _pad_speech).
    A cut is skipped if it would leave a piece shorter than min_scene_duration_sec (no micro-cuts:
    a short line keeps its pause and stays attached to its neighbour)."""
    gap, min_piece = cfg["max_speech_gap_sec"], cfg["min_scene_duration_sec"]
    trimmed = 0.0
    for ch in chapters:
        out = []
        for s in ch["scenes"]:
            segs = sorted((g for g in speech.get(s["clip_id"], [])
                           if g["start"] >= s["start"] - 1e-6 and g["end"] <= s["end"] + 1e-6),
                          key=lambda g: g["start"]) if s["role"] == "a_roll" else []
            if len(segs) < 2:
                out.append(s)
                continue
            pieces, cur = [], [segs[0]["start"], segs[0]["end"]]
            room = max(gap, ACTIVITY_GAP_S) if s.get("pauses") else gap   # doing something is no dead air
            for g in segs[1:]:
                if g["start"] - cur[1] > room and cur[1] - cur[0] >= min_piece:
                    pieces.append(cur)
                    cur = [g["start"], g["end"]]
                else:
                    cur[1] = max(cur[1], g["end"])
            pieces.append(cur)
            if len(pieces) > 1 and pieces[-1][1] - pieces[-1][0] < min_piece:
                last = pieces.pop()  # too short to stand alone: keep its gap
                pieces[-1][1] = last[1]
            for a, b in pieces:
                out.append({**s, "start": round(a, 2), "end": round(b, 2)})
            trimmed += (s["end"] - s["start"]) - sum(b - a for a, b in pieces)
        ch["scenes"] = out
    return trimmed


def _pad_speech(chapters, index, cfg, speech):
    """Grow a_roll by the pad margins so sentence endings breathe; never past the clip bounds,
    into another scene's footage of the same clip or into a sentence that is not in the cut. The final line gets fade-out room."""
    final = chapters[-1]["scenes"][-1] if chapters and chapters[-1]["scenes"] else None
    every = [s for ch in chapters for s in ch["scenes"]]
    for s in every:
        if s["role"] != "a_roll":
            continue
        others = [(o["start"], o["end"]) for o in every
                  if o is not s and o["clip_id"] == s["clip_id"]]
        others += [(g["start"], g["end"]) for g in speech.get(s["clip_id"], [])]
        lo = max([e for b, e in others if e <= s["start"]] + [0.0])
        hi = min([b for b, e in others if b >= s["end"]] + [index["clips"][s["clip_id"]]["duration"]])
        after = max(cfg["speech_pad_after_sec"], OUTRO_TAIL_S) if s is final else cfg["speech_pad_after_sec"]
        s["start"] = round(max(lo, s["start"] - cfg["speech_pad_before_sec"]), 2)
        s["end"] = round(min(hi, s["end"] + after), 2)


BEAT_PULL_S = 2.0   # a song with a long quiet start must not stretch a shot up to its first beat


def _snap_to_beats(chapters, index, grids, offset, floor=MIN_SCENE_S, speech=None):
    """Retime B-roll ends so cuts land on beats (timeline = chapter start, music starts there;
    each chapter snaps to the beats of its own playlist track). A shot never snaps below
    `floor`: a micro shot is extended to the next beat past the floor (within free footage)."""
    used, speech = _used(chapters), speech or {}
    for n, ch in enumerate(chapters):
        beats = grids[n % len(grids)]
        t = offset if n == 0 else 0.0
        for s in ch["scenes"]:
            if s["role"] == "b_roll":
                nxt = [b for b, e in used.get(s["clip_id"], []) if b >= s["end"]]
                nxt += [g["start"] for g in speech.get(s["clip_id"], []) if g["start"] >= s["end"]]
                limit = min(nxt + [index["clips"][s["clip_id"]]["duration"]])
                room = limit - s["start"]
                want = t + max(s["end"] - s["start"], floor)
                cands = [b for b in beats if floor <= b - t <= room and abs(b - want) <= BEAT_PULL_S]
                if cands:
                    s["end"] = round(s["start"] + min(cands, key=lambda b: abs(b - want)) - t, 2)
                elif s["end"] - s["start"] < floor <= room:
                    s["end"] = round(s["start"] + floor, 2)
            t += s["end"] - s["start"]


# ---------------------------------------------------------------- B-roll types -------------
def _broll_blocks(scenes):
    """[(i0, i1)] index ranges of consecutive b_roll scenes."""
    out, i = [], 0
    while i < len(scenes):
        if scenes[i]["role"] != "b_roll":
            i += 1
            continue
        j = i
        while j < len(scenes) and scenes[j]["role"] == "b_roll":
            j += 1
        out.append((i, j))
        i = j
    return out


def _cap_block(block, cap, floor=MIN_SCENE_S):
    """Trim a B-roll block to cap seconds (no kept piece shorter than floor).
    Returns (kept scenes, leftover footage scenes)."""
    kept, left, room = [], [], cap
    for s in block:
        length = s["end"] - s["start"]
        if length <= room + 1e-6:
            kept.append(s)
            room -= length
        elif room >= floor:
            cut = round(s["start"] + room, 2)
            kept.append({**s, "end": cut})
            left.append({**s, "start": cut})
            room = 0.0
        else:
            left.append(s)
    return kept, left


def _overlay_slots(t0, length, cuts, head, d):
    """Timeline starts of cutaways in a talking run [t0, t0+length] so no on-camera stretch
    exceeds `head`; each slot hides a nearby jump cut (`cuts`) when possible and never leaves
    a sliver (< OVERLAY_PIECE_S) on either side of a cut."""
    if length <= head or length < d + 2 * OVERLAY_EDGE_S:
        return []
    n = math.ceil((length - head) / (head + d))
    stretch = (length - n * d) / (n + 1)
    lo_all, hi_all = t0 + OVERLAY_EDGE_S, t0 + length - OVERLAY_EDGE_S - d
    slots, prev_end = [], t0
    for k in range(n):
        p = t0 + (k + 1) * stretch + k * d
        near = [c for c in cuts if abs(c - (p + d / 2)) <= JUMP_SNAP_S]
        if near:  # center the cutaway on the jump cut
            p = min(near, key=lambda c: abs(c - (p + d / 2))) - d / 2
        p = _dodge_cuts(p, d, cuts)
        p = min(max(p, lo_all, prev_end + OVERLAY_EDGE_S), hi_all)
        if p < prev_end + OVERLAY_EDGE_S - 1e-6:
            continue
        slots.append(p)
        prev_end = p + d
    return slots


def _dodge_cuts(p, d, cuts):
    """Shift a cutaway [p, p+d] so no jump cut leaves a sliver (< OVERLAY_PIECE_S) on one side."""
    for c in cuts:
        if p < c < p + d:
            if c - p < OVERLAY_PIECE_S:
                p = c
            elif p + d - c < OVERLAY_PIECE_S:
                p = c - d
    return p


def _take_supply(supply, at, d, min_s=OVERLAY_MIN_S, only=None):
    """Cutaway footage from folded B-roll placed closest to timeline position `at`
    (only: restrict to these clip ids, e.g. footage matching a spoken topic)."""
    ok = [s for s in supply if s["end"] - s["start"] >= min_s
          and (only is None or s["clip_id"] in only)]
    if not ok:
        return None
    s = min(ok, key=lambda s: abs(s["anchor"] - at))
    dur = round(min(d, s["end"] - s["start"]), 2)
    src = (s["clip_id"], s["start"], dur, s["tags"])
    s["start"] = round(s["start"] + dur, 2)
    return src


def _pool_window(index, speech, busy, d, ctx_tags, preferred, order, near_cid, only=None):
    """Unused, speech-free cutaway footage from the rest of the folder, ranked by clean
    footage, tag match with the talking clip / mode, then recording-order proximity."""
    best = None
    for cid, c in index["clips"].items():
        if "duration" not in c or SKIP_FLAGS & set(c.get("flags", [])) or speech.get(cid) \
                or c["duration"] < d or (only is not None and cid not in only):
            continue
        dur, step = c["duration"], d + FILL_GAP_S
        used = busy.get(cid, [])
        # regular steps, and right after / before what is already used
        starts = sorted((a for a in [*(i * step for i in range(int((dur - d) // step) + 1)),
                                     *(e + FILL_GAP_S for _, e in used), *(b - FILL_GAP_S - d for b, _ in used)]
                         if 0 <= a <= dur - d),
                        key=lambda t: abs(t + d / 2 - dur / 2))
        win = next((a for a in starts if not any(a < e + FILL_GAP_S and a + d > b - FILL_GAP_S
                                                 for b, e in used)), None)
        if win is None:
            continue
        tags = set(c.get("tags", []))
        score = (not SHAKY_FLAGS & set(c.get("flags", [])), len(tags & (ctx_tags | preferred)),
                 -abs(order.get(cid, 0) - order.get(near_cid, 0)))
        if best is None or score > best[0]:
            best = (score, (cid, round(win, 2), round(d, 2), c.get("tags", [])))
    return best[1] if best else None


def _attach_overlay(run, starts, p, src, topic=None):
    """Split one cutaway across the run's scenes (a jump cut inside it stays hidden)."""
    cid, clip_start, dur, tags = src
    for s, t0 in zip(run, starts):
        t1 = t0 + s["end"] - s["start"]
        a, b = max(p, t0), min(p + dur, t1)
        if b - a < 0.05:
            continue
        o = {"clip_id": cid, "clip_start": round(clip_start + a - p, 2),
             "offset_sec": round(a - t0, 2), "duration": round(b - a, 2), "tags": tags}
        if topic:
            o["topic"] = topic
        s.setdefault("overlays", []).append(o)


def _moment_window(index, speech, busy, d, pid):
    """The footage of one moment ("clip@second", visual_notes), or None when it is spoken over or already used."""
    cid, at = visual_notes.split_id(pid)
    clip = index["clips"][cid]
    a = visual_notes.window(clip, at, d)
    taken = [*busy.get(cid, []), *((g["start"], g["end"]) for g in speech.get(cid, []))]
    if clip["duration"] < d or any(a < e and a + d > b for b, e in taken):
        return None
    return cid, a, round(d, 2), clip.get("tags", [])


def _place_story_shots(chapters, index, speech, cfg):
    """Cutaways the story asked for (`shots` of a scene: [[second in the clip, clip id]]), and only
    those: a shot that would cover a reaction, a run's edge or another cutaway is left out."""
    d, placed, skipped = max(STORY_SHOT_S, cfg["overlay_sec"], cfg["min_broll_duration_sec"]), 0, 0
    order = {cid: i for i, cid in enumerate(_recorded(index))}
    for ch in chapters:
        sc, i, t = ch["scenes"], 0, 0.0
        while i < len(sc):
            if sc[i]["role"] != "a_roll":
                t += sc[i]["end"] - sc[i]["start"]
                i += 1
                continue
            j, run, starts, end = i, [], [], t
            while j < len(sc) and sc[j]["role"] == "a_roll":
                run.append(sc[j])
                starts.append(end)
                end += sc[j]["end"] - sc[j]["start"]
                j += 1
            want = {(t0 + at - s["start"], cid) for s, t0 in zip(run, starts)
                    for at, cid in s.get("shots", []) if s["start"] - 1.0 <= at < s["end"]}
            slots, free = [], t + OVERLAY_EDGE_S
            for p, cid in sorted(want):
                p = _dodge_cuts(max(p, t + OVERLAY_EDGE_S), d, starts[1:])
                if free <= p <= end - OVERLAY_EDGE_S - d:
                    slots.append((p, cid, False))
                    free = p + d + OVERLAY_EDGE_S
                else:
                    skipped += 1
            zones = _reaction_zones(run, starts, index, cfg["reaction_buffer_sec"])
            slots, _, lost = _avoid_reactions(slots, zones, t, end, d, starts[1:])
            skipped += lost
            for p, cid, _ in slots:
                src = _moment_window(index, speech, _used(chapters), d, cid) if "@" in cid else \
                    _pool_window(index, speech, _used(chapters), d, set(), set(), order, cid, {cid})
                if src:
                    _attach_overlay(run, starts, p, src)
                    placed += 1
                else:
                    skipped += 1
            i, t = j, end
        for s in sc:
            s.pop("shots", None)
            s.pop("pauses", None)
    return placed, skipped


def _topic_slots(slots, mentions, t0, t1, cuts, d, head, lex, shown):
    """Steer cutaway slots onto spoken topics. slots = [p]; mentions = [(timeline t, concept)].
    A slot within head/2 of a mention moves onto that sentence; otherwise a new slot is added
    there if it fits between its neighbours. Each concept is steered once per chapter (`shown`).
    Returns sorted [(p, concept or None, extra)]."""
    lo_all, hi_all = t0 + OVERLAY_EDGE_S, t1 - OVERLAY_EDGE_S - d
    out = [[p, None, False] for p in slots]
    for m, k in sorted(mentions):
        if k in shown or k not in lex or hi_all < lo_all:
            continue
        out.sort(key=lambda x: x[0])
        free = [x for x in out if x[1] is None and abs(x[0] + d / 2 - m) <= head / 2]
        target = min(free, key=lambda x: abs(x[0] - m)) if free else None
        others = [x[0] for x in out if x is not target]
        lo = max([lo_all] + [q + d + OVERLAY_EDGE_S for q in others if q <= m])
        hi = min([hi_all] + [q - d - OVERLAY_EDGE_S for q in others if q > m])
        p = _dodge_cuts(m, d, cuts)
        if lo <= hi:
            p = min(max(p, lo), hi)
        elif target is None:
            continue  # no room for an extra cutaway on this sentence
        else:
            p = target[0]  # crowded: keep the slot where it is, still near the mention
        if target is not None:
            target[0], target[1] = p, k
        else:
            out.append([p, k, True])
        shown.add(k)
    return sorted((tuple(x) for x in out), key=lambda x: x[0])


def _arrange_broll(chapters, index, speech, cfg, preferred, lex=None, mentions=None):
    """Split B-roll into the two playbook types (see module doc). Standalone b_roll survives
    only as cold open / location or topic shift / outro (>= TRANSITION_MIN_S, capped); the rest
    becomes cutaway footage overlaid on long talking runs near where it was placed, topped up
    from unused folder footage. Chapters without speech (montages) are left untouched.
    Topic-to-visual: cutaways are steered onto sentences that name a tagged subject
    (lex/mentions from _topic_lexicon/_topic_mentions) and filled with matching footage.
    Returns (stats, {concept: {"mentions": n, "cutaways": n}})."""
    floor = cfg["min_broll_duration_sec"]
    head, d = cfg["talking_head_max_sec"], max(cfg["overlay_sec"], floor)
    min_s = max(OVERLAY_MIN_S, floor)
    cap = cfg["max_consecutive_broll_sec"]
    order = {cid: i for i, cid in enumerate(_recorded(index))}
    stats, lex, mentions = Counter(), lex or {}, mentions or {}
    topics = {}
    for n, ch in enumerate(chapters):
        shown = set()
        sc = ch["scenes"]
        a_idx = [i for i, s in enumerate(sc) if s["role"] == "a_roll"]
        if not a_idx:
            continue
        keep, folded, since, prev = {}, [], 0.0, 0  # a chapter start is itself a shift
        for i0, i1 in _broll_blocks(sc):
            since += _secs(sc[prev:i0], "a_roll")
            prev = i1
            if i0 < a_idx[0]:
                kind, lim = ("cold open", COLD_OPEN_S) if n == 0 else ("location shift", cap)
            elif i0 > a_idx[-1]:
                kind, lim = ("outro", OUTRO_S[1]) if n == len(chapters) - 1 else ("topic shift", cap)
            else:
                p, q = sc[i0 - 1], sc[i1]
                jump = p["clip_id"] != q["clip_id"] or abs(q["start"] - p["end"]) >= TOPIC_JUMP_S
                kind, lim = ("topic shift", cap) if jump and since >= TRANSITION_SPACING_S \
                    else (None, 0)
            kept, left = _cap_block(sc[i0:i1], lim, floor) if kind else ([], sc[i0:i1])
            if kind and _secs(kept) >= TRANSITION_MIN_S:
                for s in kept:
                    s["reason"] = f"{s.get('reason') or ''} | musical b-roll: {kind}".lstrip(" |")
                keep[i0] = kept
                stats[kind] += 1
                since = 0.0
            else:
                left = sc[i0:i1]
            folded += [(i0, s) for s in left]
        opener = []
        if not any(i0 < a_idx[0] for i0 in keep):  # every chapter opens on a shift: use the
            spare = [(i0, s) for i0, s in folded    # earliest folded shot as its musical opener
                     if s["end"] - s["start"] >= TRANSITION_MIN_S]
            if spare:
                i0, s = spare[0]
                opener, left = _cap_block([s], COLD_OPEN_S if n == 0 else cap, floor)
                folded.remove((i0, s))
                folded += [(i0, x) for x in left]
                opener[0]["reason"] = (f"{s.get('reason') or ''} | musical b-roll: "
                                       f"{'cold open' if n == 0 else 'location shift'}").lstrip(" |")
                stats["cold open" if n == 0 else "location shift"] += 1
        new, anchor_at, i = list(opener), {}, 0
        while i < len(sc):
            if sc[i]["role"] != "b_roll":
                new.append(sc[i])
                i += 1
                continue
            anchor_at[i] = _secs(new)
            new += keep.get(i, [])
            while i < len(sc) and sc[i]["role"] == "b_roll":
                i += 1
        supply = [{"clip_id": s["clip_id"], "start": s["start"], "end": s["end"],
                   "tags": s.get("tags", []), "anchor": anchor_at.get(i0, 0.0)}
                  for i0, s in folded]
        stats["folded"] += len(folded)
        ch["scenes"] = new

        t, i = 0.0, 0
        while i < len(new):
            if new[i]["role"] != "a_roll":
                t += new[i]["end"] - new[i]["start"]
                i += 1
                continue
            j = i
            while j < len(new) and new[j]["role"] == "a_roll":
                j += 1
            run, starts, acc = new[i:j], [], t
            for s in run:
                starts.append(acc)
                acc += s["end"] - s["start"]
            said = []  # (timeline t, concept) of topic sentences spoken in this run
            for s, t0 in zip(run, starts):
                for g in speech.get(s["clip_id"], []):
                    if s["start"] <= g["start"] < s["end"]:
                        for k in mentions.get((s["clip_id"], g["start"]), ()):
                            said.append((t0 + g["start"] - s["start"], k))
                            topics.setdefault(k, Counter())["mentions"] += 1
            slots = _topic_slots(_overlay_slots(t, acc - t, starts[1:], head, d), said, t, acc,
                                 starts[1:], d, head, lex, shown)
            zones = _reaction_zones(run, starts, index, cfg["reaction_buffer_sec"])
            if zones:  # reactions / sign-off stay on camera
                slots, mv, dr = _avoid_reactions(slots, zones, t, acc, d, starts[1:])
                stats["reaction zones"] += len(zones)
                stats["reaction shifted"] += mv
                stats["reaction skipped"] += dr

            def pool(p, only=None):  # nearest to the clip on screen at timeline position p
                near = run[max(0, sum(t0 <= p for t0 in starts) - 1)]["clip_id"]
                busy = _used(chapters)
                for s in supply:
                    busy.setdefault(s["clip_id"], []).append((s["start"], s["end"]))
                return _pool_window(index, speech, busy, d, set(run[0].get("tags", [])),
                                    preferred, order, near, only)

            for p, k, extra in slots:
                src = None
                if k:  # matching footage first: folded supply, then the folder
                    src = _take_supply(supply, p, d, min_s, lex[k][1]) or pool(p, lex[k][1])
                    if src:
                        topics[k]["cutaways"] += 1
                    elif extra:
                        continue  # the extra slot only existed for this topic
                    else:
                        k = None
                if not src:
                    src = _take_supply(supply, p, d, min_s) or pool(p)
                if src:
                    _attach_overlay(run, starts, p, src, k)
                    stats["overlays"] += 1
                else:
                    stats["no footage"] += 1
            t, i = acc, j
    stats["topic cutaways"] = sum(v["cutaways"] for v in topics.values())
    for key in ("reaction zones", "reaction shifted", "reaction skipped"):
        stats[key] += 0
    return stats, {k: dict(v) for k, v in topics.items()}


# ---------------------------------------------------------------- story --------------------
DIRECTOR_NOTE = """

THE CREATOR'S NOTE FOR THIS VIDEO, in their own words:
{note}
Do what it asks where the footage allows it, even where a wish above (length, subject, what to keep or leave out) says
otherwise. It never changes the form of the answer, the ids or the numbers. Never invent footage for it."""


def _tell_story(provider, settings, index, speech, workspace, cfg, channel_dna, minutes, episodes):
    """(raw plan, story report, {"model", "wanted"}) from blocks/story_planner.py. The notes and the
    last checks are easy and go to the everyday model; building the story goes to the stronger one."""
    from providers import get_vision_provider
    wanted = settings.get("ai", {}).get("gemini_story_model") or STORY_MODEL
    info = {"model": wanted, "wanted": wanted}

    note = str((settings.get("ai_director") or {}).get("director_note") or "").strip()
    if note:
        print("[ai_director] the creator's note goes to the AI")

    def ask(prompt, schema, step):
        if note and step != "notes":   # the notes are cached for every later draft: they stay neutral
            prompt += DIRECTOR_NOTE.format(note=note)
        data, model = provider.ask_json(prompt, schema, [wanted] if step != "notes" else None)
        if step == "story":
            info["model"] = model
        return data

    language = "Turkish" if settings.get("general", {}).get("language") == "tr" else "English"
    eyes = lambda: get_vision_provider(settings, provider)
    raw, report = story_planner.plan(
        index, speech, ask, workspace, language=language,
        length_text=f"about {minutes[0]}-{minutes[1]} minutes for {'all episodes together' if episodes else 'the episode'}.",
        episodes_text=f"1 to {episodes[1]} episodes, only as many as the material carries." if episodes else "exactly one episode.",
        channel=channel_dna, skip_flags=SKIP_FLAGS, min_minutes=minutes[0],
        look=lambda cids: visual_notes.look(eyes, index, cids, workspace, language))
    return raw, report, info


# ---------------------------------------------------------------- key shots ----------------
def _key_window(cid, clip, length, floor, chapters, speech):
    """Best window of a starred clip: `length` s (or shorter, down to floor) not over usable
    speech or footage already used as a_roll, nearest the clip's centre. (a, b) or None."""
    dur = clip["duration"]
    busy = [(s["start"], s["end"]) for ch in chapters for s in ch["scenes"]
            if s["clip_id"] == cid and s["role"] != "b_roll"]
    busy += [(g["start"], g["end"]) for g in speech.get(cid, [])]
    for want in sorted({min(length, dur), max(floor, min(length, dur) / 2), floor},
                       reverse=True):
        if want < floor - 1e-6 or want > dur + 1e-6:
            continue
        starts = sorted((i * 0.5 for i in range(int((dur - want) / 0.5) + 1)),
                        key=lambda a: abs(a + want / 2 - dur / 2))
        for a in starts:
            if not any(a < e and a + want > b for b, e in busy):
                return round(a, 2), round(min(dur, a + want), 2)
    return None


def _release(cid, a, b, chapters):
    """Free [a, b] of a clip for a key shot: drop B-roll scenes / cutaways that use it."""
    for ch in chapters:
        ch["scenes"] = [s for s in ch["scenes"] if not (
            s["clip_id"] == cid and s["role"] == "b_roll" and s["start"] < b and s["end"] > a)]
        for s in ch["scenes"]:
            if s.get("overlays"):
                s["overlays"] = [o for o in s["overlays"] if not (
                    o["clip_id"] == cid and o["clip_start"] < b
                    and o["clip_start"] + o["duration"] > a)]


def _place_key_shots(chapters, index, speech, cfg, shots):
    """Place user-starred Key Shots as protected standalone B-roll (`key_shot` marks them so
    QA never prunes them). shots = [(clip_id, placement, why)]; placement "hook" opens the
    first chapter (cold open), "outro" ends the story, "auto" is the climax hero shot right
    before the final closing line. Returns a report [{clip_id, placement, status}]."""
    report, floor = [], cfg["min_broll_duration_sec"]
    if not chapters:
        return [{"clip_id": c, "placement": p, "status": "skipped: empty plan"} for c, p, _ in shots]
    hooks = 0
    for cid, where, why in shots:
        clip = index["clips"][cid]
        entry = {"clip_id": cid, "placement": where, "status": ""}
        if why:
            entry["why"] = why
        report.append(entry)
        if SKIP_FLAGS & set(clip.get("flags", [])) or "duration" not in clip:
            entry["status"] = "skipped: unusable clip (" + ", ".join(clip.get("flags", [])) + ")"
            continue
        if speech.get(cid) and any(s["clip_id"] == cid and s["role"] == "a_roll"
                                   for ch in chapters for s in ch["scenes"]):
            entry["status"] = "in story (spoken a_roll)"
            continue
        win = _key_window(cid, clip, KEY_HOOK_S if where == "hook" else KEY_HERO_S, floor,
                          chapters, speech)
        if not win:
            entry["status"] = f"skipped: no free window >= {floor:g}s"
            continue
        _release(cid, *win, chapters)
        sc = {"scene_id": "", "clip_id": cid, "start": win[0], "end": win[1], "role": "b_roll",
              "tags": clip.get("tags", []), "key_shot": where,
              "reason": f"key shot: {where}{' (' + why + ')' if why else ''}"}
        if where == "hook":
            chapters[0]["scenes"].insert(hooks, sc)
            hooks += 1
        elif where == "outro":
            chapters[-1]["scenes"].append(sc)
        else:
            scenes = chapters[-1]["scenes"]
            a_idx = [i for i, s in enumerate(scenes) if s["role"] == "a_roll"]
            beat = [i for i, s in enumerate(scenes) if s.get("final_beat")]
            outro_ks = [i for i, s in enumerate(scenes) if s.get("key_shot") == "outro"]
            # climax hero shot right BEFORE the whole final beat, never inside it
            pos = beat[0] if beat else a_idx[-1] if a_idx else \
                outro_ks[0] if outro_ks else len(scenes)
            scenes.insert(pos, sc)
        entry["status"] = "placed"
    return report


# ---------------------------------------------------------------- narrative rules ----------
def _cue(text, cues):
    """First cue (phrase, prefix-matched on word starts) found in _norm()-ed text, or None."""
    return next((c for c in cues if re.search(r"(?<!\w)" + re.escape(_norm(c)), text)), None)


def _sentences(s, segs):
    """Speech segments that belong to scene s (start inside its range), in order."""
    return sorted((g for g in segs if s["start"] - OPENING_SNAP_S <= g["start"] < s["end"]),
                  key=lambda g: g["start"])


def _continuation(text):
    """The discourse marker a sentence opens with ("evet", "so"...), or None."""
    t = _norm(text)
    return next((m for m in CONTINUATION_MARKERS if t == m or t.startswith(m + " ")), None)


def _preserve_openings(chapters, speech, cfg):
    """Opening-context rule: a kept a_roll scene that starts with a continuation marker gets the
    unused setup sentence right before it (same clip, gap <= opening_lookback_sec, nothing kept
    in between). Small gaps pull clip start back; a longer pause becomes a separate setup scene
    (no dead air). Otherwise the scene is flagged. Returns a report dict."""
    look, gap_max = cfg["opening_lookback_sec"], cfg["max_speech_gap_sec"]
    floor = max(MIN_SCENE_S, cfg["min_scene_duration_sec"] - cfg["speech_pad_before_sec"]
                - cfg["speech_pad_after_sec"])
    rep = {"pulled_back": 0, "setup_inserted": 0, "flagged": []}
    for ch in chapters:
        prev, i = None, 0
        while i < len(ch["scenes"]):
            s = ch["scenes"][i]
            i += 1
            if s["role"] != "a_roll":
                continue
            segs = speech.get(s["clip_id"], [])
            first = (_sentences(s, segs) or [None])[0]
            marker = first and _continuation(first.get("text", ""))
            p, prev = prev, s
            if not marker:
                continue
            setup = max((g for g in segs if g["end"] <= first["start"] + 1e-6),
                        key=lambda g: g["end"], default=None)
            if p is not None and p["clip_id"] == s["clip_id"] and setup \
                    and p["start"] - 1e-6 <= setup["start"] and p["end"] >= setup["end"] - 1e-6:
                continue  # the setup is already on screen right before this scene
            why = None
            if not setup or first["start"] - setup["end"] > look:
                why = f"no setup sentence within {look:g}s"
            else:
                gap = first["start"] - setup["end"]
                joined = gap <= gap_max or setup["end"] - setup["start"] < floor
                lo, hi = setup["start"], (s["start"] if joined else setup["end"])
                if any(lo < e - 1e-6 and hi > b + 1e-6 for b, e in
                       _used(chapters).get(s["clip_id"], []) if (b, e) != (s["start"], s["end"])):
                    why = "setup sentence already used elsewhere"
                elif joined:
                    s["start"] = round(lo, 2)
                    rep["pulled_back"] += 1
                    s["reason"] = f"{s.get('reason') or ''} | opening context: pulled back " \
                                  f"to setup ('{marker}...')".lstrip(" |")
                else:
                    ch["scenes"].insert(i - 1, {
                        **{k: v for k, v in s.items() if k != "overlays"},
                        "scene_id": "", "start": round(lo, 2), "end": round(hi, 2),
                        "reason": f"opening context: setup for '{marker}...'"})
                    i += 1
                    rep["setup_inserted"] += 1
            if why:
                s["reason"] = f"{s.get('reason') or ''} | starts mid-topic ('{marker}...'): " \
                              f"{why}".lstrip(" |")
                rep["flagged"].append({"clip_id": s["clip_id"], "start": s["start"],
                                       "marker": marker, "why": why})
    return rep


def _expressive(text):
    """'full' (laugh / scream / reaction burst), 'tail' (a long line ending in '!') or None."""
    raw = str(text)
    if REACTION_TAG_RE.search(raw.casefold()) or REACTION_RE.search(_norm(raw)):
        return "full"
    return "tail" if "!" in raw else None


def _reaction_zones(run, starts, index, buf):
    """No-cutaway zones (timeline seconds) of a talking run: every expressive transcript moment
    (raw transcript, so short bursts dropped from usable speech still count) +- buf, plus the
    closing sentence of the final beat (the sign-off stays on camera)."""
    zones = []
    for s, t0 in zip(run, starts):
        segs = index["clips"].get(s["clip_id"], {}).get("transcript_segments", [])
        for g in segs:
            a, b = max(g["start"], s["start"]), min(g["end"], s["end"])
            if b <= a:
                continue
            kind = _expressive(g.get("text", ""))
            if kind == "tail" and g["end"] - g["start"] > REACTION_LONG_S:
                a = max(a, g["end"] - REACTION_TAIL_S)
            if kind:
                zones.append((t0 + a - s["start"] - buf, t0 + b - s["start"] + buf))
        if s.get("final_beat") and s is run[-1]:
            said = [g for g in segs if s["start"] <= g["start"] < s["end"]]
            if said:
                g = max(said, key=lambda g: g["start"])
                zones.append((t0 + g["start"] - s["start"] - buf, t0 + s["end"] - s["start"]))
    return zones


def _avoid_reactions(slots, zones, t0, t1, d, cuts, max_shift=REACTION_SHIFT_S):
    """Move cutaway slots [(p, concept, extra)] off reaction zones (to the nearest free spot
    within max_shift that respects run edges, other slots and jump-cut slivers) or drop them.
    Returns (slots, moved, dropped)."""
    lo, hi = t0 + OVERLAY_EDGE_S, t1 - OVERLAY_EDGE_S - d
    hit = lambda q: any(q < z1 and q + d > z0 for z0, z1 in zones)
    cur = [list(x) for x in slots]
    moved = dropped = 0
    for x in sorted(cur, key=lambda x: x[0]):
        if not hit(x[0]):
            continue
        others = [y[0] for y in cur if y is not x]
        cands = sorted({z1 for _, z1 in zones} | {z0 - d for z0, _ in zones},
                       key=lambda q: abs(q - x[0]))
        for q in cands:
            q = _dodge_cuts(q, d, cuts)
            if abs(q - x[0]) <= max_shift and lo - 1e-6 <= q <= hi + 1e-6 and not hit(q) \
                    and all(abs(q - o) >= d + OVERLAY_EDGE_S - 1e-6 for o in others):
                x[0] = q
                moved += 1
                break
        else:
            cur.remove(x)
            dropped += 1
    return sorted((tuple(x) for x in cur), key=lambda x: x[0]), moved, dropped


def _closing_kind(text, raw=""):
    """How a sentence closes a story: farewell / takeaway / verdict / laugh, else None."""
    t = _norm(text)
    for kind, cues in CLOSING_CUES.items():
        if _cue(t, cues):
            return kind
    return "laugh" if _expressive(raw or text) == "full" else None


def _strip_early_farewells(chapters, speech, cfg):
    """0-token guard for "farewells only at the very end" (the AI may ignore the prompt rule):
    sign-off sentences (FAREWELL_CUES) are cut out of every a_roll scene except the last spoken
    scene of the last chapter, where the final beat may still end on one. A scene is split
    around the sentence; leftover pieces too short or without other speech are dropped.
    Returns [{"chapter_id", "clip_id", "text"}] of the removed sentences."""
    floor = max(MIN_SCENE_S, cfg["min_scene_duration_sec"] - cfg["speech_pad_before_sec"]
                - cfg["speech_pad_after_sec"])  # padding is added later
    last = next((s for s in reversed(chapters[-1]["scenes"]) if s["role"] == "a_roll"),
                None) if chapters else None
    removed = []
    for ch in chapters:
        out = []
        for s in ch["scenes"]:
            segs = [g for g in speech.get(s["clip_id"], [])
                    if g["end"] > s["start"] + 1e-6 and g["start"] < s["end"] - 1e-6] \
                if s["role"] == "a_roll" and s is not last else []
            bye = sorted((g for g in segs if _cue(_norm(g.get("text", "")), FAREWELL_CUES)),
                         key=lambda g: g["start"])
            if not bye:
                out.append(s)
                continue
            rest = [g for g in segs if g not in bye]
            pieces, cur = [], s["start"]
            for g in bye:
                if g["start"] > cur:
                    pieces.append((cur, g["start"]))
                cur = max(cur, g["end"])
                removed.append({"chapter_id": ch.get("chapter_id"), "clip_id": s["clip_id"],
                                "text": g.get("text", "").strip()[:80]})
            if s["end"] > cur:
                pieces.append((cur, s["end"]))
            for a, b in pieces:
                if b - a >= floor - 1e-6 and _overlap(a, b, rest) > 0:
                    out.append({**s, "start": round(a, 2), "end": round(b, 2)})
        ch["scenes"] = out
    return removed


def _final_beat(chapters, index, speech, cfg, _drops=0):
    """Final-beat rule on the last chapter's last spoken scene: it must end on a wrap-up.
    Repairs, in order: trim the scene back to its last wrap-up sentence; append an unused
    wrap-up passage from later in the same clip; trim trailing tangent sentences (prices,
    numbers) or drop a lone trailing tangent scene. Marks the final beat (`final_beat`) so key shots and cutaways stay outside it.
    Returns a report dict ({"status", "kind", "action", "text"})."""
    if not chapters or not chapters[-1]["scenes"]:
        return {"status": "empty"}
    scenes = chapters[-1]["scenes"]
    floor = max(MIN_SCENE_S, cfg["min_scene_duration_sec"] - cfg["speech_pad_before_sec"]
                - cfg["speech_pad_after_sec"])  # padding is added later
    a_idx = [i for i, s in enumerate(scenes) if s["role"] == "a_roll"]
    if not a_idx:
        return {"status": "visual close"}
    fs = scenes[a_idx[-1]]
    segs = speech.get(fs["clip_id"], [])
    said = _sentences(fs, segs)
    if not said:
        return {"status": "no transcript"}
    text = lambda g: g.get("text", "")
    kind, action = _closing_kind(text(said[-1])), "kept"
    if not kind:
        wraps = [j for j, g in enumerate(said[:-1]) if _closing_kind(text(g))
                 and g["end"] - said[0]["start"] >= floor
                 and fs["end"] - g["end"] <= FINAL_TRIM_MAX_S]
        if wraps:  # 1) end on the last wrap-up sentence already inside the scene
            j = wraps[-1]
            fs["end"], kind, action = round(said[j]["end"], 2), _closing_kind(text(said[j])), \
                f"trimmed {len(said) - j - 1} trailing sentence(s)"
            said = said[:j + 1]
    if not kind:  # 2) an unused wrap-up later in the same clip
        used = _used(chapters).get(fs["clip_id"], [])
        free = [g for g in segs if g["start"] >= fs["end"] - 1e-6
                and not any(g["start"] < e and g["end"] > b for b, e in used)]
        w = next((g for g in reversed(free) if _closing_kind(text(g))), None)
        if w:
            block = [w]
            for g in reversed([g for g in free if g["end"] <= w["start"] + 1e-6]):
                if block[0]["start"] - g["end"] > BLOCK_GAP_S \
                        or w["end"] - g["start"] > OUTRO_S[1]:
                    break
                block.insert(0, g)
            if w["end"] - block[0]["start"] >= floor:
                fs = {**{k: v for k, v in fs.items() if k != "overlays"}, "scene_id": "",
                      "start": round(block[0]["start"], 2), "end": round(w["end"], 2),
                      "reason": "final beat: wrap-up line"}
                scenes.insert(a_idx[-1] + 1, fs)
                a_idx.append(a_idx[-1] + 1)
                kind, action, said = _closing_kind(text(w)), "appended unused wrap-up", block
    if not kind:  # 3) at least never end on a tangent (prices, numbers)
        cut = 0
        while len(said) > 1 and TANGENT_RE.search(_norm(text(said[-1]))) \
                and said[-2]["end"] - said[0]["start"] >= floor \
                and fs["end"] - said[-2]["end"] <= FINAL_TRIM_MAX_S:
            said.pop()
            cut += 1
        if cut:
            fs["end"], action = round(said[-1]["end"], 2), f"trimmed {cut} tangent sentence(s)"
    tangent = bool(TANGENT_RE.search(_norm(text(said[-1]))))
    if not kind and tangent and len(said) == 1 and len(a_idx) > 1 and _drops < FINAL_DROP_MAX \
            and fs["end"] - fs["start"] <= FINAL_TRIM_MAX_S:
        # 4) a lone tangent line as the very last scene: drop it, judge the line before it
        scenes.remove(fs)
        rep = _final_beat(chapters, index, speech, cfg, _drops + 1)
        rep["action"] = f"dropped trailing tangent scene; {rep.get('action', 'kept')}"
        return rep
    status = "ok" if kind else ("abrupt" if tangent else "neutral")
    # mark the final beat: the last scene plus its own split-off pieces just before it
    k, total = a_idx[-1], fs["end"] - fs["start"]
    beat = [fs]
    while k > 0 and scenes[k - 1]["role"] == "a_roll" \
            and scenes[k - 1]["clip_id"] == fs["clip_id"] \
            and 0 <= beat[0]["start"] - scenes[k - 1]["end"] <= FINAL_PIECE_GAP_S \
            and total + scenes[k - 1]["end"] - scenes[k - 1]["start"] <= FINAL_BEAT_MAX_S:
        k -= 1
        total += scenes[k]["end"] - scenes[k]["start"]
        beat.insert(0, scenes[k])
    for s in beat:
        s["final_beat"] = True
    fs["reason"] = f"{fs.get('reason') or ''} | final beat: {kind or status}".lstrip(" |")
    return {"status": status, "kind": kind, "action": action, "text": text(said[-1])[:80]}


# ---------------------------------------------------------------- QA validator -------------
def _grow(a, b, need, ranges, dur, segs):
    """Grow [a, b] to `need` seconds: later first, then earlier, never into another used range
    of the clip, past its bounds or into a neighbouring sentence. Returns the new (a, b)."""
    hi = min([u for u, e in ranges if u >= b - 1e-6] +
             [g["start"] for g in segs if g["start"] >= b - 1e-6] + [dur])
    lo = max([e for u, e in ranges if e <= a + 1e-6] +
             [g["end"] for g in segs if g["end"] <= a + 1e-6] + [0.0])
    b2 = max(b, min(hi, a + need))
    a2 = min(a, max(lo, b2 - need))
    return round(a2, 2), round(b2, 2)


def _overlay_chains(scenes):
    """Cutaways as seen on screen: pieces of one clip that continue seamlessly across scene
    cuts form one chain. Returns [[(scene, t0, t1, overlay)]] in timeline seconds."""
    chains, t = [], 0.0
    for s in scenes:
        for o in sorted(s.get("overlays", []), key=lambda o: o["offset_sec"]):
            a = t + o["offset_sec"]
            last = chains[-1][-1] if chains else None
            if last and last[3]["clip_id"] == o["clip_id"] and abs(last[2] - a) <= 0.05 and \
                    abs(last[3]["clip_start"] + last[3]["duration"] - o["clip_start"]) <= 0.05:
                chains[-1].append((s, a, a + o["duration"], o))
            else:
                chains.append([(s, a, a + o["duration"], o)])
        t += s["end"] - s["start"]
    return chains


def validate_edit_plan(plan, index, cfg, speech=None, vlog=False):
    """0-token QA: auto-repair broken scenes, enforce audio/B-roll rules, print a summary.

    Repairs: unknown clips / invalid or reused ranges dropped, a_roll never muted, (speech
    modes) muted B-roll hiding speech -> a_roll, B-roll runs trimmed to max_consecutive_broll_sec,
    standalone B-roll blocks too short to carry music dropped (no silent gaps), cutaway overlays
    clamped to their scene and checked for reused footage. Micro-cut floor: a scene shorter than
    min_scene_duration_sec (B-roll: min_broll_duration_sec) is grown into free footage (never
    into another used range or the next sentence) or dropped; a cutaway shorter than
    min_broll_duration_sec on screen is extended within its scene or dropped. User-starred key
    shots (`key_shot`) are never trimmed by the B-roll run cap or dropped as short blocks.
    Returns the plan with a "qa" report attached.
    """
    speech, fixes, cap = speech or {}, [], cfg["max_consecutive_broll_sec"]
    min_b, min_sc = cfg["min_broll_duration_sec"], cfg["min_scene_duration_sec"]
    # a sentence between two others has no room for the padding the planners count on
    min_talk = max(MIN_SCENE_S, min_sc - cfg["speech_pad_before_sec"] - cfg["speech_pad_after_sec"])
    used, micro = {}, Counter()
    planned = _used(plan.get("chapters", []))  # every range the plan wants (growth avoids them)
    planned.pop("intro", None), planned.pop("outro", None)
    overlap_used = lambda c, a, b: any(a < e and b > u for u, e in used.get(c, []))
    for ch in plan.get("chapters", []):
        kept, run = [], 0.0
        for s in ch.get("scenes", []):
            sid, cid = s.get("scene_id", "?"), s.get("clip_id")
            if cid not in BUMPERS:
                clip = index["clips"].get(cid)
                if not clip:
                    fixes.append(f"{sid}: dropped (unknown clip {cid})")
                    continue
                s["start"] = round(max(0.0, s["start"]), 2)
                s["end"] = round(min(clip.get("duration", s["end"]), s["end"]), 2)
                if any(s["start"] < e and s["end"] > b for b, e in used.get(cid, [])):
                    fixes.append(f"{sid}: dropped (footage reused)")
                    continue
            elif s["end"] - s["start"] < MIN_SCENE_S:
                fixes.append(f"{sid}: dropped (shorter than {MIN_SCENE_S:g}s)")
                continue
            if vlog and s["role"] == "b_roll" and _overlap(s["start"], s["end"], speech.get(cid, [])) \
                    >= BROLL_SPEECH_SHARE * (s["end"] - s["start"]):
                s["role"] = "a_roll"
                fixes.append(f"{sid}: muted B-roll was hiding speech -> a_roll")
            floor = min_b if s["role"] == "b_roll" else min_sc
            if cid not in BUMPERS and s["end"] - s["start"] < floor - 1e-6:
                length = s["end"] - s["start"]
                a, b = _grow(s["start"], s["end"], floor, planned.get(cid, []),
                             index["clips"][cid]["duration"], speech.get(cid, []))
                if b - a < (floor if s["role"] == "b_roll" else min_talk) - 1e-6:
                    micro["dropped"] += 1
                    fixes.append(f"{sid}: dropped ({s['role']} {length:.1f}s < {floor:g}s floor, "
                                 f"no free footage to extend)")
                    continue
                s["start"], s["end"] = a, b
                planned.setdefault(cid, []).append((a, b))
                if b - a > length + 1e-6:
                    micro["extended"] += 1
                    fixes.append(f"{sid}: extended {length:.1f}s -> {b - a:.1f}s ({s['role']} floor)")
            if s["role"] in ("a_roll", *BUMPERS) and s.get("mute_original_audio"):
                s["mute_original_audio"] = False
                fixes.append(f"{sid}: {s['role']} was muted -> audio restored")
            if vlog and s["role"] == "b_roll":
                room, length = cap - run, s["end"] - s["start"]
                if length > room + 1e-6 and not s.get("key_shot") and not s.get("use_all"):
                    if room < min_b:
                        fixes.append(f"{sid}: dropped (B-roll run > {cap:g}s)")
                        continue
                    s["end"] = round(s["start"] + room, 2)
                    fixes.append(f"{sid}: trimmed {length:.1f}s -> {room:.1f}s (B-roll run cap)")
                run += s["end"] - s["start"]
            else:
                run = 0.0
            if cid not in BUMPERS:
                used.setdefault(cid, []).append((s["start"], s["end"]))
            if s.get("overlays") and s["role"] != "a_roll":
                fixes.append(f"{sid}: overlays removed (only a_roll carries cutaways)")
                s["overlays"] = []
            ovs, length = [], s["end"] - s["start"]
            for o in s.get("overlays", []):
                oc = index["clips"].get(o.get("clip_id"))
                off = min(max(0.0, float(o.get("offset_sec", 0))), length)
                cs = max(0.0, float(o.get("clip_start", 0)))
                dur = min(float(o.get("duration", 0)), length - off,
                          (oc or {}).get("duration", 0) - cs)
                if not oc or dur < 0.5 or overlap_used(o["clip_id"], cs, cs + dur):
                    fixes.append(f"{sid}: overlay {o.get('clip_id')} dropped (invalid or reused)")
                    continue
                used.setdefault(o["clip_id"], []).append((cs, cs + dur))
                ovs.append({**o, "clip_start": round(cs, 2), "offset_sec": round(off, 2),
                            "duration": round(dur, 2)})
            if "overlays" in s:
                s["overlays"] = ovs
            kept.append(s)
        for chain in _overlay_chains(kept):  # cutaway floor: no 1s flashes over speech
            total = chain[-1][2] - chain[0][1]
            if total >= min_b - 1e-6:
                continue
            s, o = chain[-1][0], chain[-1][3]
            extra, cs_end = min_b - total, o["clip_start"] + o["duration"]
            nxt = min([x["offset_sec"] for x in s["overlays"] if x["offset_sec"] > o["offset_sec"]]
                      + [s["end"] - s["start"]])
            oc = index["clips"][o["clip_id"]]
            if o["offset_sec"] + o["duration"] + extra <= nxt + 1e-6 \
                    and cs_end + extra <= oc["duration"] + 1e-6 \
                    and not overlap_used(o["clip_id"], cs_end, cs_end + extra) \
                    and not _overlap(cs_end, cs_end + extra, speech.get(o["clip_id"], [])):
                o["duration"] = round(o["duration"] + extra, 2)
                used.setdefault(o["clip_id"], []).append((cs_end, cs_end + extra))
                micro["extended"] += 1
                fixes.append(f"{s.get('scene_id', '?')}: cutaway {o['clip_id']} extended "
                             f"{total:.1f}s -> {min_b:g}s (b-roll floor)")
            else:
                for s, _, _, o in chain:
                    s["overlays"].remove(o)
                micro["dropped"] += 1
                fixes.append(f"{chain[0][0].get('scene_id', '?')}: cutaway {o['clip_id']} "
                             f"dropped ({total:.1f}s < {min_b:g}s floor)")
        if vlog:  # a standalone B-roll block too short for music would be a silent gap
            for i0, i1 in reversed(_broll_blocks(kept)):
                if any(x.get("key_shot") or x.get("use_all") for x in kept[i0:i1]):
                    continue  # user-starred or "useall": never pruned
                if _secs(kept[i0:i1]) < MUSIC_MIN_S:
                    fixes.append(f"{kept[i0].get('scene_id', '?')}: dropped (standalone B-roll "
                                 f"< {MUSIC_MIN_S:g}s would be silent)")
                    del kept[i0:i1]
        ch["scenes"] = kept
    plan["chapters"] = [ch for ch in plan.get("chapters", []) if ch["scenes"]]
    for n, ch in enumerate(plan["chapters"], 1):
        ch["chapter_id"] = n
        i = 0
        for s in ch["scenes"]:
            if s["clip_id"] in BUMPERS:
                s["scene_id"] = f"c{n}_{s['clip_id']}"
            else:
                i += 1
                s["scene_id"] = f"c{n}_s{i:02d}"

    # ---- report
    fmt = lambda x: f"{int(x // 60)}:{int(x % 60):02d}"
    pct = lambda a, b: round(100 * a / b) if b else 0
    chapters_qa, tot = [], Counter()
    for ch in plan["chapters"]:
        sc = ch["scenes"]
        body = _secs(sc) - _secs(sc, "intro") - _secs(sc, "outro")
        ovl = [o for s in sc for o in s.get("overlays", [])]
        longest, run = 0.0, 0.0
        for s in sc:
            run = run + s["end"] - s["start"] if s["role"] == "b_roll" else 0.0
            longest = max(longest, run)
        q = {"chapter": ch["chapter_id"], "title": ch["title"], "seconds": round(_secs(sc), 1),
             "speech_pct": pct(_secs(sc, "a_roll"), body),
             "broll_pct": pct(_secs(sc, "b_roll"), body), "longest_broll_run": round(longest, 1),
             "musical_broll_blocks": len(_broll_blocks(sc)), "overlays": len(ovl),
             "overlay_pct": pct(sum(o["duration"] for o in ovl), body)}
        chapters_qa.append(q)
        for role in (*ROLES, "outro"):
            tot[role] += _secs(sc, role)
        tot["overlays"] += len(ovl)
    n_ovl = int(tot.pop("overlays", 0))
    body = tot["a_roll"] + tot["b_roll"]
    speech_pct, warnings = pct(tot["a_roll"], body), []
    if vlog and speech_pct < cfg["min_speech_ratio"] * 100:
        warnings.append(f"speech {speech_pct}% < target {cfg['min_speech_ratio']:.0%}")
    if not plan["chapters"]:
        warnings.append("plan is empty")
    # micro-cut floors (bumpers are fixed files and exempt)
    story = [s for ch in plan["chapters"] for s in ch["scenes"] if s["clip_id"] not in BUMPERS]
    shortest = lambda xs: round(min(xs), 2) if xs else None
    floors = {"min_scene_sec": min_sc, "min_broll_sec": min_b,
              "shortest_scene": shortest([s["end"] - s["start"] for s in story]),
              "shortest_broll": shortest([s["end"] - s["start"] for s in story
                                          if s["role"] == "b_roll"]),
              "shortest_cutaway": shortest([c[-1][2] - c[0][1] for ch in plan["chapters"]
                                            for c in _overlay_chains(ch["scenes"])]),
              "extended": micro["extended"], "dropped": micro["dropped"]}
    for key, lim in (("shortest_scene", min_talk), ("shortest_broll", min_b),
                     ("shortest_cutaway", min_b)):
        if floors[key] is not None and floors[key] < lim - 0.05:
            warnings.append(f"{key.replace('_', ' ')} {floors[key]:g}s < {lim:g}s floor")
    # key shots: confirm every placed star survived QA
    for k in plan.get("key_shots", []):
        hit = next((s for ch in plan["chapters"] for s in ch["scenes"]
                    if s.get("key_shot") and s["clip_id"] == k["clip_id"]), None)
        if hit:
            k["scene_id"] = hit["scene_id"]
        elif k.get("status") == "placed":
            k["status"] = "lost in QA"
            warnings.append(f"key shot {k['clip_id']} was lost")
    # narrative rules (Phase 1D): the final spoken scene must still be the marked final beat
    nar = plan.get("narrative") or {}
    fb = nar.get("final_beat") or {}
    spoken = [s for s in story if s["role"] == "a_roll"]
    if fb.get("status") == "abrupt":
        warnings.append("final beat ends on a tangent (prices/numbers), no wrap-up line found")
    elif fb.get("status") in ("ok", "neutral") and spoken and not spoken[-1].get("final_beat"):
        warnings.append("final beat was moved/lost in QA")
    plan["qa"] = {"status": "WARN" if warnings else "PASS", "speech_pct": speech_pct,
                  "broll_pct": pct(tot["b_roll"], body), "total_seconds": round(sum(tot.values()), 1),
                  "overlays": n_ovl, "chapters": chapters_qa, "floors": floors, "fixes": fixes,
                  "warnings": warnings}

    print("[QA] ---------------- edit plan QA ----------------")
    for q in chapters_qa:
        print(f"[QA] chapter {q['chapter']}: {fmt(q['seconds'])}  speech {q['speech_pct']}%  "
              f"b-roll {q['broll_pct']}% ({q['musical_broll_blocks']} musical blocks)  "
              f"overlays {q['overlays']} ({q['overlay_pct']}%)  "
              f"longest b-roll run {q['longest_broll_run']:g}s  '{q['title']}'")
    print(f"[QA] total {fmt(sum(tot.values()))} | speech {speech_pct}% | "
          f"b-roll {plan['qa']['broll_pct']}% | overlays {n_ovl} | intro {tot['intro']:.0f}s | "
          f"outro {tot['outro']:.0f}s")
    g = lambda x: "-" if x is None else f"{x:g}s"
    print(f"[QA] micro-cut floor: scenes >= {min_sc:g}s, b-roll/cutaways >= {min_b:g}s | "
          f"shortest scene {g(floors['shortest_scene'])}, b-roll {g(floors['shortest_broll'])}, "
          f"cutaway {g(floors['shortest_cutaway'])} | {micro['extended']} extended, "
          f"{micro['dropped']} dropped")
    if plan.get("key_shots"):
        print("[QA] key shots: " + "; ".join(
            f"{k['clip_id']} ({k['placement']}) -> {k['status']}"
            + (f" @ {k['scene_id']}" if k.get("scene_id") else "") for k in plan["key_shots"]))
    else:
        print("[QA] key shots: none starred")
    if plan.get("topic_matches"):
        print("[QA] topic->visual: " + "; ".join(
            f"{t['topic']} said {t['mentions']}x -> {t['cutaways']} cutaway(s)"
            + (" + hero shot" if t.get("hero") else "") for t in plan["topic_matches"]))
    if nar:
        op, rx = nar.get("openings") or {}, nar.get("reactions") or {}
        print(f"[QA] narrative: final beat {fb.get('status', '-')}"
              + (f" ({fb['kind']})" if fb.get("kind") else "")
              + f" | openings: {op.get('pulled_back', 0)} pulled back, "
                f"{op.get('setup_inserted', 0)} setup restored, {len(op.get('flagged', []))} "
                f"flagged mid-topic | reactions: {rx.get('zones', 0)} kept on camera "
                f"({rx.get('cutaways_shifted', 0)} cutaway(s) shifted, "
                f"{rx.get('cutaways_skipped', 0)} skipped)")
        for f in op.get("flagged", [])[:5]:
            print(f"[QA]   - mid-topic start {f['clip_id']} @ {f['start']:g}s "
                  f"('{f['marker']}...'): {f['why']}")
    print(f"[QA] auto-fixes applied: {len(fixes)}")
    for f in fixes[:12]:
        print(f"[QA]   - {f}")
    if len(fixes) > 12:
        print(f"[QA]   ... {len(fixes) - 12} more (see edit_plan.json 'qa')")
    for w in warnings:
        print(f"[QA] WARNING: {w}")
    print(f"[QA] status: {plan['qa']['status']}")
    return plan


# ---------------------------------------------------------------- effect suggestions -------
def _moment_kind(text):
    """Comic / emphatic kind of a transcript line: like | laugh | wow | mishap | emphasis | None."""
    raw = str(text)
    if SUGGEST_LIKE_RE.search(_norm(raw)):
        return "like"
    tag = REACTION_TAG_RE.search(raw.casefold())
    if tag:
        return "laugh" if SUGGEST_LAUGH_RE.search(tag.group(0)) else "wow"
    norm = _norm(raw)
    if SUGGEST_LAUGH_RE.search(norm):
        return "laugh"
    if SUGGEST_MISHAP_RE.search(norm):
        return "mishap"
    if REACTION_RE.search(norm):
        return "wow"
    return "emphasis" if "!" in raw else None


def _pick_meme(kind, memes, used):
    """Best-matching meme for a moment kind (mood tag overlap), least-suggested first; None
    when nothing in the library fits. Videos, images and sound effects (kind "audio") compete
    alike; SUGGEST_MEDIA restricts some moments (plain emphasis -> sound effects only)."""
    moods = SUGGEST_MOODS.get(kind, ())
    media = SUGGEST_MEDIA.get(kind)
    best, best_key = None, None
    for m in memes:
        if media and m.get("kind", "video") not in media:
            continue
        tags = {str(t).lower() for t in m.get("tags", [])}
        hit = sum(len(moods) - i for i, mood in enumerate(moods) if mood in tags)
        if not hit:
            continue
        key = (-hit, used.get(m["file"], 0), m["file"])
        if best_key is None or key < best_key:
            best, best_key = m, key
    return best


def suggest_effects(chapters, index, memes=()):
    """0-token effect suggestions: a_roll scenes with a comic or emphatic transcript moment
    (like / subscribe request, laugh, reaction burst, mishap, "!") get a light `suggested_effects` list - one effect
    (punch_in / bw_dramatic) plus, when assets/memes/ has a fitting one, a meme (video, image
    or sound effect; a plain "!" emphasis only ever gets a sound effect). Nothing is
    applied: the UI shows a "Suggestion" badge the user can apply with one click or ignore.
    At most one suggested moment per SUGGEST_EVERY_S of plan time, never on neighbouring
    scenes, never on a scene that already has effects / a meme. Returns the number of scenes."""
    flat, total = [], 0.0
    for ch in chapters:
        for sc in ch.get("scenes", []):
            sc.pop("suggested_effects", None)
            flat.append(sc)
            total += max(0.0, sc.get("end", 0) - sc.get("start", 0))
    cands = []
    for pos, sc in enumerate(flat):
        if sc.get("role") != "a_roll" or sc.get("effects") or sc.get("meme_after"):
            continue
        best = None
        for g in index.get("clips", {}).get(sc.get("clip_id"), {}).get("transcript_segments", []):
            a, b = max(g.get("start", 0), sc["start"]), min(g.get("end", 0), sc["end"])
            kind = _moment_kind(g.get("text", "")) if b > a else None
            if kind and (best is None or SUGGEST_SCORE[kind] > SUGGEST_SCORE[best[0]]):
                best = (kind, round(a - sc["start"], 2), " ".join(str(g.get("text", "")).split()))
        if best:
            cands.append((-SUGGEST_SCORE[best[0]], pos, best))
    budget = max(SUGGEST_MIN, round(total / SUGGEST_EVERY_S))
    taken, used = set(), Counter()
    for _, pos, (kind, at, quote) in sorted(cands):
        if len(taken) >= budget:
            break
        if taken & {pos - 1, pos + 1}:
            continue
        taken.add(pos)
        sugg = [{"type": "effect", "effect": SUGGEST_FX[kind], "kind": kind, "at_sec": at,
                 "quote": quote[:80]}]
        meme = _pick_meme(kind, memes, used)
        if meme:
            used[meme["file"]] += 1
            sugg.append({"type": "meme", "file": meme["file"], "kind": kind,
                         "label": meme.get("label") or Path(meme["file"]).stem,
                         "media": meme.get("kind", "video")})
        flat[pos]["suggested_effects"] = sugg
    return len(taken)


def _meme_catalog(workspace):
    try:
        from blocks import meme_library
        return meme_library.meme_catalog(ROOT, workspace)
    except Exception as e:  # never block planning on the optional meme library
        print(f"[ai_director] meme library unavailable for suggestions ({e})")
        return []


# ---------------------------------------------------------------- run ----------------------
def run(settings, mode, input_dir, workspace, index):
    cfg = _cfg(settings)
    full_index = index
    key_shots = _load_key_shots(workspace, index)  # {clip_id: placement}
    key_report = []
    bumpers = {}  # "intro"/"outro" -> (path, duration); added once, never from the pool
    for name in BUMPERS:  # optional: disabled / no file / unreadable -> quietly skipped
        conf = settings.get(name, {})
        raw_path = str(conf.get("file_path") or "").strip()
        if not conf.get("enabled", True) or not raw_path:  # no UI switch: the file decides
            continue
        path = Path(raw_path).expanduser()
        if not path.is_absolute():
            path = ROOT / path
        if not path.is_file():
            print(f"[ai_director] {name}: no file at '{raw_path}', continuing without it "
                  f"(optional)")
            continue
        dur = _duration(path)

        def is_bumper(cid, c):
            if cid in key_shots:  # a star is only a bumper if it IS that file (or its copy)
                return _is_bumper_clip(cid, c, path) or bool(
                    dur and _is_bumper_clip(cid, c, path, animated=True)
                    and abs(c.get("duration", 0) - dur) <= BUMPER_DUR_TOL)
            return _is_bumper_clip(cid, c, path, animated=name == "intro")
        dropped = [cid for cid, c in index["clips"].items() if is_bumper(cid, c)]
        if dropped:
            print(f"[ai_director] {name} enabled: excluded from clip pool: {', '.join(dropped)}")
            index = {**index, "clips": {k: v for k, v in index["clips"].items()
                                        if k not in dropped}}
            for cid in dropped:
                if cid in key_shots:
                    key_report.append({"clip_id": cid, "placement": key_shots.pop(cid),
                                       "status": f"is the settings {name} bumper "
                                                 f"({'opens' if name == 'intro' else 'closes'} "
                                                 f"the video)"})
        if dur:
            bumpers[name] = (path, dur)
        else:
            print(f"[ai_director] {name}: '{raw_path}' is not a readable video, continuing "
                  f"without it (optional)")
    use_speech = "transcriber" in mode.get("pipeline", [])
    preferred = set(mode.get("preferred_tags", []))
    speech = {}
    if use_speech:
        for cid, c in index["clips"].items():
            # a clip of the shared B-roll folder (proxy_maker) is a picture, never a talk
            if "duration" in c and not SKIP_FLAGS & set(c.get("flags", [])) and not c.get("shared") \
                    and not c.get("use_all"):  # "useall" in the file name: a whole picture
                segs = _usable_speech(c)
                if segs:
                    speech[cid] = segs
    vlog = bool(mode.get("speech_dominant")) and bool(speech)
    summary = _summary(index, speech)
    if not summary:
        print("[ai_director] no usable clips, skipping")
        return full_index

    intro_dur = bumpers["intro"][1] if "intro" in bumpers else None

    usable_min = sum(c["dur"] for c in summary) / 60
    shaky_share = sum(bool(SHAKY_FLAGS & set(c["flags"])) for c in summary) / len(summary)
    if shaky_share >= SHAKY_MAJORITY:  # handheld folder: a strict cap would gut the draft
        cfg["max_shaky_clip_seconds"] = max(cfg["max_shaky_clip_seconds"], RELAXED_SHAKY_S)
        print(f"[ai_director] {shaky_share:.0%} shaky clips, shaky cap relaxed to "
              f"{cfg['max_shaky_clip_seconds']:g}s")
    length, prof, chapter_min = _length_profile(cfg)
    if prof["gap"] > cfg["max_speech_gap_sec"]:  # long formats: keep natural conversation pauses
        cfg["max_speech_gap_sec"] = prof["gap"]
    small_min = min(max(cfg["target_chapter_minutes"], SMALL_FOLDER_RANGE[0]), SMALL_FOLDER_RANGE[1])
    single = usable_min < small_min + 1  # small folders -> one chapter
    target_s = _target_seconds(usable_min * 60, single, chapter_min, prof)
    total_lo, total_hi = prof["total"]
    montage = isinstance(mode.get("montage"), dict) and not use_speech   # a music video with its own length
    if montage:
        from blocks import montage_planner
        (total_lo, total_hi), single, episodes = montage_planner.minutes(mode), False, None
        print(f"[ai_director] music video: {total_lo:g}-{total_hi:g} min, by the footage, not by the chosen length")
        order = [item["id"] for item in summary]   # filming order
    else:
        episodes = prof["episodes"]
    print(f"[ai_director] target length: {length} (~{total_lo}-{total_hi} min total, "
          f"~{chapter_min:g} min chapters"
          + (f", {episodes[0]}-{episodes[1]} episodes" if episodes else "")
          + f"){' | small folder: single chapter' if single else ''}")
    rules = [f"End the last chapter with a {OUTRO_S[0]:g}-{OUTRO_S[1]:g}s outro: a memorable, "
             "funny or punchy spoken closing line (a_roll), or else the strongest non-shaky shot."]
    if vlog:
        rules += [f"Spoken a_roll must be at least {cfg['min_speech_ratio']:.0%} of every "
                  "chapter; build the story from long, complete spoken passages (10-30s "
                  "thoughts), never 1-3s fragments.",
                  f"Never more than {cfg['max_consecutive_broll_sec']:g}s of consecutive b_roll.",
                  "B-ROLL HAS TWO TYPES. (A) Cutaway: place a short b_roll right next to the "
                  "spoken passage it illustrates; it is rendered OVER the continuing speech "
                  "(speaker audio never interrupted). (B) Musical transition: standalone b_roll "
                  f"with music, ONLY as a {COLD_OPEN_S - 3:g}-{COLD_OPEN_S:g}s cold open at the "
                  "very start, at the start of a chapter (genuine topic/location shift) or as "
                  "the outro - never randomly mid-story."]
    talk_min = sum(g["end"] - g["start"] for segs in speech.values() for g in segs) / 60 if vlog else None
    rules += _pacing_rules(length, chapter_min, prof, usable_min, talk_min)
    rules += [f"Prefer B-roll cutaways of {cfg['min_broll_duration_sec']:g}-5s (never shorter "
              f"than {cfg['min_broll_duration_sec']:g}s, no scene shorter than "
              f"{cfg['min_scene_duration_sec']:g}s); spoken passages should skip pauses longer "
              f"than {cfg['max_speech_gap_sec']:g}s.",
              "TOPIC-TO-VISUAL: when a spoken passage names a visual subject that matches a "
              "clip's tags (e.g. a full moon, a boat, a market), place that clip as a cutaway "
              "next to that passage instead of dropping it.",
              "KEY SHOTS: clips with a key_shot field were starred by the creator. Always use "
              "them: hook = cold open, outro = closing shot, auto = climax hero shot.",
              "OPENING CONTEXT: never drop into the middle of a new topic. If a kept passage "
              "starts with a continuation/discourse marker (e.g. 'Evet yani...', 'Ama...', "
              "'Çünkü...', 'O yüzden...', 'So anyway...', 'Yeah...'), ALSO keep the setup "
              "sentence just before it that introduces the topic.",
              "REACTIONS: preserve spontaneous laughs, screams, playful reactions and banter "
              "between the hosts (conversational energy like Cinema Therapy). Keep them in the "
              "cut and never cover those expressive face moments with B-roll cutaways.",
              "FINAL BEAT: the last spoken scene before the closing visual/outro MUST be a "
              "natural wrap-up (summary takeaway, honest verdict, joke/laugh or farewell) - "
              "never an abrupt mid-detail tangent such as random prices. Starred outro/auto key "
              "shots go around this final beat, never inside it.",
              "HOOK FIRST: the first seconds decide whether viewers stay. Open the video (and "
              "every series episode) with a strong hook - the most intriguing, funny, surprising "
              "or emotional line or shot that teases what is coming - never with a slow "
              "greeting, warm-up chatter or logistics.",
              "FAREWELLS ONLY AT THE VERY END: sign-off / goodbye lines (e.g. 'görüşürüz', "
              "'hoşça kalın', 'kendinize iyi bakın', 'see you', 'bye', 'take care') must NEVER "
              "be placed in the opening or in any middle part or earlier chapter. Use them only "
              "as the closing beat of the LAST chapter, otherwise cut them."]
    channel_dna = _load_channel_dna(cfg["channel_dna_path"])
    if channel_dna:
        rules.append("CHANNEL DNA (channel_dna) defines the creator's voice: when cutting for "
                     "pace, KEEP the moments it values (banter between hosts, candid stumbles, "
                     "honest roasts, authentic non-clickbait storytelling, useful practical "
                     "info) and cut what it forbids (e.g. spoken like/subscribe requests).")
    constraints = {
        "language": settings.get("general", {}).get("language", "en"),
        "target_length": length,
        "target_chapter_minutes": chapter_min,
        "target_total_minutes": [total_lo, total_hi],
        "max_shaky_clip_seconds": cfg["max_shaky_clip_seconds"],
        "pacing": prof["pacing"], "max_speech_gap_sec": cfg["max_speech_gap_sec"],
        "single_chapter": single, "use_speech": use_speech,
        "has_external_intro": intro_dur is not None,
        "has_external_outro": "outro" in bumpers, "editing_rules": rules,
    }
    if episodes and not single:
        constraints["episodes"] = list(episodes)
    playbook = _load_doc(cfg["playbook_path"], "playbook")
    if playbook:
        constraints["editing_playbook"] = playbook
    if channel_dna:
        constraints["channel_dna"] = channel_dna
    note = str((settings.get("ai_director") or {}).get("director_note") or "").strip()
    if note:   # the way without a story (nobody talks); _tell_story adds it to its own questions
        rules.append("DIRECTOR NOTE (director_note) is what the creator wants for this one video: follow it "
                     "before the other rules where the footage allows it.")
        constraints["director_note"] = note
    for item in summary:
        if item["id"] in key_shots:
            item["key_shot"] = key_shots[item["id"]]
    if key_shots:
        print("[ai_director] key shots starred: "
              + ", ".join(f"{c} ({p})" for c, p in key_shots.items()))
    print(f"[ai_director] {len(summary)} usable clip(s), {usable_min:.1f} min of footage, "
          f"usable speech in {len(speech)} clip(s){' (speech-dominant)' if vlog else ''}")

    split_s = target_s * (cfg["min_speech_ratio"] if vlog else 1.0)
    n_chapters = 1 if single else max(1, round((total_lo + total_hi) / 2 / chapter_min))
    if episodes and not single:
        n_chapters = min(max(n_chapters, episodes[0]), episodes[1])
    fallback = (lambda: montage_planner.plan(None, index, order, mode, workspace)) if montage else (
        lambda: _fallback(summary, cfg, preferred, target_s, n_chapters, vlog))
    fallback_reason, ai_info, story = None, {}, None
    try:
        from providers import get_provider
        provider = get_provider(settings)
        if montage:
            raw = montage_planner.plan(provider, index, order, mode, workspace)
        elif vlog and hasattr(provider, "ask_json"):   # talking video: the story comes first
            raw, story, ai_info = _tell_story(provider, settings, index, speech, workspace, cfg, channel_dna,
                                              (total_lo, total_hi), None if single else episodes)
        else:
            raw = provider.generate_edit_plan(summary, mode, constraints)
            ai_info = dict(getattr(provider, "last_plan_info", None) or {})
        source = "ai"
    except Exception as e:
        fallback_reason = _safe_reason(e)
        print(f"[ai_director] WARNING: AI planning failed ({fallback_reason}); using "
              f"deterministic fallback")
        raw, source = fallback(), "fallback"

    has_intro = intro_dur is not None
    try:
        chapters = _clean(raw, index, cfg, speech, use_speech, single, has_intro)
    except Exception as e:  # malformed AI answer: a draft is still always produced
        if source != "ai":
            raise
        chapters, fallback_reason = [], f"AI plan could not be read ({_safe_reason(e)})"
    if chapters and source == "ai":
        planned = sum(len(ch.get("scenes", [])) for ch in raw.get("chapters", []))
        dropped = planned - sum(len(ch["scenes"]) for ch in chapters)
        if dropped:
            print(f"[ai_director] WARNING: {dropped} of {planned} AI scene(s) dropped (unknown "
                  f"clip ids, too short or reused footage)")
    if not chapters and source == "ai":
        fallback_reason = fallback_reason or ("AI plan had no valid scenes after validation "
                                              "(unknown clip ids or invalid time ranges)")
        print(f"[ai_director] WARNING: {fallback_reason}; using deterministic fallback")
        chapters = _clean(fallback(), index, cfg, speech, use_speech, single, has_intro)
        source = "fallback"
    if source != "ai":
        story = None
    if source != "ai" and settings.get("ai_director", {}).get("keep_ai_plan"):
        try:  # a retry that got no answer must not replace an AI edit with the plain one
            had = json.loads((Path(workspace) / "edit_plan.json").read_text(encoding="utf-8")).get("source")
        except (OSError, ValueError, AttributeError):
            had = None
        if had == "ai":
            raise RuntimeError(f"[ai_director] The AI did not answer, the edit you have is kept: {fallback_reason}")
    if episodes and not single and not story:
        merged = _merge_episodes(chapters, episodes[1])
        if merged:
            print(f"[ai_director] series: {merged} chapter merge(s) -> {len(chapters)} episode(s)")

    vlog_cfg = {"ratio": cfg["min_speech_ratio"], "cap": cfg["max_consecutive_broll_sec"]}
    if vlog and not story:   # a story is never filled up to a length
        _speech_topup(chapters, index, speech, split_s)
    if not story and not montage and (vlog or source == "ai"):  # without speech the fallback already is full length, in order
        _fill(chapters, index, cfg, speech, target_s, preferred, vlog_cfg if vlog else None)
    outro = None if story or montage else _outro(chapters, index, speech, cfg, preferred)
    if outro:
        print(f"[ai_director] outro: {outro}")
    trimmed = _tighten_speech(chapters, speech, cfg) if use_speech else 0.0
    if trimmed:
        print(f"[ai_director] trimmed {trimmed:.1f}s of dead air (gaps > "
              f"{cfg['max_speech_gap_sec']:g}s)")
    narrative = {}
    if story:
        narrative["story"] = story
        last = next((s for s in reversed(chapters[-1]["scenes"]) if s["role"] == "a_roll"), None)
        if last:
            last["final_beat"] = True
            narrative["final_beat"] = {"status": "ok" if story[-1].get("ending_ok") else "neutral", "action": "kept"}
    elif use_speech:  # Phase 1D narrative rules (channel_dna.md section 3)
        byes = _strip_early_farewells(chapters, speech, cfg)
        narrative["early_farewells_removed"] = byes
        if byes:
            print(f"[ai_director] farewells: removed {len(byes)} sign-off line(s) outside the "
                  f"final closing: " + "; ".join(f"ch{b['chapter_id']} \"{b['text']}\""
                                                 for b in byes[:4]))
        narrative["final_beat"] = fb = _final_beat(chapters, index, speech, cfg)
        print(f"[ai_director] final beat: {fb['status']}"
              + (f" ({fb['kind']})" if fb.get("kind") else "")
              + (f", {fb['action']}" if fb.get("action") not in (None, "kept") else "")
              + (f": \"{fb['text']}\"" if fb.get("text") else ""))
        narrative["openings"] = op = _preserve_openings(chapters, speech, cfg)
        print(f"[ai_director] opening context: {op['pulled_back']} pulled back, "
              f"{op['setup_inserted']} setup sentence(s) restored, {len(op['flagged'])} flagged")
    _pad_speech(chapters, index, cfg, speech)
    topics, lex = {}, {}
    if story:
        placed, left_out = _place_story_shots(chapters, index, speech, cfg)
        print(f"[ai_director] B-roll: {placed} picture(s) that fit the words, {left_out} left out, nothing filled")
    elif vlog:
        lex = _topic_lexicon(cfg, index, speech)
        st, topics = _arrange_broll(chapters, index, speech, cfg, preferred, lex,
                                    _topic_mentions(lex, speech))
        kinds = ", ".join(f"{v} {k}" for k, v in st.items() if k not in (
            "overlays", "folded", "no footage", "topic cutaways") and not k.startswith(
            "reaction")) or "none"
        print(f"[ai_director] B-roll: musical transitions: {kinds} | {st['folded']} shot(s) "
              f"folded into {st['overlays']} cutaway overlay(s) over speech "
              f"({st['topic cutaways']} matched to spoken topics)"
              + (f" | {st['no footage']} slot(s) without footage" if st["no footage"] else ""))
        narrative["reactions"] = {"zones": st["reaction zones"],
                                  "cutaways_shifted": st["reaction shifted"],
                                  "cutaways_skipped": st["reaction skipped"]}
        print(f"[ai_director] reactions: {st['reaction zones']} expressive moment(s) kept on "
              f"camera | {st['reaction shifted']} cutaway(s) shifted, "
              f"{st['reaction skipped']} skipped")
    # Key shots (protected) + one hero shot for a spoken topic that never got its cutaway.
    shots = [(c, p, "") for p in ("hook", "auto", "outro") for c, pl in key_shots.items()
             if pl == p]
    hero = None
    unshown = [(v.get("mentions", 0), k) for k, v in topics.items() if not v.get("cutaways")]
    if unshown and not any(p == "auto" for _, p, _ in shots):
        n_said, hero = max(unshown)
        used_now = {c for ch in chapters for s in ch["scenes"] for c in
                    [s["clip_id"], *(o["clip_id"] for o in s.get("overlays", []))]}
        cands = sorted(lex[hero][1] - set(key_shots), key=lambda c: (
            c in used_now, bool(SHAKY_FLAGS & set(index["clips"][c].get("flags", []))),
            -index["clips"][c]["duration"]))
        if cands:
            shots.append((cands[0], "auto", f"topic '{hero}' said {n_said}x"))
        else:
            hero = None
    key_report += _place_key_shots(chapters, index, speech, cfg, shots)
    if hero and not any(k.get("why", "").startswith("topic") and k["status"] == "placed"
                        for k in key_report):
        hero = None
    for k in key_report:
        print(f"[ai_director] key shot {k['clip_id']} ({k['placement']}"
              f"{', ' + k['why'] if k.get('why') else ''}): {k['status']}")
    beats = _load_beats(settings, workspace)
    if beats and chapters:
        _snap_to_beats(chapters, index, beats, intro_dur or 0.0, cfg["min_broll_duration_sec"],
                       speech)
        print(f"[ai_director] B-roll cuts snapped to beats ({len(beats)} track grid(s))")

    if intro_dur and chapters:
        chapters[0]["scenes"].insert(0, {
            "scene_id": "c1_intro", "clip_id": "intro", "start": 0.0,
            "end": round(intro_dur, 2), "role": "intro", "tags": [], "reason": "settings intro"})
    if "outro" in bumpers and chapters:
        chapters[-1]["scenes"].append({
            "scene_id": f"c{len(chapters)}_outro", "clip_id": "outro", "start": 0.0,
            "end": round(bumpers["outro"][1], 2), "role": "outro", "tags": [],
            "reason": "settings outro"})

    mute = settings.get("audio", {}).get("mute_broll_audio", True)
    for ch in chapters:
        for sc in ch["scenes"]:  # only B-roll is ever muted; speech/bumpers keep their audio
            sc["mute_original_audio"] = bool(
                sc["role"] == "b_roll" and (mute or MUTE_TAGS & set(sc["tags"])))

    topic_matches = [{"topic": k, "mentions": v.get("mentions", 0),
                      "cutaways": v.get("cutaways", 0), "hero": k == hero}
                     for k, v in sorted(topics.items(), key=lambda x: -x[1].get("mentions", 0))]
    head = {"mode": mode.get("id"), "source": source}
    if source != "ai":  # never silent: the UI shows this in its fallback warning band
        head["fallback_reason"] = fallback_reason or "unknown"
    elif ai_info.get("model"):
        head["ai_model"] = ai_info["model"]
        head["ai_model_wanted"] = ai_info.get("wanted") or ai_info["model"]  # differs: the backup made it
    head["planned_at"] = int(time.time())
    plan = validate_edit_plan({**head, "chapters": chapters,
                               "key_shots": key_report, "topic_matches": topic_matches,
                               "narrative": narrative},
                              index, cfg, speech, vlog)
    if use_speech:  # optional 💡 suggestions on comic / emphatic moments (never auto-applied)
        n_sugg = suggest_effects(plan["chapters"], index, _meme_catalog(workspace))
        plan["effect_suggestions"] = {"scenes": n_sugg, "source": "transcript"}
        print(f"[ai_director] effect suggestions: {n_sugg} comic/emphatic moment(s) "
              f"(shown as optional badges, not applied)")
    plan_path = Path(workspace) / "edit_plan.json"
    tmp = plan_path.with_suffix(".json.tmp")  # atomic: a kill mid-write never leaves half a plan
    tmp.write_text(json.dumps(plan, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, plan_path)
    if not montage:
        _say_if_length_is_off(plan["chapters"], prof, usable_min, talk_min)
    for ch in plan["chapters"]:
        print(f"[ai_director] chapter {ch['chapter_id']}: '{ch['title']}' "
              f"{len(ch['scenes'])} scenes, {_secs(ch['scenes']) / 60:.1f} min")
    return full_index
