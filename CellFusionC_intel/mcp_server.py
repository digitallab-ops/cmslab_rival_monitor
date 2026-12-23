"""
MCP 서버 — 경쟁 인텔리전스 데이터를 LLM 툴로 노출.

Slack 봇(gpt-4o 함수호출)이 이 툴들을 호출해 셀퓨전씨 관점으로 답변한다.
기존 analytics/queries·summarizer를 그대로 감싼 얇은 계층 (조회 전용).

FastAPI(server.py)에 streamable-http로 마운트되며(/mcp), stateless 모드.
로컬 단독 실행: `python mcp_server.py` (기본 8100포트).
"""

import os
import json
import logging

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from sqlalchemy import text

from storage.models import get_session
from config.settings import DB_SCHEMA
from config.brands import (TIER1_BRANDS, TIER2_BRANDS, BRAND_KO_NAMES, COUNTRIES,
                           canonical_brand)
from analytics.queries import (
    get_brand_insights_raw,
    get_category_battle,
    get_expansion_playbook,
    compute_brand_momentum,
    get_demand_triangulation,
    get_market_export_growth,
    get_market_growth_story,
    get_competitor_financials,
    get_trademark_signals,
    get_google_spikes,
)
from analytics.summarizer import generate_brand_strategy_summary

logger = logging.getLogger(__name__)

rival_mcp = FastMCP(
    "cellfusionc-rival-intel",
    stateless_http=True,
    json_response=True,
    streamable_http_path="/",
    # Render 프록시 뒤에서 Host 헤더가 도메인이라 기본 DNS 리바인딩 보호가 421 거부함.
    # 프록시 신뢰 + 자체 Bearer(MCP_API_KEY) 보호로 대체 → 보호 비활성.
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    instructions=(
        "씨엠에스랩(더마 선케어 브랜드 '셀퓨전씨')의 K-뷰티 경쟁사 인텔리전스 데이터.\n"
        "경쟁 브랜드의 해외 활동(신시장 진출·유통 채널·신제품·인플루언서·투자 등)을 "
        "수집·분류·번역한 결과를 조회한다. 답변은 항상 우리(셀퓨전씨) 관점의 시사점으로 연결할 것."
    ),
)

# 한국어 국가명 → ISO 코드 (get_market_intel 입력 유연화)
_KO_TO_CC = {v["name"]: k for k, v in COUNTRIES.items()}
_CC_TO_KO = {k: v["name"] for k, v in COUNTRIES.items()}


def _resolve_country(country: str) -> str:
    """ISO 코드 또는 한국어 국가명 → ISO 코드."""
    c = (country or "").strip()
    if c.upper() in COUNTRIES:
        return c.upper()
    return _KO_TO_CC.get(c, c.upper())


def _resolve_brand(raw: dict, brand: str) -> str | None:
    """대소문자/부분일치로 브랜드 키 해석."""
    b = (brand or "").strip().lower()
    if not b:
        return None
    exact = next((k for k in raw if k.lower() == b), None)
    if exact:
        return exact
    # 한국어명 매칭
    for eng, kos in BRAND_KO_NAMES.items():
        if any(b == ko.lower() or b in ko.lower() for ko in kos) and eng in raw:
            return eng
    return next((k for k in raw if b in k.lower()), None)


def _krw(v) -> str:
    """원 단위 숫자 → '1조 3,609억원'. 모델에게 환산을 시키면 자릿수를 틀린다 —
    1,360,888,888,861원을 '1,360억원'으로 말한 적이 있다(10배 오차). 코드가 만든다."""
    try:
        n = int(round(float(v or 0)))
    except Exception:
        return ""
    sign = "-" if n < 0 else ""
    n = abs(n)
    jo, rest = divmod(n, 10 ** 12)
    eok = rest // 10 ** 8
    if jo and eok:
        return f"{sign}{jo}조 {eok:,}억원"
    if jo:
        return f"{sign}{jo}조원"
    if eok:
        return f"{sign}{eok:,}억원"
    return f"{sign}{n:,}원"


@rival_mcp.tool()
def check_answerable(question: str) -> dict:
    """이 질문을 우리 데이터로 답할 수 있는지 먼저 확인한다. 답하기 전에 부를 것.

    coverage='none'이면 답을 만들지 말고 사용자에게 "그건 모으지 않는다"고 말하라.
    'partial'이면 missing에 적힌 항목은 없다고 밝히고 나머지만 답하라.
    'full'이면 그냥 진행하면 된다.
    """
    from analytics.answerable import check_answerable as _chk
    return _chk(question)


@rival_mcp.tool()
def describe_coverage() -> dict:
    """우리가 어떤 데이터를 얼마나 갖고 있는지 — 보유 명세(건수·기간·국가는 DB 실측)."""
    from analytics.answerable import manifest_text, NOT_COLLECTED
    return {"manifest": manifest_text(), "not_collected": NOT_COLLECTED}


@rival_mcp.tool()
def list_brands() -> dict:
    """추적 중인 경쟁 브랜드 목록. Tier1=매일 수집, Tier2=주간. 다른 툴의 brand 인자로 영문명을 쓴다."""
    return {
        "tier1_daily": TIER1_BRANDS,
        "tier2_weekly": TIER2_BRANDS,
        "korean_names": BRAND_KO_NAMES,
        "covered_countries": _CC_TO_KO,
    }


@rival_mcp.tool()
def get_brand_intel(brand: str, days: int = 30) -> dict:
    """특정 경쟁 브랜드의 최근 활동 + 전략 요약(셀퓨전씨 관점).

    brand: 영문 브랜드명(예: 'Anua', 'Beauty of Joseon') 또는 한국어명('아누아').
    days: 조회 기간(일). 기본 30.
    """
    s = get_session()
    try:
        raw = get_brand_insights_raw(s, days=days)
        key = _resolve_brand(raw, brand)
        if not key:
            return {"brand": brand, "found": False,
                    "note": f"최근 {days}일 활동이 없거나 이름 불일치. list_brands로 정확한 영문명 확인."}
        d = raw[key]
        summary = generate_brand_strategy_summary(key, d.get("articles", []))
        return {
            "brand": key, "found": True, "days": days,
            "top_activity": d["top_act"], "high_ratio_pct": d["high_pct"],
            "top_markets": [{"country": c, "count": n} for c, n in d["top_countries"]],
            "recent_articles": [
                {"importance": a["imp"], "activity": a["act"], "title": a["title_ko"],
                 "country": a["country"], "date": a["date"], "url": a["url"]}
                for a in d.get("articles", [])
            ],
            "strategy_summary": summary,
        }
    finally:
        s.close()


@rival_mcp.tool()
def get_market_intel(country: str, days: int = 30) -> dict:
    """특정 국가(시장)에서 경쟁사들이 무엇을 하고 있는지 요약.

    country: ISO 코드(US, VN, BR, JP...) 또는 한국어 국가명('베트남', '브라질').
    days: 조회 기간(일). 기본 30.
    """
    cc = _resolve_country(country)
    s = get_session()
    try:
        rows = s.execute(text(f"""
            SELECT brand, activity_type, importance,
                   COALESCE(NULLIF(title_ko,''), title) AS ttl,
                   COALESCE(channel,''), source_url,
                   published_date::date::text, COALESCE(strategic_score,0)
            FROM {DB_SCHEMA}.news_articles
            WHERE (is_duplicate IS NOT TRUE)
              AND country = :cc
              AND importance IN ('high','medium')
              AND (brand_focus NOT IN ('incidental','unrelated') OR brand_focus IS NULL)
              AND published_date >= NOW() - (:days || ' days')::interval
            ORDER BY COALESCE(strategic_score,0) DESC, published_date DESC
            LIMIT 25
        """), {"cc": cc, "days": days}).fetchall()
        by_brand: dict = {}
        moves = []
        for r in rows:
            by_brand[r[0]] = by_brand.get(r[0], 0) + 1
            moves.append({"brand": r[0], "activity": r[1], "importance": r[2],
                          "title": r[3], "channel": r[4], "url": r[5],
                          "date": r[6], "score": r[7]})
        return {
            "country": cc, "country_ko": _CC_TO_KO.get(cc, cc), "days": days,
            "total_moves": len(moves),
            "active_brands": sorted(by_brand.items(), key=lambda x: -x[1]),
            "top_moves": moves[:12],
        }
    finally:
        s.close()


@rival_mcp.tool()
def search_news(query: str, brand: str = "", country: str = "",
                days: int = 60, limit: int = 15) -> dict:
    """경쟁사 뉴스 자유 검색. 키워드가 제목/한국어제목/본문에 포함된 기사 반환.

    query: 검색어(한국어/영어). brand·country(선택)로 필터. days 기본 60.
    """
    s = get_session()
    try:
        clauses = ["(is_duplicate IS NOT TRUE)",
                   "published_date >= NOW() - (:days || ' days')::interval"]
        params: dict = {"days": days, "limit": max(1, min(limit, 30))}
        if query.strip():
            clauses.append("(title ILIKE :q OR title_ko ILIKE :q OR details ILIKE :q)")
            params["q"] = f"%{query.strip()}%"
        if brand.strip():
            clauses.append("brand ILIKE :b")
            params["b"] = f"%{brand.strip()}%"
        if country.strip():
            clauses.append("country = :cc")
            params["cc"] = _resolve_country(country)
        rows = s.execute(text(f"""
            SELECT brand, country, activity_type, importance,
                   COALESCE(NULLIF(title_ko,''), title), source_url,
                   published_date::date::text, COALESCE(details,'')
            FROM {DB_SCHEMA}.news_articles
            WHERE {' AND '.join(clauses)}
            ORDER BY published_date DESC
            LIMIT :limit
        """), params).fetchall()
        return {
            "query": query, "count": len(rows),
            "results": [
                {"brand": r[0], "country": r[1], "activity": r[2], "importance": r[3],
                 "title": r[4], "url": r[5], "date": r[6], "details": (r[7] or "")[:200]}
                for r in rows
            ],
        }
    finally:
        s.close()


@rival_mcp.tool()
def get_category_battle_view(days: int = 30) -> dict:
    """우리(셀퓨전씨) 카테고리별로 경쟁사 활동이 얼마나 몰리는지(선케어·크림·앰플 등)."""
    s = get_session()
    try:
        battle = get_category_battle(s, days=days)
        return {"days": days, "categories": [
            {"category": c["category"], "total": c["total"], "high": c["high"],
             "top_moves": [{"brand": m["brand"], "country": m["country"],
                            "activity": m["activity_type"], "title": m["title"]}
                           for m in c["moves"][:3]]}
            for c in battle if c["total"]
        ]}
    finally:
        s.close()


@rival_mcp.tool()
def get_expansion_playbook_view(country: str = "", days: int = 90) -> dict:
    """경쟁사가 각 해외 시장에 어떤 채널로 진입했는지(우리 진출 참고서).

    country(선택): 특정 시장만. 비우면 활동 많은 시장 순으로 전체.
    """
    s = get_session()
    try:
        pb = get_expansion_playbook(s, days=days)
        if country.strip():
            cc = _resolve_country(country)
            pb = [m for m in pb if m["country"] == cc]
        return {"days": days, "markets": [
            {"country": m["country"], "country_ko": _CC_TO_KO.get(m["country"], m["country"]),
             "moves": m["moves"], "high": m["high"], "competitor_count": m["brand_count"],
             "entry_channels": m["channels"],
             "key_moves": [{"brand": it["brand"], "activity": it["activity_type"],
                            "channel": it["channel"], "title": it["title"], "url": it["url"]}
                           for it in m["items"][:4]]}
            for m in pb[:10]
        ]}
    finally:
        s.close()


@rival_mcp.tool()
def get_briefings(kind: str = "weekly", limit: int = 1) -> dict:
    """저장된 브리핑(주간/일간) 전문 반환. '지난주 리포트'·'주간 브리핑 요약' 등에 사용.

    kind: 'weekly'(주간, 기본) 또는 'daily'(일간). 한국어 '주간'/'일간'도 허용.
    limit: 최근 N건(기본 1=최신). 기간별로 여러 개 보려면 늘림.
    """
    k = (kind or "weekly").strip().lower()
    if k in ("주간", "week", "weekly"):
        k = "weekly"
    elif k in ("일간", "day", "daily"):
        k = "daily"
    s = get_session()
    try:
        rows = s.execute(text(f"""
            SELECT generated_at::date::text, period_from::date::text, period_to::date::text,
                   content, total, high, brands, countries, model
            FROM {DB_SCHEMA}.briefings
            WHERE kind = :k
            ORDER BY generated_at DESC
            LIMIT :lim
        """), {"k": k, "lim": max(1, min(limit, 8))}).fetchall()
    except Exception:
        return {"kind": k, "count": 0,
                "note": "저장된 브리핑이 아직 없습니다(다음 브리핑 생성 시부터 축적)."}
    finally:
        s.close()
    return {
        "kind": k, "count": len(rows),
        "briefings": [
            {"generated": r[0], "period": f"{r[1]} ~ {r[2]}",
             "stats": {"total": r[4], "high": r[5], "brands": r[6], "countries": r[7]},
             "model": r[8], "content": r[3]}
            for r in rows
        ],
    }


@rival_mcp.tool()
def get_brand_momentum_view() -> dict:
    """최근 4주 vs 직전 4주 활동량 기준 급상승/식는 경쟁 브랜드(속도 신호)."""
    s = get_session()
    try:
        mo = compute_brand_momentum(s)
        def _fmt(m):
            return {"brand": m["brand"], "momentum_x": m["momentum"], "signal": m["signal"],
                    "recent_4w": m["recent_4w"], "prev_4w": m["prev_4w"],
                    "recent_high": m["recent_high"], "tier": m["tier"]}
        return {
            "rising":  [_fmt(m) for m in mo if m["signal"] == "rising"][:8],
            "cooling": [_fmt(m) for m in mo if m["signal"] == "cooling"][:6],
            "all_ranked": [_fmt(m) for m in mo][:15],
        }
    finally:
        s.close()


@rival_mcp.tool()
def get_demand_signal(brand: str = "") -> dict:
    """
    수요 신호(네이버 검색 트렌드) vs 공급 신호(뉴스 보도량) 삼각검증.

    "실제로 검색·수요가 느는가, 아니면 보도만 뜨는가?"를 판별한다.
    verdict: real(뉴스↑+검색↑=진짜 무브) / pr(뉴스↑+검색↓=PR노이즈 의심) /
             latent(검색↑+보도 정체=숨은 수요, 선제 주목) / stable(안정).
    brand 지정 시 해당 브랜드만, 없으면 판별된 것(real/pr/latent) 위주로 반환.
    """
    s = get_session()
    try:
        tri = get_demand_triangulation(s)
        if not any(t["search_momentum"] is not None for t in tri):
            return {"available": False,
                    "note": "검색 트렌드 데이터 없음(아직 수집 전이거나 네이버 API 미설정)."}
        _LABEL = {"real": "실질(뉴스↑·검색↑)", "pr": "PR우세(뉴스↑·검색↓)",
                  "latent": "숨은수요(검색↑·보도정체)", "stable": "안정"}
        def _fmt(t):
            return {"brand": t["brand"], "verdict": t["verdict"],
                    "verdict_ko": _LABEL.get(t["verdict"], t["verdict"]),
                    "news_momentum_x": t["news_momentum"], "news_signal": t["news_signal"],
                    "search_momentum_x": t["search_momentum"], "search_signal": t["search_signal"],
                    "search_index_recent": t["search_recent"], "tier": t["tier"]}
        if brand:
            by_brand = {t["brand"]: t for t in tri}
            resolved = _resolve_brand(by_brand, brand)
            return {"available": True, "brand": resolved or brand,
                    "result": _fmt(by_brand[resolved]) if resolved else None}
        flagged = [t for t in tri if t["verdict"] in ("real", "pr", "latent")]
        return {"available": True,
                "flagged": [_fmt(t) for t in flagged],
                "all_ranked": [_fmt(t) for t in tri][:15]}
    finally:
        s.close()


@rival_mcp.tool()
def get_export_growth(scope: str = "skincare", top: int = 10) -> dict:
    """
    관세청 화장품 수출 성장(성과 신호) — 국가별 최근 3개월 수출액 vs 전년 동기 YoY.

    "어느 시장이 실제로 크고 있나"를 하드데이터(USD)로 확인. 진출 뉴스 검증·시장 우선순위용.
    scope: 'skincare'(HS 330499 기초·기타 = 셀퓨전씨 카테고리, 기본) / 'all'(HS 3304 화장품 전체).
    수출액 규모순 상위 top개 + 성장률순 상위를 함께 반환.
    """
    hs = "3304%" if scope == "all" else "330499"
    s = get_session()
    try:
        rows = get_market_export_growth(s, hs_like=hs, trailing=3)
        if not rows:
            return {"available": False,
                    "note": "수출통계 데이터 없음(아직 수집 전이거나 DATA_GO_KR_KEY 미설정)."}

        def _fmt(r):
            return {"country": r["country_name"], "country_code": r["country_code"],
                    "exp_usd_3m_musd": round(r["exp_usd_3m"] / 1e6, 1),
                    "prev_usd_3m_musd": round(r["prev_usd_3m"] / 1e6, 1),
                    "yoy_pct": r["yoy_pct"]}

        by_size = [_fmt(r) for r in rows][:top]
        growers = sorted([r for r in rows if r["yoy_pct"] is not None],
                         key=lambda r: r["yoy_pct"], reverse=True)
        by_growth = [_fmt(r) for r in growers][:top]
        return {"available": True, "scope": scope, "unit": "USD 백만(최근 3개월 합)",
                "top_by_size": by_size, "top_by_growth": by_growth}
    finally:
        s.close()


@rival_mcp.tool()
def get_growth_story(top: int = 6) -> dict:
    """
    시장 성장 스토리 — 어느 시장이 왜 크는가. 수출 성장(성과)과 그 시장 경쟁사 활동(뉴스)을 엮음.

    "요즘 뜨는 시장 왜 커?" / "폴란드 왜 성장해?" 류 질문에 답용. 각 시장에 대해
    실수출 YoY + 그 시장에서 경쟁사가 한 진출·입점·신제품·마케팅 활동을 함께 반환한다.
    (인과 아님 — 동반 맥락. 수출은 국가단위 전체 화장품, 활동은 개별 경쟁사.)
    """
    s = get_session()
    try:
        story = get_market_growth_story(s, top_n=top)
        if not story.get("markets"):
            return {"available": False,
                    "note": "수출·활동 연계 데이터 없음(관세청 수집 전이거나 DATA_GO_KR_KEY 미설정)."}
        o = story["overall"]
        return {
            "available": True,
            "overall": {"yoy_pct": o["yoy_pct"], "cur_musd": o["cur_musd"],
                        "growers": o["growers"], "decliners": o["decliners"]},
            "markets": [{
                "country": m["country_name"], "yoy_pct": m["yoy_pct"],
                "exp_musd": m["exp_musd"], "delta_musd": m["delta_musd"],
                "competitor_moves": [
                    {"brand": mv["brand"], "activity": mv["activity_type"],
                     "title": mv["title"], "date": mv["date"]}
                    for mv in m["moves"]
                ],
            } for m in story["markets"]],
        }
    finally:
        s.close()


@rival_mcp.tool()
def get_financials() -> dict:
    """
    경쟁사 실적(DART 전자공시) — 브랜드 운영사의 최신 매출·영업이익·영업이익률 + 매출 YoY.

    "경쟁사 실제 매출 얼마야?", "누가 제일 크고 빨리 커?" 류 질문용. 뉴스 활동량(공급)과
    대조해 '보도 많음 vs 실제 큼'을 구분. 단, is_brand_level=false면 수치는 회사 전체다
    (예: 구달=클리오, 센텔리안24=동국제약, 에스트라=아모레퍼시픽).
    한계: 표준 재무 API는 상장사 위주 — 비상장 외감(아누아/조선미녀/토리든 등)은 미제공.
    """
    s = get_session()
    try:
        fins = get_competitor_financials(s)
        if not fins:
            return {"available": False,
                    "note": "재무 데이터 없음(수집 전이거나 OPENDART_KEY 미설정)."}
        return {"available": True,
                "unit": "revenue·op_income은 원 단위 원본. "
                        "**사람에게 말할 때는 revenue_text·op_income_text를 그대로 쓸 것** "
                        "— 직접 억/조로 환산하지 마라.",
                "companies": [{
                    "brand": f["brand"], "corp": f["corp_name"],
                    "listed": bool(f["stock_code"]),
                    "is_brand_level": f["is_brand_level"],
                    "year": f["year"],
                    # 연간인지 분기누적인지 반드시 같이 준다. 안 주면 모델이
                    # 상반기 수치를 연매출처럼 말한다.
                    "period": f.get("period", ""),
                    "revenue": f["revenue"], "revenue_text": _krw(f["revenue"]),
                    "op_income": f["op_income"], "op_income_text": _krw(f["op_income"]),
                    "opm_pct": f["opm"],
                    "revenue_yoy_pct": f["rev_yoy_pct"],
                    "prev_revenue_text": _krw(f.get("prev_revenue")),
                    "yoy_basis": "전년 같은 보고서 대비(연간↔연간, 반기↔반기)",
                } for f in fins]}
    finally:
        s.close()


@rival_mcp.tool()
def get_trademark_signals_view(months: int = 18) -> dict:
    """
    해외 상표 출원 = 진출 선행신호(KIPRIS, 미국·일본). 뉴스보다 먼저 잡히는 신호.

    "요즘 어느 브랜드가 미국 진출 준비해?", "아누아 신제품 뭐 나와?" 류 질문용.
    자기출원(운영사 명의)·화장품류만 필터해 스쿼터·오탐 제외. 상표명으로 신제품 라인도 엿봄.
    한계: 미국·일본만(EU·중국 없음), 등록공보 기반이라 약간의 시차 가능.
    """
    s = get_session()
    try:
        sig = get_trademark_signals(s, months=months)
        if not sig["feed"] and not sig["brands"]:
            return {"available": False,
                    "note": "상표 데이터 없음(수집 전이거나 KIPRIS_KEY 미설정)."}
        return {"available": True, "scope": "US·JP · 자기출원·화장품류",
                "recent_filings": sig["feed"],
                "by_brand": sig["brands"]}
    finally:
        s.close()


@rival_mcp.tool()
def get_brand_intent(brand: str = "", months: int = 18) -> dict:
    """
    국내 상표 출원 + **지정상품 명세** = 그 브랜드가 무엇을 만들려는지.

    "아누아 뭐 준비해?", "요즘 디바이스 하려는 브랜드 있어?", "달바 다음 먹거리"
    류 질문용. 지정상품은 **출원인이 직접 '이 상표를 어떤 상품에 쓰겠다'고 적은
    문서**라 추측이 아니다 — 아누아가 10류로 낸 출원의 지정상품이 '고주파
    온열치료기·피부치료용 레이저·셀룰라이트 치료용 장치'다.

    상품류: 3=화장품 · 5=의약/기능성 · 9=전자기기 · 10=의료기기 · 11=가전 ·
            21=미용도구 · 35=판매유통 · 44=미용/의료서비스.
    9·10·11류가 보이면 **디바이스 진입** 신호다.
    brand를 비우면 최근 움직임이 큰 브랜드들을 모아 준다.
    한계: 국내 출원만. 출원인 확인이 끝난 브랜드만 모은다(확인 대기 중이면 비어 있다).
    """
    from analytics.queries import get_intent_signals
    from analytics.trademark_read import goods_evidence, CLASS_LABEL
    s = get_session()
    try:
        if brand:
            canon = canonical_brand(brand) or brand
            g = goods_evidence(s, canon, months=months)
            if not g["n_goods"]:
                return {"available": False, "brand": canon,
                        "note": "이 브랜드의 국내 상표 지정상품이 아직 없음"
                                "(출원인 확인 대기이거나 최근 출원 없음)."}
            return {"available": True, "brand": canon,
                    "filings": g["n_filings"], "goods_count": g["n_goods"],
                    "classes": [f"{c}류 {CLASS_LABEL.get(c, '')}".strip() for c in g["classes"]],
                    "device_signal": bool(set(g["classes"]) & {9, 10, 11}),
                    "marks": g.get("marks", [])[:12],
                    "designated_goods": g["lines"]}
        sig = get_intent_signals(s, months=months)
        if not sig["brands"]:
            return {"available": False, "note": "국내 상표 데이터 없음(수집 전)."}
        return {"available": True, "scope": "국내(KR) 상표 + 지정상품",
                "brands": sig["brands"],
                "device_movers": [b["brand"] for b in sig["brands"] if b["device"]]}
    finally:
        s.close()


@rival_mcp.tool()
def get_search_spikes(scope: str = "all") -> dict:
    """
    글로벌 검색 급등(구글 트렌드) — 최근 7일 vs 직전 28일 검색 관심도 급증 브랜드×시장.

    "요즘 해외에서 갑자기 검색 뜨는 브랜드 있어?" 류 질문용. 네이버(국내)와 달리
    글로벌·미국·일본 시장 수요를 봄. 급등 = 진출·바이럴·수출 증가의 조기 신호.
    scope: 'all' / 'GLOBAL' / 'US' / 'JP'.
    """
    s = get_session()
    try:
        spikes = get_google_spikes(s)
        if scope != "all":
            spikes = [x for x in spikes if x["geo"] == scope]
        if not spikes:
            return {"available": True, "spikes": [],
                    "note": "현재 급등 브랜드 없음(또는 구글 트렌드 미수집)."}
        return {"available": True,
                "spikes": [{"brand": x["brand"], "market": x["geo"],
                            "spike_x": x["spike_ratio"], "recent_index": x["recent"],
                            "baseline_index": x["baseline"]} for x in spikes]}
    finally:
        s.close()


@rival_mcp.tool()
def get_system_status(only_problems: bool = True) -> dict:
    """
    수집 신호등 — 지금 이 순간 수집기 30개가 제대로 돌고 있는지.

    "수집 잘 돌아가?" "요즘 빠진 데이터 있어?" "상태 어때?" 류 질문용.
    대시보드 '점검' 탭과 **같은 판정**을 쓴다(scheduler/health.py 가 단일 출처).

    색: 🟢 제때 돌았고 양도 평소치 · 🟡 양이 평소의 60% 미만(절반만 성공) ·
        🔴 기한 내 안 돌았거나 실패 · ⬜ 판정 대상 아님.
    수집 잡이 멈추면 그날 데이터는 영영 안 돌아오고(지나간 랭킹은 소급 수집 불가),
    가공 잡은 다시 돌리면 복구된다 — 그래서 급이 다르다.

    only_problems: True면 🔴🟡만(기본). False면 30개 전부.
    """
    from scheduler import health
    s = get_session()
    try:
        d = health.summary(s)
    finally:
        s.close()
    rows = d["rows"] if not only_problems else [
        r for r in d["rows"] if r["color"] in ("red", "yellow")]
    c = d["counts"]
    return {
        "available": True,
        "overall": {"red": c["red"], "yellow": c["yellow"],
                    "grey": c["grey"], "green": c["green"], "total": len(d["rows"])},
        "headline": ("문제 없음 — 전부 정상" if not c["red"] and not c["yellow"]
                     else "손봐야 할 것 %d건(🔴%d · 🟡%d)"
                          % (c["red"] + c["yellow"], c["red"], c["yellow"])),
        "items": [{"이름": r["label"], "잡": r["job_id"],
                   "색": {"red": "🔴", "yellow": "🟡",
                          "green": "🟢", "grey": "⬜"}[r["color"]],
                   "종류": "수집" if r["is_collect"] else "가공",
                   "상태": r["headline"], "양": r["volume"] or ""} for r in rows],
        "note": ("수집 잡이 🔴면 그날 데이터는 복구가 안 된다. "
                 "가공 잡은 다시 돌리면 된다."),
    }


# ── 올리브영 국내 채널 (원격 채널 MCP 라이브 프록시) ──────────────────────────
# 대시보드는 oliveyoung_rankings 테이블(스케줄러 적재)을 쓰지만, 챗봇은 리뷰·인사이트
# 등 미적재 데이터까지 최신으로 답해야 해 원격 채널 MCP를 실시간 프록시한다.
_CHANNEL_MCP_URL = os.getenv("CHANNEL_MCP_URL", "https://oliveyoung-review.vercel.app/api/mcp")
_CHANNEL_MCP_API_KEY = os.getenv("CHANNEL_MCP_API_KEY", "")


_CHANNEL_TIMEOUT = 15.0     # 원격(Vercel 콜드스타트) 지연 시 챗봇/요청이 무한 대기하지 않도록


async def _channel_call(tool_name: str, arguments: dict | None = None):
    from mcp.client.streamable_http import streamablehttp_client
    from mcp import ClientSession as _ClientSession
    headers: dict[str, str] = {}
    if _CHANNEL_MCP_API_KEY:
        headers["Authorization"] = f"Bearer {_CHANNEL_MCP_API_KEY}"
    async with streamablehttp_client(_CHANNEL_MCP_URL, headers=headers) as (r, w, _):
        async with _ClientSession(r, w) as sess:
            await sess.initialize()
            return await sess.call_tool(tool_name, arguments or {})


async def _channel(tool_name: str, arguments: dict | None = None):
    """원격 올리브영/채널 인사이트 MCP 툴 호출 (Streamable HTTP, 타임아웃 가드)."""
    import asyncio as _asyncio
    try:
        res = await _asyncio.wait_for(_channel_call(tool_name, arguments), timeout=_CHANNEL_TIMEOUT)
        if not res.content:
            return {"available": True, "note": "결과 없음"}
        txt = res.content[0].text
        try:
            return {"available": True, "data": json.loads(txt)}
        except (ValueError, TypeError):
            return {"available": True, "data": txt}
    except _asyncio.TimeoutError:
        return {"available": False, "note": f"올리브영 채널 MCP 응답 지연({tool_name}) — 잠시 후 다시 시도"}
    except Exception as e:
        logger.warning("채널 MCP 호출 실패(%s): %s", tool_name, e)
        return {"available": False, "note": f"올리브영 채널 데이터를 불러오지 못했습니다({tool_name})."}


@rival_mcp.tool()
async def get_oliveyoung_rankings(category: str = "") -> dict:
    """올리브영 국내 카테고리별 베스트 순위(오늘 최신 Top20). 국내 최대 H&B 채널 실랭킹.

    각 상품에 prev_rank·delta(전일대비)·is_ours(=셀퓨전씨 자사) 포함.
    category: '선케어'·'스킨케어'·'마스크팩'·'클렌징'·'더모 코스메틱'·'바디케어'·'맨즈에딧'·'전체'.
    비우면 전체 카테고리. "올영에서 선크림 몇 위야?", "국내 랭킹" 류 질문용.
    """
    return await _channel("get_market_rankings", {"category": category} if category else {})


@rival_mcp.tool()
async def get_oliveyoung_movers() -> dict:
    """올리브영 최근 7일 순위 변동 큰 상품 Top20(total_change 양수=상승). 국내 '누가 뜨고 지나'."""
    return await _channel("get_top_movers")


@rival_mcp.tool()
async def get_oliveyoung_review_alerts() -> dict:
    """올리브영 최근 7일 부정 리뷰(별점1~2) 급증 상품 + 주요 키워드. 주로 셀퓨전씨 자사 리뷰 경보."""
    return await _channel("get_negative_alerts")


@rival_mcp.tool()
async def get_oliveyoung_review_compare(category: str = "") -> dict:
    """올리브영 리뷰 키워드로 본 경쟁사 vs 셀퓨전씨 강점·약점(긍정/부정 키워드 대조).

    category 지정 시 해당 카테고리만. "경쟁사 대비 우리 약점?", "리뷰에서 뭘 칭찬해?" 류 질문용.
    """
    return await _channel("get_competitor_analysis", {"category": category} if category else {})


@rival_mcp.tool()
async def get_oliveyoung_daily_brief() -> dict:
    """올리브영 오늘 자동 생성 종합 인사이트 브리핑(순위·리뷰·시장 동향 요약). "국내 현황 요약" 류."""
    return await _channel("get_daily_brief")


if __name__ == "__main__":
    # 로컬 단독 실행 (Slack 봇 로컬 테스트용)
    import os
    logging.basicConfig(level=logging.INFO)
    rival_mcp.settings.host = "127.0.0.1"
    rival_mcp.settings.port = int(os.getenv("MCP_PORT", "8100"))
    rival_mcp.run(transport="streamable-http")
