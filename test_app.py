import io, json, os, subprocess, sys, tempfile, threading, unittest, urllib.request, urllib.error
from unittest import mock
os.environ["TUTOR_DB"] = os.path.join(tempfile.mkdtemp(), "t.db")
os.environ.pop("GROQ_API_KEY", None)
import app

class AppTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.s = app.ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        threading.Thread(target=cls.s.serve_forever, daemon=True).start()
        cls.url = f"http://127.0.0.1:{cls.s.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.s.shutdown(); cls.s.server_close()

    def post(self, path, data, kind="application/json"):
        req = urllib.request.Request(self.url + path, json.dumps(data).encode(), {"Content-Type": kind})
        return json.load(urllib.request.urlopen(req))

    def test_quiz_is_recorded(self):
        self.assertTrue(self.post("/api/quiz", {"topic": "loops", "choice": 0})["ok"])
        state = json.load(urllib.request.urlopen(self.url + "/api/state"))
        self.assertEqual(state["stats"]["loops"]["accuracy"], 100)

    def test_bad_requests_rejected(self):
        for args in [("/api/quiz", {"topic": "nope"}), ("/api/run", {}, "text/plain")]:
            with self.assertRaises(urllib.error.HTTPError):
                self.post(*args)

    def test_head_health_check(self):
        req = urllib.request.Request(self.url + "/", method="HEAD")
        with urllib.request.urlopen(req) as response:
            self.assertEqual(response.status, 200)

    def test_mentor_offline_is_labelled(self):
        self.assertFalse(self.post("/api/mentor", {"question": "hi"})["live"])

    def test_curriculum_checks(self):
        for key, lesson in app.L.items():
            with self.subTest(key):
                exec(SOLUTIONS[key] + "\n" + lesson[5], {"__name__": "t"})

    def test_multi_file_project_runs(self):
        with tempfile.TemporaryDirectory() as d:
            src = app.bundle({"main.py": "import helper\nprint(helper.X)", "helper.py": "X = 41 + 1"}, d)
            out = subprocess.run([sys.executable, "-I", "-"], input=src, capture_output=True, text=True)
        self.assertEqual(out.stdout.strip(), "42", out.stderr)
        with self.assertRaises(ValueError):
            app.valid_files({"main.py": "", "../x.py": ""})

    def test_exam_and_saved_project(self):
        exam = self.post("/api/exam", {})
        answers = [app.L[q["topic"]][8] for q in exam["questions"]]
        self.assertEqual(self.post("/api/submit", {"id": exam["id"], "answers": answers})["score"], 10)
        with self.assertRaises(urllib.error.HTTPError):
            self.post("/api/submit", {"id": exam["id"], "answers": answers})
        self.post("/api/save", {"topic": "loops", "files": {"main.py": "x=1"}})
        state = app.state()
        self.assertEqual(state["projects"]["loops"]["main.py"], "x=1")
        self.assertIn("First step", [b[0] for b in state["badges"]])

    def test_mentor_sends_history(self):
        reply = io.BytesIO(b'{"choices":[{"message":{"content":"ok"}}]}')
        with mock.patch.dict(os.environ, {"GROQ_API_KEY": "test"}), \
             mock.patch("urllib.request.urlopen", return_value=reply) as u:
            self.assertEqual(
                app.mentor("q", "", [{"role": "user", "content": "before"}, "junk"]),
                {"live": True, "text": "ok"}
            )
        request = u.call_args[0][0]
        payload = json.loads(request.data)
        self.assertEqual(len(payload["messages"]), 3)  # system + history + current question
        self.assertEqual(payload["model"], "openai/gpt-oss-120b")
        self.assertEqual(request.full_url, "https://api.groq.com/openai/v1/chat/completions")

SOLUTIONS = {
 "variables": "total=21.5", "conditions": "def sign(n): return 'positive' if n>0 else 'negative' if n<0 else 'zero'",
 "loops": "def total(n): return sum(range(n+1))", "functions": "def add_item(x,items=None): return (items or [])+[x]",
 "collections": "def unique(s): return list(dict.fromkeys(s))", "exceptions": "def safe_div(a,b): return a/b if b else None",
 "generators": "def evens(n): yield from range(0,n,2)",
 "classes": "class Account:\n balance=0\n def deposit(s,x): s.balance+=x\n def withdraw(s,x):\n  if x>s.balance: raise ValueError\n  s.balance-=x",
 "strings": "def is_pal(s):\n s=s.replace(' ','').lower(); return s==s[::-1]", "operators": "def split(s): return divmod(s,60)",
 "recursion": "def flat(x): return [z for i in x for z in (flat(i) if isinstance(i,list) else [i])]",
 "comprehensions": "def squares(n): return [i*i for i in range(0,n,2)]", "decorators": "def twice(f): return lambda: [f(),f()]",
 "regex": "import re\ndef years(s): return [int(x) for x in re.findall(r'\\b\\d{4}\\b',s)]",
 "context": "class Box:\n closed=False\n def __enter__(s): return s\n def __exit__(s,*a): s.closed=True",
 "asyncio": "import asyncio\nasync def total(x): return sum(await asyncio.gather(*x))",
 "search": "def find(a,x): return a.index(x) if x in a else -1",
 "stacks": "def balanced(s):\n while '()' in s or '[]' in s: s=s.replace('()','').replace('[]','')\n return not s",
 "database": "def count(d,n): return d.execute('select count(*) from users where name=?',(n,)).fetchone()[0]",
 "security": "from hmac import compare_digest as same", "data": "from statistics import *\ndef summary(x): return mean(x),median(x)",
 "regression": "from statistics import linear_regression as L\ndef predict(a,b,x):\n m,c=L(a,b); return m*x+c",
 "automation": "from pathlib import Path\ndef by_ext(n):\n d={}\n for x in n: d.setdefault(Path(x).suffix,[]).append(x)\n return d",
}

if __name__ == "__main__":
    unittest.main()
