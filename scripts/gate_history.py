#!/usr/bin/env python3
"""게이트 실행 출력 → 이력 집계. **사람이 읽는 출력에서 실제 건수를 복원한다.**

왜 도구인가: `run_all.sh` 출력은 읽히라고 같은 ID를 5줄 + `…외 N건`으로 접는다. 그 출력을
줄 단위로 세면 SKL010 174건이 6건으로 기록되고(포화값), 토큰 프리픽스(`startswith("MEM")`)로
거르면 `MEMORY.md:` 같은 파일명이 `MEM`으로 잡혀 MEM003·MEM004가 2배로 기록됐다 — 실측 사고:
`history.jsonl`이 그렇게 오염돼 \"경고 174건\"과 \"경고 6건\"을 구분할 수 없었다.

그래서 집계는 세 가지를 함께 한다:
  1. `[E] <ID>` / `[W] <ID>` 로 **시작하는** 줄만 ID 줄로 인정한다(토큰 매칭 금지).
  2. `…외 N건` 줄의 N을 같은 ID에 **더해** 실제 건수를 복원한다.
  3. 게이트 요약 줄의 총계(`오류 N · 경고 M`)와 ID별 합을 대조해 어긋나면 `mismatch`로 표시한다 —
     집계가 다시 어긋나기 시작하면 \"0건\"이 아니라 \"불일치\"로 보이게.

집계 규칙을 바꿨을 때의 부작용을 막는 장치다. `counts_exact`가 이 도구로 집계했다는 표식이다.
"""
from __future__ import annotations

import re

ID_LINE = re.compile(r"^\[([EW])\]\s+((?:SKL|MEM|CRN|DAT|DOC|RT)\d{3})\b(.*)$")
REST = re.compile(r"…외\s+(\d+)\s*건")
TOTAL_ERR = re.compile(r"오류\s+(\d+)")
TOTAL_WARN = re.compile(r"경고\s+(\d+)")


def summarize(out: str) -> dict:
    """게이트 출력 텍스트 → {errors, warnings, errors_by_id, warnings_by_id, totals, mismatch}.

    `errors`/`warnings` 는 **출력된 줄**(사람에게 보고할 것)이고, `*_by_id` 는 `…외 N건`을 더한
    **실제 건수**다. `totals` 는 게이트 요약 줄이 말한 총계다.
    """
    errors: list[str] = []
    warnings: list[str] = []
    errs_by: dict[str, int] = {}
    warns_by: dict[str, int] = {}
    totals = {"errors": 0, "warnings": 0}
    saw_total = {"errors": False, "warnings": False}

    for line in out.splitlines():
        line = line.strip()
        m = ID_LINE.match(line)
        if m:
            sev, fid, tail = m.group(1), m.group(2), m.group(3)
            rest = REST.search(tail)
            if rest:
                # `[W] SKL010 …외 169건 (전체 목록은 --json)` — 접혀서 안 보이는 나머지.
                # 출력된 5줄은 이미 위에서 세었으므로 N만 더한다.
                if sev == "W":
                    warns_by[fid] = warns_by.get(fid, 0) + int(rest.group(1))
                else:
                    errs_by[fid] = errs_by.get(fid, 0) + int(rest.group(1))
                continue
            if sev == "E":
                errors.append(line)
                errs_by[fid] = errs_by.get(fid, 0) + 1
            else:
                warnings.append(line)
                warns_by[fid] = warns_by.get(fid, 0) + 1
            continue
        if line.startswith("["):        # 다른 접두의 출력(예: [E] run_all: 경로 오류)
            if line.startswith("[E]"):
                errors.append(line)
            continue
        # 요약 줄: "스킬 304개 · … · 오류 0 · 경고 178 · 파서 yaml" / "오류 0 · 경고 8" / "문서 13개 · 경고 0"
        if " · " in line:
            em = TOTAL_ERR.search(line)
            wm = TOTAL_WARN.search(line)
            if em:
                totals["errors"] += int(em.group(1))
                saw_total["errors"] = True
            if wm:
                totals["warnings"] += int(wm.group(1))
                saw_total["warnings"] = True

    total_errors = totals["errors"] if saw_total["errors"] else None
    total_warnings = totals["warnings"] if saw_total["warnings"] else None
    mismatch = {}
    if total_warnings is not None and sum(warns_by.values()) != total_warnings:
        mismatch["warnings"] = {"by_id": sum(warns_by.values()), "total": total_warnings}
    if total_errors is not None and sum(errs_by.values()) != total_errors:
        # [E] 접두지만 ID 형식이 아닌 줄(예: "[E] run_all: 경로 오류")은 제외하고 센다.
        mismatch["errors"] = {"by_id": sum(errs_by.values()), "total": total_errors}

    return {
        "errors": errors,
        "warnings": warnings,
        "errors_by_id": dict(sorted(errs_by.items())),
        "warnings_by_id": dict(sorted(warns_by.items())),
        "totals": {"errors": total_errors, "warnings": total_warnings},
        "mismatch": mismatch,
    }
