"""Read-only setup checks: python -m app.doctor [--config FILE]."""
import argparse
import datetime as dt
import os
import shutil


def check() -> dict:
    from app import plaud
    from app.config import ROOT, VAULT, cfg
    checks = {}
    try:
        plaud.me()
        checks["plaud"] = "ok"
    except Exception as e:
        checks["plaud"] = " ".join(str(e).split())
    try:
        import ctranslate2
        checks["GPU"] = "ok" if ctranslate2.get_cuda_device_count() > 0 else "install/update the NVIDIA driver; no CUDA GPU found"
    except Exception as e:
        checks["GPU"] = f"repair the CUDA installation: {e}"
    checks["ffmpeg"] = "not needed"
    parakeet = ROOT / cfg["parakeet_dir"]
    missing = [name for name in ("config.json", "encoder-model.onnx", "decoder_joint-model.onnx", "vocab.txt")
               if not (parakeet / name).is_file()]
    checks["parakeet_dir"] = "ok" if not missing else f"fetch models into {parakeet}; missing {', '.join(missing)}"
    for key in ("diar_segmentation", "diar_embedding"):
        path = ROOT / cfg[key]
        checks[key] = "ok" if path.is_file() else f"fetch model: {path}"
    checks["pyannote"] = "ok" if (ROOT / ".venv-pyannote/Scripts/python.exe").is_file() else "create .venv-pyannote (documentation/SETUP.md)"
    missing = [cfg[key] for key in ("nemotron_dir", "moss_dir") if not (ROOT / cfg[key] / "config.json").is_file()]
    if not (ROOT / ".venv-pyannote/Lib/site-packages/transformers").is_dir():
        missing.append("transformers in .venv-pyannote")
    vote_needed = cfg["speaker_mode"] == "vote" or cfg.get("default_mode") in ("ultimate-local", "ultimate-cloud")
    checks["three-model vote"] = "ok" if not missing else (
        ("" if vote_needed else "optional: ") + f"see documentation/SETUP.md; missing {', '.join(missing)}")
    folder = ROOT / cfg["cohere_dir"]
    missing = [name for name in ("model.safetensors", "config.json", "tokenizer.json", "alignment_tokenizer/tokenizer.json")
               if not (folder / name).is_file()]
    if not (ROOT / ".venv-pyannote/Lib/site-packages/transformers").is_dir():
        missing.append("transformers in .venv-pyannote")
    cohere_needed = (cfg["transcript_model"] in ("cohere-2", "ultimate-local", "ultimate-cloud")
                     or cfg.get("default_mode") in ("ultimate-local", "ultimate-cloud"))
    checks["Cohere 2"] = "ok" if not missing else (
        ("" if cohere_needed else "optional: ")
        + f"see documentation/SETUP.md; missing in {folder}: {', '.join(missing)}")
    from app import ultimate
    try:
        info = ultimate.probe_qwen(timeout=1.5)
        checks["Qwen4 (ULTIMATE LOCAL)"] = "ok (sleeping)" if info["is_sleeping"] else "ok"
    except Exception as e:
        qwen_needed = cfg.get("default_mode") == "ultimate-local" or cfg["transcript_model"] == "ultimate-local"
        prefix = "" if qwen_needed else "optional: "
        checks["Qwen4 (ULTIMATE LOCAL)"] = prefix + " ".join(str(e).split())
    checks["vault"] = "ok" if VAULT.is_dir() else f"create the vault folder or fix config.json: {VAULT}"
    providers = [name for name, p in cfg["providers"].items() if p["type"] == "cli" and shutil.which(p["cmd"][0])]
    checks["providers"] = "ok: " + ", ".join(providers) if providers else "install a provider CLI (documentation/SETUP.md)"
    failed = [name for name, result in checks.items() if not result.startswith(("ok", "optional")) and result != "not needed"]
    return {"checks": checks, "summary": "Setup ok" if not failed else "Setup needs attention: " + ", ".join(failed),
            "at": dt.datetime.now().isoformat(timespec="seconds")}


def check_providers(log=lambda m: None, provider: str | None = None) -> dict[str, dict]:
    from app import llm
    from app.config import cfg
    names = [provider] if provider is not None else list(cfg["providers"])
    results = {}
    for name in names:
        if name not in cfg["providers"]:
            continue
        if llm.is_installed(name):
            log(f"checking {name}")
        results[name] = llm.check(name)
    return results


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config")
    parser.add_argument("--fetch-models", action="store_true", help="print download commands; do not run them")
    parser.add_argument("--providers", action="store_true", help="check every configured AI provider")
    args = parser.parse_args()
    if args.config:
        os.environ["PLAUD_CONFIG"] = args.config
    if args.providers:
        for name, res in check_providers().items():
            if res["ok"]:
                print(f"{name}: ok ({res['message']}) [{res['at']}]")
            elif res["message"] == "not installed":
                print(f"{name}: not installed")
            else:
                print(f"{name}: failed ({res['message']})")
        return
    if args.fetch_models:
        print(r'''.venv\Scripts\python -c "import onnx_asr; onnx_asr.load_model('nemo-parakeet-tdt-0.6b-v3', 'models/parakeet-v3', providers=['CPUExecutionProvider'])"
New-Item -ItemType Directory -Force models | Out-Null
Invoke-WebRequest 'https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-segmentation-models/sherpa-onnx-pyannote-segmentation-3-0.tar.bz2' -OutFile models/segmentation.tar.bz2
tar -xf models/segmentation.tar.bz2 -C models
Invoke-WebRequest 'https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/3dspeaker_speech_eres2netv2_sv_zh-cn_16k-common.onnx' -OutFile models/3dspeaker_speech_eres2netv2_sv_zh-cn_16k-common.onnx
# the transcript model "cohere-2" (4.1 GB)
.venv\Scripts\hf download CohereLabs/cohere-transcribe-2.0 --revision e7a14c47621a0b2f905fe22e42f601ac0e218201 --local-dir models/cohere-transcribe-2
# only for the speaker mode "vote" (2.2 GB); MOSS brings its own Python code, so keep the pinned revision
.venv\Scripts\hf download nvidia/Nemotron-3-Diarization --revision 52a432672732425e4c19765b9fec9b5810e6f4ba --local-dir models/nemotron-3-diarization
.venv\Scripts\hf download OpenMOSS-Team/MOSS-Transcribe-Diarize --revision 10304d926740cf5a5cee05a268086e3265197910 --local-dir models/moss-transcribe-diarize''')
        return
    for name, result in check()["checks"].items():
        print(f"{name}: {result}")


if __name__ == "__main__":
    main()
