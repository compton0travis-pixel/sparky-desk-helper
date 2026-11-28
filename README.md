# Desk Helper (Sparky)

A small, offline desktop companion. Sparky floats above your other windows; click him and a Windows-XP-style chat
bubble opens. Drop a file or folder on him, type what you want in plain English, check the plan, press **Run**.

Everything is done by ordinary tools (ffmpeg, Pillow). A small local model (optional) only turns unusual phrasings
into one JSON action from a fixed list; it can never run commands. Without Ollama, the rule parser handles the
common phrasings, fully offline.

## Requirements
- Windows 10 or 11
- Internet once, for **Setup.bat** (Python packages and, if needed, a copy of ffmpeg)
- Optional: [Ollama](https://ollama.com) with `qwen2.5:3b-instruct` (or any installed qwen2.5 model) so unusual phrasing and chat work. Without it, the built-in phrase rules still handle common requests fully offline. The model runs on CPU only and unloads 30 seconds after the last use.
- Optional: a Jellyfin server on the local network, if you want TV/Chromecast playback control. The server URL and API key are asked for on first use and stay on this PC.

## Safety
A plan is shown and waits for **Run** / `yes` before anything that changes files. Anything other than a yes cancels a waiting plan. Sparky **never deletes or overwrites**; new files get a suffix (`_2`, `_3`...) and replaced library originals go to the folder you set as `library.death_row`. System folders are skipped.

## Install (Windows 10/11)
1. Unzip anywhere. Double-click **Setup.bat** (one time, needs internet). It checks Python 3, creates a private
   `.venv`, installs Pillow (+ optional drag-and-drop and tray icon), finds ffmpeg (PATH, the winget copy, or
   downloads a static build into `bin\`), offers to pull `qwen2.5:3b-instruct` into Ollama, and offers dictation.
2. Double-click **Run.bat**. (**Debug.bat** is the same with a console, for error messages.)

## Using it
- Drag a file or folder onto Sparky (or **File...** / **Folder...** in the bubble). Folders run the same task on every
  matching file (not subfolders).
- Type e.g. `convert to mp4`, `crop to 1:1`, `crop the black bars`, `zoom 2x on center`, `slow to half speed`,
  `resize to 1080p`, `extract audio as mp3`, `make a gif of 0:10-0:15`, `rotate 90`, `compress under 25MB`,
  `convert png to jpg`. Say `help` for the list.
- Chain steps with "and" / "then": `crop to 1:1 and convert to mp4` becomes a multi-step plan (library jobs can't be chained). Small typos (`cropt`) are fixed automatically.
- Sparky shows the plan (operation, settings, output path). **Run**, Enter on an empty box, or typing `yes` starts it. `cancel` drops it. While a job runs, type `cancel` or press its Cancel button; a cancelled job is reported as Cancelled and leaves no partial file.
- Outputs are written next to the input with a suffix (`clip_speed0p5x.mp4`). Inputs are never overwritten, and an
  existing output is never overwritten (`_2`, `_3`...).
- Right-click Sparky: choose a character (Sparky, Clip, Rosie, Loop), always-on-top, Jellyfin setup, hide, quit.
  Drag him anywhere; he remembers his spot. Tray icon (if pystray installed): show/hide, quit.
  **Ctrl+Alt+S** shows/hides him (Windows).
- **Mic** (hold) or hold **F9**: offline dictation (faster-whisper `base.en`, CPU int8). Text lands in the box; you press Send.
  The speech model loads on first use and unloads after 60 s idle. Optional: if it isn't installed the button just says so.

## Toolbox (v3): 39 more ops, all whitelisted and validated

Type `help` for categories, `help files` / `help pc` for examples. Read-only helpers (marked *) answer immediately; everything else shows a plan first. Nothing deletes or overwrites; moves/renames show a dry-run list first; new files get a suffix (`_short`, `_cast`, `_joined`...) or a new folder.

| category | tools |
|---|---|
| Video & Shorts | `shorts`, `frame`, `mute`, `concat`, `remux_chromecast` |
| Audio | `volume`, `normalize`, `trim_silence`, `strip_metadata` |
| Images | `image_filter`, `add_text`, `contact_sheet`, `images_to_pdf`, `strip_metadata` |
| Documents & PDF | `pdf_merge`, `pdf_extract`, `pdf_split`, `pdf_text`, `pdf_info`* |
| Files & folders | `bulk_rename`, `find_duplicates`*, `move_duplicates`, `organize_files`, `largest_files`*, `find_files`*, `zip_folder`, `unzip`, `file_hash`* |
| My PC (read-only) | `pc_health`*, `pc_status`*, `pc_temps`*, `kernel_power`*, `temp_files`*, `top_processes`*, `net_check`* |
| Quick utils | `calc`*, `units`*, `timer`*, `clock`*, `random`* |

Examples: `make a short from 0:10-0:40` (1080x1920, blurred-fill or `cropped`, max 60 s), `make a chromecast copy` (new `_cast.mkv`; original untouched), `join these videos` (folder), `louder by 50%`, `normalize the audio`, `make it black and white`, `add caption "Hello" at the top`, `turn these images into a pdf` (folder), `merge the pdfs`, `extract pages 2-4`, `zip this folder`, `unzip this`, `rename all to lowercase` / `add prefix "2026_"` / `number them`, `find duplicates` then `move the duplicates aside` (to `_duplicates`; first copy stays), `organize by type`, `what's taking up space`, `find pdf files bigger than 50 MB`, `pc status`, `how hot is my gpu` (nvidia-smi), `kernel power 41 count last 30 days`, `how big are my temp files` (never deletes), `what's using my memory`, `am I online`, `15% of 240`, `72 f to c`, `remind me in 10 minutes to stretch`, `days until christmas`, `flip a coin`, `make a password`. `pc status and temps` runs two helpers. `copy that` puts the last answer on the clipboard.

**Jellyfin on the TV:** `open jellyfin`, `list jellyfin devices`, `pause the TV`, `seek to 35 minutes`. Starting a specific title or a random episode is composed by the local AI helper from a few primitives (`search_library`, `get_episodes`, `play_on_device`) and shown as a plan first. If the TV isn't an active Jellyfin session, Sparky will tell you to open the app on the TV (or cast once) rather than fail silently.

**Chat:** start a message with `chat:` (or just type something that isn't a built-in command) and, if Ollama is running, the local model answers in a few sentences (display only, never executed; no web access). If a request isn't recognised, Sparky re-checks that Ollama is up (and will use any installed qwen2.5 model if the configured one is missing) and asks the helper before giving up. With no Ollama, everything above still works.

**Update in place:** extract the new zip *over* your existing `DeskHelper` folder (Replace files). `.venv\`, `bin\`, `models\`, `config.json` and `%LOCALAPPDATA%\DeskHelper\` (Jellyfin settings, Sparky's position, logs) are not in the zip, so they are kept. Then double-click **Run.bat**: it notices `DEPS_VERSION` changed and installs the new packages (pypdf) once, quietly (needs internet that one time; if offline, only the PDF tools are unavailable until you run Setup.bat). Don't delete the old folder first.

## Files, folders and PC care (v5)

All of this goes through the same rule: a plan is shown first, nothing is ever deleted or overwritten (names get `_2`), system folders are skipped. Anything you say that isn't "yes" cancels a waiting plan.

* **Typed paths**: `F:\Documents`, `the F: drive`, `my desktop / downloads / documents` work inside a sentence.
* **Read**: `read this pdf`, `what does it say about rent?` (PDF, Word .docx, text; no OCR). **Search**: `find my files about taxes` (names and contents). **List**: `what's in my downloads`.
* **Organize by content**: `organize F:\Documents by what's in them` (add `and rename them` to name files from their contents). Preview, batches of 120, topic folders with type folders as the fallback, logged so `undo last organize` works. When nothing fits it says why.
* **Primitives you can combine in one plan**: make folder, copy, move, rename, write a text file, add a note, open a folder/file, start a Windows tool or Start Menu app. `make a folder called Taxes and move the pdfs into it` is one preview.
* **Save the chat**: `save our chat to my desktop`.
* **PC care**: `why is my PC slow/hot` (verdict, likely causes, readings), `why did my PC shut off` (Event Viewer: Kernel-Power 41, blue-screen codes, GPU driver resets, WHEA, disk errors; plus the rolling log if on), `turn on the rolling log` (off by default; one tiny sample a minute while Sparky runs), `will this play on the chromecast` (ffprobe vs Chromecast Ultra formats), `what's taking up space on F:`, `shut down when done` (asks first, 60 s warning, `abort shutdown`; only after every step succeeded).
* **Honesty**: `can you X?` is answered from the real tool list. The chat model is told it can't act, and any reply claiming an action happened is stripped. The mapper only gets Jellyfin ops when you mention Jellyfin, the TV, movies or shows.
* The local model runs on CPU only (`num_gpu 0`), keeps 4096 tokens of context (the last ~6 turns are included) and unloads 30 s after the last use.

## PC monitoring (v5, read-only)

Ask in plain words: `how's my pc doing`, `why is my pc slow`, `what's using my gpu`, `cpu usage per core`, `how much ram is left`, `drive health`, `what's my network speed` / `ping`, `uptime`, `any crashes` (Kernel-Power 41), `what's using my cpu`. A health summary leads with a one-line verdict ("looks healthy" or "Heads up: ..."). Anything the rules miss goes to the local model, which maps it to `pc_health` and is also handed the latest readings when you chat about them.

* CPU % and per-core load, RAM and swap, uptime: `psutil`.
* GPU load, VRAM, temp, power, fan, and GPU processes: `nvidia-smi` if present (on Windows it often cannot list games or browsers; it says so).
* CPU temps: only if LibreHardwareMonitor or OpenHardwareMonitor is running (WMI). Otherwise it says "CPU temp unavailable" plainly instead of guessing. GPU temp still comes from nvidia-smi.
* Disk space per drive, plus SMART health/wear/hours via Windows storage counters (cached 10 min; may need admin on some systems).
* Network: up/down rates and a TCP ping (to 1.1.1.1:53, no admin, labelled as TCP).
* **Live mini-monitor**: the `Monitor` button, or say `show monitor` / `hide monitor`. Bars for CPU, RAM, GPU, VRAM plus net rates, refreshed every 2 s only while the bubble is open. Closing the bubble stops all polling. It never launches PowerShell.

Update in place: this version adds `psutil`; `Run.bat` installs it once on the next start (needs internet that one time). Your config and Jellyfin key are untouched.

## Operations (the original whitelist)
| op | what |
|---|---|
| convert | video->mp4/mkv/webm/mov/avi/gif or audio; audio->mp3/wav/flac/ogg/m4a/aac; image->png/jpg/webp/bmp/tiff/gif |
| crop_aspect | centre-crop to a ratio (1:1, 16:9, 9:16...) |
| crop_box | crop to WxH (centred, or `at x,y`) |
| crop_black_bars | detect (cropdetect / pixel scan) and remove bars; says so if there are none |
| zoom | zoom 1-8x on centre or a corner/edge, same output size |
| speed | 0.1x-8x, keeps audio pitch (video and audio files) |
| resize | `1080p` (short side), `800 wide`, `50%` |
| extract_audio | mp3/wav/flac/ogg/m4a/aac |
| gif | start-end, fps, width (max 60 s) |
| rotate / flip | 90/180/270 clockwise; horizontal/vertical |
| compress | optional "under N MB" (video bitrate maths + retries; images by JPEG quality) |
| trim | start and/or end (re-encodes, so cuts are exact) |

### Media Librarian jobs (Windows library paths are in `config.json` -> `library`)
| op | what | changes files? |
|---|---|---|
| probe | resolution class (SD/HD/4K), codecs, flags: AV1, Opus/DTS, DVD SAR 1:1, broken frame rate, stream length mismatch | no |
| fix_audio_compat | Opus/DTS -> EAC3 (5.1) / AAC (stereo), video copied; verify; swap | yes, via the replaced-originals folder |
| fix_aspect | stream-copy `-aspect 16:9` or `4:3`; verify; swap | yes, via the replaced-originals folder |
| detect_bars | cropdetect at 3 points, most common crop per point; says "consistent" or "leave it" | no |
| verify_upscale | size, A/V length, frame rate, length vs original beside it | no |
| organize_films | scene name -> `Films\Title (Year)\Title (Year).ext` (+ subtitles); unclear titles and TV episodes are left for you | yes (moves) |
| drive_space | free space on configured library drives (or every attached drive if that list is empty), plus the size of the replaced-originals folder | no |
| jf_refresh | full Jellyfin rescan, only if nothing is playing (beta) | no |

Hard rules, enforced in code: **never delete or overwrite**. Replaced originals move to a mirrored path under the
replaced-originals folder you set in `config.json` (`library.death_row`) and a line is appended to `_move-log.txt`
there. New files are written to a temp name (`*.fix.mkv`), checked (length within 2 s, audio/video within 0.5 s) and
only then swapped; a failed check keeps the original. Files Jellyfin reports as playing are skipped (needs the
Jellyfin key; without it the preview warns you). Folder names on the `library.protected` list (defaults: `music`,
`original audio`) are refused. Moving jobs show their exact moves in the preview and wait for your Run.
Jellyfin URL and API key are asked for on first use (right-click Sparky -> Jellyfin setup), stored only in
`%LOCALAPPDATA%\DeskHelper\user.json`, sent only in the Authorization header, never shown, never logged, never in the zip.
Not built (needs your judgment): crop values, Video2X runs, AV1 re-encodes, duplicate choice, collections, emptying the replaced-originals folder.

## Compute
ffmpeg runs below-normal priority with 4 threads (`ffmpeg_threads`). The model is called on demand with `num_gpu: 0`
(CPU only, `force_cpu`), `num_ctx: 4096`, `keep_alive: 30s`. Dictation is CPU int8. Nothing runs while you aren't asking.

## config.json (optional)

Copy this next to `Setup.bat` / `Run.bat` and edit the paths. If the file is missing, built-in defaults are used
(library folders start empty: set them here before using film-library fixes or organize). `drives` left as `[]`
means every attached drive is listed for `drive_space`.

```json
{
  "model": "qwen2.5:3b-instruct",
  "use_llm": true,
  "force_cpu": true,
  "num_ctx": 4096,
  "keep_alive": "30s",
  "ffmpeg_threads": 4,
  "always_on_top": true,
  "toggle_hotkey": "ctrl+alt+s",
  "character": "sparky",
  "library": {
    "films_dir": "D:\\Media\\Films",
    "death_row": "D:\\Media\\Replaced originals",
    "drives": [],
    "protected": ["music", "original audio"]
  },
  "dictation": {
    "enabled": true,
    "model": "base.en",
    "hotkey": "F9"
  }
}
```

`films_dir` is required for `organize_films`. `death_row` is required for `fix_audio_compat` and `fix_aspect` (originals are moved there, never deleted). Other keys: `model`, `use_llm`, `force_cpu`, `ffmpeg_threads`, `character`, `sprite_scale`, `always_on_top`, `toggle_hotkey`, `dictation.*`.

## Tests
`python tests/selftest.py` (headless; needs ffmpeg) covers the parser, validation, every op on generated media,
library jobs, a mock Ollama and mock Jellyfin. `DH_TEST_WAV=speech.wav python tests/selftest.py` adds dictation.
`tests/llm_eval.py` scores a real Ollama model on 20 unusual phrasings.
