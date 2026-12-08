@echo off
REM One command: install, seed demo data, start the app at http://localhost:8000
REM   run-demo.bat        AI turns on by itself when Ollama runs here with llama3.1:8b, else FAQ templates
REM   run-demo.bat ai     always use Ollama (replies fall back to templates if it is not answering)
REM   run-demo.bat noai   templates only
cd /d "%~dp0"
if not exist .env copy .env.example .env
if not exist .venv python -m venv .venv
call .venv\Scripts\activate.bat
pip install -q -r requirements.txt
if /I "%~1"=="ai" set LLM_PROVIDER=ollama
if /I "%~1"=="noai" set LLM_PROVIDER=none
if "%LLM_PROVIDER%"=="" set LLM_PROVIDER=auto
if "%OLLAMA_URL%"=="" set OLLAMA_URL=http://localhost:11434
set MOCK_SEND=true
python -m app.demo --check-ai
python -m app.demo
uvicorn app.main:app --port 8000
