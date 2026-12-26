"""Transcript model "cohere-2": clean-up, language, glossary boost, refusing and recovering, without the model."""
import json
import subprocess

import numpy as np
import pytest

from app import cohere, config, doctor, glossary, jobs, pipeline, server, speech, vault, vote


def words(text, start=0):
    return [{"s": start + i, "e": start + i + .5, "w": " " + w} for i, w in enumerate(text.split())]


def tidied(text):
    return "".join(w["w"] for w in cohere.tidy(words(text))).strip()


def test_sounds_and_stutters_are_cleaned_and_real_words_stay():
    assert tidied("Uh, so it is 5 mm um long.") == "So it is 5 mm long."
    assert tidied("We did it, uh. then uhm we left") == "We did it. Then we left"
    assert tidied("Eh ma UM è l'università, uh-huh") == "Eh ma UM è l'università, uh-huh"
    assert tidied("The, the pixel is 8 um and I I had had that that") == "The pixel is 8 um and I had had that that"
    assert tidied("No no, sì sì, che che cosa") == "No no, sì sì, che cosa"
    assert cohere.tidy([]) == [] and tidied("uh um") == ""
    joined = cohere.tidy(words("the the end"))
    assert joined[0] == {"s": 0, "e": 1.5, "w": " The"}   # one word, over the time of both


def test_language_from_common_words():
    assert cohere.language(words("allora questa è la cosa che non ho fatto perché era tardi")) == "it"
    assert cohere.language(words("so this is the one that we have to think about when they are here")) == "en"
    assert cohere.language(words("bonjour nous voulons partir demain matin")) is None and cohere.language([]) is None


def model_folder(tmp_path, monkeypatch):
    (tmp_path / "cohere").mkdir()
    (tmp_path / "cohere/model.safetensors").touch()
    monkeypatch.setitem(cohere.cfg, "cohere_dir", str(tmp_path / "cohere"))


def test_refuses_clearly_and_tries_again(tmp_path, monkeypatch):
    model_folder(tmp_path, monkeypatch)
    monkeypatch.setattr(vote, "_free_gb", lambda: 2.1)
    monkeypatch.setattr(speech, "run_worker", lambda *a: pytest.fail("the model ran"))
    with pytest.raises(RuntimeError, match="Cohere 2 needs 5.5 GB.*only 2.1 GB is free.*Qwen4") as e:
        cohere.transcribe(np.zeros(16000), [], lambda m: None)
    assert pipeline.error_kind(e.value) == "other" and pipeline.retry_delay(e.value, 0) == 300
    monkeypatch.setattr(vote, "_free_gb", lambda: 7.0)
    monkeypatch.setattr(speech, "run_worker", lambda *a: "CUDA out of memory while Cohere 2 was writing the transcript")
    with pytest.raises(RuntimeError, match="Cohere 2 failed") as e:
        cohere.transcribe(np.zeros(16000), [], lambda m: None)
    assert pipeline.error_kind(e.value) == "gpu"
    (tmp_path / "cohere/model.safetensors").unlink()
    with pytest.raises(RuntimeError, match="missing"):
        cohere.transcribe(np.zeros(16000), [], lambda m: None)


def test_worker_gets_the_glossary_and_unfinished_parts_are_said(tmp_path, monkeypatch):
    model_folder(tmp_path, monkeypatch)
    monkeypatch.setattr(vote, "_free_gb", lambda: None)   # no nvidia-smi: the worker's own cap still holds

    def worker(script, args, limit, log):
        folder = tmp_path.__class__(args[0])
        job = json.loads((folder / "job.json").read_text(encoding="utf-8"))
        assert script == "cohere_worker.py" and job["terms"] == ["GS"] and len(np.load(folder / "audio.npy")) == 16000
        (folder / "words.json").write_text(json.dumps({"words": [[0, 1, " uh"], [1, 2, " ciao"]], "cut": [[65.0, 90.0]]}))
    monkeypatch.setattr(speech, "run_worker", worker)
    said = []
    assert cohere.transcribe(np.zeros(16000), ["GS"], said.append) == ([{"s": 1, "e": 2, "w": " Ciao"}], None)
    assert said == ["words may be missing at 1:05"]


def recording(tmp_path, monkeypatch, group=None, **fields):
    monkeypatch.setattr(vault, "BASE", tmp_path / "vault")
    vault.seed()
    rec = vault.new_recording({"id": "of_" + "c" * 32, "title": "Example", "date": "2026-12-25", "duration": "1m"}, group)
    rec.update(stage="downloaded", duration_s=6, **fields)
    vault.save(rec)
    monkeypatch.setattr(speech, "load_audio", lambda _: np.zeros(16000 * 400, np.float32))
    return rec


def test_new_recordings_use_cohere_and_a_stopped_one_goes_on_with_whisper(tmp_path, monkeypatch):
    assert config.DEFAULTS["transcript_model"] == cohere.NAME == config.DEFAULTS["transcript_models"][0]
    rec = recording(tmp_path, monkeypatch, model="cohere-2")
    monkeypatch.setattr(cohere, "transcribe", lambda *a: (_ for _ in ()).throw(RuntimeError("Cohere 2 needs 5.5 GB")))
    monkeypatch.setattr(speech, "transcribe", lambda *a, **k: pytest.fail("another model took over by itself"))
    with pytest.raises(RuntimeError):
        pipeline.resume(rec["id"])
    failed = vault.find(rec["id"])
    assert (failed["stage"], failed["error"]["stage"], failed["words"]) == ("downloaded", "transcribe", [])
    # the owner chooses Whisper in Settings; the import then goes on with the speakers, not with the words again
    monkeypatch.setattr(speech, "transcribe", lambda *a, **k: (words("ciao a tutti"), "it"))
    pipeline.retranscribe(rec["id"], "large-v3-turbo", 0, lambda m: None)
    fixed = vault.find(rec["id"])
    assert (fixed["stage"], fixed["error"], fixed["model"]) == ("transcribed", None, "large-v3-turbo")
    monkeypatch.setattr(speech, "transcribe", lambda *a, **k: pytest.fail("transcribed twice"))
    monkeypatch.setattr(speech, "diarize", lambda *a: {"engine": "fake", "turns": [[0, 3, 0]], "overlap": [], "embeddings": {}})
    monkeypatch.setattr(vault, "blueprints", lambda: [])
    pipeline.resume(rec["id"])
    assert vault.find(rec["id"])["stage"] == "done"


def test_a_waiting_transcription_never_overwrites_the_next_choice(tmp_path, monkeypatch):
    monkeypatch.setattr(jobs, "DATA", tmp_path)
    waiting = jobs.submit("retranscribe", "one", {"model": "cohere-2", "num_speakers": 0})
    jobs.fail(waiting["id"], "Cohere 2 needs 5.5 GB", 300)
    chosen = jobs.submit("retranscribe", "one", {"model": "large-v3-turbo", "num_speakers": 0})
    assert chosen["id"] == waiting["id"] and chosen["args"]["model"] == "large-v3-turbo" and not chosen["error"]
    assert jobs.next_job()["id"] == chosen["id"]
    jobs.finish(chosen["id"])
    assert jobs.next_job() is None


def test_cohere_keeps_speakers_and_records_its_glossary(tmp_path, monkeypatch):
    rec = recording(tmp_path, monkeypatch, group="Topic", speakers={"S1": {"name": "Alice"}})
    rec["diarization"].update(engine="fake", turns=[[0, 6, "S1"]])
    rec["stage"] = "done"
    vault.save(rec)
    many = [f"term{i}" for i in range(50)]
    monkeypatch.setattr(glossary, "_ranked", lambda *a, **k: (many, 0, []))
    given = []
    monkeypatch.setattr(cohere, "transcribe", lambda audio, terms, log: (given.append(terms), (words("ciao a tutti"), "it"))[1])
    monkeypatch.setattr(speech, "_whisper", lambda name: pytest.fail("Whisper was loaded"))
    pipeline.retranscribe(rec["id"], "cohere-2", 0, lambda m: None)
    now = vault.find(rec["id"])
    assert given == [many[:40]] and now["transcript"]["glossary"] == many[:40] and now["transcript"]["glossary_dropped"] == many[40:]
    assert (now["model"], now["language"], now["stage"]) == ("cohere-2", "it", "done")
    assert [(u["spk"], u["text"]) for u in now["utterances"]] == [("S1", "ciao a tutti")] and now["speakers"]["S1"]["name"] == "Alice"


def test_a_long_inbox_glossary_is_picked_from_samples(tmp_path, monkeypatch):
    rec = recording(tmp_path, monkeypatch)
    general, topic = [f"general{i}" for i in range(45)], ["speckle"]
    monkeypatch.setattr(glossary, "_ranked", lambda folder, rec_id=None, auto=True, text=None: (
        (topic + general, 0, ["Optics"]) if text and "speckle" in text else (general + topic, 0, [])))
    seen = []

    def heard(audio, terms, log):
        seen.append((len(audio) // 16000, terms, hasattr(log, "progress")))
        return words("the speckle size"), "en"
    monkeypatch.setattr(cohere, "transcribe", heard)
    log = lambda m: None
    log.progress = lambda f: None
    pipeline._transcribe(rec, "cohere-2", log)
    assert seen == [(180, [], False), (400, topic + general[:39], True)]


def test_ensemble_still_starts_from_whisper(tmp_path, monkeypatch):
    rec = recording(tmp_path, monkeypatch)
    (tmp_path / "parakeet").mkdir()
    monkeypatch.setitem(pipeline.cfg, "parakeet_dir", str(tmp_path / "parakeet"))
    used = []
    monkeypatch.setattr(speech, "transcribe", lambda audio, model, *a, **k: (used.append(model), (words("bonjour"), "fr"))[1])
    monkeypatch.setattr(cohere, "transcribe", lambda *a: pytest.fail("Cohere ran inside the ensemble"))
    pipeline._transcribe(rec, "ensemble", lambda m: None)
    assert used == ["large-v3-turbo"] and rec["model"] == "ensemble"


def test_estimates_know_every_model(tmp_path, monkeypatch):
    monkeypatch.setattr(vault, "BASE", tmp_path)
    monkeypatch.setattr(server, "_plaud_cache", {"list": [], "error": "", "at": 0})
    keys = lambda model: [s[3] for s in server._job_stages({"kind": "retranscribe", "rec_id": "x", "args": {"model": model}})]
    assert keys("cohere-2") == keys(None) == ["transcribe:cohere-2"]
    assert keys("ensemble") == ["transcribe:large-v3-turbo", "parakeet", "arbiter"]
    assert all(f"transcribe:{m}" in server._DEFAULT_RATES for m in config.DEFAULTS["transcript_models"] if m != "ensemble")
    assert server._infer_key("transcribing with Cohere 2 (3 glossary terms)") == "transcribe"
    assert server._model({}) == "cohere-2" and server._model({"model": "large-v3-turbo"}) == "large-v3-turbo"


# The boost itself lives in the worker's environment (torch, transformers).
WORKER = config.ROOT / ".venv-pyannote/Scripts/python.exe"
CHECK = r'''
import sys; sys.argv = ["x", "."]; sys.path.insert(0, "app")
import numpy as np, torch, cohere_worker as w
from transformers import AutoTokenizer
from app_folder import FOLDER
t = AutoTokenizer.from_pretrained(FOLDER); enc = lambda s: t.encode(s, add_special_tokens=False)
b = w.Boost(t, ["Paris-Dakar", "Paris Texas", "Zorblax", "(foo)", "\u91cf\u5b50", ""], 3); d = enc("Paris-Dakar")
f = lambda *g: b(torch.tensor([[1, 7, 4, *g]]), torch.zeros(1, len(t)))[0]
assert b.skipped == ["(foo)", "\u91cf\u5b50"], b.skipped
s = f(); assert s[d[0]] == 1.25 and s[d[1]] == 0 and s[enc("paris")[0]] == 1.25
s = f(d[0]); assert s[d[1]] == 5 and s[enc("Texas")[0]] == 5
assert f(*enc("l'")).max() == 0
assert b(torch.tensor([[1, 7, d[0]]]), torch.zeros(1, len(t)))[0][d[1]] == 0
assert w.variants("SSIM") == {"SSIM"} and w.variants("speckle") == {"speckle", "Speckle"}
assert w.variants("Optimal Transport (OT)") == {"Optimal Transport", "optimal Transport", "OT"}
assert w.loops("a " + "sneaky " * 9) and not w.loops("no no no no, s\u00ec")
x = np.random.default_rng(0).normal(0, .1, 25 * 60 * w.RATE).astype("f"); q = 470 * w.RATE; x[q:q + 1600] = 0
c = list(w.blocks(x)); assert c[0] == (0, q + 800) and c[-1][1] == len(x) and all(m[1] == n[0] for m, n in zip(c, c[1:]))
print("boost ok")
'''


@pytest.mark.skipif(not (WORKER.is_file() and (config.ROOT / config.DEFAULTS["cohere_dir"] / "tokenizer.json").is_file()),
                    reason="needs .venv-pyannote and the Cohere 2 files")
def test_boost_lifts_only_glossary_pieces():
    code = CHECK.replace("from app_folder import FOLDER", f"FOLDER = {str(config.ROOT / config.DEFAULTS['cohere_dir'])!r}")
    done = subprocess.run([str(WORKER), "-c", code], cwd=config.ROOT, capture_output=True, text=True, timeout=120)
    assert done.stdout.strip() == "boost ok", done.stderr[-2000:]


def test_doctor_names_what_is_missing(tmp_path, monkeypatch):
    monkeypatch.setattr("app.plaud.me", lambda: "ok")
    monkeypatch.setitem(config.cfg, "cohere_dir", str(tmp_path))
    assert "model.safetensors" in doctor.check()["checks"]["Cohere 2"]
    monkeypatch.setitem(config.cfg, "transcript_model", "large-v3-turbo")
    assert doctor.check()["checks"]["Cohere 2"].startswith("optional")
