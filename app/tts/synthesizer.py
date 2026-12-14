"""TTS model abstraction and its implementations on Intel GPUs (XPU): Higgs Audio v3 (default) and VoxCPM2."""
import os
import sys
import time
from pathlib import Path
from typing import Protocol

import numpy as np
import torch


HIGGS_REPO = "bosonai/higgs-tts-3-4b"
HIGGS_LOCAL_DIR = Path("C:/modelos/higgs-tts-3-4b")  # copy on the SSD, used when present
# "modelos" folder next to "Projetos"; relative to the code so that Windows and Linux find the same copy (dual boot)
HIGGS_SHARED_DIR = Path(__file__).resolve().parents[2].parent.parent.parent / "modelos" / "higgs-tts-3-4b"
HIGGS_MAX_TOKENS = 1500  # ~60 s of audio, far above the longest chunk


class Synthesizer(Protocol):
    engine_id: str
    name: str
    supports_steps: bool  # reacts to the "steps" and "cfg" settings
    supports_style: bool  # accepts a "(style)" prefix in the text
    sample_rate: int

    def cache_key(self, settings: dict) -> str:
        """The part of the audio cache key that depends on the engine and its settings."""

    def load(self) -> None: ...

    def generate(self, text: str, settings: dict, voice: Path | None) -> np.ndarray: ...


def patch_xpu():
    """VoxCPM only knows cuda/mps/cpu; force XPU (Intel Arc) when available."""
    import voxcpm.model.voxcpm2 as vx2

    def _resolve(device, configured_device="cuda"):
        if device in (None, "auto", "xpu") and torch.xpu.is_available():
            return "xpu"
        return device or "cpu"

    vx2.resolve_runtime_device = _resolve


def voxcpm_cache_key(settings: dict) -> str:
    return f"s{settings['steps']}_c{settings['cfg']}_r{settings['seed']}"


class VoxCPMSynthesizer:
    engine_id = "voxcpm"
    name = "VoxCPM2"
    supports_steps = True
    supports_style = True
    cache_key = staticmethod(voxcpm_cache_key)

    def __init__(self, model_id: str = "openbmb/VoxCPM2"):
        self.model_id = model_id
        self.sample_rate = 0
        self._model = None

    def load(self):
        patch_xpu()
        from voxcpm import VoxCPM

        t0 = time.time()
        self._model = VoxCPM.from_pretrained(self.model_id, load_denoiser=False, optimize=False)
        self.sample_rate = self._model.tts_model.sample_rate
        print(f"[engine] model loaded in {time.time() - t0:.0f}s", file=sys.stderr)

    def generate(self, text: str, settings: dict, voice: Path | None) -> np.ndarray:
        torch.manual_seed(settings["seed"])
        return self._model.generate(
            text=text,
            reference_wav_path=str(voice) if voice else None,
            cfg_value=settings["cfg"],
            inference_timesteps=settings["steps"],
        )


def higgs_model_dir() -> Path:
    """HIGGS_MODEL, then a local copy, then the Hugging Face cache (downloads ~9 GB the first time)."""
    if path := os.environ.get("HIGGS_MODEL"):
        return Path(path)
    for folder in (HIGGS_LOCAL_DIR, HIGGS_SHARED_DIR):
        if (folder / "model.safetensors").exists():
            return folder
    from huggingface_hub import snapshot_download

    return Path(snapshot_download(HIGGS_REPO))


class HiggsSynthesizer:
    """Higgs Audio v3. The weights go to the GPU in bf16 (~8 GB of VRAM); the codec runs on the CPU."""

    engine_id = "higgs"
    name = "Higgs Audio v3"
    supports_steps = False
    supports_style = False

    def __init__(self, device: str = "auto"):
        self.device = device
        self.sample_rate = 0
        self._voice_cache: tuple | None = None

    def cache_key(self, settings: dict) -> str:
        return f"higgs_r{settings['seed']}"

    def load(self):
        from .higgs import runtime as hn

        t0 = time.time()
        mdir = higgs_model_dir()
        device = self.device
        if device == "auto":
            device = "xpu" if torch.xpu.is_available() else "cpu"
        dev, dtype = torch.device(device), torch.bfloat16
        # build directly on the device and copy one tensor at a time: assembling it in fp32 in RAM
        # (~17 GB) freezes the machine
        previous = torch.get_default_dtype()
        torch.set_default_dtype(dtype)
        try:
            with torch.device(dev):
                model = hn.HiggsNativeTTS(hn.read_config(mdir), dtype, "sdpa")
        finally:
            torch.set_default_dtype(previous)
        params = dict(model.named_parameters(remove_duplicate=False))
        for name, tensor in hn.iter_safetensor_items(mdir):
            target = hn.map_higgs_weight_name(name)
            if target in params:
                with torch.no_grad():
                    params[target].copy_(tensor.to(dev, dtype))
        model.retie_weights()
        model.eval()
        self._hn, self._model = hn, model
        self._codec = hn.HiggsAudioCodec.from_pretrained(mdir, device=torch.device("cpu"), dtype=torch.float32)
        self._tokenizer = hn.load_tokenizer(mdir)
        self.sample_rate = hn.SAMPLE_RATE
        print(f"[engine] model loaded in {time.time() - t0:.0f}s", file=sys.stderr)

    def _reference(self, voice: Path | None):
        """(delayed codes, transcript) of the reference voice; the encoding is reused between chunks."""
        if not voice:
            return None, None
        transcript = voice.with_suffix(".txt")  # optional, but it improves cloning a lot
        text = transcript.read_text(encoding="utf-8").strip() if transcript.exists() else None
        key = (str(voice), voice.stat().st_mtime_ns)
        if not self._voice_cache or self._voice_cache[0] != key:
            wav, sr = self._hn.load_audio_path(str(voice))
            codes = self._codec.encode_reference(self._hn.trim_silence_edges(wav, sr), sr)
            self._voice_cache = (key, self._hn.apply_delay_pattern(codes))
        return self._voice_cache[1], text

    def generate(self, text: str, settings: dict, voice: Path | None) -> np.ndarray:
        hn = self._hn
        codes, ref_text = self._reference(voice)
        hn.manual_seed_all(settings["seed"])
        ids = self._tokenizer.build_prompt(
            text, num_ref_tokens=0 if codes is None else codes.shape[0], reference_text=ref_text
        )
        with torch.inference_mode():
            delayed = self._model.generate_codes(
                ids, codes, max_new_tokens=HIGGS_MAX_TOKENS, temperature=0.8, top_p=0.95, top_k=50
            )
            audio = self._codec.decode(hn.reverse_delay_pattern(delayed))
        return hn.trim_silence_edges(audio, hn.SAMPLE_RATE).clamp(-1, 1).numpy()


ENGINES = {c.engine_id: c for c in (HiggsSynthesizer, VoxCPMSynthesizer)}


def create_synthesizer(engine: str) -> Synthesizer:
    if engine not in ENGINES:
        raise ValueError(f"unknown TTS engine {engine!r} (use one of: {', '.join(ENGINES)})")
    return ENGINES[engine]()
