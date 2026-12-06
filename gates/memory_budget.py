#!/usr/bin/env python3
"""메모리 예산 게이트 — 상시 주입되는 메모리가 예산을 넘지 않게 한다.

메모리는 모든 턴의 컨텍스트에 들어간다. 100%에 붙으면 새 사실을 저장할 때
기존 항목을 밀어내야 하고, 그러면 어떤 사실이 사라졌는지 아무도 모른다.
그래서 예산을 사람 눈이 아니라 게이트가 본다.

두 번째 축은 **참조 무결성**(MEM005)이다. 메모리는 "상세: X 스킬" 처럼 스킬을 이름으로
지시하는데, 큐레이터가 시간 기반으로 그 스킬을 `.archive/`로 옮기면 메모리는 그대로 남고
`skill_view`만 실패한다. 메모리는 매 턴 주입되므로 지시는 계속 나가고, 따르는 에이전트는
빈손으로 돌아온다 — 게다가 이건 자동화가 스스로 만든 손실이라 사람이 알 방법이 없다.

사용:
    python3 gates/memory_budget.py
    python3 gates/memory_budget.py --memory-limit 20000 --user-limit 8000 --warn-ratio 0.9
    python3 gates/memory_budget.py --skills-dir ~/.hermes/skills   # MEM005 대상
"""
from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path

MEM_DIR = Path.home() / ".hermes" / "memories"
DEFAULT_SKILLS_DIR = Path.home() / ".hermes" / "skills"
DEFAULT_MEMORY_LIMIT = 20000   # ~/.hermes/config.yaml memory.memory_char_limit
DEFAULT_USER_LIMIT = 8000      # ~/.hermes/config.yaml memory.user_char_limit
LONG_ENTRY_WARN = 400          # 이보다 긴 항목은 스킬/참조 문서로 이관할 후보
# 이름 참조 후보 토큰. 짧은 토큰은 일반명사·도메인(`github`·`pdf`)과 구별이 안 되므로
# MEM005 는 **12자 이상**만 본다 — 스킬 폴더 이름 중 자연어 단어와 겹치는 길이대가 아니다.
TOKEN = re.compile(r"[a-z0-9][a-z0-9-]{2,}")
REF_MIN_LEN = 12
# `.archive/X` 는 '어디 있는지'를 밝힌 표기다(읽을 경로를 알려줌) → 결함이 아니다.
ARCHIVE_PATH = re.compile(r"\.archive/[a-z0-9][a-z0-9-]*")


def active_and_archived_names(skills_dir: Path) -> tuple[set, set]:
    """활성 스킬 이름과 아카이브된 스킬 이름. 활성 판정은 '검사에서 빠지지 않은 SKILL.md'다."""
    active: set = set()
    for p in skills_dir.rglob("SKILL.md"):
        rel = p.relative_to(skills_dir)
        if ".archive" in rel.parts:
            continue
        name = ""
        try:
            head = p.read_text(encoding="utf-8", errors="replace").split("\n---", 1)[0]
            for line in head.splitlines():
                if line.startswith("name:"):
                    name = line.split(":", 1)[1].strip().strip("\"'")
                    break
        except OSError:
            continue
        active.add(name or p.parent.name)
    arch_dir = skills_dir / ".archive"
    archived = {d.name for d in arch_dir.iterdir() if d.is_dir()} if arch_dir.is_dir() else set()
    return active, archived


def broken_name_refs(text: str, active: set, archived: set) -> list[tuple[str, int]]:
    """메모리 본문에서 '아카이브된 스킬을 이름으로 지시하는' 자리를 찾는다.

    판정을 느슨하게 하면 `github`(도메인)·`pdf`(일반명사)가 걸려 오탐이 되고, 그러면 아무도
    이 검사를 읽지 않는다. 그래서 네 조건을 모두 만족할 때만 보고한다:
      (a) 이름이 정확히 일치하고 12자 이상 (짧은 이름은 자연어 단어와 구별 불가)
      (b) 그 줄이 스킬을 **지시하는 자리**다 — 줄에 `스킬`/`skill` 큐가 있다
      (c) URL·경로 조각이 아니다 (`github.com/org/name` 의 꼬리는 참조가 아니다)
      (d) `.archive/` 로 위치를 밝히지 않았다 — 읽을 경로를 알려줬으면 결함이 아니다
    """
    out = []
    for lineno, entry in enumerate(text.splitlines(), 1):
        if ARCHIVE_PATH.search(entry):
            continue
        if "스킬" not in entry and not re.search(r"\bskills?\b", entry, re.I):
            continue
        for tok in set(TOKEN.findall(entry)):
            if len(tok) < REF_MIN_LEN or tok in active or tok not in archived:
                continue
            # URL·경로 조각 제외: 앞 글자가 `/`·`.`·단어문자면 이름 참조가 아니다.
            m = re.search(rf"(?<![/.\w-]){re.escape(tok)}(?![/\w-])", entry)
            if not m:
                continue
            out.append((tok, lineno))
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--memories-dir", default=str(MEM_DIR))
    ap.add_argument("--skills-dir", default=None,
                    help="MEM005 참조 검사 대상 스킬 디렉터리 (주면 아카이브된 스킬 참조를 검사)")
    ap.add_argument("--memory-limit", type=int, default=DEFAULT_MEMORY_LIMIT)
    ap.add_argument("--user-limit", type=int, default=DEFAULT_USER_LIMIT)
    ap.add_argument("--warn-ratio", type=float, default=0.9)
    args = ap.parse_args()

    root = Path(os.path.expanduser(args.memories_dir))
    targets = [("MEMORY.md", args.memory_limit), ("USER.md", args.user_limit)]
    problems, warns = 0, 0
    # MEM005 는 기본으로 꺼 둔다 — 이 게이트는 픽스처 디렉터리만으로도 테스트되므로,
    # 실제 설치본이 없는 환경(CI 러너)에서 조용히 다른 트리를 검사하면 안 된다.
    # run_all.sh 가 명시적으로 --skills-dir 를 준다. 줬는데 없으면 exit 2다(경로 오타를
    # '깨진 참조 0건'으로 보고하지 않는다).
    active: set = set()
    archived: set = set()
    check_refs = args.skills_dir is not None
    if check_refs:
        skills_dir = Path(os.path.expanduser(args.skills_dir))
        if not skills_dir.is_dir():
            print(f"[E] MEM005 스킬 디렉터리를 찾을 수 없다: {skills_dir}", file=sys.stderr)
            return 2
        active, archived = active_and_archived_names(skills_dir)

    for fname, limit in targets:
        p = root / fname
        if not p.exists():
            print(f"[E] MEM001 {p} 없음")
            problems += 1
            continue
        text = p.read_text(encoding="utf-8", errors="replace")
        # Hermes 는 주입 시 후행 개행을 버린다. 게이트가 그 개행을 세면 파일은 한도 이내인데
        # "120%"로 실패한다(실측 6/5자). 실제 주입되는 길이로 재야 한다.
        if text.endswith("\n"):
            text = text[:-1]
        n = len(text)
        ratio = n / limit if limit else 0
        entries = [e for e in text.split("\n§\n") if e.strip()]
        flag = "[OK]"
        if n > limit:
            flag, problems = "[E] MEM002", problems + 1
        elif ratio >= args.warn_ratio:
            flag, warns = "[W] MEM003", warns + 1
        print(f"{flag} {fname}: {n}/{limit}자 ({ratio:.0%}) · 항목 {len(entries)}개")

        long_entries = [e for e in entries if len(e) > LONG_ENTRY_WARN]
        if long_entries:
            warns += len(long_entries)
            for e in long_entries:
                head = " ".join(e.strip().split())[:60]
                print(f"[W] MEM004 {fname}: {len(e)}자 항목 — 스킬/참조로 이관 후보: {head}...")

        broken = broken_name_refs(text, active, archived) if check_refs else []
        if broken:
            problems += len(broken)
            for name, lineno in broken:
                print(f"[E] MEM005 {fname}:{lineno} 아카이브된 스킬 `{name}` 을 지시한다 — "
                      f"`hermes curator restore {name}` 로 복구하거나 그 문장을 지워라")

    print(f"\n오류 {problems} · 경고 {warns}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
