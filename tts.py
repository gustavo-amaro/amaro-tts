"""Synthesizes one text to a WAV file with Higgs Audio v3 (default) or VoxCPM2.

Usage:
  .venv/bin/python tts.py "Text to speak" -o output.wav
  .venv/bin/python tts.py "Text" --ref my_voice.wav -o clone.wav
  .venv/bin/python tts.py "Text" --engine voxcpm
"""
import argparse
import sys
from pathlib import Path

import soundfile as sf
import torch

from app.config import ENGINE
from app.tts.synthesizer import ENGINES, HiggsSynthesizer, patch_xpu


def run_higgs(args):
    """Returns (wav, sample_rate). A transcript in a .txt next to --ref improves cloning."""
    synth = HiggsSynthesizer(args.device)
    synth.load()
    voice = Path(args.ref) if args.ref else None
    return synth.generate(args.text, {"seed": args.seed}, voice), synth.sample_rate


def run_voxcpm(args):
    patch_xpu()
    from voxcpm import VoxCPM

    torch.manual_seed(args.seed)
    model = VoxCPM.from_pretrained(
        "openbmb/VoxCPM2", load_denoiser=False, optimize=False, device=args.device
    )
    wav = model.generate(
        text=args.text,
        reference_wav_path=args.ref,
        prompt_wav_path=args.prompt_wav,
        prompt_text=args.prompt_text,
        cfg_value=args.cfg,
        inference_timesteps=args.steps,
    )
    return wav, model.tts_model.sample_rate


def main():
    p = argparse.ArgumentParser(description="Synthesize speech with Higgs Audio v3 or VoxCPM2.")
    p.add_argument("text", help="text to speak")
    p.add_argument("-o", "--output", default="out.wav", help="output WAV file")
    p.add_argument("--engine", choices=list(ENGINES), default=ENGINE)
    p.add_argument("--ref", help="reference audio for voice cloning")
    p.add_argument("--prompt-wav", help="audio for 'ultimate' cloning (voxcpm only)")
    p.add_argument("--prompt-text", help="exact transcript of --prompt-wav (voxcpm only)")
    p.add_argument("--cfg", type=float, default=2.0)
    p.add_argument("--steps", type=int, default=10)
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--device", default="auto", help="auto/xpu/cpu")
    args = p.parse_args()
    if args.engine == "higgs" and (args.prompt_wav or args.prompt_text):
        p.error("--prompt-wav / --prompt-text need --engine voxcpm")

    wav, sample_rate = (run_higgs if args.engine == "higgs" else run_voxcpm)(args)
    sf.write(args.output, wav, sample_rate)
    print(f"saved: {args.output}", file=sys.stderr)


if __name__ == "__main__":
    main()
