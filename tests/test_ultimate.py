"""Offline unit, integration, and frozen benchmark parity tests for ULTIMATE LOCAL and ULTIMATE CLOUD."""
import hashlib
import json
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import numpy as np
import pytest
from fastapi.testclient import TestClient

from app import cohere, config, doctor, glossary, jobs, llm, pipeline, server, speech, ultimate, vault, vote

BENCH = config.ROOT / "data" / "asr-bench"
FREEZE = BENCH / "freeze-12.json"
WORKER = config.ROOT / ".venv-pyannote/Scripts/python.exe"


def _words(text: str, start: float = 0.0) -> list[dict]:
    return [{"s": start + i, "e": start + i + 0.5, "w": " " + w} for i, w in enumerate(text.split())]


def _raw_words(text: str, start: float = 0.0) -> list[list]:
    return [[start + i, start + i + 0.5, " " + w] for i, w in enumerate(text.split())]


def _make_rec(tmp_path, monkeypatch, group="Topic", **fields):
    monkeypatch.setattr(vault, "BASE", tmp_path / "vault")
    monkeypatch.setattr(ultimate, "DATA", tmp_path / "data")
    monkeypatch.setattr(jobs, "DATA", tmp_path / "data")
    vault.seed()
    rec = vault.new_recording(
        {"id": "of_" + "u" * 32, "title": "Ultimate Test", "date": "2026-12-26", "duration": "2m"},
        group,
    )
    rec.update(stage="downloaded", duration_s=120, **fields)
    vault.save(rec)
    return rec


def _setup_models(tmp_path, monkeypatch, with_vote=False):
    cohere_dir = tmp_path / "models" / "cohere"
    cohere_dir.mkdir(parents=True)
    (cohere_dir / "model.safetensors").touch()
    monkeypatch.setitem(config.cfg, "cohere_dir", str(cohere_dir))
    for key in ("nemotron_dir", "moss_dir"):
        d = tmp_path / "models" / key
        if with_vote:
            d.mkdir(parents=True)
            (d / "config.json").touch()
        monkeypatch.setitem(config.cfg, key, str(d))


def _qwen_transport(handler):
    return httpx.MockTransport(handler)


def _ok_qwen_handler(is_sleeping=False, model="qwen4-35b-a3b", levels=("low", "high", "xhigh"), chat_fn=None):
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": model}]})
        if request.url.path == "/props":
            return httpx.Response(200, json={
                "is_sleeping": is_sleeping,
                "chat_template_caps": {"reasoning_effort_levels": list(levels)},
            })
        if request.url.path == "/v1/chat/completions" and chat_fn is not None:
            return chat_fn(json.loads(request.content.decode("utf-8")))
        return httpx.Response(404)
    return handle


def _fake_session_factory(decode_map, score_fn=None, events=None):
    class FakeSession:
        def __init__(self, log, check_vram=True, load_timeout=300):
            if events is not None:
                events.append("session_open")
            self.closed = False

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.closed = True
            if events is not None:
                events.append("session_close")

        def stage_audio(self, name, audio):
            return f"staged_{name}.npy"

        def decode(self, audio_path, terms, log, clip=35, block=480, timeout=None):
            if events is not None:
                events.append(("decode", audio_path, clip, block, list(terms)))
            if callable(decode_map):
                return decode_map(audio_path, clip, block, list(terms))
            return decode_map[clip]

        def score(self, audio_path, clip, block, want, piece_blocks, log, batch=12, timeout=600):
            if events is not None:
                events.append(("score", clip, block, want, piece_blocks))
            if score_fn is not None:
                return score_fn(clip, want, piece_blocks)
            return {k: [-1.0 for _ in v] for k, v in want.items()}

    return FakeSession


# ---------- 1. Frozen benchmark parity (read-only) ----------

@pytest.mark.skipif(not FREEZE.is_file(), reason="needs data/asr-bench/freeze-12.json")
def test_freeze_12_hashes_untouched():
    frozen = json.loads(FREEZE.read_text(encoding="utf-8"))
    for fname, expected in frozen["code"].items():
        actual = hashlib.sha256((BENCH / fname).read_bytes()).hexdigest()
        assert actual == expected, f"frozen file changed: {fname}"


@pytest.mark.skipif(not FREEZE.is_file(), reason="needs data/asr-bench/")
@pytest.mark.parametrize("name,job_file,lang", [
    ("TA", "d1", "it"),
    ("TB", "d2", "it"),
    ("TC", "d3", "it"),
    ("TD", "d3", "it"),
    ("RI", "e", "en"),
    ("RJ", "e", "en"),
    ("RN", "a", "en"),
    ("RE", "c", "en"),
])
def test_frozen_ult12_exact_parity(name, job_file, lang):
    jobs_data = json.loads((BENCH / f"tmp/jobs-{job_file}.json").read_text(encoding="utf-8"))
    scores_data = json.loads((BENCH / f"tmp/scores-{job_file}.json").read_text(encoding="utf-8"))
    terms_app = json.loads((BENCH / "terms-app3.json").read_text(encoding="utf-8"))
    terms_names = json.loads((BENCH / "terms-names.json").read_text(encoding="utf-8"))
    expected = json.loads((BENCH / f"runs/{name}.ult12.json").read_text(encoding="utf-8"))["words"]

    def load_run(variant):
        return [list(w[:3]) for w in json.loads((BENCH / f"runs/{name}.{variant}.json").read_text(encoding="utf-8"))["words"]]

    views_words = {
        "view35": load_run("cohere2-app-s5-f0p25"),
        "view27": load_run("view27"),
        "view20": load_run("view20"),
    }
    extra_words = {
        v: load_run(v) for v in (ultimate.TURBO, ultimate.NAMED, ultimate.SWAP)
        if (BENCH / f"runs/{name}.{v}.json").is_file()
    }
    piece_times = {
        clip: [[t0, t1, 0] for t0, t1 in json.loads((BENCH / f"tmp/pieces-{name}-{clip}.json").read_text(encoding="utf-8"))]
        for clip, _, _ in ultimate.VIEWS
    }
    every_forms = {f for t in [*(terms_app.get(name) or []), *(terms_names.get(name) or [])] for f in ultimate.term_forms(t)}
    need_double = lang == "it"

    def run_variant(filtered: bool, omit_turbo: bool = False):
        ew = {k: v for k, v in extra_words.items() if not (omit_turbo and k == ultimate.TURBO)}
        rows, w_map, tag = ultimate.find_places(views_words, ew, piece_times, lang)
        rows, j_map = ultimate.build_variants(
            rows, w_map, tag,
            every_forms=every_forms if filtered else None,
            double_check=need_double,
        )
        # Re-index cached benchmark scores onto j_map.
        re_scores = {}
        for clip_str, pieces in j_map.items():
            re_scores[clip_str] = {
                k: [scores_data[name][clip_str][k][jobs_data[name][clip_str][k].index(txt)] for txt in texts]
                for k, texts in pieces.items()
            }
        ultimate.apply_scores(rows, re_scores)
        picks = ultimate.choose(
            rows, every_forms,
            margin=0 if need_double else None,
            tau=2, views=2,
            noadd="safe" if need_double else None,
        )
        raw_final = ultimate.build_words(views_words["view35"], picks)
        tidied = cohere.tidy([{"s": w[0], "e": w[1], "w": w[2]} for w in raw_final])
        return picks, [[w["s"], w["e"], w["w"]] for w in tidied]

    picks_full, out_full = run_variant(filtered=False)
    picks_filt, out_filt = run_variant(filtered=True)
    assert out_full == expected, f"unfiltered mismatch on {name}"
    assert out_filt == expected, f"filtered mismatch on {name}"
    assert [(p[0]["t"], p[1], p[2], round(p[3], 6)) for p in picks_filt] == [
        (p[0]["t"], p[1], p[2], round(p[3], 6)) for p in picks_full
    ]
    if lang == "en":
        if name == "RE":
            ew_nt = {k: v for k, v in extra_words.items() if k != ultimate.TURBO}
            rows_nt, w_map_nt, tag_nt = ultimate.find_places(views_words, ew_nt, piece_times, lang)
            rows_nt, _ = ultimate.build_variants(rows_nt, w_map_nt, tag_nt, every_forms=every_forms, double_check=False)
            assert len([r for r in rows_nt if r.get("s")]) == 3
            assert all(ultimate.TURBO not in srcs for r in rows_nt for srcs in r["src"].values())
        else:
            _, out_no_turbo = run_variant(filtered=True, omit_turbo=True)
            assert out_no_turbo == expected, f"EN without turbo mismatch on {name}"


@pytest.mark.skipif(not FREEZE.is_file(), reason="needs data/asr-bench/")
@pytest.mark.parametrize("setting", ["opus-medium", "qwen-low"])
def test_namecheck_filter_and_picks_exact_parity(setting):
    all_recs = "RA RB RC RD RE RF RG RH RI RJ RN TA TB TC TD".split()
    twin = {"RN": "RD", "RD": "RN"}
    groups = {n: json.loads((BENCH / f"refs/{n}.json").read_text(encoding="utf-8"))["group"] for n in all_recs}
    gl = json.loads((BENCH / "terms-app3.json").read_text(encoding="utf-8"))
    expected_filter = json.loads((BENCH / f"names-models/filter/{setting}.json").read_text(encoding="utf-8"))
    expected_picks = json.loads((BENCH / f"names-models/picks/{setting}.json").read_text(encoding="utf-8"))
    nm_jobs = json.loads((BENCH / "tmp/jobs-nm.json").read_text(encoding="utf-8"))
    nm_scores = json.loads((BENCH / "tmp/scores-nm.json").read_text(encoding="utf-8"))

    raw_first = {
        n: [list(w[:3]) for w in json.loads((BENCH / f"runs/{n}.cohere2-app-s5-f0p25.json").read_text(encoding="utf-8"))["words"]]
        for n in all_recs
    }
    wins = {
        n: [f.read_text(encoding="utf-8") for f in sorted((BENCH / "names-models" / setting).glob(f"{n}.??.txt"))]
        for n in all_recs
    }
    all_word_lists = list(raw_first.values())

    for n in ("TA", "TB", "TC", "TD", "RI", "RJ", "RN", "RE"):
        siblings = [
            (wins[m], raw_first[m]) for m in all_recs
            if m != n and groups[m] == groups[n] and twin.get(n) != m
        ]
        new_terms, best = ultimate.filter_terms(
            wins[n], raw_first[n], gl.get(n) or [],
            sibling_sources=siblings, all_word_lists=all_word_lists,
        )
        swapped, k_swapped = ultimate.apply_swaps(raw_first[n], best)
        exp_f = expected_filter[n]
        assert len(new_terms) == exp_f["new"], (setting, n)
        assert len(best) == exp_f["pairs"], (setting, n)
        assert k_swapped == exp_f["swapped"], (setting, n)
        assert [*(gl.get(n) or []), *new_terms] == exp_f["terms"], (setting, n)

        # Verify picks parity using cached nm_scores for named + swapped readings.
        lang = "en" if n in ("RE", "RI", "RJ", "RN") else "it"
        views_words = {
            "view35": raw_first[n],
            "view27": [list(w[:3]) for w in json.loads((BENCH / f"runs/{n}.view27.json").read_text(encoding="utf-8"))["words"]],
            "view20": [list(w[:3]) for w in json.loads((BENCH / f"runs/{n}.view20.json").read_text(encoding="utf-8"))["words"]],
        }
        named_path = BENCH / f"runs/{n}.nm-named-{setting}.json"
        turbo_path = BENCH / f"runs/{n}.{ultimate.TURBO}.json"
        extra_words = {ultimate.SWAP: swapped}
        if turbo_path.is_file():
            extra_words[ultimate.TURBO] = [list(w[:3]) for w in json.loads(turbo_path.read_text(encoding="utf-8"))["words"]]
        if named_path.is_file():
            extra_words[ultimate.NAMED] = [list(w[:3]) for w in json.loads(named_path.read_text(encoding="utf-8"))["words"]]
        piece_times = {
            clip: [[t0, t1, 0] for t0, t1 in json.loads((BENCH / f"tmp/pieces-{n}-{clip}.json").read_text(encoding="utf-8"))]
            for clip, _, _ in ultimate.VIEWS
        }
        every_forms = {f for t in exp_f["terms"] for f in ultimate.term_forms(t)}
        rows, w_map, tag = ultimate.find_places(views_words, extra_words, piece_times, lang)
        rows, j_map = ultimate.build_variants(rows, w_map, tag, every_forms=every_forms, double_check=False)
        re_scores = {
            c: {
                k: [nm_scores[n][c][k][nm_jobs[n][c][k].index(txt)] for txt in texts]
                for k, texts in pieces.items()
            }
            for c, pieces in j_map.items()
        }
        ultimate.apply_scores(rows, re_scores)
        picks = ultimate.choose(rows, every_forms, margin=None, tau=2, views=2, noadd=None)
        got = [(round(r["t"], 2), list(r["written"][t]), round(g, 2)) for r, t, _, g in picks]
        exp_p = [(round(p["t"], 2), p["words"], p["gain"]) for p in expected_picks[n]]
        assert got == exp_p, (setting, n, got, exp_p)


def test_filter_terms_no_cross_item_adjacency_collision():
    raw_words = _raw_words("we saw Windows and also Vista yesterday")
    new_terms, _ = ultimate.filter_terms(
        ["Windows Vista |\n", "Windows |\nVista |\n"],
        raw_words,
        [],
    )
    assert "Windows Vista" not in new_terms

    new_terms_sub, _ = ultimate.filter_terms(
        ["Windows Vista |\n", "Microsoft Windows Vista |\n"],
        raw_words,
        [],
    )
    assert "Windows Vista" in new_terms_sub


# ---------- 2. Qwen runner, preflight, sampling, cutoffs, VRAM wait ----------

def test_qwen_probe_and_sampling_rules(monkeypatch):
    # Offline
    monkeypatch.setattr(ultimate, "HTTP_TRANSPORT", _qwen_transport(
        lambda req: (_ for _ in ()).throw(httpx.ConnectError("refused"))
    ))
    with pytest.raises(RuntimeError, match="unreachable"):
        ultimate.probe_qwen()

    # HTTP 503 loading
    monkeypatch.setattr(ultimate, "HTTP_TRANSPORT", _qwen_transport(lambda req: httpx.Response(503)))
    with pytest.raises(RuntimeError, match="still loading"):
        ultimate.probe_qwen()

    # Wrong model served
    monkeypatch.setattr(ultimate, "HTTP_TRANSPORT", _qwen_transport(_ok_qwen_handler(model="other-model")))
    with pytest.raises(RuntimeError, match="refusing to fall back"):
        ultimate.probe_qwen()

    # Unsupported reasoning_effort
    monkeypatch.setattr(ultimate, "HTTP_TRANSPORT", _qwen_transport(_ok_qwen_handler(levels=("high",))))
    with pytest.raises(RuntimeError, match="reasoning_effort"):
        ultimate.probe_qwen()

    # Healthy + sleeping
    monkeypatch.setattr(ultimate, "HTTP_TRANSPORT", _qwen_transport(_ok_qwen_handler(is_sleeping=True)))
    assert ultimate.probe_qwen()["is_sleeping"] is True

    # Payload NEVER contains temperature; cutoff retries once then succeeds
    seen_payloads = []
    calls = [0]

    def chat_fn(body):
        seen_payloads.append(body)
        calls[0] += 1
        finish = "length" if calls[0] == 1 else "stop"
        return httpx.Response(200, json={
            "model": "qwen4-35b-a3b",
            "choices": [{"finish_reason": finish, "message": {"content": "Qwen4 | Gwen4\nQwen4 | Gwen4"}}],
        })

    monkeypatch.setattr(ultimate, "HTTP_TRANSPORT", _qwen_transport(_ok_qwen_handler(chat_fn=chat_fn)))
    out = ultimate.ask_qwen("prompt", 0, 1, sleep_fn=lambda s: None)
    assert out == "Qwen4 | Gwen4" and calls[0] == 2
    assert all("temperature" not in p for p in seen_payloads)
    assert seen_payloads[0]["chat_template_kwargs"] == {"enable_thinking": True, "reasoning_effort": "low"}
    assert seen_payloads[0]["max_tokens"] == 40000

    # Two cutoffs in a row -> clear error (never silently truncated)
    monkeypatch.setattr(ultimate, "HTTP_TRANSPORT", _qwen_transport(_ok_qwen_handler(
        chat_fn=lambda body: httpx.Response(200, json={
            "model": "qwen4-35b-a3b",
            "choices": [{"finish_reason": "length", "message": {"content": "partial"}}],
        })
    )))
    with pytest.raises(RuntimeError, match="cut off"):
        ultimate.ask_qwen("prompt", 0, 1, sleep_fn=lambda s: None)


def test_qwen_vram_wait_defers_without_counting_attempts_and_resumes_phase4(tmp_path, monkeypatch):
    _setup_models(tmp_path, monkeypatch, with_vote=True)
    rec = _make_rec(tmp_path, monkeypatch, model="ultimate-local", speaker_mode="vote")
    monkeypatch.setattr(speech, "load_audio", lambda _: np.zeros(16000 * 10, np.float32))
    monkeypatch.setattr(ultimate, "HTTP_TRANSPORT", _qwen_transport(_ok_qwen_handler(is_sleeping=False)))
    monkeypatch.setattr(speech, "transcribe", lambda *a, **k: (_words("Ciao a tutti questa è la riunione su Gwen"), "it"))
    monkeypatch.setattr(speech, "free_gpu", lambda: None)

    # First run: Phase 1 succeeds (VRAM free), Phase 3 Qwen wakes (is_sleeping=False), Phase 4 sees low VRAM -> VramWaitError
    free_vals = [7.0, 7.0, 1.8]
    monkeypatch.setattr(vote, "_free_gb", lambda: free_vals.pop(0) if free_vals else 1.8)
    monkeypatch.setattr(ultimate, "ask_qwen", lambda *a, **k: "Qwen | Gwen\nQwen | Gwen")

    # Ensure there is a candidate place so Phase 4 runs
    glossary.add_candidates("Topic", ["Qwen", "Qwen"], "other_id", "correction", "2026-12-01")
    job = jobs.submit("resume", rec["id"], {})
    claimed = jobs.next_job()
    # Provide a differing word in view27 so Phase 4 definitely has work
    monkeypatch.setattr(cohere, "Session", _fake_session_factory({
        35: {"words": _raw_words("Ciao a tutti questa è la riunione su Gwen"), "cut": [], "piece_times": [[0.0, 10.0, 0]]},
        27: {"words": _raw_words("Ciao a tutti questa è la riunione su Qwen"), "cut": [], "piece_times": [[0.0, 10.0, 0]]},
        20: {"words": _raw_words("Ciao a tutti questa è la riunione su Gwen"), "cut": [], "piece_times": [[0.0, 10.0, 0]]},
    }))
    monkeypatch.setattr(vault, "blueprints", lambda: [])
    monkeypatch.setattr(speech, "diarize", lambda *a: {"engine": "pyannote", "turns": [[0, 10, 0]], "overlap": [], "embeddings": {}})

    server._run_job(claimed)
    waiting = jobs.recent()[0]
    assert waiting["status"] == "queued" and waiting["attempts"] == 0
    assert "Waiting for Qwen4" in waiting["error"]
    assert vault.find(rec["id"])["error"]["attempts"] == 0
    cdir = ultimate._cache_dir(rec["id"], "ultimate-local")
    assert (cdir / "view35.json").is_file() and (cdir / "win_00.txt").is_file() and (cdir / "turbo.json").is_file()

    # After qwen_vram_wait_s elapses, raises clear RuntimeError instead of waiting forever
    meta_path = cdir / "meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta["vram_wait_started"] = time.time() - config.cfg["qwen_vram_wait_s"] - 10
    meta_path.write_text(json.dumps(meta), encoding="utf-8")
    with pytest.raises(RuntimeError, match="waited .* minutes for Qwen4"):
        ultimate._ensure_gpu_room("ultimate-local", meta_path, meta, 5.5, "Cohere 2")

    # Once VRAM frees, resume completes from checkpoints without re-calling Qwen
    monkeypatch.setattr(vote, "_free_gb", lambda: 7.0)
    monkeypatch.setattr(ultimate, "ask_qwen", lambda *a, **k: pytest.fail("Qwen should be loaded from checkpoint"))
    events = []
    monkeypatch.setattr(cohere, "Session", _fake_session_factory(
        lambda path, clip, block, terms: {"words": _raw_words("Ciao a tutti questa è la riunione su Qwen"), "cut": [], "piece_times": [[0.0, 10.0, 0]]},
        events=events,
    ))
    monkeypatch.setattr(speech, "transcribe", lambda *a, **k: pytest.fail("Whisper should be loaded from checkpoint"))
    words, lang, _, _ = ultimate.transcribe(vault.find(rec["id"]), np.zeros(16000 * 10, np.float32), "ultimate-local", lambda m: None)
    assert lang == "it" and words and not cdir.exists()
    assert any(isinstance(e, tuple) and e[0] == "score" for e in events)


# ---------- 3. Claude runner: missing CLI, auth pause, limit + checkpoints, wrong model, env ----------

def test_claude_runner_edge_cases(tmp_path, monkeypatch):
    # CLI missing
    monkeypatch.setattr(ultimate.shutil, "which", lambda name: None)
    with pytest.raises(llm.ProviderError, match="not installed") as e:
        ultimate.ask_claude("hi", 0, 1)
    assert e.value.kind == "other"

    monkeypatch.setattr(ultimate.shutil, "which", lambda name: "C:/fake/claude.exe")
    monkeypatch.setenv("CLAUDE_SECRET", "leak")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "leak")
    seen = {}

    def fake_run(cmd, input, stdout, stderr, text, encoding, errors, cwd, env, timeout, creationflags):
        seen.update(cmd=cmd, input=input, cwd=cwd, env=env)
        assert sorted(p.name for p in Path(cwd).iterdir()) == ["stderr.txt", "stdout.txt"]
        assert not any(k.upper().startswith(("CLAUDE", "ANTHROPIC")) for k in env)
        stdout.write(json.dumps({
            "is_error": False, "subtype": "success", "stop_reason": "end_turn",
            "modelUsage": {"claude-opus-5-6": {"outputTokens": 10}},
            "result": "OpenAI | Open AI\nOpenAI | Open AI",
        }).encode("utf-8"))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(ultimate.subprocess, "run", fake_run)
    assert ultimate.ask_claude("CHECK THIS", 0, 1) == "OpenAI | Open AI"
    assert seen["input"] == "CHECK THIS" and "--model" in seen["cmd"] and "claude-opus-5-6" in seen["cmd"]

    # Wrong serving model rejected (never falls back)
    def wrong_model(cmd, input, stdout, stderr, **kw):
        stdout.write(json.dumps({
            "is_error": False, "subtype": "success", "stop_reason": "end_turn",
            "modelUsage": {"claude-sonnet-5-6": {"outputTokens": 10}},
            "result": "OpenAI | Open AI",
        }).encode("utf-8"))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(ultimate.subprocess, "run", wrong_model)
    with pytest.raises(llm.ProviderError, match="refusing to fall back"):
        ultimate.ask_claude("x", 0, 1)

    # 529 / usage limit classifies as limit and stops remaining parallel workers while keeping checkpoints
    cdir = tmp_path / "cache"
    cdir.mkdir()
    calls = []

    def limited(prompt, idx, total, stop_event=None, sleep_fn=time.sleep):
        calls.append(idx)
        if idx == 0:
            return "Alpha | Alfa"
        stop_event.set()
        raise llm.ProviderError("claude", "limit", "claude limit (529 overloaded)")

    monkeypatch.setattr(ultimate, "ask_claude", limited)
    monkeypatch.setitem(config.cfg, "claude_namecheck_workers", 1)
    with pytest.raises(llm.ProviderError) as e:
        ultimate._run_namecheck_cloud(["w0", "w1", "w2"], [], cdir, lambda m: None)
    assert e.value.kind == "limit" and (cdir / "win_00.txt").read_text(encoding="utf-8") == "Alpha | Alfa"
    assert calls == [0, 1]  # w2 stopped immediately


def test_claude_auth_error_pauses_and_blocks_ultimate_cloud_jobs(tmp_path, monkeypatch):
    _setup_models(tmp_path, monkeypatch)
    rec = _make_rec(tmp_path, monkeypatch, model="ultimate-cloud")
    j1 = jobs.submit("retranscribe", rec["id"], {"model": "ultimate-cloud", "num_speakers": 0})
    j2 = jobs.submit("retranscribe", "of_" + "z" * 32, {"model": "ultimate-cloud", "num_speakers": 0})

    def auth_fail(*a, **k):
        raise llm.ProviderError("claude", "auth", "sign in to claude again")

    monkeypatch.setattr(pipeline, "retranscribe", auth_fail)
    server._run_job(jobs.next_job())
    all_jobs = {j["id"]: j for j in jobs.recent(-1)}
    assert all_jobs[j1["id"]]["status"] == "paused" and all_jobs[j1["id"]]["attempts"] == 0
    assert all_jobs[j2["id"]]["status"] == "paused" and all_jobs[j2["id"]]["attempts"] == 0

    # New ultimate-cloud job submitted while paused is immediately paused too
    j3 = jobs.submit("retranscribe", "of_" + "y" * 32, {"model": "ultimate-cloud", "num_speakers": 0})
    server._run_job(jobs.next_job())
    assert next(j for j in jobs.recent(-1) if j["id"] == j3["id"])["status"] == "paused"

    jobs.unpause_provider("claude")
    assert all(j["status"] == "queued" for j in jobs.recent(-1))


# ---------- 4. Pipeline optimizations, short-circuits, English, tidy once, preflight ----------

def test_english_skips_whisper_and_double_check_and_runs_one_session(tmp_path, monkeypatch):
    _setup_models(tmp_path, monkeypatch)
    rec = _make_rec(tmp_path, monkeypatch, model="ultimate-cloud")
    monkeypatch.setattr(ultimate.shutil, "which", lambda name: "C:/fake/claude.exe")
    monkeypatch.setattr(vote, "_free_gb", lambda: 7.0)
    monkeypatch.setattr(speech, "transcribe", lambda *a, **k: pytest.fail("Whisper must NOT run for English"))
    monkeypatch.setattr(ultimate, "ask_claude", lambda *a, **k: "")
    tidy_calls = []
    orig_tidy = cohere.tidy
    monkeypatch.setattr(cohere, "tidy", lambda ws: (tidy_calls.append(len(ws)), orig_tidy(ws))[1])
    events = []
    en_raw = _raw_words("so this is the one that we have to think about when they are here")
    monkeypatch.setattr(cohere, "Session", _fake_session_factory(
        {35: {"words": en_raw, "cut": [], "piece_times": [[0.0, 15.0, 0]]},
         27: {"words": en_raw, "cut": [], "piece_times": [[0.0, 15.0, 0]]},
         20: {"words": en_raw, "cut": [], "piece_times": [[0.0, 15.0, 0]]}},
        events=events,
    ))
    words, lang, _, _ = ultimate.transcribe(rec, np.zeros(16000 * 15, np.float32), "ultimate-cloud", lambda m: None)
    assert lang == "en" and words
    assert events.count("session_open") == 1  # ONE GPU load for English Cloud
    assert not any(isinstance(e, tuple) and e[0] == "score" for e in events)  # zero candidates -> zero scoring
    assert len(tidy_calls) == 2  # once for language check on view35, once at the very end


def test_empty_audio_short_circuits_and_import_preflight_checks_vote_models(tmp_path, monkeypatch):
    _setup_models(tmp_path, monkeypatch, with_vote=False)
    monkeypatch.setattr(ultimate, "HTTP_TRANSPORT", _qwen_transport(_ok_qwen_handler()))
    # import preflight fails upfront when vote models missing
    with pytest.raises(RuntimeError, match="three-model vote needs a model"):
        ultimate.preflight("ultimate-local", check_vote=True)
    # retranscribe preflight does NOT require vote models
    ultimate.preflight("ultimate-local", check_vote=False)

    rec = _make_rec(tmp_path, monkeypatch, model="ultimate-local")
    monkeypatch.setattr(vote, "_free_gb", lambda: 7.0)
    monkeypatch.setattr(cohere, "Session", _fake_session_factory(
        {35: {"words": [], "cut": [], "piece_times": []}},
    ))
    words, lang, _, _ = ultimate.transcribe(rec, np.zeros(16000, np.float32), "ultimate-local", lambda m: None)
    assert (words, lang) == ([], None)
    assert not ultimate._cache_dir(rec["id"], "ultimate-local").exists()


# ---------- 5. API, doctor, dashboard UI ----------

def test_api_modes_backward_compat_and_dashboard_ui(tmp_path, monkeypatch):
    monkeypatch.setattr(jobs, "DATA", tmp_path / "state")
    monkeypatch.setattr(server, "VAULT", tmp_path)
    monkeypatch.setattr(vault, "BASE", tmp_path / "vault")
    vault.seed()
    rec = vault.new_recording({"id": "of_" + "a" * 32, "title": "Mode UI", "date": "2026-12-26", "duration": "1m"})
    rec.update(stage="done", model="large-v3-turbo", speakers={"S1": {"name": ""}})
    vault.save(rec)
    new_id = "of_" + "b" * 32

    with TestClient(server.app) as client:
        st = client.get("/api/state").json()
        assert st["modes"] == ["fast", "ultimate-local", "ultimate-cloud"]
        assert st["default_mode"] == "fast"

        assert client.post("/api/import", json={"id": new_id, "mode": "bogus"}).status_code == 400
        j = client.post("/api/import", json={"id": new_id, "mode": "ultimate-local", "speakers": 2})
        assert j.status_code == 200
        assert j.json()["args"] == {"model": "ultimate-local", "num_speakers": 2, "group": "Inbox", "speaker_mode": "vote"}
        assert [s[0] for s in server._job_stages(j.json())][:4] == ["download", "transcribe", "namecheck", "score"]

        # Switching mode while waiting for retry replaces the queued retranscribe job
        r1 = client.post("/api/retranscribe", json={"id": rec["id"], "mode": "ultimate-cloud"}).json()
        assert r1["args"]["model"] == "ultimate-cloud"
        jobs.fail(r1["id"], "claude limit", 7200)
        r2 = client.post("/api/retranscribe", json={"id": rec["id"], "mode": "fast"}).json()
        assert r2["id"] == r1["id"] and r2["args"]["model"] == "cohere-2" and not r2["error"]

    html = (Path(server.__file__).parent / "dashboard.html").read_text(encoding="utf-8")
    assert '"ultimate-local":"ULTIMATE LOCAL"' in html
    assert '"ultimate-cloud":"ULTIMATE CLOUD"' in html
    assert 'modeSelect(S.default_mode || "fast")' in html
    assert "r.model || S.default_model" not in html


def test_doctor_qwen_check_is_optional_by_default(monkeypatch):
    monkeypatch.setattr("app.plaud.me", lambda: "ok")
    monkeypatch.setattr(ultimate, "HTTP_TRANSPORT", _qwen_transport(_ok_qwen_handler(is_sleeping=True)))
    assert doctor.check()["checks"]["Qwen4 (ULTIMATE LOCAL)"] == "ok (sleeping)"
    monkeypatch.setattr(ultimate, "HTTP_TRANSPORT", _qwen_transport(
        lambda req: (_ for _ in ()).throw(httpx.ConnectError("down"))
    ))
    rep = doctor.check()
    assert rep["checks"]["Qwen4 (ULTIMATE LOCAL)"].startswith("optional: ")
    assert "Qwen4" not in rep["summary"]


@pytest.mark.skipif(not WORKER.is_file(), reason="needs .venv-pyannote")
def test_cohere_worker_piece_times_and_block_skipping():
    code = r'''
import sys; sys.path.insert(0, "app")
import numpy as np, torch
import cohere_worker as w

class FakeTok:
    def encode(self, text, add_special_tokens=False): return [1, 2]
    def decode(self, *a, **k): return "ok"

class FakeFE:
    max_audio_clip_s = 35

class FakeProc:
    feature_extractor = FakeFE()
    tokenizer = FakeTok()
    def __init__(self): self.calls = 0
    def apply_transcription_request(self, au, lang, transcript_mode="verbatim"):
        self.calls += 1
        return {
            "input_features": torch.zeros((2, 4, 8)),
            "attention_mask": torch.tensor([[1]*100, [1]*100]),
            "decoder_input_ids": torch.tensor([[10, 11], [10, 11]]),
        }

class FakeEncOut:
    def __init__(self):
        self.last_hidden_state = torch.zeros((1, 4, 8))
        self.attention_mask = None

class FakeNet:
    device = "cpu"
    dtype = torch.float32
    config = type("C", (), {"eos_token_id": 99})()
    def __init__(self):
        self.model = type("M", (), {"encoder": staticmethod(lambda f, attention_mask=None: FakeEncOut())})()
    def __call__(self, attention_mask, encoder_outputs, decoder_input_ids, use_cache=False):
        b, t = decoder_input_ids.shape
        return type("O", (), {"logits": torch.zeros((b, t, 120))})()

audio = np.zeros(16000 * 1200, dtype=np.float32)  # 3 blocks at size=480, slack=60, last=600
proc = FakeProc()
net = FakeNet()
res = w.score(net, proc, audio, clip=35, block_size=480, want={"4": ["a", "b"]}, piece_blocks=[0, 0, 1, 1, 2, 2])
assert proc.calls == 1, proc.calls
assert list(res.keys()) == ["4"] and len(res["4"]) == 2
assert all(abs(x - (-3 * np.log(120))) < 1e-3 for x in res["4"]), res["4"]
assert w.transcribe(net, proc, np.zeros(100, dtype=np.float32), []) == {"words": [], "cut": [], "piece_times": []}
print("worker ok")
'''
    done = subprocess.run([str(WORKER), "-c", code], cwd=config.ROOT, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr[-2000:]
    assert done.stdout.strip().splitlines()[-1] == "worker ok", done.stdout + "\n" + done.stderr[-2000:]


# ---------- 6. Review-fix regressions ----------

def test_text_keyed_scores_and_named35_invalidation(tmp_path, monkeypatch):
    cdir = tmp_path / "cache"
    cdir.mkdir()
    # Legacy positional list format is ignored safely
    (cdir / "scores_35.json").write_text(json.dumps({"0": [-1.5, -2.5]}), encoding="utf-8")
    assert ultimate._load_cached_scores(cdir) == {}

    # Text-keyed dict caches only matching texts and reports missing ones
    (cdir / "scores_35.json").write_text(json.dumps({"0": {"reading A": -0.5, "reading B": -1.2}}), encoding="utf-8")
    cache = ultimate._load_cached_scores(cdir)
    jobs_map = {"35": {"0": ["reading B", "reading A", "reading C"]}, "27": {}, "20": {}}
    assert ultimate._missing_score_want(jobs_map, cache) == {"35": {"0": ["reading C"]}}
    assert ultimate._project_scores(jobs_map, cache) == {}  # incomplete piece not projected

    jobs_complete = {"35": {"0": ["reading B", "reading A"]}, "27": {}, "20": {}}
    assert ultimate._missing_score_want(jobs_complete, cache) == {}
    assert ultimate._project_scores(jobs_complete, cache) == {"35": {"0": [-1.2, -0.5]}}

    # named35 validation requires matching terms list
    assert ultimate._valid_named35({"words": [], "terms": ["A"]}, ["A", "B"]) is None
    assert ultimate._valid_named35({"words": [], "terms": ["A", "B"]}, ["A", "B"]) == {"words": [], "terms": ["A", "B"]}


def test_load_siblings_inbox_isolation_and_corrupt_files(tmp_path, monkeypatch):
    monkeypatch.setattr(vault, "BASE", tmp_path / "vault")
    monkeypatch.setattr(ultimate, "DATA", tmp_path / "data")
    vault.seed()
    r_inbox = vault.new_recording({"id": "of_" + "1" * 32, "title": "In1", "date": "2026-12-26", "duration": "1m"}, "Inbox")
    r_inbox["words"] = _words("Alpha Beta")
    vault.save(r_inbox)
    ultimate.save_namecheck(r_inbox["id"], ["Alpha | Alfa\n"])

    r_topic = vault.new_recording({"id": "of_" + "2" * 32, "title": "Top1", "date": "2026-12-26", "duration": "1m"}, "Physics")
    r_topic["words"] = _words("Gamma Delta")
    vault.save(r_topic)
    ultimate.save_namecheck(r_topic["id"], ["Gamma | Gama\n"])

    # Corrupt recording.json and non-dict namecheck json must not crash
    bad_dir = vault.BASE / "Physics" / "2026-12-26 Bad"
    bad_dir.mkdir(parents=True)
    (bad_dir / "recording.json").write_text("{truncated", encoding="utf-8")
    r_bad_nc = vault.new_recording({"id": "of_" + "3" * 32, "title": "BadNC", "date": "2026-12-26", "duration": "1m"}, "Physics")
    r_bad_nc["words"] = _words("Epsilon")
    vault.save(r_bad_nc)
    p = ultimate._namecheck_path(r_bad_nc["id"])
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("[]", encoding="utf-8")

    sibs_inbox, other_inbox = ultimate.load_siblings("of_" + "4" * 32, "Inbox")
    assert sibs_inbox == []
    assert len(other_inbox) == 3

    sibs_phys, _ = ultimate.load_siblings("of_" + "5" * 32, "Physics")
    assert len(sibs_phys) == 2
    assert sorted(s[0] for s in sibs_phys) == [[], ["Gamma | Gama\n"]]


def test_claude_empty_ok_error_precedence_and_qwen_protocol_retry(tmp_path, monkeypatch):
    # Empty result on legitimate end_turn success returns ""
    monkeypatch.setattr(ultimate.shutil, "which", lambda name: "C:/fake/claude.exe")

    def empty_ok(cmd, input, stdout, stderr, **kw):
        stdout.write(json.dumps({
            "is_error": False, "subtype": "success", "stop_reason": "end_turn",
            "modelUsage": {"claude-opus-5-6": {"outputTokens": 2}},
            "result": "",
        }).encode("utf-8"))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(ultimate.subprocess, "run", empty_ok)
    assert ultimate.ask_claude("no names here", 0, 1) == ""

    # Error precedence: auth > limit > other even if "other" finishes first
    cdir = tmp_path / "cache"
    cdir.mkdir()

    def mixed(prompt, idx, total, stop_event=None, sleep_fn=time.sleep):
        if idx == 0:
            time.sleep(0.01)
            raise llm.ProviderError("claude", "other", "transient parse issue")
        time.sleep(0.05)
        raise llm.ProviderError("claude", "auth", "sign in to claude again")

    monkeypatch.setattr(ultimate, "ask_claude", mixed)
    monkeypatch.setitem(config.cfg, "claude_namecheck_workers", 2)
    with pytest.raises(llm.ProviderError) as e:
        ultimate._run_namecheck_cloud(["w0", "w1"], [], cdir, lambda m: None)
    assert e.value.kind == "auth"

    # probe_qwen rejects empty reasoning_effort_levels=[]
    monkeypatch.setattr(ultimate, "HTTP_TRANSPORT", _qwen_transport(_ok_qwen_handler(levels=())))
    with pytest.raises(RuntimeError, match="reasoning_effort"):
        ultimate.probe_qwen()

    # ask_qwen retries RemoteProtocolError and succeeds
    attempts = [0]

    def flaky(body):
        attempts[0] += 1
        if attempts[0] == 1:
            raise httpx.RemoteProtocolError("dropped")
        return httpx.Response(200, json={
            "model": "qwen4-35b-a3b",
            "choices": [{"finish_reason": "stop", "message": {"content": "Qwen4 | Gwen4"}}],
        })

    monkeypatch.setattr(ultimate, "HTTP_TRANSPORT", _qwen_transport(_ok_qwen_handler(chat_fn=flaky)))
    assert ultimate.ask_qwen("p", 0, 1, sleep_fn=lambda s: None) == "Qwen4 | Gwen4"
    assert attempts[0] == 2


def test_preflight_skips_llm_when_all_windows_cached_and_paused_retranscribe_replaceable(tmp_path, monkeypatch):
    _setup_models(tmp_path, monkeypatch, with_vote=False)
    monkeypatch.setattr(ultimate, "DATA", tmp_path / "data")
    monkeypatch.setattr(jobs, "DATA", tmp_path / "data")
    monkeypatch.setattr(ultimate, "HTTP_TRANSPORT", _qwen_transport(
        lambda req: (_ for _ in ()).throw(httpx.ConnectError("stopped"))
    ))
    cdir = tmp_path / "cache"
    cdir.mkdir()
    (cdir / "view35.json").write_text(json.dumps({"words": _raw_words("Ciao mondo"), "cut": [], "piece_times": []}), encoding="utf-8")
    assert ultimate._namecheck_all_cached(cdir) is False
    (cdir / "win_00.txt").write_text("", encoding="utf-8")
    assert ultimate._namecheck_all_cached(cdir) is True
    # Qwen is unreachable, yet skip_llm=True lets Phase 4 resume
    ultimate.preflight("ultimate-local", check_vote=False, skip_llm=True)

    # Paused retranscribe job can be replaced by switching mode
    j1 = jobs.submit("retranscribe", "of_" + "c" * 32, {"model": "ultimate-cloud", "num_speakers": 0})
    jobs.pause_provider("claude", "sign in to claude again", [j1["id"]])
    assert jobs.recent()[0]["status"] == "paused"
    j2 = jobs.submit("retranscribe", "of_" + "c" * 32, {"model": "cohere-2", "num_speakers": 0})
    assert j2["id"] == j1["id"] and j2["status"] == "queued" and j2["args"]["model"] == "cohere-2"


def test_build_variants_preserves_double_check_blocker():
    # A shorter/non-turbo reading with higher gain must stay scored to block a valid TURBO reading on the same row.
    v35 = _raw_words("uno due tre")
    v27 = _raw_words("uno dueee tre")  # non-turbo candidate
    v20 = _raw_words("uno due tre")
    turbo = _raw_words("uno duee tre")  # turbo candidate
    pt = {35: [[0.0, 5.0, 0]], 27: [[0.0, 5.0, 0]], 20: [[0.0, 5.0, 0]]}
    rows, w_map, tag = ultimate.find_places({"view35": v35, "view27": v27, "view20": v20}, {ultimate.TURBO: turbo}, pt, "it")
    rows, j_map = ultimate.build_variants(rows, w_map, tag, every_forms=frozenset(), double_check=True)
    # Row should keep base + dueee (blocker) + duee (turbo)
    assert len(rows) == 1
    assert set(rows[0]["s"][35][1].keys()) == {("due",), ("dueee",), ("duee",)}
    assert j_map["35"]["0"]


def test_cloud_bg_overlap_does_not_corrupt_stages_and_pauses_resume(tmp_path, monkeypatch):
    _setup_models(tmp_path, monkeypatch, with_vote=False)
    rec = _make_rec(tmp_path, monkeypatch, model="ultimate-cloud")
    monkeypatch.setattr(ultimate.shutil, "which", lambda name: "C:/fake/claude.exe")
    monkeypatch.setattr(vote, "_free_gb", lambda: 7.0)
    stages_seen = []

    def log(msg):
        stages_seen.append(msg)

    log.progress = lambda f: None
    en_raw = _raw_words("so this is the one that we have to think about when they are here")
    monkeypatch.setattr(cohere, "Session", _fake_session_factory({
        35: {"words": en_raw, "cut": [], "piece_times": [[0.0, 15.0, 0]]},
        27: {"words": en_raw, "cut": [], "piece_times": [[0.0, 15.0, 0]]},
        20: {"words": en_raw, "cut": [], "piece_times": [[0.0, 15.0, 0]]},
    }))
    monkeypatch.setattr(ultimate, "ask_claude", lambda *a, **k: "")
    ultimate.transcribe(rec, np.zeros(16000 * 15, np.float32), "ultimate-cloud", log)
    # Background NAME CHECK must NOT emit "running NAME CHECK" before 27s and 20s cuts finish.
    idx_20 = next(i for i, m in enumerate(stages_seen) if "20s cut" in m)
    assert not any("name check" in m.lower() for m in stages_seen[:idx_20])

    # Auth pause via server._dispatch_job also pauses queued resume jobs for ultimate-cloud
    rec2 = vault.new_recording({"id": "of_" + "d" * 32, "title": "ResumeCloud", "date": "2026-12-26", "duration": "1m"})
    rec2.update(stage="downloaded", model="ultimate-cloud")
    vault.save(rec2)
    j_res = jobs.submit("resume", rec2["id"], {})
    j_run = jobs.submit("retranscribe", rec["id"], {"model": "ultimate-cloud", "num_speakers": 0})
    monkeypatch.setattr(pipeline, "retranscribe", lambda *a, **k: (_ for _ in ()).throw(
        llm.ProviderError("claude", "auth", "sign in to claude again")
    ))
    claimed = next(j for j in jobs.recent(-1) if j["id"] == j_run["id"])
    server._run_job(claimed)
    by_id = {j["id"]: j for j in jobs.recent(-1)}
    assert by_id[j_run["id"]]["status"] == "paused"
    assert by_id[j_res["id"]]["status"] == "paused"


def test_cohere_session_lifecycle_with_fake_worker(tmp_path, monkeypatch):
    cohere_dir = tmp_path / "models" / "cohere"
    cohere_dir.mkdir(parents=True)
    (cohere_dir / "model.safetensors").touch()
    monkeypatch.setitem(config.cfg, "cohere_dir", str(cohere_dir))

    # Build a tiny fake cohere_worker.py by pointing Session to a wrapper dir
    fake_worker = tmp_path / "app" / "cohere_worker.py"
    fake_worker.parent.mkdir(parents=True)
    fake_worker.write_text(r'''
import json, sys, time
from pathlib import Path
print("say fake loading", flush=True)
print(json.dumps({"ready": True}), flush=True)
for raw in sys.stdin:
    cmd = json.loads(raw)
    if cmd["cmd"] == "quit":
        sys.exit(0)
    if cmd["cmd"] == "decode":
        print("progress 0.5", flush=True)
        Path(cmd["out"]).write_text(json.dumps({"words": [[0.0, 0.5, " Hi"]], "cut": [], "piece_times": [[0.0, 1.0, 0]]}), encoding="utf-8")
        print(json.dumps({"ok": True, "out": cmd["out"], "peak_gb": 1.0}), flush=True)
    elif cmd["cmd"] == "score":
        time.sleep(5)
''', encoding="utf-8")
    monkeypatch.setattr(cohere, "ROOT", tmp_path)
    # Reuse real python executable
    py_target = tmp_path / ".venv-pyannote" / "Scripts"
    py_target.mkdir(parents=True)
    real_py = Path(sys.executable)
    # Point subprocess.Popen command's python to sys.executable
    orig_popen = subprocess.Popen
    monkeypatch.setattr(cohere.subprocess, "Popen", lambda cmd, **kw: orig_popen([str(real_py), *cmd[1:]], **kw))

    msgs, progs = [], []
    log = lambda m: msgs.append(m)
    log.progress = lambda f: progs.append(f)
    with cohere.Session(log, check_vram=False, load_timeout=10) as sess:
        ap = sess.stage_audio("full", np.zeros(16000, np.float32))
        dec = sess.decode(ap, [], log, timeout=5)
        assert dec["words"] == [[0.0, 0.5, " Hi"]]
        assert "fake loading" in msgs and progs == [0.5]
        with pytest.raises(RuntimeError, match="no result after"):
            sess.score(ap, 35, 480, {"0": ["a"]}, [0], log, timeout=1)
