#!/usr/bin/env python3
"""
build_movie.py - Audio-first AI movie pipeline (headless, FFmpeg + ElevenLabs + Fal.ai)

Pipeline per shot (in act JSON order):
  1. AUDIO   : ElevenLabs TTS per dialogue line -> optional FFmpeg FX (tv/phone/radio/PA)
               -> stitched with 0.35 s gaps -> + breathing room = EXACT shot duration.
  2. IMAGE   : Fal.ai FLUX Kontext with the character reference PNG(s) -> 1920x1080 shot PNG.
  3. MOTION  : Hero shots (+ --enable-video) -> Fal.ai Kling image-to-video, fitted to duration.
               Everything else -> FFmpeg zoompan "Ken Burns" motion at 30 fps.
  4. FINISH  : SRT from exact line timings, burned-in subtitles, looping dark music bed
               ducked under dialogue, 1.5 s fade to black, H.264/AAC 1080p30 master.

Cost safety:
  * Every paid asset is cached in cache/ and NEVER re-requested if it exists.
  * Files are written atomically (tmp -> rename), so a crash can't leave a half file
    that would be mistaken for a finished one.
  * Fal.ai jobs are submitted to the queue and their request id is saved to
    cache/pending/ BEFORE waiting. A restart resumes polling that job instead of paying again.
  * A full pre-flight validation runs before the first paid call, and a cost plan
    is printed (and confirmed on interactive terminals).

Usage:
  python build_movie.py --input act1.json                  # cheap: images + FFmpeg motion
  python build_movie.py --input act1.json --enable-video   # hero shots get Kling video
  python build_movie.py --input act1.json --dry-run        # show plan / cost, spend nothing
  python build_movie.py --input act1.json --mock           # zero-cost placeholder render
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import logging
import math
import os
import re
import shutil
import subprocess
import sys
import textwrap
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

try:
    import requests
except ImportError:  # pragma: no cover
    sys.exit("Missing dependency: pip install -r requirements.txt")

log = logging.getLogger("build_movie")

VALID_FILTERS = {"none", "tv_broadcast", "phone", "radio", "pa_alarm"}
VALID_MOTIONS = {"zoom_in", "zoom_out", "pan_left", "pan_right", "handheld_shake", "static"}
PLACEHOLDER_MARKERS = ("REPLACE", "YOUR_", "TODO", "XXXX")

# FFmpeg audio FX chains. Every chain ends at 44.1 kHz mono so lines concatenate cleanly.
AUDIO_FILTERS = {
    "none": "anull",
    # Small TV speaker in a room: band-limited, a little compressed, short room slap.
    "tv_broadcast": (
        "highpass=f=180,lowpass=f=5500,"
        "equalizer=f=2500:t=q:w=1.2:g=4,"
        "acompressor=threshold=-20dB:ratio=3:attack=5:release=80:makeup=2,"
        "aecho=0.8:0.5:25|47:0.22|0.12"
    ),
    # Telephone: classic 300-3400 Hz band, hard compression, slight bit crunch.
    "phone": (
        "highpass=f=320,lowpass=f=3300,"
        "acompressor=threshold=-24dB:ratio=6:attack=2:release=60:makeup=3,"
        "acrusher=bits=10:mode=log:aa=1:mix=0.25,"
        "volume=1.2"
    ),
    # Two-way radio: even narrower, mid-honk, crunchy.
    "radio": (
        "highpass=f=450,lowpass=f=2900,"
        "equalizer=f=1600:t=q:w=1:g=6,"
        "acompressor=threshold=-26dB:ratio=8:attack=1:release=50:makeup=4,"
        "acrusher=bits=8:mode=log:aa=1:mix=0.35"
    ),
    # PA / alarm system in a big concrete space: horn band + long multi-tap reverb.
    "pa_alarm": (
        "highpass=f=500,lowpass=f=3800,"
        "equalizer=f=1800:t=q:w=1:g=5,"
        "acompressor=threshold=-22dB:ratio=5:attack=3:release=100:makeup=3,"
        "apad=pad_dur=0.5,"  # room for the reverb tail to ring out
        "aecho=0.85:0.75:70|140|260|390:0.45|0.32|0.22|0.12"
    ),
}


# --------------------------------------------------------------------------------------
# Small utilities
# --------------------------------------------------------------------------------------
class PipelineError(RuntimeError):
    pass


def sha(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]


def tmp_path_for(path: Path) -> Path:
    """Temp sibling that keeps the real extension (ffmpeg picks format by extension)."""
    return path.with_name(f"{path.stem}.partial{path.suffix}")


def atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = tmp_path_for(path)
    tmp.write_bytes(data)
    os.replace(tmp, path)


def atomic_write_json(path: Path, obj: Any) -> None:
    atomic_write_bytes(path, json.dumps(obj, indent=2, ensure_ascii=False).encode("utf-8"))


def run(cmd: list[str], cwd: Path | None = None) -> str:
    log.debug("$ %s", " ".join(cmd))
    proc = subprocess.run(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if proc.returncode != 0:
        tail = "\n".join(proc.stderr.strip().splitlines()[-25:])
        raise PipelineError(f"Command failed ({proc.returncode}): {' '.join(cmd[:6])} ...\n{tail}")
    return proc.stdout


def ffmpeg(args: list[str], out: Path, cwd: Path | None = None) -> None:
    """Run ffmpeg writing to a temp file, then atomically move into place."""
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = tmp_path_for(out)
    run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args, str(tmp.resolve())], cwd=cwd)
    os.replace(tmp, out)


def probe_duration(path: Path) -> float:
    out = run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
               "-of", "default=noprint_wrappers=1:nokey=1", str(path)])
    try:
        return float(out.strip())
    except ValueError as exc:
        raise PipelineError(f"Could not read duration of {path}") from exc


def media_ok(path: Path) -> bool:
    """True if file exists, is non-empty and is decodable by ffprobe."""
    if not path.exists() or path.stat().st_size == 0:
        return False
    try:
        probe_duration(path) if path.suffix in (".mp3", ".wav", ".mp4") else run(
            ["ffprobe", "-v", "error", "-show_entries", "stream=width", "-of", "csv=p=0", str(path)])
        return True
    except PipelineError:
        return False


def check_cached(path: Path) -> bool:
    """Cache hit check. A corrupt file is quarantined (renamed) rather than silently used."""
    if not path.exists():
        return False
    if media_ok(path):
        return True
    bad = path.with_name(path.name + f".corrupt-{int(time.time())}")
    log.warning("Cached file %s is unreadable -> moved to %s", path, bad.name)
    os.replace(path, bad)
    return False


def parse_shot_list(spec: str | None) -> set[int] | None:
    if not spec:
        return None
    result: set[int] = set()
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-", 1)
            result.update(range(int(a), int(b) + 1))
        else:
            result.add(int(part))
    return result


def srt_time(t: float) -> str:
    ms = max(0, int(round(t * 1000)))
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02}:{m:02}:{s:02},{ms:03}"


def balance_lines(text: str, width: int) -> str:
    """Break a cue into 1 or 2 lines, choosing the break that makes them most even."""
    if len(text) <= width:
        return text
    words = text.split()
    best, best_score = text, float("inf")
    for i in range(1, len(words)):
        a, b = " ".join(words[:i]), " ".join(words[i:])
        score = abs(len(a) - len(b)) + (1000 if max(len(a), len(b)) > width + 6 else 0)
        if score < best_score:
            best, best_score = f"{a}\n{b}", score
    return best


def split_subtitle(text: str, width: int) -> list[str]:
    """Split a line into cues of <= 2*width chars, preferring sentence, then clause breaks."""
    limit = 2 * width
    if len(text) <= limit:
        return [text]
    for pattern in (r"(?<=[.!?])\s+", r"(?<=[,;:\u2014-])\s+"):
        parts = [p for p in re.split(pattern, text) if p]
        if len(parts) > 1 and all(len(p) <= limit for p in parts):
            chunks: list[str] = []
            for p in parts:  # greedily re-merge short neighbours
                if chunks and len(chunks[-1]) + 1 + len(p) <= limit:
                    chunks[-1] += " " + p
                else:
                    chunks.append(p)
            return chunks
    # No usable punctuation: split words into n roughly equal groups.
    words = text.split()
    n = math.ceil(len(text) / limit)
    target = len(text) / n
    chunks, cur = [], ""
    for w in words:
        if cur and len(cur) + 1 + len(w) > target and len(chunks) < n - 1:
            chunks.append(cur)
            cur = w
        else:
            cur = f"{cur} {w}".strip()
    return chunks + [cur]


def http_request(method: str, url: str, *, retries: int = 4, timeout: float = 120,
                 retry_on_connection_error: bool = True, **kwargs) -> requests.Response:
    """HTTP with backoff on 429/5xx. Never retries 4xx client errors (they won't succeed)."""
    delay = 3.0
    for attempt in range(1, retries + 1):
        try:
            resp = requests.request(method, url, timeout=timeout, **kwargs)
        except (requests.ConnectionError, requests.Timeout) as exc:
            if not retry_on_connection_error or attempt == retries:
                raise PipelineError(f"{method} {url} failed: {exc}") from exc
            log.warning("  network error (%s), retry %d/%d in %.0fs", exc.__class__.__name__,
                        attempt, retries, delay)
        else:
            if resp.status_code < 400:
                return resp
            if resp.status_code in (429, 500, 502, 503, 504) and attempt < retries:
                log.warning("  HTTP %d, retry %d/%d in %.0fs", resp.status_code, attempt, retries, delay)
            else:
                raise PipelineError(f"{method} {url} -> HTTP {resp.status_code}: {resp.text[:600]}")
        time.sleep(delay)
        delay *= 2
    raise PipelineError("unreachable")


def download(url: str, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = tmp_path_for(dest)
    with http_request("GET", url, stream=True, timeout=600) as resp:
        with open(tmp, "wb") as fh:
            for chunk in resp.iter_content(1 << 20):
                fh.write(chunk)
    os.replace(tmp, dest)


# --------------------------------------------------------------------------------------
# Data model
# --------------------------------------------------------------------------------------
@dataclass
class Line:
    speaker: str
    text: str
    filter: str = "none"


@dataclass
class Shot:
    index: int                 # 1-based order in the act
    key: str                   # "shot_01"
    characters: list[str]
    image_prompt: str
    motion: str
    is_hero: bool
    video_prompt: str
    fallback_sec: float
    lines: list[Line] = field(default_factory=list)
    seed: int | None = None


def load_act(path: Path) -> tuple[list[Shot], list[str]]:
    """Parse the act JSON. Returns (shots, problems). Accepts a few common field aliases."""
    problems: list[str] = []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [], [f"Cannot read {path}: {exc}"]

    raw_shots = data.get("shots") if isinstance(data, dict) else data
    if not isinstance(raw_shots, list) or not raw_shots:
        return [], [f"{path}: expected a list of shots (or an object with a 'shots' list)"]

    shots: list[Shot] = []
    seen: set[str] = set()
    for i, s in enumerate(raw_shots, 1):
        where = f"shot #{i}"
        if not isinstance(s, dict):
            problems.append(f"{where}: not an object")
            continue
        sid = s.get("shot_id", s.get("id", i))
        if isinstance(sid, int) or (isinstance(sid, str) and sid.isdigit()):
            key = f"shot_{int(sid):02d}"
        else:
            key = "shot_" + re.sub(r"[^A-Za-z0-9_-]+", "_", str(sid)).strip("_")
        if key in seen:
            problems.append(f"{where}: duplicate shot id '{sid}'")
        seen.add(key)
        where = f"{key}"

        chars = s.get("characters_in_shot") or []
        if isinstance(chars, str):
            chars = [chars]
        motion = str(s.get("camera_motion", s.get("motion", "zoom_in")) or "zoom_in").strip().lower()
        if motion not in VALID_MOTIONS:
            problems.append(f"{where}: unknown camera_motion '{motion}' (use {sorted(VALID_MOTIONS)})")

        shot_filter = s.get("filter") or "none"
        lines: list[Line] = []
        for j, ln in enumerate(s.get("dialogue", s.get("lines", [])) or [], 1):
            if not isinstance(ln, dict):
                problems.append(f"{where} line {j}: not an object")
                continue
            speaker = str(ln.get("speaker", "")).strip().lower()
            text = str(ln.get("text", ln.get("line", ""))).strip()
            flt = str(ln.get("filter") or shot_filter or "none").strip().lower()
            if not speaker:
                problems.append(f"{where} line {j}: missing 'speaker'")
            if not text:
                problems.append(f"{where} line {j}: missing 'text'")
            if flt not in VALID_FILTERS:
                problems.append(f"{where} line {j}: unknown filter '{flt}' (use {sorted(VALID_FILTERS)})")
            lines.append(Line(speaker=speaker, text=text, filter=flt))

        prompt = str(s.get("image_prompt", "")).strip()
        if not prompt:
            problems.append(f"{where}: missing 'image_prompt'")
        is_hero = bool(s.get("is_hero_video", False))
        vprompt = str(s.get("video_motion_prompt", "")).strip()
        if is_hero and not vprompt:
            problems.append(f"{where}: is_hero_video=true but 'video_motion_prompt' is empty")
        try:
            fallback = float(s.get("duration_fallback_sec", 3.0))
        except (TypeError, ValueError):
            problems.append(f"{where}: duration_fallback_sec must be a number")
            fallback = 3.0
        if not lines and fallback <= 0:
            problems.append(f"{where}: no dialogue and duration_fallback_sec <= 0")

        shots.append(Shot(index=i, key=key, characters=[str(c).strip() for c in chars],
                          image_prompt=prompt, motion=motion if motion in VALID_MOTIONS else "zoom_in",
                          is_hero=is_hero, video_prompt=vprompt, fallback_sec=fallback,
                          lines=lines, seed=s.get("seed")))
    return shots, problems


# --------------------------------------------------------------------------------------
# Pipeline
# --------------------------------------------------------------------------------------
class MovieBuilder:
    def __init__(self, args: argparse.Namespace, cfg: dict, shots: list[Shot]):
        self.args = args
        self.cfg = cfg
        self.all_shots = shots
        wanted = parse_shot_list(args.shots)
        self.shots = [s for s in shots if wanted is None or s.index in wanted]
        self.mock = args.mock
        self.enable_video = args.enable_video

        base = Path(args.workdir).resolve()
        suffix = "_mock" if self.mock else ""
        self.cache = base / f"cache{suffix}"           # PAID assets (never auto-deleted)
        self.work = base / f"work{suffix}"             # regenerable intermediates
        self.out_dir = base / f"output{suffix}"
        self.pending = self.cache / "pending"
        for d in (self.cache, self.cache / "lines", self.pending, self.work, self.out_dir):
            d.mkdir(parents=True, exist_ok=True)

        r = cfg.get("render", {})
        self.W, self.H = int(r.get("width", 1920)), int(r.get("height", 1080))
        self.fps = int(r.get("fps", 30))
        a = cfg.get("audio", {})
        self.gap = float(a.get("line_gap_sec", 0.35))
        self.breathing = float(a.get("breathing_room_sec", 0.6))
        self.lead_in = min(float(a.get("lead_in_sec", 0.15)), self.breathing)

        self.eleven_key = os.environ.get("ELEVENLABS_API_KEY", "")
        self.fal_key = os.environ.get("FAL_KEY", "") or os.environ.get("FAL_API_KEY", "")

    # ---------------------------------------------------------------- paths
    def p_line(self, shot: Shot, j: int) -> Path:
        return self.cache / "lines" / f"{shot.key}_line_{j:02d}.mp3"

    def p_audio(self, shot: Shot) -> Path:
        return self.cache / f"{shot.key}.mp3"

    def p_timing(self, shot: Shot) -> Path:
        return self.cache / f"{shot.key}.timing.json"

    def p_image(self, shot: Shot) -> Path:
        return self.cache / f"{shot.key}.png"

    def p_video(self, shot: Shot) -> Path:
        return self.cache / f"{shot.key}.mp4"

    def p_segment(self, shot: Shot) -> Path:
        return self.work / "segments" / f"{shot.key}.mp4"

    def uses_video(self, shot: Shot) -> bool:
        return self.enable_video and shot.is_hero

    # ---------------------------------------------------------------- redo flags
    def apply_redo_flags(self) -> None:
        """Explicit, user-requested deletion of cached paid assets for chosen shots."""
        for flag, kinds in (("redo_audio", "audio"), ("redo_image", "image"), ("redo_video", "video")):
            ids = parse_shot_list(getattr(self.args, flag))
            if not ids:
                continue
            for shot in self.all_shots:
                if shot.index not in ids:
                    continue
                if kinds == "audio":
                    targets = [self.p_audio(shot), self.p_timing(shot)] + [
                        self.p_line(shot, j) for j in range(1, len(shot.lines) + 1)]
                elif kinds == "image":
                    targets = [self.p_image(shot)]
                else:
                    targets = [self.p_video(shot)]
                for t in targets:
                    if not t.exists():
                        continue
                    if self.args.dry_run:
                        log.info("redo (dry-run, kept): would regenerate %s", t.name)
                        continue
                    # Moved, not deleted: if you change your mind, move it back from cache/trash/.
                    trash = self.cache / "trash" / time.strftime("%Y%m%d-%H%M%S")
                    trash.mkdir(parents=True, exist_ok=True)
                    os.replace(t, trash / t.name)
                    log.info("redo: moved %s -> %s", t.name, trash.relative_to(self.cache.parent))

    # ---------------------------------------------------------------- pre-flight
    def preflight(self) -> dict:
        """Validate everything we can BEFORE spending money. Returns the work plan."""
        problems: list[str] = []
        for tool in ("ffmpeg", "ffprobe"):
            if not shutil.which(tool):
                problems.append(f"'{tool}' not found on PATH (apt-get install -y ffmpeg)")

        voices = self.cfg.get("voices", {})
        chars = self.cfg.get("characters", {})
        plan = {"tts_lines": [], "tts_chars": 0, "images": [], "videos": [], "resume_jobs": []}

        for shot in self.shots:
            # ---- audio
            if not (self.p_audio(shot).exists() and self.p_timing(shot).exists()):
                for j, ln in enumerate(shot.lines, 1):
                    v = voices.get(ln.speaker)
                    if v is None:
                        problems.append(f"{shot.key}: speaker '{ln.speaker}' not in config.json 'voices'")
                    elif not self.mock and any(m in str(v.get("voice_id", "")) for m in PLACEHOLDER_MARKERS):
                        if not self.p_line(shot, j).exists():
                            problems.append(f"voices.{ln.speaker}.voice_id is still a placeholder")
                    if not check_cached(self.p_line(shot, j)):
                        plan["tts_lines"].append(f"{shot.key}#{j}")
                        plan["tts_chars"] += len(ln.text)

            # ---- references
            for c in shot.characters:
                entry = chars.get(c)
                if entry is None:
                    problems.append(f"{shot.key}: character '{c}' not in config.json 'characters'")
                    continue
                ref = Path(entry["path"] if isinstance(entry, dict) else entry)
                if not self.mock and not ref.exists() and not check_cached(self.p_image(shot)):
                    problems.append(f"{shot.key}: reference image missing: {ref}")

            # ---- image (not needed if a cached hero video already covers this shot)
            video_cached = self.uses_video(shot) and check_cached(self.p_video(shot))
            if (self.pending / f"{shot.key}.image.json").exists():
                plan["resume_jobs"].append(f"{shot.key} (image)")
            elif not video_cached and not check_cached(self.p_image(shot)):
                kind = "text" if not shot.characters else ("multi" if len(shot.characters) > 1 else "single")
                plan["images"].append((shot.key, kind))

            # ---- video
            if self.uses_video(shot) and not video_cached:
                if (self.pending / f"{shot.key}.video.json").exists():
                    plan["resume_jobs"].append(f"{shot.key} (video)")
                else:
                    plan["videos"].append(shot.key)

        dups = {s.key for s in self.all_shots}
        if len(dups) != len(self.all_shots):
            problems.append("duplicate shot ids in act file")

        if not self.mock:
            if plan["tts_lines"] and not self.eleven_key:
                problems.append("ELEVENLABS_API_KEY is not set (export ELEVENLABS_API_KEY=...)")
            if (plan["images"] or plan["videos"] or plan["resume_jobs"]) and not self.fal_key:
                problems.append("FAL_KEY is not set (export FAL_KEY=...)")

        music = Path(self.cfg.get("audio", {}).get("music_path", "assets/dark_drone.mp3"))
        if not music.exists():
            log.warning("Music bed %s not found - the act will render WITHOUT background music.", music)

        if problems:
            raise PipelineError("Pre-flight failed (nothing was spent):\n  - " + "\n  - ".join(
                dict.fromkeys(problems)))
        return plan

    def print_plan(self, plan: dict) -> float:
        prices = self.cfg.get("cost_estimates_usd", {})
        img_cost = sum(prices.get(f"image_{kind}", 0.08) for _, kind in plan["images"])
        vid_cost = len(plan["videos"]) * prices.get("video_per_5s", 0.49) * 1.5   # mix of 5s/10s
        tts_cost = plan["tts_chars"] / 1000 * prices.get("tts_per_1k_chars", 0.30)
        total = img_cost + vid_cost + tts_cost
        mode = "MOCK (no API calls)" if self.mock else (
            "FULL HERO (Kling video on hero shots)" if self.enable_video else "CHEAP TEST (images + FFmpeg motion)")
        log.info("=" * 72)
        log.info("Mode: %s   |   shots selected: %d / %d", mode, len(self.shots), len(self.all_shots))
        log.info("New ElevenLabs lines : %4d  (%d chars)   ~$%.2f", len(plan["tts_lines"]),
                 plan["tts_chars"], tts_cost)
        log.info("New Fal images       : %4d                 ~$%.2f", len(plan["images"]), img_cost)
        log.info("New Kling videos     : %4d                 ~$%.2f", len(plan["videos"]), vid_cost)
        if plan["resume_jobs"]:
            log.info("Resuming in-flight Fal jobs (no new charge): %s", ", ".join(plan["resume_jobs"]))
        log.info("Estimated new spend  : ~$%.2f  (estimates from config.json -> cost_estimates_usd)",
                 0 if self.mock else total)
        log.info("=" * 72)
        return 0 if self.mock else total

    # ---------------------------------------------------------------- ElevenLabs
    def tts(self, line: Line, out: Path, shot: Shot) -> None:
        if self.mock:
            # Placeholder "voice": low tone whose length follows the text (~2.6 words/s).
            dur = max(1.0, len(line.text.split()) / 2.6)
            ffmpeg(["-f", "lavfi", "-i", f"sine=f=440:d={dur:.2f}", "-af", "volume=3,afade=t=out:st="
                     f"{dur - 0.2:.2f}:d=0.2", "-ar", "44100", "-ac", "1", "-b:a", "128k"], out)
            return
        el = self.cfg.get("elevenlabs", {})
        v = self.cfg["voices"][line.speaker]
        url = (f"{el.get('base_url', 'https://api.elevenlabs.io')}/v1/text-to-speech/{v['voice_id']}"
               f"?output_format={el.get('output_format', 'mp3_44100_128')}")
        body = {
            "text": line.text,
            "model_id": v.get("model_id", el.get("model_id", "eleven_multilingual_v2")),
            "voice_settings": {
                "stability": float(v.get("stability", 0.5)),
                "similarity_boost": float(v.get("similarity_boost", 0.8)),
                "style": float(v.get("style", 0.0)),
                "use_speaker_boost": bool(v.get("use_speaker_boost", True)),
            },
        }
        if "speed" in v:
            body["voice_settings"]["speed"] = float(v["speed"])
        log.info("  [ElevenLabs] %s %-14s \"%s\"", shot.key, line.speaker,
                 textwrap.shorten(line.text, 60, placeholder="..."))
        resp = http_request("POST", url, json=body, timeout=180,
                            headers={"xi-api-key": self.eleven_key, "Accept": "audio/mpeg"})
        if not resp.content or len(resp.content) < 512:
            raise PipelineError(f"ElevenLabs returned an empty/short audio for {shot.key}")
        atomic_write_bytes(out, resp.content)
        atomic_write_json(out.with_name(f"{out.name}.meta.json"), {"text": line.text, "speaker": line.speaker,
                                                          "voice_id": v["voice_id"]})

    def build_audio(self, shot: Shot) -> dict:
        """Returns timing dict: {'duration', 'frames', 'lines':[{start,end,text,speaker,filter}]}."""
        audio_p, timing_p = self.p_audio(shot), self.p_timing(shot)
        if check_cached(audio_p) and timing_p.exists():
            timing = json.loads(timing_p.read_text())
            if timing.get("hash") != self.audio_hash(shot):
                log.warning("  %s: dialogue/filters changed since audio was cached -> using CACHED audio "
                            "(run with --redo-audio %d to pay for new TTS, or delete %s to re-mix only)",
                            shot.key, shot.index, audio_p.name)
            log.info("  [cache] %s audio %.2fs", shot.key, timing["duration"])
            return timing

        wdir = self.work / "audio" / shot.key
        wdir.mkdir(parents=True, exist_ok=True)
        processed: list[Path] = []
        line_timing: list[dict] = []
        cursor = self.lead_in
        for j, ln in enumerate(shot.lines, 1):
            raw = self.p_line(shot, j)
            if check_cached(raw):
                meta = raw.with_name(f"{raw.name}.meta.json")
                if meta.exists() and json.loads(meta.read_text()).get("text") != ln.text:
                    log.warning("  %s line %d text changed since cached -> keeping cached take "
                                "(use --redo-audio %d to regenerate)", shot.key, j, shot.index)
                log.info("  [cache] %s line %d", shot.key, j)
            else:
                self.tts(ln, raw, shot)
            wav = wdir / f"line_{j:02d}.wav"
            ffmpeg(["-i", str(raw), "-af", AUDIO_FILTERS[ln.filter] + ",aresample=44100",
                    "-ac", "1", "-ar", "44100", "-c:a", "pcm_s16le"], wav)
            d = probe_duration(wav)
            if j > 1:
                cursor += self.gap
            line_timing.append({"start": round(cursor, 3), "end": round(cursor + d, 3), "text": ln.text,
                                "speaker": ln.speaker, "filter": ln.filter})
            cursor += d
            processed.append(wav)

        # Exact shot duration, quantised to whole frames so video & audio never drift.
        if processed:
            speech = cursor - self.lead_in
            duration = speech + self.breathing
        else:
            duration = shot.fallback_sec
        frames = max(1, math.ceil(duration * self.fps - 1e-6))
        duration = frames / self.fps

        inputs: list[str] = ["-f", "lavfi", "-t", f"{self.lead_in:.3f}", "-i", "anullsrc=r=44100:cl=mono"]
        chain = ["[0:a]"]
        n = 1
        for k, wav in enumerate(processed):
            if k > 0:
                inputs += ["-f", "lavfi", "-t", f"{self.gap:.3f}", "-i", "anullsrc=r=44100:cl=mono"]
                chain.append(f"[{n}:a]")
                n += 1
            inputs += ["-i", str(wav)]
            chain.append(f"[{n}:a]")
            n += 1
        fc = (f"{''.join(chain)}concat=n={len(chain)}:v=0:a=1,"
              f"apad=whole_dur={duration:.4f},atrim=0:{duration:.4f}[a]")
        ffmpeg([*inputs, "-filter_complex", fc, "-map", "[a]", "-ar", "44100", "-ac", "1",
                "-c:a", "libmp3lame", "-b:a", "192k"], audio_p)

        timing = {"duration": duration, "frames": frames, "lines": line_timing, "hash": self.audio_hash(shot)}
        atomic_write_json(timing_p, timing)
        log.info("  %s audio ready: %d line(s), %.2fs (%d frames)", shot.key, len(processed), duration, frames)
        return timing

    def audio_hash(self, shot: Shot) -> str:
        return sha({"lines": [vars(l) for l in shot.lines], "fallback": shot.fallback_sec,
                    "gap": self.gap, "breath": self.breathing, "lead": self.lead_in})

    # ---------------------------------------------------------------- Fal.ai queue
    def fal_run(self, model: str, arguments: dict, pending_file: Path, timeout_s: int) -> dict:
        """Submit to the Fal queue (or resume a saved request) and return the result JSON.

        The request id is persisted before we wait, so a crash / Ctrl-C / reboot never
        causes a second paid submission: the next run polls the same job instead.
        """
        fal = self.cfg.get("fal", {})
        headers = {"Authorization": f"Key {self.fal_key}", "Content-Type": "application/json"}
        job = None
        if pending_file.exists():
            job = json.loads(pending_file.read_text())
            log.info("  [Fal] resuming in-flight job %s (%s) - no new charge", job["request_id"], model)
        else:
            base = fal.get("queue_base", "https://queue.fal.run")
            # Submission is NOT retried on connection errors: a lost response might still be a
            # billed job. Only explicit 429/5xx (= rejected, not billed) are retried.
            resp = http_request("POST", f"{base}/{model}", json=arguments, headers=headers,
                                timeout=120, retry_on_connection_error=False)
            sub = resp.json()
            job = {"model": model, "request_id": sub["request_id"],
                   "status_url": sub.get("status_url") or f"{base}/{model}/requests/{sub['request_id']}/status",
                   "response_url": sub.get("response_url") or f"{base}/{model}/requests/{sub['request_id']}",
                   "submitted_at": time.time()}
            atomic_write_json(pending_file, job)
            log.info("  [Fal] submitted %s -> request %s", model, job["request_id"])

        t0 = time.time()
        last = ""
        while True:
            st = http_request("GET", job["status_url"], headers=headers, timeout=60).json()
            status = st.get("status", "")
            if status != last:
                log.info("  [Fal] %s: %s", job["request_id"][:8], status)
                last = status
            if status == "COMPLETED":
                break
            if status in ("FAILED", "ERROR", "CANCELLED") or st.get("error"):
                pending_file.unlink(missing_ok=True)
                raise PipelineError(f"Fal job {job['request_id']} failed: {st}")
            if time.time() - t0 > timeout_s:
                raise PipelineError(f"Fal job {job['request_id']} still {status} after {timeout_s}s. "
                                    "It stays saved in cache/pending - re-run later to collect it.")
            time.sleep(float(fal.get("poll_interval_sec", 4)))

        resp = requests.get(job["response_url"], headers=headers, timeout=120)
        if resp.status_code >= 400:
            pending_file.unlink(missing_ok=True)
            raise PipelineError(f"Fal job {job['request_id']} returned HTTP {resp.status_code}: {resp.text[:500]}")
        result = resp.json()
        return result.get("response", result) if isinstance(result, dict) else result

    def to_data_uri(self, img: Path, max_side: int = 1536) -> str:
        """Compress an image to JPEG and return a base64 data URI (Fal accepts these as *_url)."""
        out = self.work / "upload" / (hashlib.md5(str(img.resolve()).encode()).hexdigest()[:10] + ".jpg")
        if not out.exists() or out.stat().st_mtime < img.stat().st_mtime:
            ffmpeg(["-i", str(img), "-vf",
                    f"scale='min({max_side},iw)':'min({max_side},ih)':force_original_aspect_ratio=decrease",
                    "-q:v", "2", "-frames:v", "1"], out)
        return "data:image/jpeg;base64," + base64.b64encode(out.read_bytes()).decode()

    # ---------------------------------------------------------------- Images
    def char_entry(self, key: str) -> tuple[Path, str]:
        e = self.cfg["characters"][key]
        if isinstance(e, dict):
            return Path(e["path"]), e.get("description", key.replace("_", " "))
        return Path(e), key.replace("_", " ")

    def build_prompt(self, shot: Shot) -> str:
        fal = self.cfg.get("fal", {})
        style = fal.get("style_prefix", "")
        parts = [style] if style else []
        if len(shot.characters) > 1:
            who = "; ".join(f"image {i} = {self.char_entry(c)[1]}" for i, c in enumerate(shot.characters, 1))
            parts.append(f"Reference images: {who}.")
        parts.append(shot.image_prompt)
        if shot.characters:
            parts.append(fal.get("identity_suffix", "Keep every character's face and identity exactly "
                                                    "as in the reference image(s)."))
        return " ".join(p.strip() for p in parts if p.strip())

    def normalize_image(self, src: Path, dst: Path) -> None:
        """Scale/crop ANY image to exactly WxH (cover), high-quality Lanczos."""
        ffmpeg(["-i", str(src), "-vf",
                f"scale={self.W}:{self.H}:force_original_aspect_ratio=increase:flags=lanczos,"
                f"crop={self.W}:{self.H},setsar=1", "-frames:v", "1"], dst)

    def build_image(self, shot: Shot) -> Path:
        dst = self.p_image(shot)
        if check_cached(dst):
            log.info("  [cache] %s.png", shot.key)
            return dst
        raw = self.work / "raw" / f"{shot.key}_raw.png"
        if self.mock:
            label = re.sub(r"[^A-Za-z0-9_ ,.\-]", "", f"{shot.key}  {shot.motion}  "
                                                    f"{'HERO' if shot.is_hero else ''}  {','.join(shot.characters)}")
            hue = (shot.index * 47) % 360
            ffmpeg(["-f", "lavfi", "-i", f"gradients=s={self.W}x{self.H}:c0=0x101820:c1=0x3a4a5a:seed={shot.index}"
                    f":speed=0.00001:nb_colors=2,hue=h={hue}", "-vf",
                    f"drawgrid=w=160:h=160:t=1:c=white@0.12,"
                    f"drawtext=text='{label}':fontcolor=white:fontsize=56:x=(w-tw)/2:y=(h-th)/2",
                    "-frames:v", "1"], raw)
            self.normalize_image(raw, dst)
            return dst

        fal = self.cfg.get("fal", {})
        prompt = self.build_prompt(shot)
        seed = int(shot.seed) if shot.seed is not None else int(sha(shot.key), 16) % 2_000_000_000
        args: dict[str, Any] = {"prompt": prompt, "aspect_ratio": "16:9", "num_images": 1,
                                "output_format": "png", "seed": seed,
                                "safety_tolerance": str(fal.get("safety_tolerance", "2"))}
        refs = [self.char_entry(c)[0] for c in shot.characters]
        if not refs:
            model = fal.get("text_to_image_model", "fal-ai/flux-pro/v1.1-ultra")
        elif len(refs) == 1:
            model = fal.get("kontext_single_model", "fal-ai/flux-pro/kontext/max")
            args["image_url"] = self.to_data_uri(refs[0])
            args["guidance_scale"] = float(fal.get("guidance_scale", 3.5))
        else:
            model = fal.get("kontext_multi_model", "fal-ai/flux-pro/kontext/max/multi")
            args["image_urls"] = [self.to_data_uri(r) for r in refs]
            args["guidance_scale"] = float(fal.get("guidance_scale", 3.5))

        log.info("  [Fal image] %s via %s (%d ref%s)", shot.key, model, len(refs), "" if len(refs) == 1 else "s")
        result = self.fal_run(model, args, self.pending / f"{shot.key}.image.json",
                              timeout_s=int(fal.get("image_timeout_sec", 900)))
        try:
            url = result["images"][0]["url"]
        except (KeyError, IndexError, TypeError) as exc:
            raise PipelineError(f"Unexpected Fal image response for {shot.key}: {str(result)[:400]}") from exc
        download(url, raw)
        self.normalize_image(raw, dst)
        atomic_write_json(dst.with_name(f"{dst.name}.meta.json"), {"model": model, "prompt": prompt, "seed": seed,
                                                           "characters": shot.characters, "source_url": url})
        (self.pending / f"{shot.key}.image.json").unlink(missing_ok=True)
        return dst

    # ---------------------------------------------------------------- Kling video
    def build_video(self, shot: Shot, image: Path | None, duration: float) -> Path:
        dst = self.p_video(shot)
        if check_cached(dst):
            log.info("  [cache] %s.mp4", shot.key)
            return dst
        if image is None:
            raise PipelineError(f"{shot.key}: no image available for image-to-video")
        if self.mock:
            # Stand-in "AI clip": 5 s slow push-in on the still.
            self.ken_burns(image, "zoom_in", 5 * self.fps, dst)
            return dst
        fal = self.cfg.get("fal", {})
        model = fal.get("video_model", "fal-ai/kling-video/v2.1/pro/image-to-video")
        clip_len = "5" if duration <= 5.2 else "10"
        args = {"prompt": shot.video_prompt, "image_url": self.to_data_uri(image, max_side=1920),
                "duration": clip_len,
                "negative_prompt": fal.get("video_negative_prompt", "blur, distort, low quality, morphing face"),
                "cfg_scale": float(fal.get("video_cfg_scale", 0.5))}
        log.info("  [Fal Kling] %s %ss clip for %.2fs of audio", shot.key, clip_len, duration)
        result = self.fal_run(model, args, self.pending / f"{shot.key}.video.json",
                              timeout_s=int(fal.get("video_timeout_sec", 1800)))
        try:
            url = result["video"]["url"]
        except (KeyError, TypeError) as exc:
            raise PipelineError(f"Unexpected Fal video response for {shot.key}: {str(result)[:400]}") from exc
        download(url, dst)
        atomic_write_json(dst.with_name(f"{dst.name}.meta.json"), {"model": model, "prompt": shot.video_prompt,
                                                           "duration": clip_len, "source_url": url})
        (self.pending / f"{shot.key}.video.json").unlink(missing_ok=True)
        return dst

    def fit_video(self, src: Path, frames: int, dst: Path) -> None:
        """Make an AI clip last EXACTLY `frames` frames: trim, gently retime, or ping-pong loop."""
        target = frames / self.fps
        clip = probe_duration(src)
        norm = (f"scale={self.W}:{self.H}:force_original_aspect_ratio=increase:flags=lanczos,"
                f"crop={self.W}:{self.H},setsar=1")
        enc = self.segment_encoder()
        if target <= clip:
            vf = f"{norm},fps={self.fps}"
            ffmpeg(["-i", str(src), "-an", "-vf", vf, "-frames:v", str(frames), *enc], dst)
        elif target <= clip * 1.30:
            # Up to 30% slow-down is invisible on slow cinematic motion and avoids a loop seam.
            factor = target / clip
            vf = f"{norm},setpts={factor:.5f}*PTS,fps={self.fps}"
            ffmpeg(["-i", str(src), "-an", "-vf", vf, "-frames:v", str(frames), *enc], dst)
        else:
            # Seamless ping-pong (forward + reversed), looped as long as needed.
            bounce = self.work / "raw" / f"{src.stem}_bounce.mp4"
            ffmpeg(["-i", str(src), "-an", "-filter_complex",
                    f"[0:v]{norm},fps={self.fps},split[f][r];[r]reverse,trim=start_frame=1[rv];"
                    f"[f][rv]concat=n=2:v=1:a=0[v]", "-map", "[v]", *enc], bounce)
            ffmpeg(["-stream_loop", "-1", "-i", str(bounce), "-an", "-vf", f"fps={self.fps}",
                    "-frames:v", str(frames), *enc], dst)

    # ---------------------------------------------------------------- FFmpeg motion
    def segment_encoder(self) -> list[str]:
        r = self.cfg.get("render", {})
        return ["-c:v", "libx264", "-preset", r.get("segment_preset", "medium"),
                "-crf", str(r.get("segment_crf", 15)), "-pix_fmt", "yuv420p", "-r", str(self.fps)]

    def ken_burns(self, image: Path, motion: str, frames: int, dst: Path) -> None:
        r = self.cfg.get("render", {})
        ss = int(r.get("kenburns_supersample", 4))          # upscale factor = smoothness (no jitter)
        zi = float(r.get("zoom_amount", 0.12))
        N = max(frames - 1, 1)
        p = f"(on/{N})"
        ease = f"({p}*{p}*(3-2*{p}))"                         # smoothstep ease-in-out
        cx, cy = "(iw/2-(iw/zoom/2))", "(ih/2-(ih/zoom/2))"
        if motion == "zoom_in":
            z, x, y = f"1+{zi}*{ease}", cx, cy
        elif motion == "zoom_out":
            z, x, y = f"1+{zi}*(1-{ease})", cx, cy
        elif motion == "pan_left":
            z, x, y = f"{1 + zi}", f"(iw-iw/zoom)*(1-{ease})", cy
        elif motion == "pan_right":
            z, x, y = f"{1 + zi}", f"(iw-iw/zoom)*{ease}", cy
        elif motion == "handheld_shake":
            a = float(r.get("shake_amount", 0.0045))
            z = f"1.08+0.015*{ease}"
            x = (f"{cx}+iw*{a}*(0.6*sin(on*0.071)+0.3*sin(on*0.193+1.3)+0.1*sin(on*0.61+0.4))")
            y = (f"{cy}+ih*{a}*(0.6*sin(on*0.083+2.1)+0.3*sin(on*0.231+0.7)+0.1*sin(on*0.53+2.9))")
        else:  # static
            z, x, y = "1", "0", "0"
        vf = (f"scale={self.W * ss}:{self.H * ss}:flags=lanczos,"
              f"zoompan=z='{z}':x='{x}':y='{y}':d={frames}:s={self.W}x{self.H}:fps={self.fps},"
              f"setsar=1,format=yuv420p")
        ffmpeg(["-i", str(image), "-vf", vf, "-frames:v", str(frames), *self.segment_encoder()], dst)

    # ---------------------------------------------------------------- per shot
    def build_shot(self, shot: Shot) -> dict:
        log.info("-- %s (%d/%d) %s%s", shot.key, shot.index, len(self.all_shots), shot.motion,
                 "  [HERO]" if shot.is_hero else "")
        timing = self.build_audio(shot)
        frames = int(timing["frames"])

        image: Path | None = None
        if not (self.uses_video(shot) and check_cached(self.p_video(shot))):
            image = self.build_image(shot)

        seg = self.p_segment(shot)
        seg_key = sha({"frames": frames, "motion": shot.motion,
                       "video": self.uses_video(shot), "W": self.W, "H": self.H, "fps": self.fps,
                       "src": [str(p.stat().st_mtime) for p in (self.p_image(shot), self.p_video(shot))
                               if p.exists()], "r": self.cfg.get("render", {})})
        stamp = seg.with_suffix(".key")
        if seg.exists() and stamp.exists() and stamp.read_text() == seg_key and media_ok(seg):
            log.info("  [cache] segment %s", seg.name)
            return timing

        if self.uses_video(shot):
            try:
                clip = self.build_video(shot, image or self.p_image(shot), timing["duration"])
                self.fit_video(clip, frames, seg)
            except PipelineError as exc:
                if self.args.strict:
                    raise
                log.error("  %s hero video failed (%s) -> falling back to FFmpeg motion", shot.key,
                          str(exc).splitlines()[0])
                self.ken_burns(image or self.build_image(shot), shot.motion, frames, seg)
        else:
            self.ken_burns(image, shot.motion, frames, seg)
        stamp.write_text(seg_key)
        return timing

    # ---------------------------------------------------------------- subtitles
    def write_srt(self, timings: list[dict], path: Path) -> None:
        sc = self.cfg.get("subtitles", {})
        width = int(sc.get("max_chars_per_line", 42))
        italic_fx = bool(sc.get("italic_for_filtered_lines", True))
        show_names = bool(sc.get("show_speaker_names", False))
        cues: list[tuple[float, float, str]] = []
        offset = 0.0
        for t in timings:
            for ln in t["lines"]:
                text = ln["text"]
                if show_names:
                    text = f"{ln['speaker'].replace('_', ' ').upper()}: {text}"
                # At most 2 balanced lines per cue; long lines become several timed cues.
                chunks = split_subtitle(text, width)
                total_chars = sum(len(c) for c in chunks) or 1
                start, span = offset + ln["start"], ln["end"] - ln["start"]
                for c in chunks:
                    d = span * len(c) / total_chars
                    body = balance_lines(c, width)
                    if italic_fx and ln.get("filter", "none") != "none":
                        body = f"<i>{body}</i>"
                    cues.append((start, start + d, body))
                    start += d
            offset += t["duration"]
        out = []
        for i, (a, b, body) in enumerate(cues, 1):
            b = max(b, a + 0.5)
            if i < len(cues):
                b = min(b, cues[i][0] - 0.02)
            out += [str(i), f"{srt_time(a)} --> {srt_time(b)}", body, ""]
        atomic_write_bytes(path, "\n".join(out).encode("utf-8"))

    # ---------------------------------------------------------------- final assembly
    def assemble(self, timings: list[dict], final: Path) -> None:
        log.info("== Final assembly ==")
        a = self.cfg.get("audio", {})
        r = self.cfg.get("render", {})
        sc = self.cfg.get("subtitles", {})
        total = sum(t["frames"] for t in timings) / self.fps

        # 1) Video: concat identical-format segments losslessly.
        lst = self.work / "segments.txt"
        lst.write_text("".join(f"file '{self.p_segment(s).resolve()}'\n" for s in self.shots))
        video = self.work / "video_concat.mp4"
        ffmpeg(["-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy"], video)

        # 2) Dialogue: each shot's audio padded/trimmed to its exact frame-quantised length.
        dlg = self.work / "dialogue.wav"
        ins, chain = [], ""
        for k, (shot, t) in enumerate(zip(self.shots, timings)):
            ins += ["-i", str(self.p_audio(shot))]
            chain += (f"[{k}:a]aresample=48000,aformat=channel_layouts=stereo,"
                      f"apad=whole_dur={t['duration']:.5f},atrim=0:{t['duration']:.5f},asetpts=N/SR/TB[a{k}];")
        chain += "".join(f"[a{k}]" for k in range(len(self.shots))) + f"concat=n={len(self.shots)}:v=0:a=1[out]"
        script = self.work / "dialogue_filter.txt"
        script.write_text(chain)
        ffmpeg([*ins, "-filter_complex_script", str(script), "-map", "[out]", "-c:a", "pcm_s16le"], dlg)

        # 3) Subtitles from exact timings.
        srt = self.work / "subs.srt"
        self.write_srt(timings, srt)
        shutil.copyfile(srt, final.with_suffix(".srt"))

        # 4) Mix music bed (looped, -20 dB, ducked by dialogue), burn subs, fade to black.
        fade = float(r.get("fade_out_sec", 1.5))
        fade_st = max(0.0, total - fade)
        style = sc.get("force_style", "FontName=DejaVu Sans,FontSize=17,PrimaryColour=&H00FFFFFF,"
                                      "OutlineColour=&H00000000,BackColour=&H64000000,BorderStyle=1,"
                                      "Outline=1.4,Shadow=0.8,MarginV=26,Alignment=2,Bold=0")
        vf = (f"subtitles=subs.srt:force_style='{style}',"
              f"fade=t=out:st={fade_st:.3f}:d={fade}:color=black,format=yuv420p")
        music = Path(a.get("music_path", "assets/dark_drone.mp3"))
        inputs = ["-i", str(video), "-i", str(dlg)]
        if music.exists():
            inputs += ["-stream_loop", "-1", "-i", str(music.resolve())]
            af = (f"[2:a]aresample=48000,aformat=channel_layouts=stereo,"
                  f"volume={float(a.get('music_db', -20))}dB,atrim=0:{total:.4f}[bed];"
                  f"[1:a]asplit=2[d1][dsc];"
                  f"[bed][dsc]sidechaincompress=threshold={a.get('duck_threshold', 0.03)}"
                  f":ratio={a.get('duck_ratio', 3)}:attack=40:release=600:makeup=1[ducked];"
                  f"[d1][ducked]amix=inputs=2:duration=first:normalize=0,"
                  f"alimiter=limit=0.95:level=0,"
                  f"afade=t=out:st={fade_st:.3f}:d={fade}[aout]")
        else:
            af = f"[1:a]alimiter=limit=0.95:level=0,afade=t=out:st={fade_st:.3f}:d={fade}[aout]"
        ffmpeg([*inputs, "-filter_complex", f"[0:v]{vf}[vout];{af}",
                "-map", "[vout]", "-map", "[aout]",
                "-c:v", "libx264", "-preset", r.get("final_preset", "slow"), "-crf", str(r.get("final_crf", 18)),
                "-profile:v", "high", "-pix_fmt", "yuv420p", "-r", str(self.fps),
                "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
                "-t", f"{total:.4f}", "-movflags", "+faststart"], final, cwd=self.work)
        log.info("DONE -> %s  (%.1fs, %d shots)  subtitles: %s", final, total, len(self.shots),
                 final.with_suffix(".srt").name)

    # ---------------------------------------------------------------- main
    def run(self) -> None:
        self.apply_redo_flags()
        plan = self.preflight()
        est = self.print_plan(plan)
        if self.args.dry_run:
            log.info("Dry run - nothing generated.")
            return
        paid = plan["tts_lines"] or plan["images"] or plan["videos"]
        if paid and not self.mock and not self.args.yes and sys.stdin.isatty():
            ans = input(f"Proceed and spend ~${est:.2f}? [y/N] ").strip().lower()
            if ans not in ("y", "yes"):
                log.info("Aborted by user. Nothing spent.")
                return

        timings = []
        failed = []
        for shot in self.shots:
            try:
                timings.append(self.build_shot(shot))
            except PipelineError as exc:
                log.error("%s FAILED: %s", shot.key, exc)
                failed.append(shot.key)
                if self.args.strict:
                    raise
        if failed:
            raise PipelineError(f"{len(failed)} shot(s) failed: {', '.join(failed)}. Everything already "
                                "generated is cached - fix the issue and re-run; nothing will be paid twice.")

        stem = Path(self.args.input).stem
        name = self.args.output or f"{stem[:1].upper()}{stem[1:]}_Final.mp4"
        if self.args.shots:
            name = name.replace(".mp4", f"_shots_{re.sub(r'[^0-9-]+', '_', self.args.shots)}.mp4")
        if self.mock:
            name = name.replace(".mp4", "_MOCK.mp4")
        self.assemble(timings, self.out_dir / name)


# --------------------------------------------------------------------------------------
def main() -> int:
    ap = argparse.ArgumentParser(description="Audio-first AI movie builder (ElevenLabs + Fal.ai + FFmpeg)",
                                 formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    ap.add_argument("--input", required=True, help="act JSON, e.g. act1.json")
    ap.add_argument("--config", default="config.json")
    ap.add_argument("--enable-video", action="store_true", help="Kling image-to-video for is_hero_video shots")
    ap.add_argument("--dry-run", action="store_true", help="validate + show cost plan, generate nothing")
    ap.add_argument("--mock", action="store_true", help="zero-cost placeholder audio/images (separate cache)")
    ap.add_argument("--shots", help="only build these shots, e.g. '1-3,7' (1-based order in the act)")
    ap.add_argument("--redo-audio", metavar="SHOTS", help="DELETE cached TTS for these shots and pay again")
    ap.add_argument("--redo-image", metavar="SHOTS", help="DELETE cached images for these shots and pay again")
    ap.add_argument("--redo-video", metavar="SHOTS", help="DELETE cached Kling clips for these shots and pay again")
    ap.add_argument("--output", help="output file name inside output/ (default: <Input>_Final.mp4)")
    ap.add_argument("--workdir", default=".", help="where cache/, work/, output/ live (default: .)")
    ap.add_argument("--yes", "-y", action="store_true", help="don't ask for confirmation before spending")
    ap.add_argument("--strict", action="store_true", help="stop at first error (no Ken Burns fallback)")
    ap.add_argument("--verbose", "-v", action="store_true")
    args = ap.parse_args()

    Path(args.workdir).mkdir(parents=True, exist_ok=True)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(message)s", datefmt="%H:%M:%S",
                        handlers=[logging.StreamHandler(sys.stdout),
                                  logging.FileHandler(Path(args.workdir) / "build_movie.log")])
    try:
        cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        log.error("Cannot read config %s: %s", args.config, exc)
        return 2
    shots, problems = load_act(Path(args.input))
    if problems:
        log.error("Act file problems (nothing was spent):\n  - %s", "\n  - ".join(problems))
        return 2
    try:
        MovieBuilder(args, cfg, shots).run()
    except PipelineError as exc:
        log.error("%s", exc)
        return 1
    except KeyboardInterrupt:
        log.warning("Interrupted. Finished assets are cached; in-flight Fal jobs resume on next run.")
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
