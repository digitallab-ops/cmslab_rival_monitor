"""
분석 쿼리 함수 모음 — 대시보드 / CLI 드릴다운용

모든 함수는 SQLAlchemy Session을 받아 순수 Python dict/list를 반환.
"""

import logging
import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta

from sqlalchemy import text
from sqlalchemy.orm import Session

from config.settings import DB_SCHEMA

logger = logging.getLogger(__name__)

try:
    from config.brands import COUNTRIES as _COUNTRIES
    _CC_NAME = {cc: (cfg.get("name") or cc) for cc, cfg in _COUNTRIES.items()}
except Exception:
    _CC_NAME = {}


def _cutoff_iso(days: int) -> str:
    return (datetime.utcnow() - timedelta(days=days)).isoformat()


def get_category_battle(session: Session, days: int = 30) -> list[dict]:
    """자사 카테고리 × 경쟁 활동 '대결 뷰'.

    우리가 파는 카테고리(CATEGORY_KEYWORDS)별로, 경쟁사 HIGH/MED 활동(중복·incidental 제외)이
    제품명·details·제목에서 매칭되는 건수 + 상위 무브먼트 반환.
    """
    from config.brands import OUR_CATEGORIES, CATEGORY_KEYWORDS
    cutoff = _cutoff_iso(days)
    rows = session.execute(text(f"""
        SELECT brand, country, activity_type, importance,
               COALESCE(strategic_score,0),
               COALESCE(product_name,''), COALESCE(details,''),
               COALESCE(NULLIF(title_ko,''), title), source_url, channel
        FROM {DB_SCHEMA}.news_articles
        WHERE (is_duplicate IS NOT TRUE AND is_self IS NOT TRUE)
          AND importance IN ('high','medium')
          AND (brand_focus NOT IN ('incidental','unrelated') OR brand_focus IS NULL)
          AND activity_type NOT IN ('실적_공시')  -- 실적·공시 store-only
          AND published_date >= :cutoff
    """), {"cutoff": cutoff}).fetchall()

    result = {c: {"category": c, "total": 0, "high": 0, "moves": []} for c in OUR_CATEGORIES}
    for r in rows:
        hay = f"{r[5]} {r[6]} {r[7]}".lower()
        for cat in OUR_CATEGORIES:
            if any(kw.lower() in hay for kw in CATEGORY_KEYWORDS[cat]):
                b = result[cat]
                b["total"] += 1
                if r[3] == "high":
                    b["high"] += 1
                b["moves"].append({
                    "brand": r[0], "country": r[1], "activity_type": r[2],
                    "importance": r[3], "score": r[4] or 0,
                    "title": r[7] or "", "url": r[8] or "", "channel": r[9] or "",
                })
    # 무브먼트 스코어순 상위 5, 카테고리는 total 많은 순
    out = []
    for c in OUR_CATEGORIES:
        b = result[c]
        b["moves"].sort(key=lambda m: -m["score"])
        b["moves"] = b["moves"][:5]
        out.append(b)
    out.sort(key=lambda x: -x["total"])
    return out


# 잡음 국가코드(권역명·전역·비대상) — 진출 시장 집계에서 제외.
# KR은 '해외 진출' 관점에서 시장이 아니다 — 국내 채널 입점 기사가 해외 진출 카드로
# 올라오던 걸 막는다(실측: 건수 2위 카드가 한국이었다).
_NON_MARKET_CC = {"", "?", "KR", "EU", "GLOBAL", "global", "NA", "LATAM", "SEA", "APAC", "ME",
                  "AF", "IN?", "other", "OTHER", "null", "None"}


def get_expansion_playbook(session: Session, days: int = 90) -> list[dict]:
    """해외 진출 플레이북 — '경쟁사는 이 시장에 이렇게 들어갔다'.

    신시장_진출·유통_채널 활동(중복·incidental 제외)을 시장(국가)별로 묶어,
    그 시장 진입에 쓰인 채널(리테일러)과 대표 무브먼트를 반환.
    우리가 해당 시장에 갈 때의 참고서로 읽는 뷰. 최근일수록 channel 필드가 풍부.
    """
    cutoff = _cutoff_iso(days)
    rows = session.execute(text(f"""
        SELECT country, brand, activity_type,
               COALESCE(channel,''), COALESCE(strategic_score,0),
               COALESCE(NULLIF(title_ko,''), title),
               source_url, published_date::date::text, importance
        FROM {DB_SCHEMA}.news_articles
        WHERE (is_duplicate IS NOT TRUE AND is_self IS NOT TRUE)
          AND activity_type IN ('신시장_진출','유통_채널')
          AND (brand_focus NOT IN ('incidental','unrelated') OR brand_focus IS NULL)
          AND published_date >= :cutoff
        ORDER BY published_date DESC
    """), {"cutoff": cutoff}).fetchall()

    markets: dict = {}
    for r in rows:
        cc = (r[0] or "").strip()
        if cc in _NON_MARKET_CC:
            continue
        m = markets.setdefault(cc, {"country": cc, "moves": 0, "high": 0,
                                    "channels": {}, "brands": set(), "items": []})
        m["moves"] += 1
        if r[8] == "high":
            m["high"] += 1
        m["brands"].add(r[1])
        # 채널 필드(리테일러) 집계 — 진입 경로
        ch = (r[3] or "").strip()
        if ch:
            # '·'는 구분자로 쓰지 않는다 — '브라질 약국·헬스케어 유통망'처럼 채널명
            # 자체에 들어 있어 없는 채널 두 개로 쪼개진다. 쉼표·슬래시만 구분자로 본다.
            for part in ch.replace("/", ",").split(","):
                p = part.strip()
                if p:
                    m["channels"][p] = m["channels"].get(p, 0) + 1
        m["items"].append({
            "brand": r[1], "activity_type": r[2], "channel": ch,
            "score": r[4] or 0, "title": r[5] or "", "url": r[6] or "",
            "date": r[7] or "",
        })

    out = []
    for cc, m in markets.items():
        chans = sorted(m["channels"].items(), key=lambda x: -x[1])
        items = sorted(m["items"], key=lambda x: (-x["score"], x["date"]))[:5]
        out.append({
            "country": cc,
            "moves": m["moves"],
            "high": m["high"],
            "brand_count": len(m["brands"]),
            "channels": [c for c, _ in chans[:8]],
            "items": items,
        })
    out.sort(key=lambda x: (-x["moves"], -x["high"]))
    return out


def get_digest_cache(session: Session, key: str = "__DIGEST7__") -> str:
    """오늘 생성된 7일 다이제스트 내러티브 캐시 조회(없거나 오래되면 None → 재생성)."""
    try:
        row = session.execute(text(f"""
            SELECT summary FROM {DB_SCHEMA}.brand_insights
            WHERE brand = :k AND generated_at::date = CURRENT_DATE
            ORDER BY generated_at DESC LIMIT 1
        """), {"k": key}).fetchone()
        return row[0] if row else ""
    except Exception:
        return ""


def get_briefings_list(session: Session, limit: int = 24) -> list[dict]:
    """보관된 브리핑(주간/일간) 목록 — 대시보드 아카이브용. 최신순.

    같은 날 같은 종류가 여러 번 생성되면(재실행·테스트·수동 발송) 전부 쌓여 아카이브가
    중복으로 도배된다(실측: 2026-09-10 일간 10건). 날짜×종류별 **가장 최신 1건만** 보여
    사용자가 '어느 게 진짜인지' 헷갈리지 않게 한다. 원본 행은 지우지 않음(이력 보존).
    """
    try:
        rows = session.execute(text(f"""
            SELECT kind, generated_at::text, period_from::date::text, period_to::date::text,
                   content, total, high, brands, countries, model
            FROM (
                SELECT *, ROW_NUMBER() OVER (
                           PARTITION BY kind, generated_at::date
                           ORDER BY generated_at DESC, id DESC) rn
                FROM {DB_SCHEMA}.briefings
            ) q
            WHERE rn = 1
            ORDER BY generated_at DESC
            LIMIT :lim
        """), {"lim": max(1, min(limit, 60))}).fetchall()
    except Exception:
        return []
    return [{
        "kind": r[0], "generated_at": r[1], "period_from": r[2], "period_to": r[3],
        "content": r[4] or "", "total": r[5], "high": r[6],
        "brands": r[7], "countries": r[8], "model": r[9],
    } for r in rows]


def get_collection_stats(session: Session, days: int = 30) -> dict:
    """KPI 요약 통계 반환. 직전 동일기간(prev_*) 대비 증감 + 일자별 스파크라인 포함."""
    cutoff = _cutoff_iso(days)
    row = session.execute(
        text(f"""
            SELECT
                COUNT(*)                                              AS total,
                COUNT(*) FILTER (WHERE importance = 'high')          AS high,
                COUNT(*) FILTER (WHERE importance = 'medium')        AS medium,
                COUNT(*) FILTER (WHERE importance = 'low')           AS low,
                COUNT(DISTINCT brand)                                AS brands_active,
                COUNT(DISTINCT country)                              AS countries_active
            FROM {DB_SCHEMA}.news_articles
            WHERE (is_duplicate IS NOT TRUE AND is_self IS NOT TRUE) AND published_date >= :cutoff
        """),
        {"cutoff": cutoff},
    ).fetchone()

    # 직전 동일기간(이번 기간 시작 이전의 같은 길이) — 증감 화살표용 실제 baseline
    prev_start = _cutoff_iso(days * 2)
    prow = session.execute(
        text(f"""
            SELECT
                COUNT(*)                                        AS total,
                COUNT(*) FILTER (WHERE importance = 'high')     AS high,
                COUNT(DISTINCT brand)                           AS brands_active,
                COUNT(DISTINCT country)                         AS countries_active
            FROM {DB_SCHEMA}.news_articles
            WHERE (is_duplicate IS NOT TRUE AND is_self IS NOT TRUE)
              AND published_date >= :prev_start AND published_date < :cutoff
        """),
        {"prev_start": prev_start, "cutoff": cutoff},
    ).fetchone()

    # 일자별 수집량 스파크라인 (기간 내, 날짜 오름차순)
    srows = session.execute(
        text(f"""
            SELECT published_date::date::text AS d, COUNT(*) AS n
            FROM {DB_SCHEMA}.news_articles
            WHERE (is_duplicate IS NOT TRUE AND is_self IS NOT TRUE) AND published_date >= :cutoff
            GROUP BY published_date::date
            ORDER BY published_date::date
        """),
        {"cutoff": cutoff},
    ).fetchall()
    spark = [int(r[1] or 0) for r in srows]

    return {
        "total":            row[0] or 0,
        "high":             row[1] or 0,
        "medium":           row[2] or 0,
        "low":              row[3] or 0,
        "brands_active":    row[4] or 0,
        "countries_active": row[5] or 0,
        "prev_total":            (prow[0] or 0) if prow else 0,
        "prev_high":             (prow[1] or 0) if prow else 0,
        "prev_brands_active":    (prow[2] or 0) if prow else 0,
        "prev_countries_active": (prow[3] or 0) if prow else 0,
        "spark":            spark,
        "days":             days,
        "generated_at":     datetime.utcnow().isoformat(),
    }


def get_collection_stats_range(session: Session, from_date: str, to_date: str) -> dict:
    """임의 구간 KPI (총수집·HIGH·활성브랜드·국가). 과거 포함, 90일 제한 없음."""
    row = session.execute(text(f"""
        SELECT COUNT(*), COUNT(*) FILTER (WHERE importance='high'),
               COUNT(DISTINCT brand), COUNT(DISTINCT country)
        FROM {DB_SCHEMA}.news_articles
        WHERE (is_duplicate IS NOT TRUE AND is_self IS NOT TRUE)
          AND published_date::date >= :fd AND published_date::date <= :td
    """), {"fd": from_date, "td": to_date}).fetchone()
    return {"total": row[0] or 0, "high": row[1] or 0,
            "brands_active": row[2] or 0, "countries_active": row[3] or 0}


def get_high_articles(
    session: Session,
    days: int = 30,
    brand: "str | None" = None,
    country: "str | None" = None,
    limit: int = 2500,
    from_date: "str | None" = None,
    to_date: "str | None" = None,
) -> list:
    """HIGH/MEDIUM 기사 목록 반환 (드릴다운용).

    from_date/to_date 지정 시 임의 구간 조회(과거 포함, 90일 제한 없음) —
    지정 없으면 최근 days일. limit 기본 2500(소국 잘림 방지).
    """
    where_extras = ""
    params: dict = {"lim": int(limit)}
    if from_date and to_date:
        date_filter = "published_date::date >= :fd AND published_date::date <= :td"
        params["fd"] = from_date
        params["td"] = to_date
    else:
        params["cutoff"] = _cutoff_iso(days)
        date_filter = "published_date >= :cutoff"
    if brand:
        where_extras += " AND LOWER(brand) = :brand"
        params["brand"] = brand.lower()
    if country:
        where_extras += " AND country = :country"
        params["country"] = country.upper()

    rows = session.execute(
        text(f"""
            SELECT id, title, brand, country, activity_type,
                   details, product_name, source_url, source_name,
                   published_date, note, classification_confidence,
                   title_ko, article_body_ko, importance,
                   brand_focus, source_country,
                   COALESCE(strategic_score, 0), channel, city, price_info, evidence_level
            FROM {DB_SCHEMA}.news_articles
            WHERE (is_duplicate IS NOT TRUE AND is_self IS NOT TRUE) AND importance IN ('high', 'medium')
              AND (
                  brand_focus IS NULL           -- 구기사: 필터 미적용
                  OR brand_focus NOT IN ('incidental','unrelated') -- 신기사: incidental 제외
                  OR importance = 'high'         -- HIGH는 incidental이어도 표시
              )
              AND activity_type NOT IN ('실적_공시')  -- 실적·공시는 적재만(store-only), 미노출
              AND {date_filter}
              {where_extras}
            ORDER BY
                published_date DESC,          -- 기록은 최신순(날짜 뒤죽박죽 방지)
                CASE importance WHEN 'high' THEN 0 ELSE 1 END,
                COALESCE(strategic_score, 0) DESC
            LIMIT :lim
        """),
        params,
    ).fetchall()

    return [
        {
            "id":               r[0],
            "title":            r[1] or "",
            "brand":            r[2] or "",
            "country":          r[3] or "",
            "activity_type":    r[4] or "",
            "details":          r[5] or "",
            "product_name":     r[6],
            "source_url":       r[7] or "",
            "source_name":      r[8] or "",
            "published_date":   r[9].isoformat() if r[9] else "",
            "note":             r[10],
            "confidence":       float(r[11]) if r[11] is not None else None,
            "title_ko":         r[12],
            "article_body_ko":  r[13],
            "importance":       r[14] or "high",
            "brand_focus":      r[15],
            "source_country":   r[16],
            "score":            r[17] or 0,
            "channel":          r[18],
            "city":             r[19],
            "price_info":       r[20],
            "evidence_level":   r[21],
        }
        for r in rows
    ]


def get_brand_country_matrix(
    session: Session, days: int = 30, top_n: int = 12, top_n_countries: int = 14
) -> dict:
    """brand × country 크로스탭 카운트 매트릭스 반환.

    컬럼(국가)은 카운트 상위 top_n_countries개만 노출 → 가로 스크롤 방지.
    NULL·빈 국가코드는 제외. 행 합계는 전체 시장 기준(노출 컬럼 합과 다를 수 있음).
    """
    cutoff = _cutoff_iso(days)

    rows = session.execute(
        text(f"""
            SELECT brand, country, COUNT(*) AS cnt
            FROM {DB_SCHEMA}.news_articles
            WHERE (is_duplicate IS NOT TRUE AND is_self IS NOT TRUE) AND published_date >= :cutoff
            GROUP BY brand, country
            ORDER BY brand, country
        """),
        {"cutoff": cutoff},
    ).fetchall()

    _JUNK_CC = {"", "NULL", "NONE", "N/A", "??", "XX"}

    brand_totals: dict = defaultdict(int)
    country_totals: dict = defaultdict(int)
    raw_matrix: dict = defaultdict(lambda: defaultdict(int))

    for brand_val, country_val, cnt in rows:
        cc = (country_val or "").strip().upper()
        if cc in _JUNK_CC:
            continue
        raw_matrix[brand_val][cc] += cnt
        brand_totals[brand_val] += cnt
        country_totals[cc] += cnt

    top_brands = sorted(brand_totals, key=lambda b: brand_totals[b], reverse=True)[:top_n]
    # KR은 국내 뉴스라 건수가 압도적이다(실측 781 vs 2위 US 257). 열로 두면 색상 대비가
    # 죽어 히트맵이 제 역할을 못 한다. 해외 분포 매트릭스이므로 열에서 빼고 총계만 넘긴다.
    top_countries = sorted(
        (c for c in country_totals if c != "KR"),
        key=lambda c: country_totals[c], reverse=True
    )[:top_n_countries]

    return {
        "brands":         top_brands,
        "countries":      top_countries,
        "matrix":         {b: dict(raw_matrix[b]) for b in top_brands},
        "brand_totals":   dict(brand_totals),
        "country_totals": dict(country_totals),
        "grand_total":    sum(brand_totals.values()),
    }


def get_weekly_trend(session: Session, weeks: int = 12) -> dict:
    """주별 importance 카운트 반환 (시계열 트렌드)."""
    cutoff = (datetime.utcnow() - timedelta(weeks=weeks)).isoformat()

    rows = session.execute(
        text(f"""
            SELECT
                TO_CHAR(DATE_TRUNC('week', published_date AT TIME ZONE 'UTC'), 'IYYY"-W"IW') AS week_label,
                importance,
                COUNT(*) AS cnt
            FROM {DB_SCHEMA}.news_articles
            WHERE (is_duplicate IS NOT TRUE AND is_self IS NOT TRUE) AND published_date >= :cutoff
            GROUP BY week_label, importance
            ORDER BY week_label
        """),
        {"cutoff": cutoff},
    ).fetchall()

    week_set: set = set()
    raw: dict = defaultdict(lambda: defaultdict(int))
    for week_label, importance_val, cnt in rows:
        week_set.add(week_label)
        raw[week_label][importance_val] = cnt

    all_weeks = sorted(week_set)
    return {
        "weeks":  all_weeks,
        "high":   [raw[w].get("high", 0)   for w in all_weeks],
        "medium": [raw[w].get("medium", 0) for w in all_weeks],
        "low":    [raw[w].get("low", 0)    for w in all_weeks],
    }


def get_activity_distribution(session: Session, days: int = 30) -> list:
    """activity_type별 카운트 반환 (중요도 breakdown 포함)."""
    cutoff = _cutoff_iso(days)

    rows = session.execute(
        text(f"""
            SELECT
                activity_type,
                COUNT(*)                                             AS total,
                COUNT(*) FILTER (WHERE importance = 'high')         AS high,
                COUNT(*) FILTER (WHERE importance = 'medium')       AS medium,
                COUNT(*) FILTER (WHERE importance = 'low')          AS low
            FROM {DB_SCHEMA}.news_articles
            WHERE (is_duplicate IS NOT TRUE AND is_self IS NOT TRUE) AND published_date >= :cutoff
            GROUP BY activity_type
            ORDER BY total DESC
        """),
        {"cutoff": cutoff},
    ).fetchall()

    grand_total = sum(r[1] for r in rows) or 1
    return [
        {
            "activity_type": r[0] or "기타",
            "total":         r[1] or 0,
            "high":          r[2] or 0,
            "medium":        r[3] or 0,
            "low":           r[4] or 0,
            "pct":           round((r[1] or 0) / grand_total * 100, 1),
        }
        for r in rows
    ]


def get_brand_activity_matrix(session: Session, days: int = 30) -> list:
    """brand × activity_type 크로스탭 (브랜드별 전략 포지셔닝 차트용)."""
    cutoff = _cutoff_iso(days)

    rows = session.execute(
        text(f"""
            SELECT
                brand,
                activity_type,
                COUNT(*)                                             AS total,
                COUNT(*) FILTER (WHERE importance = 'high')         AS high,
                COUNT(*) FILTER (WHERE importance = 'medium')       AS medium,
                COUNT(*) FILTER (WHERE importance = 'low')          AS low
            FROM {DB_SCHEMA}.news_articles
            WHERE (is_duplicate IS NOT TRUE AND is_self IS NOT TRUE) AND published_date >= :cutoff
            GROUP BY brand, activity_type
            ORDER BY brand, total DESC
        """),
        {"cutoff": cutoff},
    ).fetchall()

    # brand → {act_type: {total, high, medium, low}}
    brand_map: dict = defaultdict(lambda: defaultdict(lambda: {"total": 0, "high": 0, "medium": 0, "low": 0}))
    for brand_val, act, total, high, med, low in rows:
        brand_map[brand_val][act or "기타"] = {
            "total":  total or 0,
            "high":   high  or 0,
            "medium": med   or 0,
            "low":    low   or 0,
        }

    return [
        {"brand": b, "activities": dict(acts)}
        for b, acts in brand_map.items()
    ]


def get_brand_high_ratio(session: Session, days: int = 30) -> list:
    """브랜드별 HIGH 비중 비교 (시그널 강도 차트용)."""
    cutoff = _cutoff_iso(days)

    rows = session.execute(
        text(f"""
            SELECT
                brand,
                COUNT(*)                                         AS total,
                COUNT(*) FILTER (WHERE importance = 'high')     AS high
            FROM {DB_SCHEMA}.news_articles
            WHERE (is_duplicate IS NOT TRUE AND is_self IS NOT TRUE) AND published_date >= :cutoff
            GROUP BY brand
            ORDER BY high DESC, total DESC
        """),
        {"cutoff": cutoff},
    ).fetchall()

    return [
        {
            "brand": r[0] or "",
            "total": r[1] or 0,
            "high":  r[2] or 0,
            "pct":   round((r[2] or 0) / (r[1] or 1) * 100, 1),
        }
        for r in rows
    ]


def get_brand_insights_raw(session: Session, days: int = 30) -> dict:
    """브랜드별 전략 인사이트 카드용 원자료 수집.

    반환 형식:
    {
      brand: {
        top_act: str, top_pct: float, high_pct: float,
        top_countries: [[country, count], ...],  # top-3
        articles: [{imp, date, act, title_ko, url}, ...]  # HIGH+MEDIUM top-5
      }
    }
    """
    cutoff = _cutoff_iso(days)

    # 1) brand × activity_type 카운트
    act_rows = session.execute(
        text(f"""
            SELECT brand, activity_type, COUNT(*) AS cnt
            FROM {DB_SCHEMA}.news_articles
            WHERE (is_duplicate IS NOT TRUE AND is_self IS NOT TRUE) AND published_date >= :cutoff
            GROUP BY brand, activity_type
            ORDER BY brand, cnt DESC
        """),
        {"cutoff": cutoff},
    ).fetchall()

    # 2) 브랜드별 총계 + HIGH 카운트
    high_rows = session.execute(
        text(f"""
            SELECT brand,
                   COUNT(*) AS total,
                   COUNT(*) FILTER (WHERE importance = 'high') AS high
            FROM {DB_SCHEMA}.news_articles
            WHERE (is_duplicate IS NOT TRUE AND is_self IS NOT TRUE) AND published_date >= :cutoff
            GROUP BY brand
        """),
        {"cutoff": cutoff},
    ).fetchall()

    # 3) 브랜드별 주력 시장 top-3
    country_rows = session.execute(
        text(f"""
            SELECT brand, country, COUNT(*) AS cnt
            FROM {DB_SCHEMA}.news_articles
            WHERE (is_duplicate IS NOT TRUE AND is_self IS NOT TRUE) AND published_date >= :cutoff
            GROUP BY brand, country
            ORDER BY brand, cnt DESC
        """),
        {"cutoff": cutoff},
    ).fetchall()

    # 4) HIGH+MEDIUM 기사 상위 5건 per brand (Claude 요약용)
    art_rows = session.execute(
        text(f"""
            SELECT brand, importance, activity_type,
                   COALESCE(NULLIF(title_ko,''), LEFT(NULLIF(details,''),70), title) AS title_ko,
                   source_url, published_date::date::text AS pub_date,
                   details, country, product_name
            FROM {DB_SCHEMA}.news_articles
            WHERE (is_duplicate IS NOT TRUE AND is_self IS NOT TRUE) AND importance IN ('high', 'medium')
              AND published_date >= :cutoff
            ORDER BY brand,
                     CASE importance WHEN 'high' THEN 0 ELSE 1 END,
                     published_date DESC
        """),
        {"cutoff": cutoff},
    ).fetchall()

    # ── 조합 ──────────────────────────────────────────────
    brand_totals: dict = {}
    for r in high_rows:
        brand_totals[r[0]] = {"total": r[1] or 0, "high": r[2] or 0}

    # top activity per brand
    brand_acts: dict = defaultdict(list)
    for r in act_rows:
        brand_acts[r[0]].append((r[1] or "기타", r[2] or 0))

    # top countries per brand
    brand_countries: dict = defaultdict(list)
    for r in country_rows:
        brand_countries[r[0]].append([r[1], r[2] or 0])

    # articles per brand (max 5)
    brand_arts: dict = defaultdict(list)
    for r in art_rows:
        b = r[0]
        if len(brand_arts[b]) < 5:
            brand_arts[b].append({
                "imp":      r[1] or "",
                "act":      r[2] or "기타",
                "title_ko": r[3] or "",
                "url":      r[4] or "",
                "details":  r[6] or "",
                "date":     r[5] or "",
                "country":  r[7] or "",
                "product":  r[8] or "",
            })

    result: dict = {}
    for brand in brand_totals:
        acts = brand_acts.get(brand, [])
        top_act, top_cnt = acts[0] if acts else ("기타", 0)
        total = brand_totals[brand]["total"] or 1
        high  = brand_totals[brand]["high"]
        result[brand] = {
            "top_act":       top_act,
            "top_pct":       round(top_cnt / total * 100),
            "high_pct":      round(high / total * 100, 1),
            "top_countries": brand_countries.get(brand, [])[:3],
            "articles":      brand_arts.get(brand, []),
        }
    return result


def get_insights_cache_by_period(
    session: Session, days: int, max_age_days: int = 7
) -> dict:
    """기간 길이(days) 기준 최근 캐시 재사용 — 정확 날짜 매칭 대신 근사.

    대시보드 프리빌드가 매일 to_date=오늘로 캐시 미스 나서 20개 브랜드×3기간
    요약을 매일 재생성하던 낭비 방지. 같은 기간 길이(±2일)로 max_age_days 내
    생성된 요약을 브랜드별 최신 1건 재사용.
    """
    rows = session.execute(
        text(f"""
            SELECT DISTINCT ON (brand)
                   brand, summary, top_act, top_pct, high_pct
            FROM {DB_SCHEMA}.brand_insights
            WHERE (to_date::date - from_date::date) BETWEEN :dmin AND :dmax
              AND generated_at >= NOW() - (:age || ' days')::interval
              AND summary IS NOT NULL AND summary != ''
            ORDER BY brand, generated_at DESC
        """),
        {"dmin": days - 2, "dmax": days + 2, "age": max_age_days},
    ).fetchall()
    return {
        r[0]: {
            "summary":  r[1] or "",
            "top_act":  r[2] or "기타",
            "top_pct":  r[3] or 0,
            "high_pct": float(r[4]) if r[4] is not None else 0.0,
        }
        for r in rows
    }


def get_insights_cache(session: Session, from_date: str, to_date: str) -> dict:
    """날짜 범위 기준 캐시 조회. {brand: {summary, top_act, top_pct, high_pct}}"""
    rows = session.execute(
        text(f"""
            SELECT brand, summary, top_act, top_pct, high_pct
            FROM {DB_SCHEMA}.brand_insights
            WHERE from_date::date = :from_date
              AND to_date::date = :to_date
        """),
        {"from_date": from_date, "to_date": to_date},
    ).fetchall()
    return {
        r[0]: {
            "summary":  r[1] or "",
            "top_act":  r[2] or "기타",
            "top_pct":  r[3] or 0,
            "high_pct": float(r[4]) if r[4] is not None else 0.0,
        }
        for r in rows
    }


def upsert_insight_cache(
    session: Session, brand: str, from_date: str, to_date: str, data: dict
) -> None:
    """브랜드 인사이트 DB에 UPSERT (brand, from_date, to_date 기준)."""
    session.execute(
        text(f"""
            INSERT INTO {DB_SCHEMA}.brand_insights
                (brand, from_date, to_date, summary, top_act, top_pct, high_pct, generated_at)
            VALUES (:brand, :from_date, :to_date, :summary, :top_act, :top_pct, :high_pct, NOW())
            ON CONFLICT (brand, from_date, to_date)
            DO UPDATE SET
                summary      = EXCLUDED.summary,
                top_act      = EXCLUDED.top_act,
                top_pct      = EXCLUDED.top_pct,
                high_pct     = EXCLUDED.high_pct,
                generated_at = EXCLUDED.generated_at
        """),
        {
            "brand":     brand,
            "from_date": from_date,
            "to_date":   to_date,
            "summary":   data.get("summary", ""),
            "top_act":   data.get("top_act", "기타"),
            "top_pct":   int(data.get("top_pct", 0)),
            "high_pct":  float(data.get("high_pct", 0.0)),
        },
    )
    session.commit()


def purge_old_insights(session: Session, keep_days: int = 45) -> int:
    """오래된 brand_insights 캐시 행 정리 — UNIQUE 키가 날짜 기반이라 매일 새 행이
    쌓여 무한 증가한다. generated_at 기준 keep_days 초과분 삭제(테이블 비대 방지). 반환: 삭제행수."""
    try:
        r = session.execute(text(f"""
            DELETE FROM {DB_SCHEMA}.brand_insights
            WHERE generated_at < NOW() - (:d || ' days')::interval
        """), {"d": keep_days})
        session.commit()
        return r.rowcount or 0
    except Exception:
        session.rollback()
        return 0


# ── '지금 대응' 롤링 주간 피드 ────────────────────────────────────────────────
# 매일의 대응항목을 날짜 달고 적재 → 최근 N일치를 위로 쌓아 보여주고 오래되면 사라짐.
# 같은 사건이 날마다 재등록되지 않게 브랜드+문장유사도로 중복 제거(편중 방지의 정답:
# 하드 게이트로 억누르지 않고 피드로 자연스럽게 회전).

def _ensure_respond_feed(session) -> None:
    session.execute(text(f"""
        CREATE TABLE IF NOT EXISTS {DB_SCHEMA}.respond_feed (
            id BIGSERIAL PRIMARY KEY,
            item_date DATE NOT NULL,
            brand VARCHAR(100),
            text TEXT NOT NULL,
            urgency VARCHAR(10),
            created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
        )
    """))
    session.execute(text(
        f"CREATE INDEX IF NOT EXISTS ix_respond_feed_date "
        f"ON {DB_SCHEMA}.respond_feed (item_date DESC)"))
    session.commit()


def get_respond_feed(session: Session, days: int = 7) -> list[dict]:
    """최근 days일 '지금 대응' 항목 — 최신 날짜·최신순. 반환 [{date,brand,text,urgency}]."""
    try:
        rows = session.execute(text(f"""
            SELECT item_date::text, brand, text, urgency
            FROM {DB_SCHEMA}.respond_feed
            WHERE item_date >= CURRENT_DATE - (:d || ' days')::interval
            ORDER BY item_date DESC, created_at DESC
        """), {"d": days}).fetchall()
    except Exception:
        return []
    return [{"date": r[0], "brand": r[1], "text": r[2], "urgency": r[3]} for r in rows]


_RESP_STOP = {"우리", "및", "통해", "전략", "등", "강화", "대응", "고려", "검토", "할", "것",
              "수", "있다", "보인다", "시장", "제품", "라인", "진출", "확대", "선점", "맞대응",
              "점검", "필요", "소구", "셀퓨전씨", "선케어", "더마", "관련", "위해", "있는",
              "9월", "8월", "7월", "월", "일", "그리고", "하며", "하고", "했다", "한다"}


def _resp_tokens(text: str) -> set:
    import re as _re
    return {t for t in _re.findall(r"[가-힣A-Za-z0-9]{2,}", text or "")
            if t not in _RESP_STOP and not t.isdigit()}


def record_respond_items(session: Session, items: list) -> int:
    """오늘의 대응항목을 피드에 적재. 최근 7일 피드와 같은 브랜드+같은 사건(문장유사도
    또는 내용토큰 3+ 겹침)이면 스킵 — 리워딩된 같은 이슈가 하루 여러 번/이틀 연속으로
    중복 게시되던 문제 해결. 반환: 신규 적재 수."""
    from difflib import SequenceMatcher
    if not items:
        return 0
    try:
        _ensure_respond_feed(session)
        recent = get_respond_feed(session, days=7)   # 오늘 것 포함 → 재실행 시 재적재 방지
        for e in recent:
            e["_tok"] = _resp_tokens(e.get("text", ""))
        import datetime as _dtm
        today = _dtm.date.today().isoformat()
        added = 0
        for it in items:
            b = it.get("brand")
            txt = (it.get("text") or "").strip()
            if not txt:
                continue
            tok = _resp_tokens(txt)
            # 같은 브랜드 + 같은 사건 판정: 같은날 재등록 / 문장유사도≥0.55 / 내용토큰 3+ 겹침
            def _same_event(e):
                if e.get("brand") != b:
                    return False
                if b and e.get("date") == today:
                    return True
                if SequenceMatcher(None, e.get("text", ""), txt).ratio() >= 0.55:
                    return True
                return len(tok & e.get("_tok", set())) >= 3
            dup = any(_same_event(e) for e in recent)
            if dup:
                continue
            session.execute(text(f"""
                INSERT INTO {DB_SCHEMA}.respond_feed (item_date, brand, text, urgency)
                VALUES (CURRENT_DATE, :b, :t, :u)
            """), {"b": b, "t": txt, "u": it.get("urgency")})
            recent.append({"brand": b, "text": txt, "date": today, "_tok": tok})  # 배치 내 중복도 방지
            added += 1
        session.commit()
        return added
    except Exception:
        session.rollback()
        return 0


def purge_respond_feed(session: Session, keep_days: int = 21) -> None:
    try:
        session.execute(text(
            f"DELETE FROM {DB_SCHEMA}.respond_feed "
            f"WHERE item_date < CURRENT_DATE - (:d || ' days')::interval"), {"d": keep_days})
        session.commit()
    except Exception:
        session.rollback()


def get_brand_insights_raw_by_range(session: Session, from_date: str, to_date: str) -> dict:
    """명시적 날짜 범위 기반 브랜드 인사이트 원자료 (API 엔드포인트용)."""
    params = {"from_date": from_date, "to_date": to_date}
    date_filter = ("published_date::date >= :from_date AND published_date::date <= :to_date "
                   "AND is_self IS NOT TRUE")

    act_rows = session.execute(
        text(f"""
            SELECT brand, activity_type, COUNT(*) AS cnt
            FROM {DB_SCHEMA}.news_articles
            WHERE {date_filter}
            GROUP BY brand, activity_type
            ORDER BY brand, cnt DESC
        """), params,
    ).fetchall()

    high_rows = session.execute(
        text(f"""
            SELECT brand,
                   COUNT(*) AS total,
                   COUNT(*) FILTER (WHERE importance = 'high') AS high
            FROM {DB_SCHEMA}.news_articles
            WHERE {date_filter}
            GROUP BY brand
        """), params,
    ).fetchall()

    country_rows = session.execute(
        text(f"""
            SELECT brand, country, COUNT(*) AS cnt
            FROM {DB_SCHEMA}.news_articles
            WHERE {date_filter}
            GROUP BY brand, country
            ORDER BY brand, cnt DESC
        """), params,
    ).fetchall()

    art_rows = session.execute(
        text(f"""
            SELECT brand, importance, activity_type,
                   COALESCE(NULLIF(title_ko,''), LEFT(NULLIF(details,''),70), title) AS title_ko,
                   source_url, published_date::date::text AS pub_date, details,
                   country, product_name
            FROM {DB_SCHEMA}.news_articles
            WHERE (is_duplicate IS NOT TRUE AND is_self IS NOT TRUE) AND importance IN ('high', 'medium')
              AND {date_filter}
            ORDER BY brand,
                     CASE importance WHEN 'high' THEN 0 ELSE 1 END,
                     published_date DESC
        """), params,
    ).fetchall()

    brand_totals: dict = {r[0]: {"total": r[1] or 0, "high": r[2] or 0} for r in high_rows}
    brand_acts: dict = defaultdict(list)
    for r in act_rows:
        brand_acts[r[0]].append((r[1] or "기타", r[2] or 0))
    brand_countries: dict = defaultdict(list)
    for r in country_rows:
        brand_countries[r[0]].append([r[1], r[2] or 0])
    brand_arts: dict = defaultdict(list)
    for r in art_rows:
        b = r[0]
        if len(brand_arts[b]) < 5:
            brand_arts[b].append({
                "imp": r[1] or "", "act": r[2] or "기타",
                "title_ko": r[3] or "", "url": r[4] or "",
                "details": r[6] or "", "date": r[5] or "",
                "country": r[7] or "", "product": r[8] or "",
            })

    result: dict = {}
    for brand in brand_totals:
        acts = brand_acts.get(brand, [])
        top_act, top_cnt = acts[0] if acts else ("기타", 0)
        total = brand_totals[brand]["total"] or 1
        result[brand] = {
            "top_act":       top_act,
            "top_pct":       round(top_cnt / total * 100),
            "high_pct":      round(brand_totals[brand]["high"] / total * 100, 1),
            "top_countries": brand_countries.get(brand, [])[:3],
            "articles":      brand_arts.get(brand, []),
        }
    return result


# ── 브랜드×국가 인사이트 (히트맵 셀 드릴다운) ────────────────────────────────

def get_brand_country_insight_cache(
    session: Session, brand: str, country: str, from_date: str, to_date: str
) -> "dict | None":
    """브랜드×국가×날짜범위 캐시 조회. 없으면 None."""
    row = session.execute(
        text(f"""
            SELECT summary, high_count, med_count
            FROM {DB_SCHEMA}.brand_country_insights
            WHERE brand = :brand
              AND country = :country
              AND from_date::date = :from_date
              AND to_date::date = :to_date
        """),
        {"brand": brand, "country": country, "from_date": from_date, "to_date": to_date},
    ).fetchone()
    if not row or not (row[0] or "").strip():
        return None
    return {
        "summary":    row[0],
        "high_count": row[1] or 0,
        "med_count":  row[2] or 0,
    }


def upsert_brand_country_insight(
    session: Session, brand: str, country: str,
    from_date: str, to_date: str, data: dict
) -> None:
    """브랜드×국가 인사이트 UPSERT (brand, country, from_date, to_date 기준)."""
    session.execute(
        text(f"""
            INSERT INTO {DB_SCHEMA}.brand_country_insights
                (brand, country, from_date, to_date, summary, high_count, med_count, generated_at)
            VALUES (:brand, :country, :from_date, :to_date, :summary, :high_count, :med_count, NOW())
            ON CONFLICT (brand, country, from_date, to_date)
            DO UPDATE SET
                summary      = EXCLUDED.summary,
                high_count   = EXCLUDED.high_count,
                med_count    = EXCLUDED.med_count,
                generated_at = EXCLUDED.generated_at
        """),
        {
            "brand":      brand,
            "country":    country,
            "from_date":  from_date,
            "to_date":    to_date,
            "summary":    data.get("summary", ""),
            "high_count": int(data.get("high_count", 0)),
            "med_count":  int(data.get("med_count", 0)),
        },
    )
    session.commit()


def get_brand_country_articles(
    session: Session, brand: str, country: str, from_date: str, to_date: str
) -> list:
    """해당 브랜드×국가의 HIGH/MED 기사 (요약 입력용). [{imp, act, title_ko, details, date}]"""
    rows = session.execute(
        text(f"""
            SELECT importance, activity_type,
                   COALESCE(NULLIF(title_ko,''), LEFT(NULLIF(details,''),70), title) AS title_ko,
                   published_date::date::text AS pub_date, details
            FROM {DB_SCHEMA}.news_articles
            WHERE (is_duplicate IS NOT TRUE AND is_self IS NOT TRUE) AND importance IN ('high', 'medium')
              AND LOWER(brand) = :brand
              AND country = :country
              AND published_date::date >= :from_date
              AND published_date::date <= :to_date
            ORDER BY CASE importance WHEN 'high' THEN 0 ELSE 1 END,
                     published_date DESC
            LIMIT 12
        """),
        {"brand": brand.lower(), "country": country.upper(),
         "from_date": from_date, "to_date": to_date},
    ).fetchall()
    return [
        {
            "imp":      r[0] or "",
            "act":      r[1] or "기타",
            "title_ko": r[2] or "",
            "date":     r[3] or "",
            "details":  r[4] or "",
        }
        for r in rows
    ]


def get_country_signal_stats(session: Session, days: int = 30) -> dict:
    """국가별 신호 통계 반환 (세계지도용). {CC: {total, high, medium}}

    드릴다운(get_high_articles)과 동일 기준으로 집계 → '마커는 있는데 눌러도 없음'
    불일치 제거. HIGH/MEDIUM만, incidental medium 제외, 정상 2자리 국가코드만.
    total = high + medium(클릭 가능한 건수).
    """
    cutoff = _cutoff_iso(days)
    rows = session.execute(
        text(f"""
            SELECT country,
                   COUNT(*) FILTER (WHERE importance = 'high') AS high,
                   COUNT(*) FILTER (WHERE importance = 'medium'
                       AND (brand_focus IS NULL OR brand_focus NOT IN ('incidental','unrelated'))) AS medium
            FROM {DB_SCHEMA}.news_articles
            WHERE (is_duplicate IS NOT TRUE AND is_self IS NOT TRUE) AND published_date >= :cutoff
              AND importance IN ('high', 'medium')
              AND country ~ '^[A-Z]{{2}}$'          -- null·global·LATAM 등 오분류 코드 제외
              AND (brand_focus IS NULL OR brand_focus NOT IN ('incidental','unrelated') OR importance = 'high')
            GROUP BY country
        """),
        {"cutoff": cutoff},
    ).fetchall()
    out = {}
    for r in rows:
        hi, med = r[1] or 0, r[2] or 0
        if hi + med == 0:
            continue
        out[r[0]] = {"total": hi + med, "high": hi, "medium": med}
    return out


def get_ingredient_trends(session: Session, days: int = 30, limit: int = 15) -> list[dict]:
    """경쟁사 성분·포뮬러 지형 — 최근 N일 언급 성분 집계.

    반환: [{ingredient, mentions, brand_cnt, brands:[...]}], 언급수 desc.
    key_ingredients(쉼표구분)를 unnest → 성분별 언급수·주도 브랜드. incidental 제외.
    """
    cutoff = _cutoff_iso(days)
    try:
        rows = session.execute(text(f"""
            WITH ing AS (
                SELECT brand,
                       btrim(unnest(string_to_array(key_ingredients, ','))) AS ingredient
                FROM {DB_SCHEMA}.news_articles
                WHERE (is_duplicate IS NOT TRUE AND is_self IS NOT TRUE) AND published_date >= :cutoff
                  AND key_ingredients IS NOT NULL AND key_ingredients <> ''
                  AND (brand_focus IS NULL OR brand_focus NOT IN ('incidental','unrelated'))
            )
            SELECT ingredient, COUNT(*) AS mentions,
                   COUNT(DISTINCT brand) AS brand_cnt,
                   array_agg(DISTINCT brand) AS brands
            FROM ing
            WHERE char_length(ingredient) >= 2
              -- AI 추출 노이즈(null/none 등) 제거: '성분 지형'에 성분명 없는 항목 오노출 방지
              AND lower(ingredient) NOT IN ('null','none','n/a','na','nan','-','undefined','기타','없음')
            GROUP BY ingredient
            ORDER BY mentions DESC, brand_cnt DESC
            LIMIT :lim
        """), {"cutoff": cutoff, "lim": limit}).fetchall()
    except Exception:
        return []
    return [{"ingredient": r[0], "mentions": r[1] or 0,
             "brand_cnt": r[2] or 0, "brands": list(r[3] or [])} for r in rows]


def get_negative_signals(session: Session, days: int = 30, limit: int = 20) -> list[dict]:
    """경쟁사 악재(negative sentiment) 목록 — '기회 신호'. 브랜드 무관 업종·증시 노이즈 제외.

    정합성: 분류기가 '패션·섬유주 약세'(→VT), 'K뷰티 가품 글로벌화'(→조선미녀) 같은
    업종·시장 전반 기사를 특정 브랜드 악재로 오태깅하는 경우가 많아(대부분 실적_공시),
    업종/증시/가품 키워드 블록리스트로 걸러 브랜드 고유 악재만 노출한다.
    (정교한 연관도 임계값은 분류단 개선 과제 — 여기선 표시 계층에서 1차 방어.)
    """
    cutoff = _cutoff_iso(days)
    try:
        rows = session.execute(text(f"""
            SELECT brand, country, activity_type,
                   COALESCE(NULLIF(title_ko,''), title) AS title,
                   details, source_url, published_date::date::text, importance
            FROM {DB_SCHEMA}.news_articles
            WHERE (is_duplicate IS NOT TRUE AND is_self IS NOT TRUE) AND sentiment = 'negative'
              AND published_date >= :cutoff
              AND (brand_focus IS NULL OR brand_focus NOT IN ('incidental','unrelated'))
              AND importance IN ('high', 'medium')
              -- 업종·증시·가품 등 브랜드 무관 노이즈 제외(제목 기준 1차 방어)
              AND COALESCE(title_ko, title) !~ '패션·섬유|뷰티주|증시|코스피|코스닥|종목|급등|급락|가품|위조|짝퉁|기권'
            ORDER BY CASE importance WHEN 'high' THEN 0 ELSE 1 END, published_date DESC
            LIMIT :lim
        """), {"cutoff": cutoff, "lim": limit}).fetchall()
    except Exception:
        return []
    return [{"brand": r[0], "country": r[1], "activity_type": r[2], "title": r[3] or "",
             "details": r[4] or "", "source_url": r[5] or "", "date": r[6] or "",
             "importance": r[7] or ""} for r in rows]


def get_channel_moves(session: Session, days: int = 90, limit: int = 8) -> list[dict]:
    """새로 열리는 판매 경로 — 특정 브랜드 기사가 아니라 '판이 바뀌는' 유통 뉴스.

    브랜드별 집계는 brand_focus가 incidental/unrelated인 기사를 전부 제외한다.
    그런데 "배달앱이 화장품을 판다", "세포라가 K뷰티 코너를 깐다" 같은 기사는
    주인공이 브랜드가 아니라 채널이라 unrelated로 떨어지고, 결과적으로 저장만 되고
    화면에는 한 번도 안 나왔다. 기획팀 채점(2026-11-04)에서 이런 기사를 가장
    높게 평가했기에, 집계에서 빠진 바로 그 조건을 역으로 끌어와 따로 보여준다.

    활동유형은 유통_채널로 한정한다. 신시장_진출까지 넓히면 증시·스포츠 오분류가
    섞여 들어온다(분류단에서 정리 중인 영역이라 표시 계층에서 좁게 잡는다).
    """
    cutoff = _cutoff_iso(days)
    try:
        rows = session.execute(text(f"""
            SELECT DISTINCT ON (COALESCE(NULLIF(title_ko,''), title))
                   COALESCE(NULLIF(title_ko,''), title) AS title,
                   country, details, source_url, source_name,
                   published_date::date::text, strategic_score
            FROM {DB_SCHEMA}.news_articles
            WHERE is_duplicate IS NOT TRUE
              AND activity_type = '유통_채널'
              AND brand_focus IN ('incidental', 'unrelated')
              AND strategic_score >= 55
              AND published_date >= :cutoff
              -- 증시·연예·개인후기 노이즈 1차 방어(분류 점수와 별개로 제목에서 거른다)
              AND COALESCE(title_ko, title) !~ '증시|코스피|코스닥|종목|목표주가|주가|리뷰|후기|언박싱'
            ORDER BY COALESCE(NULLIF(title_ko,''), title), strategic_score DESC
        """), {"cutoff": cutoff}).fetchall()
    except Exception:
        return []
    out = [{"title": r[0] or "", "country": r[1] or "", "details": r[2] or "",
            "source_url": r[3] or "", "source_name": r[4] or "",
            "date": r[5] or "", "score": r[6] or 0} for r in rows]
    out.sort(key=lambda x: (x["date"], x["score"]), reverse=True)
    return out[:limit]


def get_retail_performance(session: Session, days: int = 21) -> dict:
    """브랜드별 아마존 성과 — 서사의 '잘 나간다' 실측. 핵심영역(선·BB·베이스) 특화 강조.

    반환: {brand: {overall best fields.., is_core, core:{category,rank,rating,reviews,product}|None}}.
    overall=전 카테고리 최고순위, core=셀퓨전씨 핵심영역 내 최고순위(있으면). 없으면 {}.
    """
    cutoff = _cutoff_iso(days)
    try:
        rows = session.execute(text(f"""
            SELECT brand, country, category, product_name, rank, rating,
                   review_count, product_url, COALESCE(is_core, FALSE)
            FROM {DB_SCHEMA}.retail_rankings
            WHERE brand IS NOT NULL AND rank IS NOT NULL
              AND capture_date = (SELECT MAX(capture_date) FROM {DB_SCHEMA}.retail_rankings)
        """), {}).fetchall()
        # 주: 예전엔 서브쿼리에 capture_date>=cutoff를 넣어, 스크래핑이 cutoff보다
        # 오래 멈추면 MAX가 NULL→전체 빈값이 됐다. 실제 최신 스냅샷을 항상 쓰도록 변경.
    except Exception:
        return {}
    by_brand: dict = {}
    for r in rows:
        item = {"country": r[1], "category": r[2], "product": r[3], "rank": r[4],
                "rating": float(r[5]) if r[5] is not None else None,
                "review_count": r[6], "url": r[7] or "", "is_core": bool(r[8])}
        by_brand.setdefault(r[0], []).append(item)
    out: dict = {}
    for brand, items in by_brand.items():
        best = min(items, key=lambda x: x["rank"])
        cores = [x for x in items if x["is_core"]]
        core = min(cores, key=lambda x: x["rank"]) if cores else None
        by_cc: dict = {}
        for it in items:
            cc = it["country"]
            if cc not in by_cc or it["rank"] < by_cc[cc]["rank"]:
                by_cc[cc] = it
        out[brand] = {**best, "core": core, "by_country": by_cc, "by_category": items}
    return out


def get_retail_rank_history(session: Session, days: int = 30) -> list[dict]:
    """브랜드별 아마존 순위 시계열 — 일별 최고순위 추이. '누가 뜨고 지는지'.

    반환: [{brand, dates:[...], ranks:[...], latest, first, delta(개선=+), category}], 개선순.
    delta = first_rank - latest_rank (순위 낮아지면=개선, +값).
    """
    cutoff = _cutoff_iso(days)
    try:
        rows = session.execute(text(f"""
            SELECT brand, capture_date::text, MIN(rank) AS best
            FROM {DB_SCHEMA}.retail_rankings
            WHERE is_monitored AND rank IS NOT NULL AND capture_date >= :cutoff
            GROUP BY brand, capture_date
            ORDER BY brand, capture_date
        """), {"cutoff": cutoff}).fetchall()
    except Exception:
        return []
    by: dict = {}
    for brand, d, best in rows:
        o = by.setdefault(brand, {"brand": brand, "dates": [], "ranks": []})
        o["dates"].append(d)
        o["ranks"].append(int(best))
    # 최신 최고순위 노드의 국가·카테고리 붙이기(정합성: 순위는 국가·카테고리별 값이라
    # 맥락 없이 '#2'만 보이면 시장 전체 1등처럼 오해됨 → 국가+카테고리를 함께 노출)
    cats = {}
    try:
        for r in session.execute(text(f"""
            SELECT DISTINCT ON (brand) brand, category, country FROM {DB_SCHEMA}.retail_rankings
            WHERE is_monitored AND rank IS NOT NULL AND capture_date >= :cutoff
            ORDER BY brand, capture_date DESC, rank ASC
        """), {"cutoff": cutoff}).fetchall():
            cats[r[0]] = (r[1], r[2])
    except Exception:
        pass
    out = []
    for brand, o in by.items():
        rk = o["ranks"]
        if len(rk) < 2:
            continue
        o["latest"] = rk[-1]
        o["first"] = rk[0]
        o["delta"] = rk[0] - rk[-1]     # +면 순위 상승(개선)
        _cat, _cc = cats.get(brand, ("", ""))
        o["category"] = _cat
        o["country"] = _cc
        out.append(o)
    out.sort(key=lambda x: (x["latest"], -x["delta"]))   # 현재 순위 좋고 개선된 순
    return out


def get_retail_landscape(session: Session, days: int = 21, limit: int = 20) -> list[dict]:
    """아마존 리테일 지형 — 카테고리별 상위 K뷰티 제품(모니터링+메이저). 대시보드용."""
    cutoff = _cutoff_iso(days)
    try:
        rows = session.execute(text(f"""
            WITH recent AS (
                SELECT category, brand, is_monitored, product_name, rank, rating, review_count, product_url,
                       ROW_NUMBER() OVER (PARTITION BY category, brand, product_name
                           ORDER BY capture_date DESC) rn
                FROM {DB_SCHEMA}.retail_rankings
                WHERE capture_date >= :cutoff AND rank IS NOT NULL
            )
            SELECT category, brand, is_monitored, product_name, rank, rating, review_count, product_url
            FROM recent WHERE rn = 1
            ORDER BY rank ASC
            LIMIT :lim
        """), {"cutoff": cutoff, "lim": limit}).fetchall()
    except Exception:
        return []
    return [{"category": r[0], "brand": r[1], "is_monitored": bool(r[2]), "product": r[3],
             "rank": r[4], "rating": float(r[5]) if r[5] is not None else None,
             "review_count": r[6], "url": r[7] or ""} for r in rows]


def get_oliveyoung_movers(session: Session, limit: int = 12) -> list[dict]:
    """올리브영 국내 급변동 — 최신 스냅샷에서 전일 대비 순위 변동 큰 상품. '국내에서 누가 뜨고 지나'.

    반환: [{category, rank, prev_rank, delta, goods_name, brand, is_monitored, is_ours}], |delta|순.
    delta>0 = 순위 상승(개선). 전체 카테고리는 중복이라 제외(세부 카테고리만).
    """
    try:
        cap = session.execute(text(
            f"SELECT MAX(capture_date) FROM {DB_SCHEMA}.oliveyoung_rankings")).scalar()
        if not cap:
            return []
        rows = session.execute(text(f"""
            SELECT category, rank_position, prev_rank, delta, goods_name,
                   brand, is_monitored, is_ours
            FROM {DB_SCHEMA}.oliveyoung_rankings
            WHERE capture_date = :cap AND category <> '전체'
              AND delta IS NOT NULL AND delta <> 0
            ORDER BY ABS(delta) DESC, rank_position ASC
            LIMIT :lim
        """), {"cap": cap, "lim": limit}).fetchall()
    except Exception:
        return []
    return [{"category": r[0], "rank": r[1], "prev_rank": r[2], "delta": r[3],
             "goods_name": r[4] or "", "brand": r[5], "is_monitored": bool(r[6]),
             "is_ours": bool(r[7])} for r in rows]


def get_oliveyoung_category_rank(session: Session, category: str = "선케어",
                                 limit: int = 15) -> dict:
    """올리브영 특정 카테고리(기본 선케어=셀퓨전씨 간판) 국내 최신 랭킹 Top N.

    반환: {category, capture_date, entries:[{rank, delta, goods_name, brand, is_monitored, is_ours}]}.
    """
    try:
        cap = session.execute(text(
            f"SELECT MAX(capture_date) FROM {DB_SCHEMA}.oliveyoung_rankings")).scalar()
        if not cap:
            return {"category": category, "capture_date": None, "entries": []}
        rows = session.execute(text(f"""
            SELECT rank_position, delta, goods_name, brand, is_monitored, is_ours
            FROM {DB_SCHEMA}.oliveyoung_rankings
            WHERE capture_date = :cap AND category = :cat
            ORDER BY rank_position ASC
            LIMIT :lim
        """), {"cap": cap, "cat": category, "lim": limit}).fetchall()
    except Exception:
        return {"category": category, "capture_date": None, "entries": []}
    return {
        "category": category, "capture_date": str(cap),
        "entries": [{"rank": r[0], "delta": r[1], "goods_name": r[2] or "",
                     "brand": r[3], "is_monitored": bool(r[4]), "is_ours": bool(r[5])}
                    for r in rows],
    }


def get_self_position(session: Session) -> dict:
    """자사(셀퓨전씨) 위치 — 올영 제품 성과 + 리뷰 강약점 + 경쟁사 대비 벤치.

    반환: {products:[top by review], pos:[], neg:[], self_avg, comp_avg,
           self_news_30d, comp_median_news, oy_ranked}. 데이터 없으면 최소 dict.
    """
    import json as _json
    out = {"products": [], "pos": [], "neg": [], "self_avg": None, "comp_avg": None,
           "self_news_30d": 0, "comp_median_news": 0, "oy_ranked": 0}
    try:
        rows = session.execute(text(f"""
            SELECT product_name, review_cnt, avg_score, repurchase_pct
            FROM {DB_SCHEMA}.self_channel_products
            WHERE review_cnt IS NOT NULL
            ORDER BY review_cnt DESC LIMIT 6
        """)).fetchall()
        out["products"] = [{"product_name": r[0] or "", "review_cnt": r[1],
                            "avg_score": r[2], "repurchase_pct": r[3]} for r in rows]
        # 자사 평균 평점(리뷰수 가중)
        wr = session.execute(text(f"""
            SELECT SUM(avg_score*review_cnt)/NULLIF(SUM(review_cnt),0)
            FROM {DB_SCHEMA}.self_channel_products WHERE avg_score IS NOT NULL AND review_cnt>0
        """)).scalar()
        out["self_avg"] = round(float(wr), 2) if wr is not None else None
        meta = session.execute(text(
            f"SELECT payload FROM {DB_SCHEMA}.self_channel_meta WHERE id=1")).scalar()
        if meta:
            d = _json.loads(meta)
            out["pos"], out["neg"] = d.get("pos", [])[:6], d.get("neg", [])[:6]
    except Exception:
        pass
    try:
        # 경쟁사 올영 평균 평점(벤치)
        ca = session.execute(text(f"""
            SELECT AVG(avg_score) FROM {DB_SCHEMA}.oliveyoung_reviews
            WHERE avg_score IS NOT NULL AND is_ours IS NOT TRUE
              AND capture_date = (SELECT MAX(capture_date) FROM {DB_SCHEMA}.oliveyoung_reviews)
        """)).scalar()
        out["comp_avg"] = round(float(ca), 2) if ca is not None else None
    except Exception:
        pass
    try:
        # 노출 격차: 자사 뉴스 vs 경쟁사 중앙값(최근 30일)
        out["self_news_30d"] = session.execute(text(f"""
            SELECT COUNT(*) FROM {DB_SCHEMA}.news_articles
            WHERE is_self IS TRUE AND published_date >= NOW()-interval '30 days'
        """)).scalar() or 0
        med = session.execute(text(f"""
            SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY c) FROM (
              SELECT brand, COUNT(*) c FROM {DB_SCHEMA}.news_articles
              WHERE is_self IS NOT TRUE AND is_duplicate IS NOT TRUE
                AND published_date >= NOW()-interval '30 days'
                AND (brand_focus NOT IN ('incidental','unrelated') OR brand_focus IS NULL)
              GROUP BY brand) t
        """)).scalar()
        out["comp_median_news"] = int(med) if med is not None else 0
        out["oy_ranked"] = session.execute(text(f"""
            SELECT COUNT(*) FROM {DB_SCHEMA}.oliveyoung_rankings WHERE is_ours IS TRUE
              AND capture_date = (SELECT MAX(capture_date) FROM {DB_SCHEMA}.oliveyoung_rankings)
        """)).scalar() or 0
    except Exception:
        pass
    # ── 같은 축 비교 ── 리뷰 점수·뉴스 건수 둘로는 '우리가 어디쯤인지'를 못 본다.
    # 경쟁사를 재는 지표(해외판매·검색·선반순위)로 자사도 똑같이 잰다.
    try:    # 아마존 — 자사 상품의 카테고리 순위
        r = session.execute(text(f"""
            SELECT country, category, rank, rating, review_count, product_name
            FROM {DB_SCHEMA}.retail_rankings
            WHERE brand = 'CellFusionC'
              AND capture_date = (SELECT MAX(capture_date) FROM {DB_SCHEMA}.retail_rankings
                                  WHERE brand = 'CellFusionC')
            ORDER BY rank LIMIT 1""")).fetchone()
        if r:
            peers = session.execute(text(f"""
                SELECT brand, rank, rating FROM {DB_SCHEMA}.retail_rankings
                WHERE retailer='amazon' AND country=:c AND category=:g AND brand IS NOT NULL
                  AND capture_date=(SELECT MAX(capture_date) FROM {DB_SCHEMA}.retail_rankings
                                    WHERE category=:g)
                ORDER BY rank LIMIT 8"""), {"c": r[0], "g": r[1]}).fetchall()
            out["amazon"] = {"country": r[0], "category": r[1], "rank": r[2],
                             "rating": float(r[3]) if r[3] else None,
                             "reviews": r[4], "product": r[5] or "",
                             "peers": [{"brand": x[0], "rank": x[1],
                                        "rating": float(x[2]) if x[2] else None} for x in peers]}
    except Exception as e:
        session.rollback(); logger.warning("자사 아마존 조회 실패: %s", e)

    try:    # 검색 수요 — 국내(네이버)·해외(구글)를 경쟁사와 나란히
        for key, tbl, col in (("naver", "search_trends", "ratio"),
                              ("google", "google_trends", "ratio")):
            rows = session.execute(text(f"""
                SELECT term, ROUND(AVG({col}))::int v FROM {DB_SCHEMA}.{tbl}
                WHERE period >= CURRENT_DATE - 30 GROUP BY 1 ORDER BY v DESC NULLS LAST"""))                .fetchall()
            rank = [x[0] for x in rows]
            out[key] = {"self": next((x[1] for x in rows if x[0] == "CellFusionC"), None),
                        "rank": (rank.index("CellFusionC") + 1) if "CellFusionC" in rank else None,
                        "total": len(rank),
                        "top": [{"brand": x[0], "v": x[1]} for x in rows[:5]]}
    except Exception as e:
        session.rollback(); logger.warning("자사 검색 조회 실패: %s", e)

    try:    # 올리브영 선반 — 같은 카테고리 비교군 안에서의 위치
        out["shelf"] = get_shelf_position(session).get("categories", [])
    except Exception as e:
        session.rollback(); logger.warning("자사 선반 위치 조회 실패: %s", e)

    return out


def get_product_ingredient_intel(session: Session, limit: int = 10) -> list[dict]:
    """제품 전성분 인텔 — 핵심성분·효능·피부타입·대응각. 실측(올영/아마존) 우선.

    key_ingredients가 의미 있는 것만(추정 불가 제외). 반환 [{brand,product_name,category,
    key_ingredients,benefits,skin_types,our_angle,source,is_estimated}].
    """
    try:
        rows = session.execute(text(f"""
            SELECT brand, product_name, category, key_ingredients, benefits,
                   skin_types, our_angle, source, is_estimated
            FROM {DB_SCHEMA}.product_ingredients
            WHERE key_ingredients IS NOT NULL AND btrim(key_ingredients) NOT IN ('', '추정 불가')
            ORDER BY is_estimated ASC, updated_at DESC
            LIMIT :lim
        """), {"lim": limit}).fetchall()
    except Exception:
        return []
    return [{"brand": r[0], "product_name": r[1] or "", "category": r[2] or "",
             "key_ingredients": r[3] or "", "benefits": r[4] or "", "skin_types": r[5] or "",
             "our_angle": r[6] or "", "source": r[7] or "", "is_estimated": bool(r[8])}
            for r in rows]


def get_oliveyoung_review_landscape(session: Session, limit: int = 10) -> list[dict]:
    """올리브영 국내 리뷰 감성 — 경쟁사 제품별 평점·긍정/부정 키워드. '왜 잘나가나 / 약점=공략'.

    반환: [{category, brand_name, brand, is_monitored, is_ours, rank, review_count,
            avg_score, pos:[words], neg:[words]}]. 선케어(간판) 우선 → 평점 낮은순(약점=기회).
    """
    import json as _json
    try:
        cap = session.execute(text(
            f"SELECT MAX(capture_date) FROM {DB_SCHEMA}.oliveyoung_reviews")).scalar()
        if not cap:
            return []
        rows = session.execute(text(f"""
            SELECT category, brand_name, brand, is_monitored, is_ours, rank_position,
                   review_count, avg_score, positive_keywords, negative_keywords
            FROM {DB_SCHEMA}.oliveyoung_reviews
            WHERE capture_date = :cap AND review_count IS NOT NULL
            ORDER BY (category = '선케어') DESC, avg_score ASC NULLS LAST
            LIMIT :lim
        """), {"cap": cap, "lim": limit}).fetchall()
    except Exception:
        return []

    def _words(js):
        try:
            return [k["word"] for k in _json.loads(js or "[]") if k.get("word")][:5]
        except Exception:
            return []

    return [{"category": r[0], "brand_name": r[1] or "", "brand": r[2],
             "is_monitored": bool(r[3]), "is_ours": bool(r[4]), "rank": r[5],
             "review_count": r[6], "avg_score": float(r[7]) if r[7] is not None else None,
             "pos": _words(r[8]), "neg": _words(r[9])} for r in rows]


_OUR_AREA = {"선케어", "BB크림", "CC크림", "파운데이션", "틴티드모이스처", "DD크림"}
_BROAD_CATS = {"뷰티"}   # 광역 노드(전문 카테고리 아님 — 순위 해석 주의)
_TREND_ING = {"PDRN", "엑소좀", "콜라겐", "레티놀", "센텔라", "나이아신아마이드",
              "시카", "펩타이드", "히알루론산"}


def _why_drivers(move: dict, perf: dict, ingredients: list) -> list:
    """순위/화제가 '왜 높은지'를 다른 신호로 설명 — 퍼즐 시너지. 최대 3개."""
    d = []
    act = (move or {}).get("activity_type", "")
    rt = (perf or {}).get("retail") or {}
    _act_label = {"신제품_런칭": "🆕 신제품 출시", "인플루언서_협업": "📱 인플루언서 협업",
                  "유통_채널": "🏪 신규 유통 입점", "신시장_진출": "🌏 신시장 진출",
                  "가격_프로모션": "🏷 프로모션·가격", "투자_BD": "💰 투자·BD"}
    if act in _act_label:
        d.append(_act_label[act])
    if perf.get("search_spike"):
        d.append(f"🔍 검색 {perf['search_spike']}배↑")
    for i in (ingredients or []):
        if any(t in i for t in _TREND_ING):
            d.append(f"🧪 트렌드성분 {i}")
            break
    rev, rate = rt.get("reviews"), rt.get("rating")
    if rev and rev >= 10000 and rate and rate >= 4.5:
        d.append("⭐ 리뷰 축적 스테디셀러")
    elif rev is not None and rev < 1500 and rt.get("rank") and rt["rank"] <= 20:
        d.append("🚀 신상 급부상")
    if perf.get("export_yoy") is not None and perf["export_yoy"] >= 15:
        d.append(f"📦 수출 +{perf['export_yoy']:.0f}%")
    if perf.get("momentum") and perf["momentum"] >= 2:
        d.append("📈 모멘텀 급등")
    return d[:3] or ["관찰 초기 신호"]


def _signal_read(sc, n_arts, spike, mom, retail) -> dict:
    """리테일↔뉴스↔검색 교차 판독 — 신호 연결에서 나오는 한 줄 인사이트.

    반환: {label, tone, why}. tone: hot(3박자)/opp(PR우세=기회)/stealth(숨은강자)/grow(성장중).
    """
    strong_news = (sc or 0) >= 60 or (n_arts or 0) >= 4
    hot_demand = (spike and spike >= 1.5) or (mom and mom >= 1.5)
    has_retail = bool(retail and retail.get("rank") and retail["rank"] <= 50)
    buzz = strong_news or hot_demand
    if buzz and has_retail:
        return {"tone": "hot", "label": "🔥 실판매까지 검증된 급상승",
                "why": "뉴스·검색·리테일 3박자 — 즉시 대응"}
    if buzz and not has_retail:
        return {"tone": "opp", "label": "📢 화제성 대비 실판매 약함(PR 우세)",
                "why": "발표·검색은 뜨나 아마존 순위권 밖 — 우리가 실판매로 추월할 기회"}
    if has_retail and not buzz:
        return {"tone": "stealth", "label": "🥷 조용한 실판매 강자",
                "why": "보도 잠잠한데 리테일 상위 — 과소평가, 경계 필요"}
    return {"tone": "grow", "label": "🌱 성장 초기 신호",
            "why": "단일 축 신호 — 추이 관찰"}


def get_brand_signal_summary(session: Session, limit: int = 12) -> list[dict]:
    """브랜드별 '직관적' 신호 요약 — 불투명 스코어 대신 실수치+라벨.

    각 신호가 '무슨 수치·숫자·방향'을 글자로: 기사(모멘텀)·검색(수요)·재무·상표·리테일.
    반환: [{brand, tier, signals:[{icon,kind,text,tone}], sort}]. 내부 정렬만, 화면엔 원본수치.
    """
    # 소스별 실수치 인덱싱
    mom = {m["brand"]: m for m in (compute_brand_momentum(session) or [])}
    spikes: dict = {}
    for sp in (get_google_spikes(session) or []):
        b, r = sp.get("brand"), sp.get("spike_ratio")
        if b and (b not in spikes or (r or 0) > spikes[b]["spike_ratio"]):
            spikes[b] = sp
    fins = {f["brand"]: f for f in (get_nice_financials(session) or [])}
    tm = {t["brand"]: t for t in (get_trademark_signals(session, months=3, limit=200).get("brands") or [])}
    retail = get_retail_performance(session) or {}

    from config.brands import ALL_BRANDS, TIER1_BRANDS
    out = []
    for brand in ALL_BRANDS:
        sig = []
        m = mom.get(brand)
        if m and m.get("recent_4w"):
            ratio = m.get("momentum") or 1.0
            tone = "up" if ratio >= 1.5 else ("down" if ratio <= 0.7 else "flat")
            arw = "▲" if ratio >= 1.5 else ("▼" if ratio <= 0.7 else "")
            sig.append({"icon": "📰", "kind": "기사",
                        "text": f"기사 {m['recent_4w']}건 (4주, {ratio:.1f}배{arw})", "tone": tone})
        sp = spikes.get(brand)
        if sp and (sp.get("spike_ratio") or 0) >= 1.5:
            sig.append({"icon": "🔍", "kind": "검색",
                        "text": f"검색 {sp['spike_ratio']:.1f}배↑ ({sp.get('geo','')})", "tone": "up"})
        f = fins.get(brand)
        if f:
            ys = f["years"]
            yoy = None
            for a, b in ((2025, 2024), (2024, 2023)):
                if ys.get(a, {}).get("revenue") and ys.get(b, {}).get("revenue"):
                    yoy = (ys[a]["revenue"] / ys[b]["revenue"] - 1) * 100
                    break
            if yoy is not None:
                sig.append({"icon": "💰", "kind": "재무",
                            "text": f"매출 {yoy:+.0f}%", "tone": "up" if yoy >= 10 else ("down" if yoy <= -5 else "flat")})
        t = tm.get(brand)
        if t and t.get("recent"):
            sig.append({"icon": "🪧", "kind": "상표",
                        "text": f"상표 {t.get('country','')} {t['recent']}건", "tone": "up"})
        rt = retail.get(brand)
        if rt and rt.get("rank"):
            cat = "뷰티" if rt.get("category") in ("뷰티",) else rt.get("category", "")
            sig.append({"icon": "🛒", "kind": "리테일",
                        "text": f"아마존 {cat} #{rt['rank']}", "tone": "up" if rt["rank"] <= 20 else "flat"})
        if not sig:
            continue
        sort = (m.get("_sort_score", 0) if m else 0) + (len(sig) * 5)
        out.append({"brand": brand, "tier": 1 if brand in TIER1_BRANDS else 2,
                    "signals": sig, "sort": sort})
    out.sort(key=lambda x: x["sort"], reverse=True)
    return out[:limit]


def get_opportunity_stories(session: Session, days: int = 30, limit: int = 8) -> list[dict]:
    """핵심 서사 체인 합성 — (브랜드×국가)별 '무브→제품/성분→성과프록시'를 한 카드로.

    체인: 어느 나라 · 어느 브랜드 · 어떻게(무브) · 무슨 제품/성분 · 잘 나가나(성과프록시).
    '우리가 할 것'(action)은 상위 레이어(S2, AI)에서 채움. 여기선 결정적 데이터만.
    반환: [{brand, country, country_name, move:{...}, products:[...], ingredients:[...],
            has_negative, perf:{search_spike, export_yoy, momentum}, opp_score}]
    """
    cutoff = _cutoff_iso(days)
    try:
        rows = session.execute(text(f"""
            WITH arts AS (
                SELECT brand, country, activity_type, importance,
                       COALESCE(strategic_score, 0) AS sc,
                       COALESCE(NULLIF(title_ko,''), title) AS title,
                       details, source_url,
                       published_date::date::text AS pub_date,
                       product_name, key_ingredients,
                       ROW_NUMBER() OVER (PARTITION BY brand, country
                           ORDER BY (importance='high') DESC,
                                    COALESCE(strategic_score,0) DESC,
                                    published_date DESC) AS rn,
                       SUM(COALESCE(strategic_score,0)) OVER (PARTITION BY brand, country) AS cell_score,
                       COUNT(*) OVER (PARTITION BY brand, country) AS n_arts,
                       BOOL_OR(sentiment='negative') OVER (PARTITION BY brand, country) AS has_neg
                FROM {DB_SCHEMA}.news_articles
                WHERE (is_duplicate IS NOT TRUE AND is_self IS NOT TRUE) AND published_date >= :cutoff
                  AND importance IN ('high','medium')
                  AND (brand_focus IS NULL OR brand_focus NOT IN ('incidental','unrelated'))
                  AND activity_type NOT IN ('실적_공시')  -- 실적·공시 store-only
                  AND country ~ '^[A-Z]{{2}}$'
            )
            SELECT brand, country, activity_type, importance, sc, title, details,
                   source_url, pub_date, product_name, key_ingredients,
                   cell_score, n_arts, has_neg
            FROM arts WHERE rn = 1
            ORDER BY cell_score DESC
            LIMIT :lim
        """), {"cutoff": cutoff, "lim": limit}).fetchall()
    except Exception:
        return []
    if not rows:
        return []

    cells = [(r[0], r[1]) for r in rows]
    # 셀별 제품·성분 집계(대표 기사 외 포함)
    prod_map: dict = {}
    ing_map: dict = {}
    try:
        for b, c in cells:
            agg = session.execute(text(f"""
                SELECT
                  array_agg(DISTINCT product_name) FILTER (WHERE product_name IS NOT NULL
                      AND product_name<>'' AND lower(product_name) NOT IN ('null','none','n/a')),
                  string_agg(DISTINCT key_ingredients, ',') FILTER (WHERE key_ingredients IS NOT NULL AND key_ingredients<>'')
                FROM {DB_SCHEMA}.news_articles
                WHERE (is_duplicate IS NOT TRUE AND is_self IS NOT TRUE) AND published_date >= :cutoff
                  AND brand=:b AND country=:c AND importance IN ('high','medium')
                  AND (brand_focus IS NULL OR brand_focus NOT IN ('incidental','unrelated'))
            """), {"cutoff": cutoff, "b": b, "c": c}).fetchone()
            prod_map[(b, c)] = list(agg[0] or [])[:4] if agg else []
            ings = []
            if agg and agg[1]:
                seen = set()
                for tok in str(agg[1]).split(","):
                    t = tok.strip()
                    if t and t.lower() not in seen:
                        seen.add(t.lower()); ings.append(t)
            ing_map[(b, c)] = ings[:6]
    except Exception:
        pass

    # 성과 프록시 인덱싱 (있으면 붙이고 없으면 생략)
    export_by_cc: dict = {}
    try:
        for g in get_market_export_growth(session, hs_like="3304%", trailing=3):
            export_by_cc[g["country_code"]] = g.get("yoy_pct")
    except Exception:
        pass
    spike_by_brand: dict = {}
    try:
        for sp in get_google_spikes(session):
            # 브랜드별 최대 급등비 보관(지역 무관 대표값)
            b = sp.get("brand"); r = sp.get("spike_ratio")
            if b and (b not in spike_by_brand or (r or 0) > spike_by_brand[b]):
                spike_by_brand[b] = r
    except Exception:
        pass
    mom_by_brand: dict = {}
    try:
        for m in compute_brand_momentum(session):
            mom_by_brand[m["brand"]] = m.get("momentum")
    except Exception:
        pass
    retail_by_brand = get_retail_performance(session)   # 실측 '잘 나간다'

    stories = []
    for r in rows:
        (brand, country, act, imp, sc, title, details, url, date,
         product_name, key_ing, cell_score, n_arts, has_neg) = r
        cc = country
        spike = spike_by_brand.get(brand)
        exp = export_by_cc.get(cc)
        mom = mom_by_brand.get(brand)
        _rb = retail_by_brand.get(brand)
        # 스토리 국가에 리테일 데이터 있으면 그 시장 순위 우선, 없으면 전체 최고(프록시)
        retail = None
        if _rb:
            retail = dict((_rb.get("by_country") or {}).get(cc) or _rb)
            retail["core"] = _rb.get("core")   # 핵심영역 신호는 브랜드 단위 유지
        # 기회 스코어: 무브 강도(대표 스코어) + 활동 폭(캡) + 수요(검색) + 성과(수출) + 모멘텀 + 리테일 실순위
        # cell_score 합계는 KR 대량기사에 쏠려서 대표스코어+활동폭으로 재균형
        opp = (sc or 0) * 1.0 + min(n_arts or 0, 6) * 6
        if spike and spike >= 1.5:  opp += min((spike - 1) * 20, 40)
        if exp and exp >= 15:       opp += min(exp * 0.4, 30)
        if mom and mom >= 1.3:      opp += min((mom - 1) * 25, 25)
        if retail and retail.get("rank"):   # 실판매 순위 = 가장 강한 성과신호
            opp += max(0, 45 - retail["rank"])   # 아마존 카테고리 1위 근접일수록 큰 가점
            _rc = retail.get("core")
            if _rc and _rc.get("rank"):          # 핵심영역(선·BB) 순위 = 우리 텃밭 → 추가 가중
                opp += max(0, 30 - _rc["rank"]) * 1.4
        # 시장 포지션: 우리영역 vs 확장후보 (브랜드 전 카테고리 순위)
        areas = {"our": [], "expansion": []}
        for it in ((_rb or {}).get("by_category") or []):
            tgt = "our" if it["category"] in _OUR_AREA else "expansion"
            areas[tgt].append({"country": it["country"], "category": it["category"],
                               "rank": it["rank"], "is_broad": it["category"] in _BROAD_CATS})
        areas["our"].sort(key=lambda z: z["rank"])
        areas["expansion"].sort(key=lambda z: z["rank"])

        perf = {"search_spike": round(spike, 1) if spike else None,
                "export_yoy": round(exp, 0) if exp is not None else None,
                "momentum": round(mom, 2) if mom else None,
                "retail": ({"category": retail["category"], "rank": retail["rank"],
                            "country": retail.get("country", ""),
                            "is_broad": retail.get("category", "") in _BROAD_CATS,
                            "rating": retail["rating"], "reviews": retail["review_count"],
                            "product": retail["product"], "url": retail["url"],
                            "is_core": retail.get("is_core", False),
                            "core": ({"category": retail["core"]["category"],
                                      "rank": retail["core"]["rank"],
                                      "rating": retail["core"]["rating"],
                                      "reviews": retail["core"]["review_count"]}
                                     if retail.get("core") else None)}
                           if retail and retail.get("rank") else None)}
        story = {
            "brand": brand, "country": cc,
            "country_name": _CC_NAME.get(cc, cc),
            "move": {"activity_type": act, "importance": imp, "title": title or "",
                     "details": details or "", "url": url or "", "date": date or "",
                     "score": sc or 0},
            "products": prod_map.get((brand, cc), []),
            "ingredients": ing_map.get((brand, cc), []),
            "has_negative": bool(has_neg),
            "n_moves": n_arts or 0,
            "signal_read": _signal_read(sc, n_arts, spike, mom, retail),
            "perf": perf,
            "retail_areas": areas,
            "opp_score": round(opp, 1),
        }
        story["why"] = _why_drivers(story["move"], perf, story["ingredients"])
        stories.append(story)
    stories.sort(key=lambda s: s["opp_score"], reverse=True)
    return stories


def get_nice_financials(session: Session, brand: str = None) -> list[dict]:
    """NICE BizLine 재무(비상장 포함) — 브랜드별 매출·영업이익·광고비 2023~25.

    brand 지정 시 그 브랜드만, 없으면 우리 21개 매칭 전체.
    반환: [{brand, company, is_single_brand, is_cosmetic,
            years:{2023:{revenue,op_income,ad_spend}, ...}}] (단위: 천원 원본).
    """
    try:
        params = {}
        where = "cb.matched_brands <> ''"
        if brand:
            where += " AND cb.matched_brands ILIKE :b"
            params["b"] = f"%{brand}%"
        rows = session.execute(text(f"""
            SELECT cb.matched_brands, cb.company, cb.is_single_brand, cb.is_cosmetic,
                   f.metric, f.year, f.amount, f.rank
            FROM {DB_SCHEMA}.nice_company_brands cb
            JOIN {DB_SCHEMA}.nice_financials f
              ON f.company = cb.company AND f.industry_code = cb.industry_code
            WHERE {where}
            ORDER BY cb.company, f.year
        """), params).fetchall()
    except Exception:
        return []
    _MK = {"매출액": "revenue", "영업이익": "op_income", "광고비": "ad_spend"}
    by_co: dict = {}
    for mb, company, single, cos, metric, year, amount, rank in rows:
        o = by_co.setdefault(company, {
            "brand": mb, "company": company, "is_single_brand": bool(single),
            "is_cosmetic": bool(cos), "years": {}})
        yr = o["years"].setdefault(int(year), {"revenue": None, "op_income": None,
                                               "ad_spend": None, "rank": rank})
        key = _MK.get(metric)
        if key:
            yr[key] = amount
    out = list(by_co.values())
    # 매출 최신연도 desc 정렬
    def _latest_rev(o):
        ys = o["years"]
        for y in (2025, 2024, 2023):
            if ys.get(y, {}).get("revenue"):
                return ys[y]["revenue"]
        return 0
    out.sort(key=_latest_rev, reverse=True)
    return out


def get_market_export_growth(session: Session, hs_like: str = "330499",
                             trailing: int = 3) -> list[dict]:
    """
    관세청 화장품 수출 YoY — 국가별 최근 trailing개월 합 vs 전년 동기.

    hs_like: '330499'(스킨케어·기타, 기본) / '3304%'(화장품 전체). export_stats 없으면 [].
    반환: [{country_code, country_name, exp_usd_3m, prev_usd_3m, yoy_pct}], 수출액 desc.
    """
    try:
        rows = session.execute(text(f"""
            WITH mx AS (SELECT MAX(period) m FROM {DB_SCHEMA}.export_stats),
            cur AS (
                SELECT country_code, MAX(country_name) country_name, SUM(exp_usd)::float e
                FROM {DB_SCHEMA}.export_stats, mx
                WHERE hs_cd LIKE :hs AND period > (m - make_interval(months => :t))
                GROUP BY country_code),
            prv AS (
                SELECT country_code, SUM(exp_usd)::float e
                FROM {DB_SCHEMA}.export_stats, mx
                WHERE hs_cd LIKE :hs
                  AND period > (m - make_interval(months => :t12))
                  AND period <= (m - make_interval(months => 12))
                GROUP BY country_code)
            SELECT cur.country_code, cur.country_name, cur.e, COALESCE(prv.e, 0)
            FROM cur LEFT JOIN prv USING (country_code)
            ORDER BY cur.e DESC
        """), {"hs": hs_like, "t": trailing, "t12": trailing + 12}).fetchall()
    except Exception:
        return []

    out = []
    for cc, name, cur_e, prv_e in rows:
        cur_e = float(cur_e or 0)
        prv_e = float(prv_e or 0)
        yoy = round((cur_e / prv_e - 1) * 100, 1) if prv_e > 0 else None
        out.append({
            "country_code": cc, "country_name": name,
            "exp_usd_3m": cur_e, "prev_usd_3m": prv_e, "yoy_pct": yoy,
        })
    return out


def get_export_total_series(session: Session, hs_like: str = "330499", months: int = 6) -> list[dict]:
    """관세청 화장품 총 수출 추이 — 최근 N개월 월별 총액 + 전년동월 대비 YoY. 주식차트(막대+성장률)용.
    반환: [{label 'YY.MM', total, yoy}], 오래된→최근 순. export_stats 없으면 []."""
    try:
        rows = session.execute(text(f"""
            WITH tot AS (
                SELECT period, SUM(exp_usd)::float e
                FROM {DB_SCHEMA}.export_stats
                WHERE hs_cd LIKE :hs
                GROUP BY period)
            SELECT period, e,
                   (SELECT e FROM tot p2 WHERE p2.period = tot.period - interval '1 year') AS prev
            FROM tot ORDER BY period DESC LIMIT :m
        """), {"hs": hs_like, "m": months}).fetchall()
    except Exception:
        return []
    out = []
    for period, e, prev in reversed(rows):
        e = float(e or 0)
        prev = float(prev) if prev else 0.0
        yoy = round((e / prev - 1) * 100, 1) if prev > 0 else None
        lbl = period.strftime("%y.%m") if hasattr(period, "strftime") else str(period)[2:7]
        out.append({"label": lbl, "total": e, "yoy": yoy})
    return out


def get_export_stacked_series(session: Session, hs_like: str = "330499",
                              months: int = 6, top_n: int = 4) -> dict:
    """월별 총 수출액 + 국가별 구성(누적 막대용). 상위 top_n국 + 기타.
    반환: {labels:[], countries:[{cc,name}...], series:[{label,total,segs:{cc:usd}}]}. 없으면 {}."""
    try:
        periods = [r[0] for r in session.execute(text(f"""
            SELECT DISTINCT period FROM {DB_SCHEMA}.export_stats
            WHERE hs_cd LIKE :hs ORDER BY period DESC LIMIT :m
        """), {"hs": hs_like, "m": months}).fetchall()]
        if not periods:
            return {}
        periods = list(reversed(periods))
        tops = session.execute(text(f"""
            SELECT country_code, MAX(country_name) nm, SUM(exp_usd)::float e
            FROM {DB_SCHEMA}.export_stats
            WHERE hs_cd LIKE :hs AND period = ANY(:ps)
            GROUP BY country_code ORDER BY e DESC LIMIT :n
        """), {"hs": hs_like, "ps": periods, "n": top_n}).fetchall()
        top_ccs = [r[0] for r in tops]
        rows = session.execute(text(f"""
            SELECT period, country_code, SUM(exp_usd)::float e
            FROM {DB_SCHEMA}.export_stats
            WHERE hs_cd LIKE :hs AND period = ANY(:ps)
            GROUP BY period, country_code
        """), {"hs": hs_like, "ps": periods}).fetchall()
    except Exception:
        return {}
    by_period: dict = {p: {"total": 0.0, "top": {}} for p in periods}
    for period, cc, e in rows:
        e = float(e or 0)
        d = by_period.get(period)
        if d is None:
            continue
        d["total"] += e
        if cc in top_ccs:
            d["top"][cc] = d["top"].get(cc, 0.0) + e
    series = []
    for p in periods:
        d = by_period[p]
        segs = {cc: d["top"].get(cc, 0.0) for cc in top_ccs}
        segs["기타"] = max(0.0, d["total"] - sum(segs.values()))
        lbl = p.strftime("%y.%m") if hasattr(p, "strftime") else str(p)[2:7]
        series.append({"label": lbl, "total": d["total"], "segs": segs})
    countries = [{"cc": r[0], "name": r[1]} for r in tops] + [{"cc": "기타", "name": "기타"}]
    return {"labels": [s["label"] for s in series], "countries": countries, "series": series}


def get_export_period_label(session: Session, trailing: int = 3) -> dict:
    """수출 랭킹이 실제 커버하는 월 범위 — '최근 3개월'의 실제 기간을 라벨로 명시하기 위함.

    관세청 데이터는 1~2개월 지연(익월 중순 공개)이라 '최근'≠현재월. 실제 최신 확정월
    기준의 cur/prev 범위를 반환. 반환 {latest, cur_from, cur_to, prev_from, prev_to} (YYYY-MM).
    """
    try:
        m = session.execute(text(
            f"SELECT MAX(period) FROM {DB_SCHEMA}.export_stats")).scalar()
        if not m:
            return {}
    except Exception:
        return {}
    from datetime import date
    def _ym(y, mo):
        return f"{y:04d}-{mo:02d}"
    def _shift(y, mo, delta):
        idx = (y * 12 + (mo - 1)) + delta
        return idx // 12, idx % 12 + 1
    ly, lm = m.year, m.month
    cf_y, cf_m = _shift(ly, lm, -(trailing - 1))   # cur 시작월
    pf_y, pf_m = _shift(ly, lm, -(trailing - 1) - 12)
    pt_y, pt_m = _shift(ly, lm, -12)               # prev 종료월
    return {"latest": _ym(ly, lm),
            "cur_from": _ym(cf_y, cf_m), "cur_to": _ym(ly, lm),
            "prev_from": _ym(pf_y, pf_m), "prev_to": _ym(pt_y, pt_m)}


# 성장 '왜'를 설명하는 전략 활동 유형 (실적공시·기타 제외)
_STORY_ACTS = ("신시장_진출", "유통_채널", "신제품_런칭", "브랜드_마케팅",
               "인플루언서_협업", "투자_BD", "가격_프로모션")


def get_google_spikes(session: Session, spike_ratio: float = 1.5,
                      floor: float = 20.0) -> list[dict]:
    """
    구글 트렌드 검색 급등 감지 — (브랜드×지역)별 최근 7일 평균 vs 직전 28일 평균.

    글로벌·US·JP 시장별 검색 급등 = 뭔가 터지는 조짐(수출·진출 선행). google_trends 없으면 [].
    반환: spike_ratio 이상 & 최근값 floor 이상만. 급등 강도순.
    """
    try:
        rows = session.execute(text(f"""
            WITH ranked AS (
                SELECT brand, geo, period, ratio,
                       ROW_NUMBER() OVER (PARTITION BY brand, geo ORDER BY period DESC) rn
                FROM {DB_SCHEMA}.google_trends
                WHERE brand IS NOT NULL
            )
            SELECT brand, geo,
                   AVG(ratio) FILTER (WHERE rn <= 7)                AS recent,
                   AVG(ratio) FILTER (WHERE rn BETWEEN 8 AND 35)    AS baseline
            FROM ranked GROUP BY brand, geo
        """)).fetchall()
    except Exception:
        return []

    out = []
    for brand, geo, recent, baseline in rows:
        recent = float(recent or 0)
        baseline = float(baseline or 0)
        if recent < floor or baseline < 1:
            continue
        ratio = round(recent / baseline, 2)
        if ratio >= spike_ratio:
            out.append({"brand": brand, "geo": geo, "recent": round(recent, 1),
                        "baseline": round(baseline, 1), "spike_ratio": ratio})
    out.sort(key=lambda x: x["spike_ratio"], reverse=True)
    return out


def get_intent_signals(session: Session, months: int = 18, limit: int = 20) -> dict:
    """국내 상표 = **무엇을 만들려 하는지** 신호. 해외 상표(진출 신호)와 다른 축이다.

    지정상품 명세가 붙어 있어 추측이 아니다 — 아누아가 10류(의료기기)로 낸 출원의
    지정상품이 '고주파 온열치료기·피부치료용 레이저·셀룰라이트 치료용 장치'다.

    반환: {brands: [{brand, filings, classes, device, latest, marks}]}
    """
    try:
        rows = session.execute(text(f"""
            SELECT f.brand,
                   COUNT(DISTINCT f.app_number)                       AS filings,
                   MAX(f.app_date)                                    AS latest,
                   ARRAY_AGG(DISTINCT f.cls_code)                     AS classes,
                   ARRAY_AGG(DISTINCT f.mark_name) FILTER (WHERE COALESCE(f.mark_name,'') <> '') AS marks,
                   COUNT(g.*)                                         AS goods
            FROM {DB_SCHEMA}.trademark_filings f
            LEFT JOIN {DB_SCHEMA}.trademark_goods g
                   ON g.country = 'KR' AND g.app_number = f.app_number
            WHERE f.country = 'KR' AND f.app_date IS NOT NULL
              AND f.app_date >= (CURRENT_DATE - make_interval(months => :m))
            GROUP BY f.brand
            ORDER BY filings DESC, latest DESC
            LIMIT :lim
        """), {"m": months, "lim": limit}).fetchall()
    except Exception:
        return {"brands": []}

    import re as _re
    out = []
    for r in rows:
        cls = set()
        for c in (r[3] or []):
            for tok in _re.findall(r"\d+", c or ""):
                try:
                    cls.add(int(tok))
                except ValueError:
                    pass
        out.append({"brand": r[0], "filings": r[1] or 0,
                    "latest": str(r[2]) if r[2] else None,
                    "classes": sorted(cls),
                    "device": bool(cls & {9, 10, 11}),   # 디바이스 진입 신호
                    "marks": list(r[4] or [])[:12], "goods": r[5] or 0})
    return {"brands": out}


def get_trademark_signals(session: Session, months: int = 18, limit: int = 24) -> dict:
    """
    해외 상표 출원 = 진출 선행신호(KIPRIS). 자기출원(is_own)·화장품류(is_cosmetic)만.

    **국내(KR)는 뺀다.** 국내 출원은 '진출'이 아니라 '무엇을 만들려는가' 신호라
    성격이 다르다 — get_intent_signals()가 따로 본다. 섞으면 '해외 진출 건수'가
    부풀고 점수(sub_trademark)까지 오염된다.

    trademark_filings 없으면 {feed:[], brands:[]}.
    반환: {feed:[{brand,country,mark,date,est}], brands:[{brand,country,recent,total,latest,est}]}

    🔴 날짜는 app_date가 아니라 COALESCE(app_date, reg_date)로 본다. 일본 건은
    출원일이 자주 비어 있어(실측 265건 중 58건) app_date만 보면 통째로 떨어진다.
    🔴 est(=mark_match)는 '출원인이 없어서 상표명으로 추정한 건'이다. 확인된 건과
    섞어서 한 숫자로 보여주면 안 된다 — 화면에서 갈라 적는다.
    """
    try:
        feed_rows = session.execute(text(f"""
            SELECT brand, country, mark_name, COALESCE(app_date, reg_date) AS d,
                   COALESCE(mark_match, FALSE) AS est
            FROM {DB_SCHEMA}.trademark_filings
            WHERE is_own AND is_cosmetic
              AND COALESCE(app_date, reg_date) IS NOT NULL
              AND country <> 'KR'
              AND COALESCE(app_date, reg_date) >= (CURRENT_DATE - make_interval(months => :m))
            ORDER BY d DESC LIMIT :lim2
        """), {"m": months, "lim2": limit * 3}).fetchall()
        brand_rows = session.execute(text(f"""
            SELECT brand, country,
                   COUNT(*) FILTER (WHERE COALESCE(app_date, reg_date)
                                    >= (CURRENT_DATE - make_interval(months => :m))) recent,
                   COUNT(*) total, MAX(COALESCE(app_date, reg_date)) latest,
                   BOOL_OR(COALESCE(mark_match, FALSE)) est
            FROM {DB_SCHEMA}.trademark_filings
            WHERE is_own AND is_cosmetic AND country <> 'KR'
            GROUP BY brand, country
            HAVING MAX(COALESCE(app_date, reg_date)) IS NOT NULL
            ORDER BY recent DESC, latest DESC
        """), {"m": months}).fetchall()
    except Exception:
        return {"feed": [], "brands": []}

    # 디듑 — 같은 브랜드에서 동일/오타변형 마크(REBOOST/REBOOT, 반복단어) 제거
    import re as _re
    from difflib import SequenceMatcher as _SM
    def _norm_mk(s):
        # NBSP( ) 같은 비ASCII 공백을 먼저 보통 공백으로 바꾼다. 안 그러면 아래
        # 정규식이 '공백이 아니'라서 지워버려 단어가 붙는다 — 실측으로
        # 'TORRIDEN TORRIDEN TORRIDEN'이 'TORRIDENTORRIDEN TORRIDEN'이 되어
        # 반복단어 축약을 빠져나가고 같은 상표가 둘로 남았다.
        toks = _re.sub(r"[^A-Za-z0-9가-힣 ]", "",
                       _re.sub(r"\s", " ", (s or "").upper())).split()
        # 반복 단어 축약(TORRIDEN TORRIDEN TORRIDEN → TORRIDEN ...)
        dedup_toks = []
        for t in toks:
            if not dedup_toks or dedup_toks[-1] != t:
                dedup_toks.append(t)
        return " ".join(dedup_toks)
    feed, kept = [], []          # kept: [(brand, norm_mark)]
    for r in feed_rows:
        nm = _norm_mk(r[2])
        if any(b == r[0] and _SM(None, km, nm).ratio() >= 0.85 for b, km in kept):
            continue
        kept.append((r[0], nm))
        feed.append({"brand": r[0], "country": r[1], "mark": r[2], "date": str(r[3]),
                     "est": bool(r[4])})
        if len(feed) >= limit:
            break
    brands = [{"brand": r[0], "country": r[1], "recent": r[2] or 0,
               "total": r[3] or 0, "latest": str(r[4]) if r[4] else None,
               "est": bool(r[5])}
              for r in brand_rows]
    # 판독(AI 유추)은 화면 피드를 쓰면 안 된다. 피드는 전체 24행 상한이라
    # 출원이 많은 브랜드가 잘린다 — 메디큐브는 자사 상표 12건 중 1건만 남아
    # '헤어브러시 하나'로 브랜드 방향을 유추하게 된다. 브랜드별로 따로 모은다.
    marks: dict = {}
    seen: dict = {}
    for r in feed_rows:
        nm = _norm_mk(r[2])
        ks = seen.setdefault(r[0], [])
        if any(_SM(None, k, nm).ratio() >= 0.85 for k in ks):
            continue
        ks.append(nm)
        marks.setdefault(r[0], []).append(r[2])
    return {"feed": feed, "brands": brands, "marks_by_brand": marks}


def get_quarterly_series(session: Session, brands: "list | None" = None) -> dict:
    """브랜드별 분기 실적 시계열 — 과거는 DART(확정), 앞은 네이버(추정).

    반환 {brand: {"corp": str, "listed": bool,
                  "series": [{label, revenue, op_income, op_margin, est}]}}

    **DART 분기보고서는 누적이다**(3분기 = 1~9월 합계). 네이버는 단독분기라
    그대로 이어붙이면 눈금이 안 맞는다. 차분해서 단독분기로 바꾼다 —
    1Q = 1Q누적 · 2Q = 반기 - 1Q · 3Q = 3Q누적 - 반기 · 4Q = 연간 - 3Q누적.
    """
    _Q = {"11013": 1, "11012": 2, "11014": 3, "11011": 4}
    out: dict = {}
    try:
        rows = session.execute(text(f"""
            SELECT brand, corp_name, bsns_year, reprt_code, revenue, op_income
            FROM {DB_SCHEMA}.competitor_financials
            WHERE revenue IS NOT NULL
            ORDER BY brand, bsns_year, reprt_code
        """)).fetchall()
        cons = session.execute(text(f"""
            SELECT brand, corp_name, period_key, period_label, is_estimate,
                   revenue, op_income, op_margin
            FROM {DB_SCHEMA}.consensus_financials
            WHERE period_type = 'quarter' AND revenue IS NOT NULL
            ORDER BY brand, period_key
        """)).fetchall()
    except Exception as e:
        logger.warning("분기 시계열 조회 실패: %s", e)
        return {}

    # ── DART 누적 → 단독분기
    cum: dict = {}
    for b, corp, yr, rc, rev, op in rows:
        q = _Q.get(rc)
        if not q:
            continue
        cum.setdefault(b, {"corp": corp, "q": {}})["q"][(yr, q)] = (rev, op)
    for b, d in cum.items():
        ser = []
        for (yr, q) in sorted(d["q"]):
            rev, op = d["q"][(yr, q)]
            if q > 1:
                prev = d["q"].get((yr, q - 1))
                if not prev or prev[0] is None:
                    continue          # 앞 분기가 없으면 차분 불가 — 건너뛴다
                rev = (rev or 0) - prev[0]
                op = None if (op is None or prev[1] is None) else op - prev[1]
            # 억원 환산(DART는 원 단위)
            rev = rev / 1e8 if rev is not None else None
            op = op / 1e8 if op is not None else None
            if rev is None or rev <= 0:
                continue              # 차분이 음수면 공시 기준이 어긋난 것 — 버린다
            ser.append({"label": f"{yr}.{q * 3:02d}", "key": f"{yr}{q * 3:02d}",
                        "revenue": rev, "op_income": op,
                        "op_margin": (op / rev * 100) if (op and rev) else None,
                        "est": False, "src": "dart"})
        out[b] = {"corp": d["corp"], "listed": False, "series": ser}

    # ── 네이버(확정+추정)로 덮어쓰기·이어붙이기
    for b, corp, key, label, est, rev, op, opm in cons:
        e = out.setdefault(b, {"corp": corp, "listed": True, "series": []})
        e["listed"] = True
        e["corp"] = e.get("corp") or corp
        e["series"] = [x for x in e["series"] if x["key"] != key]
        e["series"].append({"label": label, "key": key, "revenue": rev,
                            "op_income": op, "op_margin": opm,
                            "est": bool(est), "src": "naver"})
    for e in out.values():
        e["series"].sort(key=lambda x: x["key"])
    if brands:
        out = {k: v for k, v in out.items() if k in brands}
    return out


def get_financial_export(session: Session) -> dict:
    """재무 내려받기 — 기획팀 엑셀 구조 그대로.

    `요청사항/재무실적 정리 2026 09 29.xlsx` Sheet2의 열 구성을 따른다(31열):
      회사명 · 브랜드명
      24년 매출 · 25년 매출 · 25년 1~4분기 · 26년 매출 · 26년 1~4분기
      24년 영업이익 · 25년 영업이익 · 25년 1~4분기 · 26년 영업이익 · 26년 1~4분기
      24·25·26년 영업이익률 · 24·25년 광고비 · 24·25년 광고비율

    분기 칸은 **연도별 1~4분기 고정**이다. 최근 8개를 순서대로 흘려 담으면
    '분기5·6·7' 같은 칸이 생겨 어느 해 몇 분기인지 알 수 없다(실제로 그렇게
    나갔다). 연·분기를 키로 꽂는다.
    """
    data = get_all_company_financials(session)
    qs = get_quarterly_series(session)
    est_y = datetime.utcnow().year          # 26
    prev_y = est_y - 1                      # 25
    base_y = est_y - 2                      # 24

    import re as _re

    def _norm_co(n):
        t = _re.sub(r"\(주\)|\(유\)|㈜|주식회사|유한회사|_", "", n or "")
        return _re.sub(r"\s+", "", t).lower()

    qs_by_corp = {}
    for v in qs.values():
        if v.get("corp"):
            qs_by_corp.setdefault(_norm_co(v["corp"]), v)

    def _eok(v):                            # NICE는 천원 → 억원
        return round(v / 100000, 1) if v is not None else None

    def _rate(n, d):
        return round(n / d * 100, 1) if (n is not None and d) else None

    cols = ["회사명", "브랜드명",
            f"{base_y}년 매출", f"{prev_y}년 매출"]
    cols += [f"{prev_y}년 매출 {q}분기" for q in (1, 2, 3, 4)]
    cols += [f"{est_y}년 매출"]
    cols += [f"{est_y}년 매출 {q}분기" for q in (1, 2, 3, 4)]
    cols += [f"{base_y}년 영업이익", f"{prev_y}년 영업이익"]
    cols += [f"{prev_y}년 영업이익 {q}분기" for q in (1, 2, 3, 4)]
    cols += [f"{est_y}년 영업이익"]
    cols += [f"{est_y}년 영업이익 {q}분기" for q in (1, 2, 3, 4)]
    cols += [f"{base_y}년 영업이익률", f"{prev_y}년 영업이익률", f"{est_y}년 영업이익률"]
    cols += [f"{base_y}년 광고비", f"{prev_y}년 광고비"]
    cols += [f"{base_y}년 광고비율", f"{prev_y}년 광고비율"]

    rows = []
    for r in (data.get("rows") or []):
        # 화장품업 전체를 담는다. 등록 브랜드 26개만 내보내면 업계 안에서 어디쯤인지
        # 비교가 안 된다. 등록 브랜드는 '브랜드명' 칸이 채워져 구분된다.
        if not r.get("cosmetic") and not r.get("matched"):
            continue
        rev, op, ad = r["rev"], r["op"], r["ad"]
        v = qs_by_corp.get(_norm_co(r["company"]))
        ser = (v or {}).get("series") or []

        # 연·분기를 키로 꽂는다. label은 '2026.03' 형태 = 그 분기의 마지막 달.
        qmap = {}
        for x in ser:
            try:
                y, mm = x["label"].split(".")
                qmap[(int(y), (int(mm) + 2) // 3)] = x
            except (ValueError, KeyError):
                continue

        def qrev(y, q):
            x = qmap.get((y, q))
            return round(x["revenue"]) if x and x.get("revenue") is not None else None

        def qop(y, q):
            x = qmap.get((y, q))
            return round(x["op_income"]) if x and x.get("op_income") is not None else None

        def ysum(y, f):
            vals = [f(y, q) for q in (1, 2, 3, 4)]
            return round(sum(x for x in vals if x is not None)) if any(
                x is not None for x in vals) else None

        row = [r["company"], r.get("matched") or (r.get("brands") or "")[:40]]
        row += [_eok(rev.get(base_y)), _eok(rev.get(prev_y))]
        row += [qrev(prev_y, q) for q in (1, 2, 3, 4)]
        row += [ysum(est_y, qrev)]
        row += [qrev(est_y, q) for q in (1, 2, 3, 4)]
        row += [_eok(op.get(base_y)), _eok(op.get(prev_y))]
        row += [qop(prev_y, q) for q in (1, 2, 3, 4)]
        row += [ysum(est_y, qop)]
        row += [qop(est_y, q) for q in (1, 2, 3, 4)]
        est_margin = None
        er, eo = ysum(est_y, qrev), ysum(est_y, qop)
        if er and eo is not None:
            est_margin = round(eo / er * 100, 1)
        row += [_rate(op.get(base_y), rev.get(base_y)),
                _rate(op.get(prev_y), rev.get(prev_y)), est_margin]
        row += [_eok(ad.get(base_y)), _eok(ad.get(prev_y))]
        row += [_rate(ad.get(base_y), rev.get(base_y)),
                _rate(ad.get(prev_y), rev.get(prev_y))]
        rows.append(row)

    rows.sort(key=lambda x: -(x[3] or 0))   # 전년 매출 순
    return {"cols": cols, "rows": rows,
            "years": {"base": base_y, "prev": prev_y, "est": est_y}}


def get_competitor_financials(session: Session) -> list[dict]:
    """
    경쟁사 실적(DART) — 브랜드별 최신 매출·영업이익·영업이익률 + 매출 YoY.

    competitor_financials 없으면 []. is_brand_level=False면 수치는 '회사 전체'.
    반환: 최신연도 매출 desc. [{brand, corp_name, stock_code, is_brand_level,
          year, revenue, op_income, opm, prev_revenue, rev_yoy_pct}]
    """
    # competitor_financials는 한 해에 보고서가 여러 건이다(11011 연간 · 11014 3분기누적
    # · 11012 반기 · 11013 1분기). 예전 쿼리는 연도만 보고 ROW_NUMBER를 매겨서
    # rn=1·rn=2가 **같은 해의 다른 보고서**가 되는 일이 있었다 — 그래서 2026년
    # 1분기(5,934억)를 2026년 3분기누적(13,609억)과 비교해 "전년 대비 56.4% 감소"
    # 라는 거짓을 슬랙봇이 말했다(9개 브랜드 전부 YoY가 틀렸다).
    # 같은 reprt_code끼리, 연도만 달리해서 비교한다(get_dart_yoy와 같은 규칙).
    try:
        rows = session.execute(text(f"""
            WITH ranked AS (
                SELECT brand, corp_name, stock_code, is_brand_level, bsns_year,
                       reprt_code, revenue, op_income,
                       ROW_NUMBER() OVER (
                           PARTITION BY brand
                           ORDER BY bsns_year DESC,
                                    array_position(ARRAY['11011','11014','11012','11013'],
                                                   reprt_code)) rn
                FROM {DB_SCHEMA}.competitor_financials
                WHERE revenue IS NOT NULL
            )
            SELECT c.brand, c.corp_name, c.stock_code, c.is_brand_level, c.bsns_year,
                   c.revenue, c.op_income, p.revenue, c.reprt_code
            FROM ranked c
            LEFT JOIN {DB_SCHEMA}.competitor_financials p
              ON p.brand = c.brand
             AND p.reprt_code = c.reprt_code          -- 같은 종류의 보고서끼리만
             AND p.bsns_year = c.bsns_year - 1        -- 진짜 전년
             AND p.revenue IS NOT NULL
            WHERE c.rn = 1
            ORDER BY c.revenue DESC
        """)).fetchall()
    except Exception:
        return []

    _RC = {"11011": "연간", "11014": "3분기누적", "11012": "상반기", "11013": "1분기"}

    out = []
    for r in rows:
        rev = float(r[5] or 0)
        op = float(r[6] or 0)
        prev = float(r[7] or 0)
        out.append({
            "brand": r[0], "corp_name": r[1], "stock_code": r[2] or "",
            "is_brand_level": bool(r[3]), "year": r[4],
            "revenue": rev, "op_income": op,
            "opm": round(op / rev * 100, 1) if rev else None,
            "prev_revenue": prev,
            "rev_yoy_pct": round((rev / prev - 1) * 100, 1) if prev > 0 else None,
            # 연간인지 분기누적인지 밝힌다 — 안 적으면 분기 수치를 연매출로 읽는다.
            "period": _RC.get(r[8], ""),
        })
    return out


def get_market_growth_story(session: Session, top_n: int = 6,
                            window_days: int = 150, trailing: int = 3) -> dict:
    """
    시장 성장 스토리 — 국가별 화장품 수출 YoY(성과) + 같은 시장의 경쟁사 활동(뉴스).

    "이 시장이 왜 크는가"를 삼각으로 엮음: 실제 수출 성장 + 그 시장에서 경쟁사가
    한 진출·입점·신제품·마케팅 활동을 함께 제시(인과 아님, 동반 맥락).

    반환: {overall: {yoy_pct, cur_musd, prev_musd, growers, decliners},
           markets: [{country_code, country_name, exp_musd, yoy_pct, delta_musd,
                      moves: [{brand, activity_type, title, url, date, importance}]}]}
    export_stats 없으면 markets=[], overall=None.
    """
    growth = get_market_export_growth(session, hs_like="3304%", trailing=trailing)
    if not growth:
        return {"overall": None, "markets": []}

    # 전체(주요국 합) YoY
    cur_tot = sum(g["exp_usd_3m"] for g in growth)
    prv_tot = sum(g["prev_usd_3m"] for g in growth)
    overall = {
        "yoy_pct": round((cur_tot / prv_tot - 1) * 100, 1) if prv_tot > 0 else None,
        "cur_musd": round(cur_tot / 1e6, 1),
        "prev_musd": round(prv_tot / 1e6, 1),
        "growers": sum(1 for g in growth if (g["yoy_pct"] or 0) >= 15),
        "decliners": sum(1 for g in growth if (g["yoy_pct"] or 0) <= -10),
    }

    # 성장 시장 선별: 규모 하한(월 $3M↑=3M누적 $9M↑)으로 미세시장 노이즈 제거 후 YoY순
    sizable = [g for g in growth if g["exp_usd_3m"] >= 9_000_000 and g["yoy_pct"] is not None]
    sizable.sort(key=lambda g: g["yoy_pct"], reverse=True)
    # 후보를 넓게(top_n*2) 잡아 무브 조회 → 활동 있는 시장을 우선 노출(우즈벡처럼 수출만
    # 늘고 경쟁사 활동 기사 없는 국가가 상위 슬롯 차지하는 것 방지).
    picked = sizable[:top_n * 2]

    cutoff = _cutoff_iso(window_days)
    acts_ph = ", ".join(f"'{a}'" for a in _STORY_ACTS)
    _cand = []
    for g in picked:
        cc = g["country_code"]
        rows = session.execute(text(f"""
            SELECT brand, activity_type, title_ko, title, source_url,
                   published_date, importance, strategic_score
            FROM {DB_SCHEMA}.news_articles
            WHERE country = :cc
              AND published_date >= :cutoff
              AND is_duplicate IS NOT TRUE AND is_self IS NOT TRUE
              AND (brand_focus NOT IN ('incidental','unrelated') OR brand_focus IS NULL)
              AND activity_type IN ({acts_ph})
            ORDER BY (importance = 'high') DESC,
                     COALESCE(strategic_score, 0) DESC,
                     published_date DESC
            LIMIT 5
        """), {"cc": cc, "cutoff": cutoff}).fetchall()
        moves = [{
            "brand": r[0], "activity_type": r[1],
            "title": (r[2] or r[3] or "")[:90],
            "url": r[4] or "",
            "date": str(r[5])[:10] if r[5] else "",
            "importance": r[6],
        } for r in rows]
        _cand.append({
            "country_code": cc, "country_name": g["country_name"],
            "exp_musd": round(g["exp_usd_3m"] / 1e6, 1),
            "yoy_pct": g["yoy_pct"],
            "delta_musd": round((g["exp_usd_3m"] - g["prev_usd_3m"]) / 1e6, 1),
            "moves": moves,
        })
    # 활동(무브) 있는 시장 우선 → YoY순. 상위 top_n만.
    _cand.sort(key=lambda m: (len(m["moves"]) == 0, -(m["yoy_pct"] or 0)))
    markets = _cand[:top_n]
    return {"overall": overall, "markets": markets}


# 같은 리테일러가 한글·영문으로 따로 잡혀 채널 태그가 'Sephora, 세포라'처럼 중복된다.
# 대표 표기 하나로 모은다(소문자·공백제거 후 비교).
_CHANNEL_ALIAS = {
    "sephora": "세포라", "olive young": "올리브영", "oliveyoung": "올리브영",
    "coles": "콜스", "boots": "부츠", "ultabeauty": "얼타뷰티", "ulta": "얼타뷰티",
    "amazon": "아마존", "target": "타깃", "walmart": "월마트", "costco": "코스트코",
    "douglas": "더글라스", "watsons": "왓슨스", "bigw": "BIG W", "tiktokshop": "틱톡샵",
    "tiktok": "틱톡샵", "qoo10": "큐텐", "shopee": "쇼피", "lazada": "라자다",
    "rakuten": "라쿠텐", "donkihote": "돈키호테", "loft": "로프트", "matsukiyo": "마츠키요",
}


def _norm_channel(name: str) -> str:
    k = (name or "").strip().lower().replace(" ", "").replace(".", "")
    return _CHANNEL_ALIAS.get(k, (name or "").strip())


def get_market_countries(session: Session, days: int = 90, window_days: int = 150,
                         top_n: int = 10) -> dict:
    """시장 탭 통합 국가 뷰 — 수출 성장 + 진입 채널 + 경쟁사 무브를 한 카드에.

    '뜨는 시장'(수출 YoY 기준)과 '해외 진출 플레이북'(뉴스 건수 기준)이 같은 기사를
    서로 다른 형식으로 두 번 보여주고 있었다(실측 5건 중복). 국가를 키로 두 뷰를
    합쳐, 한 나라를 한 번만 보게 한다.

    반환: {overall: {...}, countries: [{cc, name, yoy_pct, exp_musd, delta_musd,
           moves, high, brand_count, channels, items, has_export, has_moves}]}
    정렬은 화면에서 토글하므로 여기서는 고정하지 않고 필요한 축을 모두 싣는다.
    """
    story = get_market_growth_story(session, top_n=top_n, window_days=window_days)
    play = get_expansion_playbook(session, days=days)

    # 수출은 성장 상위권만이 아니라 **전 국가**를 직접 조회한다. story는 YoY 상위 N개만
    # 돌려주므로 그것만 쓰면 일본(-5.2%)·중국(+16.9%)처럼 데이터가 있는 시장이
    # '수출 —'로 떠서 통계가 없는 것처럼 보인다.
    exp_by_cc: dict = {}
    try:
        for g in get_market_export_growth(session, hs_like="3304%", trailing=3):
            exp_by_cc[g["country_code"]] = g
    except Exception as e:
        logger.warning("시장별 수출 조회 실패: %s", e)

    merged: dict = {}
    for m in (story.get("markets") or []):
        cc = m["country_code"]
        merged[cc] = {
            "cc": cc, "name": m.get("country_name") or _CC_NAME.get(cc, cc),
            "yoy_pct": m.get("yoy_pct"), "exp_musd": m.get("exp_musd"),
            "delta_musd": m.get("delta_musd"),
            "moves": 0, "high": 0, "brand_count": 0, "channels": [],
            "items": list(m.get("moves") or []),
        }
    for p in play:
        cc = p["country"]
        o = merged.setdefault(cc, {
            "cc": cc, "name": _CC_NAME.get(cc, cc), "yoy_pct": None,
            "exp_musd": None, "delta_musd": None,
            "moves": 0, "high": 0, "brand_count": 0, "channels": [], "items": [],
        })
        o["moves"] = p["moves"]
        o["high"] = p["high"]
        o["brand_count"] = p["brand_count"]
        # 'Moida'와 'moida'처럼 대소문자만 다른 표기가 따로 잡히므로 소문자 키로 중복을 판정한다
        chans: list = []
        seen_ch: set = set()
        for c in p["channels"]:
            n = _norm_channel(c)
            k = n.lower().replace(" ", "")
            if n and k not in seen_ch:
                seen_ch.add(k)
                chans.append(n)
        o["channels"] = chans[:5]
        # 두 쪽 기사를 합치되 같은 URL(없으면 제목)은 한 번만 — 중복 노출이 원래 문제였다
        seen = {(it.get("url") or it.get("title")) for it in o["items"]}
        for it in p["items"]:
            k = it.get("url") or it.get("title")
            if k in seen:
                continue
            seen.add(k)
            o["items"].append(it)

    out = []
    for cc, o in merged.items():
        if cc in _NON_MARKET_CC:
            continue
        # story가 안 준 국가도 수출 통계가 있으면 채운다
        g = exp_by_cc.get(cc)
        if g and o["yoy_pct"] is None:
            o["yoy_pct"] = g.get("yoy_pct")
            o["exp_musd"] = round(g["exp_usd_3m"] / 1e6, 1)
            o["delta_musd"] = round((g["exp_usd_3m"] - g["prev_usd_3m"]) / 1e6, 1)
            if not o.get("name") or o["name"] == cc:
                o["name"] = g.get("country_name") or cc
        # 무브 수가 플레이북에서 안 잡힌 국가는 실제 담긴 기사 수로 채운다
        if not o["moves"]:
            o["moves"] = len(o["items"])
        if not o["brand_count"]:
            o["brand_count"] = len({it.get("brand") for it in o["items"] if it.get("brand")})
        o["items"] = sorted(
            o["items"], key=lambda x: (x.get("importance") != "high", -(x.get("score") or 0)))[:6]
        # 접힌 줄에서 '누가 들어갔나'가 바로 보이도록 브랜드명을 싣는다
        bl: list = []
        for it in o["items"]:
            b = (it.get("brand") or "").strip()
            if b and b not in bl:
                bl.append(b)
        o["brands"] = bl[:4]
        o["has_export"] = o["yoy_pct"] is not None
        o["has_moves"] = bool(o["items"])
        out.append(o)

    # 수출·활동 어느 쪽 신호도 없는 국가는 카드로 낼 가치가 없다
    out = [o for o in out if o["has_export"] or o["has_moves"]]
    out.sort(key=lambda o: (-(o["yoy_pct"] if o["yoy_pct"] is not None else -999), -o["moves"]))
    return {"overall": story.get("overall"), "countries": out}


def get_search_momentum(session: Session) -> dict:
    """
    네이버 검색 트렌드(수요 신호) 모멘텀 — 브랜드별 최근4주 vs 직전4주 평균 검색지수.

    search_trends 테이블(kind='brand')이 없거나 비면 빈 dict 반환(비파괴).
    반환: {brand: {recent, prev, momentum, signal}}  signal ∈ rising|stable|cooling
    """
    try:
        rows = session.execute(text(f"""
            WITH ranked AS (
                SELECT term, ratio,
                       ROW_NUMBER() OVER (PARTITION BY term ORDER BY period DESC) rn
                FROM {DB_SCHEMA}.search_trends
                WHERE kind = 'brand'
            )
            SELECT term,
                   AVG(ratio) FILTER (WHERE rn <= 4)              AS recent,
                   AVG(ratio) FILTER (WHERE rn BETWEEN 5 AND 8)   AS prev
            FROM ranked GROUP BY term
        """)).fetchall()
    except Exception:
        return {}

    out = {}
    for term, recent, prev in rows:
        recent = float(recent or 0)
        prev = float(prev or 0)
        momentum = round(recent / prev, 2) if prev >= 1 else 1.0
        if momentum > 1.3:
            signal = "rising"
        elif momentum < 0.77:
            signal = "cooling"
        else:
            signal = "stable"
        out[term] = {"recent": round(recent, 1), "prev": round(prev, 1),
                     "momentum": momentum, "signal": signal}
    return out


def get_google_demand(session: Session) -> dict:
    """
    구글 트렌드(해외 검색 수요) — 브랜드별 최근 검색지수를 0~1로. 종합점수 '해외검색' 축.

    google_trends(term/brand/geo/period/ratio)에서 브랜드×geo별 최근 4포인트 평균 ratio를
    구해 geo 중 최고값을 채택(어느 해외 시장에서든 뜨면 반영). /100 정규화.
    테이블 없거나 비면 {} 반환(비파괴 → 종합점수는 커버리지 재정규화로 처리).
    반환: {brand: 0~1}
    """
    try:
        rows = session.execute(text(f"""
            WITH ranked AS (
                SELECT brand, geo, ratio,
                       ROW_NUMBER() OVER (PARTITION BY brand, geo ORDER BY period DESC) rn
                FROM {DB_SCHEMA}.google_trends
                WHERE brand IS NOT NULL
            )
            SELECT brand, AVG(ratio) FILTER (WHERE rn <= 4) AS recent
            FROM ranked GROUP BY brand, geo
        """)).fetchall()
    except Exception:
        return {}

    best: dict = {}
    for brand, recent in rows:
        if recent is None:
            continue
        v = min(float(recent) / 100.0, 1.0)
        if v > best.get(brand, 0.0):
            best[brand] = round(v, 3)
    return best


def get_demand_triangulation(session: Session) -> list[dict]:
    """
    뉴스(공급/PR) vs 검색(수요) 삼각검증. 브랜드별로 두 모멘텀을 대조해 라벨링:

      - 뉴스↑ & 검색↑   → '실질'    (real: PR과 실수요 동반 — 진짜 무브)
      - 뉴스↑ & 검색↓   → 'PR우세'  (pr: 보도는 뜨는데 검색 수요는 식음 — 노이즈 의심)
      - 검색↑ & 뉴스 정체 → '숨은수요' (latent: 검색은 느는데 보도 적음 — 선제 주목)
      - 그 외           → '안정'

    주의: 뉴스 모멘텀은 수집빈도 변화에 민감(최근 부풀림)하므로 판별의 핵심은 검색 방향.
    'PR우세'는 검색이 실제로 *식을 때*만(단순 정체 아님) 붙여 오탐을 줄인다.
    검색 데이터 없으면(테이블 부재) 각 브랜드 verdict=None. 대시보드/브리핑 공용.
    """
    news = compute_brand_momentum(session)
    search = get_search_momentum(session)

    out = []
    for n in news:
        b = n["brand"]
        s = search.get(b)
        news_up = n["signal"] == "rising"
        verdict = None
        if s is not None:
            search_up = s["signal"] == "rising"
            search_down = s["signal"] == "cooling"
            if news_up and search_up:
                verdict = "real"
            elif news_up and search_down:
                verdict = "pr"
            elif search_up and not news_up:
                verdict = "latent"
            else:
                verdict = "stable"
        out.append({
            "brand":          b,
            "tier":           n["tier"],
            "news_momentum":  n["momentum"],
            "news_signal":    n["signal"],
            "news_recent_4w": n["recent_4w"],
            "search_momentum": s["momentum"] if s else None,
            "search_signal":   s["signal"] if s else None,
            "search_recent":   s["recent"] if s else None,
            "verdict":         verdict,
        })
    # 검증된 실질 무브 우선 정렬: real > latent > pr > stable, 그 안에서 뉴스 활동량순
    rank = {"real": 0, "latent": 1, "pr": 2, "stable": 3, None: 4}
    out.sort(key=lambda x: (rank.get(x["verdict"], 4), -x["news_recent_4w"]))
    return out


def compute_brand_momentum(session: Session) -> list[dict]:
    """
    브랜드별 모멘텀 스코어 계산.

    momentum = recent_4w_count / max(prev_4w_count, 1)
    - > 1.5  → Rising  (인디 브랜드 급부상 / Tier2→1 승급 후보)
    - 0.7~1.5 → Stable
    - < 0.7  → Cooling (기존 브랜드 침체 / Tier1→2 강등 후보)

    Returns list of dicts sorted by momentum desc.
    """
    now = datetime.utcnow()
    now_cap      = now.isoformat()
    recent_start = (now - timedelta(weeks=4)).isoformat()
    prev_start   = (now - timedelta(weeks=8)).isoformat()
    prev_end     = recent_start

    # is_duplicate 필터 추가: 다른 쿼리는 모두 중복을 거르는데 이 모멘텀 쿼리만 빠져
    # 있어, 같은 사건의 중복기사가 recent_4w/prev_4w를 부풀리고 모멘텀이 종합스코어의
    # 지배축이라 왜곡이 전파됐다. published_date 상한(now)으로 미래일자 오류행도 제외.
    rows = session.execute(text(f"""
        SELECT
            brand,
            COUNT(*) FILTER (WHERE published_date >= :recent_start)               AS recent_4w,
            COUNT(*) FILTER (WHERE published_date >= :prev_start
                              AND  published_date <  :prev_end)                    AS prev_4w,
            COUNT(*) FILTER (WHERE published_date >= :recent_start
                              AND  importance = 'high')                            AS recent_high,
            -- 양이 아니라 질로 티어를 정하기 위한 축. 증시 스침 기사('[특징주] …
            -- 오가닉티코스메틱 상한가')가 실적_공시로 분류돼 건수를 부풀리는데,
            -- 분류기의 strategic_score는 그런 걸 이미 낮게 준다(기타 평균 30 vs
            -- 신시장_진출 80). 제목 키워드로 자르면 'Costco 입점 — 주가 100% 급등'
            -- 같은 진짜 사건까지 죽으므로 점수를 쓴다.
            COUNT(*) FILTER (WHERE published_date >= :recent_start
                              AND  COALESCE(strategic_score, 0) >= 60)             AS recent_q,
            COUNT(*)                                                               AS total
        FROM {DB_SCHEMA}.news_articles
        WHERE published_date >= :prev_start AND published_date < :now_cap
          AND (is_duplicate IS NOT TRUE AND is_self IS NOT TRUE)
          AND (brand_focus NOT IN ('incidental','unrelated') OR brand_focus IS NULL)
        GROUP BY brand
        ORDER BY brand
    """), {
        "recent_start": recent_start,
        "prev_start":   prev_start,
        "prev_end":     prev_end,
        "now_cap":      now_cap,
    }).fetchall()

    # monitored_brands에서 현재 tier 가져오기
    tier_rows = session.execute(text(
        f"SELECT name, tier FROM {DB_SCHEMA}.monitored_brands WHERE is_active = TRUE"
    )).fetchall()
    tier_map = {r[0]: r[1] for r in tier_rows}

    import math
    result = []
    for r in rows:
        brand, recent, prev = r[0], r[1] or 0, r[2] or 0
        recent_high, recent_q, total = r[3] or 0, r[4] or 0, r[5] or 0
        # prev_4w가 3건 미만이면 이전 기간 데이터 부족 → momentum neutral 처리
        if prev < 3:
            momentum = 1.0
        else:
            momentum = round(recent / prev, 2)
        if momentum > 1.5:
            signal = "rising"
        elif momentum < 0.7:
            signal = "cooling"
        else:
            signal = "stable"
        # HIGH 기사 1건 = 일반 기사 2건 가중치: 전략적 활동이 많은 브랜드가 상위에 위치
        sort_score = (recent + recent_high * 2) * math.log1p(momentum)
        result.append({
            "brand":        brand,
            "tier":         tier_map.get(brand, 2),
            "momentum":     momentum,
            "signal":       signal,
            "recent_4w":    recent,
            "prev_4w":      prev,
            "recent_high":  recent_high,
            "recent_q":     recent_q,     # strategic_score 60+ 건수(= 실질 신호량)
            "noise_pct":    round((1 - recent_q / recent) * 100) if recent else 0,
            "total_8w":     total,
            "_sort_score":  sort_score,
        })

    result.sort(key=lambda x: x["_sort_score"], reverse=True)
    return result


def upsert_brand_momentum(session: Session, brand: str, momentum: float) -> None:
    """monitored_brands 테이블의 momentum_score + last_scored 갱신."""
    session.execute(text(f"""
        UPDATE {DB_SCHEMA}.monitored_brands
        SET momentum_score = :momentum,
            last_scored    = NOW()
        WHERE name = :brand
    """), {"brand": brand, "momentum": momentum})
    session.commit()


def days_since_tier_change(session: Session, brand: str) -> "float | None":
    """마지막 tier 변경 후 경과일. 기록 없으면 None(제약 없음)."""
    row = session.execute(text(f"""
        SELECT EXTRACT(EPOCH FROM (NOW() - tier_changed_at)) / 86400.0
        FROM {DB_SCHEMA}.monitored_brands
        WHERE name = :brand AND tier_changed_at IS NOT NULL
    """), {"brand": brand}).fetchone()
    return float(row[0]) if row and row[0] is not None else None


def update_brand_tier(session: Session, brand: str, new_tier: int) -> None:
    """monitored_brands 테이블의 tier 승급/강등 + tier_changed_at 기록."""
    session.execute(text(f"""
        UPDATE {DB_SCHEMA}.monitored_brands
        SET tier = :tier,
            tier_changed_at = NOW()
        WHERE name = :brand
    """), {"brand": brand, "tier": new_tier})
    session.commit()


def get_brand_radar(session: Session) -> list[dict]:
    """대시보드 Brand Radar용: momentum + tier 정보 반환."""
    scores = compute_brand_momentum(session)

    # DB에 없는 브랜드(아직 기사 없는 Tier2) 보완
    all_brands_rows = session.execute(text(
        f"SELECT name, tier, momentum_score FROM {DB_SCHEMA}.monitored_brands WHERE is_active = TRUE"
    )).fetchall()
    scored_names = {s["brand"] for s in scores}
    for r in all_brands_rows:
        if r[0] not in scored_names:
            scores.append({
                "brand":       r[0],
                "tier":        r[1],
                "momentum":    r[2] or 0.0,
                "signal":      "stable",
                "recent_4w":   0,
                "prev_4w":     0,
                "recent_high": 0,
                "total_8w":    0,
            })

    import math
    for s in scores:
        if "_sort_score" not in s:
            s["_sort_score"] = (s["recent_4w"] + s["recent_high"] * 2) * math.log1p(s["momentum"])
    scores.sort(key=lambda x: (x["tier"], -x["_sort_score"]))
    return scores


# 서브신호 → 한국어 라벨
_COMPOSITE_DRV = {"momentum": "성장세", "financial": "매출", "trademark": "진출준비",
                  "demand": "국내검색", "retail": "해외판매", "oliveyoung": "올리브영",
                  "google": "해외검색"}
_VERDICT_DEMAND = {"real": 1.0, "latent": 0.7, "stable": 0.4, "pr": 0.2}


def get_brief_records(session: Session, days: int = 7, limit: int = 40) -> list[dict]:
    """브리핑 탭 통합 — (브랜드×국가) 하나로 조인해 한 번만 판정. 원본 신호 중복 제거.

    최근 N일 뉴스가 있는 (brand,country)를 키로, 브랜드/국가 단위 신호(수요검증·재무·상표·
    검색·리테일·수출)를 붙이고 규칙 기반 라벨+확신도를 매긴다. 점수는 쓰지 않고 주목도/확신도로.
    반환: 레코드 리스트(정렬·문구 생성은 렌더러). news_articles 없으면 [].
    """
    since = (datetime.utcnow() - timedelta(days=days)).isoformat()
    try:
        rows = session.execute(text(f"""
            WITH base AS (
              SELECT brand, country, published_date, importance, activity_type,
                     COALESCE(NULLIF(title_ko,''), title) AS headline, source_url,
                     COALESCE(NULLIF(article_body_ko,''), NULLIF(details,'')) AS summary,
                     product_name,
                     ROW_NUMBER() OVER (PARTITION BY brand, country ORDER BY published_date DESC) rn,
                     COUNT(*) OVER (PARTITION BY brand, country) AS cnt,
                     COUNT(*) FILTER (WHERE importance='high') OVER (PARTITION BY brand, country) AS hcnt
              FROM {DB_SCHEMA}.news_articles
              WHERE published_date >= :since
                AND is_duplicate IS NOT TRUE AND is_self IS NOT TRUE
                AND (brand_focus NOT IN ('incidental','unrelated') OR brand_focus IS NULL)
                AND brand IS NOT NULL AND country IS NOT NULL
                AND activity_type NOT IN ('실적_공시')
            ),
            heads AS (
              SELECT brand, country,
                     string_agg(DISTINCT COALESCE(NULLIF(title_ko,''), title), '||'
                                ORDER BY COALESCE(NULLIF(title_ko,''), title)) AS other_heads
              FROM (
                SELECT brand, country, title_ko, title,
                       ROW_NUMBER() OVER (PARTITION BY brand, country ORDER BY published_date DESC) rn2
                FROM {DB_SCHEMA}.news_articles
                WHERE published_date >= :since
                  AND is_duplicate IS NOT TRUE AND is_self IS NOT TRUE
                  AND (brand_focus NOT IN ('incidental','unrelated') OR brand_focus IS NULL)
                  AND brand IS NOT NULL AND country IS NOT NULL
                  AND activity_type NOT IN ('실적_공시')
              ) q WHERE rn2 BETWEEN 2 AND 4
              GROUP BY brand, country
            )
            SELECT b.brand, b.country, b.published_date, b.importance, b.activity_type,
                   b.headline, b.source_url, b.summary, b.product_name, b.cnt, b.hcnt,
                   h.other_heads
            FROM base b LEFT JOIN heads h ON h.brand=b.brand AND h.country=b.country
            WHERE b.rn = 1
        """), {"since": since}).fetchall()
    except Exception:
        return []
    if not rows:
        return []

    # 브랜드/국가 단위 신호 재사용(중복 조인 없이 dict 룩업)
    demand = {d["brand"]: d for d in get_demand_triangulation(session)}
    fins = {f["brand"]: f for f in get_competitor_financials(session)}
    tmc: dict = {}
    for b in get_trademark_signals(session).get("brands", []):
        tmc[b["brand"]] = tmc.get(b["brand"], 0) + (b.get("recent") or 0)
    naver = get_search_momentum(session)
    gspk: dict = {}
    for s in get_google_spikes(session):
        b = s.get("brand")
        if b and s.get("spike_ratio", 0) > gspk.get(b, 0):
            gspk[b] = s["spike_ratio"]
    retail = get_retail_performance(session)
    exp = {e["country_code"]: e for e in get_market_export_growth(session)}
    oy_best: dict = {}
    try:
        _cap = session.execute(text(f"SELECT MAX(capture_date) FROM {DB_SCHEMA}.oliveyoung_rankings")).scalar()
        if _cap:
            for r in session.execute(text(f"""
                SELECT brand, MIN(rank_position) FROM {DB_SCHEMA}.oliveyoung_rankings
                WHERE capture_date=:cap AND is_monitored AND brand IS NOT NULL AND rank_position IS NOT NULL
                GROUP BY brand"""), {"cap": _cap}).fetchall():
                oy_best[r[0]] = r[1]
    except Exception:
        oy_best = {}
    country_brand_cnt: dict = {}
    for r in rows:
        country_brand_cnt[r[1]] = country_brand_cnt.get(r[1], 0) + 1

    # 브랜드×국가 전략 신호 — 활동유형(마케팅 방식)·판매채널 집계. '어떻게 파는가'.
    tac: dict = {}
    try:
        for br, co, at, ch, c in session.execute(text(f"""
            SELECT brand, country, activity_type, channel, count(*)
            FROM {DB_SCHEMA}.news_articles
            WHERE published_date >= :since AND brand IS NOT NULL AND country IS NOT NULL
              AND is_duplicate IS NOT TRUE AND is_self IS NOT TRUE
              AND (brand_focus NOT IN ('incidental','unrelated') OR brand_focus IS NULL)
            GROUP BY brand, country, activity_type, channel
        """), {"since": since}).fetchall():
            d = tac.setdefault((br, co), {"acts": {}, "channels": {}})
            if at and at not in ("기타", "실적_공시"):
                d["acts"][at] = d["acts"].get(at, 0) + c
            if ch:
                for one in str(ch).split(","):
                    one = one.strip()
                    if one:
                        d["channels"][one] = d["channels"].get(one, 0) + c
    except Exception:
        tac = {}

    out = []
    for brand, country, pdate, imp, act, headline, url, summary, pname, cnt, hcnt, other_heads in rows:
        verdict = (demand.get(brand) or {}).get("verdict")
        sales_yoy = (fins.get(brand) or {}).get("rev_yoy_pct")
        nav = naver.get(brand) or {}
        search_up = nav.get("signal") == "rising"
        gt = gspk.get(brand)
        rp = retail.get(brand) or {}
        rank = rp.get("rank")
        # 리테일 순위 맥락(나라·카테고리·리뷰수) — 맥락 없는 '#1'은 오해 소지.
        # 대표 순위는 리뷰 볼륨이 있는 리스팅 우선(얕은 신규 스파이크 배제).
        rt_country = rp.get("country"); rt_cat = rp.get("category")
        rt_reviews = rp.get("review_count"); rt_url = rp.get("url")
        rt_product = rp.get("product"); rt_same = False
        _cats = rp.get("by_category") or []
        _by_cc = rp.get("by_country") or {}
        _same = _by_cc.get(country)
        _solid = [c for c in _cats if (c.get("review_count") or 0) >= 100]
        if _same and (_same.get("review_count") or 0) >= 30:
            # 카드 국가에 실제 리테일 성과가 있으면 그걸 주력으로(가장 정합)
            rank_solid = _same["rank"]; rt_country = country; rt_cat = _same.get("category")
            rt_reviews = _same.get("review_count"); rt_url = _same.get("url"); rt_product = _same.get("product")
            rt_same = True
        elif _solid:
            _b = min(_solid, key=lambda x: x["rank"])
            rank_solid = _b["rank"]; rt_country = _b.get("country"); rt_cat = _b.get("category")
            rt_reviews = _b.get("review_count"); rt_url = _b.get("url"); rt_product = _b.get("product")
        else:
            rank_solid = None
        oy = oy_best.get(brand)
        exp_yoy = (exp.get(country) or {}).get("yoy_pct")
        tm = tmc.get(brand, 0)

        axes = sum(1 for v in [verdict, rank, oy, exp_yoy, (tm or None),
                               sales_yoy, gt, (nav.get("momentum") if search_up else None)] if v)
        conf = "high" if axes >= 4 else ("mid" if axes >= 2 else "low")

        # 판정(조정): 점수 대신 규칙 · 기존 수요검증(verdict) 재사용
        strong_retail = (rank is not None and rank <= 15) or (oy is not None and oy <= 15)
        any_retail = (rank is not None and rank <= 30) or (oy is not None and oy <= 20)
        search_hot = search_up or (gt is not None and gt >= 1.5)
        if axes <= 1:
            label = "early"
        elif strong_retail and search_hot and (sales_yoy is None or sales_yoy > 0):
            label = "verified"                      # 리테일 상위 + 검색 동반 = 판매까지 검증
        elif exp_yoy is not None and exp_yoy >= 30 and country_brand_cnt.get(country, 0) >= 2:
            label = "market"                        # 국가 수출 급등 + 여러 브랜드 = 뜨는 시장
        elif verdict == "pr" or (imp == "high" and rank is None and oy is None):
            label = "pr"                            # 홍보 우세(기존 수요검증 재사용)
        elif any_retail or search_hot or (tm and tm > 0) or (exp_yoy is not None and exp_yoy >= 15):
            label = "watch"                         # 신호 있음 — 관찰 대상
        else:
            label = "early"

        out.append({
            "brand": brand, "country": country,
            "date": str(pdate)[:10], "importance": imp or "", "activity_type": act or "",
            "headline": headline or "", "url": url or "",
            "summary": (summary or "").strip(),
            "product_name": (pname or "").strip(),
            "other_heads": [h for h in (other_heads or "").split("||") if h][:3],
            "news_cnt": cnt or 0, "high_cnt": hcnt or 0,
            "verdict": verdict, "sales_yoy": sales_yoy,
            "search_up": search_up, "search_momentum": nav.get("momentum"),
            "google_spike": gt, "retail_rank": rank, "oy_rank": oy,
            "retail_rank_solid": rank_solid, "retail_country": rt_country,
            "retail_category": rt_cat, "retail_reviews": rt_reviews, "retail_url": rt_url,
            "retail_product": rt_product, "retail_same_country": rt_same,
            "tactics": (tac.get((brand, country)) or {}).get("acts", {}),
            "channels": (tac.get((brand, country)) or {}).get("channels", {}),
            "export_yoy": exp_yoy, "trademark_cnt": tm,
            "label": label, "confidence": conf,
            "attn": (hcnt or 0) * 2 + (cnt or 0),
        })
    _cw = {"high": 2, "mid": 1, "low": 0}
    out.sort(key=lambda x: (_cw[x["confidence"]], x["attn"]), reverse=True)
    return out[:limit]


def get_brand_products_map(session: Session, days: int = 45, per_brand: int = 5) -> dict:
    """브랜드별 최근 신제품·리뉴얼 — {brand: {'global':[{name,country,note}], 'domestic':[...]}}.
    제품명 있거나 신제품/리뉴얼 활동 기사. 국내(KR)/해외 분리, 이름 중복 제외, 최근 우선."""
    since = (datetime.utcnow() - timedelta(days=days)).isoformat()
    try:
        rows = session.execute(text(f"""
            SELECT brand, country, product_name,
                   COALESCE(NULLIF(title_ko,''), title) AS t, published_date
            FROM {DB_SCHEMA}.news_articles
            WHERE published_date >= :since
              AND product_name IS NOT NULL AND product_name <> ''
              AND lower(product_name) NOT IN ('null', 'none', 'n/a', '-')
              AND char_length(product_name) BETWEEN 2 AND 40
              AND is_duplicate IS NOT TRUE AND is_self IS NOT TRUE
              AND (brand_focus NOT IN ('incidental','unrelated') OR brand_focus IS NULL)
            ORDER BY brand, published_date DESC
        """), {"since": since}).fetchall()
    except Exception:
        return {}
    import re as _re

    def _norm_pn(x: str) -> str:
        """비교용 정규화 — 공백·기호를 지운다.

        '비타 토너, 세럼...'과 '비타토너, 세럼...', '프로 인텐시브 수딩'과
        '프로 인텐시브 스딩'(오타)이 각각 다른 제품으로 둘 다 올라오고 있었다.
        """
        return _re.sub(r"[^0-9a-z가-힣]", "", (x or "").lower())

    out: dict = {}
    for brand, country, pname, title, _pd in rows:
        if not brand:
            continue
        name = (pname or "").strip()
        # 한 칸에 제품 여러 개를 쉼표로 늘어놓은 경우가 많다
        # ('제로모공패드, PDRN 핑크 펩타이드 앰플, 콜라겐 나...'). 첫 제품만 쓴다.
        # 천단위 쉼표('2,000 PPM')에서는 자르지 않는다.
        name = _re.split(r",(?!\d{3}(?:\D|$))", name)[0].strip()
        # 제목류·문장류(따옴표·말줄임·… 포함)나 너무 긴 건 제외 — 진짜 제품명만
        if not name or len(name) > 40 or any(c in name for c in ("…", "”", "“", "?")):
            continue
        o = out.setdefault(brand, {"global": [], "domestic": []})
        if len(o["global"]) + len(o["domestic"]) >= per_brand:
            continue
        bucket = "domestic" if (country or "").upper() == "KR" else "global"
        nn = _norm_pn(name)
        if not nn:
            continue
        # 포함관계 + 유사도로 같은 제품을 묶는다. 앞자리 비교만으로는 오타가 뒤에
        # 있으면 못 잡는다 — '프로 인텐시브 수딩'과 '프로 인텐시브 스딩'이 둘 다 올라왔다.
        from difflib import SequenceMatcher as _SMp
        if any(nn[:8] in (_p := _norm_pn(x["name"])) or _p[:8] in nn
               or _SMp(None, nn, _p).ratio() >= 0.85
               for x in (o["global"] + o["domestic"])):
            continue
        o[bucket].append({"name": name, "country": country or "",
                          "note": (title or "").strip()[:74]})
    return out


def get_pending_brand_candidates(session: Session, limit: int = 8) -> list[dict]:
    """신흥 브랜드 발견 후보(대기) — 대시보드 상시 표시용. 테이블 없으면 []."""
    try:
        rows = session.execute(text(f"""
            SELECT name, ko_name, mention_count, sample_titles
            FROM {DB_SCHEMA}.brand_candidates WHERE status = 'pending'
            ORDER BY mention_count DESC, proposed_at DESC LIMIT :lim
        """), {"lim": limit}).fetchall()
    except Exception:
        return []
    return [{"name": r[0], "ko": r[1] or "", "count": r[2] or 0,
             "sample": (r[3] or "").split(" · ")[0]} for r in rows]


def get_brand_composite_score(session: Session) -> list[dict]:
    """
    브랜드 종합 스코어 — 성장세·해외판매·해외검색·매출·국내검색·올영·상표 7축을 0~100으로 통합.

    이 대시보드는 해외 공략용 → 해외 신호(해외판매·해외검색) 가중치를 크게. 각 서브신호
    0~1 정규화 후, 결측은 제외하고 존재하는 축의 가중치로 재정규화 + 커버리지 계수(여러 축이
    높아야 고득점). 실판매(아마존·올영)+해외검색(구글) 축으로 '조용한 실판매 강자'도 반영. 실패 시 [].
    반환: [{brand,tier,score,rank,subs{7:0~1|None},present{7:bool},verdict,drivers[상위2]}]
    """
    try:
        mo_list = compute_brand_momentum(session)
        mo = {m["brand"]: m for m in mo_list}
        rows = session.execute(text(
            f"SELECT name, tier FROM {DB_SCHEMA}.monitored_brands WHERE is_active = TRUE ORDER BY tier, name"
        )).fetchall()
        active = [(r[0], r[1]) for r in rows] or [(m["brand"], m.get("tier", 2)) for m in mo_list]
        fins = {f["brand"]: f for f in get_competitor_financials(session)}
        tm_sum: dict = {}
        for b in get_trademark_signals(session).get("brands", []):
            tm_sum[b["brand"]] = tm_sum.get(b["brand"], 0) + (b.get("recent") or 0)
        demand = {d["brand"]: d for d in get_demand_triangulation(session)}
        gdem = get_google_demand(session)          # 해외검색(구글) 축 — {brand: 0~1}
        # 실판매 축 — 아마존(해외) 최고순위 + 올영(국내) 최고순위
        retail_perf = get_retail_performance(session)          # {brand: {rank(최고), ...}}
        oy_best: dict = {}
        try:
            _cap = session.execute(text(
                f"SELECT MAX(capture_date) FROM {DB_SCHEMA}.oliveyoung_rankings")).scalar()
            if _cap:
                for r in session.execute(text(f"""
                    SELECT brand, MIN(rank_position) FROM {DB_SCHEMA}.oliveyoung_rankings
                    WHERE capture_date = :cap AND is_monitored
                      AND brand IS NOT NULL AND rank_position IS NOT NULL
                    GROUP BY brand"""), {"cap": _cap}).fetchall():
                    oy_best[r[0]] = r[1]
        except Exception:
            oy_best = {}
    except Exception:
        return []

    recent_vals = sorted(m["recent_4w"] for m in mo_list) or [1]
    p90 = recent_vals[max(0, int(len(recent_vals) * 0.9) - 1)] or 1  # 볼륨 정규화 분모
    tm_max = max(tm_sum.values()) if tm_sum else 0
    # 해외 공략용 → 해외 신호(해외판매·해외검색) 최우선. 성장세는 유지, 국내는 낮게.
    W = {"momentum": 0.22, "retail": 0.20, "google": 0.16, "financial": 0.14,
         "demand": 0.10, "oliveyoung": 0.08, "trademark": 0.10}

    out = []
    for brand, tier in active:
        m = mo.get(brand)
        subs: dict = {}
        present: dict = {}

        # 모멘텀 — 방향 + 볼륨 (항상 존재)
        mom = (m or {}).get("momentum", 1.0) or 1.0
        rec = (m or {}).get("recent_4w", 0) or 0
        direction = (min(max(mom, 0.5), 2.0) - 0.5) / 1.5
        volume = min(rec / p90, 1.0) if p90 else 0.0
        subs["momentum"] = round(0.7 * direction + 0.3 * volume, 3)
        present["momentum"] = True

        # 재무 YoY
        f = fins.get(brand)
        if f and f.get("rev_yoy_pct") is not None:
            x = min(max(f["rev_yoy_pct"], -20.0), 40.0)
            subs["financial"] = round((x + 20.0) / 60.0, 3)
            present["financial"] = True
        else:
            subs["financial"] = None
            present["financial"] = False

        # 상표 선행 (테이블 데이터 있을 때만)
        if tm_max > 0:
            subs["trademark"] = round(min(tm_sum.get(brand, 0) / tm_max, 1.0), 3)
            present["trademark"] = True
        else:
            subs["trademark"] = None
            present["trademark"] = False

        # 국내검색(네이버) 수요 — verdict 기반. 해외 검색은 별도 google 축으로 분리(이중계산 방지).
        d = demand.get(brand)
        verdict = (d or {}).get("verdict")
        if verdict:
            subs["demand"] = round(_VERDICT_DEMAND.get(verdict, 0.4), 3)
            present["demand"] = True
        else:
            subs["demand"] = None
            present["demand"] = False

        # 해외검색(구글 트렌드) — 해외 시장 조기 수요. 데이터 있을 때만.
        g = gdem.get(brand)
        if g is not None:
            subs["google"] = g
            present["google"] = True
        else:
            subs["google"] = None
            present["google"] = False

        # 아마존(해외) 실판매 — 최고순위 낮을수록 高. 1위=1.0, 50위+=0.
        rp = retail_perf.get(brand)
        if rp and rp.get("rank"):
            subs["retail"] = round(max(0.0, 1.0 - (rp["rank"] - 1) / 49.0), 3)
            present["retail"] = True
        else:
            subs["retail"] = None
            present["retail"] = False

        # 올리브영(국내) 실판매 — Top20 기준. 1위=1.0, 20위=0.
        oyr = oy_best.get(brand)
        if oyr:
            subs["oliveyoung"] = round(max(0.0, 1.0 - (oyr - 1) / 19.0), 3)
            present["oliveyoung"] = True
        else:
            subs["oliveyoung"] = None
            present["oliveyoung"] = False

        # 가변 가중합 + 커버리지 계수(축이 많이 잡힐수록 신뢰↑ → 여러 축 고득점이어야 상위)
        num = den = 0.0
        contrib: dict = {}
        for k, w in W.items():
            if present[k] and subs[k] is not None:
                num += w * subs[k]
                den += w
                contrib[k] = w * subs[k]
        present_n = sum(1 for k in W if present.get(k))
        coverage = 0.7 + 0.3 * min(present_n, 3) / 3.0   # 1축=0.8 … 3축+=1.0
        score = round(100 * (num / den) * coverage) if den > 0 else None

        drivers = [k for k, _ in sorted(contrib.items(), key=lambda kv: kv[1], reverse=True)[:2]]
        out.append({
            "brand": brand, "tier": tier, "score": score,
            "subs": subs, "present": present, "verdict": verdict,
            "drivers": [_COMPOSITE_DRV[k] for k in drivers],
        })

    out = [o for o in out if o["score"] is not None]
    out.sort(key=lambda x: x["score"], reverse=True)
    for i, o in enumerate(out):
        o["rank"] = i + 1
    return out


# 소셜 버즈 판정 — 조회수 총량은 오판을 부른다(광고 노출·스침 언급이 섞임).
# 구성비(전용·공식·자발)와 참여율로 '왜 뜨는지'를 가려낸다.
_VIRAL_MIN_VIEWS = 300_000      # '바이럴'로 부르려면 최소 이 정도 확산은 있어야
_SOCIAL_VERDICT = {
    "organic_viral": {"t": "자발 바이럴", "e": "🔥",
                      "d": "크리에이터들이 자발적으로 다루는 중 — 광고 없이 확산"},
    "paid_push":     {"t": "광고 주도", "e": "💰",
                      "d": "브랜드 공식 채널(광고) 비중이 큼 — 구매한 노출"},
    "mention_only":  {"t": "스침 언급", "e": "👀",
                      "d": "여러 브랜드 나열 영상에만 등장 — 전용 콘텐츠 적음"},
    "rising":        {"t": "관심 상승", "e": "📈", "d": "반응이 붙는 중"},
    "quiet":         {"t": "조용함", "e": "😴", "d": "유튜브 노출 미미"},
}


def get_social_verdict(session: Session, platform: str = "youtube") -> dict:
    """브랜드별 소셜 버즈 판정 — '왜 뜨는지'까지.

    반환: {brand: {verdict, label, emoji, desc, views, focus_pct, official_pct,
                   engagement, videos, top_title, delta_pct}}
    """
    from storage.repository import get_social_buzz
    try:
        buzz = get_social_buzz(session, platform=platform)
    except Exception:
        return {}
    out: dict = {}
    for brand, m in buzz.items():
        def g(k, d=0.0):
            v = (m.get(k) or {}).get("latest")
            return d if v is None else v
        total = g("recent_views")
        if not total:
            continue
        # 구성비 지표가 없는 브랜드(지표 확장 이전 수집분)는 판정 보류 —
        # '없음'을 0%로 읽으면 전부 '스침 언급'으로 오판된다.
        if "focus_views" not in m or "engagement_pct" not in m:
            continue
        focus_pct = (g("focus_views") / total * 100) if total else 0
        official_pct = (g("official_views") / total * 100) if total else 0
        eng = g("engagement_pct")

        # 볼륨을 안 보면 6만 조회와 1,230만 조회가 같은 '바이럴' 딱지를 받는다(190배 차이).
        # '바이럴'은 확산 규모까지 있어야 성립 → 최소 볼륨(_VIRAL_MIN_VIEWS) 요구.
        if total < 50_000:
            v = "quiet"
        elif official_pct >= 40:
            v = "paid_push"          # 광고비로 산 노출이 절반 가까이
        elif focus_pct < 40:
            v = "mention_only"       # haul/empties에만 스침
        elif eng >= 1.5 and focus_pct >= 60 and total >= _VIRAL_MIN_VIEWS:
            v = "organic_viral"      # 전용 콘텐츠 + 높은 참여 + 확산 규모 = 진짜 바이럴
        else:
            v = "rising"             # 조건은 좋으나 규모가 아직 작음
        meta = _SOCIAL_VERDICT[v]
        out[brand] = {
            "verdict": v, "label": meta["t"], "emoji": meta["e"], "desc": meta["d"],
            "views": int(total), "focus_pct": round(focus_pct), "official_pct": round(official_pct),
            "engagement": round(eng, 2), "videos": int(g("recent_videos")),
            "top_title": (m.get("top_video_views") or {}).get("meta", ""),
            "delta_pct": (m.get("recent_views") or {}).get("delta_pct"),
        }
    return out


# 유럽 마켓(DE/ES/IT/FR) 리뷰수가 천단위 구분자 '.' 때문에 1/1000로 잘려 저장되던
# 버그를 2026-09-18 수집분부터 고쳤다. 그 경계를 가로질러 증가분을 재면 같은 제품이
# 하루 만에 1,000배 는 것으로 보인다(유럽 중앙값 20 → 15,040). 경계 이전 스냅샷은
# 판매속도 계산에서 제외한다. 이 날짜 이후 데이터만 쌓이면 이 상수는 지워도 된다.
REVIEW_PARSER_FIX_DATE = "2026-09-18"


def get_sales_velocity(session: Session, days: int = 35, min_span_days: int = 7,
                       stale_days: int = 7) -> dict:
    """리뷰 증가 속도 — 판매 '규모'가 아니라 **반응이 쌓이는 속도**의 프록시.

    아마존 순위는 카테고리 내 상대값이라 경쟁 강도가 다르면 체감과 어긋나는데,
    리뷰 증가분/일은 카테고리·국가를 가로질러 비교 가능한 절대값이라 보완재가 된다.
    ※ 한계(과장 금지): 실판매량 ground truth와 대조된 적이 없고, 국가별 리뷰 전환율도
      다르다(중앙값 GB 41 / US 11 / JP 1.3). '순위보다 정확하다'가 아니라
      '순위가 놓치는 면을 보여준다' 정도로만 해석할 것.

    QA로 교정한 설계(모두 실측 근거):
      · 같은 ASIN이 여러 마켓에 동시 랭크인하는데 아마존은 **리뷰풀을 공유**한다.
        (ASIN,country)로 더하면 같은 리뷰를 국가 수만큼 중복 가산(실측 속도합의 40%).
        → ASIN당 최고 속도 1건만 채택.
      · 같은 상품이 하루에 여러 카테고리로 랭크인해 중복 행(실측 176건)·리뷰수 불일치 →
        날짜별 선집계(MAX)로 결정성 확보.
      · 리뷰수 감소는 제외가 아니라 **0으로 클램프** — 제외하면 성과 나쁜 쪽만 빠져
        브랜드 속도가 구조적으로 위로 편향된다.
      · 마지막 관측이 오래된 상품은 제외(stale_days) — 이미 랭킹에서 사라진 과거 속도가
        '현재 속도'로 섞이던 문제(실측 22/146건).
      · 관측 간격 min_span_days 미만 제외(표본 부족).
    반환: {brand: {velocity(합), median(상품당 중앙값), products(고유 ASIN 수),
                   top:{product,country,category,rank,velocity,reviews}}}
      velocity는 합이라 랭킹에 많이 걸린 브랜드가 커진다(노출 폭 × 반응률).
      브랜드 간 '상품 하나의 힘'을 비교하려면 median을 봐라.
    """
    asin = "substring(product_url from '/dp/([A-Z0-9]{10})')"
    try:
        rows = session.execute(text(f"""
            WITH daily AS (      -- 상품×국가×날짜 단위로 먼저 접어 중복·비결정성 제거
                SELECT {asin} AS asin, country, capture_date,
                       MAX(brand) AS brand, MAX(review_count) AS review_count,
                       MIN(rank) AS rank,
                       (ARRAY_AGG(product_name ORDER BY rank))[1] AS product_name,
                       (ARRAY_AGG(category ORDER BY rank))[1] AS category
                FROM {DB_SCHEMA}.retail_rankings
                WHERE review_count IS NOT NULL AND is_monitored
                  AND brand IS NOT NULL AND product_url IS NOT NULL
                  AND capture_date >= CURRENT_DATE - :days
                  AND capture_date >= DATE :fixdate   -- 리뷰 파서 수정 경계(위 상수 주석)
                GROUP BY 1, 2, 3
            ), snap AS (
                SELECT *,
                       ROW_NUMBER() OVER (PARTITION BY asin, country ORDER BY capture_date) rf,
                       ROW_NUMBER() OVER (PARTITION BY asin, country ORDER BY capture_date DESC) rl
                FROM daily
            )
            SELECT l.brand, l.asin, l.product_name, l.country, l.category, l.rank, l.review_count,
                   (l.review_count - f.review_count) AS gain,
                   (l.capture_date - f.capture_date) AS span,
                   (CURRENT_DATE - l.capture_date) AS staleness
            FROM snap f
            JOIN snap l ON f.asin = l.asin AND f.country = l.country AND f.rf = 1 AND l.rl = 1
            WHERE (l.capture_date - f.capture_date) >= :span
              AND (CURRENT_DATE - l.capture_date) <= :stale
        """), {"days": days, "span": min_span_days, "stale": stale_days,
                "fixdate": REVIEW_PARSER_FIX_DATE}).fetchall()
    except Exception as e:
        logger.warning("판매 속도 계산 실패: %s", e)
        return {}

    # 1) ASIN당 최고 속도만 채택 — 마켓 간 리뷰풀 공유라 국가별 합산은 중복 가산
    best: dict = {}
    for brand, asin_v, pname, country, cat, rank, reviews, gain, span, _st in rows:
        span = max(int(span or 0), 1)
        vel = max(float(gain or 0), 0.0) / span      # 감소는 0으로 클램프(제외하면 편향)
        key = (brand, asin_v)
        cur = best.get(key)
        if cur is None or vel > cur["velocity"]:
            best[key] = {"brand": brand, "velocity": vel, "product": pname or "",
                         "country": country, "category": cat, "rank": rank,
                         "reviews": int(reviews or 0)}

    # 2) 브랜드 집계 — 합(노출 폭 반영) + 중앙값(상품 하나의 힘)
    out: dict = {}
    for v in best.values():
        o = out.setdefault(v["brand"], {"velocity": 0.0, "median": 0.0,
                                        "products": 0, "_vals": [], "top": None})
        o["velocity"] += v["velocity"]
        o["products"] += 1
        o["_vals"].append(v["velocity"])
        if o["top"] is None or v["velocity"] > o["top"]["velocity"]:
            o["top"] = {"product": v["product"], "country": v["country"],
                        "category": v["category"], "rank": v["rank"],
                        "velocity": round(v["velocity"], 1), "reviews": v["reviews"]}
    import statistics as _st_mod
    for o in out.values():
        o["velocity"] = round(o["velocity"], 1)
        o["median"] = round(_st_mod.median(o.pop("_vals")), 1)
    return out


def get_launch_hits(session: Session, days: int = 90, min_reviews: int = 100) -> list:
    """'발표한 신제품이 실제 리테일에 안착했는가' — 발표→성과 연결 사례.

    주의(의도적 설계): '이행률 %'는 만들지 않는다. 발표는 주로 국내 시장인데 리테일
    데이터는 아마존 상위 랭킹뿐이라, 미등장을 '실패'로 읽으면 거짓이 된다
    (국내 전용 출시·상위 100위 밖 판매를 구분할 수 없음). 그래서 **증명 가능한
    positive(안착 사례)만** 반환한다.

    매칭은 LLM(한글 발표명 ↔ 영문 아마존명 음차)이 필요하고 mid 신뢰도는 오매칭이
    확인돼(마이크로니들링 세럼→Retinal Shot) high만 채택한다. 호출부에서 매칭 결과를
    넘겨받는 구조 — 이 함수는 후보 데이터만 구성(LLM 비용은 캐시 계층에서 관리).
    반환: [{brand, announced:[...], retail:[{product,country,category,rank,reviews}]}]
    """
    try:
        ann_rows = session.execute(text(f"""
            SELECT brand, product_name, MIN(published_date)::date AS first_seen
            FROM {DB_SCHEMA}.news_articles
            WHERE activity_type = '신제품_런칭' AND product_name IS NOT NULL
              AND char_length(product_name) BETWEEN 3 AND 40
              AND product_name !~ '[…”“?]'
              AND published_date >= now() - (:d || ' days')::interval
              AND is_duplicate IS NOT TRUE AND is_self IS NOT TRUE
            GROUP BY brand, product_name
        """), {"d": days}).fetchall()
        ret_rows = session.execute(text(f"""
            SELECT DISTINCT ON (brand, product_name)
                   brand, product_name, country, category, rank, review_count
            FROM {DB_SCHEMA}.retail_rankings
            WHERE is_monitored AND product_name IS NOT NULL
              AND review_count >= :mr
              AND capture_date >= CURRENT_DATE - 14
            ORDER BY brand, product_name, rank
        """), {"mr": min_reviews}).fetchall()
    except Exception as e:
        logger.warning("발표-안착 후보 조회 실패: %s", e)
        return []

    by_brand: dict = {}
    for brand, pname, _fs in ann_rows:
        by_brand.setdefault(brand, {"brand": brand, "announced": [], "retail": []})["announced"].append(pname)
    for brand, pname, country, cat, rank, rc in ret_rows:
        if brand in by_brand:
            by_brand[brand]["retail"].append({
                "product": pname, "country": country, "category": cat,
                "rank": rank, "reviews": int(rc or 0)})
    return [v for v in by_brand.values() if v["announced"] and v["retail"]]


# NICE 전체 재무 집계 캐시. 이 쿼리 하나가 Supabase egress 1위였다 —
# 46,719행 전수를 GROUP BY로 훑는데 WHERE가 없어 인덱스가 듣지 않고,
# 대시보드 1회 생성에 2번씩 불려 누적 1,840만 행이 빠져나갔다.
# 원본은 NICE 수집(월 1회)에만 바뀌므로 짧은 TTL로도 거의 다 걸린다.
# 반환 객체는 호출부가 읽기만 한다(세 군데 모두 다른 구조를 새로 만든다).
_ALLCO_CACHE: dict = {}
_ALLCO_TTL = 1800           # 30분


def get_all_company_financials(session: Session, cosmetic_only: bool = False) -> dict:
    """NICE BizLine 전체 기업 재무 — 기획팀 '전체 데이터 조회'용.

    기존 get_nice_financials는 우리 모니터링 브랜드와 매칭된 회사만 반환해 전체 시장을
    볼 수 없었다. 여기서는 적재된 7천여 개사를 연도×지표로 피벗해 그대로 돌려준다.
    (단위: 원본 그대로. 화장품업 해당 여부는 is_cosmetic 플래그로 필터)
    반환: {years:[...], rows:[{company, industry, cosmetic, brands,
                               rev:{yr:amt}, op:{yr:amt}, ad:{yr:amt}}]}
    """
    # 같은 상호가 여러 업종코드로 등재된 별개 법인이 13개사 있다. metric별로 MAX를 잡으면
    # 매출은 도매 법인, 영업이익은 제조 법인에서 오는 식으로 한 행에 섞인다(실측 7건).
    # 업종코드까지 키에 넣어 법인을 분리한 뒤, 회사당 '최신연도 매출이 가장 큰 법인' 하나만
    # 고른다. 화장품업 여부도 그 법인의 값을 그대로 쓴다(BOOL_OR로 뭉개면 비화장품 법인
    # 매출이 '화장품업만' 화면에 들어온다 — (주)바로 도매 424억이 화장품 매출로 잡히던 건).
    import time as _t
    _hit = _ALLCO_CACHE.get(bool(cosmetic_only))
    if _hit and _t.time() - _hit[0] < _ALLCO_TTL:
        return _hit[1]

    try:
        where = "WHERE is_cosmetic" if cosmetic_only else ""
        rows = session.execute(text(f"""
            SELECT company, industry_code, MAX(industry_name) AS industry,
                   BOOL_OR(is_cosmetic) AS cosmetic, metric, year, MAX(amount) AS amount
            FROM {DB_SCHEMA}.nice_financials
            {where}
            GROUP BY company, industry_code, metric, year
        """)).fetchall()
    except Exception as e:
        session.rollback()
        logger.warning("전체 기업 재무 조회 실패: %s", e)
        return {"years": [], "rows": []}

    # 회사명만 있으면 기획팀이 어느 회사인지 모른다 → 대표 브랜드를 같이 보여준다.
    # 출처는 NICE 원본 엑셀의 태그 시트뿐이다(109개사). LLM 추정은 오답률이 높아 쓰지 않는다 —
    # 모르는 회사는 빈칸으로 두는 편이 틀린 브랜드를 띄우는 것보다 낫다.
    # matched: 우리가 모니터링하는 경쟁 브랜드명(있으면 그 회사가 추적 대상).
    # single: 회사≈브랜드인지(아누아=더파운더즈) 아니면 회사 전체 수치인지(구달=클리오).
    brands: dict = {}
    matched: dict = {}
    single: dict = {}
    try:
        for co, bt, mb, sb in session.execute(text(
                f"SELECT company, brand_tags, matched_brands, is_single_brand "
                f"FROM {DB_SCHEMA}.nice_company_brands")).fetchall():
            if (bt or "").strip():
                brands.setdefault(co, bt.strip())
            if (mb or "").strip():
                matched.setdefault(co, mb.strip())
                single.setdefault(co, bool(sb))
    except Exception as e:
        session.rollback()
        logger.warning("기업 브랜드 태그 조회 실패: %s", e)

    _M = {"매출액": "rev", "영업이익": "op", "광고비": "ad"}
    acc: dict = {}
    years: set = set()
    for company, ind_code, industry, cosmetic, metric, year, amount in rows:
        key = _M.get(metric)
        if not key or amount is None:
            continue
        years.add(int(year))
        o = acc.setdefault((company, ind_code),
                           {"company": company, "industry": industry or "",
                            "cosmetic": bool(cosmetic),
                            "brands": brands.get(company, ""),
                            "matched": matched.get(company, ""),
                            "single": single.get(company, False),
                            "rev": {}, "op": {}, "ad": {}})
        o[key][int(year)] = int(amount)
    ys = sorted(years)
    last = ys[-1] if ys else None

    # 상호가 같은 법인이 여럿이면 최신 연도 매출이 가장 큰 쪽 하나만 남긴다.
    # 매출이 없으면 결정적으로 고르기 위해 업종코드를 2차 기준으로 쓴다.
    best: dict = {}
    for (company, ind_code), o in acc.items():
        cur = best.get(company)
        keyv = ((o["rev"].get(last) or 0), ind_code or "")
        if cur is None or keyv > cur[0]:
            best[company] = (keyv, o)
    out = [o for _k, o in best.values()]
    # 최신 연도 매출 내림차순(없으면 뒤로) — 기획팀이 규모 순으로 훑기 편하게.
    # 동률에서 순서가 흔들리지 않도록 회사명을 2차 기준으로 고정한다.
    out.sort(key=lambda r: (-(r["rev"].get(last) or 0), r["company"]))
    payload = {"years": ys, "rows": out}
    _ALLCO_CACHE[bool(cosmetic_only)] = (_t.time(), payload)
    return payload


def get_dart_yoy(session: Session) -> dict:
    """DART 상장사 실적 + 동일기간 YoY. 반환 {brand: {corp, year, reprt, revenue, prev, yoy, op}}.

    분기 누적은 같은 reprt_code끼리만 비교해야 정확하다(2026 반기 vs 2025 반기).
    """
    try:
        rows = session.execute(text(f"""
            SELECT c.brand, c.corp_name, c.bsns_year, c.reprt_code, c.revenue, c.op_income,
                   p.revenue AS prev_rev, c.fs_div
            FROM {DB_SCHEMA}.competitor_financials c
            LEFT JOIN {DB_SCHEMA}.competitor_financials p
              ON p.brand = c.brand AND p.reprt_code = c.reprt_code
             AND p.bsns_year = c.bsns_year - 1
            WHERE c.revenue IS NOT NULL
            -- 같은 연도에 연간·반기가 함께 있으면 어느 것을 '최신'으로 볼지 규칙이 필요하다.
            -- 정렬이 연도뿐이면 브랜드마다 다른 보고서가 뽑혀(실측) 한 열에 연간과 반기가 섞인다.
            ORDER BY c.bsns_year DESC,
                     array_position(ARRAY['11011','11014','11012','11013'], c.reprt_code)
        """)).fetchall()
    except Exception as e:
        session.rollback()
        logger.warning("DART YoY 조회 실패: %s", e)
        return {}
    _RC = {"11013": "1분기", "11012": "상반기", "11014": "3분기누적", "11011": "연간"}
    out: dict = {}
    for brand, corp, yr, rc, rev, op, prev, fs in rows:
        if brand in out:            # 최신 연도 1건만
            continue
        yoy = ((rev - prev) / prev * 100) if (prev and prev > 0) else None
        out[brand] = {"corp": corp or "", "year": int(yr), "reprt": _RC.get(rc, rc),
                      "revenue": int(rev), "prev": int(prev) if prev else None,
                      "yoy": round(yoy, 1) if yoy is not None else None,
                      "op": int(op) if op else None,
                      # 연결(CFS)이면 자회사 합산이라 NICE 별도 기준보다 크다.
                      # 아모레는 60% 차이가 나므로 어느 기준인지 화면에 밝혀야 한다.
                      "fs": "연결" if (fs or "").upper() == "CFS" else "별도"}
    return out


# ── 데이터 탐색(기획팀 전체 조회) ───────────────────────────────────────────
# 누적 데이터를 한 곳에서 기간·브랜드·국가로 걸러 보고 CSV로 받기 위한 화이트리스트.
# 사용자 입력이 SQL에 직접 들어가지 않도록 테이블·컬럼은 여기 정의된 것만 허용한다.
EXPLORE_DATASETS = {
    "news": {
        "label": "뉴스·활동", "table": "news_articles", "date": "published_date",
        "cols": [("published_date::date::text", "날짜"), ("brand", "브랜드"), ("country", "국가"),
                 ("activity_type", "활동유형"), ("importance", "중요도"),
                 ("COALESCE(NULLIF(title_ko,''), title)", "제목"), ("channel", "채널"),
                 ("product_name", "제품"), ("source_url", "링크")],
        "brand": "brand", "country": "country",
        "where": "is_duplicate IS NOT TRUE AND is_self IS NOT TRUE",
        # 본문은 평균 2,700자라 목록에 실으면 한 쪽이 1.4MB가 된다. 행 id만 같이
        # 내려보내고 펼칠 때 explore_body()로 그 한 건만 가져온다.
        "body": "article_body",
    },
    "retail": {
        "label": "아마존 순위", "table": "retail_rankings", "date": "capture_date",
        "cols": [("capture_date::text", "날짜"), ("brand", "브랜드"), ("country", "국가"),
                 ("category", "카테고리"), ("rank", "순위"), ("product_name", "제품"),
                 ("review_count", "리뷰수"), ("rating", "별점")],
        "brand": "brand", "country": "country", "where": "is_monitored",
    },
    "oliveyoung": {
        "label": "올리브영 순위", "table": "oliveyoung_rankings", "date": "capture_date",
        "cols": [("capture_date::text", "날짜"), ("brand", "브랜드"), ("category", "카테고리"),
                 ("rank_position", "순위"), ("goods_name", "제품")],
        "brand": "brand", "country": None, "where": "",
    },
    "export": {
        "label": "수출(관세청)", "table": "export_stats", "date": "period",
        "cols": [("period::text", "기간"), ("country_name", "국가"), ("hs_cd", "HS코드"),
                 ("exp_usd", "수출액USD")],
        "brand": None, "country": "country_code", "where": "",
    },
    "finance": {
        "label": "재무(NICE)", "table": "nice_financials", "date": None,
        "cols": [("year::text", "연도"), ("company", "회사"), ("industry_name", "업종"),
                 ("metric", "지표"), ("amount", "금액(천원)"), ("is_cosmetic", "화장품업")],
        "brand": None, "country": None,
        # 우리가 등록한 브랜드의 회사만. 제한을 안 걸면 NICE 전체 7,209개사
        # 46,719행이 그대로 내려받아진다 — 구매 데이터를 통째로 내보내는 셈이고,
        # 받는 사람 입장에서도 무관한 회사가 99%다.
        "where": ("company IN (SELECT company FROM " + DB_SCHEMA +
                  ".nice_company_brands WHERE COALESCE(matched_brands, '') <> '')"),
    },
    "social": {
        "label": "소셜(유튜브)", "table": "social_metrics", "date": "captured_date",
        "cols": [("captured_date::text", "날짜"), ("platform", "플랫폼"), ("brand", "브랜드"),
                 ("metric", "지표"), ("value", "값"), ("meta", "비고")],
        "brand": "brand", "country": None, "where": "",
    },
    "trademark": {
        "label": "해외 상표", "table": "trademark_filings", "date": "app_date",
        "cols": [("app_date::text", "출원일"), ("brand", "브랜드"), ("country", "국가"),
                 ("mark_name", "상표명"), ("applicant", "출원인"),
                 ("cls_code", "분류"), ("reg_date::text", "등록일")],
        "brand": "brand", "country": "country", "where": "is_own IS NOT TRUE",
    },
}


def explore_query(session: Session, dataset: str, date_from: str = "", date_to: str = "",
                  brand: str = "", country: str = "", limit: int = 500,
                  offset: int = 0, max_rows: int = 5000,
                  with_body: bool = False) -> dict:
    """데이터 탐색 — 화이트리스트 기반 안전 조회.

    반환 {cols, rows, total, label, ignored}. ignored는 이 데이터셋에 적용할 수
    없어 무시된 필터 이름 목록이다(예: 재무는 기간·브랜드 축이 없다).
    max_rows는 한 번에 가져올 상한 — 화면은 5천, CSV 내려받기는 더 크게 준다.
    with_body는 기사 본문을 열로 붙인다(내려받기 전용). 본문은 평균 3,300자라
    화면 목록에 실으면 한 쪽이 수 MB가 된다.
    """
    spec = EXPLORE_DATASETS.get(dataset)
    if not spec:
        return {"cols": [], "rows": [], "total": 0, "label": "", "error": "알 수 없는 데이터셋"}
    conds, params = [], {}
    # ignored: 사용자가 걸었지만 이 데이터셋에는 적용할 축이 없는 필터.
    # 조용히 버리면 '2099년 재무 46,719건'처럼 전체를 필터 결과로 오독하게 된다.
    ignored = []
    if spec["where"]:
        conds.append(spec["where"])
    if date_from or date_to:
        if spec["date"]:
            if date_from:
                conds.append(f"{spec['date']} >= :df"); params["df"] = date_from
            if date_to:
                conds.append(f"{spec['date']} <= :dt"); params["dt"] = date_to + " 23:59:59"
        else:
            ignored.append("기간")
    if brand:
        if spec["brand"]:
            # 부분일치는 'Cos'가 VT Cosmetics까지 긁어오므로(실측 527건 중 507건) 정확일치로 건다.
            conds.append(f"lower({spec['brand']}) = lower(:b)"); params["b"] = brand.strip()
        else:
            ignored.append("브랜드")
    if country:
        if spec["country"]:
            conds.append(f"lower({spec['country']}) = lower(:c)"); params["c"] = country.strip()
        else:
            ignored.append("국가")
    where = ("WHERE " + " AND ".join(conds)) if conds else ""
    cols = list(spec["cols"])
    if with_body and spec.get("body"):
        cols.append((f"COALESCE({spec['body']}, '')", "본문"))
    sel = ", ".join(f"{expr} AS c{i}" for i, (expr, _lbl) in enumerate(cols))
    # 날짜만으로 정렬하면 동률군(예: 같은 날 135행)의 순서가 페이지마다 달라져
    # 1쪽과 2쪽에 같은 행이 나오고 어떤 쪽에도 안 나오는 행이 생긴다.
    # id를 tie-breaker로 붙여 전체 순서를 유일하게 고정한다. NULL 날짜는 뒤로.
    order = (f"ORDER BY {spec['date']} DESC NULLS LAST, id DESC"
             if spec["date"] else "ORDER BY id DESC")
    try:
        total = session.execute(text(
            f"SELECT count(*) FROM {DB_SCHEMA}.{spec['table']} {where}"), params).scalar() or 0
        cap = max(1, int(max_rows))
        params.update({"lim": max(1, min(int(limit), cap)), "off": max(0, int(offset))})
        rows = session.execute(text(
            f"SELECT {sel} FROM {DB_SCHEMA}.{spec['table']} {where} {order} "
            f"LIMIT :lim OFFSET :off"), params).fetchall()
    except Exception as e:
        # 실패한 트랜잭션을 되돌려야 같은 세션의 다음 쿼리가 InFailedSqlTransaction으로
        # 연쇄 실패하지 않는다. 예외 원문은 스키마·SQL이 노출되므로 로그에만 남긴다.
        session.rollback()
        logger.warning("데이터 탐색 실패 [%s]: %s", dataset, e)
        return {"cols": [], "rows": [], "total": 0, "label": spec["label"],
                "ignored": [], "error": "조회 중 오류가 발생했습니다."}
    out = {"cols": [lbl for _e, lbl in cols],
           "rows": [[("" if v is None else v) for v in r] for r in rows],
           "total": int(total), "label": spec["label"], "ignored": ignored}
    return out


def _explore_distinct(session: Session, spec: dict, col: str) -> list:
    """필터 후보값 — 자유 입력 대신 실제 존재하는 값에서 고르게 하려고."""
    if not spec.get(col):
        return []
    conds = [f"{spec[col]} IS NOT NULL"]
    if spec["where"]:
        conds.append(spec["where"])
    try:
        rows = session.execute(text(
            f"SELECT DISTINCT {spec[col]} FROM {DB_SCHEMA}.{spec['table']} "
            f"WHERE {' AND '.join(conds)}")).fetchall()
    except Exception as e:
        session.rollback()
        logger.warning("필터 후보 조회 실패 [%s.%s]: %s", spec["table"], col, e)
        return []
    vals = sorted({str(r[0]).strip() for r in rows if r[0] is not None and str(r[0]).strip()})
    return vals[:300]


def explore_summary(session: Session) -> list:
    """데이터셋별 적재 현황(건수·기간·필터 축·후보값) — '전체 흐름'을 한눈에."""
    out = []
    for key, spec in EXPLORE_DATASETS.items():
        # 카드 건수는 표와 같은 기준이어야 한다. raw count(*)를 세면 '아마존 6,629건'을
        # 보고 눌렀는데 3,197건이 나온다(중복·비모니터링·자사분 제외 차이).
        where = f"WHERE {spec['where']}" if spec["where"] else ""
        try:
            if spec["date"]:
                r = session.execute(text(
                    f"SELECT count(*), MIN({spec['date']})::date::text, MAX({spec['date']})::date::text "
                    f"FROM {DB_SCHEMA}.{spec['table']} {where}")).fetchone()
                out.append({"key": key, "label": spec["label"], "count": int(r[0] or 0),
                            "from": r[1] or "", "to": r[2] or ""})
            else:
                n = session.execute(text(
                    f"SELECT count(*) FROM {DB_SCHEMA}.{spec['table']} {where}")).scalar()
                out.append({"key": key, "label": spec["label"], "count": int(n or 0),
                            "from": "", "to": ""})
        except Exception as e:
            # rollback 없이 넘어가면 트랜잭션이 aborted로 남아 나머지 6개 데이터셋이
            # 전부 연쇄 실패한다 → 카드가 전멸해 '수집 전면 중단'으로 오독된다.
            session.rollback()
            logger.warning("적재 현황 조회 실패 [%s]: %s", key, e)
            out.append({"key": key, "label": spec["label"], "count": 0, "from": "", "to": ""})
        # 어떤 필터를 걸 수 있는 데이터셋인지 화면이 알아야 쓸 수 없는 칸을 감출 수 있다
        out[-1].update({
            "has_date": bool(spec["date"]),
            "has_body": bool(spec.get("body")),   # 내려받기에 본문을 붙일 수 있는 데이터셋
            "brands": _explore_distinct(session, spec, "brand"),
            "countries": _explore_distinct(session, spec, "country"),
        })
    return out


def get_shelf_position(session: Session, days: int = 30) -> dict:
    """올리브영 선반에서 자사가 어디쯤인지 — 카테고리별 비교군 대비 순위.

    '우리 위치'가 리뷰 점수 두 줄뿐이라는 지적에 대한 답. 경쟁사 34개는
    상세히 추적하면서 정작 같은 선반의 글로벌 더마(라로슈포제·바이오더마)는
    목록에 없었다. 수집은 이미 되고 있었고 매핑만 없었다.

    반환: {categories: [{category, rows: [{brand, days, avg, best, is_self}],
                         self_rank, total_brands}], suggestions: [...]}
      suggestions = 코어 밖인데 기준을 넘은 브랜드(사람이 승인해 추가).
    """
    from config.shelf_peers import SHELF_PEERS, _PEER_MIN_DAYS, _PEER_MAX_AVG
    out, sugg = [], []
    try:
        cats = [r[0] for r in session.execute(text(f"""
            SELECT DISTINCT category FROM {DB_SCHEMA}.oliveyoung_rankings
            WHERE brand = 'CellFusionC' AND category IS NOT NULL""")).fetchall()]
    except Exception as e:
        logger.warning("선반 위치 조회 실패: %s", e)
        return {"categories": [], "suggestions": []}

    for cat in cats:
        try:
            rows = session.execute(text(f"""
                SELECT brand_name, COUNT(DISTINCT capture_date) d,
                       ROUND(AVG(rank_position))::int a, MIN(rank_position) b
                FROM {DB_SCHEMA}.oliveyoung_rankings
                WHERE category = :c AND brand_name IS NOT NULL
                  AND capture_date >= CURRENT_DATE - :d
                GROUP BY 1"""), {"c": cat, "d": days}).fetchall()
        except Exception as e:
            logger.warning("선반 위치 조회 실패 [%s]: %s", cat, e)
            continue
        peers = set(SHELF_PEERS.get(cat, []))
        by_name = {r[0]: r for r in rows}
        shown = []
        for name in list(peers) + ["셀퓨전씨"]:
            r = by_name.get(name)
            if not r:
                continue
            shown.append({"brand": name, "days": r[1], "avg": r[2], "best": r[3],
                          "is_self": name == "셀퓨전씨"})
        shown.sort(key=lambda x: (x["avg"], -x["days"]))
        # 자사가 그 기간에 한 번도 순위에 없었다면 그 자체가 정보다.
        # 조용히 빼면 '우리 위치' 섹션에서 우리만 사라진다.
        if not any(x["is_self"] for x in shown):
            shown.append({"brand": "셀퓨전씨", "days": 0, "avg": None, "best": None,
                          "is_self": True, "absent": True})
        self_rank = next((i + 1 for i, x in enumerate(shown) if x["is_self"]), None)
        out.append({"category": cat, "rows": shown, "self_rank": self_rank,
                    "total_brands": len(rows)})
        # 코어 밖에서 기준을 넘은 브랜드 → 추가 제안(자동 편입 안 함)
        for n, d, a, b in rows:
            if n not in peers and n != "셀퓨전씨" and d >= _PEER_MIN_DAYS and a <= _PEER_MAX_AVG:
                sugg.append({"category": cat, "brand": n, "days": d, "avg": a, "best": b})
    sugg.sort(key=lambda x: (x["avg"], -x["days"]))
    return {"categories": out, "suggestions": sugg}


def brand_segments(session) -> dict:
    """브랜드 → 사업 구분('skincare' / 'device' / 'both').

    자사 디바이스 사업에 맞춰 경쟁사를 세 갈래로 본다. 전업 디바이스는
    소비자가 보는 브랜드명으로 등록돼 있다(클래시스가 아니라 스케덤,
    아모레가 아니라 메이크온) — 모회사 이름을 걸면 이미 등록된 자회사
    기사가 전부 그쪽으로 오귀속되기 때문이다.

    값이 없는 브랜드는 'skincare'로 본다. 화면에서 '구분 없음' 칸을
    따로 만들면 대부분이 거기 쌓여 필터가 무의미해진다.
    """
    from sqlalchemy import text
    from config.settings import DB_SCHEMA
    try:
        rows = session.execute(text(
            f"SELECT name, coalesce(segment, 'skincare') "
            f"FROM {DB_SCHEMA}.monitored_brands WHERE is_active = TRUE")).fetchall()
    except Exception as e:
        logger.warning("브랜드 사업구분 조회 실패(스킨케어로 간주): %s", e)
        return {}
    return {r[0]: (r[1] or "skincare") for r in rows}


# ══════════════════════════════════════════════════════════════════════════
# 분야 판세 (경쟁사 탭) — "지금 어디가 붐비나"
# ══════════════════════════════════════════════════════════════════════════
# 목업(scratchpad gen7.py)에서 옮겨온 집계다. 목업은 mfds_cache.json을 읽었지만
# 여기서는 rival_intel.mfds_items를 본다. 분류 규칙·색상 묶기는 목업과 같다.

# 순서가 규칙이다 — 메이크업이 먼저. '듀세럼리퀴드블러쉬'는 세럼이 아니라 블러쉬다.
_FL_CATS = [
    ("메이크업", ("블러쉬", "블러셔", "쿠션", "파운데이션", "팩트", "컨실러", "컴팩트",
                "립", "틴트", "글로스", "마스카라", "섀도", "아이라이너", "브로우",
                "하이라이터", "셰이딩", "치크")),
    ("패치", ("패치",)),
    ("마스크팩", ("마스크", "시트팩")),
    ("세럼·앰플", ("세럼", "앰플", "에센스")),
    ("크림·로션", ("크림", "로션")),
    ("토너·패드", ("토너", "패드", "스킨")),
    ("클렌징", ("클렌징", "클렌저", "폼")),
    ("헤어·바디", ("샴푸", "트리트먼트", "헤어", "바디", "핸드")),
]

# 7개로 쪼개면 2곳짜리 칸이 셋이라 잘게 부서진다. 소비자가 같은 자리에서
# 고르는 것끼리 묶는다 — 마스크팩·패치는 붙이는 것, 토너·크림·클렌징은 바르는 기초.
_FL_GROUP = {
    "자외선차단": "자외선차단",
    "세럼·앰플": "세럼·앰플",
    "마스크팩": "마스크·패치", "패치": "마스크·패치",
    "크림·로션": "토너·크림", "토너·패드": "토너·크림", "클렌징": "토너·크림",
    "메이크업": "메이크업",
    "헤어·바디": "기타", "기타": "기타",
}


def _fl_cat(name: str, spf: str) -> str:
    """제품 하나의 분야. **SPF 값이 있으면 이름과 무관하게 자외선차단이다.**

    추측이 아니라 신고된 규격이다. 닥터자르트 '프리미엄뷰티밤'과 닥터지
    '브라이트닝업선'은 이름만 보면 밤·기타지만 SPF50+로 신고돼 있다.
    이름 키워드보다 신고 규격이 먼저다.
    """
    if (spf or "").strip():
        return "자외선차단"
    n = (name or "").replace(" ", "")
    for cat, kws in _FL_CATS:
        if any(k in n for k in kws):
            return cat
    return "기타"


def _fl_norm(s: str) -> str:
    """글자와 숫자만 남긴다. 식약처는 공백 없는 음차, 기사는 공백·따옴표가 섞인다.
    '아비브, 레드 이펙트 세럼 출시' → '아비브레드이펙트세럼출시'
    """
    return re.sub(r"[^0-9A-Za-z가-힣]", "", s or "").lower()


def _fl_core(brand: str, pkey: str, konames: dict) -> str:
    """제품명에서 브랜드 이름 부분을 뗀 '제품 고유 부분'.

    식약처 제품명은 브랜드로 시작한다('닥터지레드블레미쉬히알시카선세럼').
    브랜드째로 기사에 대보면 브랜드 이름만 스쳐도 맞은 걸로 쳐버린다.
    '레드블레미쉬히알시카선세럼'만 남겨야 '그 제품' 얘기인지 알 수 있다.
    """
    s = _fl_norm(pkey)
    for k in konames.get(brand) or []:
        nk = _fl_norm(k)
        if nk and s.startswith(nk):
            return s[len(nk):]
    return s


_FL_CORE_MIN = 4             # 고유 부분이 이보다 짧으면 판정하지 않는다


def get_field_landscape(session: Session, days: int = 60) -> dict:
    """경쟁사가 어느 분야에 몰려 있고 어디까지 와 있는가.

    **브랜드 단계**는 코드가 판정한다(문장이 아니라 규칙):
      판매 중  리테일 랭킹 최신 캡처에 잡힘
      발표함   최근 days일 신제품 기사가 있음
      발표 전  식약처 신고만 있고 기사도 랭킹도 없음

    **제품 단계**는 따로 본다 — 브랜드 단계로는 안 보이는 게 있기 때문이다.
    브랜드가 A제품 보도자료를 내면 아직 아무도 모르는 B제품까지 '발표함'이 된다.
    실측(2026-12-16)이 그대로 보여준다:
      닥터지   신고=레드블레미쉬히알시카선세럼   기사=블랙스네일글로우퍼밍크림 21건
      AHC     신고=유브이캡처에어리선스틱      기사=풀리프트아이크림 9건
      센텔리안24 신고=360도샷PDRN리프팅겔마스크  기사=마데카크림 7건
    기사는 이미 나온 걸 계속 홍보하고, 신고는 아직 안 알려진 걸 적는다.
    그래서 제품마다 `told`(그 제품을 이름으로 말한 기사가 있나)를 따로 단다.

    🔴 'told=False'는 흔하다(실측 103개 중 100개). 드문 신호가 아니라
    **기본값**이다. 화면에서 '발표 전'이라는 말을 쓰면 브랜드 단계와 겹쳐
    뜻이 두 개가 되므로, 제품 쪽은 '아직 안 알려진 제품'으로 부른다.

    반환 {asof, n_brands, days, rows[], intl{}}. rows 하나가 브랜드 하나다.

    🔴 mfds_items가 비면 이 섹션은 의미가 없으므로 빈 dict를 돌려준다.
    '0곳이 붐빈다'고 그리는 것보다 안 그리는 게 낫다.
    """
    try:
        from config.brands import BRAND_KO_NAMES
    except Exception:
        BRAND_KO_NAMES = {}

    def ko(b):
        v = BRAND_KO_NAMES.get(b)
        if isinstance(v, list) and v:
            return v[0]
        return v or b

    try:
        items = session.execute(text(f"""
            SELECT brand, item_name, product_key, report_date,
                   COALESCE(spf, ''), COALESCE(pa, '')
            FROM {DB_SCHEMA}.mfds_items
            WHERE report_date IS NOT NULL
              AND report_date >= CURRENT_DATE - make_interval(days => :d)
            ORDER BY report_date DESC
        """), {"d": days}).fetchall()
    except Exception as e:
        logger.warning("분야 판세: 식약처 품목 조회 실패 — %s", e)
        return {}
    if not items:
        logger.info("분야 판세: 최근 %d일 식약처 신고 0건 — 섹션 생략", days)
        return {}

    # ── 단계 판정 재료 ────────────────────────────────────────────────────
    try:
        sold = {r[0] for r in session.execute(text(f"""
            SELECT DISTINCT brand FROM {DB_SCHEMA}.retail_rankings
            WHERE capture_date = (SELECT MAX(capture_date)
                                  FROM {DB_SCHEMA}.retail_rankings)
        """)).fetchall()}
    except Exception as e:
        logger.warning("분야 판세: 리테일 랭킹 조회 실패 — %s", e)
        sold = set()

    # 기사는 두 가지로 쓴다 — 브랜드 단계(있나 없나)와 제품 단계(이 제품을 말했나).
    # 제품 쪽은 product_name·title·details를 한 덩어리로 붙여 이름을 찾는다.
    news = defaultdict(list)
    said = defaultdict(list)          # brand → [(붙인글, 날짜, 제목)]
    try:
        for b, d, t, pn, dt_ in session.execute(text(f"""
            SELECT brand, published_date::date, title,
                   COALESCE(product_name, ''), COALESCE(details, '')
            FROM {DB_SCHEMA}.news_articles
            WHERE activity_type = '신제품_런칭'
              AND (brand_focus IN ('primary', 'secondary') OR brand_focus IS NULL)
              AND published_date >= CURRENT_DATE - make_interval(days => :d)
            ORDER BY published_date DESC
        """), {"d": days}).fetchall():
            if len(news[b]) < 2:
                news[b].append({"date": d.isoformat(), "title": t or ""})
            said[b].append((_fl_norm("%s %s %s" % (pn, t, dt_)),
                            d.isoformat(), t or ""))
    except Exception as e:
        logger.warning("분야 판세: 신제품 기사 조회 실패 — %s", e)

    konames = {}
    for b in {r[0] for r in items}:
        v = BRAND_KO_NAMES.get(b)
        v = v if isinstance(v, list) else ([v] if v else [])
        konames[b] = sorted([k for k in ([b] + list(v)) if k], key=len, reverse=True)

    marks = defaultdict(list)
    try:
        for b, cc, mk, d in session.execute(text(f"""
            SELECT brand, country, mark_name, COALESCE(app_date, reg_date) AS d
            FROM {DB_SCHEMA}.trademark_filings
            WHERE is_own AND is_cosmetic AND country <> 'KR'
              AND COALESCE(app_date, reg_date) IS NOT NULL
            ORDER BY d DESC
        """)).fetchall():
            if len(marks[b]) < 4:
                marks[b].append({"country": cc, "mark": mk or "",
                                 "date": d.isoformat()})
    except Exception as e:
        logger.warning("분야 판세: 해외 상표 조회 실패 — %s", e)

    # ── 브랜드별로 묶고 색상 변형을 제품 하나로 ───────────────────────────
    # 식약처는 색조 하나하나를 따로 신고한다. 티르티르 쿠션 한 제품이 37건으로
    # 잡히므로 그대로 세면 색상 많은 브랜드가 항상 1등이 된다.
    # 🔴 묶음 키는 **제품키 하나**다. 전에는 (분야, 제품키)였는데, 같은 제품의
    # 변형 중 일부만 SPF가 적혀 있으면 분야가 갈려 한 제품이 둘로 셌다
    # (실측: '아누아글로우밤'이 두 줄). 제품은 우리 분류와 상관없이 한 제품이다.
    # 분야는 묶은 뒤에 정한다 — 변형 중 하나라도 SPF가 있으면 자외선차단이다.
    per = defaultdict(dict)
    for b, nm, pk, rd, spf, pa in items:
        key = pk or nm
        cur = per[b].get(key)
        if cur:
            cur["shades"] += 1
            cur["date"] = min(cur["date"], rd.isoformat())
            cur["spf"] = cur["spf"] or spf          # 규격은 적힌 쪽이 이긴다
            cur["pa"] = cur["pa"] or pa
            continue
        per[b][key] = {"name": key, "raw": nm, "date": rd.isoformat(),
                       "spf": spf, "pa": pa, "shades": 1}
    for seen in per.values():
        for p in seen.values():
            # 분류는 깎기 전 원본 이름으로 한다 — 제품키는 꼬리를 떼면서
            # 분류 키워드까지 떼어낼 수 있다.
            p["cat"] = _fl_cat(p["raw"], p["spf"])

    today = datetime.utcnow().date()
    rows = []
    for b, seen in per.items():
        prods = sorted(seen.values(), key=lambda p: p["date"], reverse=True)
        # ── 제품마다 '이 제품을 이름으로 말한 기사가 있나' ──────────────
        for p in prods:
            c = _fl_core(b, p["name"], konames)
            if len(c) < _FL_CORE_MIN:
                # 고유 부분이 너무 짧으면 아무 기사에나 걸린다. 모른다고 적는다.
                p["told"] = None
                continue
            p["told"] = False
            for blob, d, t in said.get(b) or []:
                if c in blob:
                    p["told"] = True
                    p["told_on"], p["told_t"] = d, t
                    break
        stage = ("판매 중" if b in sold else
                 "발표함" if news.get(b) else "발표 전")
        dates = [p["date"] for p in prods]
        dates += [n["date"] for n in news.get(b, [])]
        dates += [m["date"] for m in marks.get(b, [])]
        last = max(dates)
        cs = Counter(_FL_GROUP.get(p["cat"], "기타") for p in prods)
        cs.pop("기타", None)
        rows.append({
            "ko": ko(b), "en": b, "stage": stage, "last": last,
            "days": (today - datetime.fromisoformat(last).date()).days,
            "mfds_n": sum(p["shades"] for p in prods),
            "n_prod": len(prods),
            "n_untold": sum(1 for p in prods if p.get("told") is False),
            "n_news": len(said.get(b) or []),      # 화면이 '기사 N건인데도' 라고 쓸 때 쓴다
            "g": cs.most_common(1)[0][0] if cs else "기타",
            "prods": prods, "marks": marks.get(b, []), "news": news.get(b, []),
        })
    rows.sort(key=lambda r: r["last"], reverse=True)

    return {"asof": today.isoformat(), "n_brands": len(rows), "days": days,
            "rows": rows,
            "intl": _fl_intl(session, {r["en"]: r["ko"] for r in rows})}


def _fl_intl(session: Session, en2ko: dict) -> dict:
    """해외 상표 커버리지 — 나라마다 '얼마나 보고 있는지'가 다르다.

    🔴 0건과 '안 봤다'는 다르다. KIPRIS 해외상표 API는 미국·일본만 준다.
    유럽·중국·동남아는 **수집 경로가 아예 없어서** 0건이 아니라 미수집이다.
    예전 화면이 '일본·중국·유럽·동남아 모두 0건'이라고 적었던 적이 있는데
    그건 거짓말이었다. 건수와 같이 '봤는지'를 적어야 한다.
    """
    out = {"us": {}, "jp": {}, "raw": {}, "blank": {}, "fetched": ""}
    try:
        for b, cc, mk, d, est in session.execute(text(f"""
            SELECT brand, country, mark_name, COALESCE(app_date, reg_date) AS d,
                   COALESCE(mark_match, FALSE)
            FROM {DB_SCHEMA}.trademark_filings
            WHERE is_own AND is_cosmetic AND country <> 'KR'
              AND COALESCE(app_date, reg_date) IS NOT NULL
        """)).fetchall():
            k = (cc or "").lower()
            if k not in ("us", "jp") or b not in en2ko:
                continue
            out[k].setdefault(en2ko[b], []).append(
                [mk or "", d.isoformat(), bool(est)])
        out["raw"] = {cc: n for cc, n in session.execute(text(f"""
            SELECT country, COUNT(*) FROM {DB_SCHEMA}.trademark_filings
            WHERE country <> 'KR' GROUP BY 1""")).fetchall()}
        out["blank"] = {cc: n for cc, n in session.execute(text(f"""
            SELECT country, COUNT(*) FROM {DB_SCHEMA}.trademark_filings
            WHERE country <> 'KR' AND COALESCE(applicant, '') = ''
            GROUP BY 1""")).fetchall()}
        f = session.execute(text(
            f"SELECT MAX(fetched_at)::date "
            f"FROM {DB_SCHEMA}.trademark_filings")).scalar()
        out["fetched"] = str(f or "")
    except Exception as e:
        logger.warning("분야 판세: 해외 상표 커버리지 조회 실패 — %s", e)
    return out
