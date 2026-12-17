# -*- coding: utf-8 -*-
"""구글 트렌드 지역 로테이션이 실전에서 먹히는지 확인한다.

2026-12-17에 고친 것 — GEOS를 dict 순서(GLOBAL→US→JP)대로 돌았더니 구글 429가
한 회차 동안 누적돼 **늘 꼴찌인 JP만 굶었다**(11-01 이후 6주간 0행). 날짜 기반
로테이션으로 바꿨고, JP가 처음으로 선두에 서는 날이 2026-12-23(수)다.

이 스크립트는 판단을 하지 않는다 — 지역별 마지막 날짜와 뒤처짐을 적고,
파수꾼의 축 점검을 그대로 돌려 결과를 남긴다. 사람이 읽고 판단한다.

실행: python -m tools.check_geo_rotation
"""
import io
import os
import sys
from datetime import date, datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dotenv import load_dotenv
load_dotenv(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env"))

from sqlalchemy import text                                   # noqa: E402
from storage.models import get_session                        # noqa: E402

LOG = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                   "logs", "geo_rotation_check.log")


def main() -> int:
    out = []

    def w(s=""):
        print(s)
        out.append(s)

    w("=" * 70)
    w("구글 트렌드 지역 로테이션 점검 — %s"
      % datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    w("=" * 70)

    try:
        from signals.google_trends import _geo_order
        w("오늘 순서: %s" % " → ".join(lb for _g, lb in _geo_order()))
        y = date.today() - timedelta(days=1)
        w("어제 순서: %s" % " → ".join(lb for _g, lb in _geo_order(y)))
    except Exception as e:
        w("순서 못 읽음: %s" % e)

    se = get_session()
    try:
        w()
        w("지역별 상태")
        w("   %-8s %-12s %8s %8s %10s" % ("지역", "마지막", "뒤처짐", "브랜드", "최근7일행"))
        rows = se.execute(text("""
            WITH t AS (SELECT MAX(period)::date AS tmax FROM rival_intel.google_trends)
            SELECT g.geo, MAX(g.period)::date::text,
                   (SELECT tmax FROM t) - MAX(g.period)::date,
                   COUNT(DISTINCT g.brand),
                   COUNT(*) FILTER (WHERE g.fetched_at >= now()-interval '7 days')
            FROM rival_intel.google_trends g GROUP BY 1 ORDER BY 1""")).fetchall()
        for r in rows:
            w("   %-8s %-12s %8s %8s %10s" % tuple(r))

        w()
        w("파수꾼 축 단위 점검")
        try:
            from scheduler.watchdog import check_axis_freshness
            f = check_axis_freshness(se)
            if not f:
                w("   이상 없음")
            for x in f:
                w("   - %s" % x["title"])
        except Exception as e:
            w("   점검 실패: %s" % e)

        bad = [r for r in rows if (r[2] or 0) > 4]
        w()
        if bad:
            w("판정: 아직 뒤처진 지역이 있다 — %s" % ", ".join(r[0] for r in bad))
            rc = 1
        else:
            w("판정: 세 지역 모두 따라붙었다")
            rc = 0
    finally:
        se.close()

    try:
        os.makedirs(os.path.dirname(LOG), exist_ok=True)
        with io.open(LOG, "a", encoding="utf-8") as fh:
            fh.write("\n".join(out) + "\n\n")
        print("\n기록: %s" % LOG)
    except Exception as e:
        print("기록 실패: %s" % e)
    return rc


if __name__ == "__main__":
    sys.exit(main())
