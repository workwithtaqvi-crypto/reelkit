# Reelkit - website showcase reels (9:16, 1080x1920, 30 fps)

## Windows: no install needed
Go to the **Releases** page of this repo -> download **ReelKit-Windows.zip** -> unzip -> double-click **ReelKit.exe**.
Python, ffmpeg and the font are already inside. (If SmartScreen warns: More info -> Run anyway; the app is not code-signed.)
The app is built automatically by GitHub Actions on every push to `main` (see `.github/workflows/build-windows.yml`).

Everything below is for running from source (Mac/Linux, or if you want to modify it).

Builds the exact 4-part structure from your reference reels:

| # | Segment | Default time | What you get |
|---|---------|--------------|--------------|
| 1 | Hook | 0-2.0s | your vertical desk/PC clip + 3 bold centered lines (2 hook lines + `PART n`) |
| 2 | Homepage | 2.0-4.0s | browser bar (site name + URL) + hero, slow controlled zoom-in (never leaves the frame) |
| 3 | Content | 4.0-6.5s | smooth vertical scroll through the main content grid/features |
| 4 | Clip + outro | 6.5-9.8s | your short 16:9 clip, then it blurs smoothly and `FOLLOW` / `FOR MORE` fades in |

All durations are editable. Total default length: 9.8s.

## Why it is light on a low-end PC
* No zoompan / filter graphs / effects: every frame is drawn once with Pillow (sub-pixel accurate = no jitter, no random zoom)
  and piped to ffmpeg's x264 encoder. About 300 MB RAM, one CPU core mostly.
* `preview` makes an instant contact sheet (seconds, no video). `build --draft` makes a 540x960 test video very quickly.
* Safe margins are built in: the website is shown as a card inset 4% from the sides and fitted by WIDTH, so text is never cropped, and the
  zoom is clamped to stay inside the frame. Preview shows TikTok/Reels UI zones in red and the safe area as a green box.

## Setup (once)
1. Python 3.9+  and  **ffmpeg** on PATH (Windows: `winget install ffmpeg`).
2. `pip install pillow`
3. Auto-capture works out of the box using the Edge/Chrome already on your PC (`--headless` path). Optional upgrade for
   smarter capture (cookie banners, auto-detects where the content grid starts): `pip install playwright && playwright install chromium`.
   Or just supply your own screenshots (see below).
Check with: `python reel.py doctor`

## Easiest: the web UI
`python reel.py serve`  -> opens http://127.0.0.1:8765 (local only).
Type the name, URL and hook lines, upload your hook/transition clips, then **Capture -> Preview -> Draft -> Export**.

## Command line
```
python reel.py new toolzy --url https://toolzy.com --title Toolzy --hook "SECRET WEBSITES" "YOU NEED TO SAVE" --part 21
# put hook.mp4 and transition.mp4 in projects/toolzy/assets/   (any aspect/length; they are cover-fitted and looped)
python reel.py capture toolzy            # or save homepage.png + content.png into assets/ yourself
python reel.py preview toolzy            # projects/toolzy/preview.png
python reel.py build toolzy --draft      # fast 540x960 check
python reel.py build toolzy              # projects/toolzy/reel.mp4  (1080x1920)
```
Files named `hook.*`, `transition.*`, `homepage.*`, `content.*`, `music.*` in `assets/` are picked up automatically.

### Your own screenshots
* `homepage.png`: the landing page. Portrait (about 9:16) is best; the browser bar is drawn on top with your site name + URL.
* `content.png`: the page below the hero. **Tall is fine**; it scrolls. Set `content_scroll.start_y` (pixels in that image) if the
  grid doesn't start at the top.
* Auto-capture options: `--selector ".grid"` (where the content scroll starts), `--width 760` (more desktop-like layout, smaller text),
  `--mobile`.

## project.json knobs (all optional)
`timing` (hook/home/content/clip/outro/blur_ramp), `framing.margin_x`/`margin_y` (safe margin), `framing.zoom_end` (1.045 = 4.5%),
`framing.content_scroll` (how far it pans, in screens), `framing.bar` (browser bar on/off), `framing.clip_layout` ("band" like your
references, or "fill"), `captions.home`/`captions.content` (small optional caption pill), `style.font`, `style.scrim`, `audio.*`, `fps`.

## Notes
* Fonts: Poppins Bold is bundled in `fonts/` (SIL Open Font License). Replace with any bold TTF via `style.font`.
* Missing hook clip -> plain gradient; missing transition clip -> blurred site hero. A warning is printed.
* Music is optional (trimmed to length, 0.8s fade-out). No music = silent video.
* You are responsible for the rights to the clips you use (hook/transition footage, music, site screenshots).

## Licenses
Poppins: SIL Open Font License. The Windows build bundles an FFmpeg GPL build (https://github.com/BtbN/FFmpeg-Builds; source at ffmpeg.org).
