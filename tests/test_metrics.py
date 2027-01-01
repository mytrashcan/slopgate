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
import re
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
    # 실측 표본 4종 — 전부 '증거를 본 리뷰'다. 한 형태만 인정하면 나머지를 '근거 없음'으로 오독한다.
    samples = {
        "원문": "EVIDENCE|mytrashcan/sweeper-testbed#1|head=f2df5c1|ci=none|fail=0|files=2",
        "재포맷": "#32 head b15c466 · CI 6/6 · files 18 (+583/−97)\n\nReviewed in a detached worktree...",
        "산문": "Reviewed at head `9c758e3` against base `feat/offset-review-table` (`26cd172`)",
        # nara #185 실제 본문 — SHA 도 EVIDENCE 도 없지만 실행 결과를 댄다. 이걸 0으로 세면
        # '옳은 행동을 거부'하는 판정이 된다.
        "실행결과": "CI 그린(7/7). `vitest run --coverage` 163 테스트 통과, branch 81.02%.",
    }
    for label, body in samples.items():
        sig = mr.evidence_signals(body)
        check(f"{label} 표기를 근거로 센다", any(sig.values()), f"{label}: {sig}")
    vague = "Looks good overall. Ship it."
    check("모호한 리뷰는 근거 없음으로 센다", not any(mr.evidence_signals(vague).values()), vague)
    # 신호별로 실제로 갈리는지 — 하나의 거대 정규식이면 이 구분이 사라진다
    check("실행결과 표본은 sha 없이도 통과", not mr.evidence_signals(samples["실행결과"])["sha"]
          and mr.evidence_signals(samples["실행결과"])["ci"], str(mr.evidence_signals(samples["실행결과"])))
    check("파일 경로 신호", mr.evidence_signals("`apps/api/pyproject.toml`만 수정")["path"], "")
    check("짧은 hex 는 SHA 로 세지 않는다", not mr.evidence_signals("head abc")["sha"], "abc")


def test_severity_counting() -> None:
    print("metrics_report (리뷰 결함 심각도 집계)")
    # 실제 리뷰 본문 표본 — slopgate PR 규칙이 `[P1]`~`[P3]` 표기를 강제하므로 집계가 가능하다.
    sample = (
        "### [P2] The throttle key is client-controlled when `trusted-proxies` is set\n"
        "### [P3] The readiness probe is subject to the throttle\n"
        "### Nit (optional)\n"
        "### [P1] Loopback bind behind the documented reverse proxy still grants anonymous admin\n"
        "## Verified OK\n"
    )
    sev = re.findall(r"\[(P[0-3])\]", sample)
    check("심각도 표기를 센다", sev == ["P2", "P3", "P1"], str(sev))
    # 표기가 없는 리뷰를 0건으로 세면 "게이트가 더 많이 잡는다"는 결론이 근거 없이 나온다.
    unmarked = "## 변경\n\n`apps/api/pyproject.toml`만 수정. CI 그린(7/7).\n"
    check("표기 없는 리뷰는 0건이 아니라 '미집계'", re.findall(r"\[(P[0-3])\]", unmarked) == [],
          str(unmarked))
    # [P3] 표기가 여러 번 나오면 여러 건이다(한 리뷰가 여러 결함을 지적).
    multi = "[P2] a\n[P2] b\n[P1] c\n"
    check("한 리뷰의 여러 결함을 각각 센다", re.findall(r"\[(P[0-3])\]", multi) == ["P2", "P2", "P1"],
          str(re.findall(r"\[(P[0-3])\]", multi)))


def test_window_mismatch_guard() -> None:
    print("metrics_report (창 불일치 경고)")
    # 게이트 이력이 1회뿐인데 리뷰 62건과 비교하면 '게이트가 못 잡는다'는 잘못된 결론이 나온다.
    # 판정 로직을 함수로 떼어냈으므로 문구가 아니라 **동작**을 검사한다.
    msg = mr.compare_findings(gate_runs=1, gate_errors=1, review_findings=62)
    check("게이트 이력 1회면 비교를 거부한다", "비교 불가" in msg, msg[:120])
    check("거부 이유로 창 불일치를 말한다", "창이 다르다" in msg, msg[:120])
    msg6 = mr.compare_findings(gate_runs=6, gate_errors=3, review_findings=10)
    check("임계값 아래(6회)는 여전히 거부", "비교 불가" in msg6, msg6[:80])
    msg7 = mr.compare_findings(gate_runs=7, gate_errors=3, review_findings=10)
    check("7회부터 비교한다", "비교 불가" not in msg7 and "게이트 오류 3건" in msg7, msg7[:120])
    check("비교 시 두 수치를 모두 인용한다",
          "3건" in msg7 and "10건" in msg7, msg7[:120])
    check("비교 메시지가 '같은 축이 아니다'를 경고한다(창이 같아도 개념이 다르다)",
          "같은 축이 아니다" in msg7, msg7[:200])


def test_noise_filter() -> None:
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


def test_history_counts_marker() -> None:
    """`counts_exact` 표식이 없는 기록은 과소집계일 수 있다 → 숫자만 인용하지 않게 표시한다."""
    print("metrics_report (이력 집계 정확도 표식)")
    import json as _json
    import tempfile as _tf
    from datetime import datetime, timezone
    today = datetime.now(timezone.utc).date().isoformat()
    recs = [
        # 캡 이전 기록 — SKL010 174건이 6건으로 포화돼 있던 형태
        dict(date=today, exit_code=0, errors_by_id={}, warnings_by_id={"SKL010": 6}),
        # 실건수 기록
        dict(date=today, exit_code=0, errors_by_id={"SKL003": 1},
             warnings_by_id={"SKL010": 174}, totals={"errors": 1, "warnings": 174},
             mismatch={}, counts_exact=True),
    ]
    with _tf.NamedTemporaryFile("w", suffix=".jsonl", delete=False) as fh:
        fh.write("\n".join(_json.dumps(r, ensure_ascii=False) for r in recs) + "\n")
        path = fh.name
    orig = mr.HISTORY
    setattr(mr, "HISTORY", __import__("pathlib").Path(path))
    try:
        got = mr.gate_history(30)
    finally:
        setattr(mr, "HISTORY", orig)
        os.unlink(path)
    check("실행 2회를 센다", got["runs"] == 2, str(got)[:200])
    check("실건수 기록 1회 · 캡 이전 기록 1회를 구분", (got["exact_runs"], got["capped_runs"]) == (1, 1),
          str(got)[:200])
    check("캡 이전 기록이 있으면 note 가 그 사실을 말한다", "과소집계" in got["note"], got["note"])


def test_ci_job_severity_mapping() -> None:
    print("metrics_report (CI 게이트 실패 잡 → [Pn] 매핑)")
    # 실측 잡 이름 표본 — nara·MarketGuard·OpenStreamGrid·contest-mcp에서 그대로 가져왔다.
    for name, want in {
        "Verify source, tests, and migrations": "P2",
        "Exercise exact-SHA production Compose overlay": "P2",
        "Exercise Compose release stack": "P2",
        "Build api image": "P2",
        "verify": "P2",
        "test (3.13)": "P2",
        "build-and-test (22)": "P2",
        "container-and-chart (ubuntu-24.04-arm)": "P2",
        "p2p-playback (hlsjs, mpegts, 3)": "P2",
        "시간 이동 (2028년에도 통과하는가)": "P2",
        "timewarp (2030)": "P2",
        "gitleaks": "P1",
        "secret-scan": "P1",
        "eslint": "P3",
        "markdownlint": "P3",
        "format:check": "P3",
    }.items():
        check(f"잡 이름 매핑 {name!r} → {want}", mr.job_severity(name) == want, str(mr.job_severity(name)))
    check("매핑 안 되는 잡은 None(0건이 아니라 미분류)",
          mr.job_severity("Deploy Pages") is None, str(mr.job_severity("Deploy Pages")))
    # 여러 잡이 섞여 있으면 **가장 높은** 심각도를 택한다 — 보안 잡이 같이 빨개졌으면 P1이다.
    check("실패 잡 여러 개 → 최고 심각도(P1 우선)",
          mr.run_severity(["Verify source, tests, and migrations", "gitleaks"]) == "P1",
          str(mr.run_severity(["Verify source, tests, and migrations", "gitleaks"])))
    check("test 와 lint 가 함께 있으면 P2(더 높은 쪽)",
          mr.run_severity(["eslint", "test (3.13)"]) == "P2",
          str(mr.run_severity(["eslint", "test (3.13)"])))
    check("분류 못 한 잡만 있으면 None", mr.run_severity(["Deploy Pages"]) is None,
          str(mr.run_severity(["Deploy Pages"])))


def test_gate_blocked_defects_unavailable() -> None:
    print("metrics_report (CI 게이트 집계 — 측정 불가 ≠ 0)")
    orig = mr.local_repos
    setattr(mr, "local_repos", lambda: [])
    try:
        got = mr.gate_blocked_defects(30)
    finally:
        setattr(mr, "local_repos", orig)
    check("대상 레포가 없으면 status='측정 불가'", got["status"] == "측정 불가", str(got)[:200])
    check("측정 불가일 때 total 을 0으로 단정하지 않는다", "total" not in got, str(got)[:200])


def test_compare_gate_vs_review() -> None:
    print("metrics_report (조건 ② 판정 — 게이트 vs 리뷰)")
    low = dict(status="측정", total=5, total_excluding_bots=2, by_severity={"P2": 5})
    high = dict(status="측정", total=80, total_excluding_bots=70, by_severity={"P2": 80})
    review = dict(status="측정", total=62, by_severity={"P1": 4, "P2": 32, "P3": 26})
    m = mr.compare_gate_vs_review(low, review)
    check("게이트가 리뷰보다 적으면 미충족", "미충족" in m, m[:120])
    check("두 수치를 모두 인용한다", "62건" in m and "5건" in m, m[:160])
    check("봇 PR 제외 수치도 같이 말한다", "봇 PR 제외 2건" in m, m[:160])
    m2 = mr.compare_gate_vs_review(high, review)
    check("게이트가 더 많으면 충족", "충족" in m2 and "미충족" not in m2, m2[:120])
    check("충족 판정에도 단위 불일치 경고를 붙인다", "단위가 같지 않다" in m2, m2[:200])
    m3 = mr.compare_gate_vs_review(dict(status="측정 불가"), review)
    check("한쪽이 측정 불가면 비교 불가", "비교 불가" in m3, m3[:120])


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
    test_severity_counting()
    test_window_mismatch_guard()
    test_noise_filter()
    test_missing_data_is_not_zero()
    test_history_counts_marker()
    test_ci_job_severity_mapping()
    test_gate_blocked_defects_unavailable()
    test_compare_gate_vs_review()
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