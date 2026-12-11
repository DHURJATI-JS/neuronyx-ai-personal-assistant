"""Download third-party browser assets into neuronyx/static/vendor/ (served same-origin: strict CSP, works offline).

    uv run python scripts/vendor_assets.py            # fetch pinned versions (verifies SHA-256 when recorded)
    uv run python scripts/vendor_assets.py --update   # resolve latest versions and re-pin

* three.js (MIT)       - WebXR / 3D immersive mode
* JetBrains Mono (OFL) - UI font
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
VENDOR = ROOT / "neuronyx" / "static" / "vendor"
LOCK = VENDOR / "VERSIONS.json"
CDN = "https://cdn.jsdelivr.net/npm"


def resolve_latest(client: httpx.Client, package: str) -> str:
    resp = client.get(f"https://registry.npmjs.org/{package}/latest", timeout=30)
    resp.raise_for_status()
    return resp.json()["version"]


def plan(versions: dict[str, str]) -> list[tuple[str, str]]:
    three = versions["three"]
    font = versions["@fontsource/jetbrains-mono"]
    return [
        (f"{CDN}/three@{three}/build/three.module.min.js", "three/three.module.min.js"),
        # three.module.min.js does `import ... from "./three.core.js"`, so the core must be saved under that name
        (f"{CDN}/three@{three}/build/three.core.min.js", "three/three.core.js"),
        (f"{CDN}/three@{three}/LICENSE", "three/LICENSE"),
        (f"{CDN}/@fontsource/jetbrains-mono@{font}/files/jetbrains-mono-latin-400-normal.woff2", "fonts/jetbrains-mono-latin-400-normal.woff2"),
        (f"{CDN}/@fontsource/jetbrains-mono@{font}/files/jetbrains-mono-latin-700-normal.woff2", "fonts/jetbrains-mono-latin-700-normal.woff2"),
        (f"{CDN}/@fontsource/jetbrains-mono@{font}/LICENSE", "fonts/OFL.txt"),
    ]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--update", action="store_true")
    args = parser.parse_args()
    lock = json.loads(LOCK.read_text()) if LOCK.exists() else {"versions": {}, "sha256": {}}
    with httpx.Client(follow_redirects=True, headers={"user-agent": "neuronyx-vendor/1.0"}) as client:
        if args.update or not lock["versions"]:
            lock["versions"] = {
                "three": resolve_latest(client, "three"),
                "@fontsource/jetbrains-mono": resolve_latest(client, "@fontsource/jetbrains-mono"),
            }
            lock["sha256"] = {}
        for url, rel in plan(lock["versions"]):
            target = VENDOR / rel
            resp = client.get(url, timeout=120)
            if resp.status_code == 404 and rel.endswith("three.core.js"):
                print(f"skip {rel} (not part of this three.js release)")
                continue
            resp.raise_for_status()
            digest = hashlib.sha256(resp.content).hexdigest()
            expected = lock["sha256"].get(rel)
            if expected and expected != digest:
                print(f"SHA-256 mismatch for {rel}: expected {expected}, got {digest}", file=sys.stderr)
                return 1
            lock["sha256"][rel] = digest
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(resp.content)
            print(f"ok  {rel:52s} {len(resp.content)/1024:8.1f} KiB  {digest[:12]}")
    LOCK.write_text(json.dumps(lock, indent=2) + "\n")
    print(f"pinned: {lock['versions']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
