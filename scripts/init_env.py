"""Create `.env` from `.env.example` with strong random secrets.

    uv run python scripts/init_env.py [--force] [--admin-user NAME] [--models-dir PATH] [--set KEY=VALUE ...]
"""

from __future__ import annotations

import argparse
import secrets
import string
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GENERATED = {
    "NYX_SECRET_KEY": lambda: secrets.token_urlsafe(48),
    "NYX_DB_PASSWORD": lambda: secrets.token_hex(18),
    "NYX_REDIS_PASSWORD": lambda: secrets.token_hex(18),
    "NYX_ADMIN_PASSWORD": lambda: "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(20)),
}


def parse(lines: list[str]) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        name, _, value = stripped.partition("=")
        values[name.strip()] = value.strip()
    return values


def expand(value: str, values: dict[str, str]) -> str:
    """Replace ${NAME} references (simple scanner, no regex)."""
    out: list[str] = []
    index = 0
    while index < len(value):
        if value.startswith("${", index):
            end = value.find("}", index)
            if end > index:
                name = value[index + 2 : end]
                out.append(values.get(name, ""))
                index = end + 1
                continue
        out.append(value[index])
        index += 1
    return "".join(out)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--admin-user", default=None)
    parser.add_argument("--models-dir", default=None)
    parser.add_argument("--set", action="append", default=[], metavar="KEY=VALUE")
    args = parser.parse_args()

    target = ROOT / ".env"
    if target.exists() and not args.force:
        print(".env already exists (use --force to regenerate)")
        return 1
    template = (ROOT / ".env.example").read_text(encoding="utf-8").splitlines()
    values = parse(template)
    for name, make in GENERATED.items():
        values[name] = make()
    if args.admin_user:
        values["NYX_ADMIN_USERNAME"] = args.admin_user
    if args.models_dir:
        values["NYX_MODELS_DIR"] = args.models_dir
    for item in args.set:
        name, _, value = item.partition("=")
        values[name.strip()] = value.strip()

    out_lines: list[str] = []
    seen: set[str] = set()
    for line in template:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            name = stripped.partition("=")[0].strip()
            seen.add(name)
            out_lines.append(f"{name}={expand(values[name], values)}")
        else:
            out_lines.append(line)
    for name, value in values.items():
        if name not in seen:
            out_lines.append(f"{name}={expand(value, values)}")
    target.write_text("\n".join(out_lines) + "\n", encoding="utf-8")
    print(f"wrote {target}")
    print(f"  admin user     : {values['NYX_ADMIN_USERNAME']}")
    print(f"  admin password : {values['NYX_ADMIN_PASSWORD']}   (stored in .env)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
