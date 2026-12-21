"""
구글 트렌드 검색 수요 수집 (글로벌 수요 신호) + 급등 감지.

네이버(국내 한정)의 한계를 보완 — 해외 시장(글로벌·미국·일본) 검색 관심도를
일 단위로 수집. 수출 데이터와 삼각검증: 시장별 검색 급등 → 수출 증가 → 진출.

비공식 pytrends 사용 → 구글이 429로 자주 막음. 우회/완화:
  - 브라우저 User-Agent 필수(없으면 즉시 429).
  - pytrends 내장 retries 옵션은 urllib3 최신과 충돌 → 사용 안 함(수동 백오프).
  - 페이로드 간 sleep + 429 시 1회 재시도. 실패해도 나머지 진행(비파괴).
  - 🔴 **한 회차에 지역 하나만 받는다**(GEO_DAY). 429는 한 번 돌 동안
    누적돼서, 한 회차에 담을 수 있는 양이 정해져 있다 — 세 지역을 연달아
    받으면 **3번째 지역은 통째로 0행**이 된다.
    처음엔 순서 문제인 줄 알고 날짜 로테이션을 넣었는데(12-17), 죽는 자리를
    돌려가며 나눠 가질 뿐이라 JP가 두 회차 연속 3번에 걸려 또 비었다.
    순서가 아니라 **양** 문제였다. 하나만 받으면 14배치로 끝나 벽에 안 닿는다.
    timeframe이 'today 3-m'이라 **한 번만 성공하면 90일치가 통째로 채워져**
    지역당 주 1회로 충분하다.

자격증명 불필요(무료·비공식). 불안정하므로 실패는 스킵하고 로그만 남긴다.
"""

import time
import logging
from datetime import date, datetime

from sqlalchemy import text

from config.settings import DB_SCHEMA
from storage.models import get_session
from storage.repository import get_active_brand_names

logger = logging.getLogger(__name__)

_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")

# geo 코드 → 저장 라벨. ''=전세계. 핵심 수출시장 US·JP.
GEOS = {"": "GLOBAL", "US": "US", "JP": "JP"}

# 🔴 **요일마다 지역 하나씩.** 한 회차에 하나만 받는다.
# 실측 근거(2026-12-18·12-21 두 회차가 똑같았다):
#     1번 GLOBAL  6,164행 · 실패 배치 0      ← 멀쩡
#     2번 US      4,140행 · 실패 배치 5      ← 일부 손실
#     3번 JP          0행 · 배치 14개 전부 429 ← 통째로 날아감
# 매 회차 지역 하나는 반드시 죽는다. 순서를 돌려봐야 죽는 자리를 나눠 가질 뿐이다.
# 여기 손대면 크론 요일도 같이 바뀐다(_geo_days() → runner).
GEO_DAY = {0: "", 2: "US", 4: "JP"}         # 월=GLOBAL · 수=US · 금=JP

# 배정일에 실패하면 다음 차례는 일주일 뒤다. 그 사이가 비므로, 다른 지역이
# 이만큼 묵었으면 그날 배정 지역 **뒤에 하나만** 붙여 따라잡는다.
# 하나만 붙이는 이유: 둘 붙이면 위 실측대로 뒤엣것이 다시 0행이 된다.
_CATCHUP_AFTER_DAYS = 10

# 배정표에서 빠진 지역이 있으면 영영 안 받힌다. 조용히 굶지 않게 import 때 잡는다.
_UNSCHEDULED = sorted(lb for g, lb in GEOS.items() if g not in set(GEO_DAY.values()))
if _UNSCHEDULED:
    logger.warning("구글 트렌드 배정 안 된 지역: %s — GEO_DAY에 요일을 주지 않으면 "
                   "이 지역은 영영 수집되지 않는다.", ", ".join(_UNSCHEDULED))

# 브랜드 → 구글 검색어(영문). 특수문자/모호어 정리.
GT_TERMS: dict[str, str] = {
    "Dr.Jart+": "Dr.Jart", "VT Cosmetics": "VT Cosmetics", "Cos de Baha": "Cos De Baha",
    "By Wishtrend": "Wishtrend", "Beauty of Joseon": "Beauty of Joseon",
}
_PAYLOAD_SLEEP = 8          # 페이로드 간 대기(초) — 429 완화(길수록 커버리지↑)
_RETRY_SLEEP = 30           # 429 시 재시도 대기


def _term(brand: str) -> str:
    return GT_TERMS.get(brand, brand)


def _geo_order(day: "date | None" = None) -> list:
    """날짜 기반 지역 순서 — **전 지역을 한 번에 받을 때만** 쓴다.

    평소 수집 경로는 _geos_for()다(회차당 1개 지역). 이 함수는 배정에 없는
    요일에 손으로 돌리는 경우의 대비책으로만 남겨 둔다.
    """
    items = list(GEOS.items())
    d = day or date.today()
    return items[d.toordinal() % len(items):] + items[:d.toordinal() % len(items)]


def _geo_days() -> str:
    """GEO_DAY → 크론 day_of_week 문자열. 배정표와 크론이 어긋나지 못하게 한다."""
    names = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
    return ",".join(names[i] for i in sorted(GEO_DAY))


def _stale_geos(session, days: int) -> list:
    """`days`일 넘게 안 들어온 지역 [(코드, 라벨)]. 묵은 순. 한 줄도 없으면 맨 앞.

    geo 칼럼엔 **라벨**이 들어간다(_save가 geo_label을 쓴다). 코드로 찾지 말 것.
    """
    try:
        rows = session.execute(text(
            "SELECT geo, (CURRENT_DATE - MAX(period)::date) FROM %s.google_trends "
            "GROUP BY geo" % DB_SCHEMA)).fetchall()
    except Exception as e:                       # 조회가 깨져도 수집은 돌아야 한다
        logger.warning("구글 트렌드 묵은 지역 조회 실패(따라잡기 생략): %s", e)
        return []
    seen = {r[0]: (r[1] if r[1] is not None else 9999) for r in rows}
    out = [(seen.get(lb, 9999), g, lb) for g, lb in GEOS.items()
           if seen.get(lb, 9999) > days]
    out.sort(key=lambda x: -x[0])
    return [(g, lb) for _lag, g, lb in out]


def _geos_for(day: "date | None" = None, session=None) -> list:
    """이번 회차에 받을 지역 [(코드, 라벨)]. 보통 1개, 따라잡기까지 많아야 2개."""
    d = day or date.today()
    code = GEO_DAY.get(d.weekday())
    if code is None:
        # 배정에 없는 요일 = 손으로 돌린 것. 그땐 전부 받는다(예전 동작).
        return _geo_order(d)
    picked = [(code, GEOS[code])]
    if session is not None:
        for g, lb in _stale_geos(session, _CATCHUP_AFTER_DAYS):
            if g != code:
                logger.info("구글 트렌드 따라잡기: %s가 %d일 넘게 비어 이번 회차에 같이 받는다.",
                            lb, _CATCHUP_AFTER_DAYS)
                picked.append((g, lb))
                break                            # 하나만. 둘 붙이면 뒤엣것이 0행.
    return picked


def _client():
    from pytrends.request import TrendReq
    return TrendReq(hl="en-US", tz=540, requests_args={"headers": {"User-Agent": _UA}})


def _fetch_batch(terms: list[str], geo: str) -> "list[tuple]":
    """[(term, date, ratio, is_partial)] — 최대 5개 term, 실패 시 []."""
    from pytrends.request import TrendReq  # noqa: F401 (지연 임포트)
    for attempt in range(2):
        try:
            pt = _client()
            pt.build_payload(terms, timeframe="today 3-m", geo=geo)
            df = pt.interest_over_time()
            if df is None or df.empty:
                return []
            partial = df.get("isPartial")
            out = []
            for dt, row in df.iterrows():
                d = dt.date()
                is_p = bool(partial.loc[dt]) if partial is not None else False
                for t in terms:
                    if t in row:
                        out.append((t, d, float(row[t]), is_p))
            return out
        except Exception as e:
            if "429" in str(e) and attempt == 0:
                logger.info("구글 트렌드 429 — %d초 후 재시도(%s)", _RETRY_SLEEP, geo)
                time.sleep(_RETRY_SLEEP)
                continue
            logger.warning("구글 트렌드 실패 geo=%s terms=%s: %s", geo, terms[:2], str(e)[:100])
            return []
    return []


def _ensure_table(session) -> None:
    session.execute(text(f"""
        CREATE TABLE IF NOT EXISTS {DB_SCHEMA}.google_trends (
            id BIGSERIAL PRIMARY KEY,
            term VARCHAR(120) NOT NULL,
            brand VARCHAR(100),
            geo VARCHAR(10) NOT NULL,        -- GLOBAL | US | JP
            period DATE NOT NULL,
            ratio FLOAT,
            is_partial BOOLEAN DEFAULT FALSE,
            fetched_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
            UNIQUE(term, geo, period)
        )
    """))
    session.execute(text(
        f"CREATE INDEX IF NOT EXISTS ix_google_trends_term_geo "
        f"ON {DB_SCHEMA}.google_trends (term, geo, period DESC)"
    ))
    session.commit()


def _save(session, term: str, brand: str, geo_label: str, rows: list) -> int:
    n = 0
    for t, d, ratio, is_p in rows:
        if t != term:
            continue
        session.execute(text(f"""
            INSERT INTO {DB_SCHEMA}.google_trends (term, brand, geo, period, ratio, is_partial)
            VALUES (:t, :b, :g, :p, :r, :ip)
            ON CONFLICT (term, geo, period) DO UPDATE SET
                ratio = EXCLUDED.ratio, is_partial = EXCLUDED.is_partial, fetched_at = NOW()
        """), {"t": term, "b": brand, "g": geo_label, "p": d, "r": ratio, "ip": is_p})
        n += 1
    return n


def run(geos: "list | None" = None) -> dict:
    """브랜드 일별 검색 관심도 수집. 반환 {geos, rows, failed, per_geo, empty_geos}.

    geos: [(코드, 라벨)] 를 주면 그대로 받는다(백필·수동 실행용).
          안 주면 오늘 배정 지역 하나(+묵은 지역 따라잡기 1개)를 고른다.
    """
    term_by_brand = {_term(b): b for b in get_active_brand_names(include_self=True)}
    terms = list(term_by_brand.keys())
    rows_total, failed = 0, 0
    per_geo: dict = {}
    session = get_session()
    try:
        _ensure_table(session)
        order = geos if geos is not None else _geos_for(session=session)
        logger.info("구글 트렌드 이번 회차 지역: %s (전체 %d곳 중 %d곳)",
                    " → ".join(lb for _g, lb in order), len(GEOS), len(order))
        for geo, label in order:
            g_rows, g_fail = 0, 0
            for i in range(0, len(terms), 5):
                batch = terms[i:i + 5]
                data = _fetch_batch(batch, geo)
                if not data:
                    failed += 1
                    g_fail += 1
                else:
                    for t in batch:
                        g_rows += _save(session, t, term_by_brand.get(t, t), label, data)
                    session.commit()
                time.sleep(_PAYLOAD_SLEEP)
            rows_total += g_rows
            per_geo[label] = {"rows": g_rows, "failed": g_fail}
            # 🔴 한 줄도 못 받았는데 '수집 완료'라고 적지 않는다. 예전엔 전 배치가
            #    429로 깨져도 '구글 트렌드 JP 수집 완료'라고 찍혀서, 로그만 보면
            #    멀쩡해 보였다. 조용한 실패를 로그에서 먼저 드러낸다.
            if g_rows:
                logger.info("구글 트렌드 %s 수집 완료: %d행 (실패 배치 %d)",
                            label, g_rows, g_fail)
            else:
                logger.warning("구글 트렌드 %s **0행** — 배치 %d개 전부 실패(429 추정). "
                               "이 지역은 이번 회차에 아무것도 못 받았다.", label, g_fail)
    finally:
        session.close()
    dead = [lb for lb, v in per_geo.items() if not v["rows"]]
    logger.info("구글 트렌드 저장: 행 %d (실패 배치 %d)%s", rows_total, failed,
                (" · 빈 지역: " + ", ".join(dead)) if dead else "")
    return {"geos": [lb for _g, lb in order], "rows": rows_total,
            "failed": failed, "per_geo": per_geo, "empty_geos": dead}


if __name__ == "__main__":
    import os
    from dotenv import load_dotenv
    load_dotenv(os.path.join(os.path.dirname(__file__), "..", ".env"))
    logging.basicConfig(level=logging.INFO)
    print(run())
