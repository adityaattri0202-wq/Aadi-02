"""Burn-in captions in the short-form "viral" style: 1-3 words at a time, big
bold type, key words in yellow, each chunk popping in. Built from the word
timings the voice stage records, placed on the final timeline from the
manifest. Writes topics/<slug>/captions.ass, which render.py burns in.

Usage: python -m pipeline.captions topics/<slug>"""
import json, re, sys
from pathlib import Path

KEY = re.compile(r"^(\d[\d,.]*%?|three|two|four|five|six|seven|eight|nine|ten|hundred|thousand|million|miles?|"
                 r"meters?|feet|years?|months?|hearts?|blood|blue|red|brains?|aliens?|alien|real|ghost|casper|"
                 r"ink|elbows?|invisible|transparent|copper|darkness|dark|never|only|deepest|longest|"
                 r"strangest|record|mystery|danger|monster|giant|jaws?|venom\w*|deadly|first|no|nobody)$", re.I)

HEAD = """[Script Info]
ScriptType: v4.00+
PlayResX: 1920
PlayResY: 1080
WrapStyle: 2

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Cap,Inter Display Black,98,&H00FFFFFF,&H00FFFFFF,&H00000000,&H96000000,-1,0,0,0,100,100,1,0,1,6,3,2,80,80,190,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""


def ts(t):
    t = max(t, 0)
    h, r = divmod(t, 3600); m, s = divmod(r, 60)
    return f"{int(h)}:{int(m):02d}:{s:05.2f}"


def chunks(words, max_words=3):
    cur = []
    for i, w in enumerate(words):
        cur.append(w)
        nxt = words[i + 1] if i + 1 < len(words) else None
        pause = nxt is not None and nxt["start"] - w["end"] > 0.18  # sentence or comma break
        if len(cur) >= max_words or pause:
            yield cur; cur = []
    if cur:
        yield cur


def word_text(w):
    clean = re.sub(r"[^\w%'-]", "", w)
    up = w.upper()
    if KEY.match(clean):
        return r"{\c&H00E4FF&}" + up + r"{\c&HFFFFFF&}"
    return up


def main(topic):
    T = Path(topic)
    m = json.loads((T / "manifest.json").read_text())
    events = []
    for e in m["shots"]:
        words = (e.get("audio") or {}).get("words") or []
        t0 = float(e["start_sec"])
        for c in chunks(words):
            a = t0 + c[0]["start"]
            b = t0 + c[-1]["end"] + 0.08
            text = " ".join(word_text(w["word"]) for w in c)
            events.append([a, b, text])
    pop = r"{\fscx70\fscy70\t(0,90,\fscx108\fscy108)\t(90,160,\fscx100\fscy100)}"
    lines = []
    for i, (a, b, text) in enumerate(events):
        if i + 1 < len(events):
            b = min(b, events[i + 1][0] - 0.01)
        lines.append(f"Dialogue: 0,{ts(a)},{ts(b)},Cap,,0,0,0,,{pop}{text}")
    (T / "captions.ass").write_text(HEAD + "\n".join(lines) + "\n", encoding="utf-8")
    print(len(lines), "caption events")


if __name__ == "__main__":
    main(sys.argv[1])
