"""Interprocedural taint analysis for Python (single file, AST based).

How it works
------------
1. Every function gets a *summary*: which parameters flow into its return
   value, which parameters reach a sink inside it, and whether it returns
   untrusted data by itself (e.g. ``def get_name(): return request.args["n"]``).
2. Summaries are computed iteratively (fixpoint, a few rounds) so flows through
   chains of helper functions are found: ``view -> build_query -> run_sql``.
3. Each function body is walked in order. A variable is tainted when assigned
   from a source, from tainted data, or from a call that returns taint. Assigning
   a clean value (e.g. ``x = int(x)``) removes the taint. Sanitizers return clean
   values.
4. When tainted data reaches a sink argument, a finding is produced with the full
   trace: source -> assignments -> calls -> sink.

Precision trade-offs (documented, deliberate):
* branches are merged without path conditions (an ``if valid(x)`` guard does not
  clear taint; explicit sanitizers do);
* unknown functions propagate taint from their arguments (conservative);
* analysis is per file; imports across files are not followed.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass, field

from irtg.receipts.security.model import FlowStep, Language, Level, SecurityFinding
from irtg.receipts.security.taint.specs import (
    PY_ROUTE_DECORATOR,
    PY_SANITIZERS,
    PY_SINKS,
    PY_SOURCES,
    Sink,
)

Label = tuple[str, str]                 # ("source", description@line) | ("param", "<index>")
Taint = dict[Label, list[FlowStep]]

MAX_ROUNDS = 4
_SUBSCRIPT_SOURCES = ("os.environ", "sys.argv", "request.args", "request.form", "request.values",
                      "request.cookies", "request.headers", "request.files", "request.GET", "request.POST",
                      "request.COOKIES", "request.META", "request.json")


def dotted(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = dotted(node.value)
        return f"{base}.{node.attr}" if base else node.attr
    if isinstance(node, ast.Call):
        return dotted(node.func)
    if isinstance(node, ast.Subscript):
        return dotted(node.value)
    return ""


def _union(*parts: Taint) -> Taint:
    out: Taint = {}
    for part in parts:
        for label, steps in part.items():
            if label not in out or len(steps) < len(out[label]):
                out[label] = steps
    return out


def _extend(taint: Taint, step: FlowStep) -> Taint:
    return {label: [*steps, step] for label, steps in taint.items()}


@dataclass(slots=True)
class Summary:
    params: list[str]
    method: bool                                             # first param is self/cls
    returns_params: dict[int, list[FlowStep]] = field(default_factory=dict)
    returns_sources: Taint = field(default_factory=dict)
    sink_params: dict[int, list[tuple[Sink, list[FlowStep]]]] = field(default_factory=dict)

    def signature(self) -> tuple:
        return (tuple(sorted(self.returns_params)), tuple(sorted(self.returns_sources)),
                tuple(sorted((i, s.kind) for i, v in self.sink_params.items() for s, _ in v)))


class _FunctionAnalyzer:
    def __init__(self, engine: PythonTaint, fn: ast.FunctionDef | ast.AsyncFunctionDef | ast.Module,
                 summary: Summary | None) -> None:
        self.engine = engine
        self.fn = fn
        self.summary = summary
        self.env: dict[str, Taint] = {}
        self.returned: Taint = {}

    # ------------------------------------------------------------ helpers
    def step(self, node: ast.AST, note: str) -> FlowStep:
        return self.engine.step(node, note)

    def run(self) -> None:
        if isinstance(self.fn, ast.Module):
            self.block(self.fn.body)
            return
        args = [*self.fn.args.posonlyargs, *self.fn.args.args, *self.fn.args.kwonlyargs]
        is_route = any(PY_ROUTE_DECORATOR.search(dotted(d)) for d in self.fn.decorator_list)
        for i, arg in enumerate(args):
            if arg.arg in ("self", "cls"):
                continue
            if is_route:
                label = ("source", f"route parameter '{arg.arg}'@{self.fn.lineno}")
                self.env[arg.arg] = {label: [self.step(self.fn, f"source: route parameter {arg.arg}")]}
            else:
                self.env[arg.arg] = {("param", str(i)): [self.step(self.fn, f"parameter {arg.arg}")]}
        self.block(self.fn.body)

    # ------------------------------------------------------------ statements
    def block(self, body: list[ast.stmt]) -> None:
        for stmt in body:
            self.statement(stmt)

    def statement(self, stmt: ast.stmt) -> None:
        if isinstance(stmt, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            return                                       # analysed separately
        if isinstance(stmt, ast.Assign):
            value = self.expr(stmt.value)
            for target in stmt.targets:
                self.assign(target, value, stmt)
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
            self.assign(stmt.target, self.expr(stmt.value), stmt)
        elif isinstance(stmt, ast.AugAssign):
            key = dotted(stmt.target)
            added = self.expr(stmt.value)
            if added:
                self.env[key] = _union(self.env.get(key, {}), _extend(added, self.step(stmt, f"appended to {key}")))
        elif isinstance(stmt, ast.Return) and stmt.value is not None:
            self.returned = _union(self.returned, self.expr(stmt.value))
        elif isinstance(stmt, ast.Expr):
            self.expr(stmt.value)
        elif isinstance(stmt, ast.For | ast.AsyncFor):
            self.assign(stmt.target, self.expr(stmt.iter), stmt)
            self.block(stmt.body)
            self.block(stmt.orelse)
        elif isinstance(stmt, ast.While):
            self.expr(stmt.test)
            self.block(stmt.body)
            self.block(stmt.orelse)
        elif isinstance(stmt, ast.If):
            self.expr(stmt.test)
            self.block(stmt.body)
            self.block(stmt.orelse)
        elif isinstance(stmt, ast.With | ast.AsyncWith):
            for item in stmt.items:
                value = self.expr(item.context_expr)
                if item.optional_vars is not None:
                    self.assign(item.optional_vars, value, stmt)
            self.block(stmt.body)
        elif isinstance(stmt, ast.Try):
            self.block(stmt.body)
            for handler in stmt.handlers:
                self.block(handler.body)
            self.block(stmt.orelse)
            self.block(stmt.finalbody)
        elif isinstance(stmt, ast.Match):
            self.expr(stmt.subject)
            for case in stmt.cases:
                self.block(case.body)

    def assign(self, target: ast.AST, value: Taint, stmt: ast.stmt) -> None:
        if isinstance(target, ast.Tuple | ast.List):
            for elt in target.elts:
                self.assign(elt, value, stmt)
            return
        if isinstance(target, ast.Starred):
            self.assign(target.value, value, stmt)
            return
        key = dotted(target)
        if not key:
            return
        if isinstance(target, ast.Subscript):           # d["k"] = tainted taints d
            if value:
                self.env[key] = _union(self.env.get(key, {}), _extend(value, self.step(stmt, f"stored in {key}")))
            return
        self.env[key] = _extend(value, self.step(stmt, f"assigned to {key}")) if value else {}

    # ------------------------------------------------------------ expressions
    def expr(self, node: ast.AST | None) -> Taint:
        if node is None:
            return {}
        if isinstance(node, ast.Name):
            return self.env.get(node.id, {})
        if isinstance(node, ast.Attribute):
            name = dotted(node)
            if PY_SOURCES.search(name):
                return self.source(node, name)
            return self.env.get(name) or self.expr(node.value)
        if isinstance(node, ast.Subscript):
            base = dotted(node.value)
            if any(base == s or base.endswith("." + s) for s in _SUBSCRIPT_SOURCES):
                return self.source(node, base)
            return _union(self.expr(node.value), self.expr(node.slice))
        if isinstance(node, ast.Call):
            return self.call(node)
        if isinstance(node, ast.JoinedStr):
            return _union(*(self.expr(v.value) for v in node.values if isinstance(v, ast.FormattedValue)))
        if isinstance(node, ast.BinOp):
            return _union(self.expr(node.left), self.expr(node.right))
        if isinstance(node, ast.BoolOp):
            return _union(*(self.expr(v) for v in node.values))
        if isinstance(node, ast.IfExp):
            self.expr(node.test)
            return _union(self.expr(node.body), self.expr(node.orelse))
        if isinstance(node, ast.List | ast.Tuple | ast.Set):
            return _union(*(self.expr(e) for e in node.elts))
        if isinstance(node, ast.Dict):
            return _union(*(self.expr(v) for v in node.values), *(self.expr(k) for k in node.keys if k))
        if isinstance(node, ast.Starred | ast.Await | ast.FormattedValue):
            return self.expr(node.value)
        if isinstance(node, ast.ListComp | ast.SetComp | ast.GeneratorExp):
            for gen in node.generators:
                self.assign(gen.target, self.expr(gen.iter), ast.Pass(lineno=node.lineno, col_offset=0))
            return self.expr(node.elt)
        if isinstance(node, ast.DictComp):
            for gen in node.generators:
                self.assign(gen.target, self.expr(gen.iter), ast.Pass(lineno=node.lineno, col_offset=0))
            return _union(self.expr(node.key), self.expr(node.value))
        if isinstance(node, ast.NamedExpr):
            value = self.expr(node.value)
            self.assign(node.target, value, ast.Pass(lineno=node.lineno, col_offset=0))
            return value
        if isinstance(node, ast.Compare):
            for part in (node.left, *node.comparators):
                self.expr(part)
            return {}                                     # a comparison result is a bool
        return {}

    def source(self, node: ast.AST, name: str) -> Taint:
        label = ("source", f"{name}@{node.lineno}")
        return {label: [self.step(node, f"source: {name}")]}

    def call(self, node: ast.Call) -> Taint:
        name = dotted(node.func)
        arg_taints = [self.expr(a) for a in node.args]
        kw_taints = {k.arg: self.expr(k.value) for k in node.keywords}
        if PY_SOURCES.search(name):
            return self.source(node, name)
        self.check_sinks(node, name, arg_taints, kw_taints)
        if PY_SANITIZERS.search(name.split(".")[-1]) or PY_SANITIZERS.search(name):
            return {}
        short = name.split(".")[-1]
        summary = self.engine.summaries.get(short)
        if summary is not None and short != getattr(self.fn, "name", None):
            return self.through_function(node, short, summary, arg_taints)
        receiver = self.expr(node.func.value) if isinstance(node.func, ast.Attribute) else {}
        return _union(receiver, *arg_taints, *kw_taints.values())

    def through_function(self, node: ast.Call, name: str, summary: Summary, arg_taints: list[Taint]) -> Taint:
        offset = 1 if summary.method and isinstance(node.func, ast.Attribute) else 0
        result: Taint = dict(_extend(summary.returns_sources, self.step(node, f"returned by {name}()")))
        for position, taint in enumerate(arg_taints):
            index = position + offset
            if not taint:
                continue
            passed = _extend(taint, self.step(node, f"passed to {name}() as {self._param(summary, index)}"))
            if index in summary.returns_params:
                result = _union(result, _extend(passed, self.step(node, f"returned by {name}()")))
            for sink_spec, inner in summary.sink_params.get(index, []):
                self.report(sink_spec, {label: [*steps, *inner[1:]] for label, steps in passed.items()})
        return result

    @staticmethod
    def _param(summary: Summary, index: int) -> str:
        return summary.params[index] if index < len(summary.params) else f"arg {index}"

    def check_sinks(self, node: ast.Call, name: str, args: list[Taint], kwargs: dict[str | None, Taint]) -> None:
        for spec in PY_SINKS:
            if not spec.pattern.search(name):
                continue
            if spec.requires_shell and not any(
                    k.arg == "shell" and isinstance(k.value, ast.Constant) and k.value.value is True
                    for k in node.keywords):
                continue
            positions = spec.args if spec.args is not None else range(len(args))
            relevant = [args[i] for i in positions if i < len(args)]
            if not relevant and spec.args == (0,):
                relevant = [t for k, t in kwargs.items() if k not in ("shell", "timeout", "check")][:1]
            taint = _union(*relevant)
            if taint:
                self.report(spec, _extend(taint, self.step(node, f"sink: {name}()")))
            break

    def report(self, spec: Sink, taint: Taint) -> None:
        for label, steps in taint.items():
            if label[0] == "source":
                self.engine.found(spec, steps)
            elif self.summary is not None:
                index = int(label[1])
                bucket = self.summary.sink_params.setdefault(index, [])
                if not any(s.kind == spec.kind for s, _ in bucket):
                    bucket.append((spec, steps))


class PythonTaint:
    def __init__(self, source: str, path: str) -> None:
        self.source = source
        self.path = path
        self.lines = source.splitlines()
        self.tree = ast.parse(source)
        self.summaries: dict[str, Summary] = {}
        self.findings: dict[tuple, SecurityFinding] = {}

    def step(self, node: ast.AST, note: str) -> FlowStep:
        line = getattr(node, "lineno", 0) or 0
        code = self.lines[line - 1].strip()[:160] if 0 < line <= len(self.lines) else ""
        return FlowStep(line=line, code=code, note=note)

    def functions(self) -> list[ast.FunctionDef | ast.AsyncFunctionDef]:
        return [n for n in ast.walk(self.tree) if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)]

    def found(self, spec: Sink, steps: list[FlowStep]) -> None:
        sink_line = steps[-1].line
        key = (spec.kind, sink_line, steps[0].line)
        if key in self.findings and len(self.findings[key].trace) <= len(steps):
            return
        origin = steps[0].note.removeprefix("source: ")
        self.findings[key] = SecurityFinding(
            rule_id=f"taint.python.{spec.kind}", engine="taint", title=spec.title, cwe=spec.cwe,
            severity=Level(spec.severity), confidence=Level.HIGH if len(steps) <= 6 else Level.MEDIUM,
            language=Language.PYTHON, path=self.path, line=sink_line, code=steps[-1].code,
            message=f"Untrusted data from {origin} (line {steps[0].line}) reaches {steps[-1].note.removeprefix('sink: ')} "
                    f"on line {sink_line} without sanitisation.",
            fix=spec.fix, trace=list(steps))

    def analyze(self) -> list[SecurityFinding]:
        fns = self.functions()
        for fn in fns:
            args = [*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs]
            self.summaries[fn.name] = Summary(params=[a.arg for a in args],
                                              method=bool(args) and args[0].arg in ("self", "cls"))
        for _ in range(MAX_ROUNDS):
            before = {k: s.signature() for k, s in self.summaries.items()}
            for fn in fns:
                summary = self.summaries[fn.name]
                analyzer = _FunctionAnalyzer(self, fn, summary)
                analyzer.run()
                for label, steps in analyzer.returned.items():
                    if label[0] == "param":
                        summary.returns_params.setdefault(int(label[1]), steps)
                    else:
                        summary.returns_sources.setdefault(label, steps)
            _FunctionAnalyzer(self, self.tree, None).run()
            if before == {k: s.signature() for k, s in self.summaries.items()}:
                break
        return sorted(self.findings.values(), key=lambda f: (f.line, f.rule_id))


def analyze(source: str, path: str) -> list[SecurityFinding]:
    try:
        return PythonTaint(source, path).analyze()
    except (SyntaxError, RecursionError, ValueError):
        return []
