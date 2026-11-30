"""Build beats.json for a footage-driven topic: each [SHOT: footage a,b,c] line
lists footage/<name>.mp4 files (or a name prefix); every narration sentence is
cut into ~3.6 s pieces, each a fresh window of the next clip, skipping the
first 15% and last 20% of every clip (titles, end cards).
Usage: python -m pipeline.footage_beats topics/<slug>"""
import glob, json, math, os, re, subprocess, sys
from pathlib import Path


def dur(f):
    return float(subprocess.check_output(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                                          "-of", "csv=p=0", f]))


def main(topic: str, cut: float = 3.6, zoom: float = 1.14):
    T = Path(topic)
    os.chdir(T)
    shots = json.loads(Path("shots.json").read_text())
    D = {f: dur(f) for f in glob.glob("footage/*.mp4")}
    cursor = {}

    def pool(spec):
        out = []
        for key in [k.strip() for k in spec.split(",") if k.strip()]:
            out += [f"footage/{key}.mp4"] if f"footage/{key}.mp4" in D else \
                sorted(f for f in D if os.path.basename(f).startswith(key))
        return out

    def take(f, seg):
        lo, hi = D[f] * 0.15 + 0.5, D[f] * 0.80
        c = cursor.get(f, lo)
        if c + seg > hi:
            c = lo
        cursor[f] = c + seg + 0.4
        return round(c, 2)

    beats = {}
    Path("images").mkdir(exist_ok=True)
    for e in shots:
        files = pool(e["visual_description"].replace("footage", "", 1))
        assert files, e["id"]
        side = json.loads(Path(f"voiceover/{e['id']}.json").read_text())
        total = side["duration_sec"] + 0.5
        spans = side.get("sentences")
        if spans:  # exact sentence timings from the voice stage: cut on the words
            starts = [0.0] + [s["start"] for s in spans[1:]]
            lens = [b - a for a, b in zip(starts, starts[1:] + [total])]
        else:
            sents = [x for x in re.split(r"(?<=[.!?])\s+", e["narration"]) if x.strip()]
            W = sum(len(x) for x in sents)
            lens = [total * len(t) / W for t in sents]
        out, k = [], 0
        for d in lens:
            n = max(1, math.ceil(d / cut))
            for _ in range(n):
                f = files[k % len(files)]; k += 1
                out.append({"path": f, "weight": round(d / n * 100), "start": take(f, d / n), "zoom": zoom})
        beats[e["id"]] = out
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", str(out[0]["start"] + 0.5), "-i", out[0]["path"],
                        "-frames:v", "1", "-vf", "scale=1920:1080", f"images/{e['id']}.png"], check=True)
    Path("beats.json").write_text(json.dumps(beats, indent=1))
    print("cuts", sum(len(v) for v in beats.values()))


if __name__ == "__main__":
    main(sys.argv[1])
