"""Python Tutor: Elite Pro Max. Run: python app.py"""
import json, os, secrets, sqlite3, subprocess, threading, uuid, logging, random, re, time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from content import L

ROOT = Path(__file__).parent
DB = os.environ.get("TUTOR_DB", str(ROOT / "progress.db"))
PORT, LIMIT, TIMEOUT = 8000, 10_000, 15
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
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        return {"live": False, "text": "AI mentor is off. Set ANTHROPIC_API_KEY and restart. Lessons, code checks and quizzes work without it."}
    body = {"model": os.environ.get("TUTOR_MODEL", "claude-sonnet-5-5"), "max_tokens": 1500,
            "system": "You are a Python mentor. Explain errors step by step, review code for bugs and design, and give progressive hints before full answers. Run mock interviews or set exercises when asked.",
            "messages": [{"role": m["role"], "content": str(m["content"])[:6000]} for m in history[-8:]
                         if isinstance(m, dict) and m.get("role") in ("user", "assistant") and m.get("content")] + [{"role": "user", "content": f"{question}\n\nMy current code:\n{code}"}]}
    req = urllib.request.Request("https://api.anthropic.com/v1/messages", json.dumps(body).encode(),
        {"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            data = json.load(r)
        return {"live": True, "text": "".join(b.get("text", "") for b in data["content"])}
    except (OSError, ValueError, KeyError) as e:
        logging.warning("Mentor request failed: %s", e)
        return {"live": False, "text": "The AI request failed. Check your key, model and connection."}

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
    def send(self, status: int, body: bytes, kind: str = "application/json") -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(body)

    def local(self) -> bool:  # blocks DNS rebinding
        return self.headers.get("Host") in (f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}")

    def do_GET(self) -> None:
        if not self.local():
            return self.send(403, b"{}")
        if self.path == "/":
            return self.send(200, (ROOT / "index.html").read_bytes(), "text/html")
        if self.path == "/api/state":
            return self.send(200, json.dumps(state()).encode())
        self.send(404, b"{}")

    def do_POST(self) -> None:
        # Requiring JSON forces a CORS preflight, so other websites cannot post here.
        if not self.local() or self.headers.get("Content-Type") != "application/json":
            return self.send(403, b"{}")
        try:
            size = int(self.headers.get("Content-Length", 0))
            if not 0 < size <= 100_000:
                raise ValueError("Request too large or empty")
            data = json.loads(self.rfile.read(size))
            if not isinstance(data, dict):
                raise ValueError("Expected an object")
            self.send(200, json.dumps(api(self.path, data)).encode())
        except ValueError as e:
            self.send(400, json.dumps({"output": str(e)}).encode())

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    print(f"Open http://127.0.0.1:{PORT}")
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
