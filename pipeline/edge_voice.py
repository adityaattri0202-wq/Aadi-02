"""Free narration with Microsoft Edge TTS, one mp3 + sidecar per shot.

Each sentence is synthesised on its own so the read can breathe: short,
dramatic lines and questions are slower and followed by a longer pause, plain
facts run a little faster. Word timings (for captions and cut sync) are kept,
and the shot is finished with a light broadcast chain (EQ, compression, room).

Usage: python -m pipeline.edge_voice topics/<slug> [voice]"""
import asyncio, json, os, re, subprocess, sys, time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import edge_tts

FX = ("highpass=f=70,equalizer=f=140:t=q:w=1.1:g=3,equalizer=f=3200:t=q:w=1.2:g=2.5,"
      "acompressor=threshold=-20dB:ratio=3:attack=6:release=90:makeup=2,"
      "aecho=0.85:0.6:45|90:0.10|0.05")


def _dramatic(s: str) -> bool:
    return len(s) < 48 or s.endswith("?") or s.startswith(("And ", "But ", "Then ")) and len(s) < 70


# Delivery profiles. "default" is the energetic broadcast read; "chill" is a
# relaxed storyteller: slower, lower, longer breaths between lines.
STYLES = {
    "default": {"fast": ("-6%", "0Hz"), "normal": ("+3%", "0Hz"),
                "pause_slow": 0.55, "pause_normal": 0.22, "pause_last": 0.12, "tag": "v2"},
    "chill": {"fast": ("-14%", "-5Hz"), "normal": ("-6%", "-3Hz"),
              "pause_slow": 0.70, "pause_normal": 0.35, "pause_last": 0.20, "tag": "chill-v1"},
    # Chill but quicker: faster rate, lower pitch kept, shorter pauses.
    "chillfast": {"fast": ("-4%", "-4Hz"), "normal": ("+5%", "-2Hz"),
                  "pause_slow": 0.50, "pause_normal": 0.26, "pause_last": 0.14, "tag": "chillfast-v1"},
    # Matched to the reference voice: tighter pauses (~11% silence), brisk flow.
    "sampleflow": {"fast": ("+4%", "-3Hz"), "normal": ("+10%", "-2Hz"),
                   "pause_slow": 0.38, "pause_normal": 0.16, "pause_last": 0.10, "tag": "sampleflow-v1"},
}


async def _say(text, voice, rate, pitch, proxy):
    c = edge_tts.Communicate(text, voice, rate=rate, pitch=pitch, boundary="WordBoundary", proxy=proxy)
    audio, words = bytearray(), []
    async for ch in c.stream():
        if ch["type"] == "audio":
            audio += ch["data"]
        elif ch["type"] == "WordBoundary":
            words.append({"word": ch["text"], "start": ch["offset"] / 1e7,
                          "end": (ch["offset"] + ch["duration"]) / 1e7})
    return bytes(audio), words


def _dur(f):
    return float(subprocess.check_output(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                                          "-of", "csv=p=0", str(f)]))


def main(topic, voice="en-US-AndrewMultilingualNeural", style="default"):
    P = STYLES[style]
    T = Path(topic); vo = T / "voiceover"; vo.mkdir(exist_ok=True)
    shots = json.loads((T / "shots.json").read_text())
    proxy = os.environ.get("HTTPS_PROXY")

    def one(e):
        side = vo / f"{e['id']}.json"
        fp = f"external-edge-tts-{P['tag']}"
        if side.exists() and json.loads(side.read_text()).get("fingerprint") == fp \
                and json.loads(side.read_text()).get("text") == e["narration"]:
            return json.loads(side.read_text())["duration_sec"]
        sents = [x for x in re.split(r"(?<=[.!?])\s+", e["narration"]) if x.strip()]
        parts, words, spans, t = [], [], [], 0.0
        for i, s in enumerate(sents):
            slow = _dramatic(s)
            rate, pitch = P["fast"] if slow else P["normal"]
            audio, w = b"", []
            for k in range(8):
                try:
                    audio, w = asyncio.run(_say(s, voice, rate, pitch, proxy))
                    if audio:
                        break
                except Exception:
                    pass
                time.sleep(2 + 3 * k)
            if not audio:
                raise RuntimeError(f"no audio for {e['id']} sentence {i}")
            f = vo / f"{e['id']}_s{i}.mp3"; f.write_bytes(audio)
            d = _dur(f)
            pause = P["pause_slow"] if slow else P["pause_normal"]
            if i == len(sents) - 1:
                pause = P["pause_last"]
            parts.append((f, pause))
            words += [{"word": x["word"], "start": round(t + x["start"], 3), "end": round(t + x["end"], 3)} for x in w]
            spans.append({"text": s, "start": round(t, 3), "end": round(t + d, 3)})
            t += d + pause
        inputs, chain = [], []
        for k, (f, pause) in enumerate(parts):
            inputs += ["-i", str(f)]
            chain.append(f"[{k}:a]aresample=44100,apad=pad_dur={pause}[p{k}]")
        graph = ";".join(chain) + ";" + "".join(f"[p{k}]" for k in range(len(parts))) + \
            f"concat=n={len(parts)}:v=0:a=1,{FX}[a]"
        out = vo / f"{e['id']}.mp3"
        subprocess.run(["ffmpeg", "-v", "error", "-y", *inputs, "-filter_complex", graph, "-map", "[a]",
                        "-c:a", "libmp3lame", "-b:a", "192k", "-ar", "44100", str(out)], check=True)
        for f, _ in parts:
            f.unlink()
        d = _dur(out)
        (vo / f"{e['id']}.json").write_text(json.dumps({
            "fingerprint": fp, "provider": "edge_tts", "voice": voice, "style": style,
            "file": out.name, "duration_sec": round(d, 3), "words": words, "sentences": spans,
            "text": e["narration"]}, indent=1))
        return d

    with ThreadPoolExecutor(3) as p:
        ds = list(p.map(one, shots))
    print(len(ds), "shots,", round(sum(ds) / 60, 2), "min")


if __name__ == "__main__":
    main(*sys.argv[1:])
