# PeakCut — handoff notes (custom version on this PC)

Written 2026-11-20 for the next AI assistant (e.g. Codex) picking up this work. Read this first, then `AGENTS.md`
in the repo. Everything below was done in one long session with Claude; this file is the full record.

---

## 1. What PeakCut is

PeakCut (https://github.com/haziqahmedqasmi/peakcut) is a local, self-hosted clip maker. You paste a video link
(or upload a file, or record a live stream) and it:

1. downloads the audio (and video), writes a transcript with a local speech model (NVIDIA Parakeet 0.6B via
   sherpa-onnx, **English only**), or borrows YouTube's own transcript when there is one;
2. asks an AI service (Gemini by default; OpenAI, Claude, Grok, Groq, OpenRouter, Ollama also work) to pick the
   best moments, write a hook/title/hashtags, and tidy the captions;
3. renders vertical clips with ffmpeg: layout + burned-in word-by-word captions (`.ass` subtitles) + a heading;
4. can post to YouTube / Instagram / TikTok if accounts are connected (not set up here).

Stack: Python (FastAPI + uvicorn), a single-page dashboard `web/index.html` (no build step, **no Node.js
needed**), ffmpeg, yt-dlp. Data lives in `data/` (jobs, clips, creators, settings, AI key).

Key modules (all in `studio/`):

| File | What it does |
|---|---|
| `server.py` | FastAPI app, all `/api/...` endpoints, CSP header, serves `web/index.html` |
| `jobs.py` | The video pipeline: options, queue/workers, download → transcript → AI → clips, re-makes |
| `render.py` | ffmpeg rendering: layouts (filters), captions (`build_ass`), heading, encode |
| `live.py` | Live stream recording: rolling buffer, AI checks, hand clips, trigger words |
| `brain.py` | AI prompts: finding clips, describing, caption tidy/translation |
| `media.py` | yt-dlp downloads, YouTube transcripts, ffmpeg helpers (`run`, `extract_audio`) |
| `creators.py` | Per-creator settings (defaults for clips and live) |
| `transcribe.py` | Local speech model |
| `posting.py`, `accounts.py` | Posting to platforms |
| `ctx.py` | Per-request/thread context (current user) |
| `stopper.py` | **New (ours)**: the Stop button machinery |

---

## 2. How it is installed on this PC (Windows 11, user `hp`)

- PeakCut lives in **`C:\peakcut`**, cloned at upstream commit **`1bef2b4`** ("Made to work on game streams (#28)").
- Python: a private venv **`C:\peakcut\.venv`** with **Python 3.12**. The system also has Python 3.14, which
  **breaks PeakCut** (numpy 2.2.6 has no proper 3.14 wheel; an experimental MINGW build crashes on import). Always
  use the venv.
- ffmpeg and Git installed with winget (`Gyan.FFmpeg`, `Git.Git`).
- The speech model is downloaded to `C:\peakcut\data\models\` on first start (~480 MB).
- **Start PeakCut** with `PeakCut.bat` on the Desktop (runs `C:\peakcut\.venv\Scripts\python.exe -m studio.server`
  in `C:\peakcut`), then open http://127.0.0.1:8765. Keep the black window open.
- **Restart rule:** Python changes only load when PeakCut restarts (close the window, start again). `web/index.html`
  is read from disk on each page load, so page-only changes need just a browser reload (Ctrl+F5). Several
  "it doesn't work" reports in this session were simply PeakCut not restarted.
- AI key: set in the dashboard (Settings → AI). Stored in `C:\peakcut\data\ai.json` (takes precedence over `.env`).
  `GET /api/ai` shows provider/model and `key_hint` (last 4 chars).
- `C:\peakcut\.env` exists and contains one line (the user added it via PowerShell; Claude's file tools may not
  write `.env` files):
  `PEAKCUT_ALLOWED_SITES=youtube.com,youtu.be,twitch.tv,kick.com,facebook.com,fb.watch,instagram.com`
- One creator exists: **CRICKET JUNOON** (`cricket-junoon`), a YouTube live channel (Urdu/Hindi commentary).
  Auto-record is **off**, autopost off.

Files on the Desktop:

| File | Purpose |
|---|---|
| `PeakCut-Setup.bat` | One-click installer for a new Windows PC: winget Git/Python 3.12/ffmpeg, clone to `C:\peakcut`, venv, requirements, creates `PeakCut.bat`, starts PeakCut. Re-running does `git pull --ff-only` (fails harmlessly because of local changes) |
| `PeakCut.bat` | Normal starter |
| `Start PeakCut.bat` | Older starter from early in the session (uses `py -3.12` without the venv); not needed |
| `peakcut-custom.patch` | **All our code changes** as one `git diff` against `1bef2b4` (~98 KB). Apply on another PC with `git apply` |

**None of the changes are committed or pushed.** They exist only as uncommitted modifications in `C:\peakcut` and
in `peakcut-custom.patch`. `git status` there shows them. Upstream `git pull` will conflict with them.

---

## 3. Everything we changed (in order), and where

All changes are in: `studio/jobs.py, render.py, live.py, server.py, creators.py, ctx.py, media.py, posting.py`,
the new `studio/stopper.py`, and `web/index.html`. (~734 lines added, 111 removed.)

### 3.1 "Cut exactly these times (no AI)" — exact clips
*Why:* the user wanted to clip e.g. 7:20–9:28 without the AI choosing.
- `jobs.DEFAULTS["exact"] = False`; `clean_options` validates it; with `exact` both `range_start` and `range_end`
  are required and the length must be 3 s … `MAX_CLIP`.
- In the pipeline (`_run_job`), when `exact`: no AI is called; blocks are only transcribed; after the loop one clip
  is created with `brain._tidy(...)` at exactly `lo..hi`, flagged `clip["manual"] = True`, hook empty, title = video
  title. Errors clearly if the times are past the end of the video.
- Clip creation was refactored into a local helper `add_clip(c, face)` inside the pipeline (used by both modes).
- Captions for `manual` clips skip the AI tidy step (words as heard).
- UI: "Part of the video" box has a checkbox `#o_exact`; From/To are text inputs parsed by `parseTime()` which
  accepts `7.5` (minutes), `7:20`, `1:02:30`.

### 3.2 Long videos download only the needed part
*Bug found:* a 75 s clip from an 11.5 h video downloaded the whole video (21.8 GB) and hit the clip timeout.
- `jobs.py`: `pieces = span > LONG_VIDEO or meta["duration"] > LONG_VIDEO or meta["duration"] <= 0`
  (LONG_VIDEO = 40 min). Videos over 40 min are always fetched per clip via `media.download_section`.

### 3.3 Live streams: "Use AI" switch + "Clip exact times"
- `creators.DEFAULTS["live_ai"] = True` (bool setting). `live.Session.ai_on()` reads it live.
- With AI off: the analysis loop clears spikes/"clip" words and sends nothing to the AI; hand clips
  (`_manual_step`) get no `brain.describe`, are flagged `manual`, captions as heard; facecam detection gets no AI.
  Creator trigger phrases ("clip that") still clip (they never needed AI).
- `live.Session.clip_range(start, end)`: clip an exact part of the recording (seconds since recording started),
  validated against what is recorded and what is still in the buffer (default 20 min, creator setting
  "Minutes of live stream to keep").
- `POST /api/live/{jid}/clip` accepts `{start, end}` (or the old `{seconds}`).
- UI: live card has a "Use AI" checkbox (`data-liveai`, saves the creator setting) and a "Clip exact times" button
  that opens a dialog (`clipTimesDlg`) — a dialog because the live card is re-rendered every second.
  Creator form has "Use AI while recording".
- Live publishes `ai_on` in its status.

### 3.4 Clips up to 20 minutes
- `jobs.MAX_CLIP = 20 * 60` used by exact clips, the editor re-make, live `clip_range`, and `LIMITS["max_len"]`.
  Creator `max_len` limit also 1200. UI "Longest" stepper max 1200.
- Clip time allowance grows with length: `jobs._clip_allowance(clip) = CLIP_MINUTES*60 + 4*length`.
- `render.py` ffmpeg timeout: `max(RENDER_SECONDS, 3 * (end - start))`.

### 3.5 Stop button for videos being made
- New `studio/stopper.py`: a `ContextVar` holds which job a thread works for; `subprocess.Popen.__init__` is wrapped
  so every program started for a job is remembered; `stop(jid)` kills them and marks the job; `check()` raises
  `Stopped` at checkpoints; `working_on(jid)` context manager.
- `ctx.bind` now copies the **whole** contextvars context (so worker threads know the job too).
- `media._ydl` adds a progress hook that calls `stopper.check()` (downloads stop at the next piece).
- `jobs.stop(jid)`, `jobs._finish_stopped(job)`: finished clips are kept; others marked
  `STOPPED_CLIP`; job ends `done` ("Stopped by you, N clips made") or `error` ("Stopped by you.").
  Checkpoints in the pipeline (before audio download/extract, each block, before AI, transcription progress,
  `make()`, `_wait_for_clips`). Worker skips jobs/clips no longer `queued`. `request_render` clears a stop.
- `POST /api/jobs/{jid}/stop`. UI: red "Stop" button on any video being made or with a clip being re-made
  (`data-act="stopjob"`), with a confirm.
- Tested: stopping mid-render ends ffmpeg in <1 s; mid-transcript; queued job never runs; re-make after stop works.

### 3.6 Links from any allowed site (Facebook/Instagram)
*Bug found:* the page had its own hard-coded YouTube/Twitch/Kick regex, so `.env` additions were ignored.
- `/api/status` now returns `"sites": list(config.ALLOWED_SITES)`; the page's `looksLink()` / `siteNames()` use it.
- Facebook public videos should download via yt-dlp; not tested with a real link from here.

### 3.7 Landscape 16:9 layout
- `render.LAYOUTS["landscape"]`; `render.frame(layout)` → `(1920, 1080, 0.7)` for landscape else `(1080, 1920, 1.0)`.
  `build_ass(..., layout)` and `_hook_events(..., fw, k)` are frame-aware; `_filter` landscape = whole picture fit
  into 1920x1080 over a blurred copy.
- `posting.py`: landscape clips go to YouTube without `#Shorts` and with a `watch?v=` link.
- UI: wide layout tile, wide clip cards (`.shot.wide`), wide editor (`.editor.wide`).

### 3.8 Caption language (English only for now)
*Bug found:* an English GTA video got Arabic captions because YouTube labelled its transcript `ar-orig`; the
exact-time clip skipped the AI, so the Arabic was only romanised into gibberish.
- `jobs.DEFAULTS["caption_lang"] = "en"`, `jobs.CAPTION_LANGS = {"en": "English"}` (add languages here).
- `_caption_words(job, clip, words, off, src)`: if English is wanted and the job's transcript language is not
  English, it runs our own English model on just the clip's audio (`_hear_clip`, cached on the clip as
  `heard_words/heard_for`) and uses it if `_looks_english()` (≥20 % common English words). Otherwise: AI clips get
  YouTube English captions / AI translation as before; manual (no-AI) clips get YouTube English captions or
  **no captions** rather than gibberish. Cache key span now uses `want + "3"`.
- `/api/status` returns `caption_langs`; UI select `#o_caplang` next to "Generate captions".

### 3.9 Split screen layout (two hand-drawn parts stacked)
- `render.LAYOUTS["split"]`; `render.clean_split(v)` validates
  `{"top": [x,y,w,h], "bottom": [x,y,w,h], "ratio": 0.25..0.75}` (fractions of the source picture);
  `_split_filter` crops each part with `iw/ih` expressions (robust to pieces of different sizes), scales/crops to
  fill 1080 × (1920·ratio) and 1080 × rest, `vstack`. Heading at y=170, captions on the seam. Split with no parts
  falls back to the blur layout.
- Stored on clips (`clip["split"]`), job options (`split`), creators (`split`, applied to new jobs and live clips).
  `request_render` accepts `split`.
- `GET /api/jobs/{jid}/clips/{cid}/frame` → a JPEG still of the clip's **source** (needs `clip["src"]` or
  `job["source_path"]` on disk; 409 with a clear message if the source was deleted).
- UI: editor shows "Set the two sections…" when Layout = Split screen → `splitDlg()`: draggable/resizable boxes
  (orange = top, blue = bottom; the smaller box is always on top so it can be grabbed), a live 9:16 canvas preview
  that mimics the renderer's centre-crop, top-height slider, swap, "Use for every clip of this video", "Use for
  <creator>'s future clips". Sends `{layout:"split", split}` to the re-make endpoint.
- **CSP gotcha:** the page's CSP is `img-src 'self' data:` — `blob:` images are blocked ("The source image cannot
  be decoded"). The frame is loaded via fetch → FileReader → `data:` URL.

---

## 4. Other things learned (don't repeat these mistakes)

- Parakeet is **English only**. Urdu/Hindi speech (songs, cricket commentary) gives 0 words or nonsense English;
  AI clip-finding then says "nothing clip-worthy". Use exact times and/or turn captions off for those.
- A 32-second video is too short for the AI mode to be useful; exact times work.
- PeakCut serves `web/index.html` fresh but Python code only on restart.
- When copying files to the PC through Claude's device bridge, one write once delivered a stale copy; after every
  write the file sizes were compared with the local versions. Worth doing the same.
- `.env` files can't be written by Claude's remote tools; the user ran PowerShell `Add-Content` instead.
- YouTube downloads have worked on this PC. Another chat claimed recent yt-dlp needs **Deno** and
  `yt-dlp[default]` for YouTube; if YouTube downloads ever fail ("JS runtime"/"n challenge" errors), run
  `winget install -e --id DenoLand.Deno` and
  `C:\peakcut\.venv\Scripts\python.exe -m pip install "yt-dlp[default]==2026.10.21"`.
- Disk: some big source files remain from tests (e.g. `data\users\u_local\jobs\20261119-181323-c77bf59a30\source.mp4`
  21.8 GB, `...\20261119-183946-3851476641\source.mp4` 12.9 GB). The user was given a PowerShell one-liner to delete
  `source.mp4`, `*.src.mp4`, `*.src.ts` under `C:\peakcut\data\users` but it appears not to have been run. Deleting
  sources disables re-make and the split-screen frame for those clips.

---

## 5. How the changes were tested

The Claude sandbox couldn't install PeakCut's packages, so tests ran with stub modules for fastapi/httpx/
sqlalchemy/sherpa_onnx/yt_dlp, a fake `transcribe.transcribe`, and **real ffmpeg renders** of generated test
videos (frames inspected visually). The drag-and-drop dialog was tested in headless Chrome (Playwright), including
PeakCut's real CSP. Upstream tests exist in `tests/` (`python tests/run.py`) but were **not** run against these
changes — running them on the PC with the venv is a good first step:
`C:\peakcut\.venv\Scripts\python.exe tests\run.py`

---

## 6. Open items / ideas

- Push the changes to GitHub (branch) so they aren't lost on `git pull` — needs the user's go-ahead and repo access.
- Choosing Split screen in the main Options only works once a creator has saved parts (no frame exists before
  download).
- More caption languages (`CAPTION_LANGS`) — would need translation for non-English, or a multilingual model.
- Live features (Use AI off, exact times) were tested with a simulated session only, not a real stream.
- Facebook/Instagram links: setting is in place; not tested with a real download.
- Separate project from another chat: a "@IRONALDOX" streamer-clip editing style (word-by-word captions coloured by
  meaning with glow, "quoted" speech and *asterisk* narrator comments, colour flashes that fade over ~0.4 s on
  reactions, escalating effects, shake, meme ending). It exists as a Claude skill `/streamer-clip-edit-style`; it
  could become a PeakCut caption style/effects layer in `render.build_ass` + `_filter`.

## 7. Applying the changes to another PC

1. Install plain PeakCut (`PeakCut-Setup.bat`), close it.
2. In `C:\peakcut`: `git apply --check peakcut-custom.patch` then `git apply peakcut-custom.patch`
   (if upstream moved on: `git checkout -b custom 1bef2b4` first).
3. Add the `.env` line from section 2. Start with `PeakCut.bat`. Add the AI key in Settings → AI.
4. To regenerate the patch after more changes: in `C:\peakcut`, `git add -N studio/stopper.py` then
   `git diff > peakcut-custom.patch`.
