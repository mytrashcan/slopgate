#!/usr/bin/env python3
"""`scripts/metrics_report.py` 의 판정 함수 테스트.

게이트가 아니라 **도구**지만 같은 원칙이 적용된다: "측정 불가"를 "0"으로 보고하지 않는지,
그리고 '옳은 행동을 거부'하지 않는지를 고정한다. 실제 caught 한 번:
  ① 리뷰가 증거를 **재포맷**하면(`#32 head b15c466 · CI 6/6`) 원문 `EVIDENCE|` 만 찾던 검사가
     인용률을 **0%**로 보고했다 — 게이트가 옳은 행동을 거부한 형태.
  ② `session_model_usage.last_seen` 은 epoch 초(float)인데 ISO 로 비교하면 0건이 나오고
     "토큰을 안 쓴다"는 결론에 도달한다.
  ③ 생성물·락파일이 재작업률에 섞이면 모든 PR 이 '같은 파일 재수정'이 된다.

실행: /usr/local/bin/python3 tests/test_metrics.py
"""
from __future__ import annotations

import importlib.util
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SPEC = importlib.util.spec_from_file_location(
    "metrics_report", os.path.join(ROOT, "scripts", "metrics_report.py"))
assert _SPEC and _SPEC.loader, "metrics_report.py 로드 실패"
mr = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(mr)

_failures: list[str] = []
_checks = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global _checks
    _checks += 1
    if cond:
        print(f"  ok   {name}")
    else:
        _failures.append(f"{name}: {detail}")
        print(f"  FAIL {name}  {detail}")


def test_review_grounding() -> None:
    print("metrics_report (리뷰 관측 판정)")
    # 실측 표본 3종 — 전부 '증거를 본 리뷰'다. 원문 표기만 인정하면 2·3번을 놓친다.
    literal = "EVIDENCE|mytrashcan/sweeper-testbed#1|head=f2df5c1|ci=none|fail=0|files=2"
    reformatted = "#32 head b15c466 · CI 6/6 · files 18 (+583/−97)\n\nReviewed in a detached worktree..."
    prose = "Reviewed at head `9c758e3` against base `feat/offset-review-table` (`26cd172`)"
    vague = "Looks good overall. Ship it."
    for label, body in (("원문", literal), ("재포맷", reformatted),
                        ("산문", prose), ("모호", vague)):
        grounded = bool(mr.SHA_IN_REVIEW.search(body))
        check(f"{label} 표기를 {'grounded로 센다' if label != '모호' else 'grounded로 세지 않는다'}",
              grounded == (label != "모호"), body[:60])
    # 'files 18' 같은 숫자를 SHA로 오인하지 않는지
    check("7자 미만 hex 는 세지 않는다", not mr.SHA_IN_REVIEW.search("head abc · ci=3"),
          "abc")
    check("평범한 단어(deadbeef 아님)는 안 걸린다", not mr.SHA_IN_REVIEW.search("the dead code path"),
          "dead")


def test_noise_filter() -> None:
    print("metrics_report (재작업률 잡음 제외)")
    for path in ("package-lock.json", "pnpm-lock.yaml", "Cargo.lock",
                 "frontend/package-lock.json", ".venv/lib/x.py", "node_modules/a/b.js",
                 "__pycache__/x.pyc"):
        check(f"생성물/락파일 제외: {path}", bool(mr.NOISE.search(path)), path)
    for path in ("src/main.py", "docs/README.md", "app/(tabs)/index.tsx",
                 "tests/test_lock.py", "lockfile_parser.py"):
        check(f"소스는 제외하지 않는다: {path}", not mr.NOISE.search(path), path)


def test_missing_data_is_not_zero() -> None:
    print("metrics_report (측정 불가 ≠ 0)")
    # history.jsonl 이 없을 때 0건이 아니라 '측정 불가'로 답해야 한다.
    orig = mr.HISTORY
    setattr(mr, "HISTORY", mr.HOME / ".hermes" / "state" / "slopgate" / "nonexistent-history.jsonl")
    try:
        got = mr.gate_history(30)
    finally:
        setattr(mr, "HISTORY", orig)
    check("이력 파일이 없으면 status='측정 불가'", got["status"] == "측정 불가", str(got)[:200])
    check("이력이 없을 때 '무엇이 필요한지'를 말한다", bool(got.get("needed")), str(got)[:200])
    check("이력이 없으면 runs 를 0으로 단정하지 않는다", "runs" not in got, str(got)[:200])


def test_repo_discovery() -> None:
    print("metrics_report (로컬 레포 탐색)")
    repos = mr.local_repos()
    # `~/Documents` 가 없는 CI 러너에서는 빈 목록이 정답이다 — 크래시하면 안 되고,
    # 빈 목록은 '대상 없음'이므로 재작업률은 '측정 불가'로 보고된다(0으로 보고하지 않는다).
    if (mr.HOME / "Documents").is_dir():
        check("Documents 에서 GitHub 레포를 찾는다", len(repos) > 0, str(len(repos)))
        check("slopgate 자신은 포함된다", any(r.name == "slopgate" for r in repos),
              str([r.name for r in repos][:5]))
    else:
        check("Documents 가 없으면 크래시 없이 빈 목록", repos == [], str(repos))
        got = mr.rework_rate(30)
        check("모집단이 없으면 재작업률은 '측정 불가'(0이 아니다)",
              got["status"] == "측정 불가", str(got)[:200])


def main() -> int:
    test_review_grounding()
    test_noise_filter()
    test_missing_data_is_not_zero()
    test_repo_discovery()
    print()
    if _failures:
        print(f"실패 {len(_failures)}/{_checks}")
        for f in _failures:
            print(f"  - {f}")
        return 1
    print(f"통과 {_checks}/{_checks}")
    return 0


if __name__ == "__main__":
    sys.exit(main())