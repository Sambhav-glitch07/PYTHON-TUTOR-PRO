import json, os, secrets, sqlite3, subprocess, threading, uuid, logging, random, re, time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from content import L

ROOT = Path(__file__).parent
DB = os.environ.get("TUTOR_DB", str(ROOT / "progress.db"))
PORT, LIMIT, TIMEOUT = int(os.environ.get("PORT", "8000")), 10_000, 15
IMAGE = "python:3.12-slim"
SLOTS = threading.BoundedSemaphore(2)
EXAMS: dict = {}

def db(sql: str, args: tuple = ()) -> list:
    con = sqlite3.connect(DB)
    try:
        with con:
            con.execute("CREATE TABLE IF NOT EXISTS attempts(topic TEXT, kind TEXT, ok INT, at TEXT DEFAULT CURRENT_TIMESTAMP)")
            con.execute("CREATE TABLE IF NOT EXISTS badges(name TEXT PRIMARY KEY, at TEXT DEFAULT CURRENT_TIMESTAMP)")
            con.execute("CREATE TABLE IF NOT EXISTS projects(topic TEXT PRIMARY KEY, files TEXT)")
            return con.execute(sql, args).fetchall()
    finally:
        con.close()

def record(topic: str, kind: str, ok: bool) -> None:
    db("INSERT INTO attempts(topic,kind,ok) VALUES(?,?,?)", (topic, kind, int(ok)))

def valid_files(files: object) -> dict:
    if not (isinstance(files, dict) and "main.py" in files and len(files) <= 10
            and all(re.fullmatch(r"[A-Za-z_]\w{0,40}\.py", n) and isinstance(c, str) for n, c in files.items())):
        raise ValueError("Use main.py plus up to 9 other .py files with simple names")
    return files

def bundle(files: dict, folder: str = "/tmp") -> str:
    """One script that recreates the project inside the sandbox and runs main.py."""
    return (f"import json,os,sys,runpy\nos.chdir({folder!r})\n"
            f"for n,c in json.loads({json.dumps(files)!r}).items():\n    open(n,'w',encoding='utf-8').write(c)\n"
            "sys.path.insert(0,os.getcwd())\nrunpy.run_path('main.py',run_name='__main__')\n")

def run_code(code: str) -> dict:
    """Run code only inside a locked-down container. There is no host fallback."""
    name = f"tutor-{uuid.uuid4().hex}"
    cmd = ["docker", "run", "--rm", "-i", "--name", name, "--pull", "never", "--network", "none",
           "--memory", "128m", "--memory-swap", "128m", "--cpus", "0.5", "--pids-limit", "64",
           "--read-only", "--tmpfs", "/tmp:size=8m", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
           "--user", "65534:65534", "--log-driver", "none", IMAGE, "python", "-I", "-u", "-"]
    try:
        p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    except FileNotFoundError:
        return {"ok": False, "output": "Code execution needs Docker. See README.", "infra": True}
    kill = lambda: subprocess.run(["docker", "kill", name], capture_output=True)
    timer = threading.Timer(TIMEOUT, kill)
    timer.start()
    try:
        p.stdin.write(code.encode()); p.stdin.close()
        out = p.stdout.read(LIMIT)
        if len(out) == LIMIT:
            kill()
        p.wait(timeout=TIMEOUT + 5)
    except (OSError, subprocess.TimeoutExpired):
        kill(); p.kill()
        return {"ok": False, "output": "Run failed. Is Docker running?", "infra": True}
    finally:
        timer.cancel()
    text = out.decode(errors="replace")
    if p.returncode in (137, -9):
        text += "\nStopped: time, memory or output limit."
    return {"ok": p.returncode == 0, "output": text, "infra": p.returncode == 125}

def limited(files: dict) -> dict:
    if not SLOTS.acquire(blocking=False):
        return {"ok": False, "output": "Two runs are already active. Try again shortly.", "infra": True}
    try:
        return run_code(bundle(files))
    finally:
        SLOTS.release()

def check(topic: str, files: dict) -> dict:
    marker = secrets.token_hex(8)
    result = limited({**files, "main.py": f"{files['main.py']}\n{L[topic][5]}\nprint('{marker}')"})
    passed = result["ok"] and marker in result["output"]
    if not result.get("infra"):
        record(topic, "code", passed)
    return {"ok": passed, "output": result["output"].replace(marker, "All checks passed.")}

def mentor(question: str, code: str, history: list) -> dict:
    """Ask Groq for Python tutoring help. The API key stays server-side."""
    key = os.environ.get("GROQ_API_KEY")
    if not key:
        return {
            "live": False,
            "text": "AI mentor is off. Set GROQ_API_KEY in Render Environment. "
                    "Lessons, quizzes and saved projects can still work."
        }

    messages = [{
        "role": "system",
        "content": (
            "You are an expert Python programming tutor. Explain concepts "
            "clearly, review code carefully, diagnose errors step by step, "
            "and encourage the student to understand rather than merely copy. "
            "Give hints before full solutions when appropriate. Adapt to the "
            "student's level and keep answers focused."
        )
    }]

    safe_history = history if isinstance(history, list) else []
    for item in safe_history[-8:]:
        if (isinstance(item, dict)
                and item.get("role") in ("user", "assistant")
                and isinstance(item.get("content"), str)
                and item["content"].strip()):
            messages.append({
                "role": item["role"],
                "content": item["content"][:6000]
            })

    messages.append({
        "role": "user",
        "content": f"{question[:4000]}\n\nMy current code:\n{code[:50000]}"
    })

    body = {
        # Llama 3.3 was deprecated in Groq in 2026; use its recommended
        # successor model unless TUTOR_MODEL overrides it.
        "model": os.environ.get("TUTOR_MODEL", "openai/gpt-oss-120b"),
        "messages": messages,
        "max_completion_tokens": 1500
    }

    req = urllib.request.Request(
        "https://api.groq.com/openai/v1/chat/completions",
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json"
        },
        method="POST"
    )

    try:
        with urllib.request.urlopen(req, timeout=60) as response:
            result = json.load(response)
        answer = result["choices"][0]["message"].get("content")
        if not isinstance(answer, str) or not answer.strip():
            raise ValueError("Groq returned an empty response")
        return {"live": True, "text": answer.strip()}
    except Exception as exc:
        # Do not expose API keys or raw provider responses to the browser.
        logging.warning("Groq mentor request failed: %s", exc)
        return {
            "live": False,
            "text": "Groq AI request failed. Check GROQ_API_KEY, TUTOR_MODEL "
                    "and the Groq account's model access, then try again."
        }

def awards() -> list:
    n, ok, code, topics = db("SELECT COUNT(*), TOTAL(ok), TOTAL(ok AND kind='code'), COUNT(DISTINCT CASE WHEN ok THEN topic END) FROM attempts")[0]
    for name, earned in [("First step", ok >= 1), ("First challenge solved", code >= 1), ("Ten challenges", code >= 10),
                         ("Explorer: 10 topics", topics >= 10), ("Century: 100 answers", n >= 100)]:
        if earned:
            db("INSERT OR IGNORE INTO badges(name) VALUES(?)", (name,))
    return db("SELECT name,at FROM badges ORDER BY at")

def start_exam() -> dict:
    """Ten questions, weighted toward unseen and weak topics."""
    acc = dict(db("SELECT topic,AVG(ok) FROM attempts GROUP BY topic"))
    picks = sorted(L, key=lambda t: random.random() + acc.get(t, 0.3))[:10]
    key = uuid.uuid4().hex
    EXAMS[key] = (time.time() + 600, picks)
    return {"id": key, "seconds": 600, "questions": [{"topic": t, "question": L[t][6], "options": L[t][7]} for t in picks]}

def grade(key: str, answers: list) -> dict:
    deadline, picks = EXAMS.pop(key, (0, []))
    if time.time() > deadline + 5 or len(answers) != len(picks):
        raise ValueError("Exam expired or invalid. Start a new one.")
    missed = []
    for topic, choice in zip(picks, answers):
        record(topic, "exam", choice == L[topic][8])
        if choice != L[topic][8]:
            missed.append(L[topic][1])
    return {"score": len(picks) - len(missed), "total": len(picks), "missed": missed}

def state() -> dict:
    lessons = [dict(id=k, level=v[0], title=v[1], text=v[2], example=v[3], task=v[4], question=v[6], options=v[7]) for k, v in L.items()]
    stats = {t: {"tries": n, "accuracy": round(100 * s / n)} for t, n, s in db("SELECT topic,COUNT(*),SUM(ok) FROM attempts GROUP BY topic")}
    history = db("SELECT topic,kind,ok,at FROM attempts ORDER BY rowid DESC LIMIT 10")
    return {"lessons": lessons, "stats": stats, "history": history,
            "badges": awards(), "projects": {t: json.loads(f) for t, f in db("SELECT topic,files FROM projects")}}

def api(path: str, d: dict) -> dict:
    code = str(d.get("code", ""))
    if path == "/api/run":
        return limited(valid_files(d.get("files")))
    if path == "/api/exam":
        return start_exam()
    if path == "/api/submit":
        if not isinstance(d.get("answers"), list):
            raise ValueError("Answers must be a list")
        return grade(str(d.get("id")), d["answers"])
    if path == "/api/mentor":
        return mentor(str(d.get("question", ""))[:4000], code, d["history"] if isinstance(d.get("history"), list) else [])
    topic = d.get("topic")
    if topic not in L:
        raise ValueError("Unknown topic")
    if path == "/api/check":
        return check(topic, valid_files(d.get("files")))
    if path == "/api/save":
        db("REPLACE INTO projects VALUES(?,?)", (topic, json.dumps(valid_files(d.get("files")))))
        return {"ok": True}
    if path == "/api/quiz":
        ok = d.get("choice") == L[topic][8]
        record(topic, "quiz", ok)
        return {"ok": ok, "answer": L[topic][7][L[topic][8]]}
    raise ValueError("Unknown action")

class Handler(BaseHTTPRequestHandler):
    server_version = "PythonTutor/2.1"

    def send(self, status: int, body: bytes, kind: str = "application/json") -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
        self.end_headers()
        if body:
            self.wfile.write(body)

    def local(self) -> bool:
        """Allow local development and the configured Render public hostname."""
        raw_host = self.headers.get("Host", "").strip().lower()
        hostname = raw_host.split(":", 1)[0].strip("[]")
        allowed = {"localhost", "127.0.0.1"}

        render_host = os.environ.get("RENDER_EXTERNAL_HOSTNAME", "").strip().lower()
        if render_host:
            allowed.add(render_host)

        for item in os.environ.get("ALLOWED_HOSTS", "").split(","):
            item = item.strip().lower()
            if item:
                allowed.add(item.split(":", 1)[0])

        return hostname in allowed

    def _host_ok(self) -> bool:
        if self.local():
            return True
        self.send(403, b'{"error":"Host not allowed"}')
        return False

    def do_HEAD(self) -> None:
        if not self._host_ok():
            return
        if self.path == "/":
            try:
                size = (ROOT / "index.html").stat().st_size
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(size))
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
            except OSError:
                self.send(500, b"")
        elif self.path == "/api/state":
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()
        else:
            self.send(404, b"")

    def do_GET(self) -> None:
        if not self._host_ok():
            return
        if self.path == "/":
            try:
                return self.send(200, (ROOT / "index.html").read_bytes(), "text/html")
            except OSError:
                return self.send(500, b'{"error":"index.html not found"}')
        if self.path == "/api/state":
            try:
                return self.send(200, json.dumps(state()).encode())
            except Exception:
                logging.exception("State request failed")
                return self.send(500, b'{"error":"Unable to load application state"}')
        self.send(404, b"{}")

    def do_POST(self) -> None:
        if not self._host_ok():
            return
        if self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower() != "application/json":
            return self.send(415, b'{"error":"Content-Type must be application/json"}')
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 100_000:
                raise ValueError("Request too large or empty")
            data = json.loads(self.rfile.read(size))
            if not isinstance(data, dict):
                raise ValueError("Expected a JSON object")
            result = api(self.path, data)
            self.send(200, json.dumps(result).encode())
        except (ValueError, json.JSONDecodeError) as exc:
            self.send(400, json.dumps({"output": str(exc), "error": str(exc)}).encode())
        except Exception:
            logging.exception("Request failed: %s", self.path)
            self.send(500, b'{"error":"Internal server error"}')

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    print(f"Python Tutor listening on 0.0.0.0:{PORT}")
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
