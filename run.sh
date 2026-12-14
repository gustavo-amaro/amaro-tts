#!/usr/bin/env bash
# Sobe o AmaroTTS usando o ambiente Linux em .py-linux.
# As libs de .py-linux/lib vêm antes do oneAPI do sistema: senão o torch XPU
# carrega libur_loader/libsycl incompatíveis e falha no import.
set -euo pipefail
cd "$(dirname "$0")"
PY="$PWD/.py-linux"
export LD_LIBRARY_PATH="$PY/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
# Pesos do Higgs (~9 GB): o app usa a cópia em <disco games>/modelos; o HD de rede é só reserva.
HIGGS_DEFAULT=/media/zimaos/projetos/modelos/higgs-tts-3-4b
if [ -z "${HIGGS_MODEL:-}" ] && [ ! -f ../../../modelos/higgs-tts-3-4b/model.safetensors ] && [ -f "$HIGGS_DEFAULT/model.safetensors" ]; then
  export HIGGS_MODEL="$HIGGS_DEFAULT"
fi
exec "$PY/bin/python" -m uvicorn app.server:app --port "${PORT:-8000}" "$@"
