"""
구글 트렌드 검색 수요 수집 (글로벌 수요 신호) + 급등 감지.

네이버(국내 한정)의 한계를 보완 — 해외 시장(글로벌·미국·일본) 검색 관심도를
일 단위로 수집. 수출 데이터와 삼각검증: 시장별 검색 급등 → 수출 증가 → 진출.

비공식 pytrends 사용 → 구글이 429로 자주 막음. 우회/완화:
  - 브라우저 User-Agent 필수(없으면 즉시 429).
  - pytrends 내장 retries 옵션은 urllib3 최신과 충돌 → 사용 안 함(수동 백오프).
  - 페이로드 간 sleep + 429 시 1회 재시도. 실패해도 나머지 진행(비파괴).
  - 🔴 **지역 순서를 날마다 돌린다.** 429는 한 번 돌 동안 누적돼서, 순서가
    고정이면 **늘 꼴찌인 지역만 굶는다.** 실제로 GLOBAL→US→JP 고정이라
    JP가 2026-11-01 이후 6주간 한 줄도 안 들어왔다(GLOBAL·US는 정상).
    timeframe이 'today 3-m'이라 **한 번만 성공하면 90일치가 통째로 채워진다** —
    주 3회 중 한 번만 선두에 서도 복구된다.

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
# 순서는 여기서 정하지 않는다 — _geo_order()가 날마다 돌린다.
GEOS = {"": "GLOBAL", "US": "US", "JP": "JP"}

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
    """오늘의 지역 순서. 날짜로 정하므로 **같은 날은 늘 같은 순서**다.

    무작위로 섞지 않는 이유: 재현이 안 되면 "어제 왜 JP가 비었나"를 못 따진다.
    """
    items = list(GEOS.items())
    d = day or date.today()
    return items[d.toordinal() % len(items):] + items[:d.toordinal() % len(items)]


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


def run() -> dict:
    """브랜드 글로벌·US·JP 일별 검색 관심도 수집. 반환 {geos, rows, failed}."""
    term_by_brand = {_term(b): b for b in get_active_brand_names(include_self=True)}
    terms = list(term_by_brand.keys())
    rows_total, failed = 0, 0
    order = _geo_order()
    per_geo: dict = {}
    logger.info("구글 트렌드 오늘 순서: %s", " → ".join(lb for _g, lb in order))
    session = get_session()
    try:
        _ensure_table(session)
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
