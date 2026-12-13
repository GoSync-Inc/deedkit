import json
import tomllib
from pathlib import Path

import pytest
from deedkit_inference import models
from deedkit_inference.config import Config
from deedkit_inference.engines import EngineEnv, build_engine
from support import Env


def cpu_config(tmp_path):
    cfg = Env(tmp_path).config_dict()
    cfg.pop("aliases")
    return Config.model_validate({**cfg, "cpu_audio_socket": str(tmp_path / "audio.sock")})


# spec: ANYM-1010
def test_cpu_socket_only_serves_bounded_speech_and_preserves_mini(tmp_path):
    cfg = cpu_config(tmp_path)
    assert set(cfg.aliases) == {"audio-default"}
    spec = cfg.aliases["audio-default"]
    assert all(p.slot == "cpu" for p in spec.phases)
    assert sum(p.resident_gb for p in spec.phases) <= cfg.resident_cap_gb
    engine = build_engine(spec, EngineEnv("audio-default", spec, tmp_path, models.cpu_models(), tmp_path, False))
    assert engine.runtime_module("whisper").endswith(".cpu_whisper")
    assert engine.runtime_module("gigaam").endswith(".onnx_asr")
    assert engine.runtime_options("gigaam")["threads"] == 4
    assert [p.name for p in engine.plan(spec, type("Input", (), {"params": {"language": "ru"}})(), {})] == ["gigaam"]
    assert [p.name for p in engine.plan(spec, type("Input", (), {"params": {}})(), {"language": "en"})] == ["whisper"]
    with pytest.raises(ValueError):
        Env(tmp_path).config(cpu_audio_socket=str(tmp_path / "x"))
    assert "vision-default" in Config.model_validate({**cfg.model_dump(), "cpu_audio_socket": None, "aliases": {}}).aliases


# spec: ANYM-1010
def test_cpu_pins_are_offline_and_the_binary_exception_is_specific(tmp_path):
    pins = models.cpu_models()
    assert pins["phases"]["audio-default/gigaam"] == models.load_models()["phases"]["audio-default/gigaam"]
    assert all(name.startswith("audio-default/") for name in pins["phases"])
    entry = pins["phases"]["audio-default/langid"]["model"]
    assert entry["files"]["model.bin"]["size"] > 1000000
    with pytest.raises(models.ModelError, match="artifact_not_allowed"):
        models.parse_models(json.dumps(pins))
    entry["files"]["model.bin"]["sha256"] = "0" * 64
    with pytest.raises(models.ModelError):
        models.parse_models(json.dumps(pins), cpu=True)
    assert not (tmp_path / "model.bin").exists()


# spec: ANYM-1010
def test_cpu_dependencies_are_locked_to_linux_wheels():
    root = Path(__file__).parents[1] / "cpu"
    lock = tomllib.loads((root / "uv.lock").read_text())
    packages = {p["name"]: p for p in lock["package"] if "registry" in p["source"]}
    assert set(tomllib.loads((root / "pyproject.toml").read_text())["tool"]["uv"]["no-build-package"]) == set(packages)
    for name, version in models.cpu_models()["packages"].items():
        assert packages[name]["version"] == version
    assert not any(name.startswith(("mlx", "torch", "nvidia")) for name in packages)
    assert all(any(w["hash"].startswith("sha256:") for w in p["wheels"]) for p in packages.values())


# spec: ANYM-1010
def test_linux_pressure_probe_requires_a_valid_quiet_host(tmp_path):
    from deedkit_inference.probe import LinuxAudioProbe

    path = tmp_path / "memory"
    probe = LinuxAudioProbe(path)
    assert probe.read_busy().problem == "invalid"
    for avg, problem in [("0.99", None), ("1.00", "pressure"), ("nan", "invalid")]:
        path.write_text(f"some avg10={avg} avg60=0.00 avg300=0.00 total=234\n")
        assert probe.read_busy().problem == problem


# spec: ANYM-1010
def test_cpu_ct2_rejects_corrupt_and_unexpected_local_files(tmp_path):
    entry = models.cpu_models()["phases"]["audio-default/langid"]["model"]
    for name in entry["files"]:
        (tmp_path / name).write_bytes(b"corrupt")
    with pytest.raises(models.ModelError, match="model_file_mismatch"):
        models.verify_artifact(tmp_path, entry)
    (tmp_path / "foreign.bin").touch()
    with pytest.raises(models.ModelError, match="model_files_differ"):
        models.verify_artifact(tmp_path, entry)
