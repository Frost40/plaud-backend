"""Cohere Transcribe 2 (2B) on the GPU: every word with its time, the glossary lifted while it writes.
Runs in .venv-pyannote, started by app.cohere.

usage:
  cohere_worker.py <folder>            holding audio.npy (16 kHz mono float32) and job.json
  cohere_worker.py --session <folder>  persistent JSON-lines worker reading session.json
job.json: {"model": folder, "terms": [glossary terms], "memory_gb": cap}
writes words.json: {"words": [[start, end, " word"], ...], "cut": [[start, end] of parts the model did not finish],
                    "piece_times": [[start, end, block_idx], ...]}
"""
import json
import os
import re
import sys
from collections import defaultdict
from pathlib import Path

os.environ["HF_HUB_OFFLINE"] = "1"   # everything comes from the local folder
import numpy as np
import torch
from transformers import AutoModelForSpeechSeq2Seq, AutoProcessor, LogitsProcessor
from transformers.models.cohere_asr_v2.modeling_cohere_asr_v2 import CohereAsrV2AlignmentLogits, CohereAsrV2EncoderModelOutput
from transformers.models.cohere_asr_v2.processing_cohere_asr_v2 import _is_chinese_or_japanese_script
from transformers.utils import logging

# app.speech shows the end of stderr when this fails: only the reason belongs there
logging.disable_progress_bar()
logging.set_verbosity_error()

RATE = 16000
BATCH = 4                   # chunks of at most 35 s written at once
LIFT, FIRST = 5.0, 0.25     # glossary boost: the next piece of a term already begun, and the share of it for a first piece


def variants(term: str) -> set[str]:
    """Spellings to lift. "X (Y)" is X and Y apart; the first letter in both cases only for ordinary
    words (a lower-case "sSIM" would lift every word that starts with s)."""
    term = " ".join(term.split())
    both = re.fullmatch(r"(.+?) ?\((.+)\)", term)
    out = set()
    for part in both.groups() if both else [term]:
        word = re.split(r"[\s-]", part)[0]
        ordinary = len(word) > 1 and word[1:] == word[1:].lower()
        out |= {part, part[:1].upper() + part[1:], part[:1].lower() + part[1:]} if ordinary else {part}
    return out - {""}


def loops(text: str) -> bool:
    return bool(re.search(r"(\b\w+\b)(\W+\1\b){7}", text))


class Boost(LogitsProcessor):
    """Lifts the glossary while the model writes: a little where a word may start, more once a term has begun."""
    def __init__(self, tokenizer, terms: list[str], prompt: int):
        self.prompt, self.next, first = prompt, defaultdict(set), set()
        self.skipped = []
        for term in terms:
            for spelling in variants(term):
                ids = tokenizer.encode(spelling, add_special_tokens=False)   # it adds the leading space itself
                start = tokenizer.convert_ids_to_tokens(ids[0]) if ids else ""
                if not start.startswith("▁") or start == "▁":   # a sign the model has no word piece for: lifting it would lift every space
                    self.skipped.append(term)
                    continue
                first.add(ids[0])
                for k in range(1, len(ids)):
                    self.next[tuple(ids[:k])].add(ids[k])
        self.longest = max(map(len, self.next), default=0)
        self.base = torch.zeros(len(tokenizer))
        self.base[list(first)] = LIFT * FIRST
        # after these pieces the text goes on without a space ("l'", "(", "-"), so no new word may start
        self.glue = {i for piece, i in tokenizer.get_vocab().items()
                     if piece == "▁" or (piece[-1] in "'’-([{«“/" and piece != "▁-")}

    def __call__(self, input_ids, scores):
        if self.base.device != scores.device:
            self.base = self.base.to(scores.device)
        add = self.base.repeat(len(scores), 1)
        tail = max(1, self.longest)
        start = max(self.prompt, input_ids.shape[1] - tail)
        hits, shut = set(), []
        for row, written in enumerate(input_ids[:, start:].tolist()):
            if written and written[-1] in self.glue:
                shut.append(row)
            for k in range(1, min(self.longest, len(written)) + 1):
                hits |= {(row, piece) for piece in self.next.get(tuple(written[-k:]), ())}
        if shut:
            add[shut] = 0
        if hits:
            add[tuple(torch.tensor(list(hits), device=scores.device).T)] = LIFT
        return scores + add


def load(folder: str):
    processor = AutoProcessor.from_pretrained(folder)
    # Straight to the GPU: the model does not fit in free RAM. transformers asks for the accelerate package
    # for that, but on one device it only checks that it exists. use_kernels would fetch code from the Hub.
    import transformers.integrations.accelerate as accelerate
    accelerate.is_accelerate_available = lambda: True
    net = AutoModelForSpeechSeq2Seq.from_pretrained(folder, dtype=torch.bfloat16, device_map="cuda", use_kernels=False)
    return net.eval(), processor


def blocks(audio, size: int = 480, slack: int = 60, last: int = 600):
    """(start, end) in samples: about `size` s each, cut in the quietest 0.1 s within `slack` s of the border;
    up to `last` s stay whole. The processor splits each into chunks of at most 35 s."""
    a = 0
    while len(audio) - a > last * RATE:
        low = a + (size - slack) * RATE
        energy = (np.array(audio[low:low + 2 * slack * RATE]) ** 2).reshape(-1, 160).mean(1)
        b = low + (int(np.convolve(energy, np.ones(10), "valid").argmin()) + 5) * 160
        yield a, b
        a = b
    yield a, len(audio)


def timed_words(processor, text: str, row: dict, start: float, end: float) -> list[list]:
    """One chunk's words as [start, end, " word"]; a word the aligner has no time for gets one between its neighbours."""
    words = [(w, aligned) for w, aligned in processor._alignment_targets(text, None)[0] if w.strip()]
    times = iter(row["chunks"])
    known = [next(times)["timestamp"] if aligned and row["chunks"] else None for _, aligned in words]
    if not any(known):
        edges = np.linspace(start, end, len(words) + 1)
        spans = list(zip(edges, edges[1:]))
    else:
        at = [p for i, k in enumerate(known) if k for p in (i, i + .9)]
        t = [start + x for k in known if k for x in k]
        spans = [(start + k[0], start + k[1]) if k else np.interp((i, i + .9), at, t) for i, k in enumerate(known)]
    glued = _is_chinese_or_japanese_script(text)
    return [[round(float(s), 2), round(float(e), 2), ("" if glued and i else " ") + w.strip()]
            for i, ((s, e), (w, _)) in enumerate(zip(spans, words))]


@torch.inference_mode()
def transcribe(net, processor, audio, terms: list[str], clip: int = 35, block_size: int = 480) -> dict:
    processor.feature_extractor.max_audio_clip_s = clip
    if len(audio) < int(0.1 * RATE):
        return {"words": [], "cut": [], "piece_times": []}
    heads = net.config.alignment_head_config
    layers = [heads.word_timestamp_layer + 1, heads.word_boundary_layer + 1]
    stop = net.config.eos_token_id
    boost, words, cut, piece_times = None, [], [], []
    total_len = max(len(audio), 1)
    for block_idx, (a, b) in enumerate(blocks(audio, size=block_size)):
        x = processor.apply_transcription_request(np.array(audio[a:b], dtype=np.float32), None, transcript_mode="verbatim")
        frames = x["attention_mask"].sum(1)   # 10 ms each
        starts = a / RATE + (frames.cumsum(0) - frames) * .01
        prompt = x["decoder_input_ids"].shape[1]
        if terms and boost is None:
            boost = Boost(processor.tokenizer, terms, prompt)
            if boost.skipped:
                print(f"say glossary: {len(set(boost.skipped))} terms cannot be boosted", flush=True)
        for i in range(0, len(frames), BATCH):
            keep = [r for r in range(i, min(i + BATCH, len(frames))) if frames[r] >= 10]   # under 0.1 s there is nothing to hear
            if not keep:
                continue
            features = x["input_features"][keep].to(net.device, net.dtype)
            mask, ids = x["attention_mask"][keep].to(net.device), x["decoder_input_ids"][keep].to(net.device)

            def write(rows, encoded, lift):
                out = net.generate(attention_mask=mask[rows], encoder_outputs=CohereAsrV2EncoderModelOutput(
                    last_hidden_state=encoded.last_hidden_state[rows],
                    attention_mask=None if encoded.attention_mask is None else encoded.attention_mask[rows]),
                    decoder_input_ids=ids[rows], logits_processor=lift, do_sample=False, num_beams=1)[:, prompt:].cpu()
                return processor.decode(out, skip_special_tokens=True), [stop in row for row in out]

            encoded = net.model.encoder(features, attention_mask=mask, output_hidden_states=layers)
            logits = net.get_alignment_logits(encoded, features, mask)
            logits = CohereAsrV2AlignmentLogits(word_timestamp_logits=logits.word_timestamp_logits.float().log_softmax(-1).cpu(),
                                                word_boundary_logits=logits.word_boundary_logits.float().cpu())
            every = list(range(len(keep)))
            texts, ended = write(every, encoded, [boost] if boost else [])
            bad = [j for j in every if not ended[j] or loops(texts[j])] if boost else []
            if bad:   # the boost made a loop: write these chunks again without it
                for j, text, end in zip(bad, *write(bad, encoded, [])):
                    texts[j], ended[j] = text, end
            for r, end, text, row in zip(keep, ended, texts, processor.align_word_timestamps(texts, logits, mask.cpu(), None)):
                span = (float(starts[r]), float(starts[r] + frames[r] * .01))
                piece_times.append([span[0], span[1], block_idx])
                words += timed_words(processor, text, row, *span)
                if not end:
                    cut.append(list(span))
            print(f"progress {min(1.0, span[1] * RATE / total_len):.3f}", flush=True)   # read by app.speech
    return {"words": words, "cut": cut, "piece_times": piece_times}


@torch.inference_mode()
def score(net, processor, audio, clip: int, block_size: int, want: dict[str, list[str]],
          piece_blocks: list[int] | None = None, batch: int = 12) -> dict[str, list[float]]:
    """Log-probability of every candidate piece text given the sound, matching data/asr-bench/run_views.py:score."""
    processor.feature_extractor.max_audio_clip_s = clip
    non_empty = {str(k): v for k, v in want.items() if v}
    if len(audio) < int(0.1 * RATE) or not non_empty:
        return {}
    needed_blocks = None
    block_starts = None
    if piece_blocks is not None:
        needed_blocks = set()
        block_starts = {}
        for idx, bidx in enumerate(piece_blocks):
            block_starts.setdefault(bidx, idx)
        for k_str in non_empty:
            k_int = int(k_str)
            if 0 <= k_int < len(piece_blocks):
                needed_blocks.add(piece_blocks[k_int])
    out: dict[str, list[float]] = {}
    eos = net.config.eos_token_id
    total = len(non_empty)
    done = 0
    k = 0
    for block_idx, (a, b) in enumerate(blocks(audio, size=block_size)):
        if needed_blocks is not None:
            if block_idx not in needed_blocks:
                continue
            k = block_starts[block_idx]
        x = processor.apply_transcription_request(np.array(audio[a:b], dtype=np.float32), None, transcript_mode="verbatim")
        frames = x["attention_mask"].sum(1)
        for i in range(len(frames)):
            if frames[i] < 10:
                continue
            texts = non_empty.get(str(k))
            k += 1
            if not texts:
                continue
            f = x["input_features"][i:i + 1].to(net.device, net.dtype)
            m = x["attention_mask"][i:i + 1].to(net.device)
            d = x["decoder_input_ids"][i:i + 1]
            encoded = net.model.encoder(f, attention_mask=m)
            ids = [processor.tokenizer.encode(t, add_special_tokens=False) + [eos] for t in texts]
            p = d.shape[1]
            order = sorted(range(len(texts)), key=lambda idx: len(ids[idx]))
            val = [0.0] * len(texts)
            for q in range(0, len(texts), batch):
                group = order[q:q + batch]
                max_len = max(len(ids[idx]) for idx in group)
                dec = torch.full((len(group), p + max_len - 1), eos, dtype=torch.long)
                lab = torch.full((len(group), max_len), -1, dtype=torch.long)
                for row_i, idx in enumerate(group):
                    seq = ids[idx]
                    dec[row_i, :p] = d[0]
                    dec[row_i, p:p + len(seq) - 1] = torch.tensor(seq[:-1], dtype=torch.long)
                    lab[row_i, :len(seq)] = torch.tensor(seq, dtype=torch.long)
                enc_out = CohereAsrV2EncoderModelOutput(
                    last_hidden_state=encoded.last_hidden_state.expand(len(group), -1, -1),
                    attention_mask=None if encoded.attention_mask is None else encoded.attention_mask.expand(len(group), -1))
                logits = net(attention_mask=m.expand(len(group), -1), encoder_outputs=enc_out,
                             decoder_input_ids=dec.to(net.device), use_cache=False).logits[:, p - 1:].float().log_softmax(-1)
                lab_dev = lab.to(net.device)
                sums = (logits.gather(2, lab_dev.clamp(min=0)[..., None])[..., 0] * (lab_dev >= 0)).sum(1).tolist()
                for row_i, idx in enumerate(group):
                    val[idx] = sums[row_i]
            out[str(k - 1)] = val
            done += 1
            print(f"progress {min(1.0, done / total):.3f}", flush=True)
    return out


def _apply_memory_cap(memory_gb: float) -> None:
    # A cap turns "too big" into a clean error; without it Windows spills into RAM and crawls for hours.
    total = torch.cuda.get_device_properties(0).total_memory
    torch.cuda.set_per_process_memory_fraction(min(1.0, memory_gb * 2**30 / total))


def _atomic_write_json(path: Path, data) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    os.replace(tmp, path)


def _reconfigure_stdio() -> None:
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def session(folder: Path) -> None:
    _reconfigure_stdio()
    cfg = json.loads((folder / "session.json").read_text(encoding="utf-8"))
    _apply_memory_cap(cfg["memory_gb"])
    net, processor = load(cfg["model"])
    print(json.dumps({"ready": True}), flush=True)
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        cmd = json.loads(line)
        op = cmd.get("cmd")
        if op == "quit":
            return
        audio = None
        try:
            audio = np.load(cmd["audio"], mmap_mode="r")
            out_path = Path(cmd["out"])
            if op == "decode":
                res = transcribe(net, processor, audio, cmd.get("terms") or [],
                                 clip=int(cmd.get("clip", 35)), block_size=int(cmd.get("block", 480)))
            elif op == "score":
                res = score(net, processor, audio,
                            clip=int(cmd.get("clip", 35)), block_size=int(cmd.get("block", 480)),
                            want=cmd.get("want") or {}, piece_blocks=cmd.get("piece_blocks"),
                            batch=int(cmd.get("batch", 12)))
            else:
                raise ValueError(f"unknown session command: {op!r}")
            _atomic_write_json(out_path, res)
            torch.cuda.empty_cache()
            peak = round(torch.cuda.max_memory_reserved() / 2**30, 2)
            print(json.dumps({"ok": True, "out": str(out_path), "peak_gb": peak}), flush=True)
        except torch.OutOfMemoryError:
            print(json.dumps({"ok": False, "error": "CUDA out of memory while Cohere 2 was writing the transcript"}), flush=True)
            sys.exit(1)
        except Exception as e:
            print(json.dumps({"ok": False, "error": str(e)}), flush=True)
            sys.exit(1)
        finally:
            if audio is not None:
                mmap_obj = getattr(audio, "_mmap", None)
                del audio
                if mmap_obj is not None:
                    try:
                        mmap_obj.close()
                    except OSError:
                        pass


def main() -> None:
    _reconfigure_stdio()
    if len(sys.argv) >= 3 and sys.argv[1] == "--session":
        session(Path(sys.argv[2]))
        return
    folder = Path(sys.argv[1])
    job = json.loads((folder / "job.json").read_text(encoding="utf-8"))
    _apply_memory_cap(job["memory_gb"])
    net, processor = load(job["model"])
    out = transcribe(net, processor, np.load(folder / "audio.npy", mmap_mode="r"), job["terms"])
    (folder / "words.json").write_text(json.dumps(out), encoding="utf-8")
    print(f"peak {torch.cuda.max_memory_reserved() / 2**30:.2f} GB", flush=True)


if __name__ == "__main__":
    try:
        main()
    except torch.OutOfMemoryError:
        # torch's own message is long; app.speech keeps only the end of what is printed here
        sys.exit("CUDA out of memory while Cohere 2 was writing the transcript")
