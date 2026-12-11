"""Compile + minify CSS (Tailwind) and minify JS into neuronyx/static/dist/<build>/.

    uv run python scripts/build_assets.py
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from neuronyx.buildtools.assets import build  # noqa: E402

if __name__ == "__main__":
    try:
        build()
    except RuntimeError as exc:
        print(f"build failed: {exc}", file=sys.stderr)
        sys.exit(1)
