"""Vendored Higgs Audio v3 runtime (pure PyTorch).

runtime.py is native.py from https://github.com/Saganaki22/Higgs_v3-TTS-ComfyUI (commit 8259e65, MIT,
see LICENSE), patched to run on Intel Arc (XPU)
and to read the weights without memory-mapping the file. The model weights have their own licence (Boson AI).
"""
