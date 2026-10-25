"""Data-flow (taint) engines: true positives with full traces, and no false positives on safe code."""

from __future__ import annotations

from irtg.receipts.security import scan
from irtg.receipts.security.model import Language
from irtg.receipts.security.taint import analyze

PYTHON = '''
import os, subprocess, sqlite3, shlex
from flask import request, Flask
app = Flask(__name__)

def build_query(name):
    return "SELECT * FROM users WHERE name = '%s'" % name

def run(conn, q):
    return conn.execute(q)

@app.route("/u")
def user():
    n = request.args.get("name")
    return run(sqlite3.connect("x"), build_query(n))

@app.route("/ping/<host>")
def ping(host):
    subprocess.run("ping " + host, shell=True)
    os.system("ping " + shlex.quote(host))
    count = int(request.args["c"])
    os.system(f"echo {count}")
    subprocess.run(["ping", host])

def constant():
    os.system("uptime")
'''

JAVASCRIPT = '''
app.get("/u", (req, res) => {
  const id = req.query.id;
  const sql = `SELECT * FROM users WHERE id = ${id}`;
  db.query(sql, (err, rows) => res.send(rows));
  const { host } = req.body;
  exec("ping " + host);
  exec("echo " + parseInt(req.query.n));
});
function show(el) {
  const name = new URLSearchParams(location.search).get("name");
  el.innerHTML = "<b>" + name + "</b>";
  el.textContent = name;
}
'''

JAVA = '''
@RestController
public class UserController {
    @GetMapping("/user")
    public String user(@RequestParam String name, HttpServletRequest request) throws Exception {
        String q = "SELECT * FROM users WHERE name = '" + name + "'";
        st.executeQuery(q);
        String host = request.getParameter("host");
        Runtime.getRuntime().exec("ping " + host);
        int n = Integer.parseInt(request.getParameter("n"));
        st.executeQuery("SELECT " + n);
        return "ok";
    }
}
'''


def _kinds(findings) -> set[tuple[str, int]]:  # noqa: ANN001
    return {(f.rule_id.rsplit(".", 1)[-1], f.line) for f in findings}


def test_python_interprocedural_flow_with_trace() -> None:
    found = analyze(PYTHON, "app.py", Language.PYTHON)
    assert _kinds(found) == {("sql", 10), ("command", 19)}
    sql = next(f for f in found if f.rule_id.endswith("sql"))
    notes = [s.note for s in sql.trace]
    assert notes[0].startswith("source: request.args") and "passed to build_query() as name" in notes
    assert notes[-1] == "sink: conn.execute()"


def test_python_sanitizers_and_safe_calls_are_not_flagged() -> None:
    lines = {f.line for f in analyze(PYTHON, "app.py", Language.PYTHON)}
    assert not lines & {20, 22, 23, 26}       # shlex.quote, int(), list args, constant


def test_javascript_and_typescript_flows() -> None:
    for lang, path in ((Language.JAVASCRIPT, "a.js"), (Language.TYPESCRIPT, "a.ts")):
        assert _kinds(analyze(JAVASCRIPT, path, lang)) == {("sql", 5), ("command", 7), ("xss", 12)}


def test_java_flows_including_spring_parameters() -> None:
    found = analyze(JAVA, "UserController.java", Language.JAVA)
    assert _kinds(found) == {("sql", 7), ("command", 9)}       # parseInt-sanitised query not flagged
    assert any("annotated request parameter" in f.trace[0].note for f in found)


def test_scan_only_reports_what_the_pr_introduced() -> None:
    before = "import os\ndef f(cmd):\n    os.system(cmd)\n"
    after = before + "x = eval(input())\n"
    found = scan({"a.py": (before, after, {4})})
    assert [f.line for f in found] == [4]
    assert scan({"a.py": (before, after, set())}) == []
