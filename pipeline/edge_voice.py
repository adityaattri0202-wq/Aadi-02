"""Free narration with Microsoft Edge TTS, one mp3 + sidecar per shot.
Usage: python -m pipeline.edge_voice topics/<slug> [voice] [rate]"""
import json, os, subprocess, sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path


def main(topic, voice="en-US-ChristopherNeural", rate="+6%"):
    T = Path(topic); (T / "voiceover").mkdir(exist_ok=True)
    shots = json.loads((T / "shots.json").read_text())
    proxy = ["--proxy", os.environ["HTTPS_PROXY"]] if os.environ.get("HTTPS_PROXY") else []

    def one(e):
        out, raw = T / f"voiceover/{e['id']}.mp3", T / f"voiceover/{e['id']}_raw.mp3"
        for _ in range(3):
            r = subprocess.run(["edge-tts", *proxy, "--voice", voice, "--rate", rate, "--text", e["narration"],
                                "--write-media", str(raw)], capture_output=True)
            if r.returncode == 0 and raw.exists() and raw.stat().st_size > 1000:
                break
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(raw), "-af",
                        "silenceremove=start_periods=1:start_threshold=-45dB,areverse,"
                        "silenceremove=start_periods=1:start_threshold=-45dB,areverse,apad=pad_dur=0.12",
                        "-c:a", "libmp3lame", "-b:a", "192k", "-ar", "44100", str(out)], check=True)
        raw.unlink()
        d = float(subprocess.check_output(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                                           "-of", "csv=p=0", str(out)]))
        (T / f"voiceover/{e['id']}.json").write_text(json.dumps({
            "fingerprint": "external-edge-tts", "provider": "edge_tts", "voice": f"{voice} {rate}",
            "file": out.name, "duration_sec": round(d, 3), "words": [], "text": e["narration"]}, indent=1))
        return d

    with ThreadPoolExecutor(6) as p:
        ds = list(p.map(one, shots))
    print(len(ds), "shots,", round(sum(ds) / 60, 2), "min")


if __name__ == "__main__":
    main(*sys.argv[1:])
