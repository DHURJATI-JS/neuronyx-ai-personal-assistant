"""Set up NEURONYX's own voice-clone server: a separate venv with torch for YOUR GPU + chatterbox-tts.

    uv run python scripts/setup_voiceclone.py --dir M:/NEURONYX/voiceclone --gpu amd-rdna4
    uv run python scripts/setup_voiceclone.py --dir D:/voiceclone --gpu nvidia
    uv run python scripts/setup_voiceclone.py --dir D:/voiceclone --torch-index https://...   (any other torch build)

Then add the printed NYX_VOICECLONE_* lines to .env and restart NEURONYX: cloned voices run on the GPU, started on
the first request and stopped when idle. Everything (venv, wheel cache, ~3 GB of weights) stays inside --dir.
chatterbox-tts pins an old torch, so it is installed without dependencies and its real dependencies are added with
torch held at the build chosen here.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

TORCH_INDEXES = {
    "amd-rdna4": "https://rocm.nightlies.amd.com/v2/gfx120X-all/",  # Radeon RX 9000 series (ROCm, Windows + Linux)
    "nvidia": "https://download.pytorch.org/whl/cu128",
    "cpu": "https://download.pytorch.org/whl/cpu",
}
DEPENDENCIES = ["numpy>=2", "librosa==0.11.0", "s3tokenizer", "transformers==5.2.0", "diffusers==0.29.0", "resemble-perth>=1.0.0",
                "conformer==0.3.2", "safetensors", "pykakasi==2.3.0", "pyloudnorm", "omegaconf", "huggingface_hub",
                "fastapi", "uvicorn", "python-multipart"]


def run(args: list[str], env: dict[str, str]) -> None:
    print("  $", " ".join(args), flush=True)
    subprocess.run(args, check=True, env=env)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--dir", required=True, help="folder for the venv, the wheel cache and the model weights")
    parser.add_argument("--gpu", choices=sorted(TORCH_INDEXES), default="cpu")
    parser.add_argument("--torch-index", default="", help="a torch wheel index of your own (overrides --gpu)")
    parser.add_argument("--python", default="3.13")
    args = parser.parse_args()
    home = Path(args.dir).resolve()
    home.mkdir(parents=True, exist_ok=True)
    index = args.torch_index or TORCH_INDEXES[args.gpu]
    env = {**os.environ, "UV_CACHE_DIR": str(home / "uv-cache")}
    python = home / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    print(f"voice clone setup in {home} (torch from {index})")
    if not python.exists():
        run(["uv", "venv", "--python", args.python, str(home / ".venv")], env)
    run(["uv", "pip", "install", "--python", str(python), "--index-url", index, "torch", "torchaudio"], env)
    frozen = subprocess.run(["uv", "pip", "freeze", "--python", str(python)], check=True, capture_output=True, text=True, env=env).stdout
    pins = [line for line in frozen.splitlines() if line.lower().startswith(("torch==", "torchaudio=="))]
    constraints = home / "constraints.txt"
    constraints.write_text("\n".join(pins) + "\n", encoding="utf-8")
    run(["uv", "pip", "install", "--python", str(python), "--no-deps", "chatterbox-tts==0.1.7"], env)
    run(["uv", "pip", "install", "--python", str(python), "--constraint", str(constraints), "--extra-index-url", index, *DEPENDENCIES], env)
    check = "import torch; print('torch', torch.__version__, '| GPU:', torch.cuda.get_device_name(0) if torch.cuda.is_available() else 'none (CPU)')"
    run([str(python), "-c", check], env)
    print("\nAdd to .env and restart NEURONYX:")
    print(f"  NYX_VOICECLONE_PYTHON={python.as_posix()}")
    print(f"  NYX_VOICECLONE_HOME={home.as_posix()}")
    print("  NYX_VOICECLONE_MODEL=turbo      (the default: fastest; 'standard' = original Chatterbox)")
    print("The first start downloads the model weights into NYX_VOICECLONE_HOME.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
