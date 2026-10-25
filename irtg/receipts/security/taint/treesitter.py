"""Intraprocedural taint analysis for JavaScript, TypeScript and Java (tree-sitter).

The analysis walks each function in source order, tracking which variables hold
untrusted data. Closures inherit the enclosing scope's taint, so the common
Express shape is covered::

    app.get("/u", (req, res) => {
        const id = req.query.id;                         // source
        const sql = `SELECT * FROM t WHERE id = ${id}`;  // propagated
        db.query(sql, (err, rows) => res.send(rows));    // sink
    });

Java Spring parameters annotated with @RequestParam/@PathVariable/... are
treated as sources, as are servlet getters such as request.getParameter().

Limitations: no flows across functions or files; branches are merged.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from irtg.receipts.security.languages import parser
from irtg.receipts.security.model import FlowStep, Language, Level, SecurityFinding
from irtg.receipts.security.taint import specs

Taint = dict[str, list[FlowStep]]


@dataclass(frozen=True, slots=True)
class _Grammar:
    sources: Any
    sanitizers: Any
    sinks: tuple[specs.Sink, ...]
    property_sinks: tuple[specs.Sink, ...]
    scopes: frozenset[str]
    calls: frozenset[str]
    declarators: frozenset[str]
    assignments: frozenset[str]
    source_nodes: frozenset[str]


_JS = _Grammar(
    sources=specs.JS_SOURCES, sanitizers=specs.JS_SANITIZERS, sinks=specs.JS_SINKS,
    property_sinks=specs.JS_PROPERTY_SINKS,
    scopes=frozenset({"function_declaration", "function_expression", "arrow_function", "method_definition",
                      "generator_function_declaration", "function"}),
    calls=frozenset({"call_expression", "new_expression"}),
    declarators=frozenset({"variable_declarator"}),
    assignments=frozenset({"assignment_expression", "augmented_assignment_expression"}),
    source_nodes=frozenset({"member_expression", "subscript_expression", "call_expression"}),
)
_JAVA = _Grammar(
    sources=specs.JAVA_SOURCES, sanitizers=specs.JAVA_SANITIZERS, sinks=specs.JAVA_SINKS, property_sinks=(),
    scopes=frozenset({"method_declaration", "constructor_declaration", "lambda_expression"}),
    calls=frozenset({"method_invocation", "object_creation_expression"}),
    declarators=frozenset({"variable_declarator"}),
    assignments=frozenset({"assignment_expression"}),
    source_nodes=frozenset({"method_invocation", "field_access", "array_access"}),
)
GRAMMARS = {Language.JAVASCRIPT: _JS, Language.TYPESCRIPT: _JS, Language.JAVA: _JAVA}


def _text(node: Any) -> str:
    return node.text.decode("utf-8", "replace") if node is not None else ""


def _union(*parts: Taint) -> Taint:
    out: Taint = {}
    for part in parts:
        for label, steps in part.items():
            if label not in out or len(steps) < len(out[label]):
                out[label] = steps
    return out


@dataclass(slots=True)
class _Analysis:
    language: Language
    grammar: _Grammar
    path: str
    lines: list[str]
    findings: dict[tuple, SecurityFinding] = field(default_factory=dict)

    # ------------------------------------------------------------ utilities
    def step(self, node: Any, note: str) -> FlowStep:
        line = node.start_point[0] + 1
        code = self.lines[line - 1].strip()[:160] if line <= len(self.lines) else ""
        return FlowStep(line=line, code=code, note=note)

    def callee(self, node: Any) -> str:
        if node.type == "call_expression":
            return _text(node.child_by_field_name("function"))
        if node.type == "new_expression":
            return "new " + _text(node.child_by_field_name("constructor"))
        if node.type == "method_invocation":
            obj = node.child_by_field_name("object")
            name = _text(node.child_by_field_name("name"))
            return f"{_text(obj)}.{name}" if obj is not None else name
        if node.type == "object_creation_expression":
            return "new " + _text(node.child_by_field_name("type"))
        return ""

    def arguments(self, node: Any) -> list[Any]:
        args = node.child_by_field_name("arguments")
        return [c for c in args.named_children if c.type != "comment"] if args is not None else []

    def is_sanitizer(self, node: Any) -> bool:
        return node.type in self.grammar.calls and bool(self.grammar.sanitizers.match(_text(node)))

    # ------------------------------------------------------------ taint of an expression
    def taint(self, node: Any, env: dict[str, Taint]) -> Taint:
        if node is None or self.is_sanitizer(node):
            return {}
        text = _text(node)
        if node.type in self.grammar.source_nodes and len(text) < 300:
            match = self.grammar.sources.search(text)
            if match and (node.type != "call_expression" or match.start() < len(self.callee(node)) + 1):
                return {f"{match.group(0).strip('.( ')}@{node.start_point[0] + 1}":
                        [self.step(node, f"source: {match.group(0).strip('.( ')}")]}
        if node.type in ("identifier", "shorthand_property_identifier"):
            return env.get(text, {})
        if node.type in ("member_expression", "field_access") and text in env:
            return env[text]
        if node.type in self.grammar.scopes:
            return {}
        return _union(*(self.taint(c, env) for c in node.named_children))

    # ------------------------------------------------------------ walking
    def analyze_scope(self, scope: Any, env: dict[str, Taint]) -> None:
        env = {k: list(v) if isinstance(v, list) else dict(v) for k, v in env.items()}
        if self.language is Language.JAVA and scope.type in ("method_declaration", "constructor_declaration"):
            params = scope.child_by_field_name("parameters")
            for param in params.named_children if params is not None else []:
                modifiers = next((c for c in param.children if c.type == "modifiers"), None)
                if modifiers is not None and specs.JAVA_PARAM_ANNOTATIONS.search(_text(modifiers)):
                    name = _text(param.child_by_field_name("name"))
                    env[name] = {f"@{name}@{param.start_point[0] + 1}":
                                 [self.step(param, f"source: annotated request parameter {name}")]}
        body = scope.child_by_field_name("body") if scope.type != "program" else scope
        if body is not None:
            self.visit(body, env)

    def visit(self, node: Any, env: dict[str, Taint]) -> None:
        if node.type in self.grammar.scopes:
            self.analyze_scope(node, env)
            return
        if node.type in self.grammar.declarators:
            name_node = node.child_by_field_name("name")
            value = node.child_by_field_name("value")
            if value is not None:
                self.visit(value, env)
                value_taint = self.taint(value, env)
                for ident in self.bound_names(name_node):
                    env[ident] = ({k: [*v, self.step(node, f"assigned to {ident}")] for k, v in value_taint.items()}
                                  if value_taint else {})
            return
        if node.type in self.grammar.assignments:
            left, right = node.child_by_field_name("left"), node.child_by_field_name("right")
            self.visit(right, env)
            value_taint = self.taint(right, env)
            target = _text(left)
            for spec in self.grammar.property_sinks:
                if value_taint and spec.pattern.search(target):
                    self.report(spec, {k: [*v, self.step(node, f"sink: {target} =")] for k, v in value_taint.items()})
            if node.type == "augmented_assignment_expression" or _text(node).find("+=") > 0:
                value_taint = _union(env.get(target, {}), value_taint)
            env[target] = ({k: [*v, self.step(node, f"assigned to {target}")] for k, v in value_taint.items()}
                           if value_taint else {})
            return
        if node.type in self.grammar.calls:
            self.check_call(node, env)
        for child in node.named_children:
            self.visit(child, env)

    def bound_names(self, node: Any) -> list[str]:
        if node is None:
            return []
        if node.type in ("identifier", "shorthand_property_identifier_pattern"):
            return [_text(node)]
        names: list[str] = []
        for child in node.named_children:
            if child.type == "pair_pattern":
                names += self.bound_names(child.child_by_field_name("value"))
            else:
                names += self.bound_names(child)
        return names

    def check_call(self, node: Any, env: dict[str, Taint]) -> None:
        name = self.callee(node)
        args = self.arguments(node)
        for spec in self.grammar.sinks:
            if not spec.pattern.search(name):
                continue
            positions = spec.args if spec.args is not None else range(len(args))
            taint = _union(*(self.taint(args[i], env) for i in positions if i < len(args)))
            if taint:
                self.report(spec, {k: [*v, self.step(node, f"sink: {name}()")] for k, v in taint.items()})
            return

    def report(self, spec: specs.Sink, taint: Taint) -> None:
        lang = "javascript" if self.language is Language.TYPESCRIPT else self.language.value
        for steps in taint.values():
            key = (spec.kind, steps[-1].line, steps[0].line)
            if key in self.findings:
                continue
            origin = steps[0].note.removeprefix("source: ")
            self.findings[key] = SecurityFinding(
                rule_id=f"taint.{lang}.{spec.kind}", engine="taint", title=spec.title, cwe=spec.cwe,
                severity=Level(spec.severity), confidence=Level.HIGH if len(steps) <= 5 else Level.MEDIUM,
                language=self.language, path=self.path, line=steps[-1].line, code=steps[-1].code,
                message=f"Untrusted data from {origin} (line {steps[0].line}) reaches "
                        f"{steps[-1].note.removeprefix('sink: ')} on line {steps[-1].line} without sanitisation.",
                fix=spec.fix, trace=list(steps))


def analyze(source: str, path: str, language: Language) -> list[SecurityFinding]:
    grammar = GRAMMARS.get(language)
    ts_parser = parser(language, tsx=path.endswith(".tsx")) if grammar else None
    if ts_parser is None:
        return []
    tree = ts_parser.parse(source.encode("utf-8", "replace"))
    analysis = _Analysis(language, grammar, path, source.splitlines())
    try:
        analysis.analyze_scope(tree.root_node, {})
    except RecursionError:
        return []
    return sorted(analysis.findings.values(), key=lambda f: (f.line, f.rule_id))
