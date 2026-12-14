
"""Python Tutor Pro — Groq + Render compatible."""

import json
import logging
import os
import random
import re
import secrets
import sqlite3
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from content import L


# ---------------------------------------------------------
# Configuration
# ---------------------------------------------------------

ROOT = Path(__file__).resolve().parent

PORT = int(os.environ.get("PORT", "8000"))
DB = os.environ.get("TUTOR_DB", str(ROOT / "progress.db"))

GROQ_API_URL = "https://api.groq.com/openai/v1/chat/completions"
DEFAULT_MODEL = "openai/gpt-oss-120b"

LIMIT = 10_000
TIMEOUT = 15
IMAGE = "python:3.12-slim"

SLOTS = threading.BoundedSemaphore(2)
EXAMS = {}

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(message)s"
)


# ---------------------------------------------------------
# Host validation
# ---------------------------------------------------------

def allowed_hosts():
    hosts = {
        "localhost",
        "127.0.0.1",
    }

    render_host = os.environ.get("RENDER_EXTERNAL_HOSTNAME", "").strip()
    if render_host:
        hosts.add(render_host.lower())

    extra_hosts = os.environ.get("ALLOWED_HOSTS", "")
    for host in extra_hosts.split(","):
        host = host.strip().lower()
        if host:
            hosts.add(host)

    return hosts


def host_allowed(handler):
    host = handler.headers.get("Host", "").split(":")[0].lower()

    if host in allowed_hosts():
        return True

    # Render's generated service domains.
    if host.endswith(".onrender.com"):
        return True

    return False


# ---------------------------------------------------------
# Database
# ---------------------------------------------------------

def db(sql: str, args: tuple = ()) -> list:
    db_path = Path(DB)
    db_path.parent.mkdir(parents=True, exist_ok=True)

    con = sqlite3.connect(DB, timeout=20)

    try:
        con.execute("PRAGMA busy_timeout = 20000")

        with con:
            con.execute("""
                CREATE TABLE IF NOT EXISTS attempts (
                    topic TEXT,
                    kind TEXT,
                    ok INTEGER,
                    at TEXT DEFAULT CURRENT_TIMESTAMP
                )
            """)

            con.execute("""
                CREATE TABLE IF NOT EXISTS badges (
                    name TEXT PRIMARY KEY,
                    at TEXT DEFAULT CURRENT_TIMESTAMP
                )
            """)

            con.execute("""
                CREATE TABLE IF NOT EXISTS projects (
                    topic TEXT PRIMARY KEY,
                    files TEXT
                )
            """)

            return con.execute(sql, args).fetchall()

    finally:
        con.close()


def record(topic: str, kind: str, ok: bool) -> None:
    db(
        "INSERT INTO attempts(topic,kind,ok) VALUES(?,?,?)",
        (topic, kind, int(ok))
    )


# ---------------------------------------------------------
# Project validation and execution
# ---------------------------------------------------------

def valid_files(files: object) -> dict:
    if not isinstance(files, dict):
        raise ValueError("Project files must be an object.")

    if "main.py" not in files:
        raise ValueError("Your project must contain main.py.")

    if len(files) > 10:
        raise ValueError("Maximum 10 Python files allowed.")

    for name, code in files.items():
        if not isinstance(name, str):
            raise ValueError("Invalid filename.")

        if not re.fullmatch(r"[A-Za-z_]\w{0,40}\.py", name):
            raise ValueError(
                "Use simple Python filenames, such as main.py or helper.py."
            )

        if not isinstance(code, str):
            raise ValueError("Every file must contain text.")

        if len(code) > 50_000:
            raise ValueError("A project file is too large.")

    return files


def bundle(files: dict, folder: str = "/tmp") -> str:
    """Recreate a multi-file project inside the isolated Docker container."""

    serialized = json.dumps(files)

    return (
        "import json, os, sys, runpy\n"
        f"os.chdir({folder!r})\n"
        f"files = json.loads({serialized!r})\n"
        "for name, code in files.items():\n"
        "    with open(name, 'w', encoding='utf-8') as f:\n"
        "        f.write(code)\n"
        "sys.path.insert(0, os.getcwd())\n"
        "runpy.run_path('main.py', run_name='__main__')\n"
    )


def run_code(code: str) -> dict:
    """
    Execute code only inside a restricted Docker container.
    There is deliberately no unsafe host-Python fallback.
    """

    name = "tutor-" + uuid.uuid4().hex

    cmd = [
        "docker", "run", "--rm", "-i",
        "--name", name,
        "--pull", "never",
        "--network", "none",
        "--memory", "128m",
        "--memory-swap", "128m",
        "--cpus", "0.5",
        "--pids-limit", "64",
        "--read-only",
        "--tmpfs", "/tmp:size=8m",
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        "--user", "65534:65534",
        "--log-driver", "none",
        IMAGE,
        "python", "-I", "-u", "-"
    ]

    try:
        process = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT
        )

    except FileNotFoundError:
        return {
            "ok": False,
            "output": "Code execution requires Docker. See README.",
            "infra": True
        }

    def kill_container():
        subprocess.run(
            ["docker", "kill", name],
            capture_output=True
        )

    timer = threading.Timer(TIMEOUT, kill_container)
    timer.start()

    output = b""

    try:
        process.stdin.write(code.encode("utf-8"))
        process.stdin.close()

        output = process.stdout.read(LIMIT)

        if len(output) >= LIMIT:
            kill_container()

        process.wait(timeout=TIMEOUT + 5)

    except (OSError, subprocess.TimeoutExpired):
        kill_container()
        process.kill()

        return {
            "ok": False,
            "output": "Execution stopped. Check Docker and try again.",
            "infra": True
        }

    finally:
        timer.cancel()

    result = output.decode("utf-8", errors="replace")

    if process.returncode in (137, -9):
        result += "\nStopped: time, memory or output limit reached."

    return {
        "ok": process.returncode == 0,
        "output": result,
        "infra": process.returncode == 125
    }


def limited(files: dict) -> dict:
    if not SLOTS.acquire(blocking=False):
        return {
            "ok": False,
            "output": "Two code runs are already active. Try again shortly.",
            "infra": True
        }

    try:
        return run_code(bundle(files))

    finally:
        SLOTS.release()


def check(topic: str, files: dict) -> dict:
    marker = secrets.token_hex(8)

    test_files = dict(files)
    test_files["main.py"] = (
        files["main.py"]
        + "\n"
        + L[topic][5]
        + "\n"
        + f"print('{marker}')"
    )

    result = limited(test_files)

    passed = result["ok"] and marker in result["output"]

    if not result.get("infra"):
        record(topic, "code", passed)

    result["output"] = result["output"].replace(
        marker,
        "All checks passed."
    )

    return {
        "ok": passed,
        "output": result["output"]
    }


# ---------------------------------------------------------
# Groq AI Mentor
# ---------------------------------------------------------

def mentor(question: str, code: str, history: list) -> dict:
    """
    Ask Groq using its OpenAI-compatible Chat Completions API.

    Required Render environment variable:
        GROQ_API_KEY

    Optional:
        TUTOR_MODEL=openai/gpt-oss-120b
    """

    api_key = os.environ.get("GROQ_API_KEY", "").strip()

    if not api_key:
        return {
            "live": False,
            "text": (
                "AI Mentor is not configured. Add GROQ_API_KEY "
                "in your Render environment variables."
            )
        }

    model = os.environ.get(
        "TUTOR_MODEL",
        DEFAULT_MODEL
    ).strip()

    if not model:
        model = DEFAULT_MODEL

    system_prompt = """
You are Python Tutor Pro's expert Python programming mentor.

Your job is to help students learn Python clearly and correctly.

Rules:
1. Explain concepts step by step.
2. When reviewing code, identify bugs and explain why they happen.
3. Give hints before revealing complete solutions when appropriate.
4. Use beginner-friendly examples when the student is learning basics.
5. For advanced questions, provide technically accurate explanations.
6. Never invent Python functions, libraries, or language features.
7. Keep answers organized and readable.
8. When asked to debug code, show the corrected code and explain the fix.
9. Encourage good coding practices and readable Python.
10. Adapt the explanation to the student's question.
"""

    messages = [
        {
            "role": "system",
            "content": system_prompt.strip()
        }
    ]

    # Keep recent valid conversation messages.
    if isinstance(history, list):
        for item in history[-8:]:
            if not isinstance(item, dict):
                continue

            role = item.get("role")
            content = item.get("content")

            if role not in ("user", "assistant"):
                continue

            if not isinstance(content, str) or not content.strip():
                continue

            messages.append({
                "role": role,
                "content": content[:6000]
            })

    user_message = (
        question[:4000]
        + "\n\n"
        + "Current Python code:\n"
        + (code[:12000] if code else "No code provided.")
    )

    messages.append({
        "role": "user",
        "content": user_message
    })

    payload = {
        "model": model,
        "messages": messages,
        "max_completion_tokens": 1500
    }

    request = urllib.request.Request(
        GROQ_API_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": "Bearer " + api_key,
            "Content-Type": "application/json",
            "Accept": "application/json"
        },
        method="POST"
    )

    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            response_data = json.loads(
                response.read().decode("utf-8")
            )

        choices = response_data.get("choices", [])

        if not choices:
            logging.error(
                "Groq returned no choices: %s",
                json.dumps(response_data)[:2000]
            )

            return {
                "live": False,
                "text": "Groq returned an empty response. Please try again."
            }

        message = choices[0].get("message", {})
        answer = message.get("content")

        if isinstance(answer, list):
            answer = "".join(
                part.get("text", "")
                for part in answer
                if isinstance(part, dict)
            )

        if not isinstance(answer, str) or not answer.strip():
            logging.error(
                "Groq returned an empty message: %s",
                json.dumps(message)[:2000]
            )

            return {
                "live": False,
                "text": "The AI returned an empty answer. Please try again."
            }

        return {
            "live": True,
            "text": answer.strip()
        }

    except urllib.error.HTTPError as error:
        # Read Groq's actual response body.
        # This helps diagnose 401, 403, 404, 429 and other errors.
        error_body = error.read().decode(
            "utf-8",
            errors="replace"
        )

        logging.error("GROQ STATUS: %s", error.code)
        logging.error("GROQ RESPONSE: %s", error_body[:3000])
        logging.error("GROQ MODEL: %s", model)

        return {
            "live": False,
            "text": (
                f"Groq returned HTTP {error.code}. "
                "Check the Render logs for the detailed error."
            )
        }

    except urllib.error.URLError:
        logging.exception("Could not connect to Groq")

        return {
            "live": False,
            "text": "Could not connect to Groq. Please try again."
        }

    except (ValueError, KeyError, TypeError):
        logging.exception("Invalid Groq response")

        return {
            "live": False,
            "text": "Groq returned an invalid response. Please try again."
        }

    except Exception:
        logging.exception("Unexpected Groq mentor error")

        return {
            "live": False,
            "text": "An unexpected AI Mentor error occurred."
        }


# ---------------------------------------------------------
# Badges and progress
# ---------------------------------------------------------

def awards() -> list:
    row = db("""
        SELECT
            COUNT(*),
            TOTAL(ok),
            TOTAL(ok AND kind='code'),
            COUNT(DISTINCT CASE WHEN ok THEN topic END)
        FROM attempts
    """)[0]

    total, correct, code_correct, topics = row

    achievements = [
        ("First step", correct >= 1),
        ("First challenge solved", code_correct >= 1),
        ("Ten challenges", code_correct >= 10),
        ("Explorer: 10 topics", topics >= 10),
        ("Century: 100 answers", total >= 100)
    ]

    for name, earned in achievements:
        if earned:
            db(
                "INSERT OR IGNORE INTO badges(name) VALUES(?)",
                (name,)
            )

    return db(
        "SELECT name,at FROM badges ORDER BY at"
    )


def state() -> dict:
    lessons = [
        {
            "id": key,
            "level": value[0],
            "title": value[1],
            "text": value[2],
            "example": value[3],
            "task": value[4],
            "question": value[6],
            "options": value[7]
        }
        for key, value in L.items()
    ]

    stats = {
        topic: {
            "tries": count,
            "accuracy": round(100 * score / count)
        }
        for topic, count, score in db("""
            SELECT topic, COUNT(*), SUM(ok)
            FROM attempts
            GROUP BY topic
        """)
    }

    history = db("""
        SELECT topic,kind,ok,at
        FROM attempts
        ORDER BY rowid DESC
        LIMIT 10
    """)

    projects = {
        topic: json.loads(files)
        for topic, files in db(
            "SELECT topic,files FROM projects"
        )
    }

    return {
        "lessons": lessons,
        "stats": stats,
        "history": history,
        "badges": awards(),
        "projects": projects
    }


# ---------------------------------------------------------
# Exams
# ---------------------------------------------------------

def start_exam() -> dict:
    accuracy = dict(
        db("SELECT topic,AVG(ok) FROM attempts GROUP BY topic")
    )

    # Give weaker and less-practised topics more weight.
    picks = sorted(
        L,
        key=lambda topic: random.random() + accuracy.get(topic, 0.3)
    )[:10]

    exam_id = uuid.uuid4().hex

    EXAMS[exam_id] = (
        time.time() + 600,
        picks
    )

    return {
        "id": exam_id,
        "seconds": 600,
        "questions": [
            {
                "topic": topic,
                "question": L[topic][6],
                "options": L[topic][7]
            }
            for topic in picks
        ]
    }


def grade(exam_id: str, answers: list) -> dict:
    deadline, topics = EXAMS.pop(
        exam_id,
        (0, [])
    )

    if not topics or time.time() > deadline + 5:
        raise ValueError("Exam expired. Start a new exam.")

    if not isinstance(answers, list) or len(answers) != len(topics):
        raise ValueError("Invalid exam answers.")

    missed = []
    score = 0

    for topic, choice in zip(topics, answers):
        correct = (
            isinstance(choice, int)
            and not isinstance(choice, bool)
            and choice == L[topic][8]
        )

        record(topic, "exam", correct)

        if correct:
            score += 1
        else:
            missed.append(L[topic][1])

    return {
        "score": score,
        "total": len(topics),
        "missed": missed
    }


# ---------------------------------------------------------
# API routing
# ---------------------------------------------------------

def api(path: str, data: dict) -> dict:
    code = str(data.get("code", ""))

    if path == "/api/run":
        files = valid_files(data.get("files"))
        return limited(files)

    if path == "/api/exam":
        return start_exam()

    if path == "/api/submit":
        answers = data.get("answers")

        if not isinstance(answers, list):
            raise ValueError("Answers must be a list.")

        return grade(
            str(data.get("id", "")),
            answers
        )

    if path == "/api/mentor":
        question = str(data.get("question", ""))[:4000]
        history = data.get("history", [])

        if not isinstance(history, list):
            history = []

        return mentor(question, code, history)

    topic = data.get("topic")

    if not isinstance(topic, str) or topic not in L:
        raise ValueError("Unknown topic.")

    if path == "/api/check":
        files = valid_files(data.get("files"))
        return check(topic, files)

    if path == "/api/save":
        files = valid_files(data.get("files"))

        db(
            "REPLACE INTO projects(topic,files) VALUES(?,?)",
            (topic, json.dumps(files))
        )

        return {"ok": True}

    if path == "/api/quiz":
        choice = data.get("choice")
        correct = choice == L[topic][8]

        record(topic, "quiz", correct)

        return {
            "ok": correct,
            "answer": L[topic][7][L[topic][8]]
        }

    raise ValueError("Unknown API action.")


# ---------------------------------------------------------
# HTTP server
# ---------------------------------------------------------

class Handler(BaseHTTPRequestHandler):

    server_version = "PythonTutor/2.0"

    def send(self, status: int, body: bytes,
             kind: str = "application/json") -> None:

        self.send_response(status)

        self.send_header(
            "Content-Type",
            kind + "; charset=utf-8"
        )

        self.send_header(
            "Content-Length",
            str(len(body))
        )

        self.send_header(
            "X-Content-Type-Options",
            "nosniff"
        )

        self.send_header(
            "X-Frame-Options",
            "DENY"
        )

        self.send_header(
            "Referrer-Policy",
            "same-origin"
        )

        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; "
            "script-src 'self' 'unsafe-inline'; "
            "style-src 'self' 'unsafe-inline'; "
            "frame-ancestors 'none'"
        )

        self.end_headers()

        if self.command != "HEAD":
            self.wfile.write(body)

    def do_HEAD(self):
        if not host_allowed(self):
            return self.send(403, b"")

        if self.path == "/":
            return self.send(
                200,
                b"",
                "text/html"
            )

        return self.send(404, b"")

    def do_GET(self):
        if not host_allowed(self):
            return self.send(403, b"{}")

        if self.path == "/":
            try:
                body = (ROOT / "index.html").read_bytes()
                return self.send(200, body, "text/html")

            except OSError:
                logging.exception("Could not load index.html")
                return self.send(500, b'{"error":"Page unavailable"}')

        if self.path == "/api/state":
            try:
                body = json.dumps(
                    state(),
                    ensure_ascii=False
                ).encode("utf-8")

                return self.send(200, body)

            except Exception:
                logging.exception("State API failed")
                return self.send(500, b'{"error":"Could not load state"}')

        return self.send(404, b'{"error":"Not found"}')

    def do_POST(self):
        if not host_allowed(self):
            return self.send(403, b"{}")

        if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json":
            return self.send(
                415,
                b'{"error":"Content-Type must be application/json"}'
            )

        try:
            size = int(self.headers.get("Content-Length", "0"))

            if not 0 < size <= 100_000:
                raise ValueError("Request too large or empty.")

            raw = self.rfile.read(size)
            data = json.loads(raw.decode("utf-8"))

            if not isinstance(data, dict):
                raise ValueError("Expected a JSON object.")

            result = api(self.path, data)

            body = json.dumps(
                result,
                ensure_ascii=False
            ).encode("utf-8")

            return self.send(200, body)

        except ValueError as error:
            return self.send(
                400,
                json.dumps({
                    "error": str(error),
                    "output": str(error)
                }).encode("utf-8")
            )

        except Exception:
            logging.exception("API request failed")

            return self.send(
                500,
                b'{"error":"Internal server error"}'
            )

    def log_message(self, format, *args):
        logging.info(
            "%s - %s",
            self.address_string(),
            format % args
        )


# ---------------------------------------------------------
# Start server
# ---------------------------------------------------------

if __name__ == "__main__":
    server = ThreadingHTTPServer(
        ("0.0.0.0", PORT),
        Handler
    )

    logging.info("Python Tutor Pro starting on port %s", PORT)
    logging.info(
        "Groq model configured: %s",
        os.environ.get("TUTOR_MODEL", DEFAULT_MODEL)
    )

    server.serve_forever()
