# Python Tutor: Elite Pro Max

## Install and run
1. Install Python 3.10+ and Docker (Docker Desktop on Windows/macOS). No pip packages are needed.
2. Run `docker pull python:3.12-slim` once, and keep Docker running.
3. Optional AI mentor: set `ANTHROPIC_API_KEY` in your environment (`export` on macOS/Linux, `$env:ANTHROPIC_API_KEY="..."` in PowerShell). `TUTOR_MODEL` changes the model. API use is billed.
4. `python app.py`, then open http://127.0.0.1:8000
5. Tests: `python -m unittest`

## Architecture
`content.py` lessons; `app.py` server, SQLite progress, sandbox, mentor; `index.html` interface.

Your original script was one loop with five hard-coded topics, one quiz question and no saved progress.

## External services
Code running needs Docker (without it, running is disabled, never run on your machine directly). The mentor needs an Anthropic API key and internet.

## Deployment
Single user, local only. Do not expose it to a network: there is no login or rate limiting, and a public service needs a separate, hardened execution host.

## Using it
23 lessons across five levels, each with a challenge and quiz. Projects take up to 10 `.py` files, run from `main.py`; Save project stores them per lesson. The exam has 10 questions in 10 minutes, favouring new and weak topics. Delete `progress.db` to reset.

## Not built yet
At least 27 more lessons to reach 50, coding exams, larger projects, formatter, step debugger, folders in projects.
