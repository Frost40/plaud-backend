"""Transcript model "cohere-2": Cohere Transcribe 2 (2B) with a glossary boost, then a light clean-up.

It writes exactly what is said, so "uh" and "um" are taken out here. Measured against Whisper turbo in
Italian and English in data/asr-bench/RESULTS.md. When the graphics card is too full the job stops with
a message and tries again: it never changes to another model by itself.
"""
import json
import re
import subprocess
import tempfile
import threading
from pathlib import Path

import numpy as np

from app import speech, vote
from app.config import ROOT, cfg

NAME = "cohere-2"

_FILLER = re.compile(r"\W*(?:u+h+|u+h*m+|e+h+m+)\W*", re.I)   # a whole word: uh, um, uhm, ehm; never mm, eh, ah
_STOP = re.compile(r"[.?!…]")
_STOPPED = re.compile(r"[.?!…]\W*$")
# doubled only by stuttering; not here because people mean them: that that, had had, very very, no no, sì sì
_TWICE = frozenset("""the a an i we he she they it to of in on at for with and but or is are was my your our this if as
    il lo la gli le un una di da del della nel nella con per che e è ho ha i sono al alla""".split())

# words common in one language and absent from the other
_COMMON = {"it": frozenset("""che di e la il un non è per una sono si ma le con ho come questo del da cioè perché quindi
               anche ti se lo gli al della io tu mi ci dei nel alla più c'è poi allora qui ha hai abbiamo fare fatto
               era questa cosa""".split()),
           "en": frozenset("""the and you that is of to it we this have they are was not but with so for what be or as can
               on he she my your were would if there their from at by an do just about know think which one all like
               how when""".split())}


def tidy(words: list[dict]) -> list[dict]:
    """Drop "uh, um, uhm, ehm" standing alone and join a small word stuttered twice ("the the").
    A sentence end that sat on a dropped sound moves to the word before it, a capital to the word after."""
    out: list[dict] = []
    capital = True
    for word in words:
        text = word["w"].strip()
        micrometres = text.lower().startswith("um") and out and re.search(r"\d$", out[-1]["w"])   # "5 um"
        if _FILLER.fullmatch(text) and not re.search(r"\bUM\b", text) and not micrometres:
            stop = _STOP.search(text)
            if stop and out and not _STOPPED.search(out[-1]["w"]):
                out[-1]["w"] = out[-1]["w"].rstrip(" ,;:") + stop[0]
            capital = capital or bool(stop) or text.lstrip("\"'“(")[:1].isupper()
            continue
        plain = text.lower().strip(",.")
        if out and plain in _TWICE and out[-1]["w"].strip().lower() in (plain, plain + ","):
            before = out[-1]["w"]
            space = before[:len(before) - len(before.lstrip())]
            out[-1].update(e=word["e"], w=space + before.strip().rstrip(",") + text[len(text.strip(",.")):])
            capital = False
            continue
        shown = word["w"]
        if capital and text[:1].islower():
            shown = re.sub(r"[a-zà-ú]", lambda m: m[0].upper(), shown, count=1)
        out.append({"s": word["s"], "e": word["e"], "w": shown})
        capital = bool(_STOPPED.search(text))
    return out


def language(words: list[dict]) -> str | None:
    """The model does not say which language it heard. Common words are about 40 % of real Italian or
    English speech and 1-3 % of the other; below 15 % it is neither, or too little to tell."""
    said = [w for word in words for w in re.sub(r"[^\w']", " ", word["w"].lower()).split()]
    share, name = max((sum(w in common for w in said) / max(len(said), 1), name) for name, common in _COMMON.items())
    return name if share >= 0.15 else None


def transcribe(audio, terms: list[str], log) -> tuple[list[dict], str | None]:
    """([{s, e, w}], language), like speech.transcribe."""
    folder = ROOT / cfg["cohere_dir"]
    if not (folder / "model.safetensors").is_file():
        raise RuntimeError(f"Cohere 2 is missing: {cfg['cohere_dir']} (documentation/SETUP.md)")
    vote.room("Cohere 2", cfg["cohere_memory_gb"])
    with tempfile.TemporaryDirectory() as tmp:
        np.save(f"{tmp}/audio.npy", audio)
        Path(f"{tmp}/job.json").write_text(json.dumps(
            {"model": str(folder), "terms": terms, "memory_gb": cfg["cohere_memory_gb"]}), encoding="utf-8")
        # normally 2 to 4 s per minute of audio; half the recording's length means something is wrong
        if error := speech.run_worker("cohere_worker.py", [tmp], max(300, int(len(audio) / 16000 / 2)), log):
            raise RuntimeError(f"Cohere 2 failed: {error}")
        data = json.loads(Path(f"{tmp}/words.json").read_text(encoding="utf-8"))
    if data["cut"]:
        log("words may be missing at " + ", ".join(f"{int(s // 60)}:{int(s % 60):02d}" for s, _ in data["cut"]))
    words = tidy([{"s": s, "e": e, "w": w} for s, e, w in data["words"]])
    return words, language(words)


class Session:
    """Persistent Cohere 2 worker session so multiple decode/score passes share a single GPU load."""

    def __init__(self, log, check_vram: bool = True, load_timeout: int = 300):
        self._log = log
        self._check_vram = check_vram
        self._load_timeout = load_timeout
        self._tmp: tempfile.TemporaryDirectory | None = None
        self._err = None
        self._proc: subprocess.Popen | None = None
        self._seq = 0
        self._audio_lens: dict[str, int] = {}

    def __enter__(self) -> "Session":
        folder = ROOT / cfg["cohere_dir"]
        if not (folder / "model.safetensors").is_file():
            raise RuntimeError(f"Cohere 2 is missing: {cfg['cohere_dir']} (documentation/SETUP.md)")
        if self._check_vram:
            vote.room("Cohere 2", cfg["cohere_memory_gb"])
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        tmp = Path(self._tmp.name)
        (tmp / "session.json").write_text(json.dumps(
            {"model": str(folder), "memory_gb": cfg["cohere_memory_gb"]}), encoding="utf-8")
        self._err = tempfile.TemporaryFile("w+", encoding="utf-8", errors="replace")
        try:
            self._proc = subprocess.Popen(
                [str(ROOT / ".venv-pyannote/Scripts/python.exe"),
                 str(ROOT / "app/cohere_worker.py"), "--session", str(tmp)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self._err,
                text=True, encoding="utf-8", errors="replace",
                creationflags=speech._LOW_PRIORITY | getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            self._wait_ready()
        except BaseException:
            self.close()
            raise
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def _stderr_tail(self) -> str:
        if self._err is None:
            return ""
        try:
            self._err.seek(0)
            return self._err.read().strip()[-400:]
        except OSError:
            return ""

    def _kill_on_timeout(self, proc: subprocess.Popen, event: threading.Event) -> None:
        event.set()
        try:
            proc.kill()
        except OSError:
            pass

    def _wait_proc(self) -> None:
        if self._proc is not None:
            try:
                self._proc.wait(timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                pass

    def _wait_ready(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        timed_out_ev = threading.Event()
        timer = threading.Timer(self._load_timeout, self._kill_on_timeout, args=(self._proc, timed_out_ev))
        timer.start()
        try:
            for line in self._proc.stdout:
                text = line.strip()
                if not text:
                    continue
                if text.startswith("say "):
                    self._log(text[4:].strip())
                    continue
                try:
                    msg = json.loads(text)
                except json.JSONDecodeError:
                    continue
                if msg.get("ready"):
                    return
                raise RuntimeError(f"Cohere 2 failed: {msg.get('error') or msg}")
            if timed_out_ev.is_set():
                raise RuntimeError(f"Cohere 2 failed: model did not load within {self._load_timeout // 60} minutes")
            self._wait_proc()
            raise RuntimeError(f"Cohere 2 failed: {self._stderr_tail() or 'worker exited before becoming ready'}")
        finally:
            timer.cancel()

    def stage_audio(self, name: str, audio: np.ndarray) -> str:
        assert self._tmp is not None
        path = Path(self._tmp.name) / f"{name}.npy"
        np.save(path, audio)
        self._audio_lens[str(path)] = len(audio)
        return str(path)

    def _call(self, payload: dict, log, timeout: int) -> dict:
        if self._proc is None or self._proc.stdin is None or self._proc.stdout is None:
            raise RuntimeError("Cohere 2 failed: worker session is closed")
        self._seq += 1
        assert self._tmp is not None
        out_path = Path(self._tmp.name) / f"out_{self._seq}.json"
        req = {**payload, "out": str(out_path)}
        on_progress = getattr(log, "progress", None)
        timed_out_ev = threading.Event()
        timer = threading.Timer(timeout, self._kill_on_timeout, args=(self._proc, timed_out_ev))
        timer.start()
        try:
            self._proc.stdin.write(json.dumps(req) + "\n")
            self._proc.stdin.flush()
            for line in self._proc.stdout:
                text = line.strip()
                if not text:
                    continue
                if on_progress and text.startswith("progress "):
                    try:
                        on_progress(float(text.split()[1]))
                    except (IndexError, ValueError):
                        pass
                elif text.startswith("say "):
                    log(text[4:].strip())
                elif text.startswith("{"):
                    reply = json.loads(text)
                    if not reply.get("ok"):
                        raise RuntimeError(f"Cohere 2 failed: {reply.get('error') or 'unknown error'}")
                    return json.loads(out_path.read_text(encoding="utf-8"))
            if timed_out_ev.is_set():
                raise RuntimeError(f"Cohere 2 failed: no result after {max(1, timeout // 60)} minutes")
            self._wait_proc()
            raise RuntimeError(f"Cohere 2 failed: {self._stderr_tail() or 'worker exited unexpectedly'}")
        except BrokenPipeError:
            self._wait_proc()
            raise RuntimeError(f"Cohere 2 failed: {self._stderr_tail() or 'worker pipe closed'}")
        finally:
            timer.cancel()
            try:
                out_path.unlink(missing_ok=True)
            except OSError:
                pass

    def decode(self, audio_path: str, terms: list[str], log, clip: int = 35, block: int = 480,
               timeout: int | None = None) -> dict:
        if timeout is None:
            secs = self._audio_lens.get(audio_path, 0) / 16000
            timeout = max(300, int(secs / 2))
        return self._call({"cmd": "decode", "audio": audio_path, "terms": list(terms),
                           "clip": int(clip), "block": int(block)}, log, timeout)

    def score(self, audio_path: str, clip: int, block: int, want: dict[str, list[str]],
              piece_blocks: list[int] | None, log, batch: int = 12,
              timeout: int | None = None) -> dict[str, list[float]]:
        if timeout is None:
            secs = self._audio_lens.get(audio_path, 0) / 16000
            timeout = max(600, int(secs / 2))
        return self._call({"cmd": "score", "audio": audio_path, "clip": int(clip), "block": int(block),
                           "want": want, "piece_blocks": piece_blocks, "batch": int(batch)}, log, timeout)

    def close(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is not None:
            try:
                if proc.stdin is not None and proc.poll() is None:
                    proc.stdin.write('{"cmd": "quit"}\n')
                    proc.stdin.flush()
            except OSError:
                pass
            for pipe in (proc.stdin, proc.stdout):
                if pipe is not None:
                    try:
                        pipe.close()
                    except OSError:
                        pass
            try:
                proc.wait(timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    proc.kill()
                except OSError:
                    pass
                try:
                    proc.wait(timeout=5)
                except (OSError, subprocess.TimeoutExpired):
                    pass
        if self._err is not None:
            try:
                self._err.close()
            except OSError:
                pass
            self._err = None
        if self._tmp is not None:
            try:
                self._tmp.cleanup()
            except OSError:
                pass
            self._tmp = None
