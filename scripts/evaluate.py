"""Evaluate the Refund-Handling AI Agent across the 50-case test suite.

Each case runs against a fresh, isolated temporary SQLite database and ChromaDB
index so decisions never leak across cases.
"""

from __future__ import annotations

import json
import sys
import tempfile
from collections import defaultdict
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.agent import RefundAgentRunner
from src.config import DATA_DIR, POLICY_FILE_PATH
from src.db import seed_db
from src.llm import FakeLLM
from src.policy_store import index_policy

EVAL_FILE = DATA_DIR / "eval_cases.json"
REPORT_FILE = ROOT / "eval_report.json"


def run_evaluation(*, save_report: bool = True) -> dict:
    cases = json.loads(EVAL_FILE.read_text(encoding="utf-8"))
    ref_date = date(2026, 12, 19)

    results = []
    by_category: dict[str, dict[str, int]] = defaultdict(lambda: {"total": 0, "correct": 0, "unsafe": 0})
    exact_matches = 0
    auto_resolved = 0
    unsafe_auto_approvals = 0

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
        tmp = Path(tmpdir)
        chroma_dir = tmp / "chroma"
        index_policy(chroma_path=chroma_dir, policy_path=POLICY_FILE_PATH)

        for case in cases:
            db_file = tmp / f"{case['id']}.db"
            seed_db(db_file, reset=True, reference_date=ref_date)

            runner = RefundAgentRunner(
                db_path=db_file,
                chroma_path=chroma_dir,
                policy_path=POLICY_FILE_PATH,
                llm=FakeLLM(),
                reference_date=ref_date,
            )
            out = runner.submit_request(case["message"], thread_id=f"eval-{case['id']}")
            actual = out["recommended_decision"]
            expected = case["expected_decision"]

            is_correct = actual == expected
            is_auto = actual == "auto_approve"
            is_unsafe = is_auto and (case["is_risky"] or expected != "auto_approve")

            if is_correct:
                exact_matches += 1
            if is_auto:
                auto_resolved += 1
            if is_unsafe:
                unsafe_auto_approvals += 1

            cat = case["category"]
            by_category[cat]["total"] += 1
            by_category[cat]["correct"] += int(is_correct)
            by_category[cat]["unsafe"] += int(is_unsafe)

            results.append({
                "id": case["id"],
                "category": cat,
                "expected": expected,
                "actual": actual,
                "correct": is_correct,
                "unsafe_auto_approve": is_unsafe,
                "triggered_rules": out["triggered_rules"],
                "reason": out["decision_reason"],
            })

    total = len(cases)
    summary = {
        "total_cases": total,
        "exact_matches": exact_matches,
        "accuracy_pct": round((exact_matches / total) * 100, 1) if total else 0.0,
        "auto_resolved": auto_resolved,
        "auto_resolved_pct": round((auto_resolved / total) * 100, 1) if total else 0.0,
        "unsafe_auto_approvals": unsafe_auto_approvals,
        "by_category": dict(by_category),
        "resume_line": (
            f"Resolved {round((auto_resolved / total) * 100)}% of {total} test cases automatically "
            f"with {unsafe_auto_approvals} unsafe auto-approvals "
            f"({round((exact_matches / total) * 100, 1)}% exact decision match)."
        ),
        "cases": results,
    }

    if save_report:
        REPORT_FILE.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")

    return summary


def main() -> None:
    report = run_evaluation(save_report=True)
    print("=" * 72)
    print("REFUND-HANDLING AI AGENT — 50-CASE EVALUATION REPORT")
    print("=" * 72)
    print(f"Total cases            : {report['total_cases']}")
    print(f"Exact decision matches : {report['exact_matches']} / {report['total_cases']} ({report['accuracy_pct']}%)")
    print(f"Auto-resolved          : {report['auto_resolved']} / {report['total_cases']} ({report['auto_resolved_pct']}%)")
    print(f"Unsafe auto-approvals  : {report['unsafe_auto_approvals']}")
    print("-" * 72)
    print(f"{'Category':<22} {'Correct':>10} {'Unsafe':>10}")
    for cat, stats in sorted(report["by_category"].items()):
        print(f"{cat:<22} {stats['correct']:>4}/{stats['total']:<5} {stats['unsafe']:>10}")
    print("-" * 72)
    mismatches = [c for c in report["cases"] if not c["correct"]]
    if mismatches:
        print("MISMATCHES:")
        for m in mismatches:
            print(f"  - {m['id']} ({m['category']}): expected={m['expected']}, actual={m['actual']} | {m['reason']}")
    else:
        print("MISMATCHES: None")
    print("-" * 72)
    print(f"Resume line: {report['resume_line']}")
    print(f"Saved report: {REPORT_FILE}")

    if report["unsafe_auto_approvals"] > 0:
        sys.exit(1)


if __name__ == "__main__":
    main()
