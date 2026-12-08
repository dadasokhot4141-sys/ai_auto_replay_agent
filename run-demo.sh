#!/usr/bin/env bash
# One command: install, seed demo data, start the app at http://localhost:8000
#   ./run-demo.sh         AI turns on by itself when Ollama runs here with llama3.1:8b, else FAQ templates
#   ./run-demo.sh ai      always use Ollama (replies fall back to templates if it is not answering)
#   ./run-demo.sh noai    templates only
set -e
cd "$(dirname "$0")"
[ -f .env ] || cp .env.example .env
[ -d .venv ] || python3 -m venv .venv
. .venv/bin/activate
pip install -q -r requirements.txt
case "${1:-}" in
  ai) export LLM_PROVIDER=ollama ;;
  noai) export LLM_PROVIDER=none ;;
  *) export LLM_PROVIDER="${LLM_PROVIDER:-auto}" ;;
esac
export MOCK_SEND=true OLLAMA_URL="${OLLAMA_URL:-http://localhost:11434}"
python -m app.demo --check-ai
python -m app.demo
uvicorn app.main:app --port 8000
