"""Python Tutor Pro Max: static server plus a small Groq-backed mentor endpoint.

Python code runs in the browser through Pyodide; progress stays in localStorage.
The only server feature is POST /api/mentor, which needs GROQ_API_KEY.
"""
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parent
PORT = int(os.environ.get("PORT", "8000"))
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
SYSTEM = ("You are a patient Python tutor. Explain errors step by step, review the learner's code, "
          "and give progressive hints before full answers. Keep replies concise.")
HITS: dict = {}
LOCK = threading.Lock()


def rate_limited(ip: str, limit: int = 20, window: int = 600) -> bool:
    """Protects your Groq key from abuse: 20 questions per IP per 10 minutes."""
    now = time.time()
    with LOCK:
        if len(HITS) > 5000:
            HITS.clear()
        recent = [t for t in HITS.get(ip, []) if now - t < window]
        blocked = len(recent) >= limit
        if not blocked:
            recent.append(now)
        HITS[ip] = recent
    return blocked


def mentor(question: str, code: str, history: list) -> dict:
    key = os.environ.get("GROQ_API_KEY")
    if not key:
        return {"live": False, "text": "AI mentor is off: the server has no GROQ_API_KEY."}
    past = [{"role": m["role"], "content": str(m["content"])[:6000]} for m in history[-8:]
            if isinstance(m, dict) and m.get("role") in ("user", "assistant") and m.get("content")]
    body = {"model": os.environ.get("GROQ_MODEL", "openai/gpt-oss-120b"), "max_completion_tokens": 2000,
            "messages": [{"role": "system", "content": SYSTEM}, *past,
                         {"role": "user", "content": f"{question}\n\nMy code:\n{code}"}]}
    req = urllib.request.Request(GROQ_URL, json.dumps(body).encode(), {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        # Cloudflare blocks urllib's default User-Agent with a 403; a descriptive one fixes it.
        "User-Agent": "PythonTutorPro/1.0",
    })
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            data = json.load(r)
        return {"live": True, "text": data["choices"][0]["message"]["content"] or "The model returned no text."}
    except urllib.error.HTTPError as e:
        logging.warning("Groq HTTP %s: %s", e.code, e.read(300).decode(errors="replace"))
        hint = {401: "Groq rejected the API key.", 403: "Groq's firewall blocked the request.",
                404: "Model not found. Set GROQ_MODEL to a current model ID.",
                400: "Groq rejected the request. The model name may be retired; check GROQ_MODEL.",
                429: "Groq rate limit reached. Wait a minute."}.get(e.code, f"Groq returned HTTP {e.code}.")
        return {"live": False, "text": hint}
    except (OSError, ValueError, KeyError, IndexError) as e:
        logging.warning("Mentor request failed: %s", e)
        return {"live": False, "text": "The AI request failed. Check the server log."}


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(ROOT), **kwargs)

    def do_GET(self):
        # Only the page is public, so app.py and other files in the folder are not downloadable.
        if self.path.split("?")[0] not in ("/", "/index.html"):
            return self.send_error(404)
        self.path = "/index.html"
        return super().do_GET()

    def do_POST(self):
        if self.path != "/api/mentor" or self.headers.get("Content-Type") != "application/json":
            return self.send_error(404)
        ip = (self.headers.get("X-Forwarded-For") or self.client_address[0]).split(",")[0].strip()
        try:
            size = int(self.headers.get("Content-Length", 0))
            if not 0 < size <= 100_000:
                raise ValueError
            data = json.loads(self.rfile.read(size))
            question, code = str(data["question"])[:4000], str(data.get("code", ""))[:20000]
            history = data.get("history") if isinstance(data.get("history"), list) else []
        except (ValueError, KeyError, TypeError):
            return self.reply(400, {"live": False, "text": "Bad request."})
        if rate_limited(ip):
            return self.reply(429, {"live": False, "text": "Too many questions. Try again in a few minutes."})
        self.reply(200, mentor(question, code, history))

    def reply(self, status, obj):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        super().end_headers()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"Python Tutor Pro Max running on http://0.0.0.0:{PORT}")
    server.serve_forever()