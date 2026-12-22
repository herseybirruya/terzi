<p align="center"><img src="docs/terzi-logo.jpg" alt="Terzi: a cat with a film strip around its neck" width="260"></p>

# Terzi — Local AI Video Studio

**Drop a folder of clips, pick a mode, click Go — get a complete first draft.**

Terzi (Turkish for "tailor") is a local-first AI video editor for vloggers and travel creators. It turns a folder of
raw footage into a finished draft with a cold open, clean dialogue, B-roll cut to the beat,
music and loudness-matched audio. You then polish it with simple scene cards instead of a
complicated multi-track timeline.

- **Zero blank page:** the first draft is built for you: intro, story, B-roll, music, outro.
- **Lazy revisions:** remove or reorder scene cards, swap a shot by tag, or type a short request such as
  "delete scenes 3 to 5", "make scene 3 black and white" or "add title to scene 2: Night Market".
  Ctrl+Z takes your changes back one by one.
- **Local-first:** your footage never leaves your machine. Only small text summaries (and
  low-res previews for tagging) go to the AI. Raw files are read in place and never copied.
- **Token-cheap:** each clip is tagged by AI once and cached. Cutting, beat sync, audio mixing,
  exposure matching and rendering are plain local code (FFmpeg, Whisper, librosa).
- **Modular:** every step is a small "Lego block" in `blocks/`, and every mode is a JSON file in
  `modes/`.

---

## Requirements

| What | Notes |
|---|---|
| **Python 3.10+** | [python.org/downloads](https://www.python.org/downloads/) |
| **FFmpeg** (with `ffprobe`) | macOS: `brew install ffmpeg ffmpeg-full` (the second one burns subtitles into Reels; no `brew` yet? install [Homebrew](https://brew.sh) first with the one line on its home page) · Windows: `winget install Gyan.FFmpeg` · Linux: `sudo apt install ffmpeg` |
| **Free Gemini API key** | Get one at [aistudio.google.com/apikey](https://aistudio.google.com/apikey) |
| Local AI (optional) | Not part of Terzi's own install. Only if you want your own computer to look at the footage: [set it up in 4 steps](#optional-local-ai-looks-at-your-footage) |

macOS on Apple Silicon gets hardware-accelerated encoding (VideoToolbox) and fast local
transcription (`mlx-whisper`). On Windows and Linux, Terzi automatically falls back to the
standard `libx264` encoder, and transcription falls back to `faster-whisper`. Without an NVIDIA
graphics card and its CUDA libraries, `faster-whisper` runs on the processor, which is slower.

`start.py` also runs a pre-flight check for FFmpeg/`ffprobe` and `libass` (needed for burned-in
subtitles) and tells you how to fix anything missing before the server starts.

---

## Quickstart (macOS, Windows, Linux)

**1. Get the code (once)**

In one of two ways:

- **With git** (recommended, updates are one command): `git clone https://github.com/herseybirruya/terzi.git`
  and later `git pull` inside the folder to update.
- **Without git:** on the GitHub page click the green **<> Code** button, then **Download ZIP**, and unzip it.
  For a new version, download the ZIP again and move `.env` and the `workspace` folder (your key and your
  projects) from the old folder into the new one.

**2. Start Terzi** (every time)

- **Mac:** double-click `Terzi.command`. If macOS refuses to open it the first time, choose **Open Anyway** in
  System Settings → Privacy & Security.
- **Windows:** double-click `Terzi.bat`.
- **Linux, or if you prefer a terminal:** `python3 start.py` in the folder (Windows: `py start.py`).

The first start installs everything Terzi needs into its own `.venv` folder. This takes a few minutes and needs the
internet. If FFmpeg is missing, Terzi asks whether to install it with Homebrew or winget, or tells you the command.
Later starts are quick; after an update Terzi installs only what changed. The versions are fixed in
`requirements.txt`, so you always get the ones Terzi was tested with. Use Chrome, or Safari 16.4 or newer.

Your browser opens the studio at `http://127.0.0.1:8000`. If port 8000 is already in use, Terzi
picks the next free port (8001–8010) and tells you which one. Options:
`python start.py --port 9000` or `python start.py --no-browser`.

**3. Make your first draft**

Paste your Gemini key in **⚙️ Settings** (see below), choose your footage folder (`.mp4`, `.mov`,
`.m4v`, `.mkv`, `.webm` or `.avi` clips; subfolders are included), pick a mode
(for example *Cinematic Vlog*) and click **Generate Draft**. The result is saved to
`workspace/outputs/final_draft.mp4`.

---

## Before you start: one folder = one video

Terzi does **not** sort your footage into topics. It makes one video out of everything in the folder you
choose, so the folder decides how good the story is. The free AI model does clearly better with one topic per folder.

- **Split by topic** ("Island guide", "Breakfast at 7-Eleven"), or by day if there is no clear topic.
- **Name the folder after the place or topic.** Terzi reads the name to know where you were filming.
- **Name files too, if you can,** and keep the date: `DJI_20260929123427_zen_beach.MP4`. The AI then knows which beach it
  is and shows it when you talk about it. Do it before the first draft: a renamed file counts as new.
- **Split before the first draft.** A clip that is moved later counts as new and is processed again.
- **To keep your originals where they are, use symbolic links, not Finder aliases** (Terzi follows links, skips
  aliases, and does not process a linked clip twice). macOS / Linux:
  `ln -s "/full/path/clip.MP4" "/full/path/My topic/"`
- **Say hello and goodbye on camera.** Terzi cannot invent an opening that was not filmed.
- **Avoid loud music while you talk.** Terzi cannot remove music from a recording, and it can bring a copyright
  claim. Free tools such as [Demucs](https://github.com/adefossez/demucs) can take music out from behind a voice, but a
  song with a *singer* often stays audible, because the singer is a voice too. A quiet place is the only sure way.

More on filming and splitting: [docs/shooting-guide.md](docs/shooting-guide.md).

## What Terzi is for (and what it is not)

**It is made for talking videos: vlogs, guides, travel stories.** It writes the story from what you *say*, cuts pauses
and off-topic talk, and adds pictures that fit the words.

| Your footage | Use | What you get |
|---|---|---|
| People talk | *Cinematic Vlog* | A story with an opening, topics and an ending. This is the main mode. |
| Motorbike rides and scenery, talking not needed | *Huzurlu Motor Compilation* (newer, less tested) | A music video without the original sound. The AI looks at small frames and picks the best moments, day to night. More footage gives a longer video, up to 15 minutes; the Target Length setting is not used. Each part gets its own song if you have enough fitting ones in `music/`. |
| Other footage without talking | Not supported out of the box | *Cinematic Vlog* has no story to follow here: it joins shots until the chosen length is reached, and the result is weak. You can copy `modes/peaceful_ride.json`, give it a new `id` and `title`, and change `subject` (for example `"street food being cooked"`) and `preferred_tags`. |

**Check copyright before you publish.** Upload to YouTube as *Private* first and wait for the **Checks** step: it shows
claimed songs and where they play. Quiet music behind your voice can be found too.

---

## Adding your API keys safely

1. Open **⚙️ Settings** in the top bar.
2. Paste your key into **Gemini API Key** and click **Save Key**.
3. Music: put your songs into the `music/` folder (create it next to `start.py`), for example from the
   [YouTube Audio Library](https://www.youtube.com/audiolibrary). If a song says "attribution required", credit it in
   your video description. Without any music, scenery shots keep their own sound; **Music volume: Off** in Settings does
   the same.
4. Optional: **More settings → Where music comes from: Jamendo** or **Both** in Settings plus a **Jamendo Client ID** also downloads songs from
   Jamendo. Those songs come with Creative Commons terms and can still get a copyright claim: check each licence
   before you publish.

The keys are written to a local `.env` file in the project folder (file permissions are set to
owner-only). The UI only ever shows a masked version (`AIza…x9Qk`). `.env` is listed in
`.gitignore`, so it is never committed. **Never paste API keys into `settings.json`, issues or
screenshots.**

If you prefer, create `.env` by hand:

```
GEMINI_API_KEY=your-key-here
GEMINI_API_KEYS=backup-key-1,backup-key-2   # optional, used on 429
JAMENDO_CLIENT_ID=optional-client-id
```

---

## Optional: local AI looks at your footage

**You can skip this.** Terzi works without it: normally Gemini looks at your clips. With a local AI your own computer
does that part, so for talking videos the pictures stay with you and use none of your free Gemini quota. You still need
the Gemini key: Gemini plans the edit from what is said, makes the thumbnail, and looks at the footage of music videos.

**Good to know first:** recommended is a Mac with an M chip and 16 GB of memory (tested on a MacBook Air M4). It needs
3.3 GB of disk space and about 4 GB of free memory. It is slower: roughly half an hour for 75 minutes of footage, once.

1. **Install Ollama**, the free program that runs the model. Go to [ollama.com/download](https://ollama.com/download),
   choose your system, install it like any other program and open it once.
2. **Open a terminal.** Mac: press `Cmd + Space`, type `Terminal`, press Enter. Windows: open the Start menu, type
   `PowerShell`, press Enter.
3. **Download the recommended model.** Copy this line into that window and press Enter:

   ```bash
   ollama pull qwen3-vl:4b-instruct
   ```

   This can take a while. When you see `success`, it worked and you can close the window. Copy the name exactly: the
   model without `-instruct` does not work with Terzi.
4. **Turn it on in Terzi:** **⚙️ Settings** → **More settings** → **Who looks at the footage** → **This computer (local AI)**. Terzi checks it
   at once and says "The local AI is ready", or tells you what is missing.

Close other heavy programs while it works; with full memory it gets many times slower. To go back, choose **Gemini** in the
same place. To free the disk space again: `ollama rm qwen3-vl:4b-instruct`.

**What it does less well:** it is weaker at telling a beautiful shot from an ordinary one, writes its notes in English,
and **can miss number plates and children's faces, so check those yourself before you publish**. If it cannot start, the
clips stay without tags and Terzi says so; they are not sent to Gemini instead.

---

## Make it yours: `channel_dna.md`

`channel_dna.md` tells the AI director who you are as a creator: your tone, what to always keep
(reactions, honest opinions) and what to always cut (for example, "like and subscribe" requests).
It is sent with every draft request, so drafts get cut in your voice.

- A fresh clone uses **`channel_dna.example.md`**, which has neutral defaults and comments
  explaining each section.
- Your personal **`channel_dna.md`** is git-ignored. Create it like this:

```bash
cp channel_dna.example.md channel_dna.md      # Windows: copy channel_dna.example.md channel_dna.md
```

…then edit it, or let an AI write it for you. Paste the prompt below into Gemini, ChatGPT or
Claude, answer the questions, and save the result as `channel_dna.md`:

<details>
<summary><b>Ready-to-use prompt: generate my channel_dna.md</b></summary>

```text
You are helping me write a "Channel DNA" file for my AI video editor. The editor's AI reads it
before cutting each draft of my videos, so it must be short, concrete and written as editing
rules (not marketing copy).

First, ask me these questions one at a time and wait for each answer:
1. What is your channel about, and who is your audience?
2. How should a viewer feel while watching? (e.g. like hanging out with a friend, learning from
   an expert, relaxing)
3. Which moments must ALWAYS stay in? (e.g. laughs, banter, honest opinions, prices/tips)
4. What must ALWAYS be cut or avoided? (e.g. spoken "like & subscribe", long pauses, clickbait)
5. Pacing and music: fast and punchy, or slow and cinematic? Music under speech or only on B-roll?
6. How do you like to open and close a video?
7. Which language(s) do you speak in your videos, and any filler words or phrases to watch for?
8. 1-3 creators or videos whose editing you love, and what exactly you like about them.

Then write the file in Markdown with exactly these sections:
# <Channel name> — Channel DNA (Voice, Style & Identity)
## 1. Core Vibe & Viewer Relationship
## 2. Hard "Never Do" Rules (Anti-Style)
## 3. Narrative Rules (Story Flow)
## 4. Pacing & Visual Style
## 5. Audience & Language
## 6. Reference Videos & Inspiration

Rules: 15-30 bullets in total, each starting with a short **bold label**, one or two sentences
each, specific enough that a video editor could follow them. No intro or outro text, just the
file content.
```

</details>

To use a different file, set `ai_director.channel_dna_path` in `settings.json`.

---

## Optional: intro & outro bumpers

Terzi can open every draft with your channel intro and close it with your outro. Both are
**optional**. If they are turned off or the files don't exist, drafts render normally without
errors.

In `settings.json`:

```json
"intro": { "enabled": true,  "file_path": "intro.mp4" },
"outro": { "enabled": false, "file_path": "" }
```

- Relative paths are resolved from the project folder; absolute paths work too.
- Bumpers keep their own audio, are never cut, and are automatically left out of the B-roll pool.
- Video files are git-ignored by default, so your branded intro/outro stay private.

---

## How it works

```
your folder ──► proxy_maker ─► transcriber ─► media_tagger ─► beat_detector ─► ai_director ─► renderer
                (360p proxies)  (Whisper)     (Gemini, once)   (music + beats)   (edit plan)    (FFmpeg)
```

- `orchestrator.py` runs the blocks listed in `modes/<mode>.json`, in order (0 LLM tokens).
- All blocks share two JSON files in `workspace/`: `media_index.json` (per-clip metadata,
  transcripts, tags, quality flags) and `edit_plan.json` (the scene cards).
- For talking videos `blocks/story_planner.py` builds the story first (opening, topics, closing) and
  adds pictures afterwards; a draft is never padded to reach the chosen length. How to film and split
  footage for it: [docs/shooting-guide.md](docs/shooting-guide.md).
- Every block declares its settings and their defaults in a `SETTINGS_SCHEMA`; `settings.json` holds
  the values you changed.
- Proxies live in `workspace/proxies/` and can be removed with one click. Your 4K originals are
  never copied.

**🧹 New Project:** the button in the UI starts a different folder from a clean state without
deleting anything. The previous project's plan and renders move to `workspace/archive/`; proxies,
AI tags and transcripts stay cached, so returning to the same footage costs no re-encode and no
tokens.

**Privacy Radar:** the `#child_visible` / `#plate_visible` tags are an AI-assisted helper warning, not a guarantee (the publish kit lists the times in the finished video where they appear), so always review your footage before publishing.

New mode? Add a JSON file in `modes/` with a `pipeline` list and it appears as a button in the UI.

---

## Recent features

- **The AI knows what is seen when:** it used to get one sentence about a whole clip, even about 14 minutes. Now it looks
  at a small frame about every 10 seconds, once per clip, and can show the very moment you talk about, also from quiet
  parts of your talking clips. The first draft of a folder needs a few more Gemini requests for this; later ones do not.
- **A note for this one video:** before you press *Generate Draft* you can type a wish, such as "keep the beach chat
  long, leave out the price talk". It goes to the AI together with your footage notes, for this video only; your
  `channel_dna.md` is not changed. For talking videos (*Cinematic Vlog*), and it needs the AI: without it the draft is
  cut by plain rules, and the page says so.
- **Just Prepare (no edit):** want to cut the video yourself? Pick this mode. It joins your clips in filming order,
  removes silences longer than 3 seconds from the talks and evens out the sound. Scenery clips stay whole. Next to the
  video, `workspace/outputs/prepared/` gets `subtitles.srt`, `transcript.txt`, a list of your clips with their tags
  (`clips.csv`) and 360p copies under their own names, ready for any editing program. It works without a Gemini key;
  only the tags are missing then. It does not remove wind or background noise.
- **`useall` in a file name:** a cinematic shot that needs no cutting (a walk to the beach) can play whole.
  Add `useall` to its file name, for example `DJI_20260929101559_beach_useall.MP4`, or to the name of a shortcut to it.
  In a talking video it is never cut into short cutaways: it plays once, uncut and with music, at the topic change
  nearest to when it was filmed. A long video named this way makes the draft that much longer.
- **Prices in your currencies:** tick lira, dollar, euro, pound or baht under **⚙️ Settings › Show prices also in**.
  When a price is spoken, **Fine-tune** offers a corner tag like “250 baht (376 TL · 7,3 $)”. One click adds it; you can
  edit or remove the text before saving. The day's rates come from [frankfurter.dev](https://frankfurter.dev), without a
  key; nothing about you or your video is sent. Without internet the last known rates are used.
- **Shared B-roll folder (optional):** scenery that fits many videos (a beach, a sunset) can live in one folder.
  Choose it once in **⚙️ Settings**. Every talking draft may then also use those videos as B-roll, never as a
  talk. No copies are made: each video is analysed once (a few Gemini requests the first time) and then kept.
  Music videos (the motorbike mode) use only their own folder.
- **Filler word counter (off by default):** say "um" or "şey" too often? Turn on **Filler word counter** in
  Settings and type the word. Each time you say it, a small counter pops up in the top-left corner, and the
  total shows at the end of the last talking scene. Ordinary uses such as "bir şey" or "her şey" are not
  counted. The time of each word is guessed from its place in the sentence, so a badge can come a little
  early or late. Render the video again after switching it.
- **Told when the AI was weak:** if Gemini was busy and its backup model made the edit, or a video could not
  be tagged, a yellow note above the preview says so. **Retry AI Edit** runs only what is missing, the edit
  and the render. If Gemini still does not answer, the edit you have is kept.
- **The length you chose** is a wish, not a promise: if the story comes out much shorter, the AI looks once more at
  the conversations it left out, but nothing is added just to fill time.
- **Faster on a Mac:** the Mac's video chip also reads the originals while the small copies are made. Windows
  and Linux work as before.
- **Earlier projects:** New Project moves the old one to a list under the settings; **Open** brings it back with
  its edit and videos.
- **Music credits:** the YouTube description in the publish kit ends with the songs that play in the video.
- **iPhone HDR footage:** HLG and PQ clips are converted to standard colours, so they do not look
  washed out next to the other clips.
- **Faster edits:** a draft renders only the scenes you changed.
- **Native folder picker:** click **📁 Browse** (`📁 Seç` in Turkish) to choose your footage folder with the system dialog instead of typing a path.
- **Multiple Gemini keys:** set `GEMINI_API_KEYS` in `.env` as comma-separated backup keys. On a 429 (quota) error Terzi switches to the next key automatically.
- **Local AI for the footage (optional):** a model on your own computer can tag the clips and note what is seen when.
  [How to set it up](#optional-local-ai-looks-at-your-footage).
- **Incremental saving & resume:** tagging results are saved after every clip. If the quota runs out, processed clips are kept and the next run continues where it stopped.
- **Run summary:** shows processed clip count, size (GB) and total raw duration.
- **Clean downloads:** **⬇️ Download** saves the final video named after your folder.

---

## Large Projects / Tips

For very large folders (50+ GB), keep your computer awake so the run isn't interrupted:

- **macOS:** `caffeinate -i python start.py`
- **Windows:** set power settings to "never sleep", or use PowerToys Awake.
- **Linux:** `systemd-inhibit python start.py`

If the quota still runs out, just run again: finished clips are not re-processed.

---

## Troubleshooting

- **"FFmpeg/ffprobe not found"**: install FFmpeg (see Requirements) and make sure `ffmpeg -version`
  works in a new terminal.
- **"Terzi could not be installed"**: check the internet connection and start Terzi again, it goes on with the
  install. If that does not help, delete the `.venv` folder and start it once more.
- **A clip is missing from the draft**: the message under the progress bar names files that could not
  be read, that were copied only in part, or that have an unsupported format such as `.mts`. Copy the
  file from the card again, or convert it to MP4.
- **The first render after an update is slow**: Terzi makes every scene again once. The next renders
  are fast.
- **Port already in use**: `start.py` moves to the next free port by itself. Use `--port` to
  choose a different range.

## Privacy checklist before you push

`git status --ignored` should list `.env`, `channel_dna.md`, `HANDOFF.md`, `workspace/`,
`music/` and your video files as **ignored**. Also review `settings.json`: it may contain local
folder paths from your machine.
