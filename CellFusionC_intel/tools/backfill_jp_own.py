# -*- coding: utf-8 -*-
"""이미 들어온 해외상표 행의 is_own·mark_match를 새 규칙으로 다시 매긴다.

왜 필요한가 — 수집기는 저장 시점에 판정한다. 규칙을 고쳐도 이미 저장된 행은
옛 판정을 그대로 달고 있다. 일본 265건이 전부 is_own=False로 남아 있어서
화면의 '일본 0건'은 코드만 고쳐선 안 바뀐다.

안전장치: 기본은 **미리보기**다. 실제로 쓰려면 --apply를 준다.
          출원인이 적혀 있는 행은 건드리지 않는다(미국 판정은 그대로 둔다).
"""
import os
import sys
import argparse
import collections

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from sqlalchemy import text                                     # noqa: E402
from dotenv import load_dotenv                                  # noqa: E402

load_dotenv(os.path.join(os.path.dirname(__file__), "..", ".env"))

from config.settings import DB_SCHEMA                           # noqa: E402
from storage.models import get_session                          # noqa: E402
from signals.trademark import _mark_match, _norm_applicant      # noqa: E402

S = DB_SCHEMA


def main(apply: bool) -> None:
    se = get_session()
    try:
        rows = se.execute(text(f"""
            SELECT id, brand, country, mark_name, applicant, is_own
            FROM {S}.trademark_filings
            WHERE COALESCE(applicant, '') = ''
        """)).fetchall()
        print("출원인 빈칸 행: %d건" % len(rows))

        flip, by = [], collections.Counter()
        for rid, brand, cc, mk, _ap, own in rows:
            new = _mark_match(brand, mk or "")
            if new != bool(own):
                flip.append((rid, new))
                by[(cc, brand)] += 1

        print("판정이 바뀌는 행: %d건" % len(flip))
        for (cc, brand), n in by.most_common(40):
            print("   %s  %-16s %3d" % (cc, brand, n))

        # 안 바뀌는 쪽도 보여준다 — 뭘 '일부러 안 건드렸는지'가 더 중요하다.
        unmatched = collections.Counter()
        for _rid, brand, cc, mk, _ap, _own in rows:
            if not _mark_match(brand, mk or ""):
                unmatched[(cc, brand)] += 1
        print("\n이름매칭에 걸리지 않아 그대로 두는 행: %d건"
              % sum(unmatched.values()))
        for (cc, brand), n in unmatched.most_common(12):
            print("   %s  %-16s %3d" % (cc, brand, n))

        if not apply:
            print("\n미리보기였다. 실제로 쓰려면 --apply")
            return

        for rid, new in flip:
            se.execute(text(f"UPDATE {S}.trademark_filings "
                            f"SET is_own = :o, mark_match = :o WHERE id = :i"),
                       {"o": new, "i": rid})
        # 출원인이 있는 행은 추정이 아니므로 mark_match를 명시적으로 False로 둔다.
        se.execute(text(f"UPDATE {S}.trademark_filings SET mark_match = FALSE "
                        f"WHERE COALESCE(applicant,'') <> '' AND mark_match IS DISTINCT FROM FALSE"))
        se.commit()
        print("\n%d건 반영 완료" % len(flip))
    finally:
        se.close()


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--apply", action="store_true", help="실제로 UPDATE한다")
    main(p.parse_args().apply)
