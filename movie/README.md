# Movie pipeline — `build_movie.py`

An audio-first pipeline that turns `act1.json` into `output/Act1_Final.mp4` (1080p, 30 fps, H.264 and AAC, with burned-in subtitles). It runs headless on Linux using FFmpeg, ElevenLabs and Fal.ai (FLUX Kontext for images, Kling for image-to-video).

## 1. Server setup (one time)

```bash
sudo apt-get update && sudo apt-get install -y ffmpeg fonts-dejavu-core python3-venv
cd movie
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

export ELEVENLABS_API_KEY="..."     # never commit keys
export FAL_KEY="..."
```

Folder layout. Paths are relative to where you run the script.

```
movie/
  build_movie.py
  config.json            <- put your ElevenLabs voice IDs here
  act1.json              <- your shot list (see act1.sample.json)
  refs/alex_disguise.png ...  (your 9 character reference portraits)
  assets/dark_drone.mp3  <- the music bed
  cache/    PAID assets. Keep this folder; it is how you avoid paying twice
  work/     regenerable intermediates (safe to delete)
  output/   Act1_Final.mp4 + Act1_Final.srt
```

## 2. Run

```bash
# Check everything and see the cost estimate. Spends nothing.
python build_movie.py --input act1.json --dry-run

# Zero-cost rehearsal: placeholder tones and images, full timeline and subtitles (cache_mock/, output_mock/)
python build_movie.py --input act1.json --mock

# CHEAP TEST MODE: ElevenLabs + Fal images, FFmpeg camera motion on every shot
python build_movie.py --input act1.json

# FULL HERO MODE: Kling image-to-video on shots with "is_hero_video": true
python build_movie.py --input act1.json --enable-video

# Useful extras
python build_movie.py --input act1.json --shots 1-3          # build and preview only shots 1-3
python build_movie.py --input act1.json --redo-image 4       # re-roll ONE image (old one goes to cache/trash/)
python build_movie.py --input act1.json --enable-video -y    # no confirmation prompt (cron / nohup)
nohup python build_movie.py --input act1.json --enable-video -y > run.log 2>&1 &
```

## 3. Shot schema (`act1.json`)

```jsonc
{ "shots": [ {
    "shot_id": 2,
    "characters_in_shot": ["alex_disguise"],          // 0 = text-to-image, 1 = Kontext, 2+ = Kontext multi
    "image_prompt": "Alex in a dim hotel corridor ...",
    "camera_motion": "handheld_shake",                // zoom_in | zoom_out | pan_left | pan_right | handheld_shake | static
    "is_hero_video": true,
    "video_motion_prompt": "Slow push-in, he glances over his shoulder ...",
    "duration_fallback_sec": 3,                       // used only when there is no dialogue
    "dialogue": [
      { "speaker": "victoria", "text": "You said nobody would get hurt.", "filter": "phone" },
      { "speaker": "alex", "text": "Nobody did. Not yet." }
    ]
} ] }
```

`filter` can be `tv_broadcast`, `phone`, `radio`, `pa_alarm` or omitted. It can also be set on the shot, which applies it to every line in that shot. An optional `"seed"` pins the image seed for a shot.

## 4. How cost safety works

* **Never paid twice.** Each line take (`cache/lines/shot_XX_line_YY.mp3`), `cache/shot_XX.mp3`, `cache/shot_XX.png` and `cache/shot_XX.mp4` is skipped if it already exists.
* **Atomic writes.** Every file is written to a `.partial` file and renamed only when complete. A crash cannot leave a half-written file that would later count as finished.
* **Fal jobs survive crashes.** The request ID is saved to `cache/pending/` *before* the script waits for the result. After a crash, Ctrl-C or reboot, the next run collects the same job instead of submitting a new one. A submission that hits a network error is **not** retried blindly, because the job may already have been accepted and billed.
* **Pre-flight first.** Missing keys, placeholder voice IDs, unknown speakers or characters, missing reference PNGs and bad filter or motion names all stop the run *before* the first paid call.
* **Cost plan.** Each run prints the new calls and their estimated cost. On an interactive terminal it asks before spending. Prices are rough estimates in `config.json -> cost_estimates_usd`; edit them to match your plan.
* **Edited a line?** The script warns that the cached take is stale but does **not** re-pay on its own. Use `--redo-audio N` to pay for a new take. To only re-mix (for example after changing a filter), delete `cache/shot_XX.mp3`; the line takes are reused for free.
* If a hero video fails, that shot falls back to FFmpeg motion so the act still renders. Use `--strict` to stop instead.

## 5. Timing model

For each line: TTS, then the FX filter. Lines are joined with a 0.35 s gap. The shot length is the speech plus 0.6 s of breathing room (0.15 s before, the rest after), rounded up to a whole frame at 30 fps. Video segments and audio are cut to exactly that many frames, so audio and video never drift. The SRT is written from these measured line timings. Lines over 84 characters are split at sentence or clause breaks.

Kling clips are fitted to the audio length. A clip that is too long is trimmed. One that is up to 30% short is slowed down slightly. One that is shorter than that is ping-pong looped, which avoids a visible jump. The 10 s Kling length is requested automatically when the audio runs over about 5 s.

## Notes

* Images are sent to Fal as base64 data URIs (JPEG-compressed), so no separate upload step is needed.
* Model endpoints are set in `config.json -> fal` and can be swapped (for example to another Kling version) without code changes.
* FLUX Kontext returns about 1392×752 at 16:9. The script upscales it to exactly 1920×1080 with Lanczos.
