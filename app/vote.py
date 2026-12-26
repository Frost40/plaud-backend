"""Speaker mode "vote": pyannote, Nemotron 3 and MOSS each say who speaks every word, and two of three win.

Whisper's words stay. pyannote decides how many people there are and names the other two models'
voices, by shared talking time. Measured in documentation/SPEAKER-BENCHMARK.md. Anything that
stops a model stops the job with a message: the mode never falls back to fewer models by itself.
"""
import json
import re
import subprocess
import tempfile
from collections import Counter, defaultdict
from difflib import SequenceMatcher
from pathlib import Path

import numpy as np

from app import speech
from app.config import ROOT, cfg

_SEGMENT = re.compile(r"\[(\d+(?:\.\d+)?)\]\s*\[(S\d+)\](.*?)\[(\d+(?:\.\d+)?)\]", re.S)


def pieces(words: list[dict], total: float, most: float = 600, last: float = 60) -> list[tuple[float, float]]:
    """MOSS takes about 10 minutes at a time on 8 GB: cut in the longest pause of each piece's last minute."""
    cuts = [0.0]
    while total - cuts[-1] > most:
        low, high = cuts[-1] + most - last, cuts[-1] + most
        pauses, t = [], low
        for s, e in [(w["s"], w["e"]) for w in words if w["e"] > low and w["s"] < high] + [(high, high)]:
            s = min(s, high)
            pauses.append((s - t, (s + t) / 2))
            t = max(t, e)
        cuts.append(round(max(pauses)[1], 2))
    return list(zip(cuts, [*cuts[1:], total]))


def _nemotron(words, turns, probs, base, window: int = 60, hop: int = 10) -> list[int]:
    """Nemotron's voice per word, named after pyannote's speakers. Its voices can swap in a long
    recording, so the names are matched again every `hop` seconds inside a moving window."""
    p = probs.astype(np.float32)
    k = max(t[2] for t in turns) + 1
    said = np.zeros((len(p), k), np.float32)
    for s, e, spk in turns:
        said[int(s * 100):int(e * 100), spk] = 1
    loud = np.where(p > 0.5, p, 0)
    used = [c for c in range(p.shape[1]) if (p[:, c] > 0.5).sum() > 50]
    whole, names = loud.T @ said, []
    for t in range(0, len(p), hop * 100):
        a, b = max(0, t + (hop - window) * 50), t + (hop + window) * 50
        names.append((loud[a:b].T @ said[a:b] + 0.02 * whole).argmax(1))   # a silent voice keeps its usual name
    out = []
    for w, spk in zip(words, base):
        a = min(max(int(w["s"] * 100), 0), len(p) - 1)
        heard = p[a:max(int(w["e"] * 100), a + 1)].mean(0)
        name = names[min(int((w["s"] + w["e"]) / 2 / hop), len(names) - 1)]
        score = np.zeros(k)
        for c in used:
            score[name[c]] += heard[c]
        out.append(int(score.argmax()) if score.max() > 0.05 else out[-1] if out else spk)
    return out


def _key(word: str) -> str:
    return " ".join(re.sub(r"[^\w\s]|_", " ", re.sub(r"['’`]", "", word.lower())).split())


def _moss(words, turns, base, text: str, start: float) -> tuple[list[int], list[list[float]]]:
    """MOSS's speaker for the Whisper words of one piece, where both heard the same word nearby in time.
    Short gaps are filled when both sides agree, others keep `base`. Also: what MOSS left out."""
    heard, shared, spans = [], defaultdict(Counter), []
    for m in _SEGMENT.finditer(text):
        s, e, said = start + float(m[1]), start + float(m[4]), m[3].split()
        spans.append((s, e))
        heard += [(s + i * (e - s) / len(said), _key(w), m[2]) for i, w in enumerate(said)]
        for a, b, spk in turns:
            if said and min(e, b) > max(s, a):
                shared[m[2]][spk] += min(e, b) - max(s, a)
    names = {voice: c.most_common(1)[0][0] for voice, c in shared.items()}
    labels: list = [None] * len(words)
    mine = [_key(w["w"]) for w in words]
    for m in SequenceMatcher(None, mine, [h[1] for h in heard], autojunk=False).get_matching_blocks():
        for k in range(m.size):
            if mine[m.a + k] and abs(words[m.a + k]["s"] - heard[m.b + k][0]) < 8:
                labels[m.a + k] = names.get(heard[m.b + k][2])
    i = 0
    while i < len(labels):
        j = i
        while j < len(labels) and labels[j] is None:
            j += 1
        if j > i:
            before, after = labels[i - 1] if i else None, labels[j] if j < len(labels) else None
            fill = before is not None and before == after and j - i <= 6
            labels[i:j] = [before] * (j - i) if fill else base[i:j]
        i = max(j, i + 1)
    missing, hole = [], None
    for w in words:
        if any(s - 1 <= (w["s"] + w["e"]) / 2 <= e + 1 for s, e in spans):
            hole = None
        elif hole:
            hole[1] = w["e"]
        else:
            missing.append(hole := [w["s"], w["e"]])
    return labels, [h for h in missing if h[1] - h[0] >= 10]


def count(words, turns, probs, texts, parts) -> tuple[list[int], list[list[float]]]:
    """The winning speaker of every word, and the spans where MOSS gave no answer (two models decide there)."""
    first = [spk for spk, _ in speech._overlaps(words, turns)]
    second = _nemotron(words, turns, probs, first)
    third, missing = [], []
    for (start, end), text in zip(parts, texts):
        n = len(third)
        part = [w for w in words[n:] if (w["s"] + w["e"]) / 2 < end or end == parts[-1][1]]
        labels, holes = _moss(part, turns, first[n:n + len(part)], text, start)
        third += labels
        missing += holes
    # all three differ: MOSS decides
    return speech.smooth(words, [a if a == b else c for a, b, c in zip(first, second, third)]), missing


def runs(words, labels) -> list[list]:
    """[[start, end, speaker]]: one run per speaker change, or per pause, where pyannote's turns count again."""
    out: list[list] = []
    for w, spk in zip(words, labels):
        if out and out[-1][2] == spk and w["s"] - out[-1][1] <= 0.6:
            out[-1][1] = max(out[-1][1], w["e"])
        else:
            out.append([w["s"], w["e"], spk])
    return out


def _free_gb() -> float | None:
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=30,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
        return int(out.split()[0]) / 1024
    except (OSError, ValueError, IndexError, subprocess.TimeoutExpired):
        return None


def room(what: str, need: float) -> None:
    """Stop with a clear message unless `need` GB of graphics memory are free. Also used by app.cohere."""
    speech.free_gpu()
    free = _free_gb()
    if free is not None and free < need:
        # worded so that pipeline.error_kind sees a passing problem: the job tries again by itself
        raise RuntimeError(f"{what} needs {need:g} GB of free graphics memory, but only {free:.1f} GB is "
                           "free. Another program holds the rest, probably a local AI model such as Qwen4, which "
                           "unloads after 30 idle minutes")


def _ready() -> None:
    for key in ("nemotron_dir", "moss_dir"):
        if not (ROOT / cfg[key] / "config.json").is_file():
            raise RuntimeError(f"the three-model vote needs a model that is missing: {cfg[key]} (documentation/SETUP.md)")
    room("the three-model vote", cfg["vote_memory_gb"])


def diarize(audio, num_speakers: int, words: list[dict], log) -> dict:
    """speech.diarize's result plus the vote: "voted" runs and the spans "missing" from MOSS."""
    def part(low, high):   # the two steps share the job's one progress bar
        def step(message):
            log(message)
        if progress := getattr(log, "progress", None):
            step.progress = lambda f: progress(low + (high - low) * f)
        return step

    _ready()
    data = speech.diarize(audio, num_speakers, part(0, 0.15), False)
    if not words or not data["turns"]:
        return data | {"voted": [], "missing": []}   # nobody speaks: nothing to vote on
    _ready()   # pyannote took minutes; another program may have filled the card meanwhile
    seconds = len(audio) / 16000
    parts = pieces(words, seconds)
    with tempfile.TemporaryDirectory() as tmp:
        np.save(f"{tmp}/audio.npy", audio)
        Path(f"{tmp}/job.json").write_text(json.dumps({
            "nemotron": str(ROOT / cfg["nemotron_dir"]), "moss": str(ROOT / cfg["moss_dir"]),
            "pieces": parts, "memory_gb": cfg["vote_memory_gb"]}), encoding="utf-8")
        # each piece may take its own length (the worker stops it there); more means the worker hangs
        if error := speech.run_worker("vote_worker.py", [tmp], 300 + int(seconds + 60 * len(parts)), part(0.15, 1)):
            raise RuntimeError(f"the three-model vote failed: {error}")
        probs = np.load(f"{tmp}/nemotron.npy")
        texts = json.loads(Path(f"{tmp}/moss.json").read_text(encoding="utf-8"))
    if not any(_SEGMENT.search(text) for text in texts):
        raise RuntimeError("the three-model vote failed: MOSS returned no usable text")
    labels, missing = count(words, data["turns"], probs, texts, parts)
    if missing:
        log("MOSS gave no answer for " + ", ".join(f"{int(s // 60)}:{int(s % 60):02d}-{int(e // 60)}:{int(e % 60):02d}"
                                                   for s, e in missing) + ": two models decide there")
    return data | {"voted": runs(words, labels), "missing": missing}
