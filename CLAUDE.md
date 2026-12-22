# Terzi

Local-first AI video studio: FastAPI server, one-file HTML UI, FFmpeg, Gemini.
Project rules and architecture: @AGENTS.md

Talk to the owner in Turkish. Code, comments and commit messages follow what the repo already does.

## Keep sessions cheap

- Never read these whole (2,000+ lines each): `ui/index.html`, `ui_server.py`, `blocks/ai_director.py`. Also large: `blocks/publish_kit.py`, `blocks/reels_maker.py`, `blocks/renderer.py`. Grep for the function or section, then read only that range.
- Find your way with one grep instead of a read: endpoints `grep -n "^@app\." ui_server.py`, UI sections `grep -n "^// ----" ui/index.html`, functions `grep -n "^def " blocks/<file>.py`.
- Do not read `workspace/`, `music/`, `assets/`, `.venv/`, media files or `.env`. Open one `workspace/*.json` file only when debugging that file.
- One block or one concern at a time, then commit. Long conversations are expected here: `.claude/settings.json` sets auto-compact at 300k tokens (`autoCompactWindow`), so `/clear` is optional. Whatever must survive a compact goes into `HANDOFF.md` (read its "Sıradaki Adımlar" section only), not the chat.
- Open audit findings are in `docs/denetim-2026-12.md`, one heading each: grep the id, read only that item.
- While editing, run only the tests of the file you touched. Run the whole suite once before a commit.

## Map

| Where | What |
|---|---|
| `start.py` | launcher: port, FFmpeg check, reuses a server that already runs on this folder |
| `ui_server.py` | every HTTP endpoint, run state, New Project (archive), disk cleanup |
| `ui/index.html` | the whole UI; strings live in the `L` table as `[tr, en]`, read with `t(key)` |
| `orchestrator.py` | runs the `modes/<mode>.json` pipeline, saves `media_index.json` |
| `blocks/proxy_maker.py` | 360p proxies, clip ids, cross-project `clip_cache.json` |
| `blocks/transcriber.py`, `blocks/media_tagger.py` | Whisper and Gemini tags, once per clip |
| `blocks/beat_detector.py` | music choice and beats (`audio_plan.json`) |
| `blocks/story_planner.py` | the story of a talking video: notes per talk (`story_notes.json`), episodes, check, pictures |
| `blocks/visual_notes.py` | what is seen when: a line per ~10 s of every clip, looked at once (`visual_notes.json`); the story picks moments from it |
| `blocks/montage_planner.py` | music videos without talking (modes with a `montage` section): looks at frames once (`montage_notes.json`), picks shots |
| `blocks/prepare.py` | the mode without an edit: clips joined in filming order, `outputs/prepared/` (subtitles, transcript, 360p) |
| `blocks/ai_director.py` | edit plan (`edit_plan.json`) and the local fallback plan |
| `blocks/renderer.py` | FFmpeg render and chapter cache |
| `blocks/color.py` | colour tags and the HDR to SDR conversion, for proxies, renders and thumbnails |
| `blocks/publish_kit.py`, `blocks/reels_maker.py`, `blocks/meme_library.py` | YouTube kit, Reels, memes |
| `blocks/currency.py` | spoken prices in the currencies ticked in Settings; day rates in `workspace/rates.json` |
| `providers/gemini_provider.py` | the main AI provider: plans, notes, tags |
| `providers/local_provider.py` | optional (`ai.vision = "local"`): Ollama tags clips and fills `visual_notes.json`; never falls back to Gemini |
| `tests/` | pytest; needs no FFmpeg and no network |

## Commands

- Run: `python start.py`
- Test: `python -m pytest tests -q` (once: `pip install -r requirements-dev.txt`)

## Invariants (the tests enforce most of them)

- Nothing the user paid for in time or tokens is deleted. New Project moves the old project to `workspace/archive/`; only `POST /api/cache/clear` deletes.
- Write files atomically (temp file, then `os.replace`) and always pass `encoding="utf-8"`. No `text=True` on subprocess calls: use `encoding="utf-8", errors="replace"`.
- Write a new output under a temporary name and move it into place on success. Never delete the old result first.
- `workspace/rendered_plan.json` is a copy of the plan the shown draft was made from. "Needs a render" and the Undo backup are decided by comparing it with `edit_plan.json`, never by file dates. `workspace/project.json` holds the folder, the name, and the look and sound settings of the shown draft (all keys are listed above `PROJECT_META` in `ui_server.py`).
- Every plan edit made on the page goes through `_write_edit()`: it keeps the Undo backup and one Ctrl+Z step. Those steps live in memory and end with the server.
- Server errors a click can cause are written as `"türkçe / english"` (Turkish letters on the left, none at the start of the right): `oneLang` in the UI shows one of them.
- Every button gives visible feedback (AGENTS.md section 6).
- The screen stays almost as simple as posting an Instagram story. Never add to it, remove from it or restyle it without asking the owner first. The server already has endpoints the page does not use on purpose (typed edits, scene swap and search, captions, renaming a project, colour looks, transcript): each comes back only if the owner asks.
- `blocks/revision_agent.py` edits the plan from a typed sentence and lists swap candidates. Common sentences become patches locally; only the rest goes to the AI provider.
- Not built yet, so do not assume they exist: a Claude provider, a settings drawer generated from block schemas.
