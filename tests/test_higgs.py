"""Tests the Higgs integration without the model: the vendored runtime is replaced by a fake."""
import runpy
import sys
from pathlib import Path

import huggingface_hub
import numpy as np
import pytest
import soundfile as sf
import torch

import app.tts.higgs
from app.tts import synthesizer
from app.tts.config import SynthesisConfig
from app.tts.exports import ExportQueue
from app.tts.synthesizer import HiggsSynthesizer, create_synthesizer, higgs_model_dir
from conftest import wav_bytes

ROOT = Path(__file__).resolve().parent.parent


class FakeRuntime:
    SAMPLE_RATE = 24000

    def __init__(self):
        self.prompts, self.encoded, self.target = [], 0, torch.nn.Linear(2, 2, bias=False)
        runtime = self

        class Model(torch.nn.Module):
            def __init__(self, *_):
                super().__init__()
                self.layer = runtime.target

            def retie_weights(self):
                pass

            def generate_codes(self, ids, codes, **_):
                return torch.zeros(4, 8)

        class Codec:
            @classmethod
            def from_pretrained(cls, *_, **__):
                return cls()

            def encode_reference(self, wav, sr):
                runtime.encoded += 1
                return torch.zeros(3, 8)

            def decode(self, codes):
                return torch.full((2400,), 2.0)

        class Tokenizer:
            def build_prompt(self, text, **kw):
                runtime.prompts.append((text, kw))
                return [1]

        self.HiggsNativeTTS, self.HiggsAudioCodec = Model, Codec
        self.load_tokenizer = lambda _: Tokenizer()

    def read_config(self, _):
        return {}

    def iter_safetensor_items(self, _):
        yield "weight", torch.ones(2, 2)
        yield "ignored", torch.ones(1)

    def map_higgs_weight_name(self, name):
        return "layer.weight" if name == "weight" else None

    def load_audio_path(self, _):
        return torch.zeros(100), 8000

    def trim_silence_edges(self, audio, _):
        return audio

    def apply_delay_pattern(self, codes):
        return codes

    def reverse_delay_pattern(self, codes):
        return codes

    def manual_seed_all(self, seed):
        torch.manual_seed(seed)


@pytest.fixture
def runtime(monkeypatch, tmp_path):
    fake = FakeRuntime()
    monkeypatch.setitem(sys.modules, "app.tts.higgs.runtime", fake)
    monkeypatch.setattr(app.tts.higgs, "runtime", fake, raising=False)
    monkeypatch.setenv("HIGGS_MODEL", str(tmp_path))
    monkeypatch.setattr(torch.xpu, "is_available", lambda: False)
    return fake


def test_model_dir_order(monkeypatch, tmp_path):
    monkeypatch.setenv("HIGGS_MODEL", "x/y")
    assert higgs_model_dir() == Path("x/y")
    monkeypatch.delenv("HIGGS_MODEL")
    monkeypatch.setattr(synthesizer, "HIGGS_LOCAL_DIR", tmp_path / "ssd")
    monkeypatch.setattr(synthesizer, "HIGGS_SHARED_DIR", tmp_path)
    monkeypatch.setattr(huggingface_hub, "snapshot_download", lambda repo: f"hub/{repo}")
    assert higgs_model_dir() == Path("hub") / synthesizer.HIGGS_REPO
    (tmp_path / "model.safetensors").write_bytes(b"")
    assert higgs_model_dir() == tmp_path


def test_load_and_generate(runtime, tmp_path):
    synth = HiggsSynthesizer()
    synth.load()
    assert synth.sample_rate == 24000
    assert torch.all(runtime.target.weight == 1)

    wav = synth.generate("oi", {"seed": 7}, None)
    assert wav.dtype == np.float32 and wav.max() == 1.0  # clipped
    assert runtime.prompts[-1] == ("oi", {"num_ref_tokens": 0, "reference_text": None})

    voice = tmp_path / "voice.wav"
    voice.write_bytes(b"x")
    synth.generate("a", {"seed": 7}, voice)
    voice.with_suffix(".txt").write_text(" transcript \n", encoding="utf-8")
    synth.generate("b", {"seed": 7}, voice)
    assert runtime.encoded == 1  # the reference is encoded once
    assert runtime.prompts[-1] == ("b", {"num_ref_tokens": 3, "reference_text": "transcript"})


def test_load_on_a_chosen_device(runtime):
    synth = HiggsSynthesizer("cpu")
    synth.load()
    assert synth.sample_rate == 24000


def test_create_synthesizer():
    assert create_synthesizer("higgs").name == "Higgs Audio v3"
    assert create_synthesizer("voxcpm").name == "VoxCPM2"
    with pytest.raises(ValueError):
        create_synthesizer("other")


def test_tts_cli_defaults_to_higgs(runtime, monkeypatch, tmp_path):
    out = tmp_path / "out.wav"
    monkeypatch.setattr(sys, "argv", ["tts.py", "Texto", "-o", str(out)])
    runpy.run_path(str(ROOT / "tts.py"), run_name="__main__")
    assert sf.info(out).samplerate == 24000
    monkeypatch.setattr(sys, "argv", ["tts.py", "Texto", "--prompt-text", "x"])
    with pytest.raises(SystemExit):
        runpy.run_path(str(ROOT / "tts.py"), run_name="__main__")


def test_cache_key_depends_on_engine_and_transcript(tmp_path, wakeup):
    config = SynthesisConfig(tmp_path, wakeup, HiggsSynthesizer().cache_key)
    assert config.key() == "higgs_r42_novoice"
    config.set_voice(wav_bytes(1))
    without = config.key()
    (tmp_path / "voice.txt").write_text("hello", encoding="utf-8")
    assert SynthesisConfig(tmp_path, wakeup, HiggsSynthesizer().cache_key).key() != without
    config.set_voice(wav_bytes(1))  # a new voice drops the old transcript
    assert not (tmp_path / "voice.txt").exists()


def test_exports_ignore_style_and_restart_after_engine_change(tmp_path, synthesis, wakeup, publish):
    synthesis.set_voice(wav_bytes(1))
    (synthesis.voice_path.with_suffix(".txt")).write_text("hello", encoding="utf-8")
    folder = tmp_path / "exports"
    old = ExportQueue(folder, synthesis, wakeup, publish)
    job = old.create("t", ["um", "dois"], [0, 0], "calm")
    assert (folder / job["id"] / "voice.txt").read_text(encoding="utf-8") == "hello"
    old.next_task().done(np.zeros(10, dtype=np.float32), 16000)

    new = ExportQueue(folder, synthesis, wakeup, publish, "higgs", False)
    task = new.next_task()
    assert (task.idx, task.text) == (0, "um")
    assert not list((folder / job["id"] / "parts").iterdir())


def test_weights_are_read_without_memory_mapping(tmp_path):
    from safetensors.torch import save_file

    from app.tts.higgs.runtime import _read_safetensors

    tensors = {"a": torch.arange(6, dtype=torch.bfloat16).reshape(2, 3), "b": torch.ones(4)}
    path = tmp_path / "model.safetensors"
    save_file(tensors, path, metadata={"format": "pt"})
    read = dict(_read_safetensors(path))
    assert read.keys() == tensors.keys() and all(torch.equal(read[k], v) for k, v in tensors.items())
    assert [k for k, _ in _read_safetensors(path, lambda k: k == "b")] == ["b"]
    path.write_bytes(path.read_bytes()[:-1])
    with pytest.raises(OSError):
        list(_read_safetensors(path))
