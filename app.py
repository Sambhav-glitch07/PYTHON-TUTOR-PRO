
"""Python Tutor — Elite Pro Max
Render-compatible application server.
Run: python app.py
"""

import json
import os
import secrets
import sqlite3
import subprocess
import threading
import uuid
import logging
import random
import re
import time
import urllib.request

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from content import L


# ============================================================
# CONFIGURATION
# ============================================================

ROOT = Path(__file__).parent

DB = os.environ.get(
    "TUTOR_DB",
    str(ROOT / "progress.db")
)

PORT = int(os.environ.get("PORT", "8000"))

LIMIT = 10_000
TIMEOUT = 15

IMAGE = "python:3.12-slim"

SLOTS = threading.BoundedSemaphore(2)

EXAMS = {}

logging.basicConfig(level=logging.INFO)


# ============================================================
# HOST CONFIGURATION
# ============================================================

def allowed_hosts():
    hosts = {
        "localhost",
        "127.0.0.1"
    }

    render_host = os.environ.get("RENDER_EXTERNAL_HOSTNAME")

    if render_host:
        hosts.add(render_host.lower().strip())

    additional = os.environ.get("ALLOWED_HOSTS", "")

    for host in additional.split(","):
        host = host.strip().lower()

        if host:
            hosts.add(host)

    return hosts


def host_is_allowed(handler):
    host = handler.headers.get("Host", "")
    hostname = host.split(":")[0].lower().strip()

    return hostname in allowed_hosts()


# ============================================================
# DATABASE
# ============================================================

def db(sql: str, args: tuple = ()) -> list:

    con = sqlite3.connect(DB, timeout=10)

    try:
        with con:

            con.execute("""
                CREATE TABLE IF NOT EXISTS attempts(
                    topic TEXT,
                    kind TEXT,
                    ok INT,
                    at TEXT DEFAULT CURRENT_TIMESTAMP
                )
            """)

            con.execute("""
                CREATE TABLE IF NOT EXISTS badges(
                    name TEXT PRIMARY KEY,
                    at TEXT DEFAULT CURRENT_TIMESTAMP
                )
            """)

            con.execute("""
                CREATE TABLE IF NOT EXISTS projects(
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


# ============================================================
# PROJECT VALIDATION
# ============================================================

def valid_files(files: object) -> dict:

    if not (
        isinstance(files, dict)
        and "main.py" in files
        and len(files) <= 10
        and all(
            re.fullmatch(r"[A-Za-z_]\w{0,40}\.py", name)
            and isinstance(code, str)
            and len(code) <= 50_000
            for name, code in files.items()
        )
    ):

        raise ValueError(
            "Use main.py plus up to 9 other .py files."
        )

    return files


# ============================================================
# PROJECT BUNDLING
# ============================================================

def bundle(files: dict, folder: str = "/tmp") -> str:

    return (
        f"import json,os,sys,runpy\n"
        f"os.chdir({folder!r})\n"
        f"for n,c in json.loads({json.dumps(files)!r}).items():\n"
        f"    open(n,'w',encoding='utf-8').write(c)\n"
        f"sys.path.insert(0,os.getcwd())\n"
        f"runpy.run_path('main.py',run_name='__main__')\n"
    )


# ============================================================
# SECURE CODE EXECUTION
# ============================================================

def run_code(code: str) -> dict:

    name = f"tutor-{uuid.uuid4().hex}"

    cmd = [
        "docker", "run",
        "--rm",
        "-i",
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

        p = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT
        )

    except FileNotFoundError:

        return {
            "ok": False,
            "output": (
                "Code execution service is unavailable. "
                "Docker is not installed on this server."
            ),
            "infra": True
        }

    kill = lambda: subprocess.run(
        ["docker", "kill", name],
        capture_output=True
    )

    timer = threading.Timer(TIMEOUT, kill)
    timer.start()

    try:

        p.stdin.write(code.encode())
        p.stdin.close()

        out = p.stdout.read(LIMIT)

        if len(out) == LIMIT:
            kill()

        p.wait(timeout=TIMEOUT + 5)

    except (OSError, subprocess.TimeoutExpired):

        kill()
        p.kill()

        return {
            "ok": False,
            "output": "Execution failed or timed out.",
            "infra": True
        }

    finally:
        timer.cancel()

    text = out.decode(errors="replace")

    if p.returncode in (137, -9):

        text += "\nStopped: time, memory or output limit."

    return {
        "ok": p.returncode == 0,
        "output": text,
        "infra": p.returncode == 125
    }


def limited(files: dict) -> dict:

    if not SLOTS.acquire(blocking=False):

        return {
            "ok": False,
            "output": "Two runs are already active. Try again shortly.",
            "infra": True
        }

    try:
        return run_code(bundle(files))

    finally:
        SLOTS.release()


# ============================================================
# EXERCISE CHECKING
# ============================================================

def check(topic: str, files: dict) -> dict:

    marker = secrets.token_hex(8)

    result = limited({
        **files,
        "main.py": (
            f"{files['main.py']}\n"
            f"{L[topic][5]}\n"
            f"print('{marker}')"
        )
    })

    passed = (
        result["ok"]
        and marker in result["output"]
    )

    if not result.get("infra"):

        record(topic, "code", passed)

    return {
        "ok": passed,
        "output": result["output"].replace(
            marker,
            "All checks passed."
        )
    }


# ============================================================
# AI MENTOR
# ============================================================

def mentor(question: str, code: str, history: list) -> dict:

    key = os.environ.get("ANTHROPIC_API_KEY")

    if not key:

        return {
            "live": False,
            "text": (
                "AI mentor is offline. Configure "
                "ANTHROPIC_API_KEY in your environment "
                "to enable live AI tutoring."
            )
        }

    body = {

        "model": os.environ.get(
            "TUTOR_MODEL",
            "claude-sonnet-5-5"
        ),

        "max_tokens": 1500,

        "system": (
            "You are an expert Python programming mentor. "
            "Explain errors step by step, review code for "
            "bugs and design, and give progressive hints "
            "before full answers. Conduct mock interviews "
            "and generate exercises when requested. "
            "Be accurate and educational."
        ),

        "messages": [
            {
                "role": m["role"],
                "content": str(m["content"])[:6000]
            }

            for m in history[-8:]

            if (
                isinstance(m, dict)
                and m.get("role") in ("user", "assistant")
                and m.get("content")
            )
        ] + [
            {
                "role": "user",
                "content": (
                    f"{question}\n\n"
                    f"My current code:\n{code}"
                )
            }
        ]
    }

    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages",

        json.dumps(body).encode(),

        {
            "x-api-key": key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json"
        }
    )

    try:

        with urllib.request.urlopen(req, timeout=60) as response:

            data = json.load(response)

        return {
            "live": True,
            "text": "".join(
                block.get("text", "")
                for block in data["content"]
            )
        }

    except Exception as error:

        logging.warning(
            "AI mentor request failed: %s",
            error
        )

        return {
            "live": False,
            "text": (
                "The AI request failed. Check your API key, "
                "model configuration and connection."
            )
        }


# ============================================================
# ACHIEVEMENTS
# ============================================================

def awards() -> list:

    n, ok, code, topics = db("""
        SELECT
            COUNT(*),
            TOTAL(ok),
            TOTAL(ok AND kind='code'),
            COUNT(DISTINCT CASE WHEN ok THEN topic END)
        FROM attempts
    """)[0]

    achievements = [

        ("First step", ok >= 1),

        ("First challenge solved", code >= 1),

        ("Ten challenges", code >= 10),

        ("Explorer: 10 topics", topics >= 10),

        ("Century: 100 answers", n >= 100)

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


# ============================================================
# EXAM ENGINE
# ============================================================

def start_exam() -> dict:

    accuracy = dict(
        db(
            "SELECT topic,AVG(ok) FROM attempts GROUP BY topic"
        )
    )

    picks = sorted(
        L,
        key=lambda topic: random.random() + accuracy.get(topic, 0.3)
    )[:10]

    key = uuid.uuid4().hex

    EXAMS[key] = (
        time.time() + 600,
        picks
    )

    return {

        "id": key,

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


def grade(key: str, answers: list) -> dict:

    deadline, picks = EXAMS.pop(
        key,
        (0, [])
    )

    if (
        time.time() > deadline + 5
        or len(answers) != len(picks)
        or any(not isinstance(a, int) or isinstance(a, bool) for a in answers)
        or any(a < 0 or a >= len(L[t][7]) for t, a in zip(picks, answers))
    ):

        raise ValueError(
            "Exam expired or invalid. Start a new one."
        )

    missed = []

    for topic, choice in zip(picks, answers):

        record(
            topic,
            "exam",
            choice == L[topic][8]
        )

        if choice != L[topic][8]:

            missed.append(L[topic][1])

    return {

        "score": len(picks) - len(missed),

        "total": len(picks),

        "missed": missed

    }


# ============================================================
# PROGRESS AND DASHBOARD STATE
# ============================================================

def state() -> dict:

    lessons = [

        dict(
            id=key,
            level=value[0],
            title=value[1],
            text=value[2],
            example=value[3],
            task=value[4],
            question=value[6],
            options=value[7]
        )

        for key, value in L.items()

    ]

    stats = {

        topic: {
            "tries": count,
            "accuracy": round(100 * score / count)
        }

        for topic, count, score in db("""
            SELECT topic,COUNT(*),SUM(ok)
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

    return {

        "lessons": lessons,

        "stats": stats,

        "history": history,

        "badges": awards(),

        "projects": {
            topic: json.loads(files)
            for topic, files in db(
                "SELECT topic,files FROM projects"
            )
        }

    }


# ============================================================
# API ROUTER
# ============================================================

def api(path: str, data: dict) -> dict:

    code = str(data.get("code", ""))

    if path == "/api/run":

        return limited(
            valid_files(data.get("files"))
        )

    if path == "/api/exam":

        return start_exam()

    if path == "/api/submit":

        if not isinstance(data.get("answers"), list):

            raise ValueError(
                "Answers must be a list"
            )

        return grade(
            str(data.get("id")),
            data["answers"]
        )

    if path == "/api/mentor":

        history = data.get("history")

        if not isinstance(history, list):
            history = []

        return mentor(
            str(data.get("question", ""))[:4000],
            code[:50000],
            history
        )

    topic = data.get("topic")

    if topic not in L:

        raise ValueError("Unknown topic")

    if path == "/api/check":

        return check(
            topic,
            valid_files(data.get("files"))
        )

    if path == "/api/save":

        db(
            "REPLACE INTO projects VALUES(?,?)",
            (
                topic,
                json.dumps(
                    valid_files(data.get("files"))
                )
            )
        )

        return {"ok": True}

    if path == "/api/quiz":

        ok = data.get("choice") == L[topic][8]

        record(
            topic,
            "quiz",
            ok
        )

        return {
            "ok": ok,
            "answer": L[topic][7][L[topic][8]]
        }

    raise ValueError("Unknown action")


# ============================================================
# HTTP SERVER
# ============================================================

class Handler(BaseHTTPRequestHandler):

    server_version = "PythonTutor/2.0"

    def log_message(self, fmt, *args):

        logging.info(
            "%s - %s",
            self.address_string(),
            fmt % args
        )

    def send(
        self,
        status: int,
        body: bytes,
        kind: str = "application/json"
    ) -> None:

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
            "strict-origin-when-cross-origin"
        )

        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; "
            "script-src 'self' 'unsafe-inline'; "
            "style-src 'self' 'unsafe-inline'; "
            "frame-ancestors 'none'"
        )

        self.end_headers()

        if body:
            self.wfile.write(body)

    def send_head_response(self, status: int, body_length: int):

        self.send_response(status)

        self.send_header(
            "Content-Type",
            "text/html; charset=utf-8"
        )

        self.send_header(
            "Content-Length",
            str(body_length)
        )

        self.send_header(
            "X-Content-Type-Options",
            "nosniff"
        )

        self.send_header(
            "X-Frame-Options",
            "DENY"
        )

        self.end_headers()

    # --------------------------------------------------------
    # HEALTH CHECK
    # --------------------------------------------------------

    def do_HEAD(self):

        if not host_is_allowed(self):

            return self.send(
                403,
                b"Forbidden"
            )

        if self.path == "/":

            try:

                size = (ROOT / "index.html").stat().st_size

                return self.send_head_response(
                    200,
                    size
                )

            except OSError:

                return self.send(
                    500,
                    b"Application file unavailable"
                )

        if self.path == "/api/state":

            return self.send_head_response(
                200,
                0
            )

        return self.send(
            404,
            b"Not found"
        )

    # --------------------------------------------------------
    # GET REQUESTS
    # --------------------------------------------------------

    def do_GET(self):

        if not host_is_allowed(self):

            return self.send(
                403,
                b"Forbidden"
            )

        if self.path == "/":

            try:

                return self.send(
                    200,
                    (ROOT / "index.html").read_bytes(),
                    "text/html"
                )

            except OSError:

                return self.send(
                    500,
                    b"Application file unavailable"
                )

        if self.path == "/api/state":

            try:

                return self.send(
                    200,
                    json.dumps(state()).encode()
                )

            except Exception:

                logging.exception("State request failed")

                return self.send(
                    500,
                    b'{"error":"Unable to load application state"}'
                )

        return self.send(
            404,
            b"{}"
        )

    # --------------------------------------------------------
    # POST REQUESTS
    # --------------------------------------------------------

    def do_POST(self):

        if not host_is_allowed(self):

            return self.send(
                403,
                b"Forbidden"
            )

        content_type = (
            self.headers.get("Content-Type", "")
            .lower()
            .split(";")[0]
            .strip()
        )

        if content_type != "application/json":

            return self.send(
                415,
                b'{"error":"JSON required"}'
            )

        try:

            size = int(
                self.headers.get("Content-Length", "0")
            )

            if not 0 < size <= 100_000:

                raise ValueError(
                    "Request too large or empty"
                )

            raw = self.rfile.read(size)

            data = json.loads(raw)

            if not isinstance(data, dict):

                raise ValueError(
                    "Expected a JSON object"
                )

            result = api(
                self.path,
                data
            )

            return self.send(
                200,
                json.dumps(result).encode()
            )

        except (ValueError, json.JSONDecodeError) as error:

            return self.send(
                400,
                json.dumps({
                    "error": str(error),
                    "output": str(error)
                }).encode()
            )

        except Exception:

            logging.exception(
                "API request failed: %s",
                self.path
            )

            return self.send(
                500,
                b'{"error":"Internal server error"}'
            )


# ============================================================
# APPLICATION STARTUP
# ============================================================

if __name__ == "__main__":

    logging.info(
        "Starting Python Tutor Elite Pro Max"
    )

    logging.info(
        "Listening on 0.0.0.0:%s",
        PORT
    )

    logging.info(
        "Allowed hosts: %s",
        ", ".join(sorted(allowed_hosts()))
    )

    server = ThreadingHTTPServer(
        ("0.0.0.0", PORT),
        Handler
    )

    try:

        server.serve_forever()

    except KeyboardInterrupt:

        logging.info(
            "Shutting down Python Tutor"
        )

    finally:

        server.server_close()
