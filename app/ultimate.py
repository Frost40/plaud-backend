"""ULTIMATE LOCAL (qwen-low) and ULTIMATE CLOUD (opus-medium) transcription modes.

Exact method parity with data/asr-bench/freeze-12.json and MODES-SPEC.md:
- Raw Cohere 2 cuts (35s/480s, 27s/430s, 20s/390s) with glossary boost
- NAME CHECK (qwen-low locally or opus-medium via local `claude -p`) in both Italian and English
- DOUBLE CHECK (Italian only, with Whisper turbo-app)
- Decision: views >= 2, NAME CHECK first (tau = 2), DOUBLE CHECK second (margin = 0, noadd = "safe", turbo > 0.5)
- Clean-up (`cohere.tidy`) runs ONCE at the very end.

Never falls back silently between modes, models, or FAST.
"""
from __future__ import annotations

import bisect
import functools
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import unicodedata
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import httpx
import Levenshtein as L

from app import cohere, glossary, jobs, llm, speech, vault, vote
from app.config import DATA, ROOT, cfg

HTTP_TRANSPORT = None

LOCAL_MODEL = "ultimate-local"
CLOUD_MODEL = "ultimate-cloud"
ULTIMATE_MODELS = (LOCAL_MODEL, CLOUD_MODEL)

VIEWS = ((35, 480, "view35"), (27, 430, "view27"), (20, 390, "view20"))
VIEW_NAMES = tuple(name for _, _, name in VIEWS)
TURBO, NAMED, SWAP = "turbo-app", "named35", "swap35"

NAMECHECK_SIZE = 1300
NAMECHECK_SYSTEM_PROMPT = "You check transcripts. Output only the requested text."
NAMECHECK_PROMPT = """You check automatic transcripts of recorded conversations. They are in Italian or English, often mixed. The speech recogniser writes ordinary words well, but it often mishears names and technical terms: it writes them as ordinary words that make no sense there, or in a spelling that does not exist.

Read the passage and list the names of people, companies, products, software, places and works, the technical terms and the acronyms that the speakers say, each once, in its one correct spelling.
Look above all for words that make no sense where they stand. Work out from the topic and the sentence which name or term was really said; it must sound like what is written. List it only if you are fairly sure.
Do not list ordinary words of daily speech, and do not correct grammar or style.

Terms already known: {gloss}

Write one line per item, nothing else:
correct spelling | wrong text exactly as written in the passage ; another wrong text
Leave the part after | empty if the passage always writes it correctly.

Passage:
{text}"""

FILL = frozenset("eh ehm em mh mhm mm mmm hmm uhm uh um ah oh eeh aah hm uhhuh ehi beh boh".split())
FOLD = str.maketrans("àèéìòùü", "aeeiouu")
CONS = str.maketrans({"q": "k", "c": "k", "g": "k", "b": "p", "d": "t", "v": "f", "z": "s", "y": "i", "w": "u", "j": "i"})
STOP = re.compile(r"[.?!…][\"'”’)]*$")
PUN = re.compile(r"[.,?!;:…]+$")
_LIMIT_RE = re.compile(r"usage[_ ]limit|hit your|rate.?limit|too many requests|\b429\b|overloaded|\b529\b|quota", re.I)

IRR = {
    "won't": "will not", "can't": "can not", "cannot": "can not", "shan't": "shall not",
    "let's": "let us", "gonna": "going to", "wanna": "want to", "gotta": "got to",
    "'cause": "because", "cuz": "because", "alright": "all right", "okay": "ok",
    "kinda": "kind of", "sorta": "sort of", "yep": "yeah", "yup": "yeah", "mr.": "mister",
    "it's": "it is", "that's": "that is", "there's": "there is", "what's": "what is",
    "he's": "he is", "she's": "she is", "who's": "who is", "here's": "here is",
    "where's": "where is", "how's": "how is",
}
SUF = [("n't", " not"), ("'re", " are"), ("'ve", " have"), ("'ll", " will"), ("'d", " would"), ("'m", " am")]


class VramWaitError(RuntimeError):
    """Raised while waiting for local Qwen to idle-sleep and free GPU memory."""

    vram_wait = True

    def __init__(self, message: str, retry_after_s: int = 60):
        super().__init__(message)
        self.retry_after_s = retry_after_s


# ---------- normalization & frozen text rules ----------

def units_it(n: int) -> str:
    u = "zero uno due tre quattro cinque sei sette otto nove dieci undici dodici tredici quattordici quindici sedici diciassette diciotto diciannove".split()
    t = "x x venti trenta quaranta cinquanta sessanta settanta ottanta novanta".split()
    if n < 20:
        return u[n]
    if n < 100:
        tens, rem = t[n // 10], n % 10
        return tens if not rem else (tens[:-1] if rem in (1, 8) else tens) + u[rem]
    if n < 1000:
        return ("" if n // 100 == 1 else u[n // 100]) + "cento" + (units_it(n % 100) if n % 100 else "")
    if n < 10**6:
        return ("mille" if n // 1000 == 1 else units_it(n // 1000) + "mila") + (units_it(n % 1000) if n % 1000 else "")
    return str(n)


def en_num(n: int) -> str:
    u = "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen".split()
    t = "x x twenty thirty forty fifty sixty seventy eighty ninety".split()
    if n < 20:
        return u[n]
    if n < 100:
        return t[n // 10] + (" " + u[n % 10] if n % 10 else "")
    if 1100 <= n < 2000 or 2010 <= n < 2100:
        return en_num(n // 100) + " " + (en_num(n % 100) if n % 100 > 9 else "oh " + u[n % 100] if n % 100 else "hundred")
    if n < 1000:
        return u[n // 100] + " hundred" + (" " + en_num(n % 100) if n % 100 else "")
    if n < 10**6:
        return en_num(n // 1000) + " thousand" + (" " + en_num(n % 1000) if n % 1000 else "")
    return str(n)


def norm_it(text: str) -> list[str]:
    t = unicodedata.normalize("NFC", text.lower())
    t = t.replace("π", " pi greco ").replace("%", " per cento ").replace("°", " grado ")
    t = re.sub(r"(?<=\d)[.,](?=\d{3}\b)", "", t)
    t = re.sub(r"(?<=\d)(?=[^\W\d])|(?<=[^\W\d])(?=\d)", " ", t)
    t = re.sub(r"\d+", lambda m: " " + units_it(int(m[0])) + " ", t)
    t = t.replace("pigreco", "pi greco").replace("pigreca", "pi greco").replace("pi greca", "pi greco").replace("okay", "ok")
    t = re.sub(r"['’`]", " ", t)
    w = re.sub(r"[^\w\s]|_", " ", t).split()
    w = [x for x in w if x not in FILL]
    return [x for i, x in enumerate(w) if i == 0 or x != w[i - 1]]


@functools.lru_cache(200000)
def key_it(w: str) -> tuple[str, ...]:
    return tuple(re.sub(r"\s+", " ", " ".join(norm_it(w))).split())


@functools.lru_cache(200000)
def key_en(w: str) -> tuple[str, ...]:
    t = unicodedata.normalize("NFC", w).strip().lower().replace("’", "'")
    b = t.strip(".,?!;:\"“”()[]…-–— ")
    if b in IRR:
        return tuple(IRR[b].split())
    for s, r in SUF:
        if b.endswith(s) and len(b) > len(s):
            b = b[:-len(s)] + r
            break
    b = b.replace("%", " percent ").replace("$", " dollars ")
    b = re.sub(r"(?<=\d)[.,](?=\d{3}\b)", "", b)
    b = re.sub(r"(?<=\d)(?=[^\W\d])|(?<=[^\W\d])(?=\d)", " ", b)
    b = re.sub(r"\d+", lambda m: f" {en_num(int(m[0]))} ", b).replace("'", "")
    return tuple(re.sub(r"[^\w\s]|_", " ", b).split())


def key_for_language(lang: str | None):
    return key_it if lang == "it" else key_en


def flat(s: str) -> str:
    return re.sub(r"[\W_]+", " ", s.lower().translate(FOLD)).strip()


def sq(s: str) -> str:
    return flat(s).replace(" ", "")


@functools.lru_cache(None)
def term_forms(term: str) -> frozenset[str]:
    m = re.search(r"\((.*?)\)", term)
    parts = [term, re.sub(r"\s*\(.*?\)", "", term), m[1]] if m else [term]
    ok: set[str] = set()
    for p in parts[1:] or parts:
        f = flat(p)
        if f:
            ok |= {f, f.replace(" ", ""), f + "s"}
    return frozenset(ok)


def holds(words, forms_set: set[str] | frozenset[str]) -> set[str]:
    x = f" {flat(' '.join(words))} "
    return {f for f in forms_set if f" {f} " in x}


def alike(a: str, b: str) -> float:
    return L.ratio(sq(a), sq(b))


def sounds(a: str, b: str) -> float:
    def f(s: str) -> str:
        return re.sub(r"(.)\1", r"\1", sq(s).replace("h", "").translate(CONS))
    return max(alike(a, b), L.ratio(f(a), f(b)))


def _word_text(w) -> str:
    return w["w"] if isinstance(w, dict) else w[2]


# ---------- NAME CHECK ----------

def make_windows(raw_words: list[list], size: int = NAMECHECK_SIZE) -> list[str]:
    ws = [w[2].strip() for w in raw_words]
    if not ws:
        return []
    out, a = [], 0
    while a < len(ws):
        b = min(a + size, len(ws))
        if len(ws) - b < size // 3:
            b = len(ws)
        while b < len(ws) and b > a + size // 2 and not re.search(r"[.?!]$", ws[b - 1]):
            b -= 1
        out.append(" ".join(ws[a:b]))
        a = b
    return out


def parse_rows(text: str) -> list[tuple[str, list[str]]]:
    out = []
    for line in text.splitlines():
        if "|" not in line:
            continue
        a, b = line.split("|", 1)
        a = a.strip(" -*\t`")
        if a:
            out.append((a, [x.strip(" \"“”`") for x in b.split(";") if x.strip(" \"“”`")]))
    return out


def dedup_lines(text: str) -> str:
    return "\n".join(dict.fromkeys(text.splitlines()))


def mined_from_windows(window_texts: list[str]) -> dict[str, set[str]]:
    out: dict[str, set[str]] = defaultdict(set)
    for txt in window_texts:
        rows = parse_rows(txt)
        many = Counter(a for a, _ in rows)
        for a, b in rows:
            if many[a] > 5 or len(a.split()) > 4 or len(a) > 40 or not re.search(r"[^\W\d_]{2}", a):
                continue
            wrong = {x for w in b for x in [w.strip(" .,;:")] if x and sq(x) != sq(a) and len(x.split()) <= 4 and sounds(a, x) >= 0.6}
            out[a] |= wrong
            r_parts = [x for x in re.split(r"[\s-]+", a) if flat(x)]
            for w in sorted(wrong):
                q_parts = [x for x in re.split(r"[\s-]+", w) if flat(x)]
                if len(q_parts) == len(r_parts) > 1:
                    for x, y in zip(r_parts, q_parts):
                        if sq(x) != sq(y) and len(x) > 3 and sounds(x, y) >= 0.6:
                            out[x].add(y)
    return dict(out)


def written_counts(word_lists: list[list]) -> tuple[Counter, Counter]:
    low, up = Counter(), Counter()
    for words in word_lists:
        ws = [_word_text(w).strip() for w in words]
        for prev, w in zip([".", *ws], ws):
            w = w.strip(".,?!;:\"'()")
            k = flat(w)
            if w[:1].islower():
                low[k] += 1
            elif w[:1].isupper() and not re.search(r"[.?!…]\W*$", prev):
                up[k] += 1
    return low, up


def namely(a: str, low: Counter, up: Counter) -> bool:
    w = [x for x in re.split(r"[\s-]+", a) if re.search(r"[^\W\d_]", x)]
    return (bool(w) and any(x[:1].isupper() for x in w)
            and any(re.search(r"[A-Z]", x) and len(x) > 1 and low[flat(x)] <= up[flat(x)] for x in w))


def filter_terms(
    rec_windows: list[str],
    rec_words: list[list],
    glossary_terms: list[str],
    sibling_sources: list[tuple[list[str], list]] = (),
    all_word_lists: list[list] | None = None,
) -> tuple[list[str], dict[str, str]]:
    """Exact match to data/asr-bench/namecheck.py:terms."""
    src = [(rec_windows, rec_words), *sibling_sources]
    got: Counter = Counter()
    votes: dict[str, Counter] = defaultdict(Counter)
    for win_texts, _ in src:
        m = mined_from_windows(win_texts)
        for txt in win_texts:
            r_set = {a for a, _ in parse_rows(txt)}
            # Delimit entries with "|" (never in flat()) so hash-order adjacency of separate items cannot false-match.
            every = "|".join(f" {flat(a)} " for a in r_set)
            for a in m:
                got[a] += a in r_set or f" {flat(a)} " in every
        for a, w in m.items():
            for x in sorted(w):
                votes[flat(x)][a] += 1
    body = " " + " ".join(flat(_word_text(w)) for _, ws in src for w in ws) + " "
    known = {f for g in glossary_terms for f in term_forms(g)}
    all_lists = all_word_lists if all_word_lists is not None else [ws for _, ws in src]
    low, up = written_counts(all_lists)
    new = [
        a for a in got
        if flat(a) not in known
        and namely(a, low, up)
        and (got[a] > 1 or body.count(f" {flat(a)} ") > 1)
        and flat(a) not in votes
    ]
    best: dict[str, str] = {}
    for x, c in votes.items():
        a = c.most_common(1)[0][0]
        if x in known or not (a in new or flat(a) in known) or x in flat(a).split() or low[x] > 3:
            continue
        best[x] = a
    return new, best


def apply_swaps(raw_words: list[list], best: dict[str, str]) -> tuple[list[list], int]:
    """Exact match to data/asr-bench/namecheck.py:swapped."""
    if not best:
        return [list(w[:3]) for w in raw_words], 0
    ws = [list(w[:3]) for w in raw_words]
    f_list = [flat(w[2]) for w in ws]
    top = max((len(x.split()) for x in best), default=0)
    out, i, count = [], 0, 0
    while i < len(ws):
        for j in range(min(len(ws), i + top), i, -1):
            g = " ".join(f for f in f_list[i:j] if f)
            if f_list[i] and f_list[j - 1] and g in best and not any(re.search(r"[.?!]$", ws[q][2].strip()) for q in range(i, j - 1)):
                end = re.search(r"[.,?!;:]*$", ws[j - 1][2].strip())[0]
                parts = (best[g] + end).split()
                out += [[ws[i][0], ws[j - 1][1], " " + x] for x in parts]
                i = j
                count += 1
                break
        else:
            out.append(ws[i])
            i += 1
    return out, count


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _atomic_write_json(path: Path, data) -> None:
    _atomic_write_text(path, json.dumps(data, ensure_ascii=False))


def _namecheck_path(rec_id: str) -> Path:
    return DATA / "namecheck" / f"{rec_id}.json"


def save_namecheck(rec_id: str, window_texts: list[str]) -> None:
    _atomic_write_json(_namecheck_path(rec_id), {"windows": list(window_texts)})


def load_siblings(rec_id: str, group: str) -> tuple[list[tuple[list[str], list]], list[list]]:
    """Return (folder_siblings, other_vault_word_lists) for namecheck filtering.

    Inbox mixes unrelated topics, so Inbox recordings never share mined names or swaps as siblings
    (other vault transcripts are still used for lower/upper casing counts).
    """
    siblings: list[tuple[list[str], list]] = []
    other_words: list[list] = []
    is_inbox = group == cfg["inbox"]
    try:
        paths = sorted(vault.BASE.glob("*/*/recording.json"))
    except OSError:
        return siblings, other_words
    for path in paths:
        r_group = path.parent.parent.name
        if r_group.startswith("_"):
            continue
        try:
            r = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            continue
        if not isinstance(r, dict) or r.get("id") == rec_id:
            continue
        rid = r.get("id")
        words = r.get("words") if isinstance(r.get("words"), list) else []
        if words:
            other_words.append(words)
        if not is_inbox and r_group == group and isinstance(rid, str):
            win_texts: list[str] = []
            p = _namecheck_path(rid)
            if p.is_file():
                try:
                    loaded = json.loads(p.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict) and isinstance(loaded.get("windows"), list):
                        win_texts = loaded["windows"]
                except (OSError, ValueError, TypeError):
                    win_texts = []
            if win_texts or words:
                siblings.append((win_texts, words))
    return siblings, other_words


# ---------- alignment, variants, scoring, choose, build ----------

def order(words: list[list]) -> list[list]:
    out = [list(w[:3]) for w in words]
    for a, b in zip(out, out[1:]):
        b[0] = max(a[0], b[0])
        b[1] = max(b[0], b[1])
    return out


def align_places(cands: list[list[list]], key_fn) -> list[tuple[bool, list[tuple[str, ...]], list[list[list]]]]:
    """Exact match to data/asr-bench/mix.py:places."""
    keys = [[(x, i) for i, w in enumerate(c) for x in key_fn(w[2]) if x not in FILL] for c in cands]
    seqs = [[x for x, _ in k] for k in keys]
    at = [{i: i for i in range(len(seqs[0]))}] + [
        {m.a + q: m.b + q for m in L.matching_blocks(L.editops(seqs[0], s), len(seqs[0]), len(s)) for q in range(m.size)}
        for s in seqs[1:]
    ]
    is_new = [lambda j, k=k: j == len(k) or j == 0 or k[j][1] != k[j - 1][1] for k in keys]
    cuts = [tuple([0] * len(seqs))]
    for i in range(len(seqs[0])):
        if all(i in a for a in at):
            v = tuple(a[i] for a in at)
            for c in (v, tuple(x + 1 for x in v)):
                if c != cuts[-1] and all(x >= y for x, y in zip(c, cuts[-1])) and all(f(x) for f, x in zip(is_new, c)):
                    cuts.append(c)
    end = tuple(map(len, seqs))
    if cuts[-1] != end:
        cuts.append(end)

    def wi(k: int, j: int, first: bool) -> int:
        if first:
            return 0
        return keys[k][j][1] if j < len(keys[k]) else len(cands[k])

    out = []
    for q, (a, b) in enumerate(zip(cuts, cuts[1:])):
        tk = [tuple(s[x:y]) for s, x, y in zip(seqs, a, b)]
        ws = [c[wi(k, a[k], q == 0):wi(k, b[k], False)] for k, c in enumerate(cands)]
        out.append((len(set(tk)) == 1, tk, ws))
    return out


def style(new: list[str], old: list[str], first: bool) -> list[str]:
    """Exact match to data/asr-bench/double.py:style."""
    if not new:
        return new
    new = [w.strip() for w in new]
    m = PUN.search(old[-1].strip()) if old else None
    new[-1] = PUN.sub("", new[-1]) + (m[0] if m else "")
    if (old and old[0].strip()[:1].islower() and new[0][:1].isupper()
            and new[0][1:] == new[0][1:].lower() and not re.match(r"I\b", new[0])):
        new[0] = new[0][0].lower() + new[0][1:]
    if first and new[0][:1].islower():
        new[0] = new[0][0].upper() + new[0][1:]
    return new


def find_places(
    views_words: dict[str, list[list]],
    extra_words: dict[str, list[list]],
    piece_times_by_clip: dict[int, list[list]],
    lang: str | None,
) -> tuple[list[dict], dict[str, list[list]], dict[int, tuple[int, int]]]:
    """Exact match to data/asr-bench/double.py:places."""
    key_fn = key_for_language(lang)
    vs = list(VIEW_NAMES)
    words_by_name = {v: [list(w[:3]) for w in views_words[v]] for v in vs}
    src = vs + [v for v in (TURBO, NAMED, SWAP) if v in extra_words]
    for v in src:
        if v not in words_by_name:
            words_by_name[v] = [list(w[:3]) for w in extra_words[v]]
    tag: dict[int, tuple[int, int]] = {}
    for clip, _, v in VIEWS:
        starts = [p[0] for p in piece_times_by_clip[clip]]
        for i, w in enumerate(words_by_name[v]):
            k = max(0, bisect.bisect_right(starts, (w[0] + w[1]) / 2 + 1e-3) - 1) if starts else 0
            tag[id(w)] = (i, k)
    out: list[dict] = []
    at = {v: 0 for v in vs}
    places = align_places([words_by_name[v] for v in src], key_fn)
    for same, tk, ws in places:
        pos = dict(at)
        for v, w in zip(vs, ws):
            at[v] += len(w)
        if same:
            continue
        base = ws[0]
        readings: dict[tuple[str, ...], list[tuple[str, tuple[str, ...]]]] = defaultdict(list)
        for v, t, w in zip(src, tk, ws):
            readings[t].append((v, tuple(x[2].strip() for x in w)))
        t_stamp = base[0][0] if base else (
            words_by_name[vs[0]][pos[vs[0]]][0] if pos[vs[0]] < len(words_by_name[vs[0]]) else 0
        )
        out.append({
            "t": t_stamp,
            "base": tk[0],
            "written": {t: r[0][1] for t, r in readings.items()},
            "src": {t: [v for v, _ in r] for t, r in readings.items()},
            "view": {v: (pos[v], pos[v] + len(w)) for v, w in zip(vs, ws)},
        })
    return out, words_by_name, tag


def build_variants(
    rows: list[dict],
    words_by_name: dict[str, list[list]],
    tag: dict[int, tuple[int, int]],
    every_forms: set[str] | frozenset[str] | None = None,
    double_check: bool = True,
    views_min: int = 2,
) -> tuple[list[dict], dict[str, dict[str, list[str]]]]:
    """Build per-clip piece texts to score, matching double.py:variants.

    When `every_forms` is provided, skips rows/readings that can never be selected by `choose()`
    while preserving the exact DOUBLE CHECK invariant (best reading picked FIRST, then `takes()`).
    """
    pieces_by_clip: dict[int, dict[int, list[int]]] = {}
    for clip, _, v in VIEWS:
        pc: dict[int, list[int]] = defaultdict(list)
        for i, x in enumerate(words_by_name[v]):
            pc[tag[id(x)][1]].append(i)
        pieces_by_clip[clip] = pc

    row_clip_k: list[dict[int, int]] = []
    row_readings: list[set[tuple[str, ...]] | None] = []
    for r in rows:
        r.pop("s", None)
        clip_k: dict[int, int] = {}
        for clip, _, v in VIEWS:
            w = words_by_name[v]
            a, b = r["view"][v]
            if b > a:
                ks = {tag[id(w[i])][1] for i in range(a, b)}
            else:
                ks = {tag[id(w[i])][1] for i in (a - 1, a) if 0 <= i < len(w)}
            if len(ks) == 1:
                clip_k[clip] = next(iter(ks))
        row_clip_k.append(clip_k)
        if every_forms is None:
            row_readings.append(None)
            continue
        if len(clip_k) < views_min:
            row_readings.append(set())
            continue
        base_words = r["written"][r["base"]]
        have = holds(base_words, every_forms)
        name_cands = [
            t for t in r["written"]
            if t != r["base"]
            and (set(r["src"][t]) & {NAMED, SWAP})
            and (holds(r["written"][t], every_forms) - have)
            and not (have - holds(r["written"][t], every_forms))
        ]
        double_possible = double_check and any(
            t != r["base"]
            and TURBO in r["src"][t]
            and len(t) >= len(r["base"])
            and not (have - holds(r["written"][t], every_forms))
            for t in r["written"]
        )
        if not name_cands and not double_possible:
            row_readings.append(set())
        elif double_possible:
            keep = {r["base"]} | {
                t for t in r["written"]
                if not (have - holds(r["written"][t], every_forms))
            }
            row_readings.append(keep)
        else:
            row_readings.append({r["base"], *name_cands})

    jobs_map: dict[str, dict[str, list[str]]] = {}
    for clip, _, v in VIEWS:
        w = words_by_name[v]
        pc = pieces_by_clip[clip]
        j_clip: dict[str, list[str]] = defaultdict(list)

        def add(k_str: str, text: str) -> int:
            lst = j_clip[k_str]
            if text not in lst:
                lst.append(text)
            return lst.index(text)

        for r, clip_k, keep in zip(rows, row_clip_k, row_readings):
            if clip not in clip_k or (keep is not None and not keep):
                continue
            k = clip_k[clip]
            k_str = str(k)
            a, b = r["view"][v]
            indices = pc[k]
            pre = [w[i][2].strip() for i in indices if i < a]
            post = [w[i][2].strip() for i in indices if i >= b]
            old = [w[i][2].strip() for i in range(a, b)]
            first = not pre or bool(STOP.search(pre[-1]))
            got: dict[tuple[str, ...], list[int]] = {}
            for t, x in r["written"].items():
                if keep is not None and t not in keep:
                    continue
                forms = dict.fromkeys([tuple(x), tuple(style(list(x), old, first))]) if x else [()]
                got[t] = [add(k_str, " ".join([*pre, *f, *post])) for f in forms]
            r.setdefault("s", {})[clip] = (k_str, got)
        jobs_map[str(clip)] = dict(j_clip)
    return rows, jobs_map


def apply_scores(rows: list[dict], score_map: dict[str, dict[str, list[float]]]) -> list[dict]:
    """Attach r['d'][clip][reading] = log-prob(reading) - log-prob(base)."""
    for r in rows:
        r["d"] = {}
        for clip, (k_str, got) in r.get("s", {}).items():
            clip_scores = score_map.get(str(clip), {}).get(k_str)
            if not clip_scores:
                continue
            s = {t: max(clip_scores[i] for i in idxs) for t, idxs in got.items()}
            if r["base"] not in s:
                continue
            base_score = s[r["base"]]
            r["d"][clip] = {t: val - base_score for t, val in s.items()}
    return rows


def takes(r: dict, t: tuple[str, ...], g: float, noadd: str = "safe", turbo: float = 0.5) -> bool:
    """Exact match to data/asr-bench/double.py:takes."""
    both = TURBO in r["src"][t] and g > turbo
    if noadd == "safe":
        return both and len(t) >= len(r["base"])
    return both or (len(t) <= len(r["base"]) and g > noadd)


def choose(
    rows: list[dict],
    every_forms: set[str] | frozenset[str],
    margin: float | None = None,
    tau: float | None = 2,
    views: int = 2,
    noadd: str | None = None,
) -> list[tuple[dict, tuple[str, ...], str, float]]:
    """Exact match to data/asr-bench/double.py:choose."""
    out = []
    for r in rows:
        d = r["d"]
        if len(d) < views:
            continue
        scored_keys = [t for t in r["written"] if t != r["base"] and all(t in d[c] for c in d)]
        scores = {t: sum(d[c][t] for c in d) / len(d) for t in scored_keys}
        have = holds(r["written"][r["base"]], every_forms)
        pick = None
        if tau is not None:
            name_cands = [
                t for t in scores
                if (set(r["src"][t]) & {NAMED, SWAP})
                and (holds(r["written"][t], every_forms) - have)
                and not (have - holds(r["written"][t], every_forms))
                and scores[t] > -tau
            ]
            if name_cands:
                t = max(name_cands, key=scores.get)
                pick = (r, t, "name", scores[t])
        if pick is None and margin is not None:
            dbl_cands = [
                t for t in scores
                if not (have - holds(r["written"][t], every_forms))
                and scores[t] > margin
            ]
            if dbl_cands:
                t = max(dbl_cands, key=scores.get)
                if noadd is None or takes(r, t, scores[t], noadd):
                    pick = (r, t, "double", scores[t])
        if pick:
            out.append(pick)
    return out


def build_words(base_words: list[list], picks) -> list[list]:
    """Exact match to data/asr-bench/double.py:build."""
    if not base_words:
        return []
    ws = [list(w[:3]) for w in base_words]
    at = {r["view"][VIEW_NAMES[0]][0]: (r["view"][VIEW_NAMES[0]][1], r["written"][t]) for r, t, *_ in picks}
    out: list[list] = []
    i = 0
    while i <= len(ws):
        if i in at:
            b, x = at[i]
            old = [w[2].strip() for w in ws[i:b]]
            first = not out or bool(STOP.search(out[-1][2].strip()))
            styled = style(list(x), old, first)
            s = ws[i][0] if i < len(ws) else (out[-1][1] if out else 0.0)
            e = ws[b - 1][1] if b > i else s
            if styled:
                n = len(styled)
                out += [[s + (e - s) * q / n, s + (e - s) * (q + 1) / n, " " + w] for q, w in enumerate(styled)]
            if b > i:
                i = b
                continue
        if i < len(ws):
            out.append(ws[i])
        i += 1
    return order(out)


# ---------- Qwen & Claude runners + preflight ----------

def probe_qwen(url: str | None = None, model: str | None = None, effort: str | None = None,
               timeout: float = 3.0) -> dict:
    """Read-only probe of local llama-server. Does NOT wake a sleeping server or reset idle sleep."""
    base = (url or cfg["qwen_url"]).rstrip("/")
    want_model = model or cfg["qwen_model"]
    want_effort = effort or cfg["qwen_effort"]
    try:
        with httpx.Client(timeout=timeout, transport=HTTP_TRANSPORT) as client:
            health = client.get(f"{base}/health")
            if health.status_code == 503:
                raise RuntimeError("Local Qwen4 server is still loading (HTTP 503). Try again shortly.")
            if health.status_code != 200:
                raise RuntimeError(f"Local Qwen4 server is unhealthy (HTTP {health.status_code}).")
            health_data = health.json()
            if not isinstance(health_data, dict) or (health_data.get("status") or "").lower() != "ok":
                raise RuntimeError("Local Qwen4 server did not report status ok.")

            models_res = client.get(f"{base}/v1/models")
            if models_res.status_code != 200:
                raise RuntimeError(f"Local Qwen4 /v1/models failed (HTTP {models_res.status_code}).")
            models_data = models_res.json()
            if not isinstance(models_data, dict):
                raise RuntimeError("Local Qwen4 /v1/models returned non-object JSON.")
            ids = {m.get("id") for m in (models_data.get("data") or []) if isinstance(m, dict)}
            if want_model not in ids:
                raise RuntimeError(
                    f"Local Qwen4 server serves {sorted(x for x in ids if x)}, not {want_model!r}; refusing to fall back."
                )

            props_res = client.get(f"{base}/props")
            if props_res.status_code != 200:
                raise RuntimeError(f"Local Qwen4 /props failed (HTTP {props_res.status_code}).")
            props = props_res.json()
            if not isinstance(props, dict):
                raise RuntimeError("Local Qwen4 /props returned non-object JSON.")
    except httpx.HTTPError as e:
        raise RuntimeError(f"Local Qwen4 server is unreachable at {base}: {e}") from e
    except ValueError as e:
        raise RuntimeError(f"Local Qwen4 server returned invalid JSON: {e}") from e

    levels = (props.get("chat_template_caps") or {}).get("reasoning_effort_levels")
    if levels is not None and want_effort not in levels:
        raise RuntimeError(
            f"Local Qwen4 server does not support reasoning_effort={want_effort!r} (supported: {levels})."
        )
    return {
        "ok": True,
        "is_sleeping": bool(props.get("is_sleeping", False)),
        "model": want_model,
        "effort": want_effort,
    }


def ask_qwen(prompt: str, window_idx: int, total_windows: int, sleep_fn=time.sleep) -> str:
    """Call local Qwen4 with server default sampling (NEVER send temperature)."""
    base = cfg["qwen_url"].rstrip("/")
    model = cfg["qwen_model"]
    cap = int(cfg["qwen_max_tokens"])
    timeout = float(cfg["qwen_timeout_s"])
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": cap,
        "chat_template_kwargs": {
            "enable_thinking": True,
            "reasoning_effort": cfg["qwen_effort"],
        },
    }
    label = f"window {window_idx + 1}/{total_windows}"
    for cutoff_try in range(2):
        data = None
        last_err: Exception | None = None
        for attempt in range(3):
            try:
                with httpx.Client(timeout=timeout, transport=HTTP_TRANSPORT) as client:
                    res = client.post(f"{base}/v1/chat/completions", json=payload)
                if 400 <= res.status_code < 500:
                    raise RuntimeError(f"Local Qwen4 rejected request for {label} (HTTP {res.status_code}): {res.text[:240]}")
                res.raise_for_status()
                data = res.json()
                break
            except (httpx.HTTPError, ValueError) as e:
                last_err = e
                if attempt < 2:
                    sleep_fn(5)
        if data is None:
            raise RuntimeError(f"Local Qwen4 failed on {label} after 3 attempts: {last_err}")
        served = data.get("model")
        if served and served != model:
            raise RuntimeError(f"Local Qwen4 served {served!r} instead of {model!r}; refusing to fall back.")
        choices = data.get("choices") or []
        if not choices:
            raise RuntimeError(f"Local Qwen4 returned no choices on {label}.")
        choice = choices[0]
        finish = choice.get("finish_reason")
        if finish == "stop":
            content = (choice.get("message") or {}).get("content") or ""
            return dedup_lines(content)
        if cutoff_try == 0:
            continue
        raise RuntimeError(
            f"Local Qwen4 cut off on {label} (finish_reason={finish!r}, max_tokens={cap}) on both attempts."
        )
    raise RuntimeError(f"Local Qwen4 failed on {label}.")


def _claude_env(tmp: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("CLAUDE", "ANTHROPIC"))}
    env.update(TEMP=tmp, TMP=tmp, TMPDIR=tmp)
    return env


def _classify_claude(exit_code: int | None, text: str) -> str:
    kind = llm.classify(cfg["claude_namecheck_provider"], exit_code, text)
    if kind == "auth":
        return "auth"
    if kind == "limit" or _LIMIT_RE.search(text or ""):
        return "limit"
    return "other"


def ask_claude(
    prompt: str,
    window_idx: int,
    total_windows: int,
    stop_event: threading.Event | None = None,
    sleep_fn=time.sleep,
) -> str:
    """Call local `claude -p` (opus-medium) in an empty isolated directory."""
    provider = cfg["claude_namecheck_provider"]
    exe = shutil.which(provider)
    if not exe:
        raise llm.ProviderError(provider, "other", "ULTIMATE CLOUD requires the Claude CLI (`claude`), which is not installed.")
    model = cfg["claude_namecheck_model"]
    effort = cfg["claude_namecheck_effort"]
    label = f"window {window_idx + 1}/{total_windows}"
    cmd = [
        exe, "-p", "--model", model, "--effort", effort,
        "--tools", "", "--strict-mcp-config", "--setting-sources", "",
        "--disable-slash-commands", "--no-session-persistence",
        "--output-format", "json", "--system-prompt", NAMECHECK_SYSTEM_PROMPT,
    ]
    last_err: Exception | None = None
    for attempt in range(3):
        if stop_event is not None and stop_event.is_set():
            raise llm.ProviderError(provider, "limit", f"claude cancelled on {label}")
        try:
            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
                so, se = Path(tmp) / "stdout.txt", Path(tmp) / "stderr.txt"
                with so.open("wb") as fo, se.open("wb") as fe:
                    proc = subprocess.run(
                        cmd, input=prompt, stdout=fo, stderr=fe,
                        text=True, encoding="utf-8", errors="replace",
                        cwd=tmp, env=_claude_env(tmp), timeout=1500,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                stdout = so.read_text(encoding="utf-8", errors="replace")
                stderr = se.read_text(encoding="utf-8", errors="replace")
        except subprocess.TimeoutExpired as e:
            last_err = llm.ProviderError(provider, "other", f"claude timed out on {label}: {e}")
            if attempt < 2 and not (stop_event and stop_event.is_set()):
                sleep_fn(2)
                continue
            raise last_err from e

        try:
            data = json.loads(stdout)
        except ValueError as e:
            combined = (stderr + "\n" + stdout).strip()[-400:]
            kind = _classify_claude(proc.returncode, combined)
            if kind in ("auth", "limit"):
                if stop_event is not None:
                    stop_event.set()
                raise llm.ProviderError(provider, kind, llm._format_error(provider, kind, proc.returncode, combined), proc.returncode) from e
            last_err = llm.ProviderError(provider, "other", f"claude returned invalid JSON on {label}: {combined}", proc.returncode)
            if attempt < 2 and not (stop_event and stop_event.is_set()):
                sleep_fn(2)
                continue
            raise last_err from e

        result = data.get("result") or ""
        usage_models = data.get("modelUsage") or {}
        if data.get("is_error") or data.get("subtype") != "success" or proc.returncode != 0:
            detail = (result or stderr or stdout).strip()[-400:]
            kind = _classify_claude(proc.returncode, detail)
            if kind in ("auth", "limit"):
                if stop_event is not None:
                    stop_event.set()
                raise llm.ProviderError(provider, kind, llm._format_error(provider, kind, proc.returncode, detail), proc.returncode)
            last_err = llm.ProviderError(provider, "other", f"claude failed on {label}: {detail}", proc.returncode)
            if attempt < 2 and not (stop_event and stop_event.is_set()):
                sleep_fn(2)
                continue
            raise last_err

        if set(usage_models) != {model}:
            raise llm.ProviderError(
                provider, "other",
                f"claude served {sorted(usage_models)} instead of {model!r}; refusing to fall back.",
                proc.returncode,
            )
        if data.get("stop_reason") not in (None, "end_turn"):
            last_err = llm.ProviderError(provider, "other", f"claude stopped unexpectedly on {label}: {data.get('stop_reason')}")
            if attempt < 2 and not (stop_event and stop_event.is_set()):
                sleep_fn(2)
                continue
            raise last_err
        return dedup_lines(result) if result.strip() else ""
    assert last_err is not None
    raise last_err


def _namecheck_all_cached(cdir: Path | None) -> bool:
    """True when view35 and every NAME CHECK window file are already cached on disk."""
    if cdir is None:
        return False
    v35 = _load_json_if_exists(cdir / "view35.json")
    if not isinstance(v35, dict) or not isinstance(v35.get("words"), list):
        return False
    if not v35["words"]:
        return True
    windows = make_windows(v35["words"])
    return all((cdir / f"win_{i:02d}.txt").is_file() for i in range(len(windows)))


def preflight(mode: str, check_vote: bool = False, skip_llm: bool = False) -> None:
    """Validate all required models, servers, and CLIs before heavy GPU work."""
    if not (ROOT / cfg["cohere_dir"] / "model.safetensors").is_file():
        raise RuntimeError(f"Cohere 2 is missing: {cfg['cohere_dir']} (documentation/SETUP.md)")
    if not skip_llm:
        if mode == LOCAL_MODEL:
            probe_qwen()
        elif mode == CLOUD_MODEL:
            provider = cfg["claude_namecheck_provider"]
            if not shutil.which(provider):
                raise llm.ProviderError(provider, "other", "ULTIMATE CLOUD requires the Claude CLI (`claude`), which is not installed.")
            sign_in = f"sign in to {provider} again"
            if sign_in in jobs.provider_auth_errors():
                raise llm.ProviderError(provider, "auth", sign_in)
        else:
            raise ValueError(f"unknown ultimate mode: {mode!r}")
    elif mode not in ULTIMATE_MODELS:
        raise ValueError(f"unknown ultimate mode: {mode!r}")
    if check_vote:
        for key in ("nemotron_dir", "moss_dir"):
            if not (ROOT / cfg[key] / "config.json").is_file():
                raise RuntimeError(f"the three-model vote needs a model that is missing: {cfg[key]} (documentation/SETUP.md)")
        if not (ROOT / ".venv-pyannote/Scripts/python.exe").is_file():
            raise RuntimeError("the three-model vote needs .venv-pyannote (documentation/SETUP.md)")


# ---------- checkpointing & VRAM handoff ----------

def _cache_dir(rec_id: str, mode: str) -> Path:
    return DATA / "ultimate_cache" / f"{rec_id}_{mode}"


def _audio_fingerprint(rec: dict, audio) -> str:
    h = hashlib.sha256()
    rec_dir = rec.get("_dir")
    stem = rec.get("stem")
    ogg = Path(rec_dir) / f"{stem}.ogg" if rec_dir and stem else None
    if ogg is not None and ogg.is_file():
        st = ogg.stat()
        h.update(f"file:{st.st_size}:{st.st_mtime_ns}:{len(audio)}".encode())
    else:
        n = len(audio)
        h.update(f"mem:{n}".encode())
        if n:
            for idx in (0, n // 2, max(0, n - 1)):
                h.update(f":{float(audio[idx]):.6f}".encode())
    return h.hexdigest()[:16]


def _glossary_hash(terms: list[str], dropped: list[str]) -> str:
    return hashlib.sha256(json.dumps([terms, dropped], ensure_ascii=False).encode("utf-8")).hexdigest()[:16]


def _mode_config_hash(mode: str) -> str:
    payload = {
        "mode": mode,
        "whisper_model": cfg.get("whisper_model"),
        "double_check_languages": cfg.get("ultimate_double_check_languages"),
        "qwen_model": cfg.get("qwen_model") if mode == LOCAL_MODEL else None,
        "qwen_effort": cfg.get("qwen_effort") if mode == LOCAL_MODEL else None,
        "claude_model": cfg.get("claude_namecheck_model") if mode == CLOUD_MODEL else None,
        "claude_effort": cfg.get("claude_namecheck_effort") if mode == CLOUD_MODEL else None,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:16]


def _init_cache(rec: dict, audio, mode: str, terms: list[str], dropped: list[str]) -> tuple[Path, Path, dict]:
    cdir = _cache_dir(rec["id"], mode)
    meta_path = cdir / "meta.json"
    group_hash = hashlib.sha256(rec["group"].encode("utf-8")).hexdigest()[:8]
    fp = f"{_audio_fingerprint(rec, audio)}:{_glossary_hash(terms, dropped)}:{group_hash}:{_mode_config_hash(mode)}"
    meta = {}
    if meta_path.is_file():
        try:
            loaded = json.loads(meta_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                meta = loaded
        except (OSError, ValueError):
            meta = {}
    if meta.get("fingerprint") != fp:
        if cdir.exists():
            shutil.rmtree(cdir, ignore_errors=True)
        cdir.mkdir(parents=True, exist_ok=True)
        meta = {"fingerprint": fp, "terms": terms, "dropped": dropped, "inbox_done": False}
        _atomic_write_json(meta_path, meta)
    return cdir, meta_path, meta


def wait_for_qwen_vram(rec_id: str, need_gb: float, what: str) -> None:
    """Wait (deferring without counting attempts) if local Qwen4 is still holding GPU memory."""
    state_path = DATA / "ultimate_cache" / f"{rec_id}_speakers_wait.json"
    state = _load_json_if_exists(state_path)
    if not isinstance(state, dict):
        state = {}
    try:
        _ensure_gpu_room(LOCAL_MODEL, state_path, state, need_gb, what)
    except (VramWaitError, RuntimeError):
        raise
    else:
        state_path.unlink(missing_ok=True)


def _ensure_gpu_room(mode: str, meta_path: Path, meta: dict, need_gb: float, what: str) -> None:
    speech.free_gpu()
    free = vote._free_gb()
    if free is None or free >= need_gb:
        if meta.pop("vram_wait_started", None) is not None:
            _atomic_write_json(meta_path, meta)
        return
    if mode == LOCAL_MODEL:
        try:
            info = probe_qwen(timeout=2.0)
        except RuntimeError:
            info = None
        if info and not info["is_sleeping"]:
            now = time.time()
            started = meta.get("vram_wait_started") or now
            if "vram_wait_started" not in meta:
                meta["vram_wait_started"] = started
                _atomic_write_json(meta_path, meta)
            elapsed = now - started
            max_wait = float(cfg["qwen_vram_wait_s"])
            if elapsed < max_wait:
                raise VramWaitError(
                    f"Waiting for Qwen4 to unload from GPU ({free:.1f} GB free, {what} needs {need_gb:g} GB; "
                    f"waited {int(elapsed // 60)}/{int(max_wait // 60)} min)",
                    retry_after_s=60,
                )
            meta.pop("vram_wait_started", None)
            _atomic_write_json(meta_path, meta)
            raise RuntimeError(
                f"{what} waited {int(max_wait // 60)} minutes for Qwen4 to unload from GPU, "
                f"but only {free:.1f} GB of {need_gb:g} GB is free"
            )
    vote.room(what, need_gb)


def _sublog(log, emit_progress: bool = False, span: tuple[float, float] | None = None):
    def fn(message: str) -> None:
        log(message)
    if emit_progress and (progress := getattr(log, "progress", None)):
        if span is not None:
            lo, hi = span
            fn.progress = lambda f: progress(lo + (hi - lo) * max(0.0, min(1.0, float(f))))
        else:
            fn.progress = progress
    return fn


def _run_namecheck_local(windows: list[str], glossary_terms: list[str], cdir: Path, log) -> list[str]:
    if not windows:
        return []
    gloss_str = ", ".join(glossary_terms) or "(none)"
    total = len(windows)
    results: list[str] = []
    progress = getattr(log, "progress", None)
    log(f"running NAME CHECK (Local Qwen4, {total} windows)")
    for i, w in enumerate(windows):
        win_path = cdir / f"win_{i:02d}.txt"
        if win_path.is_file():
            results.append(win_path.read_text(encoding="utf-8"))
        else:
            prompt = NAMECHECK_PROMPT.format(gloss=gloss_str, text=w)
            text = ask_qwen(prompt, i, total)
            _atomic_write_text(win_path, text)
            results.append(text)
        if progress:
            progress((i + 1) / total)
    return results


def _run_namecheck_cloud(windows: list[str], glossary_terms: list[str], cdir: Path, log,
                         emit_progress: bool = True,
                         stop_event: threading.Event | None = None) -> list[str]:
    if not windows:
        return []
    gloss_str = ", ".join(glossary_terms) or "(none)"
    total = len(windows)
    results: list[str | None] = [None] * total
    todo: list[int] = []
    for i in range(total):
        win_path = cdir / f"win_{i:02d}.txt"
        if win_path.is_file():
            results[i] = win_path.read_text(encoding="utf-8")
        else:
            todo.append(i)
    if not todo:
        return [r or "" for r in results]
    if emit_progress:
        log(f"running NAME CHECK (Cloud Opus, {len(todo)}/{total} windows)")
    else:
        logging.getLogger(__name__).info("NAME CHECK (Cloud Opus, %d/%d windows) started in background", len(todo), total)
    ev = stop_event if stop_event is not None else threading.Event()
    done_count = total - len(todo)
    done_lock = threading.Lock()
    progress = getattr(log, "progress", None) if emit_progress else None
    workers = max(1, min(int(cfg["claude_namecheck_workers"]), len(todo)))

    def work(idx: int) -> tuple[int, str]:
        if ev.is_set():
            raise llm.ProviderError(cfg["claude_namecheck_provider"], "limit", f"claude cancelled on window {idx + 1}/{total}")
        prompt = NAMECHECK_PROMPT.format(gloss=gloss_str, text=windows[idx])
        text = ask_claude(prompt, idx, total, stop_event=ev)
        _atomic_write_text(cdir / f"win_{idx:02d}.txt", text)
        return idx, text

    errs: list[Exception] = []
    fallback_err: Exception | None = None
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(work, i) for i in todo]
        for fut in as_completed(futures):
            try:
                idx, text = fut.result()
                results[idx] = text
                with done_lock:
                    done_count += 1
                    if progress:
                        progress(done_count / total)
            except Exception as e:
                ev.set()
                if "claude cancelled on " in str(e):
                    if fallback_err is None:
                        fallback_err = e
                else:
                    errs.append(e)
    if errs:
        rank = {"auth": 0, "limit": 1, "other": 2}
        errs.sort(key=lambda exc: rank.get(getattr(exc, "kind", "other"), 2))
        raise errs[0]
    if fallback_err is not None:
        raise fallback_err
    return [r or "" for r in results]


def _load_json_if_exists(path: Path):
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _log_cuts(cut: list, label: str, log) -> None:
    if cut:
        log(f"words may be missing in {label} at " + ", ".join(f"{int(s // 60)}:{int(s % 60):02d}" for s, _ in cut))


def _load_cached_scores(cdir: Path) -> dict[str, dict[str, dict[str, float]]]:
    out: dict[str, dict[str, dict[str, float]]] = {}
    for clip, _, _ in VIEWS:
        sc = _load_json_if_exists(cdir / f"scores_{clip}.json")
        if isinstance(sc, dict):
            # Only load text-keyed dicts; ignore legacy positional lists.
            clean = {
                str(k): {txt: float(val) for txt, val in v.items()}
                for k, v in sc.items() if isinstance(v, dict)
            }
            if clean:
                out[str(clip)] = clean
    return out


def _missing_score_want(
    jobs_map: dict[str, dict[str, list[str]]],
    score_cache: dict[str, dict[str, dict[str, float]]],
) -> dict[str, dict[str, list[str]]]:
    missing: dict[str, dict[str, list[str]]] = {}
    for clip, _, _ in VIEWS:
        c_str = str(clip)
        cached_clip = score_cache.get(c_str, {})
        want_clip: dict[str, list[str]] = {}
        for k, texts in jobs_map.get(c_str, {}).items():
            cached_k = cached_clip.get(k, {})
            todo = [txt for txt in texts if txt not in cached_k]
            if todo:
                want_clip[k] = todo
        if want_clip:
            missing[c_str] = want_clip
    return missing


def _project_scores(
    jobs_map: dict[str, dict[str, list[str]]],
    score_cache: dict[str, dict[str, dict[str, float]]],
) -> dict[str, dict[str, list[float]]]:
    projected: dict[str, dict[str, list[float]]] = {}
    for clip, _, _ in VIEWS:
        c_str = str(clip)
        cached_clip = score_cache.get(c_str, {})
        proj_clip: dict[str, list[float]] = {}
        for k, texts in jobs_map.get(c_str, {}).items():
            cached_k = cached_clip.get(k, {})
            if texts and all(txt in cached_k for txt in texts):
                proj_clip[k] = [cached_k[txt] for txt in texts]
        if proj_clip:
            projected[c_str] = proj_clip
    return projected


def _score_cuts(
    session: cohere.Session,
    audio_path: str,
    jobs_map: dict[str, dict[str, list[str]]],
    piece_times_by_clip: dict[int, list[list]],
    cdir: Path,
    score_cache: dict[str, dict[str, dict[str, float]]],
    log,
    span_base: float = 0.0,
) -> None:
    missing = _missing_score_want(jobs_map, score_cache)
    active = [(clip, block) for clip, block, _ in VIEWS if str(clip) in missing]
    if not active:
        return
    step = (1.0 - span_base) / len(active)
    for idx, (clip, block) in enumerate(active):
        c_str = str(clip)
        want = missing[c_str]
        lo = span_base + idx * step
        hi = span_base + (idx + 1) * step
        log(f"scoring candidate readings ({clip}s cut)")
        piece_blocks = [p[2] for p in piece_times_by_clip[clip]]
        res = session.score(audio_path, clip, block, want, piece_blocks,
                            _sublog(log, emit_progress=True, span=(lo, hi)))
        clip_cache = score_cache.setdefault(c_str, {})
        for k, vals in res.items():
            texts = want.get(k, [])
            if len(vals) == len(texts):
                entry = clip_cache.setdefault(k, {})
                for txt, val in zip(texts, vals):
                    entry[txt] = float(val)
        _atomic_write_json(cdir / f"scores_{clip}.json", clip_cache)


def _valid_named35(cached, expected_terms: list[str]) -> dict | None:
    if (isinstance(cached, dict) and isinstance(cached.get("words"), list)
            and cached.get("terms") == expected_terms):
        return cached
    return None


# ---------- main orchestration ----------

def transcribe(
    rec: dict,
    audio,
    mode: str,
    log,
    check_vote: bool = False,
) -> tuple[list[dict], str | None, list[str], list[str]]:
    """Run ULTIMATE LOCAL or ULTIMATE CLOUD. Returns (tidied_words, language, sent_terms, dropped_terms)."""
    if mode not in ULTIMATE_MODELS:
        raise ValueError(f"unknown ultimate mode: {mode!r}")

    init_terms, init_dropped = glossary.boosted(rec["group"], rec["id"])
    cdir, meta_path, meta = _init_cache(rec, audio, mode, init_terms, init_dropped)
    skip_llm = _namecheck_all_cached(cdir)
    preflight(mode, check_vote=check_vote, skip_llm=skip_llm)

    terms: list[str] = meta.get("terms", init_terms)
    dropped: list[str] = meta.get("dropped", init_dropped)
    inbox_needed = bool(init_dropped and rec["group"] == cfg["inbox"] and not meta.get("inbox_done"))

    views_data: dict[str, dict] = {}
    for _, _, vname in VIEWS:
        cached = _load_json_if_exists(cdir / f"{vname}.json")
        if isinstance(cached, dict) and isinstance(cached.get("words"), list):
            views_data[vname] = cached

    turbo_cached = _load_json_if_exists(cdir / "turbo.json")
    if not isinstance(turbo_cached, list):
        turbo_cached = None
    named35_raw = _load_json_if_exists(cdir / "named35.json")
    score_cache = _load_cached_scores(cdir)

    window_texts: list[str] | None = None
    new_terms: list[str] | None = None
    swapped_words: list[list] | None = None
    swap_count = 0
    lang: str | None = None
    lang_checked = False
    need_double = False
    scored_in_phase1 = False
    phase1_rows: list[dict] | None = None
    phase1_jobs_map: dict[str, dict[str, list[str]]] = {}
    cloud_bg_pool: ThreadPoolExecutor | None = None
    cloud_future = None
    cloud_bg_stop = threading.Event()
    mode_label = "ULTIMATE LOCAL" if mode == LOCAL_MODEL else "ULTIMATE CLOUD"

    phase1_needed = inbox_needed or any(vname not in views_data for _, _, vname in VIEWS)
    try:
        if phase1_needed:
            _ensure_gpu_room(mode, meta_path, meta, cfg["cohere_memory_gb"], "Cohere 2")
            with cohere.Session(log, check_vram=False) as sess:
                audio_path = sess.stage_audio("full", audio)
                if inbox_needed:
                    log("transcribing samples to pick glossary words")
                    sample_path = sess.stage_audio("samples", speech.samples(audio))
                    heard = sess.decode(sample_path, [], _sublog(log, emit_progress=False), clip=35, block=480)
                    sample_text = "".join(w[2] for w in heard["words"])
                    if lead := glossary.leading(rec["group"], sample_text):
                        log(f"glossary: {', '.join(lead)} words first (heard in the samples)")
                        terms, dropped = glossary.boosted(rec["group"], rec["id"], sample_text)
                    meta.update(terms=terms, dropped=dropped, inbox_done=True)
                    _atomic_write_json(meta_path, meta)

                if "view35" not in views_data:
                    log(f"transcribing with {mode_label} (35s cut, {len(terms)} glossary terms)")
                    v35 = sess.decode(audio_path, terms, _sublog(log, emit_progress=True, span=(0.0, 0.30)),
                                      clip=35, block=480)
                    _log_cuts(v35.get("cut") or [], "35s cut", log)
                    _atomic_write_json(cdir / "view35.json", v35)
                    views_data["view35"] = v35

                if not views_data["view35"]["words"]:
                    shutil.rmtree(cdir, ignore_errors=True)
                    return [], None, terms, dropped

                base_tidied = cohere.tidy([{"s": w[0], "e": w[1], "w": w[2]} for w in views_data["view35"]["words"]])
                lang = cohere.language(base_tidied)
                lang_checked = True
                need_double = lang in cfg["ultimate_double_check_languages"]

                # Cloud NAME CHECK overlaps concurrently with GPU view27/view20 decodes.
                if mode == CLOUD_MODEL:
                    windows = make_windows(views_data["view35"]["words"])
                    if windows:
                        cloud_bg_pool = ThreadPoolExecutor(max_workers=1)
                        cloud_future = cloud_bg_pool.submit(
                            _run_namecheck_cloud, windows, terms, cdir,
                            lambda m: logging.getLogger(__name__).info("NAME CHECK bg: %s", m),
                            False, cloud_bg_stop,
                        )
                    else:
                        window_texts = []

                view_spans = ((0.30, 0.56), (0.56, 0.80))
                for (clip, block, vname), span in zip(VIEWS[1:], view_spans):
                    if vname not in views_data:
                        log(f"transcribing with {mode_label} ({clip}s cut)")
                        res = sess.decode(audio_path, terms, _sublog(log, emit_progress=True, span=span),
                                          clip=clip, block=block)
                        _log_cuts(res.get("cut") or [], f"{clip}s cut", log)
                        _atomic_write_json(cdir / f"{vname}.json", res)
                        views_data[vname] = res

                if mode == CLOUD_MODEL:
                    if cloud_future is not None:
                        if not cloud_future.done():
                            log("running NAME CHECK (Cloud Opus, waiting)")
                        window_texts = cloud_future.result()
                        cloud_future = None
                    save_namecheck(rec["id"], window_texts or [])
                    siblings, other_words = load_siblings(rec["id"], rec["group"])
                    new_terms, best = filter_terms(
                        window_texts or [], views_data["view35"]["words"], terms,
                        sibling_sources=siblings, all_word_lists=[views_data["view35"]["words"], *other_words],
                    )
                    swapped_words, swap_count = apply_swaps(views_data["view35"]["words"], best)

                    named35_cached = _valid_named35(named35_raw, [*terms, *new_terms]) if new_terms else None
                    if new_terms and named35_cached is None:
                        log(f"second pass with {len(new_terms)} mined names")
                        named35_cached = sess.decode(
                            audio_path, [*terms, *new_terms],
                            _sublog(log, emit_progress=True, span=(0.0, 0.35)), clip=35, block=480
                        )
                        named35_cached["terms"] = [*terms, *new_terms]
                        _log_cuts(named35_cached.get("cut") or [], "named35 cut", log)
                        _atomic_write_json(cdir / "named35.json", named35_cached)
                        named35_raw = named35_cached

                    # When English/non-Italian (or turbo already cached), finish scoring in the SAME GPU load.
                    if not need_double or turbo_cached is not None:
                        if need_double or new_terms or swap_count > 0:
                            piece_times_by_clip = {clip: views_data[vname]["piece_times"] for clip, _, vname in VIEWS}
                            extra_words: dict[str, list[list]] = {}
                            if need_double and turbo_cached is not None:
                                extra_words[TURBO] = turbo_cached
                            if new_terms and named35_cached is not None:
                                extra_words[NAMED] = named35_cached["words"]
                            if swapped_words is not None:
                                extra_words[SWAP] = swapped_words
                            every_forms = {f for t in [*terms, *(new_terms or [])] for f in term_forms(t)}
                            phase1_rows, w_map, tag = find_places(
                                {v: views_data[v]["words"] for v in VIEW_NAMES}, extra_words, piece_times_by_clip, lang
                            )
                            phase1_rows, phase1_jobs_map = build_variants(
                                phase1_rows, w_map, tag, every_forms=every_forms, double_check=need_double
                            )
                            if _missing_score_want(phase1_jobs_map, score_cache):
                                _score_cuts(sess, audio_path, phase1_jobs_map, piece_times_by_clip, cdir,
                                            score_cache, log, span_base=0.35 if new_terms else 0.0)
                        scored_in_phase1 = True
    finally:
        if cloud_bg_pool is not None:
            if cloud_future is not None and not cloud_future.done():
                cloud_bg_stop.set()
            cloud_bg_pool.shutdown(wait=True, cancel_futures=True)

    if not views_data["view35"]["words"]:
        shutil.rmtree(cdir, ignore_errors=True)
        return [], None, terms, dropped

    if not lang_checked:
        base_tidied = cohere.tidy([{"s": w[0], "e": w[1], "w": w[2]} for w in views_data["view35"]["words"]])
        lang = cohere.language(base_tidied)
        lang_checked = True
        need_double = lang in cfg["ultimate_double_check_languages"]

    # Phase 2: Whisper turbo-app (Italian only), before waking Qwen for Local mode.
    if need_double and turbo_cached is None:
        _ensure_gpu_room(mode, meta_path, meta, 3.0, "Whisper")
        try:
            whisper_model = cfg["whisper_model"]
            whisper_terms = glossary.active(rec["group"], rec["id"])
            hints = ""
            if whisper_terms:
                tokenizer = speech._whisper(whisper_model).hf_tokenizer
                hints, w_dropped = glossary.hotwords(rec["group"], rec["id"], tokenizer)
                if w_dropped and rec["group"] == cfg["inbox"]:
                    sample_text = "".join(w[2] for w in views_data["view35"]["words"])
                    hints, _ = glossary.hotwords(rec["group"], rec["id"], tokenizer, sample_text)
            log(f"transcribing with {whisper_model} for DOUBLE CHECK")
            whisper_log = _sublog(log, emit_progress=True, span=(0.80, 1.0))
            on_prog = getattr(whisper_log, "progress", None)
            if on_prog is not None:
                w_words, _ = speech.transcribe(audio, whisper_model, hints, on_progress=on_prog)
            else:
                w_words, _ = speech.transcribe(audio, whisper_model, hints)
            turbo_cached = [[w["s"], w["e"], w["w"]] for w in w_words]
            _atomic_write_json(cdir / "turbo.json", turbo_cached)
        finally:
            speech.free_gpu()

    # Phase 3: NAME CHECK (Local Qwen4, or Cloud when Phase 1 was already cached from a prior run).
    if window_texts is None:
        windows = make_windows(views_data["view35"]["words"])
        if mode == LOCAL_MODEL:
            window_texts = _run_namecheck_local(windows, terms, cdir, log)
        else:
            window_texts = _run_namecheck_cloud(windows, terms, cdir, log, emit_progress=True)
        save_namecheck(rec["id"], window_texts)

    if new_terms is None or swapped_words is None:
        siblings, other_words = load_siblings(rec["id"], rec["group"])
        new_terms, best = filter_terms(
            window_texts, views_data["view35"]["words"], terms,
            sibling_sources=siblings, all_word_lists=[views_data["view35"]["words"], *other_words],
        )
        swapped_words, swap_count = apply_swaps(views_data["view35"]["words"], best)

    # Fast path for non-Italian when NAME CHECK found nothing: skip alignment, scoring, and build.
    if not need_double and not new_terms and swap_count == 0:
        log("building final transcript")
        tidied = cohere.tidy([{"s": w[0], "e": w[1], "w": w[2]} for w in views_data["view35"]["words"]])
        final_lang = cohere.language(tidied) or lang
        shutil.rmtree(cdir, ignore_errors=True)
        return tidied, final_lang, terms, dropped

    piece_times_by_clip = {clip: views_data[vname]["piece_times"] for clip, _, vname in VIEWS}
    every_forms = {f for t in [*terms, *new_terms] for f in term_forms(t)}
    named35_cached = _valid_named35(named35_raw, [*terms, *new_terms]) if new_terms else None
    need_named35 = bool(new_terms) and named35_cached is None

    def _compute_variants():
        extra_words: dict[str, list[list]] = {}
        if need_double and turbo_cached is not None:
            extra_words[TURBO] = turbo_cached
        if new_terms and named35_cached is not None:
            extra_words[NAMED] = named35_cached["words"]
        if swapped_words is not None:
            extra_words[SWAP] = swapped_words
        rows_out, w_map, tag = find_places(
            {v: views_data[v]["words"] for v in VIEW_NAMES}, extra_words, piece_times_by_clip, lang
        )
        return build_variants(rows_out, w_map, tag, every_forms=every_forms, double_check=need_double)

    # Phase 4: Post-NAME CHECK GPU (`named35` if needed + `score` in ONE Cohere 2 load).
    if scored_in_phase1 and not need_named35:
        rows = phase1_rows or []
        jobs_map = phase1_jobs_map
    else:
        rows = None
        jobs_map = {}
        need_score = True
        if not need_named35:
            rows, jobs_map = _compute_variants()
            need_score = bool(_missing_score_want(jobs_map, score_cache))
        if need_named35 or need_score:
            _ensure_gpu_room(mode, meta_path, meta, cfg["cohere_memory_gb"], "Cohere 2")
            with cohere.Session(log, check_vram=False) as sess:
                audio_path = sess.stage_audio("full", audio)
                if need_named35:
                    log(f"second pass with {len(new_terms)} mined names")
                    named35_cached = sess.decode(
                        audio_path, [*terms, *new_terms],
                        _sublog(log, emit_progress=True, span=(0.0, 0.35)), clip=35, block=480
                    )
                    named35_cached["terms"] = [*terms, *new_terms]
                    _log_cuts(named35_cached.get("cut") or [], "named35 cut", log)
                    _atomic_write_json(cdir / "named35.json", named35_cached)
                    rows = None
                if rows is None:
                    rows, jobs_map = _compute_variants()
                if _missing_score_want(jobs_map, score_cache):
                    _score_cuts(sess, audio_path, jobs_map, piece_times_by_clip, cdir,
                                score_cache, log, span_base=0.35 if need_named35 else 0.0)

    # Phase 5: Frozen decision, build, single tidy, cleanup.
    log("building final transcript")
    apply_scores(rows, _project_scores(jobs_map, score_cache))
    picks = choose(
        rows, every_forms,
        margin=0 if need_double else None,
        tau=2, views=2,
        noadd="safe" if need_double else None,
    )
    raw_final = build_words(views_data["view35"]["words"], picks)
    tidied = cohere.tidy([{"s": w[0], "e": w[1], "w": w[2]} for w in raw_final])
    final_lang = cohere.language(tidied) or lang
    shutil.rmtree(cdir, ignore_errors=True)
    return tidied, final_lang, terms, dropped
