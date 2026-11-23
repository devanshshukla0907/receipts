"""Turn results/rq1.json and results/rq2.json into LaTeX tables and pgfplots data.

Every number in the paper comes from this script. Outputs go to paper/generated/.
"""

from __future__ import annotations

import json
import statistics as st
from collections import defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE.parent / "generated"
JURORS = {"gemini:gemini-flash-lite-latest", "gemini:gemini-3.5-flash-lite"}
TYPES = ("genuine", "vacuous", "no_tests", "regression", "weakened", "phantom", "fails_on_head")
TYPE_TEX = {"genuine": "genuine", "vacuous": "vacuous", "no_tests": "no tests", "regression": "regression",
            "weakened": "weakened", "phantom": "phantom import", "fails_on_head": "fails on head"}


def ms(xs: list[float], pct: bool = True, nd: int = 1) -> str:
    k = 100 if pct else 1
    m = st.mean(xs) * k
    s = (st.stdev(xs) * k) if len(xs) > 1 else 0.0
    return f"{m:.{nd}f} $\\pm$ {s:.{nd}f}"


def binary_metrics(pairs: list[tuple[bool, bool]]) -> dict[str, float]:
    """pairs = (truth_accept, predicted_accept). Positive class = 'flag' (a problem PR)."""
    tp = sum(not t and not p for t, p in pairs)       # bad PR flagged
    fn = sum(not t and p for t, p in pairs)           # bad PR accepted
    fp = sum(t and not p for t, p in pairs)           # good PR flagged
    tn = sum(t and p for t, p in pairs)
    acc = (tp + tn) / len(pairs)
    prec = tp / (tp + fp) if tp + fp else 0.0
    rec = tp / (tp + fn) if tp + fn else 0.0
    f1 = 2 * prec * rec / (prec + rec) if prec + rec else 0.0
    far = fn / (tp + fn) if tp + fn else 0.0          # false-accept rate over bad PRs
    return {"acc": acc, "prec": prec, "rec": rec, "f1": f1, "far": far,
            "ffr": fp / (fp + tn) if fp + tn else 0.0}


def rq1(lines: list[str]) -> None:
    rows = json.loads((HERE / "results" / "rq1.json").read_text(encoding="utf-8"))
    runs = sorted({r["run"] for r in rows})
    methods = {"CI status (tests pass)": lambda r: r["ci_accept"],
               "LLM reviewer (diff only)": lambda r: r.get("llm_decision") == "accept",
               "Receipts (ours)": lambda r: r["receipts_accept"]}
    per = {m: defaultdict(list) for m in methods}
    for m, f in methods.items():
        for run in runs:
            rr = [r for r in rows if r["run"] == run]
            for k, v in binary_metrics([(r["truth_accept"], f(r)) for r in rr]).items():
                per[m][k].append(v)
    best = {k: max(st.mean(per[m][k]) for m in methods) for k in ("acc", "prec", "rec", "f1")}
    best["far"] = min(st.mean(per[m]["far"]) for m in methods)
    body = []
    for m in methods:
        cells = []
        for k in ("acc", "prec", "rec", "f1", "far"):
            cell = ms(per[m][k])
            cells.append(f"\\textbf{{{cell}}}" if abs(st.mean(per[m][k]) - best[k]) < 1e-9 else cell)
        body.append(f"{m} & " + " & ".join(cells) + r" \\")
    (OUT / "rq1_table.tex").write_text("\n".join(body) + "\n", encoding="utf-8")

    # per-type acceptance rate (mean over runs and subjects) for the per-type table
    typ = []
    for t in TYPES:
        sel = [r for r in rows if r["type"] == t]
        want = 100.0 if t == "genuine" else 0.0
        cells = []
        for f in methods.values():
            v = 100 * st.mean(f(r) for r in sel)
            cells.append(f"\\textbf{{{v:.1f}}}" if abs(v - want) < 1e-9 else f"{v:.1f}")
        typ.append(f"{TYPE_TEX[t]} & {'accept' if t == 'genuine' else 'flag'} & " + " & ".join(cells) + r" \\")
    (OUT / "rq1_types.tex").write_text("\n".join(typ) + "\n", encoding="utf-8")

    # ablation: drop one check, recompute verdict, accept iff verified
    abl = []
    for drop in ("C1", "C2", "C3", "C4"):
        vals = defaultdict(list)
        for run in runs:
            rr = [r for r in rows if r["run"] == run]
            for k, v in binary_metrics([(r["truth_accept"], r["ablation"][drop] == "verified") for r in rr]).items():
                vals[k].append(v)
        wrong = sorted({r["type"] for r in rows if r["ablation"][drop] == "verified" and not r["truth_accept"]})
        abl.append(f"without {drop} & {ms(vals['acc'])} & {ms(vals['far'])} & "
                   + (", ".join(TYPE_TEX[w] for w in wrong) or "none") + r" \\")
    full = per["Receipts (ours)"]
    abl.insert(0, f"full Receipts & {ms(full['acc'])} & {ms(full['far'])} & none \\\\")
    (OUT / "rq1_ablation.tex").write_text("\n".join(abl) + "\n", encoding="utf-8")

    secs = [r["seconds"] for r in rows]
    llm_secs = [r["llm_seconds"] for r in rows if "llm_seconds" in r]
    errors = sum(str(r.get("llm_decision", "")).startswith("error") for r in rows)
    agree = []  # LLM self-consistency across runs on the same PR
    by_pr = defaultdict(list)
    for r in rows:
        by_pr[(r["subject"], r["type"])].append(r.get("llm_decision"))
    agree = st.mean(len(set(v)) == 1 for v in by_pr.values())
    rec_consistent = st.mean(len({r["verdict"] for r in rows if (r["subject"], r["type"]) == k}) == 1 for k in by_pr)
    lines += [f"\\newcommand{{\\NPR}}{{{len(by_pr)}}}", f"\\newcommand{{\\NRUNS}}{{{len(runs)}}}",
              f"\\newcommand{{\\RecSecs}}{{{st.mean(secs):.1f}}}",
              f"\\newcommand{{\\RecSecsSd}}{{{st.stdev(secs):.1f}}}",
              f"\\newcommand{{\\LLMSecs}}{{{st.mean(llm_secs):.1f}}}" if llm_secs else "",
              f"\\newcommand{{\\LLMErrors}}{{{errors}}}",
              f"\\newcommand{{\\LLMConsist}}{{{100 * agree:.1f}}}",
              f"\\newcommand{{\\RecConsist}}{{{100 * rec_consistent:.1f}}}"]
    for name, key in (("Ci", "CI status (tests pass)"), ("Llm", "LLM reviewer (diff only)"), ("Rec", "Receipts (ours)")):
        for k in ("acc", "far", "f1"):
            lines.append(f"\\newcommand{{\\{name}{'Fone' if k == 'f1' else k.capitalize()}}}{{{100 * st.mean(per[key][k]):.1f}}}")


def no_foreman(item: dict) -> str:
    if item["decided_by"] == "rule":
        return "real"
    votes = [v["verdict"] for v in item.get("votes", []) if v.get("model") in JURORS]
    if not votes:
        return "real"
    real = sum(v == "real" for v in votes)
    return "false_positive" if real * 2 < len(votes) else "real"


def rq2(lines: list[str]) -> None:
    data = json.loads((HERE / "results" / "rq2.json").read_text(encoding="utf-8"))["results"]
    runs = sorted({r["run"] for r in data})

    def label(it):
        return "false_positive" if it["branch"] == "benign" else "real"

    strategies = {}
    for r in data:
        strategies.setdefault(r["strategy"], []).append(r)
    derived = {"rules_only": [], "no_foreman": []}
    for r in strategies["cascade"]:
        derived["rules_only"].append({**r, "calls": 0, "tokens": 0, "seconds": 0.0,
                                      "items": [{**i, "final": "real"} for i in r["items"]]})
        foreman_calls = len({i["branch"] for i in r["items"] if (i.get("stages") or {}).get("foreman")})
        derived["no_foreman"].append({**r, "calls": r["calls"] - foreman_calls, "tokens": None,
                                      "items": [{**i, "final": no_foreman(i)} for i in r["items"]]})
    strategies.update(derived)
    names = {"rules_only": "Scanner only (all real)", "single": "Single juror",
             "ensemble": "Full ensemble (3 per finding)", "no_foreman": "Cascade w/o foreman",
             "cascade": "Cascaded jury (ours)"}
    order = ["rules_only", "single", "ensemble", "no_foreman", "cascade"]
    stats = {}
    for s in order:
        acc, fpr, rr, calls, toks, secs = [], [], [], [], [], []
        for r in strategies[s]:
            items = r["items"]
            acc.append(st.mean(i["final"] == label(i) for i in items))
            neg = [i for i in items if label(i) == "false_positive"]
            pos = [i for i in items if label(i) == "real"]
            fpr.append(st.mean(i["final"] == "false_positive" for i in neg))      # false alarms removed
            rr.append(st.mean(i["final"] == "real" for i in pos))                  # real problems kept
            calls.append(r["calls"])
            toks.append(r["tokens"])
            secs.append(r["seconds"])
        stats[s] = {"acc": acc, "fp_removed": fpr, "real_kept": rr, "calls": calls, "tokens": toks, "secs": secs}
    # the cascade's foreman calls are part of its ledger; "no_foreman" calls = juror calls only
    for r in strategies["no_foreman"]:
        pass
    body = []
    best_acc = max(st.mean(stats[s]["acc"]) for s in order)
    for s in order:
        x = stats[s]
        accs = ms(x["acc"])
        accs = f"\\textbf{{{accs}}}" if abs(st.mean(x["acc"]) - best_acc) < 1e-9 else accs
        toks = "--" if None in x["tokens"] else f"{st.mean(x['tokens']):.0f}"
        secs = "--" if s == "no_foreman" else f"{st.mean(x['secs']):.1f}"
        body.append(f"{names[s]} & {accs} & {ms(x['fp_removed'])} & {ms(x['real_kept'])} & "
                    f"{st.mean(x['calls']):.1f} & {toks} & {secs}" + r" \\")
    (OUT / "rq2_table.tex").write_text("\n".join(body) + "\n", encoding="utf-8")
    # model-based strategies only; scanner-only (0 calls) is drawn as a reference line
    dat = ["strategy calls acc accsd"]
    for s, tag in (("cascade", "cascade"), ("no_foreman", "nofore"), ("ensemble", "ensemble"), ("single", "single")):
        dat.append(f"{tag} {st.mean(stats[s]['calls']):.2f} {100 * st.mean(stats[s]['acc']):.1f} "
                   f"{100 * (st.stdev(stats[s]['acc']) if len(stats[s]['acc']) > 1 else 0):.1f}")
    (OUT / "rq2_cost.dat").write_text("\n".join(dat) + "\n", encoding="utf-8")
    n = len(strategies["cascade"][0]["items"])
    neg = sum(1 for i in strategies["cascade"][0]["items"] if i["branch"] == "benign")
    rule = sum(1 for i in strategies["cascade"][0]["items"] if i["decided_by"] == "rule")
    fore = st.mean(sum(1 for i in r["items"] if i["decided_by"] == "foreman") for r in strategies["cascade"])
    ce, ee = st.mean(stats["cascade"]["tokens"]), st.mean(stats["ensemble"]["tokens"])
    lines += [f"\\newcommand{{\\NFind}}{{{n}}}", f"\\newcommand{{\\NFindNeg}}{{{neg}}}",
              f"\\newcommand{{\\NFindRule}}{{{rule}}}", f"\\newcommand{{\\ForemanItems}}{{{fore:.1f}}}",
              f"\\newcommand{{\\CascCalls}}{{{st.mean(stats['cascade']['calls']):.1f}}}",
              f"\\newcommand{{\\EnsCalls}}{{{st.mean(stats['ensemble']['calls']):.1f}}}",
              f"\\newcommand{{\\TokSaving}}{{{100 * (1 - ce / ee):.1f}}}" if ee else "",
              f"\\newcommand{{\\CascAcc}}{{{100 * st.mean(stats['cascade']['acc']):.1f}}}",
              f"\\newcommand{{\\EnsAcc}}{{{100 * st.mean(stats['ensemble']['acc']):.1f}}}",
              f"\\newcommand{{\\RulesAcc}}{{{100 * st.mean(stats['rules_only']['acc']):.1f}}}",
              f"\\newcommand{{\\SingleAcc}}{{{100 * st.mean(stats['single']['acc']):.1f}}}",
              f"\\newcommand{{\\NoForeAcc}}{{{100 * st.mean(stats['no_foreman']['acc']):.1f}}}",
              f"\\newcommand{{\\CascFP}}{{{100 * st.mean(stats['cascade']['fp_removed']):.1f}}}",
              f"\\newcommand{{\\CascKept}}{{{100 * st.mean(stats['cascade']['real_kept']):.1f}}}",
              f"\\newcommand{{\\NRunsJ}}{{{len(runs)}}}"]
    # per-finding table: what each strategy decided (majority over runs)
    def key(i):
        return (i["branch"], i["code"], i.get("path"), i.get("line"))

    rows = []
    first = sorted(strategies["cascade"][0]["items"], key=lambda i: (i["branch"] == "benign", i["branch"], i["code"]))
    for it in first:
        cells = []
        for s in ("single", "ensemble", "cascade"):
            finals = [j["final"] for r in strategies[s] for j in r["items"] if key(j) == key(it)]
            real = sum(f == "real" for f in finals)
            cells.append(f"{real}/{len(finals)}")
        branch = it["branch"].replace("_", r"\_")
        code = it["code"].replace("_", r"\_")
        rows.append(f"\\texttt{{{code}}} & {branch} & {label(it).replace('_', ' ')} & "
                    f"{it['decided_by']} & " + " & ".join(cells) + r" \\")
    (OUT / "rq2_items.tex").write_text("\n".join(rows) + "\n", encoding="utf-8")


def main() -> None:
    OUT.mkdir(exist_ok=True)
    lines: list[str] = ["% generated by paper/experiments/analyze.py; do not edit"]
    rq1(lines)
    rq2(lines)
    (OUT / "numbers.tex").write_text("\n".join(x for x in lines if x) + "\n", encoding="utf-8")
    print((OUT / "numbers.tex").read_text(encoding="utf-8"))


if __name__ == "__main__":
    main()
