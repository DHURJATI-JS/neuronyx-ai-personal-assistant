#!/usr/bin/env bash
# NEURONYX // tty - one-command installer + runner for Linux and macOS.
#   ./neuronyx.sh          install what is missing, start services + app, open the browser
#   ./neuronyx.sh stop     stop the app and the docker services (data is kept)
set -euo pipefail
cd "$(dirname "$0")"
ROOT="$(pwd)"
mkdir -p .logs

say()  { printf '\033[36m:: %s\033[0m\n' "$1"; }
ok()   { printf '   \033[32m[ok]\033[0m %s\n' "$1"; }
warn() { printf '   \033[33m[!]\033[0m %s\n' "$1"; }
die()  { printf '   \033[31m[x]\033[0m %s\n' "$1"; exit 1; }

env_get() {  # env_get NAME DEFAULT  (reads .env without regex)
  local name="$1" fallback="$2" line key value
  if [ -f .env ]; then
    while IFS= read -r line || [ -n "$line" ]; do
      case "$line" in ''|'#'*) continue ;; esac
      key="${line%%=*}"; value="${line#*=}"
      if [ "$key" = "$name" ] && [ -n "$value" ]; then echo "$value"; return; fi
    done < .env
  fi
  echo "$fallback"
}

port="$(env_get NYX_PORT 8770)"

if [ "${1:-start}" = "stop" ]; then
  say "Stopping NEURONYX"
  if [ -f .logs/app.pid ]; then kill "$(cat .logs/app.pid)" 2>/dev/null || true; rm -f .logs/app.pid; fi
  docker compose --profile qwen --profile tts --profile av --profile stt --profile voiceclone stop >/dev/null 2>&1 || true
  ok "stopped (data kept)"; exit 0
fi

say "Docker"
command -v docker >/dev/null || die "install Docker first: https://docs.docker.com/get-docker/"
docker info >/dev/null 2>&1 || die "start the Docker engine, then run me again"
ok "docker engine running"

say "uv"
export PATH="$HOME/.local/bin:$PATH"
command -v uv >/dev/null || curl -LsSf https://astral.sh/uv/install.sh | sh
ok "$(uv --version)"

say "Python environment"
uv sync --python 3.13 >/dev/null
ok ".venv ready"

say "Configuration"
if [ ! -f .env ]; then uv run python scripts/init_env.py --models-dir ./models; else ok ".env found"; fi

say "Models"
models="$(env_get NYX_MODELS_DIR ./models)"; mkdir -p "$models"
embed="$models/$(env_get NYX_EMBED_GGUF embeddinggemma-300M-Q8_0.gguf)"
if [ ! -f "$embed" ]; then
  curl -L --fail --retry 3 -o "$embed.part" https://huggingface.co/ggml-org/embeddinggemma-300M-GGUF/resolve/main/embeddinggemma-300M-Q8_0.gguf \
    && mv "$embed.part" "$embed" || warn "embedding download failed (search falls back to full-text)"
fi
profiles="$(env_get COMPOSE_PROFILES tts,av)"
if [ -f "$models/$(env_get NYX_QWEN_GGUF Qwen3-Coder-30B-A3B-Instruct-UD-Q3_K_XL.gguf)" ]; then
  case ",$profiles," in *,qwen,*) ;; *) profiles="qwen,$profiles" ;; esac
fi
ok "profiles: $profiles"

say "Assets"
uv run python scripts/build_assets.py

say "Services"
COMPOSE_PROFILES="$profiles" docker compose up -d
for name in neuronyx-db-1 neuronyx-redis-1; do
  until [ "$(docker inspect --format '{{.State.Health.Status}}' "$name" 2>/dev/null)" = "healthy" ]; do sleep 2; done
done
ok "database + cache healthy"

say "NEURONYX"
if curl -fs "http://127.0.0.1:$port/healthz" >/dev/null; then ok "already running"; else
  .venv/bin/python -m neuronyx > .logs/app.log 2>&1 &
  echo $! > .logs/app.pid
  until curl -fs "http://127.0.0.1:$port/healthz" >/dev/null; do sleep 1; done
fi
ok "running at http://localhost:$port  (logs: .logs/app.log, stop: ./neuronyx.sh stop)"
(command -v xdg-open >/dev/null && xdg-open "http://localhost:$port") || (command -v open >/dev/null && open "http://localhost:$port") || true
