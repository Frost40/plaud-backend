"""The two extra opinions of the three-model vote, on the GPU: Nemotron 3 (which voice, every 10 ms) and
MOSS (its own text with speakers and times). Runs in .venv-pyannote, started by app.vote.

usage: vote_worker.py <folder>   holding audio.npy (16 kHz mono float32) and job.json
job.json: {"nemotron": folder, "moss": folder, "pieces": [[start, end], ...] in seconds, "memory_gb": cap}
writes nemotron.npy (10 ms frames x 8 voices) and moss.json (one text per piece)
"""
import json
import os
import re
import sys
import time
from pathlib import Path

os.environ["HF_HUB_OFFLINE"] = "1"   # everything comes from the local folders
# MOSS brings its own Python files; the shared cache can hold another copy under a clashing name.
os.environ["HF_MODULES_CACHE"] = str(Path(sys.argv[1]).resolve() / "modules")
import numpy as np
import torch
from transformers import AutoModelForAudioFrameClassification, AutoModelForCausalLM, AutoProcessor
from transformers.generation import StoppingCriteria
from transformers.utils import logging

# app.speech shows the end of stderr when this fails: only the reason belongs there
logging.disable_progress_bar()
logging.set_verbosity_error()

# "Transcribe the audio; start each segment with its start time and speaker number ([S01], [S02], ...),
# then the text, then its end time." The model was trained with this Chinese wording.
PROMPT = ("请将音频转写为文本，每一段需以起始时间戳和说话人编号（[S01]、[S02]、[S03]…）开头，正文为对应的语音内容，"
          "并在段末标注结束时间戳，以清晰标明该段语音范围。")


def say(fraction: float, message: str = "") -> None:
    print(f"progress {fraction:.3f}" + (f"\nsay {message}" if message else ""), flush=True)   # read by app.speech


def nemotron(folder: str, audio) -> np.ndarray:
    processor = AutoProcessor.from_pretrained(folder, local_files_only=True)
    net = AutoModelForAudioFrameClassification.from_pretrained(
        folder, local_files_only=True, dtype=torch.float16).cuda().eval()
    x = processor(audio, sampling_rate=16000).to("cuda", dtype=torch.float16)
    with torch.inference_mode():
        return net(**x).logits.float().sigmoid()[0].cpu().numpy().astype(np.float16)


class Watch(StoppingCriteria):
    """Reports how far into the recording MOSS has written, and stops a piece that never ends."""
    def __init__(self, tokenizer, prompt: int, start: float, end: float, total: float):
        self.tokenizer, self.prompt, self.start, self.end, self.total = tokenizer, prompt, start, end, total
        self.stop_at = time.time() + max(60.0, end - start)   # normally a third of the audio's length
        self.steps = 0

    def __call__(self, ids, scores, **kw):
        self.steps += 1
        if self.steps % 200 == 0:
            times = re.findall(r"\[(\d+(?:\.\d+)?)\]", self.tokenizer.decode(ids[0, self.prompt:][-200:]))
            if times:
                say(min(self.end, self.start + float(times[-1])) / self.total)
        return torch.full((ids.shape[0],), time.time() > self.stop_at, device=ids.device)


def moss(folder: str, audio, pieces) -> list[str]:
    processor = AutoProcessor.from_pretrained(folder, local_files_only=True, trust_remote_code=True)
    net = AutoModelForCausalLM.from_pretrained(folder, local_files_only=True, trust_remote_code=True,
                                               dtype=torch.bfloat16, attn_implementation="sdpa").cuda().eval()
    prompt = processor.apply_chat_template(
        [{"role": "user", "content": [{"type": "audio", "audio": "x"}, {"type": "text", "text": PROMPT}]}],
        tokenize=False, add_generation_prompt=True)
    texts = []
    for i, (start, end) in enumerate(pieces):
        say(start / pieces[-1][1], f"separating speakers: MOSS, part {i + 1} of {len(pieces)}")
        x = processor(text=[prompt], audio=[audio[int(start * 16000):int(end * 16000)]])
        x = {k: v.cuda() for k, v in x.items()}
        known = x["input_ids"].shape[1]
        with torch.inference_mode():
            out = net.generate(**x, max_new_tokens=500 + int(12 * (end - start)), do_sample=False,
                               stopping_criteria=[Watch(processor.tokenizer, known, start, end, pieces[-1][1])])
        texts.append(processor.tokenizer.decode(out[0, known:], skip_special_tokens=True))
    return texts


def main() -> None:
    folder = Path(sys.argv[1])
    job = json.loads((folder / "job.json").read_text(encoding="utf-8"))
    audio = np.load(folder / "audio.npy")
    # A cap turns "too big" into a clean error; without it Windows spills into RAM and crawls for hours.
    total = torch.cuda.get_device_properties(0).total_memory
    torch.cuda.set_per_process_memory_fraction(min(1.0, job["memory_gb"] * 2**30 / total))
    np.save(folder / "nemotron.npy", nemotron(job["nemotron"], audio))
    torch.cuda.empty_cache()
    texts = moss(job["moss"], audio, job["pieces"])
    (folder / "moss.json").write_text(json.dumps(texts), encoding="utf-8")
    print(f"peak {torch.cuda.max_memory_reserved() / 2**30:.2f} GB", flush=True)


if __name__ == "__main__":
    try:
        main()
    except torch.OutOfMemoryError:
        # torch's own message is long; app.speech keeps only the end of what is printed here
        sys.exit("CUDA out of memory while the extra speaker models were running")
