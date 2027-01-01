#!/usr/bin/env python3
"""지표 측정 — `docs/05-metrics.md`의 6개 지표를 결정론적으로 잰다. 모델 호출 0.

목적: 4단계(자동화)의 재검토 조건이 "리뷰가 잡는 결함 < 게이트가 잡는 결함 + revert율 낮음"인데,
그 전제가 되는 숫자가 하나도 없었다. 판단으로 채우지 않고 측정 가능한 것만 낸다.

원칙(이 스크립트가 지키는 것):
  1. **측정 불가는 '0'이 아니다.** 데이터가 없으면 그 사실과 함께 "무엇이 필요한가"를 적는다.
     (예: 게이트 적발률 — 크론이 11회 내리 'silent'였으므로 소급 측정 불가. 오늘부터 기록.)
  2. **비율은 입력 토큰 기준.** `cache_read_tokens`를 더하면 합계가 수십 배로 부풀어 역할 비중이
     왜곡된다. `estimated_cost_usd == 0.0`은 무료가 아니라 가격표 부재다.
  3. **게이트가 낸 출력과 사람이 쓴 리뷰를 구분한다.** 배선(장치가 있다)과 관측(그 장치가 산출물에
     흔적을 남겼다)은 다른 주장이다 — 인용률은 리뷰 본문에서 `EVIDENCE|` 문자열을 찾아 센다.

사용:
    python3 scripts/metrics_report.py                 # 전부
    python3 scripts/metrics_report.py --json          # 기계 판독
    python3 scripts/metrics_report.py --days 30       # 창(기본 30일)
    python3 scripts/metrics_report.py --skip-github   # 네트워크 없이(토큰·재작업률만)
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import subprocess
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

HOME = Path.home()
STATE_DB = HOME / ".hermes" / "state.db"
SLOP_STATE = HOME / ".hermes" / "state" / "slopgate"
HISTORY = SLOP_STATE / "history.jsonl"
DOCS = Path(__file__).resolve().parent.parent / "docs"

# 재작업률에서 빼야 하는 파일 — 이게 들어가면 락파일 하나 때문에 모든 PR이 '같은 파일 재수정'이 된다.
NOISE = re.compile(
    r"(^|/)(package-lock\.json|pnpm-lock\.yaml|yarn\.lock|poetry\.lock|Cargo\.lock|"
    r"uv\.lock|requirements\.txt|\.DS_Store|__pycache__/|\.venv/|node_modules/)"
)
# 지표 목표 (docs/05-metrics.md)
TARGET_VERIFY_RATIO = 0.15
# 재작업률 목표는 **revert율**에만 붙인다. '같은 파일 14일 내 재수정'은 목표가 아니라 참고치다 —
# 정상적인 반복 개발도 여기에 잡히므로(실측 40%) 강연 팀의 revert 0.5%와 같은 축이 아니다.
TARGET_REVERT_RATIO = 0.005


def sh(cmd: list[str], cwd: Path | None = None, timeout: int = 90) -> tuple[int, str]:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, cwd=str(cwd) if cwd else None,
                           timeout=timeout)
        return p.returncode, (p.stdout or "").strip()
    except (OSError, subprocess.TimeoutExpired):
        return 1, ""


# ---------------------------------------------------------------- 1. 검증 토큰 비율
def verify_token_ratio(days: int) -> dict:
    """검증 역할(`background_review`)이 쓴 입력 토큰 비중.

    `session_model_usage.last_seen`은 ISO 문자열이 아니라 **epoch 초(float)** 다.
    ISO로 비교하면 조용히 0건이 나오고 "토큰을 안 쓴다"는 결론에 도달한다(실제로 그랬다).
    """
    if not STATE_DB.exists():
        return dict(status="측정 불가", reason=f"{STATE_DB} 없음")
    since = datetime.now(timezone.utc).timestamp() - days * 86400
    con = sqlite3.connect(f"file:{STATE_DB}?mode=ro", uri=True)
    try:
        rows = con.execute(
            "SELECT CASE WHEN task='' OR task IS NULL THEN 'main' ELSE task END AS role,"
            " SUM(input_tokens), SUM(output_tokens), SUM(cache_read_tokens), COUNT(*)"
            " FROM session_model_usage WHERE last_seen >= ? GROUP BY role", (since,)
        ).fetchall()
    finally:
        con.close()
    total_in = sum(r[1] or 0 for r in rows)
    verify_in = sum(r[1] or 0 for r in rows if r[0] == "background_review")
    by_role = [dict(role=r[0], input=r[1] or 0, output=r[2] or 0, cache=r[3] or 0, calls=r[4])
               for r in sorted(rows, key=lambda x: -(x[1] or 0))]
    return dict(
        status="측정", days=days, total_input=total_in,
        verify_input=verify_in,
        ratio=(verify_in / total_in) if total_in else None,
        target=TARGET_VERIFY_RATIO,
        by_role=by_role,
        note="비율은 입력 토큰 기준(cache_read 제외). estimated_cost는 가격표 부재로 계산 불가.",
    )


# ---------------------------------------------------------------- 2. 게이트 적발 추이
def gate_history(days: int) -> dict:
    """일일 게이트가 남긴 이력을 ID별로 센다.

    실측 사고: 2026-11-26~12-06 사이 크론 11회가 전부 "silent(empty output)"였고 이력 파일이
    없었다 → 게이트가 무엇을 잡았는지 소급할 수 없다. 그래서 `history.jsonl`(오늘부터 append)를
    읽되, 파일이 없으면 **0이 아니라 '측정 불가'** 로 답한다.
    """
    if not HISTORY.exists():
        return dict(status="측정 불가",
                    reason=f"{HISTORY.name} 없음 — 게이트 실행 이력이 기록되지 않았다",
                    needed="slopgate-daily.py 가 매 실행마다 ID별 집계 1줄을 append 해야 한다",
                    fixable_retroactively=False)
    cut = (datetime.now(timezone.utc) - timedelta(days=days)).date().isoformat()
    errs, warns, runs = defaultdict(int), defaultdict(int), 0
    # `counts_exact` 표식이 없는 기록은 2026-12-26 이전 기록이다 — 그때 집계는 출력 줄을 그대로
    # 세서 `…외 N건`으로 접힌 SKL010(174건)을 6건(포화값)으로, `MEMORY.md:`를 MEM 프리픽스로 잡아
    # MEM004를 2배로 남겼다. 다발 ID가 없는 날은 값이 같지만, 다발 ID가 있는 날은 과소집계다 →
    # 숫자를 그대로 인용하기 전에 `capped_runs`를 같이 읽어야 한다.
    exact_runs = capped_runs = mismatched_runs = 0
    for line in HISTORY.read_text(encoding="utf-8").splitlines():
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if rec.get("date", "") < cut:
            continue
        runs += 1
        if rec.get("counts_exact"):
            exact_runs += 1
        else:
            capped_runs += 1
        if rec.get("mismatch"):
            mismatched_runs += 1
        for k, v in (rec.get("errors_by_id") or {}).items():
            errs[k] += v
        for k, v in (rec.get("warnings_by_id") or {}).items():
            warns[k] += v
    return dict(status="측정", days=days, runs=runs, exact_runs=exact_runs,
                capped_runs=capped_runs, mismatched_runs=mismatched_runs,
                errors_by_id=dict(sorted(errs.items())), warnings_by_id=dict(sorted(warns.items())),
                note="적발→수정률은 다음 회차에 사라진 항목 수로 근사한다(위반이 실제로 고쳐졌는지). "
                     "capped_runs>0이면 그 기록은 다발 ID가 과소집계(포화)일 수 있다.")


# ---------------------------------------------------------------- 3. 재작업률
def local_repos() -> list[Path]:
    """GitHub 원격이 있고 git 이력이 있는 로컬 레포.

    `~/Documents` 가 없는 환경(CI 러너)에서 **빈 목록**을 돌려준다 — 크래시가 아니라 '대상 없음'이다.
    그 구분은 호출자가 `status='측정 불가'` 로 처리한다(0으로 보고하지 않는다).
    """
    out = []
    root = HOME / "Documents"
    if not root.is_dir():
        return out
    for d in sorted(root.iterdir()):
        if not (d / ".git").exists():
            continue
        code, remote = sh(["git", "remote", "-v"], cwd=d)
        if code != 0 or "github.com" not in remote:
            continue
        out.append(d)
    return out


def rework_rate(days: int) -> dict:
    """같은 파일을 2주 안에 다시 건드린 비율 + revert 커밋 수.

    두 축을 함께 본다 — 앞은 '고친 걸 또 고쳤다'(설계·요구 변동), 뒤는 '되돌렸다'(명백한 실패).
    revert는 커밋 제목 `Revert`와 squash-merge 제목 `Revert "…"` 둘 다 센다.
    """
    since = f"{days} days ago"
    per_repo = []
    for repo in local_repos():
        code, log = sh(["git", "log", f"--since={since}",
                        "--pretty=@@%H|%ad|%s", "--date=short", "--name-only"], cwd=repo, timeout=180)
        if code != 0 or not log:
            continue
        touches = defaultdict(list)   # path -> [(date, sha)]
        commits: list[tuple[str, str, str]] = []
        cur_date, cur_sha = "", ""
        for line in log.splitlines():
            if line.startswith("@@"):
                # 형식: @@<sha>|<date>|<subject>. subject 에 '|' 가 들어갈 수 있으므로 maxsplit=2.
                tag, cur_date, subject = line[2:].split("|", 2)
                cur_sha = tag
                commits.append((cur_sha, cur_date, subject))
                continue
            path = line.strip()
            if not path or NOISE.search(path):
                continue
            touches[path].append((cur_date, cur_sha))
        # 2주 안에 같은 파일을 2회 이상 건드린 파일
        reworked = 0
        for path, hits in touches.items():
            if len(hits) < 2:
                continue
            dates = sorted({datetime.fromisoformat(d) for d, _ in hits})
            if (dates[-1] - dates[0]) <= timedelta(days=14):
                reworked += 1
        reverts = [c for c in commits if c[2].startswith("Revert") or c[2].startswith("revert")]
        per_repo.append(dict(repo=repo.name, commits=len(commits), files=len(touches),
                             reworked_files=reworked, reverts=len(reverts),
                             revert_subjects=[c[2][:80] for c in reverts[:5]]))
    total_files = sum(r["files"] for r in per_repo)
    total_reworked = sum(r["reworked_files"] for r in per_repo)
    total_commits = sum(r["commits"] for r in per_repo)
    total_reverts = sum(r["reverts"] for r in per_repo)
    return dict(status="측정" if per_repo else "측정 불가", days=days,
                rework_ratio=(total_reworked / total_files) if total_files else None,
                revert_ratio=(total_reverts / total_commits) if total_commits else None,
                target_revert=TARGET_REVERT_RATIO,
                totals=dict(commits=total_commits, files=total_files,
                            reworked=total_reworked, reverts=total_reverts),
                per_repo=per_repo,
                note="'재수정' = 14일 안에 같은 파일을 2회 이상 수정(락·생성물 제외). 참고치이며 목표가 아니다. "
                     "목표는 revert율(강연 팀 0.5%)에만 건다.")


# ---------------------------------------------------------------- 4. 리뷰 관측 (배선 vs 관측)
# 리뷰가 증거를 대는 형태는 **하나가 아니다**. 실측 표본(2026-12-06):
#   `EVIDENCE|mytrashcan/sweeper-testbed#1|head=f2df5c1|ci=none|...`   ← 게이트 원문 그대로
#   `#32 head b15c466 · CI 6/6 · files 18 (+583/−97)`                   ← 재포맷
#   `Reviewed at head \`9c758e3\` against base ...`                      ← 산문에 head SHA
#   `CI 그린(7/7) ... \`vitest run --coverage\` 163 테스트 통과, branch 81.02%`  ← 실행 결과
# SHA만 세면 **마지막 형태를 놓친다**(실제로 nara의 #181~#186이 그렇게 0으로 집계됐다 —
# 그 리뷰들은 SHA 대신 실행한 명령과 결과 수치를 댔고, 오히려 더 강한 근거였다).
# 그래서 '근거'를 다섯 신호의 합집합으로 정의한다. 어느 하나도 '결함 0건'을 뜻하지 않으므로
# 이름을 `grounded`(특정 산출물에 결속)로 두고, '품질 점수'로 읽지 않는다.
SHA_SIGNAL = re.compile(r"\b[0-9a-f]{7,40}\b")
PATH_SIGNAL = re.compile(r"`[^`\s]*\.(?:toml|lock|py|ts|tsx|js|json|yml|yaml|md|go|rs|java|kt)`")
CMD_SIGNAL = re.compile(r"`[^`\s]*\b(?:pytest|vitest|npm|pnpm|yarn|gradlew|mvn|cargo|go test|jest|ruff|eslint)\b[^`]*`")
CI_SIGNAL = re.compile(r"\bCI\b[^.\n]{0,25}(?:그린|green|통과|pass|\d+\s*/\s*\d+)", re.I)
COUNT_SIGNAL = re.compile(r"\d+\s*(?:테스트|tests?)\b[^.\n]{0,20}(?:통과|pass)", re.I)


def evidence_signals(body: str) -> dict:
    """리뷰 본문에서 '검증 근거'의 종류를 센다. 하나라도 있으면 검증 산출물을 본 리뷰다."""
    return dict(
        sha=bool(SHA_SIGNAL.search(body)),
        path=bool(PATH_SIGNAL.search(body)),
        command=bool(CMD_SIGNAL.search(body)),
        ci=bool(CI_SIGNAL.search(body)),
        test_count=bool(COUNT_SIGNAL.search(body)),
    )


def review_observation(days: int) -> dict:
    """리뷰가 게이트 증거를 **실제로 인용했는가**.

    이건 2단계의 '판단 대신 증거' 장치가 실제로 작동하는지를 보는 유일한 지표다.
    게이트가 `EVIDENCE|` 줄을 출력하는 것(배선)과 리뷰 본문에 그 줄이 있는 것(관측)은 다른 사실이다.
    그래서 두 수치를 따로 낸다 — `literal`(원문 인용) / `grounded`(특정 head SHA에 결속). 후자가 의미다.
    """
    repos = local_repos()
    since = (datetime.now(timezone.utc) - timedelta(days=days)).date().isoformat()
    per_repo, missing = [], []
    signal_totals: dict[str, int] = {}
    for repo in repos:
        code, ns = sh(["gh", "repo", "view", "--json", "nameWithOwner",
                       "--jq", ".nameWithOwner"], cwd=repo)
        if code != 0 or not ns:
            missing.append(repo.name)
            continue
        code, pjs = sh(["gh", "pr", "list", "--state", "merged", "--limit", "100",
                        "--json", "number,title,mergedAt"], cwd=repo, timeout=180)
        if code != 0:
            missing.append(repo.name)
            continue
        try:
            prs = [p for p in json.loads(pjs) if (p.get("mergedAt") or "")[:10] >= since]
        except json.JSONDecodeError:
            missing.append(repo.name)
            continue
        reviewed = literal = grounded = 0
        for pr in prs:
            c, js = sh(["gh", "api", f"repos/{ns}/pulls/{pr['number']}/reviews",
                        "--jq", ".[] | select(.body|test(\"Reviewed by Hermes\")) | .body"],
                       timeout=90)
            if c != 0 or not js.strip():
                continue
            reviewed += 1
            if "EVIDENCE|" in js:
                literal += 1
            sig = evidence_signals(js)
            if any(sig.values()):
                grounded += 1
            for k, v in sig.items():
                signal_totals[k] = signal_totals.get(k, 0) + int(v)
        if prs:
            per_repo.append(dict(repo=repo.name, merged_prs=len(prs),
                                 hermes_reviews=reviewed, evidence_literal=literal,
                                 evidence_grounded=grounded))
    total_prs = sum(r["merged_prs"] for r in per_repo)
    total_rev = sum(r["hermes_reviews"] for r in per_repo)
    total_lit = sum(r["evidence_literal"] for r in per_repo)
    total_gnd = sum(r["evidence_grounded"] for r in per_repo)
    return dict(status="측정" if per_repo else "측정 불가", days=days,
                merged_prs=total_prs, hermes_reviews=total_rev,
                evidence_literal=total_lit, evidence_grounded=total_gnd,
                literal_rate=(total_lit / total_rev) if total_rev else None,
                grounded_rate=(total_gnd / total_rev) if total_rev else None,
                signal_counts=dict(sorted(signal_totals.items())),
                per_repo=per_repo, skipped=missing,
                note="grounded = 검증 근거(SHA·파일경로·실행명령·CI결과·테스트수) 중 하나라도 본문에 있는 비율. "
                     "literal = 게이트 EVIDENCE 원문 그대로. 어느 쪽도 '결함 0건'을 뜻하지 않는다. "
                     "결함 분류(리뷰가 잡은 결함 vs 게이트가 잡은 결함)는 판단이 필요해 자동화하지 않았다.")


def review_findings(days: int) -> dict:
    """리뷰가 **실제로 지적한 결함 수**를 심각도별로 센다.

    `review_observation`은 '근거를 봤다'만 본다. 이 함수는 그 리뷰가 무엇을 찾아냈는지를 본다 —
    4단계 조건 ②(리뷰가 잡는 결함 < 게이트가 잡는 결함)의 앞쪽 항이다.

    판정은 리뷰 본문의 `[P1]`/`[P2]`/`[P3]` 표기다. 이 표기는 slopgate의 PR 규칙이 만든
    우선순위 체계이므로 **리뷰어가 이미 아니라도 게이트도 같은 축으로 셀 수 있다** — 그래서
    '분류가 판단'이 아니라 '표기 집계'가 된다. 표기가 없는 결함(서술형)은 세지 않는다:
    못 세는 것이지 0인 것이 아니다.
    """
    SEV = re.compile(r"\[(P[0-3])\]")
    repos = local_repos()
    since = (datetime.now(timezone.utc) - timedelta(days=days)).date().isoformat()
    per_repo, missing = [], []
    totals: dict[str, int] = {}
    for repo in repos:
        code, ns = sh(["gh", "repo", "view", "--json", "nameWithOwner",
                       "--jq", ".nameWithOwner"], cwd=repo)
        if code != 0 or not ns:
            missing.append(repo.name)
            continue
        code, pjs = sh(["gh", "pr", "list", "--state", "merged", "--limit", "60",
                        "--json", "number,mergedAt"], cwd=repo, timeout=180)
        if code != 0:
            missing.append(repo.name)
            continue
        try:
            prs = [p for p in json.loads(pjs) if (p.get("mergedAt") or "")[:10] >= since]
        except json.JSONDecodeError:
            missing.append(repo.name)
            continue
        sev: dict[str, int] = {}
        for pr in prs:
            c, body = sh(["gh", "api", f"repos/{ns}/pulls/{pr['number']}/reviews",
                          "--jq", ".[] | select(.body|test(\"Reviewed by Hermes\")) | .body"],
                         timeout=90)
            if c != 0 or not body.strip():
                continue
            for s in SEV.findall(body):
                sev[s] = sev.get(s, 0) + 1
        if sev:
            per_repo.append(dict(repo=repo.name, **dict(sorted(sev.items()))))
            for k, v in sev.items():
                totals[k] = totals.get(k, 0) + v
    return dict(status="측정" if per_repo else "측정 불가", days=days,
                by_severity=dict(sorted(totals.items())),
                total=sum(totals.values()),
                repositories=len(per_repo), per_repo=per_repo, skipped=missing,
                note="리뷰 본문의 `[Pn]` 표기 집계. 표기 없는 서술형 결함은 세지 않는다(0이 아니라 미집계).")


def compare_findings(gate_runs: int, gate_errors: int, review_findings: int) -> str:
    """리뷰 결함 수와 게이트 적발 수를 비교할 수 있는지 판정한다.

    창을 맞추지 않고 비교하면 **'게이트가 못 잡는다'는 잘못된 결론**이 나온다 — 게이트 이력은
    하루 1회 크론이라 며칠 치뿐인데 리뷰 집계는 개월 단위다(실측: 이력 1회 vs 리뷰 62건).
    하루 1회 크론 기준 7회(1주)를 최소 창으로 둔다.
    """
    if gate_runs < 7:
        return (f"**비교 불가**: 게이트 이력이 {gate_runs}회뿐이다(하루 1회). "
                f"7회 이상 쌓여야 리뷰(개월 단위 집계)와 같은 기간이 된다. "
                f"지금 게이트 오류 {gate_errors}건 vs 리뷰 {review_findings}건을 비교하면 "
                f"'게이트가 못 잡는다'는 잘못된 결론이 나온다 — 창이 다르다.")
    return (f"같은 기간 비교: 게이트 오류 {gate_errors}건 vs 리뷰 {review_findings}건 — "
            f"단, 게이트 오류는 **Hermes 위생 게이트**(SKL/MEM/CRN/RT) 실패이고 리뷰 결함은 "
            f"**코드 결함**이라 같은 축이 아니다. 조건 ② 판정에는 프로젝트 CI 게이트가 막은 "
            f"코드 결함 수가 필요하다 — 아래 `compare_gate_vs_review`(CI 게이트 축)로 따로 비교한다.")


# ---------------------------------------------------------------- 4c. CI 게이트가 막은 코드 결함
# 4단계 조건 ②의 **뒤쪽 항**이다. 리뷰 결함은 `[Pn]` 표기로 셀 수 있고(위 함수), 게이트가 막은
# 결함은 **프로젝트 레포의 PR CI 실패**로 셀 수 있다. 다만 CI에는 심각도 표기가 없으므로
# **실패한 잡 이름**을 기계적으로 P1/P2/P3에 매핑한다 — 리뷰어가 매기는 [Pn]과 의미가 똑같지
# 않고, 이 표 자체가 정책이다(바꾸면 수치가 바뀐다). 매핑 순서는 P1 → P3 → P2다(P1이 가장 위,
# `Verify …, gitleaks`처럼 둘이 섞인 이름은 더 높은 심각도를 택한다).
SEV_PATTERNS = (
    ("P1", re.compile(r"(?i)\b(gitleaks|secret|security|trivy|audit|sast|vuln)\b")),
    ("P2", re.compile(r"(?i)\b(test|tests|verify|build|compile|mypy|typecheck|type.?check|"
                      r"migration|migrations|compose|exercise|image|container|chart|playback|"
                      r"timewarp)\b|시간\s*이동")),
    # lint 계열은 `markdownlint`·`stylelint`처럼 합성어로도 온다 — 끝 경계를 걸지 않는다.
    ("P3", re.compile(r"(?i)\b(lint|eslint|ruff|flake8|prettier|format|markdown|docs?|style)")),
)
SEV_RANK = {"P1": 0, "P2": 1, "P3": 2}
# GitHub Actions의 결제/러너 부재 실패는 1~9초에 떨어진다 — 코드 결함이 아니라 인프라다.
# 이걸 결함으로 세면 게이트가 "많이 잡는다"로 보이는 착시가 생긴다.
INSTANT_FAIL_SECONDS = 10


def job_severity(name: str) -> str | None:
    """실패한 잡 이름 → P1/P2/P3. 어느 패턴에도 안 걸리면 None(분류 불가는 0건이 아니다)."""
    for sev, pat in SEV_PATTERNS:
        if pat.search(name or ""):
            return sev
    return None


def run_severity(failed_jobs: list[str]) -> str | None:
    """한 실행에서 실패한 잡들 중 가장 높은 심각도. 하나도 분류되지 않으면 None."""
    sevs = [s for s in (job_severity(n) for n in failed_jobs) if s]
    if not sevs:
        return None
    return min(sevs, key=lambda s: SEV_RANK[s])


def _since(days: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).date().isoformat()


def _iso_secs(a: str, b: str) -> float | None:
    try:
        return (datetime.fromisoformat(b.replace("Z", "+00:00"))
                - datetime.fromisoformat(a.replace("Z", "+00:00"))).total_seconds()
    except (AttributeError, ValueError):
        return None


def gate_blocked_defects(days: int) -> dict:
    """프로젝트 레포 PR의 CI 게이트가 **막은** 결함을 심각도별로 센다.

    단위 = 실패한 워크플로 실행 1회(그 PR 커밋을 머지할 수 없게 막은 사건). 한 실행이 여러 잡에서
    실패하면 가장 높은 심각도 하나로 접는다 — 그래서 이 수치는 결함 건수의 **하한**이고,
    리뷰의 `[Pn]` 건별 집계와 단위가 완전히 같지는 않다(문서에 명시).
    봇 PR(주로 dependabot)은 `by_actor.bot`으로 따로 셀 수 있다 — 리뷰가 그 PR들을 보지 않으므로
    비교에서 빼고도 본다.
    """
    repos = local_repos()
    since = _since(days)
    per_repo, missing = [], []
    tot: dict[str, int] = {}
    bot_tot: dict[str, int] = {}
    author_tot: dict[str, int] = {}
    infra = unclassified = 0
    for repo in repos:
        code, ns = sh(["gh", "repo", "view", "--json", "nameWithOwner",
                       "--jq", ".nameWithOwner"], cwd=repo)
        if code != 0 or not ns:
            missing.append(repo.name)
            continue
        code, out = sh(["gh", "api",
                        f"repos/{ns}/actions/runs?event=pull_request&created=>={since}&per_page=100",
                        "--paginate",
                        "--jq", '.workflow_runs[] | {id, name, conclusion, created_at, updated_at, '
                                'actor: (.actor.login // "")}'], cwd=repo, timeout=240)
        if code != 0:
            missing.append(repo.name)
            continue
        runs = []
        for line in out.splitlines():
            try:
                runs.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        failed = [r for r in runs if r.get("conclusion") == "failure"]
        counts: dict[str, int] = {}
        r_infra = r_unknown = 0
        for r in failed:
            dur = _iso_secs(r.get("created_at", ""), r.get("updated_at", ""))
            if dur is not None and dur < INSTANT_FAIL_SECONDS:
                infra += 1
                r_infra += 1
                continue
            c, jout = sh(["gh", "api", f"repos/{ns}/actions/runs/{r['id']}/jobs?per_page=100",
                          "--jq", '.jobs[] | select(.conclusion=="failure") | .name'],
                         cwd=repo, timeout=90)
            if c != 0:
                missing.append(f"{repo.name}#run{r['id']}")
                continue
            bad = [l for l in (jout or "").splitlines() if l.strip()]
            if not bad:
                # 실패 잡이 조회되지 않는다 = 러너/워크플로 자체 문제(취소·타임아웃 포함).
                infra += 1
                r_infra += 1
                continue
            sev = run_severity(bad)
            if sev is None:
                unclassified += 1
                r_unknown += 1
                continue
            counts[sev] = counts.get(sev, 0) + 1
            tot[sev] = tot.get(sev, 0) + 1
            bucket = bot_tot if (r.get("actor") or "").endswith("[bot]") else author_tot
            bucket[sev] = bucket.get(sev, 0) + 1
        per_repo.append(dict(repo=repo.name, failed_runs=len(failed),
                             by_severity=dict(sorted(counts.items())),
                             infra=r_infra, unclassified=r_unknown))
    if not per_repo:
        return dict(status="측정 불가", days=days, reason="대상 레포 없음 또는 조회 실패",
                    skipped=missing)
    total = sum(tot.values())
    bot_total = sum(bot_tot.values())
    return dict(status="측정", days=days,
                by_severity=dict(sorted(tot.items())), total=total,
                by_actor=dict(bot=dict(sorted(bot_tot.items())), author=dict(sorted(author_tot.items()))),
                total_excluding_bots=total - bot_total,
                infra=infra, unclassified=unclassified,
                per_repo=per_repo, skipped=missing,
                note="단위 = 실패한 워크플로 실행 1회(실패 잡 중 최고 심각도). 심각도는 잡 이름을 "
                     "P1(보안)/P3(lint·format)/P2(test·build·verify)로 기계 매핑한 정책값이다. "
                     "즉시 실패(<10초)·실패 잡 없음은 infra로 빼고, 분류 못 한 잡은 unclassified다"
                     "(0이 아니라 미집계). 봇 PR(dependabot 등)은 by_actor.bot으로 분리된다.")


def compare_gate_vs_review(gate: dict, review: dict) -> str:
    """4단계 조건 ② — 리뷰가 잡은 결함 < CI 게이트가 막은 결함 (같은 창·같은 레포)."""
    if gate.get("status") != "측정" or review.get("status") != "측정":
        return (f"**비교 불가**: 게이트 {gate.get('status')} · 리뷰 {review.get('status')} — "
                f"한쪽이 측정되지 않으면 조건 ②를 판정하지 않는다.")
    g, r = gate.get("total", 0), review.get("total", 0)
    head = (f"같은 기간 비교: 리뷰 결함 {r}건 vs CI 게이트가 막은 결함 {g}건"
            f"(봇 PR 제외 {gate.get('total_excluding_bots', g)}건)")
    if g <= r:
        return (head + f" — 조건 ② **미충족** (게이트가 리뷰보다 많이 막아야 한다). "
                      f"봇 PR을 빼면 격차가 더 커진다.")
    return (head + f" — 조건 ② **충족**: 게이트가 리뷰보다 많이 막았다. 단 게이트 단위는 "
                  f"실패한 실행 1회(하한), 리뷰 단위는 `[Pn]` 표기 1건이라 단위가 같지 않다.")


# ---------------------------------------------------------------- 5·6. 참조 값
def reference_metrics() -> dict:
    """인덱스 비용(SKL020)과 오탐률의 현재 상태."""
    code, out = sh(["/usr/local/bin/python3", str(DOCS.parent / "gates" / "skill_lint.py"), "--json"],
                   timeout=180)
    idx = None
    if code == 0 and out:
        try:
            idx = json.loads(out)["summary"]
        except (json.JSONDecodeError, KeyError):
            idx = None
    return dict(
        index=idx,
        false_positive_rate=dict(
            status="측정 불가",
            reason="경고별 처리 판정(fixed/allowlisted/false-positive) 태그가 기록되지 않는다",
            needed="게이트 경고를 닫을 때 사유를 남기는 절차(수동 1회/주) 또는 --overlap-allow 같은 "
                   "예외 파일에 '왜'를 적는 규율",
        ),
    )


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--skip-github", action="store_true", help="gh 호출 생략(오프라인/빠른 확인)")
    args = ap.parse_args()

    rep = dict(generated_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
               window_days=args.days,
               verify_tokens=verify_token_ratio(args.days),
               gate_history=gate_history(args.days),
               rework=rework_rate(args.days),
               review=dict(status="생략", reason="--skip-github") if args.skip_github
               else review_observation(args.days),
               review_findings=dict(status="생략", reason="--skip-github") if args.skip_github
               else review_findings(args.days),
               ci_gate_blocked=dict(status="생략", reason="--skip-github") if args.skip_github
               else gate_blocked_defects(args.days),
               reference=reference_metrics())

    if args.json:
        print(json.dumps(rep, ensure_ascii=False, indent=2))
        return 0

    def pct(v, digits=1):
        return "측정 불가" if v is None else f"{v * 100:.{digits}f}%"

    print(f"# 지표 리포트 (최근 {args.days}일)\n")

    v = rep["verify_tokens"]
    print("## 1. 검증 토큰 비율")
    if v["status"] == "측정":
        print(f"- {pct(v['ratio'])} (목표 {pct(v['target'], 0)}) · 입력 {v['total_input']:,} 중 "
              f"background_review {v['verify_input']:,}")
        for r in v["by_role"][:5]:
            share = (r["input"] / v["total_input"] * 100) if v["total_input"] else 0
            print(f"  - {r['role']:<22} 호출 {r['calls']:>5} · 입력 {r['input']:>12,} ({share:4.1f}%)")
    else:
        print(f"- 측정 불가 — {v.get('reason')}")

    print("\n## 2. 게이트 적발")
    g = rep["gate_history"]
    if g["status"] == "측정":
        print(f"- 최근 {args.days}일 실행 {g['runs']}회 "
              f"(실건수 기록 {g['exact_runs']}회 · 캡 이전 기록 {g['capped_runs']}회)")
        if g["capped_runs"]:
            print("  - 캡 이전 기록은 다발 ID(SKL010 등)가 **과소집계일 수 있다** — 실제 건수는 게이트 출력으로 대조.")
        if g.get("mismatched_runs"):
            print(f"  - 총계 불일치 기록 {g['mismatched_runs']}회 — ID별 합과 게이트 요약의 총계가 다르다.")
        if g["errors_by_id"]:
            print(f"  - 오류: {', '.join(f'{k}×{n}' for k, n in g['errors_by_id'].items())}")
        if g["warnings_by_id"]:
            print(f"  - 경고: {', '.join(f'{k}×{n}' for k, n in list(g['warnings_by_id'].items())[:8])}")
    else:
        print(f"- 측정 불가 — {g['reason']}")
        print(f"  - 필요한 것: {g['needed']}")

    print("\n## 3. 재작업률")
    r = rep["rework"]
    if r["status"] == "측정":
        t = r["totals"]
        print(f"- Revert 커밋: {t['reverts']}/{t['commits']} 커밋 ({pct(r['revert_ratio'])}) "
              f"— 목표 {pct(r['target_revert'], 1)} 이하")
        print(f"- 참고: 같은 파일 14일 내 재수정 {pct(r['rework_ratio'])} "
              f"({t['reworked']}/{t['files']} 파일) — 반복 개발이 정상적으로 잡히므로 목표가 아니다")
        for x in r["per_repo"]:
            if x["reworked_files"] or x["reverts"]:
                print(f"  - {x['repo']:<24} 커밋 {x['commits']:>4} · 재수정 {x['reworked_files']:>3} · "
                      f"revert {x['reverts']}")
        if t["reverts"]:
            for x in r["per_repo"]:
                for s in x["revert_subjects"]:
                    print(f"  ! {x['repo']}: {s}")
    else:
        print(f"- 측정 불가 — {r.get('reason', '로컬 GitHub 레포 없음')}")

    print("\n## 4. 리뷰 관측 (게이트 증거 인용)")
    rv = rep["review"]
    if rv["status"] == "측정":
        print(f"- 머지 PR {rv['merged_prs']} · Hermes 리뷰 {rv['hermes_reviews']}")
        print(f"  - 특정 head 에 결속(grounded): {rv['evidence_grounded']} → {pct(rv['grounded_rate'])}")
        print(f"  - `EVIDENCE|` 원문 그대로: {rv['evidence_literal']} → {pct(rv['literal_rate'])}")
        if rv.get("signal_counts"):
            print("  - 근거 종류별: " + ", ".join(f"{k}={v}" for k, v in rv["signal_counts"].items()))
        for x in rv["per_repo"]:
            if x["hermes_reviews"]:
                print(f"  - {x['repo']:<24} 리뷰 {x['hermes_reviews']:>3} · grounded "
                      f"{x['evidence_grounded']:>3} · literal {x['evidence_literal']:>3}")
        if rv["skipped"]:
            print(f"  - 조회 실패/생략: {', '.join(rv['skipped'][:5])}")
        if rv["evidence_literal"] == 0 and rv["evidence_grounded"] > 0:
            print("  - 판정: 인용은 하지만 **재포맷**한다 — 원문 표기 검사만 두면 0%로 오독된다")
    else:
        print(f"- {rv['status']} — {rv.get('reason')}")

    print("\n## 4b. 리뷰가 잡은 결함 (심각도별)")
    rf = rep["review_findings"]
    if rf["status"] == "측정":
        sev = rf["by_severity"]
        print(f"- 총 {rf['total']}건 · " + " · ".join(f"{k} {v}" for k, v in sev.items())
              + f" ({rf['repositories']}개 레포)")
        for x in rf["per_repo"]:
            parts = " ".join(f"{k}={v}" for k, v in x.items() if k.startswith("P"))
            print(f"  - {x['repo']:<24} {parts}")
        print("  - 4단계 조건 ②의 '리뷰가 잡는 결함' 항. 게이트가 잡는 결함과 비교하려면 "
              "게이트 적발(## 2)과 같은 기간으로 맞춰라.")
        g = rep["gate_history"]
        if g.get("status") == "측정":
            gate_err = sum((g.get("errors_by_id") or {}).values())
            print(f"  - {compare_findings(g.get('runs', 0), gate_err, rf['total'])}")
    else:
        print(f"- {rf['status']} — {rf.get('reason', '대상 레포 없음')}")

    print("\n## 4c. CI 게이트가 막은 결함 (조건 ② 뒤쪽 항)")
    gb = rep["ci_gate_blocked"]
    if gb["status"] == "측정":
        print(f"- 총 {gb['total']}건 · " + " · ".join(f"{k} {v}" for k, v in gb["by_severity"].items())
              + f" (봇 PR 제외 {gb['total_excluding_bots']}건 · infra {gb['infra']} · "
                f"미분류 {gb['unclassified']})")
        print(f"  - 봇 {sum(gb['by_actor']['bot'].values())}건 · 사람 "
              f"{sum(gb['by_actor']['author'].values())}건")
        for x in gb["per_repo"]:
            if x["failed_runs"]:
                parts = " ".join(f"{k}={v}" for k, v in x["by_severity"].items())
                print(f"  - {x['repo']:<24} 실패 실행 {x['failed_runs']:>3} → {parts or '미분류'} "
                      f"(infra {x['infra']} · 미분류 {x['unclassified']})")
        if gb["skipped"]:
            print(f"  - 조회 실패: {', '.join(gb['skipped'][:5])}")
        print(f"  - {compare_gate_vs_review(gb, rf if rf.get('status') == '측정' else {})}")
    else:
        print(f"- {gb['status']} — {gb.get('reason', '대상 레포 없음')}")

    print("\n## 5·6. 인덱스 비용 / 오탐률")
    ref = rep["reference"]
    if ref["index"]:
        s = ref["index"]
        print(f"- 인덱스 {s['index_chars']:,}자 / 예산 {s['index_budget']:,} "
              f"(활성 스킬 {s['skills']}개 · 오류 {s['errors']} · 경고 {s['warnings']})")
    fp = ref["false_positive_rate"]
    print(f"- 오탐률: {fp['status']} — {fp['reason']}")
    print(f"  - 필요한 것: {fp['needed']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())