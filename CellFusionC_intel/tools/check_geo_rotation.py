# -*- coding: utf-8 -*-
"""구글 트렌드 지역 수집이 실전에서 돌아가는지 확인한다.

내력
  2026-12-17  GEOS를 dict 순서(GLOBAL→US→JP)대로 돌았더니 429가 한 회차 동안
              누적돼 **늘 꼴찌인 JP만 굶었다**(11-01 이후 6주 0행).
              → 날짜 기반 로테이션을 넣었다.
  2026-12-21  그래도 JP가 12-18·12-21 두 회차 연속 0행. 로테이션은 죽는 자리를
              돌려가며 나눠 가질 뿐이었다. 한 회차에 1번은 전량 · 2번은 일부 ·
              **3번은 0행**이라, 순서가 아니라 **양**이 문제였다.
              → 회차당 지역 하나만 받는다(GEO_DAY: 월 GLOBAL · 수 US · 금 JP).

이 스크립트는 판단을 하지 않는다 — 지역별 상태를 적고 파수꾼 축 점검을
그대로 돌려 결과를 남긴다. 사람이 읽고 판단한다.

🔴 **마지막 수집(fetched_at)을 데이터 끝(period)과 따로 적는다.**
   12-19 점검이 "이상 없음"이라고 한 건 이걸 안 봤기 때문이다. 12-17에 손으로
   백필해 둔 덕에 JP의 period는 차 있었고, 그 뒤 12-18 회차가 0행이라는 사실이
   백필에 가려졌다. 받은 적 없는데 데이터가 있어 보이는 상태를 구분해야 한다.

실행: python -m tools.check_geo_rotation
"""
import io
import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dotenv import load_dotenv
load_dotenv(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env"))

from sqlalchemy import text                                   # noqa: E402
from storage.models import get_session                        # noqa: E402

LOG = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                   "logs", "geo_rotation_check.log")

# 파수꾼과 같은 기준을 쓴다. 두 곳에 다른 숫자가 있으면 반드시 어긋난다.
try:
    from scheduler.watchdog import _DATA_AXIS_MAX_LAG as _LAGS
    MAX_LAG = next(r[4] for r in _LAGS if r[1] == "google_trends")
except Exception:
    MAX_LAG = 8


def main() -> int:
    out = []

    def w(s=""):
        print(s)
        out.append(s)

    w("=" * 70)
    w("구글 트렌드 지역 수집 점검 — %s"
      % datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    w("=" * 70)

    try:
        from signals.google_trends import GEO_DAY, GEOS, _geos_for, _CATCHUP_AFTER_DAYS
        ko = ("월", "화", "수", "목", "금", "토", "일")
        w("주간 배정: %s"
          % " · ".join("%s=%s" % (ko[i], GEOS[GEO_DAY[i]]) for i in sorted(GEO_DAY)))
        w("오늘 배정: %s" % " → ".join(lb for _g, lb in _geos_for()))
        w("따라잡기 : 다른 지역이 %d일 넘게 비면 그날 뒤에 하나 더 붙음" % _CATCHUP_AFTER_DAYS)
    except Exception as e:
        w("배정 못 읽음: %s" % e)

    se = get_session()
    try:
        w()
        w("지역별 상태  (뒤처짐 기준 %d일 — 파수꾼과 같은 값)" % MAX_LAG)
        w("   %-8s %-12s %-12s %7s %9s %7s"
          % ("지역", "데이터끝", "마지막수집", "뒤처짐", "수집경과", "브랜드"))
        rows = se.execute(text("""
            WITH t AS (SELECT MAX(period)::date AS tmax FROM rival_intel.google_trends)
            SELECT g.geo,
                   MAX(g.period)::date::text,
                   MAX(g.fetched_at)::date::text,
                   (SELECT tmax FROM t) - MAX(g.period)::date,
                   CURRENT_DATE - MAX(g.fetched_at)::date,
                   COUNT(DISTINCT g.brand)
            FROM rival_intel.google_trends g GROUP BY 1 ORDER BY 1""")).fetchall()
        for r in rows:
            w("   %-8s %-12s %-12s %7s %9s %7s" % tuple(r))

        # 데이터는 차 있는데 받은 적이 없는 지역 — 12-19 점검이 놓쳤던 바로 그 꼴.
        # 기준을 MAX_LAG+1로 두는 이유: 지역당 주 1회라 제 차례 직전엔 정상적으로
        # 7일이 된다. 7일로 자르면 매주 제 차례마다 울게 된다.
        w()
        _stale_fetch = MAX_LAG + 1
        stuck = [r for r in rows if (r[4] or 0) > _stale_fetch]
        if stuck:
            w("🔴 %d일 넘게 **한 행도 받지 못한** 지역: %s" % (_stale_fetch,
              ", ".join("%s(마지막 수집 %s · %d일 전)" % (r[0], r[2], r[4]) for r in stuck)))
        else:
            w("모든 지역이 %d일 안에 한 번씩은 받았다" % _stale_fetch)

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

        bad = [r for r in rows if (r[3] or 0) > MAX_LAG]
        w()
        if bad or stuck:
            w("판정: 손봐야 한다 — %s"
              % ", ".join(sorted({r[0] for r in bad} | {r[0] for r in stuck})))
            rc = 1
        else:
            w("판정: 전 지역 정상")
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
