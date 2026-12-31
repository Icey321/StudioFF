# StudioFF (FaceFusion-NK) project rules

- Any StudioFF test run from Claude (a test script, `--screenshot`, anything that builds
  `Session()` or `MainWindow`) MUST first set `FFSTUDIO_DATA_DIR` to a copy in the
  scratchpad. Nik's real settings (`%APPDATA%\StudioFF`) are NOT shielded from Claude: on
  2026-10-29 a test without it wiped his source faces, names and a face mapping.

- StudioFF supports only the tested FaceFusion v4 commit (`TESTED_FACEFUSION_COMMIT`, now 3f1d1af,
  2026-12-30) and newer. FaceFusion v4 is not released, so nobody has an older one installed: when
  FaceFusion changes, change StudioFF to match and move the tested commit up. Never add or keep code
  for older FaceFusion commits (Nik, 2026-10-30; restated 2026-11-24).
  Facts StudioFF relies on: the CLI output (`cli.0 ┬ module  message` log lines, `•` progress lines in
  38;5;250/244 colors, `│` tables; the runner turns each log line into `[module] message`, and error,
  console and benchmark parsing read that), and `face_selector.calculate_face_distance` returning 0 to 1.
  Face maps go by lane: `--face-selector-map "<frame>:<face> to <lane>"` picks the target faces, `--face-swapper-map
  "<source>:<face> ... to <lane>"` the source faces for them. FaceFusion's own default uses the first source only, so every
  run with sources passes `source_face_maps` (`face_mapping.py`) to blend them all. A source counts by its place in the
  whole `-s` list, audio included.
  `--face-selector-genders` and `--face-selector-races` take lists and default to every choice; StudioFF's rows pick one
  (`SINGLE_CHOICES` in `schema.py`), Any is every choice. `content_check.py` matches the text of FaceFusion's `detect_nsfw`
  vote and loses its scores when that text changes.
  The Webcam page relies on the web API (`facefusion.py api`, the `started API on` log line, `FACEFUSION_API_KEY`):
  `POST/PUT/DELETE /session`, `GET /capabilities`, `PUT /state` (pixel boost may be a size of any swapper model), `POST /assets?type=source` (64 to 4096 px a side), and the `/stream` WebSocket (subprotocol
  `access_token.<token>`, encoded image in, image out).

- FaceFusion Install and FaceFusion Updates (check, Use Tested Version, Update to Latest, Go Back)
  are hidden for now with `FACEFUSION_MANAGEMENT = False` in `ffstudio/__init__.py`. The code stays.
  Nik decides later whether to bring them back or keep a separate full version (Nik, 2026-11-07; "stay hidden for now", 2026-12-25).
  While hidden, release notes drop the "press **Use Tested Version**" sentence below.

- Every GitHub release's notes start with the FaceFusion it was tested with, never "or newer"
  (newer FaceFusion commits can break StudioFF) (Nik, 2026-11-01):
  "**Tested with FaceFusion v4 commit <7-char> (<date>).** Go to StudioFF's **FaceFusion** settings
  and press **Use Tested Version** for best compatibility."
  FaceFusion v4 reports no version number, so the commit is the version.

- Nik works on this project only on his home PC, so the to-do list stays in Claude's
  memory (`deferred-features-oct-2026.md`), not in a file in the project.

- Nothing is installed on the user's PC without first saying what it is, how it is installed,
  roughly how big it is, and asking (install.ps1 asks Y/N; the app shows a MessageBox) (Nik, 2026-11-01).

- Fewer options to think about: when one option (or Face Mapping, or a page like Batch) makes other
  options irrelevant, gray those out with a short reason under the label, using `OptionRow.set_lock`
  / `SettingsColumn.set_locks` (or `REQUIRED_CHOICES` for "only used while X is checked") (Nik, 2026-11-01).
  An option group whose options are ALL grayed out hides until one applies (`OptionPanel.refresh_visibility`,
  `OptionRow.applies`) (Nik, 2026-11-02).

- User-facing text (README, app) never says a feature "needs ffmpeg": install.ps1 installs it, so the note
  only makes people think they must install something (Nik, 2026-11-27). The Linux/macOS manual steps may list it.

- Times shown to the user (how long a run or preview took) read as seconds under a minute
  ("42.3 s") and as minutes:seconds from 60 s on ("1:24"). Use `format_seconds` from
  `ffstudio/media.py`; a running clock uses `format_length`.
- A finished run's time shows once, as "Total m:ss" beside the progress bar, not again in
  the status line.

- The Benchmark page runs on FaceFusion's default settings, never Studio's (those change over time). Only what its Test
  panel offers can differ (`benchmark_values` in `pages/benchmark.py`). The panel leaves out Age Modifier, Face Debugger,
  Face Editor, Frame Colorizer and Lip Syncer, and the results history shows the processors used (Nik, 2026-12-30).
