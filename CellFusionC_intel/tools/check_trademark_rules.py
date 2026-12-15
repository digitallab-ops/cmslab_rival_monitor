# -*- coding: utf-8 -*-
"""해외상표 자사판정 규칙 회귀 검사. DB 없이 돈다.

왜 남기나 — 이 규칙은 실제 데이터에서 깨진 걸 보고 두 번 고쳤다.
  1차: 출원인 없으면 전부 남의 것 → 일본 265건이 통째로 사라짐
  2차: 상표명 앞글자만 보면 'AMUSEMENT PARK'가 어뮤즈로 들어옴
각 케이스는 **실제로 DB에 있던 값**이다. 규칙을 또 건드릴 때 이게 먼저 깨진다.

    python -X utf8 tools/check_trademark_rules.py
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from signals.trademark import _own_or_mark, _mark_match   # noqa: E402

# (브랜드, 출원인, 상표명, 기대, 왜)
CASES = [
    # ── 일본: 출원인이 비어 있다. 상표명으로 대신 본다.
    ("Medicube", "", "MEDICUBEBLACKRICEENZYME", True,
     "출원인 빈칸 + 상표명이 브랜드로 시작 — 2026-11-13 실제 건"),
    ("Anua", "", "ANUAZERO‐LAYER", True, "하이픈이 섞여도 정규화 후 시작 일치"),
    ("Innisfree", "", "INNISFREEECONATURAL", True, "실제 건"),
    ("Thome", "", "THOMETHEGLOWAMPOULE", True, "톰더글로우 실제 건"),

    # ── 짧은 이름은 아예 안 쓴다(4자 미만).
    ("Eum", "", "SOAPMUSEUM", False, "EUM이 MUSEUM 안에 있다"),
    ("Eum", "", "EUMOVATE", False, "EUM으로 시작해도 3자라 안 쓴다"),
    ("AHC", "", "AHCHOO", False, "AHC가 AHCHOO(재채기) 안에 있다"),
    ("AHC", "", "AHC", False, "3자는 정확히 같아도 안 쓴다 — 선을 하나로 둔다"),

    # ── 긴 단어의 앞부분과 겹치는 브랜드는 '정확히 같을 때'만.
    ("Amuse", "", "AMUSEMENTPARK", False, "유원지"),
    ("Amuse", "", "AMUSEMENTCOLOR", False, "유원지"),
    ("Amuse", "", "AMUSE", True, "정확히 같으면 인정"),
    ("GlowM", "", "GLOWMANSION", False, "GLOW MANSION"),
    ("GlowM", "", "GLOWMOIST", False, "GLOW MOIST"),
    ("Manyo", "", "MANYOUNOSIZUKU", False, "万葉の雫"),
    ("Ilso", "", "ILSOLE", False, "이탈리아어 '태양'"),
    ("Ilso", "", "ILSO", True, "정확히 같으면 인정"),

    # ── 출원인이 있으면 출원인이 먼저다. 미국 판정은 그대로 둔다.
    ("Abib", "HABIB AMERICAN BANK", "ABIB VOLUME FILL-IT", False,
     "하비브은행 — 토큰 경계로 걸러진다"),
    ("Abib", "FOUR COMPANY", "ABIB VOLUME FILL-IT", True,
     "FOURCOMPANY는 아비브 운영사 별칭이다"),
    ("Anua", "THE FOUNDERS Co.", "ANUA RETINOL", True, "앞 토큰이 아니어도 묶음 비교로 잡힌다"),
    ("Dalba", "DAL BAGAY LLC", "DALBA WHITE TRUFFLE", False, "DAL BAGAY는 달바가 아니다"),
    ("Medicube", "SOME OTHER CORP", "MEDICUBE ZERO", False,
     "출원인이 적혀 있는데 남이면, 상표명이 맞아도 남의 것이다"),
]


def main() -> int:
    bad = 0
    for brand, app, mark, want, why in CASES:
        got = _own_or_mark(brand, app, mark)
        ok = (got == want)
        bad += (not ok)
        print("%s %-10s %-26s → %-5s  %s"
              % ("ok  " if ok else "FAIL", brand, mark[:26], got, why))
    print()
    if bad:
        print("%d건 실패 — 규칙이 바뀌었다. 의도한 변경인지 확인할 것." % bad)
    else:
        print("%d건 전부 통과." % len(CASES))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
