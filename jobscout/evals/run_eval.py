"""Regression eval for the extract -> match pipeline against a hand-labeled golden set.

Run whenever EXTRACT_SYSTEM / MATCH_SYSTEM prompts change, to catch drift before it
reaches real applications. Extraction fields are graded exactly (they're objectively
checkable from the posting text); match score is graded against a hand-verified range,
since "correct" fit is inherently a judgment call.
"""
from __future__ import annotations

import json
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

from .. import analyzer
from ..config import load_cv

GOLDEN_DIR = Path(__file__).parent / "golden"
APPLY_THRESHOLD = 60


@dataclass
class CaseResult:
    id: str
    score: int
    field_checks: Dict[str, bool] = field(default_factory=dict)
    score_in_range: bool = False
    verdict_ok: bool = False

    @property
    def passed(self) -> bool:
        return all(self.field_checks.values()) and self.score_in_range and self.verdict_ok


def _verdict(score: int) -> str:
    return "apply" if score >= APPLY_THRESHOLD else "skip"


def run_eval(cv: Optional[str] = None) -> List[CaseResult]:
    cv = cv or load_cv()
    results = []
    for path in sorted(GOLDEN_DIR.glob("*.json")):
        case = json.loads(path.read_text(encoding="utf-8"))
        posting = analyzer.extract_posting(case["posting_text"], analyzer.Usage())
        match = analyzer.match_cv(posting, cv, analyzer.Usage())

        expected = case["expected"]
        checks: Dict[str, bool] = {}
        if "title_contains" in expected:
            checks["title"] = expected["title_contains"].lower() in posting.title.lower()
        if "seniority" in expected:
            checks["seniority"] = posting.seniority.lower() == expected["seniority"].lower()
        if "remote" in expected:
            checks["remote"] = posting.remote.lower() == expected["remote"].lower()

        lo, hi = expected["score_range"]
        results.append(CaseResult(
            id=case["id"],
            score=match.score,
            field_checks=checks,
            score_in_range=lo <= match.score <= hi,
            verdict_ok=_verdict(match.score) == expected["verdict_direction"],
        ))
    return results


def main(argv=None) -> int:
    results = run_eval()
    if not results:
        print("no golden fixtures found in jobscout/evals/golden/", file=sys.stderr)
        return 1

    for r in results:
        status = "PASS" if r.passed else "FAIL"
        print(f"[{status}] {r.id}  score={r.score}  fields={r.field_checks}  "
              f"in_range={r.score_in_range}  verdict_ok={r.verdict_ok}")

    total_fields = sum(len(r.field_checks) for r in results)
    passed_fields = sum(sum(r.field_checks.values()) for r in results)
    in_range = sum(r.score_in_range for r in results)
    verdict_ok = sum(r.verdict_ok for r in results)
    n_passed = sum(r.passed for r in results)

    print()
    print(f"extraction fields:      {passed_fields}/{total_fields} ({passed_fields / total_fields:.0%})")
    print(f"score in expected range: {in_range}/{len(results)} ({in_range / len(results):.0%})")
    print(f"verdict direction:      {verdict_ok}/{len(results)} ({verdict_ok / len(results):.0%})")
    print(f"\n{n_passed}/{len(results)} cases fully passed")
    return 0 if n_passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
