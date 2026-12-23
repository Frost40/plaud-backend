"""The three-model vote: counting, storing, failing and recovering, without any model."""
import json
from pathlib import Path

import numpy as np
import pytest

from app import pipeline, speech, vault, vote


def words(*items):
    return [{"s": s, "e": e, "w": " " + w} for s, e, w in items]


SAID = words((0, 1, "uno"), (1, 2, "due"), (2, 3, "tre"), (3, 4, "quattro"), (4, 5, "cinque"), (5, 6, "sei"))
TURNS = [(0, 4, 0), (4, 6, 1)]


def probs(*voices):   # one voice per second
    p = np.zeros((len(voices) * 100, 8), np.float16)
    for i, v in enumerate(voices):
        p[i * 100:(i + 1) * 100, v] = 0.9
    return p


def test_two_of_three_win():
    text = "[0.0][S01] uno due tre[3.0][3.0][S02] quattro cinque sei[6.0]"
    # Nemotron's voices are 5 and 2; both agree with MOSS that word four on is the second person
    labels, missing = vote.count(SAID, TURNS, probs(5, 5, 5, 2, 2, 2), [text], [(0, 6)])
    assert labels == [0, 0, 0, 1, 1, 1] and missing == []
    assert speech.word_speakers(SAID, TURNS, vote.runs(SAID, labels)) == labels


def test_pieces_are_joined_by_name_and_holes_are_reported():
    first, second = "[0.0][S01] uno due tre[3.0]", "[0.0][S01] quattro[1.0][1.0][S02] cinque sei[3.0]"
    labels, missing = vote.count(SAID, [(0, 3, 0), (3, 4, 1), (4, 6, 0)], probs(0, 0, 0, 1, 0, 0),
                                 [first, second], [(0, 3), (3, 6)])
    assert labels == [0, 0, 0, 1, 0, 0]   # S01 of the second piece is somebody else than S01 of the first
    late = words(*((s, s + 1, f"w{s}") for s in range(30)))
    labels, missing = vote.count(late, [(0, 30, 0)], probs(*[0] * 30), ["[0.0][S01] w0 w1 w2[3.0]"], [(0, 30)])
    assert labels == [0] * 30 and missing == [[4, 30]]


def test_pieces_cut_in_the_longest_pause():
    talk = [w for w in words(*((s, s + 1, "a") for s in range(1500))) if not 555 <= w["s"] < 565]
    cuts = vote.pieces(talk, 1500)
    assert cuts[0] == (0.0, 560.0) and cuts[-1][1] == 1500 and all(e - s <= 600 for s, e in cuts)
    assert vote.pieces([], 300) == [(0.0, 300)]


def test_words_without_a_vote_use_the_turns():
    turns, voted = [(0, 10, "S1"), (10, 20, "S2")], [[0, 9, "S3"]]
    said = words((1, 2, "a"), (12, 13, "b"), (5, 5, "c"))
    assert speech.word_speakers(sorted(said, key=lambda w: w["s"]), turns, voted) == ["S3", "S3", "S2"]


def test_vote_refuses_clearly(tmp_path, monkeypatch):
    for key in ("nemotron_dir", "moss_dir"):
        (tmp_path / key).mkdir()
        (tmp_path / key / "config.json").touch()
        monkeypatch.setitem(vote.cfg, key, str(tmp_path / key))
    monkeypatch.setattr(vote, "_free_gb", lambda: 2.1)
    monkeypatch.setattr(speech, "diarize", lambda *a: pytest.fail("a model ran"))
    with pytest.raises(RuntimeError, match="only 2.1 GB is free.*Qwen4") as e:
        vote.diarize(np.zeros(16000), 0, SAID, lambda m: None)
    assert pipeline.error_kind(e.value) == "other" and pipeline.retry_delay(e.value, 0) == 300
    assert pipeline.error_kind(RuntimeError("the three-model vote failed: CUDA out of memory while")) == "gpu"
    (tmp_path / "moss_dir/config.json").unlink()
    with pytest.raises(RuntimeError, match="missing"):
        vote.diarize(np.zeros(16000), 0, SAID, lambda m: None)


def test_pyannote_failure_is_not_replaced_under_vote(tmp_path, monkeypatch):
    monkeypatch.setattr(speech, "ROOT", tmp_path)   # no .venv-pyannote here
    monkeypatch.setattr(speech, "ProcessPoolExecutor", lambda *a, **k: pytest.fail("sherpa ran"))
    with pytest.raises(RuntimeError, match="pyannote failed"):
        speech.diarize(np.zeros(4), 0, lambda m: None, False)


def test_failed_vote_recovers_with_the_other_mode_and_corrections_survive(tmp_path, monkeypatch):
    monkeypatch.setattr(vault, "BASE", tmp_path)
    rec = vault.new_recording({"id": "of_" + "d" * 32, "title": "Example", "date": "2026-11-17", "duration": "1m"})
    rec.update(words=SAID, stage="transcribed", speaker_mode="vote", duration_s=6)
    vault.save(rec)
    monkeypatch.setattr(speech, "load_audio", lambda _: [])
    result = {"engine": "pyannote", "turns": TURNS, "overlap": [], "embeddings": {}}
    monkeypatch.setattr(speech, "diarize", lambda *a: result)
    monkeypatch.setattr(vote, "diarize", lambda *a: (_ for _ in ()).throw(RuntimeError("the three-model vote failed: x")))
    with pytest.raises(RuntimeError):
        pipeline.resume(rec["id"])
    failed = vault.find(rec["id"])
    assert failed["error"]["stage"] == "speakers" and failed["utterances"] == [] and failed["stage"] == "transcribed"
    pipeline.respeak(rec["id"], 0, lambda m: None, speaker_mode="pyannote")
    fixed = vault.find(rec["id"])
    assert (fixed["stage"], fixed["error"], fixed["speaker_mode"]) == ("speakers", None, "pyannote")
    assert "voted" not in fixed["diarization"]
    # now the vote works, gives "tre" and "quattro" to the other person, and the owner moves "quattro" back
    monkeypatch.setattr(vote, "diarize", lambda *a: result | {"voted": [[0, 2, 0], [2, 6, 1]], "missing": [[2, 13]]})
    pipeline.respeak(rec["id"], 0, lambda m: None, speaker_mode="vote")
    pipeline.add_fix(rec["id"], 3, 4, "S1")
    pipeline.respeak(rec["id"], 0, lambda m: None)   # keeps the recording's mode
    voted = vault.find(rec["id"])
    assert voted["speaker_mode"] == "vote" and voted["diarization"]["missing"] == [[2, 13]]
    assert [(u["spk"], u["text"]) for u in voted["utterances"]] == [
        ("S1", "uno due"), ("S2", "tre"), ("S1", "quattro"), ("S2", "cinque sei")]
    assert json.loads((Path(voted["_dir"]) / "recording.json").read_text(encoding="utf-8"))["diarization"]["turns"][0][:2] == [0, 4]
