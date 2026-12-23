"""
HTML 대시보드 보고서 생성기

generate_report(output_path, days) → self-contained HTML 파일 절대경로 반환.
외부 CDN 없이 브라우저에서 바로 열 수 있는 단일 파일을 생성한다.
"""

import html as html_lib
import json
import logging
import os
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path

import requests as req

from analytics.queries import (
    get_activity_distribution,
    get_brand_activity_matrix,
    get_brand_country_matrix,
    get_brand_high_ratio,
    get_brand_insights_raw,
    get_brand_radar,
    get_collection_stats,
    get_country_signal_stats,
    get_category_battle,
    get_market_countries,
    get_briefings_list,
    get_digest_cache,
    get_high_articles,
    get_insights_cache,
    get_insights_cache_by_period,
    get_weekly_trend,
    upsert_insight_cache,
    purge_old_insights,
    record_respond_items,
    get_respond_feed,
    purge_respond_feed,
    compute_brand_momentum,
    get_demand_triangulation,
    get_market_export_growth,
    get_export_total_series,
    get_export_stacked_series,
    get_export_period_label,
    get_market_growth_story,
    get_trademark_signals,
    get_field_landscape,
    get_google_spikes,
    get_brand_composite_score,
    get_pending_brand_candidates,
    get_brand_products_map,
    get_opportunity_stories,
    get_brand_signal_summary,
    get_collection_stats_range,
    get_brand_insights_raw_by_range,
    get_ingredient_trends,
    get_negative_signals,
    get_channel_moves,
    get_retail_rank_history,
    get_oliveyoung_movers,
    get_oliveyoung_category_rank,
    get_oliveyoung_review_landscape,
    get_product_ingredient_intel,
    get_self_position,
    get_retail_performance,
    get_brief_records,
    get_sales_velocity,
    get_social_verdict,
    get_launch_hits,
    get_all_company_financials,
    get_dart_yoy,
)
from analytics.summarizer import (
    generate_brand_strategy_summary, generate_market_overview,
    generate_opportunity_actions, generate_trademark_reads,
)
from analytics.brief_strategy import build_brief_strategy
from analytics.history import get_score_trend
from storage.models import get_session
from sqlalchemy import text as _sql_text
from config.settings import DB_SCHEMA
from config.brands import (ALL_BRANDS, BRAND_KO_NAMES, ACTIVITY_GROUPS,
                            ACTIVITY_GROUP_ORDER, ACTIVITY_GROUP_OF, STORE_ONLY_ACTS)

logger = logging.getLogger(__name__)

CHARTJS_URL = "https://cdn.jsdelivr.net/npm/chart.js@4/dist/chart.umd.min.js"
_CACHE_PATH = Path(__file__).parent / "chartjs_cache.min.js"

# 국기는 config/vocab이 ISO 코드에서 직접 만든다 — 27개짜리 표를 여기와
# notifications/slack.py가 따로 들고 있어서 칠레·뉴질랜드·몽골엔 국기가 없었다.
from config.vocab import COUNTRY_FLAGS

ACTIVITY_LABELS = {
    "신시장_진출":    "신시장 진출",
    "유통_채널":      "유통 채널",
    "신제품_런칭":    "신제품 런칭",
    "인플루언서_협업": "인플루언서 협업",
    "투자_BD":        "투자·BD",
    "브랜드_마케팅":  "브랜드 마케팅",
    "실적_공시":      "실적·공시",
    "가격_프로모션":  "가격·프로모션",
    "기타":           "기타",
}

# 활동 유형별 차트 색상
ACTIVITY_COLORS = [
    "var(--blue)", "var(--critical)", "var(--good)", "var(--serious)",
    "var(--violet)", "var(--serious)", "var(--baseline)",
]


# ---------------------------------------------------------------------------
# Chart.js 로컬 캐시
# ---------------------------------------------------------------------------

def _get_chartjs() -> str:
    """Chart.js minified 소스 반환. 캐시 파일 우선, 없으면 다운로드."""
    if _CACHE_PATH.exists():
        try:
            return _CACHE_PATH.read_text(encoding="utf-8")
        except Exception:
            pass
    try:
        resp = req.get(CHARTJS_URL, timeout=15)
        if resp.status_code == 200:
            _CACHE_PATH.write_text(resp.text, encoding="utf-8")
            logger.info("Chart.js 캐시 완료: %s", _CACHE_PATH)
            return resp.text
    except Exception as e:
        logger.warning("Chart.js 다운로드 실패 (CSS 폴백 사용): %s", e)
    return ""


# ---------------------------------------------------------------------------
# 헬퍼
# ---------------------------------------------------------------------------

def _esc(s) -> str:
    return html_lib.escape(str(s)) if s else ""


def _fmt_date(iso_str: str) -> str:
    """ISO 날짜 문자열 → KST YYYY-MM-DD."""
    if not iso_str:
        return "?"
    try:
        dt = datetime.fromisoformat(iso_str[:19]) + timedelta(hours=9)
        return dt.strftime("%Y-%m-%d")
    except Exception:
        return iso_str[:10]


def _fmt_art_for_js(a: dict) -> dict:
    """기사 dict → JS PERIOD_DATA.articles 항목 형식."""
    return {
        "brand":   a["brand"],
        "country": a["country"],
        "date":    _fmt_date(a["published_date"]),
        "act":     ACTIVITY_LABELS.get(a["activity_type"], a["activity_type"]),
        "grp":     ACTIVITY_GROUP_OF.get(a["activity_type"], "기타"),
        "imp":     a.get("importance", "high"),
        "title":   (a.get("title_ko") or a["title"] or (a.get("details") or "")[:120]),
        "details": a.get("details") or "",
        "url":     a.get("source_url") or "",
        "conf":    f"{a['confidence']:.0%}" if a.get("confidence") is not None else "?",
        "source":  a.get("source_name") or "",
        "score":   a.get("score") or 0,
        "channel": a.get("channel") or "",
        "city":    a.get("city") or "",
        "price":   a.get("price_info") or "",
        "evidence": a.get("evidence_level") or "",
    }


def _cell_color(value: int, max_value: int) -> str:
    """히트맵 셀 배경색 — 표면색에서 슬롯1 블루로 가는 단일 색 램프.

    예전엔 라이트 테마용(연한 블루 216,226,240 → 골드)이라 다크 배경에서
    거의 흰 블록으로 떠 눈이 아팠다. 디자인 시스템 규칙대로 순차 데이터는
    한 가지 색의 농도로만 표현한다(카테고리컬 색을 섞지 않는다).
    """
    if max_value == 0 or value == 0:
        return "background:var(--surface-2);color:var(--text-muted);"
    norm = min(value / max_value, 1.0)
    pct = round(12 + norm * 78)          # 12%~90% 농도
    # 농도가 절반을 넘으면 배경이 밝아져 글자를 어둡게 뒤집는다
    text = "var(--page)" if norm > 0.55 else "var(--text-primary)"
    return (f"background:color-mix(in srgb, var(--blue) {pct}%, var(--surface-2));"
            f"color:{text};")


# ---------------------------------------------------------------------------
# 섹션별 HTML 렌더러
# ---------------------------------------------------------------------------

def _render_kpi_cards(stats: dict) -> str:
    items = [
        ("총 수집",   stats["total"],             "건", "var(--blue)", "kpi-total"),
        ("HIGH",     stats["high"],              "건", "var(--critical)", "kpi-high"),
        ("활성 브랜드", stats["brands_active"],   "개", "var(--blue)", "kpi-brands"),
        ("커버 국가",  stats["countries_active"], "개", "var(--text-muted)", "kpi-countries"),
    ]
    cards = "".join(
        f'<div class="kpi-card">'
        f'<div class="kpi-value" style="color:{color}">'
        f'<span id="{kid}">{val}</span><span class="kpi-unit">{unit}</span></div>'
        f'<div class="kpi-label">{_esc(label)}</div>'
        f'</div>'
        for label, val, unit, color, kid in items
    )
    return f'<div class="kpi-grid">{cards}</div>'


def _render_high_table(articles: list) -> str:
    if not articles:
        return '<p class="no-data">HIGH/MEDIUM 기사 없음</p>'

    rows = []
    for i, art in enumerate(articles):
        flag = COUNTRY_FLAGS.get(art["country"], "🌐")
        act_label = ACTIVITY_LABELS.get(art["activity_type"], art["activity_type"])
        act_grp = ACTIVITY_GROUP_OF.get(art["activity_type"], "기타")
        date_str = _fmt_date(art["published_date"])
        conf_str = f"{art['confidence']:.0%}" if art["confidence"] is not None else "?"
        imp = art.get("importance", "high")
        imp_badge = (
            '<span class="imp-badge imp-high">HIGH</span>' if imp == "high"
            else '<span class="imp-badge imp-med">MED</span>'
        )
        # 제목: title_ko → details 첫 줄(한국어) → 원문 순서로 fallback
        title_display = (
            art.get("title_ko")
            or art["title"]
            or (art.get("details") or "")[:120]
        )
        product_line = (
            f'<p><strong>제품:</strong> {_esc(art["product_name"])}</p>'
            if art.get("product_name") else ""
        )
        note_line = (
            f'<p class="note-line"><strong>메모:</strong> {_esc(art["note"])}</p>'
            if art.get("note") else ""
        )
        # 제목: 한국어 번역이 있으면 원문 + 번역 모두 표시
        title_ko_line = (
            f'<p class="title-ko-line"><strong>제목(한):</strong> {_esc(art["title_ko"])}</p>'
            if art.get("title_ko") else ""
        )
        # 본문: 한국어 번역이 있으면 표시, 없으면 details로 대체
        body_ko = art.get("article_body_ko") or ""
        body_ko_line = (
            f'<p><strong>본문(한):</strong> {_esc(body_ko)}</p>'
            if body_ko else ""
        )
        # 원문 본문이 있으면 아코디언으로 표시
        orig_body = art.get("article_body") or ""
        orig_body_line = (
            f'<details class="body-orig"><summary>원문 본문 보기</summary>'
            f'<pre class="body-text">{_esc(orig_body[:1500])}'
            f'{"…" if len(orig_body) > 1500 else ""}</pre></details>'
            if orig_body else ""
        )
        title_disp2 = title_display[:160] + ("…" if len(title_display) > 160 else "")

        rows.append(
            f'<tr class="main-row" data-brand="{_esc(art["brand"])}" data-act="{_esc(act_label)}" data-grp="{_esc(act_grp)}" onclick="toggleRow({i})">'
            f'<td class="date-cell">{_esc(date_str)}</td>'
            f'<td>{imp_badge} <span class="brand-tag">{_esc(art["brand"])}</span></td>'
            f'<td class="flag-cell">{flag} {_esc(art["country"])}</td>'
            f'<td><span class="act-tag">{_esc(act_label)}</span></td>'
            f'<td class="title-cell">{_esc(title_disp2)}</td>'
            f'<td class="conf-cell">{_esc(conf_str)}</td>'
            f'<td><a href="{_esc(art["source_url"])}" target="_blank" '
            f'onclick="event.stopPropagation()">원문↗</a></td>'
            f'</tr>'
            f'<tr id="dr-{i}" class="detail-row hidden">'
            f'<td colspan="7">'
            f'<div class="detail-box">'
            f'{title_ko_line}'
            f'<p><strong>요약(한):</strong> {_esc(art["details"])}</p>'
            f'{body_ko_line}'
            f'{product_line}{note_line}'
            f'{orig_body_line}'
            f'<p class="src-info">출처: {_esc(art.get("source_name","?"))}'
            + (
                f' &nbsp;<span style="color:var(--gold);font-size: 13px">↗ 크로스마켓 '
                f'(수집:{_esc(art["source_country"])}→시장:{_esc(art["country"])})</span>'
                if art.get("source_country") and art.get("source_country") != art.get("country")
                else ""
            ) +
            f'</p>'
            f'</div></td></tr>'
        )

    return (
        '<div class="table-wrap">'
        '<table class="data-table">'
        '<thead><tr>'
        '<th>날짜</th><th>브랜드</th><th>국가</th>'
        '<th>활동 유형</th><th>제목</th><th>신뢰도</th><th>링크</th>'
        '</tr></thead>'
        f'<tbody id="articles-tbody">{"".join(rows)}</tbody>'
        '</table></div>'
    )


def _render_heatmap(matrix_data: dict) -> str:
    brands = matrix_data["brands"]
    countries = matrix_data["countries"]
    if not brands:
        return '<p class="no-data">데이터 없음</p>'

    matrix = matrix_data["matrix"]
    brand_totals = matrix_data["brand_totals"]
    country_totals = matrix_data["country_totals"]
    max_val = max(
        (matrix.get(b, {}).get(c, 0) for b in brands for c in countries),
        default=1,
    ) or 1

    header = "".join(
        f'<th title="{_esc(c)}">{COUNTRY_FLAGS.get(c,"")} {_esc(c)}</th>'
        for c in countries
    )
    thead = f'<thead><tr><th class="sticky-col">브랜드</th>{header}<th>합계</th></tr></thead>'

    body_rows = []
    for brand in brands:
        cells = []
        for c in countries:
            v = matrix.get(brand, {}).get(c, 0)
            style = _cell_color(v, max_val)
            if v:
                b_esc = _esc(brand).replace("'", "\\'")
                click = f' onclick="openHeatmapDrilldown(\'{b_esc}\',\'{c}\',{v})"'
                extra = f' title="{_esc(brand)} × {c} ({v}건)" style="{style}cursor:pointer;"'
            else:
                click = ""
                extra = f' style="{style}"'
            cells.append(f'<td{extra}{click}>{v or ""}</td>')
        total = brand_totals.get(brand, 0)
        body_rows.append(
            f'<tr><td class="sticky-col brand-name">{_esc(brand)}</td>'
            f'{"".join(cells)}<td class="total-cell">{total}</td></tr>'
        )

    # 합계 행
    foot_cells = "".join(
        f'<td class="total-cell">{country_totals.get(c,0)}</td>'
        for c in countries
    )
    grand = matrix_data["grand_total"]
    foot = (
        f'<tr class="total-row"><td class="sticky-col">합계</td>'
        f'{foot_cells}<td class="total-cell">{grand}</td></tr>'
    )

    return (
        '<div class="table-wrap heatmap-wrap">'
        f'<table class="data-table heatmap-table">{thead}'
        f'<tbody>{"".join(body_rows)}{foot}</tbody></table>'
        '</div>'
    )


def _canvas_or_table_trend(trend: dict, has_chartjs: bool) -> str:
    """트렌드 섹션 HTML (Chart.js 없으면 테이블 폴백)."""
    if not trend["weeks"]:
        return '<p class="no-data">주별 트렌드 데이터 없음</p>'
    if has_chartjs:
        return '<div class="chart-container"><canvas id="trendChart"></canvas></div>'
    # 폴백: 테이블
    rows = "".join(
        f'<tr><td>{_esc(w)}</td>'
        f'<td style="color:var(--critical);font-weight:700">{h}</td>'
        f'<td style="color:var(--serious)">{m}</td>'
        f'<td style="color:var(--text-secondary)">{lo}</td></tr>'
        for w, h, m, lo in zip(trend["weeks"], trend["high"], trend["medium"], trend["low"])
    )
    return (
        '<div class="table-wrap"><table class="data-table">'
        '<thead><tr><th>주차</th><th>HIGH</th><th>MEDIUM</th><th>LOW</th></tr></thead>'
        f'<tbody>{rows}</tbody></table></div>'
    )


def _canvas_or_table_activity(distribution: list, has_chartjs: bool) -> str:
    """활동 분포 섹션 HTML (Chart.js 없으면 테이블 폴백)."""
    if not distribution:
        return '<p class="no-data">데이터 없음</p>'
    if has_chartjs:
        return '<div class="chart-container chart-sm"><canvas id="actChart"></canvas></div>'
    rows = "".join(
        f'<tr><td>{_esc(ACTIVITY_LABELS.get(d["activity_type"],d["activity_type"]))}</td>'
        f'<td>{d["total"]}</td><td>{d["pct"]}%</td>'
        f'<td style="color:var(--critical)">{d["high"]}</td></tr>'
        for d in distribution
    )
    return (
        '<div class="table-wrap"><table class="data-table">'
        '<thead><tr><th>활동 유형</th><th>건수</th><th>비율</th><th>HIGH</th></tr></thead>'
        f'<tbody>{rows}</tbody></table></div>'
    )


def _render_filter_bar(brands: list, activity_types: list) -> str:
    """브랜드 + 활동유형(4대분류) 필터 pill 바. 실적·공시는 store-only라 필터에서 제외."""
    brand_pills = '<button class="filter-pill active" data-brand="all">전체</button>'
    for b in brands:
        brand_pills += f'<button class="filter-pill" data-brand="{_esc(b)}">{_esc(b)}</button>'

    # 4대분류(제품·마케팅·채널·투자·BD)+기타 — data-grp로 그룹 필터
    act_pills = '<button class="filter-pill active" data-grp="all">전체</button>'
    for g in ACTIVITY_GROUP_ORDER:
        act_pills += f'<button class="filter-pill" data-grp="{_esc(g)}">{_esc(g)}</button>'

    return (
        '<div class="filter-bar" id="filter-bar">'
        f'<span class="filter-label">브랜드</span>'
        f'<div class="filter-group" id="brand-filters">{brand_pills}</div>'
        '<div class="filter-sep"></div>'
        f'<span class="filter-label">활동</span>'
        f'<div class="filter-group" id="act-filters">{act_pills}</div>'
        '<span class="filter-count" id="filter-count"></span>'
        '</div>'
    )


def _render_brand_radar(radar: list) -> str:
    """Brand Radar — 모멘텀 스코어 바 + 티어 표시."""
    if not radar:
        return '<p class="no-data">모멘텀 데이터 없음 (첫 주간 계산 전)</p>'

    SIGNAL_ICON  = {"rising": "▲", "stable": "▶", "cooling": "▼"}
    SIGNAL_COLOR = {"rising": "var(--good)", "stable": "var(--text-muted)", "cooling": "var(--critical)"}
    TIER_LABEL   = {1: "Tier 1", 2: "Tier 2"}

    rows = []
    max_m = max((s["momentum"] for s in radar), default=1.0)
    max_m = max(max_m, 1.0)
    for s in radar:
        brand   = _esc(s["brand"])
        m       = s["momentum"]
        signal  = s.get("signal", "stable")
        tier    = s.get("tier", 2)
        recent  = s.get("recent_4w", 0)
        prev    = s.get("prev_4w", 0)
        icon    = SIGNAL_ICON[signal]
        color   = SIGNAL_COLOR[signal]
        bar_pct = min(int(m / max_m * 100), 100)
        tier_cls = "radar-tier1" if tier == 1 else "radar-tier2"

        promo_badge = ""
        if signal == "rising" and tier == 2 and recent >= 5:
            promo_badge = '<span class="radar-promo">승급 후보</span>'
        elif signal == "cooling" and tier == 1 and recent <= 2:
            promo_badge = '<span class="radar-demote">강등 후보</span>'

        rows.append(
            f'<div class="radar-row">'
            f'<span class="radar-icon" style="color:{color}">{icon}</span>'
            f'<span class="radar-brand">{brand}</span>'
            f'<span class="{tier_cls}">{TIER_LABEL[tier]}</span>'
            f'<div class="radar-bar-bg"><div class="radar-bar-fill" '
            f'style="width:{bar_pct}%;background:{color}"></div></div>'
            f'<span class="radar-score" style="color:{color}">{m:.1f}x</span>'
            f'<span class="radar-meta">{recent}건↗{prev}건</span>'
            f'{promo_badge}'
            f'</div>'
        )
    return '<div class="radar-list">' + "".join(rows) + '</div>'


def _render_demand_signal(tri: list) -> str:
    """수요 검증 — 뉴스(공급/PR) vs 네이버 검색(수요) 삼각검증."""
    if not tri or all(t.get("search_momentum") is None for t in tri):
        return ('<p class="no-data">검색 수요 데이터 없음 '
                '(네이버 검색 트렌드 첫 수집 전 · 월·목 07:00 KST 갱신)</p>')

    VERDICT = {
        "real":   ("실질",     "ds-real",   "뉴스도 검색도 상승 — 진짜 무브"),
        "latent": ("숨은수요",  "ds-latent", "검색은 느는데 보도 적음 — 선제 주목"),
        "pr":     ("PR우세",   "ds-pr",     "보도는 뜨는데 검색 수요는 식음 — 노이즈 의심"),
        "stable": ("안정",     "ds-stable", ""),
    }
    SIG = {"rising": "▲", "stable": "▶", "cooling": "▼"}
    SIGC = {"rising": "var(--good)", "stable": "var(--text-muted)", "cooling": "var(--critical)"}

    def _row(t):
        v = t.get("verdict") or "stable"
        label, cls, _ = VERDICT.get(v, VERDICT["stable"])
        ns = t["news_signal"]; ss = t["search_signal"]
        sm = t["search_momentum"]
        sm_txt = f'{sm:.2f}x' if sm is not None else '—'
        idx = t["search_recent"]
        idx_txt = f'검색지수 {idx:.0f}' if idx is not None else ''
        return (
            f'<div class="ds-row">'
            f'<span class="ds-brand">{_esc(t["brand"])}</span>'
            f'<span class="ds-badge {cls}">{label}</span>'
            f'<span class="ds-leg">뉴스 <b style="color:{SIGC.get(ns)}">{SIG.get(ns,"")} {t["news_momentum"]}x</b></span>'
            f'<span class="ds-leg">검색 <b style="color:{SIGC.get(ss)}">{SIG.get(ss,"")} {sm_txt}</b></span>'
            f'<span class="ds-idx">{idx_txt}</span>'
            f'</div>'
        )

    flagged = [t for t in tri if t.get("verdict") in ("real", "latent", "pr")]
    body = "".join(_row(t) for t in flagged) if flagged else (
        '<p class="no-data" style="margin:6px 0">이번 주 뉴스·검색이 엇갈리는 브랜드 없음 '
        '(대부분 안정). 검색 이력이 쌓일수록 판별력이 올라갑니다.</p>')

    legend = (
        '<div class="ds-help">'
        '<span class="ds-badge ds-real">실질</span> 뉴스↑·검색↑ &nbsp; '
        '<span class="ds-badge ds-latent">숨은수요</span> 검색↑·보도정체 &nbsp; '
        '<span class="ds-badge ds-pr">PR우세</span> 뉴스↑·검색↓'
        '</div>')
    return legend + '<div class="ds-list">' + body + '</div>'


def _render_brand_high_ratio(brand_high: list) -> str:
    """브랜드별 HIGH 비중 CSS 바 차트."""
    if not brand_high:
        return '<p class="no-data">데이터 없음</p>'
    rows = []
    for d in brand_high:
        pct = d["pct"]
        rows.append(
            f'<div class="hr-row">'
            f'<div class="hr-brand">{_esc(d["brand"])}</div>'
            f'<div class="hr-bar-bg"><div class="hr-bar-fill" style="width:{pct}%"></div></div>'
            f'<div class="hr-badge">{pct:.1f}%</div>'
            f'<div class="hr-meta">{d["high"]}/{d["total"]}건</div>'
            f'</div>'
        )
    return f'<div class="high-ratio-wrap">{"".join(rows)}</div>'


def _render_category_battle(battle: list) -> str:
    """자사 카테고리 × 경쟁 활동 대결 뷰 (서버 렌더)."""
    if not battle:
        return ""
    max_total = max((c["total"] for c in battle), default=1) or 1
    rows = []
    for c in battle:
        total, high = c["total"], c["high"]
        pct = int(total / max_total * 100)
        high_pct = int(high / total * 100) if total else 0
        top = c["moves"][0] if c["moves"] else None
        top_html = ""
        if top:
            ch = f" · {_esc(top['channel'])}" if top.get("channel") else ""
            top_html = (f'<div class="catb-top">최고 위협: <b>{_esc(top["brand"])}</b> '
                        f'({_esc(top["country"])}, {ACTIVITY_LABELS.get(top["activity_type"], top["activity_type"])}'
                        f'{ch}) · {top["score"]}점</div>')
        rows.append(
            f'<div class="catb-row">'
            f'<div class="catb-name">{_esc(c["category"])}</div>'
            f'<div class="catb-bar-wrap"><div class="catb-bar" style="width:{pct}%">'
            f'<span class="catb-bar-hi" style="width:{high_pct}%"></span></div>'
            f'<span class="catb-cnt">{total}건 <span class="catb-hi-cnt">HIGH {high}</span></span></div>'
            f'{top_html}</div>'
        )
    return (
        '<div class="section" id="category-battle">'
        '<div class="section-title">🥊 우리 카테고리 vs 경쟁 활동'
        '<span class="section-sub">셀퓨전씨가 파는 카테고리에서 경쟁사가 얼마나 활발한가 (중복 제외)</span>'
        '</div>'
        f'<div class="catb-list">{"".join(rows)}</div>'
        '</div>'
    )


# 국가 한국어명은 config/vocab 한 곳에서 가져온다(복사본 금지 — _bf_cty 주석 참고).
# 동의어도 거기서 접힌다: UK로 들어온 기사도 GB(영국)와 같은 칸에 쌓인다.
from config.vocab import country_ko as _vocab_country_ko, norm_country as _ncc

# 좁은 칸용 짧은 라벨. AE는 '아랍에미리트'가 길어 'UAE'로 줄여 쓴다.
_CC_SHORT = {"AE": "UAE"}


def _cc_lbl(cc, fallback=""):
    """국가코드 → 화면 라벨. 모르면 데이터에 있던 이름, 그것도 없으면 코드."""
    c = _ncc(cc)
    if not c:
        return fallback or ""
    if c in _CC_SHORT:
        return _CC_SHORT[c]
    ko = _vocab_country_ko(c)
    return ko if ko != c else (fallback or c)



_XG_COLORS = ["var(--blue)", "var(--critical)", "var(--warning)", "var(--aqua)", "var(--text-muted)"]  # 미국·중국·일본·4위·기타

_XG2_STYLE = """<style>
.xs-card{background:var(--panel,var(--surface-2));border:1px solid var(--border,var(--baseline));border-radius:var(--r-lg);padding:15px 16px}
.xs-t{font-size:14px;font-weight:700;color:var(--hi,var(--text-primary))}
.xs-s{font-size:11.5px;color:var(--lo,var(--text-muted));margin:2px 0 14px}
.xs-chart{display:flex;align-items:flex-end;gap:14px;padding-top:6px}
.xs-col{flex:1;display:flex;flex-direction:column;align-items:center;min-width:0}
.xs-val{font-size:11px;font-weight:700;color:var(--text-primary);margin-bottom:5px;font-variant-numeric:tabular-nums}
.xs-bar{width:76%;max-width:64px;display:flex;flex-direction:column-reverse;border-radius:5px 5px 0 0;overflow:hidden}
.xs-bar.hl{outline:2px solid color-mix(in srgb, var(--blue) 50%, transparent);outline-offset:1px}
.xs-seg{width:100%}
.xs-mon{font-size:10.5px;color:var(--text-muted);margin-top:7px}
.xs-legend{display:flex;flex-wrap:wrap;gap:7px 14px;margin-top:16px;padding-top:12px;border-top:1px solid var(--border,var(--baseline))}
.xs-lg{font-size:12px;color:var(--mid,var(--text-secondary));display:flex;align-items:center;gap:6px}
.xs-lg i{width:11px;height:11px;border-radius:var(--r-xs);display:inline-block}
.xs-lg b{color:var(--hi,var(--text-primary));font-weight:700}
</style>"""


def _render_export_growth(growth: list, period_label: dict = None, stacked: dict = None) -> str:
    """한국 화장품 수출 — 하나의 누적 막대: 막대 높이=월 총액, 색깔 구간=나라별 비중. 쉬운 표준 용어."""
    st = stacked or {}
    ser = st.get("series") or []
    countries = st.get("countries") or []
    if not ser:
        return ('<p class="no-data">수출통계 데이터 없음 '
                '(관세청 수집 전 · 매월 3일 갱신)</p>')
    pl = period_label or {}
    ccs = [c["cc"] for c in countries]
    colmap = {cc: _XG_COLORS[min(i, len(_XG_COLORS) - 1)] for i, cc in enumerate(ccs)}
    colmap["기타"] = _XG_COLORS[-1]
    nm = {c["cc"]: (_cc_lbl(c["cc"], c["name"]) if c["cc"] != "기타" else "기타") for c in countries}

    mx = max((x["total"] for x in ser), default=1.0) or 1.0
    CHART_H = 180
    cols = []
    for i, x in enumerate(ser):
        tot = x["total"] or 1.0
        barpx = max(10, tot / mx * CHART_H)
        segs = ""
        for cc in ccs:  # 미국(바닥)→…→기타(위): column-reverse라 첫 항목이 바닥
            v = x["segs"].get(cc, 0.0)
            if v <= 0:
                continue
            segpx = v / tot * barpx
            pct = v / tot * 100
            segs += (f'<div class="xs-seg" style="height:{segpx:.1f}px;background:{colmap[cc]}" '
                     f'title="{_esc(nm[cc])} {pct:.0f}% (${v/1e6:,.0f}M)"></div>')
        hl = "hl" if i == len(ser) - 1 else ""
        cols.append(f'<div class="xs-col"><div class="xs-val">${tot/1e6:,.0f}M</div>'
                    f'<div class="xs-bar {hl}" style="height:{barpx:.0f}px">{segs}</div>'
                    f'<div class="xs-mon">{x["label"]}</div></div>')

    # 범례 — 최신 달 비중 %
    last = ser[-1]
    ltot = last["total"] or 1.0
    legend = ""
    for cc in ccs:
        v = last["segs"].get(cc, 0.0)
        legend += (f'<span class="xs-lg"><i style="background:{colmap[cc]}"></i>{_esc(nm[cc])} '
                   f'<b>{v/ltot*100:.0f}%</b></span>')

    if pl.get("cur_from"):
        _period = f'<b>{ser[0]["label"]}~{ser[-1]["label"]}</b> 월별 · 최신 확정월 {pl.get("latest","")}'
    else:
        _period = '최근 월별'
    return (
        _XG2_STYLE
        + f'<div class="fin-basis">📅 {_period} · '
        f'<span class="fin-basis-src">출처 관세청 실측 수출통계 · 스킨케어·기초(HS 330499) · 매월 중순 갱신(1~2개월 지연)</span></div>'
        + '<div class="xs-card"><div class="xs-t">한국 화장품 수출 — 월별 총액과 나라별 비중</div>'
        + '<div class="xs-s">막대 높이 = 그 달 전체 수출액 · 색깔 = 나라별 비중 · 맨 오른쪽이 최신 (막대에 마우스 올리면 상세)</div>'
        + f'<div class="xs-chart">{"".join(cols)}</div>'
        + f'<div class="xs-legend">{legend}</div></div>'
    )


def _render_export_growth_OLD(growth: list, period_label: dict = None) -> str:
    """(구) 12개국 가로 막대 — 미사용."""
    if not growth:
        return ""
    pl = period_label or {}

    # 수출 규모순 상위 12개국. 바 = 현재(틸) 위에 전년(회색) 오버레이 → 성장분이 틸로 드러남.
    rows = []
    top = growth[:12]
    max_e = max((g["exp_usd_3m"] for g in top), default=1.0) or 1.0
    for g in top:
        cc = g["country_code"]
        flag = COUNTRY_FLAGS.get(cc, "🌐")
        name = _cc_lbl(cc, g["country_name"] or cc)
        cur = g["exp_usd_3m"] / 1e6
        prev = g["prev_usd_3m"] / 1e6
        yoy = g["yoy_pct"]
        if yoy is None:
            yoy_txt, yoy_col = "—", "var(--lo)"
        elif prev < 5:   # 전년 베이스 $5M 미만 → 변동률 과대해석 위험, 회색 참고로
            yoy_txt, yoy_col = f'{"+" if yoy >= 0 else ""}{yoy:.0f}%*', "var(--lo)"
        else:
            yoy_col = "var(--teal)" if yoy >= 15 else ("var(--coral)" if yoy <= -10 else "var(--mid)")
            yoy_txt = f'{"+" if yoy >= 0 else ""}{yoy:.0f}%'
        curw = max(3, cur / max_e * 100)
        prevw = min(max(prev / max_e * 100, 0), 100)
        rows.append(
            f'<div class="xg-row">'
            f'<span class="xg-flag">{flag}</span>'
            f'<span class="xg-name">{_esc(name)}</span>'
            f'<div class="xg-bar-bg">'
            f'<div class="xg-bar-cur" style="width:{curw:.1f}%"></div>'
            f'<div class="xg-bar-prev" style="width:{prevw:.1f}%"></div></div>'
            f'<span class="xg-val"><span class="xg-prevv">${prev:,.0f}M →</span> ${cur:,.0f}M</span>'
            f'<span class="xg-yoy" style="color:{yoy_col}">{yoy_txt}</span>'
            f'</div>'
        )
    if pl.get("cur_from"):
        _period = (f'<b>{pl["cur_from"]}~{pl["cur_to"]}</b> vs 전년 <b>{pl["prev_from"]}~{pl["prev_to"]}</b> '
                   f'(관세청 최신 확정월 {pl["latest"]} 기준)')
    else:
        _period = '최근 3개월 vs 전년 동기'
    return (
        f'<div class="fin-basis">📊 {_period} 기준입니다 · '
        f'<span class="fin-basis-src">출처 관세청 수출통계(실측 통관액) · HS 330499 스킨케어·기초 · '
        f'규모순 상위 12개국 · 관세청은 익월 중순 갱신이라 1~2개월 지연</span></div>'
        '<div class="xg-help">'
        '<b style="color:var(--mid)">회색=전년</b> <b style="color:var(--teal)">틸=현재</b> (틸 초과분 = 성장) · '
        'YoY <b style="color:var(--teal)">+15%↑</b> / <b style="color:var(--coral)">-10%↓</b> · '
        '<span style="color:var(--lo)">*전년 $5M 미만은 변동률 과대라 참고만</span></div>'
        '<div class="xg-list">' + "".join(rows) + '</div>'
    )


def _won_eok(v) -> str:
    """원 → '억'/'조' 한국어 표기."""
    if not v:
        return "-"
    eok = v / 1e8
    return f"{eok/1e4:,.2f}조" if eok >= 1e4 else f"{eok:,.0f}억"


def _eok(thousands) -> str:
    """천원 → 억원 표기. NICE 재무 단위(천원) 전용."""
    if thousands is None:
        return "—"
    return f"{thousands / 100000:,.0f}억"


_NICE_LISTED = {"동국제약(주)", "(주)파마리서치", "(주)클리오", "(주)브이티", "(주)에이피알"}


def _render_rank_trends(history: list) -> str:
    """아마존 리테일 순위 추세 — 브랜드별 일별 순위 스파크라인 + 변동. '누가 뜨고 지나'."""
    if not history:
        return '<p class="no-data">리테일 순위 추세 축적 중 (매일 스냅샷 · 2일 이상 필요)</p>'
    rows = []
    for h in history[:12]:
        ranks = h["ranks"]
        mx = max(ranks)
        inv = [mx - r for r in ranks]      # 순위 반전: 좋은 순위(낮은 수)가 위로
        spark = _sparkline_svg(inv, w=110, h=22)
        dl = h["delta"]
        if dl > 0:
            tone, arw, dtxt = "var(--teal)", "▲", f"+{dl}"
        elif dl < 0:
            tone, arw, dtxt = "var(--coral)", "▼", f"{dl}"
        else:
            tone, arw, dtxt = "var(--lo)", "–", "0"
        flag = COUNTRY_FLAGS.get(h.get("country", ""), "🌐")
        cat_lbl = f'{flag} {_esc(h.get("category",""))}'
        rows.append(
            f'<div class="rt-row" onclick="openHeatmapDrilldown(\'{_esc(h["brand"])}\',\'all\',\'all\')">'
            f'<span class="rt-brand">{_esc(h["brand"])}</span>'
            f'<span class="rt-cat">{cat_lbl}</span>'
            f'<span class="rt-now">#{h["latest"]}</span>'
            f'<span class="rt-spark">{spark}</span>'
            f'<span class="rt-delta" style="color:{tone}">{arw} {dtxt}</span></div>'
        )
    return ('<div class="rt-head"><span>브랜드</span><span>국가·카테고리</span><span>현재</span>'
            '<span>15일 추이</span><span>변동</span></div>'
            f'<div class="rt-list">{"".join(rows)}</div>'
            '<div class="rt-note">순위는 <b>각 국가·카테고리별 베스트셀러 기준</b>(시장 전체 1등이 아님) · '
            '브랜드별 최고순위 노드 표시 · 스파크라인 ↑=순위 상승(개선) · 변동=첫날 대비</div>')


def _oy_delta_span(delta) -> str:
    """올영 순위 변동 배지 — +면 상승(개선/teal), -면 하락(coral)."""
    d = delta or 0
    if d > 0:
        return f'<span class="oy-d up">▲{d}</span>'
    if d < 0:
        return f'<span class="oy-d dn">▼{abs(d)}</span>'
    return '<span class="oy-d fl">–</span>'


def _oy_clean_brand(name: str) -> str:
    """올영 브랜드명 중복 접두 정리(예: '바이오더마바이오더' → '바이오더마')."""
    n = (name or "").strip()
    for cut in range(len(n) // 2, 1, -1):
        if n[:cut] == n[cut:cut * 2]:
            return n[:cut]
    return n[:14]


def _render_oliveyoung(flagship: dict, movers: list, reviews: list = None) -> str:
    """국내 올리브영 — 선케어(간판) 랭킹 + 급변동 + 경쟁사 리뷰 감성. 아마존(해외)↔올영(국내) 대조."""
    reviews = reviews or []
    fe = (flagship or {}).get("entries") or []
    if not fe and not movers and not reviews:
        return ('<p class="no-data">올리브영 랭킹 축적 중 (매일 스냅샷 · 원격 채널 MCP 수집 후)</p>')

    # ── 선케어(간판) 국내 랭킹 ──
    frows = []
    for e in fe[:12]:
        mon = e.get("is_monitored")
        ours = e.get("is_ours")
        brand = e.get("brand") or ""
        prod = _clean_product_name(e.get("goods_name", ""), brand)
        bcls = "oy-mon" if mon else ("oy-our" if ours else "")
        blabel = _esc(brand) if brand else "—"
        tag = ('<span class="oy-tag mon">경쟁</span>' if mon
               else ('<span class="oy-tag our">자사</span>' if ours else ''))
        frows.append(
            f'<div class="oy-row"><span class="oy-rank">#{e["rank"]}</span>'
            f'{_oy_delta_span(e.get("delta"))}'
            f'<span class="oy-brand {bcls}">{blabel}{tag}</span>'
            f'<span class="oy-prod">{_esc(prod)}</span></div>'
        )
    fcap = (flagship or {}).get("capture_date") or ""
    flag_html = (
        f'<div class="oy-block"><div class="oy-bt">☀️ 선케어 국내 TOP <span class="oy-sub">'
        f'셀퓨전씨 간판 카테고리 · 올영 실랭킹 {fcap}</span></div>'
        f'<div class="oy-list">{"".join(frows)}</div></div>'
    ) if frows else ""

    # ── 전 카테고리 급변동(전일 대비) ──
    mrows = []
    for m in movers[:10]:
        mon = m.get("is_monitored")
        brand = m.get("brand") or ""
        prod = _clean_product_name(m.get("goods_name", ""), brand)
        head = f'{_esc(brand)} · ' if brand else ""
        bcls = "oy-mon" if mon else ""
        mrows.append(
            f'<div class="oy-mv"><span class="oy-cat">{_esc(m.get("category",""))}</span>'
            f'<span class="oy-mvname {bcls}">{head}{_esc(prod)}</span>'
            f'<span class="oy-mvrank">#{m["rank"]}</span>'
            f'{_oy_delta_span(m.get("delta"))}</div>'
        )
    mv_html = (
        f'<div class="oy-block"><div class="oy-bt">📈 국내 급변동 <span class="oy-sub">'
        f'전 카테고리 전일 대비 순위 급등·급락 · ▲=상승</span></div>'
        f'<div class="oy-list">{"".join(mrows)}</div></div>'
    ) if mrows else ""

    # ── 경쟁사 리뷰 감성(평점·긍정/부정 키워드) — '왜 잘나가나 / 약점=공략' ──
    rrows = []
    for r in reviews[:8]:
        sc = r.get("avg_score")
        scls = "low" if (sc is not None and sc < 3.5) else ("mid" if (sc is not None and sc < 4.2) else "hi")
        sc_txt = f"★{sc:.1f}" if sc is not None else "★—"
        rc = r.get("review_count")
        rc_txt = f"리뷰 {rc:,}" if rc else ""
        brand = _oy_clean_brand(r.get("brand_name", "")) or (r.get("brand") or "—")
        mon = '<span class="oy-tag mon">경쟁</span>' if r.get("is_monitored") else ""
        neg = "".join(f'<span class="oy-kw neg">{_esc(w)}</span>' for w in (r.get("neg") or [])[:4])
        pos = "".join(f'<span class="oy-kw pos">{_esc(w)}</span>' for w in (r.get("pos") or [])[:3])
        rrows.append(
            f'<div class="oy-rev"><div class="oy-rev-top">'
            f'<span class="oy-cat">{_esc(r.get("category",""))}</span>'
            f'<span class="oy-rev-brand">{_esc(brand)}{mon}</span>'
            f'<span class="oy-score {scls}">{sc_txt}</span>'
            f'<span class="oy-rev-cnt">{rc_txt}</span></div>'
            f'<div class="oy-kws">{neg}{pos}</div></div>'
        )
    rev_html = (
        f'<div class="oy-block oy-rev-block"><div class="oy-bt">💬 국내 리뷰 지형 <span class="oy-sub">'
        f'경쟁사 제품 실리뷰 평점·부정(코럴)/긍정(틸) 키워드 — 낮은 평점·부정 키워드 = 우리 공략 포인트'
        f'</span></div><div class="oy-rev-list">{"".join(rrows)}</div></div>'
    ) if rrows else ""

    return f'<div class="oy-wrap">{flag_html}{mv_html}</div>{rev_html}'


def _render_self_position(sp: dict) -> str:
    """자사(셀퓨전씨) 위치 — 올영 성과·리뷰 강약점 + 경쟁사 대비 벤치. '우리 기준선'."""
    sp = sp or {}
    prods = sp.get("products") or []
    if not prods and not sp.get("pos"):
        return ('<p class="no-data">자사 위치 데이터 축적 중 (자사 올영 성과 수집 후 · '
                'python -m signals.self_oliveyoung)</p>')
    sa, ca = sp.get("self_avg"), sp.get("comp_avg")
    sn, cm = sp.get("self_news_30d", 0), sp.get("comp_median_news", 0)
    # 대비 카드 2종
    score_tone = "var(--teal)" if (sa and ca and sa >= ca) else "var(--coral)"
    news_tone = "var(--coral)" if (cm and sn < cm) else "var(--teal)"
    cmp_html = (
        '<div class="sp-cmp">'
        f'<div class="sp-metric"><div class="sp-ml">올영 리뷰 만족도</div>'
        f'<div class="sp-mv" style="color:{score_tone}">★{sa if sa is not None else "—"}</div>'
        f'<div class="sp-mb">경쟁사 평균 ★{ca if ca is not None else "—"} '
        f'{"↑ 우위" if (sa and ca and sa>=ca) else "↓ 열위"}</div></div>'
        f'<div class="sp-metric"><div class="sp-ml">뉴스 노출(30일)</div>'
        f'<div class="sp-mv" style="color:{news_tone}">{sn}건</div>'
        f'<div class="sp-mb">경쟁사 중앙값 {cm}건 · 올영 랭킹진입 {sp.get("oy_ranked",0)}</div></div>'
        '</div>'
    )
    # 판독 한 줄(규칙 기반)
    read = ""
    if sa and ca:
        if sa >= ca and cm and sn < cm:
            read = "리뷰 만족도는 경쟁사보다 높은데(제품력↑) 노출·랭킹은 열위 — <b>'좋은데 안 알려짐'</b>이 과제. 알리기(PR·랭킹 진입)에 기회."
        elif sa < ca:
            read = "리뷰 만족도가 경쟁사 평균보다 낮음 — 부정 키워드부터 점검할 필요가 있어 보임."
    read_html = f'<div class="sp-read">🧭 {read}</div>' if read else ""
    # 대표 제품
    prow = []
    for p in prods[:5]:
        nm = _clean_product_name(p.get("product_name", ""), "셀퓨전씨")
        rp = f' · 재구매 {p["repurchase_pct"]:.0f}%' if p.get("repurchase_pct") else ""
        prow.append(
            f'<div class="sp-prow"><span class="sp-star">★{p.get("avg_score","—")}</span>'
            f'<span class="sp-pn">{_esc(nm)}</span>'
            f'<span class="sp-rc">리뷰 {p.get("review_cnt",0):,}{rp}</span></div>')
    prod_html = (f'<div class="sp-block"><div class="sp-bt">우리 대표 제품 (올영 리뷰순)</div>'
                 f'{"".join(prow)}</div>') if prow else ""
    # 강약점 키워드
    pos = "".join(f'<span class="sp-kw pos">{_esc(w)}</span>' for w in (sp.get("pos") or [])[:6])
    neg = "".join(f'<span class="sp-kw neg">{_esc(w)}</span>' for w in (sp.get("neg") or [])[:6])
    kw_html = (f'<div class="sp-block"><div class="sp-bt">우리 리뷰 강점·약점 키워드</div>'
               f'<div class="sp-kws"><span class="sp-kl">강점</span>{pos}</div>'
               f'<div class="sp-kws"><span class="sp-kl">약점</span>{neg}</div></div>') if (pos or neg) else ""
    # ── 같은 축 비교 ── 경쟁사를 재는 지표로 우리도 재야 '어디쯤인지'가 보인다.
    bench = []

    amz = sp.get("amazon")
    if amz:
        peers = "".join(
            f'<div class="sp-prow{" me" if x["brand"] == "CellFusionC" else ""}">'
            f'<span class="sp-rank">{x["rank"]}위</span>'
            f'<span class="sp-pn">{_esc("셀퓨전씨" if x["brand"] == "CellFusionC" else x["brand"])}</span>'
            f'<span class="sp-rc">★{x["rating"] if x["rating"] else "—"}</span></div>'
            for x in amz.get("peers", [])[:6])
        bench.append(
            f'<div class="sp-block sp-wide"><div class="sp-bt">해외 판매 — 아마존 '
            f'{_esc(_bf_cty(amz["country"]))} · {_esc(amz["category"])}'
            f'<span class="sp-sub">우리 {amz["rank"]}위 · ★{amz["rating"]} · '
            f'리뷰 {amz["reviews"]:,}</span></div>'
            f'<div class="sp-cols">{peers}</div></div>')

    for key, lab, note in (("naver", "국내 검색 수요", "네이버 데이터랩 · 최근 30일 평균"),
                           ("google", "해외 검색 수요", "구글 트렌드 · 최근 30일 평균")):
        d = sp.get(key) or {}
        if d.get("rank") is None:
            continue
        tops = "".join(
            f'<div class="sp-prow"><span class="sp-rank">{i + 1}</span>'
            f'<span class="sp-pn">{_esc(t["brand"])}</span>'
            f'<span class="sp-rc">{t["v"]}</span></div>'
            for i, t in enumerate(d.get("top", [])[:4]))
        zero = (' <span class="sp-zero">검색량이 기준치 미만이면 0으로 나옵니다 — '
                '데이터 누락이 아니라 수요가 적다는 뜻입니다.</span>') if d.get("self") == 0 else ""
        bench.append(
            f'<div class="sp-block"><div class="sp-bt">{lab}</div>'
            f'<div class="sp-me">우리 <b>{d["rank"]}위</b> / {d["total"]}개 · 지수 '
            f'<b>{d["self"]}</b>{zero}</div>{tops}</div>')

    shelf = sp.get("shelf") or []
    for c in shelf:
        rows = "".join(
            f'<div class="sp-prow{" me" if r.get("is_self") else ""}">'
            f'<span class="sp-rank">{i + 1}</span>'
            f'<span class="sp-pn">{_esc(r["brand"])}</span>'
            f'<span class="sp-rc">'
            + ("순위권 밖" if r.get("absent") else f'평균 {r["avg"]}위 · {r["days"]}일')
            + '</span></div>'
            for i, r in enumerate(c.get("rows", [])[:9]))
        bench.append(
            f'<div class="sp-block"><div class="sp-bt">올리브영 선반 — {_esc(c["category"])}'
            f'<span class="sp-sub">우리 {c["self_rank"]}/{len(c["rows"])}위</span></div>{rows}</div>')

    # 좁은 블록이 홀수면 마지막 하나가 한 칸만 차지해 옆이 빈다 → 가로로 채운다.
    narrow = [i for i, b in enumerate(bench) if "sp-wide" not in b]
    if len(narrow) % 2 == 1:
        k = narrow[-1]
        bench[k] = bench[k].replace('class="sp-block"', 'class="sp-block sp-wide"', 1)
    bench_html = (f'<div class="sp-grid sp-bench">{"".join(bench)}</div>') if bench else ""
    sp_basis = ('<div class="section-basis" style="margin:2px 0 8px">'
                '📅 올영 성과·리뷰=최신 수집 스냅샷 · 뉴스 노출=최근 30일 · '
                '아마존·검색·선반=경쟁사와 동일 기준으로 측정</div>')
    return (f'{sp_basis}{cmp_html}{read_html}{bench_html}'
            f'<div class="sp-grid">{prod_html}{kw_html}</div>')


def _render_ingredient_intel(items: list) -> str:
    """제품 전성분 인텔 — 핵심성분·효능·우리 대응각. 실측(올영/아마존) 우선, 없으면 추정."""
    if not items:
        return ('<p class="no-data">전성분 데이터 수집 중 — 순차 적재되며 곧 표시됩니다 '
                '(올영 전성분 스크래퍼 연동 완료).</p>')
    rows = []
    for it in items[:8]:
        src = ('<span class="pii-src est">추정</span>' if it.get("is_estimated")
               else f'<span class="pii-src real">{"올영" if it.get("source")=="oliveyoung" else "아마존"} 실측</span>')
        ings = "".join(f'<span class="pii-ing">{_esc(x.strip())}</span>'
                       for x in (it.get("key_ingredients") or "").split(",") if x.strip())
        prod = _clean_product_name(it.get("product_name", ""), it.get("brand", ""))
        rows.append(
            f'<div class="pii-card"><div class="pii-top">'
            f'<span class="pii-brand">{_esc(it.get("brand",""))}</span>'
            f'<span class="pii-prod">{_esc(prod)}</span>{src}</div>'
            f'<div class="pii-ings">{ings}</div>'
            + (f'<div class="pii-ben">💧 {_esc(it["benefits"])}'
               + (f' · <span class="pii-skin">{_esc(it["skin_types"])}</span>' if it.get("skin_types") else "")
               + '</div>' if it.get("benefits") else "")
            + (f'<div class="pii-angle">→ {_esc(it["our_angle"])}</div>' if it.get("our_angle") else "")
            + '</div>'
        )
    return f'<div class="pii-list">{"".join(rows)}</div>'


def _render_ingredient_trends(trends: list) -> str:
    """경쟁사 성분 지형 — 어떤 성분이 뜨나(언급수·주도 브랜드). 제조사 R&D 인텔."""
    if not trends:
        return '<p class="no-data">성분 데이터 축적 중 (신규 수집분부터 · 분류기 성분 추출)</p>'
    mx = max((t["mentions"] for t in trends), default=1)
    rows = []
    for t in trends[:12]:
        w = int(t["mentions"] / mx * 100)
        who = ", ".join(t.get("brands", [])[:4]) + ("…" if t.get("brand_cnt", 0) > 4 else "")
        rows.append(
            f'<div class="ing-row"><span class="ing-name">{_esc(t["ingredient"])}</span>'
            f'<div class="ing-bar-wrap"><div class="ing-bar" style="width:{max(w,4)}%"></div></div>'
            f'<span class="ing-n">{t["mentions"]}건 · {t.get("brand_cnt",0)}개</span>'
            f'<span class="ing-who">{_esc(who)}</span></div>'
        )
    return (f'<div class="ing-list">{"".join(rows)}</div>'
            '<div class="insight-src" onclick="switchTab(\'feed\')">'
            '성분 언급 원문 기사 · 기록 탭에서 보기 →</div>')


def _render_negative_signals(negs: list) -> str:
    """경쟁사 악재(리콜·논란·규제·실적악화) = 우리 기회 신호."""
    if not negs:
        return '<p class="no-data">최근 경쟁사 악재 없음</p>'
    rows = []
    for n in negs[:10]:
        flag = COUNTRY_FLAGS.get(n.get("country", ""), "🌐")
        act = ACTIVITY_LABELS.get(n.get("activity_type", ""), n.get("activity_type", ""))
        link = (f'<a class="neg-src" href="{_esc(n["source_url"])}" target="_blank" rel="noopener">원문 ↗</a>'
                if str(n.get("source_url", "")).startswith("http") else "")
        imp = "HIGH" if n.get("importance") == "high" else "MED"
        rows.append(
            f'<div class="neg-row" onclick="openHeatmapDrilldown(\'{_esc(n.get("brand",""))}\',\'{_esc(n.get("country",""))}\',\'all\')">'
            f'<div class="neg-top"><span class="neg-imp">⚠️ {imp}</span>'
            f'<span class="neg-brand">{_esc(n.get("brand",""))}</span>'
            f'<span class="neg-cc">{flag} {_esc(n.get("country",""))} · {_esc(act)}</span></div>'
            f'<div class="neg-title">{_esc(n.get("title",""))[:80]} {link}</div></div>'
        )
    return f'<div class="neg-list">{"".join(rows)}</div>'


def _render_channel_moves(moves: list) -> str:
    """판매 경로 — 브랜드가 아니라 '채널'이 주인공인 기사.

    브랜드별 집계는 brand_focus가 incidental/unrelated면 전부 걸러낸다. 그래서
    "배달앱이 화장품을 판다" 같은 판 자체가 바뀌는 기사가 저장만 되고 화면에는
    한 번도 안 나왔다. 여기가 그 기사들의 자리다.
    """
    if not moves:
        return '<p class="no-data">최근 90일 새로 열린 판매 경로 없음</p>'
    rows = []
    for m in moves:
        flag = COUNTRY_FLAGS.get(m.get("country", ""), "🌐")
        link = (f'<a class="cm-src" href="{_esc(m["source_url"])}" target="_blank" rel="noopener">▸</a>'
                if str(m.get("source_url", "")).startswith("http") else "")
        det = _esc((m.get("details") or "").strip())[:110]
        rows.append(
            f'<div class="cm-row">'
            # 코드가 아니라 한국어명으로 보여준다 — 'NZ'·'SG'가 그대로 나가고 있었다.
            f'<div class="cm-cc">{flag}<span>{_esc(_bf_cty(m.get("country","")))}</span></div>'
            f'<div class="cm-body"><div class="cm-title">{_esc(m.get("title",""))[:88]} {link}</div>'
            + (f'<div class="cm-det">{det}</div>' if det else "")
            + f'<div class="cm-meta">{_esc(m.get("date",""))}'
            + (f' · {_esc(m.get("source_name",""))}' if m.get("source_name") else "")
            + '</div></div></div>'
        )
    return ('<div class="cm-list">' + "".join(rows) + '</div>'
            '<p class="cm-note">특정 브랜드 소식이 아니라 <b>파는 곳 자체가 바뀌는</b> 뉴스만 모았습니다 '
            '— 새 유통 채널이 열리면 우리도 들어갈 자리가 생깁니다.</p>')


def _render_search_spikes(spikes: list) -> str:
    """글로벌 검색 급등(구글) — 최근7일 vs 직전28일 급증 브랜드×시장."""
    if not spikes:
        return ('<p class="no-data">현재 급등 브랜드 없음 '
                '(또는 구글 트렌드 수집 전 · 월·수·금 갱신)</p>')
    _GEO = {"GLOBAL": "🌐 글로벌", "US": "🇺🇸 미국", "JP": "🇯🇵 일본"}
    rows = []
    for s in spikes[:12]:
        rows.append(
            f'<div class="sp-row">'
            f'<span class="sp-brand">{_esc(s["brand"])}</span>'
            f'<span class="sp-geo">{_GEO.get(s["geo"], s["geo"])}</span>'
            f'<span class="sp-x">▲ {s["spike_ratio"]}배</span>'
            f'<span class="sp-idx">지수 {s["recent"]:.0f} ← {s["baseline"]:.0f}</span>'
            f'</div>'
        )
    return '<div class="sp-list">' + "".join(rows) + '</div>'


# 상표명 속 성분·용어 → 한국어 풀이(무슨 성분인지 바로 알 수 있게). 대문자 부분일치.
_TM_GLOSSARY = [
    ("MADECASSOSIDE", "마데카소사이드(병풀유래·진정재생)"),
    ("CENTELLA", "센텔라(병풀·진정재생)"), ("CICA", "시카(병풀·진정)"),
    ("TECA", "테카(병풀 4성분·진정)"), ("HEARTLEAF", "어성초(진정)"),
    ("PDRN", "PDRN(연어DNA·재생·수분)"), ("HYALURON", "히알루론산(수분)"),
    ("HYAL", "히알루론산(수분)"), ("NIACINAMIDE", "나이아신아마이드(미백·장벽)"),
    ("QUERCETIN", "퀘르세틴(항산화 플라보노이드)"), ("PROBIO", "프로바이오틱스(피부 미생물 균형)"),
    ("NON-COMED", "논코메도제닉(모공 막힘 적음)"), ("NONCOMED", "논코메도제닉(모공 막힘 적음)"),
    ("AZELAIC", "아젤라산(진정·잡티)"), ("RETINAL", "레티날(주름·턴오버)"),
    ("RETINOL", "레티놀(주름·턴오버)"), ("COLLAGEN", "콜라겐(탄력)"),
    ("PEPTIDE", "펩타이드(탄력·재생)"), ("GLUTATHIONE", "글루타치온(미백·항산화)"),
    ("TRUFFLE", "트러플(영양)"), ("TONE-UP", "톤업(피부톤 보정)"), ("TONEUP", "톤업(피부톤 보정)"),
    ("BARRIER", "피부장벽(보습 강화)"), ("LONGEVITY", "안티에이징(장기 탄력)"),
    ("SOOTHING", "진정"), ("HEALING", "힐링(진정·회복)"), ("VITA", "비타민(항산화·미백)"),
    ("SUNSCREEN", "자외선 차단"), ("SUN", "자외선 차단"), ("LAYER", "레이어링(층상 보습)"),
    ("PROBIOTICS", "프로바이오틱스(피부 미생물 균형)"), ("OIL", "오일(클렌징·영양)"),
]


def _tm_ingredients(mark: str, limit: int = 3) -> str:
    """상표명에서 알려진 성분·용어를 찾아 한국어 풀이(중복 제거, 최대 limit개)."""
    if not mark:
        return ""
    up = mark.upper()
    seen, out = set(), []
    for kw, desc in _TM_GLOSSARY:
        if kw in up and desc not in seen:
            seen.add(desc)
            out.append(desc)
        if len(out) >= limit:
            break
    return " · ".join(out)




# ══════════════════════════════════════════════════════════════════════════
# 분야 판세 — 목업 v7(scratchpad/mock/gen7.py)에서 옮겨왔다
# ══════════════════════════════════════════════════════════════════════════
# 그대로 복사하지 않았다. 목업은 독립 페이지였고 여기는 '경쟁사' 탭 안이다.
# 호스트 디자인 시스템에 맞춰 세 가지를 바꿨다:
#   ① 목업의 --gold(#fab219)는 여기서 --warning이다. 이 화면의 --gold는 블루
#      별칭(--blue #3987e5)이라 그대로 쓰면 액센트가 바뀐다. 게다가 이 색이
#      칠해지는 자리는 전부 '아직 안 끝난 것 = 주목'이라 --warning이 의미도 맞다.
#   ② box-shadow를 전부 border로 바꿨다 — 디자인 시스템 규칙(표면색+border로 깊이).
#   ③ 테마 3상태(light/dark/system) 블록을 뺐다. 이 대시보드는 다크 전용이다.
# 클래스는 전부 fl- 접두사다. 목업의 .chip·.note·.key·summary::before를 그대로
# 들여오면 같은 탭의 기존 접힘 블록(.evidence-fold)까지 같이 바뀐다.

_FIELD_LANDSCAPE_CSS = """
/* ── 분야 판세 ── */
.fl-lead{font-size:16px;line-height:1.6;color:var(--text-secondary);margin:0 0 14px;
  max-width:46em;text-wrap:balance}
.fl-lead b{color:var(--text-primary);font-weight:650}
.fl-lead u{text-decoration:none;color:var(--warning);font-weight:650}
.fl-note{margin:0 0 14px;color:var(--text-muted);font-size:13px;line-height:1.6;max-width:48em}
.fl-note b{color:var(--text-secondary);font-weight:600}
.fl-h4{margin:26px 0 5px;font-size:15px;font-weight:650;color:var(--text-primary);
  display:flex;align-items:baseline;gap:9px;flex-wrap:wrap}
.fl-h4 i{font-style:normal;font-family:var(--mono);font-size:10.5px;color:var(--warning);
  border:1px solid color-mix(in srgb,var(--warning) 40%,transparent);
  border-radius:4px;padding:1px 5px;line-height:1.5}
.fl-h4 em{font-style:normal;color:var(--text-muted);font-weight:400;font-size:12.5px}

/* 요약 4칸 */
.fl-kpis{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:1px;
  background:var(--gridline);border:1px solid var(--border);border-radius:8px;
  overflow:hidden;margin:0 0 22px}
.fl-kpi{background:var(--surface-1);padding:13px 15px 14px;display:flex;
  flex-direction:column;gap:1px}
.fl-kpi .fl-kl{font-family:var(--mono);font-size:10px;letter-spacing:.09em;
  text-transform:uppercase;color:var(--text-muted)}
.fl-kpi .fl-kn{font-size:25px;font-weight:650;letter-spacing:-.03em;line-height:1.2;
  color:var(--text-primary)}
.fl-kpi .fl-kd{font-size:11.5px;color:var(--text-muted);line-height:1.45}
.fl-kpi.fl-hot{background:color-mix(in srgb,var(--warning) 9%,var(--surface-1))}
.fl-kpi.fl-hot .fl-kn,.fl-kpi.fl-hot .fl-kl{color:var(--warning)}

/* ① 분야 순위 막대 + 옆 패널 */
.fl-stage{display:grid;grid-template-columns:minmax(0,1fr) 290px;gap:18px;align-items:start}
.fl-rank{display:flex;flex-direction:column;gap:3px}
.fl-fr{background:var(--surface-1);border:1px solid var(--border);border-radius:8px;
  padding:12px 15px 11px;display:grid;grid-template-columns:minmax(0,1fr) auto;gap:3px 14px}
.fl-fh{display:flex;align-items:baseline;gap:9px;grid-column:1}
.fl-fh b{font-size:15px;font-weight:650;color:var(--text-primary)}
.fl-fh u{text-decoration:none;margin-left:auto;font-family:var(--mono);font-size:18px;
  font-weight:600;letter-spacing:-.02em;color:var(--text-primary)}
.fl-fh u small{font-size:10.5px;color:var(--text-muted);margin-left:1px;font-weight:400}
.fl-fb{grid-column:1;display:flex;gap:2px;height:12px;margin:5px 0 0}
.fl-fb i{display:block;width:var(--w);border-radius:2px;min-width:3px}
.fl-fb .fl-s0{background:var(--warning)}
.fl-fb .fl-s1{background:color-mix(in srgb,var(--warning) 36%,var(--surface-3))}
.fl-fb .fl-s2{background:var(--surface-3);border:1px solid var(--border)}
.fl-fm{grid-column:2;grid-row:2;align-self:center;font-size:11px;color:var(--text-muted);
  white-space:nowrap;padding-left:4px;display:flex;flex-direction:column;
  align-items:flex-end;gap:1px;line-height:1.35}
.fl-fm b{font-family:var(--mono);font-size:12.5px;color:var(--warning);font-weight:600}
.fl-fc{grid-column:1 / -1;display:flex;flex-wrap:wrap;align-items:stretch;gap:5px;margin-top:9px}
.fl-tag{font-family:var(--mono);font-size:9.5px;letter-spacing:.05em;padding:1px 6px;
  border-radius:3px;color:var(--warning);
  border:1px solid color-mix(in srgb,var(--warning) 42%,transparent)}
.fl-tag.fl-cold{color:var(--text-muted);border-color:var(--baseline)}
.fl-chip{font-size:11.5px;padding:2.5px 8px;border-radius:999px;white-space:nowrap;
  background:var(--surface-2);color:var(--text-secondary);border:1px solid var(--border)}
.fl-chip.fl-c0{background:var(--warning);color:#120d02;font-weight:650;border-color:var(--warning)}
.fl-chip.fl-c1{background:color-mix(in srgb,var(--warning) 14%,var(--surface-2));
  color:var(--text-primary);
  border-color:color-mix(in srgb,var(--warning) 36%,transparent)}
.fl-csep{width:1px;align-self:stretch;background:var(--baseline);margin:1px 4px}
.fl-key{display:flex;flex-wrap:wrap;gap:7px 20px;margin:12px 0 0;font-size:11.5px;
  color:var(--text-muted)}
.fl-key span{display:inline-flex;align-items:center;gap:6px}
.fl-key i{width:16px;height:8px;border-radius:2px;background:var(--surface-3);
  border:1px solid var(--border);flex:none}
.fl-key .fl-k0{background:var(--warning);border-color:var(--warning)}
.fl-key .fl-k1{background:color-mix(in srgb,var(--warning) 36%,var(--surface-3));
  border-color:transparent}

/* 옆 패널 — 한 건 = 한 줄, 날짜는 머리줄 */
.fl-side{background:var(--surface-1);border:1px solid var(--border);border-radius:8px;
  padding:14px 15px 12px}
.fl-side h5{margin:0;font-size:13px;font-weight:650;color:var(--text-primary)}
.fl-side .fl-rng{margin:1px 0 9px;font-family:var(--mono);font-size:10px;color:var(--text-muted)}
.fl-side .fl-cnt{margin:0 0 4px;padding-bottom:10px;border-bottom:1px solid var(--border);
  font-size:12px;color:var(--text-secondary);line-height:1.5}
.fl-side .fl-cnt b{color:var(--warning);font-family:var(--mono);font-size:14px;font-weight:650}
.fl-side ul{list-style:none;margin:0;padding:0 0 8px}
.fl-side li{display:flex;align-items:baseline;gap:7px;padding:4px 0;min-width:0}
.fl-side li.fl-dh{justify-content:space-between;margin:9px 0 1px;padding:0 0 4px;
  border-bottom:1px solid var(--border);font-family:var(--mono);font-size:10px;
  letter-spacing:.05em;color:var(--text-muted)}
.fl-side li.fl-dh:first-child{margin-top:0}
.fl-side li.fl-dh em{font-style:normal;color:var(--text-secondary)}
.fl-side li b{font-size:11.5px;font-weight:650;white-space:nowrap;color:var(--text-primary)}
.fl-side .fl-wn{font-size:11px;color:var(--text-secondary);flex:1;min-width:0;
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.fl-side .fl-ws{font-style:normal;font-family:var(--mono);font-size:9.5px;
  color:var(--warning);white-space:nowrap}
.fl-side li.fl-pre{position:relative;padding-left:8px}
.fl-side li.fl-pre::before{content:"";position:absolute;left:0;top:5px;bottom:5px;width:2px;
  border-radius:2px;background:var(--warning)}
.fl-side li.fl-pre b{color:var(--warning)}
.fl-side .fl-lgd{margin:0;padding:9px 0 0;border-top:1px solid var(--border);
  font-size:10.5px;color:var(--text-muted);display:flex;align-items:center;gap:6px}
.fl-side .fl-lgd i{width:2px;height:11px;border-radius:2px;background:var(--warning);flex:none}

/* ② 발표 전 */
.fl-fasts{display:grid;grid-template-columns:repeat(auto-fit,minmax(290px,1fr));gap:12px}
.fl-fast{background:var(--surface-1);border:1px solid var(--border);
  border-left:2.5px solid var(--warning);border-radius:8px;padding:13px 15px}
.fl-fast h5{margin:0;font-size:14.5px;font-weight:650;color:var(--text-primary);
  display:flex;align-items:baseline;gap:7px}
.fl-fast h5 em{font-style:normal;font-size:11px;color:var(--text-muted);font-weight:400}
.fl-fast h5 b{margin-left:auto;font-family:var(--mono);font-size:12.5px;
  color:var(--warning);font-weight:650}
.fl-fast p{margin:2px 0 6px;font-family:var(--mono);font-size:10px;color:var(--text-muted)}
.fl-fast ul{list-style:none;margin:0;padding:0}
.fl-fast li{padding:6px 0;border-top:1px solid var(--border);font-size:12px;line-height:1.5;
  color:var(--text-secondary);display:flex;align-items:baseline;gap:7px;min-width:0}
.fl-fast li em{font-style:normal;font-family:var(--mono);font-size:10px;color:var(--warning);
  white-space:nowrap}
.fl-fast .fl-pd{font-family:var(--mono);font-size:10px;color:var(--text-muted);
  white-space:nowrap;flex:none}
.fl-fast .fl-pn{flex:1;min-width:0;word-break:break-all}
.fl-fast li.fl-more{color:var(--text-muted);font-size:11px;justify-content:center}

/* ③ 해외 커버리지 */
.fl-cov{display:flex;flex-direction:column;gap:1px;background:var(--gridline);
  border:1px solid var(--border);border-radius:8px;overflow:hidden;margin:0 0 18px}
.fl-cv{display:grid;
  grid-template-columns:60px minmax(80px,1fr) 62px 46px minmax(150px,1.1fr);
  align-items:center;gap:13px;padding:10px 14px;background:var(--surface-1);font-size:12.5px}
.fl-cv .fl-cc{font-weight:650;white-space:nowrap;color:var(--text-primary)}
.fl-cv .fl-bar{height:9px;border-radius:5px;background:var(--surface-2);overflow:hidden;
  border:1px solid var(--border)}
.fl-cv .fl-bar i{display:block;height:100%;width:var(--p);border-radius:5px;
  background:var(--warning)}
.fl-cv.fl-est .fl-bar i{background:repeating-linear-gradient(135deg,
  color-mix(in srgb,var(--warning) 52%,transparent) 0 4px,transparent 4px 9px)}
.fl-cv.fl-off .fl-bar{background:transparent;border:0;height:1px;border-radius:0;
  border-top:1px dashed var(--baseline)}
.fl-cv .fl-num{font-family:var(--mono);font-size:13.5px;text-align:right;white-space:nowrap;
  color:var(--text-primary)}
.fl-cv .fl-br{font-family:var(--mono);font-size:10.5px;color:var(--text-muted);
  text-align:right;white-space:nowrap}
.fl-cv .fl-st{font-size:11px;color:var(--text-muted);line-height:1.45}
.fl-cv.fl-ok .fl-st{color:var(--aqua);font-weight:600}
.fl-cv.fl-est .fl-num,.fl-cv.fl-est .fl-st{color:var(--warning)}
.fl-cv.fl-est .fl-st b{font-weight:700}
.fl-cv.fl-off{background:var(--page)}
.fl-cv.fl-off .fl-cc,.fl-cv.fl-off .fl-num{color:var(--text-muted);font-weight:500}

/* 연도 막대 — 나라마다 자기 트랙(한 트랙에 둘을 넣으면 합이 100%를 넘어 눌린다) */
.fl-ykey{display:flex;gap:7px 18px;flex-wrap:wrap;margin:0 0 11px;font-size:11.5px;
  color:var(--text-muted)}
.fl-ykey span{display:inline-flex;align-items:center;gap:6px}
.fl-ykey i{width:18px;height:7px;border-radius:2px;flex:none}
.fl-ykey .fl-ku{background:color-mix(in srgb,var(--warning) 55%,var(--surface-3))}
.fl-ykey .fl-kj{background:repeating-linear-gradient(135deg,
  color-mix(in srgb,var(--warning) 52%,transparent) 0 3px,transparent 3px 7px);
  border:1px solid color-mix(in srgb,var(--warning) 34%,transparent)}
.fl-yrs{display:flex;flex-direction:column;gap:9px;max-width:42em;margin:0 0 10px}
.fl-yr{display:grid;grid-template-columns:38px minmax(0,1fr) 54px;align-items:center;
  gap:0 13px}
.fl-yr .fl-yl{font-family:var(--mono);font-size:11.5px;color:var(--text-muted)}
.fl-yr .fl-yt{display:flex;flex-direction:column;gap:3px;min-width:0}
.fl-yr .fl-tk{display:block;height:7px;border-radius:2px;background:var(--surface-2)}
.fl-yr .fl-tk i{display:block;height:100%;width:var(--p);border-radius:2px}
.fl-yr .fl-tk i.fl-u{background:color-mix(in srgb,var(--warning) 55%,var(--surface-3))}
.fl-yr .fl-tk i.fl-j{background:repeating-linear-gradient(135deg,
  color-mix(in srgb,var(--warning) 52%,transparent) 0 3px,transparent 3px 7px)}
.fl-yr .fl-yn{font-family:var(--mono);font-size:11.5px;text-align:right;white-space:nowrap;
  display:flex;flex-direction:column;gap:3px;line-height:7px}
.fl-yr .fl-yn b{font-weight:600;color:var(--text-secondary)}
.fl-yr .fl-yn em{font-style:normal;color:var(--text-muted)}
.fl-yr.fl-now .fl-yl{color:var(--warning);font-weight:650}
.fl-yr.fl-now .fl-tk i.fl-u{background:var(--warning)}
.fl-yr.fl-now .fl-yn b{color:var(--warning);font-weight:650}

.fl-lost{margin:12px 0 0;width:100%;border-collapse:collapse;font-size:11.5px;max-width:48em}
.fl-lost td{padding:5px 9px;border-bottom:1px solid var(--border);color:var(--text-secondary)}
.fl-lost .fl-d{font-family:var(--mono);font-size:10.5px;color:var(--text-muted);
  white-space:nowrap;width:88px}
.fl-lost .fl-b{font-weight:650;color:var(--text-primary);white-space:nowrap;width:84px}
.fl-lost .fl-m{font-family:var(--mono);font-size:10.5px;color:var(--text-muted);
  word-break:break-all}

/* 접힘 — 전역 details를 안 건드리려고 전부 .fl- 안에서만 */
.fl-fold{border-top:1px solid var(--border);padding-top:14px;margin-top:20px}
.fl-fold>summary{cursor:pointer;font-size:13px;color:var(--text-muted);list-style:none;
  display:flex;align-items:center;gap:8px}
.fl-fold>summary::-webkit-details-marker{display:none}
.fl-fold>summary::before{content:"\\25B8";color:var(--warning);font-size:10px}
.fl-fold[open]>summary::before{content:"\\25BE"}
.fl-fold>summary:focus-visible{outline:2px solid var(--warning);outline-offset:3px;
  border-radius:3px}
.fl-all{margin-top:12px}
.fl-brow{border-bottom:1px solid var(--border)}
.fl-brow>summary{cursor:pointer;list-style:none;display:grid;
  grid-template-columns:13px 8.5em 6em 4.6em minmax(0,1fr) auto;
  align-items:baseline;gap:10px;padding:7px 9px;font-size:12.5px;color:var(--text-secondary)}
.fl-brow>summary::-webkit-details-marker{display:none}
.fl-brow>summary::before{content:"\\25B8";color:var(--text-muted);font-size:9px}
.fl-brow[open]>summary::before{content:"\\25BE";color:var(--warning)}
.fl-brow>summary:hover,.fl-brow[open]>summary{background:var(--surface-1)}
.fl-brow .fl-bn{white-space:nowrap;font-weight:650;font-size:13px;color:var(--text-primary)}
.fl-brow .fl-f{color:var(--text-secondary);white-space:nowrap}
.fl-brow .fl-sg{white-space:nowrap;font-size:11.5px;font-weight:600}
.fl-brow .fl-sg.fl-x2{color:var(--text-muted)}
.fl-brow .fl-sg.fl-x1{color:var(--text-secondary)}
.fl-brow .fl-sg.fl-x0{color:var(--warning)}
.fl-brow .fl-ev{font-family:var(--mono);font-size:10px;color:var(--text-muted)}
.fl-brow .fl-dt{font-family:var(--mono);color:var(--text-muted);font-size:10.5px;
  white-space:nowrap}
.fl-evt{width:100%;border-collapse:collapse;font-size:11.5px;margin:0 0 12px;
  background:var(--surface-1)}
.fl-evt td{padding:3px 8px;color:var(--text-secondary);vertical-align:top;border:0}
.fl-evt .fl-d{font-family:var(--mono);color:var(--text-muted);white-space:nowrap;width:86px}
.fl-evt .fl-s{font-family:var(--mono);font-size:10px;color:var(--text-muted);
  white-space:nowrap;width:48px}
.fl-evt em{font-style:normal;font-family:var(--mono);color:var(--warning);font-size:10px}
/* 제품 단위 표시 — 금색의 뜻은 화면 어디서나 '아직 안 알려짐' 하나다 */
.fl-u{font-style:normal;font-weight:650;font-size:9.5px;color:var(--warning);
  margin-left:7px;white-space:nowrap}
.fl-q{font-size:9.5px;color:var(--text-muted);margin-left:7px;white-space:nowrap}
.fl-brow .fl-ev .fl-u{margin-left:5px;font-weight:600}

.fl-foot{margin-top:20px;padding-top:14px;border-top:1px solid var(--border);
  color:var(--text-muted);font-size:11.5px;line-height:1.75}
.fl-foot b{color:var(--text-secondary);font-weight:600}
.fl-foot p{margin:0 0 8px;max-width:58em}

@media (max-width:1100px){
  .fl-stage{grid-template-columns:minmax(0,1fr)}
}
@media (max-width:760px){
  .fl-kpis{grid-template-columns:repeat(2,minmax(0,1fr))}
  .fl-fr{grid-template-columns:minmax(0,1fr)}
  .fl-fm{grid-column:1;grid-row:auto;padding-left:0;margin-top:5px}
  .fl-cv{grid-template-columns:52px minmax(0,1fr) auto;gap:6px 10px}
  .fl-cv .fl-br{display:none}
  .fl-cv .fl-st{grid-column:1 / -1;padding-left:52px}
  .fl-yr{grid-template-columns:34px minmax(0,1fr) 46px;gap:0 9px}
  /* .fl-f를 숨기면 그리드 칸이 비므로 열 수도 같이 줄인다 */
  .fl-brow>summary{grid-template-columns:13px 7.5em 4.6em minmax(0,1fr) auto;gap:8px}
  .fl-brow .fl-f{display:none}
}
"""


def _fl_josa(w: str, pair: tuple = ("은", "는")) -> str:
    """받침에 맞는 조사. 분야 이름이 바뀌어도 '마스크·패치이'가 안 되게.

    pair는 (받침 있을 때, 없을 때) — ('은','는') ('이','가') ('을','를').
    한글이 아닌 글자로 끝나면(영문·기호) 판단을 못 하므로 받침 있는 쪽을 쓴다.
    """
    c = (w or " ").strip()[-1:]
    if not c or not ("가" <= c <= "힣"):
        return pair[0]
    return pair[1] if (ord(c) - 0xAC00) % 28 == 0 else pair[0]


def _fl_eun(w: str) -> str:
    return _fl_josa(w, ("은", "는"))


def _fl_spec(spf: str, pa: str, shades: int = 1) -> str:
    """SPF·PA·색상 수를 한 줄로.

    PA는 DB에 '+' 개수(숫자 문자열)로 들어 있다. 그대로 쓰면 'SPF50+ · 4'가 돼서
    4가 뭔지 아무도 모른다. 숫자가 아니면 적힌 그대로 쓴다.
    """
    out = []
    if (spf or "").strip():
        out.append("SPF" + spf.strip())
    pa = (pa or "").strip()
    if pa:
        out.append("PA" + "+" * int(pa) if pa.isdigit() else pa)
    if shades > 1:
        out.append("%d색" % shades)
    return " · ".join(out)


def _render_field_landscape(fl: dict) -> str:
    """경쟁사 분야 판세 — 어디가 붐비고 누가 아직 안 팔고 있나.

    목업 v7의 구조를 그대로 따른다: 요약 4칸 → ① 분야 막대 + 이번 주 움직임
    → ② 발표 전 → ③ 해외 커버리지 → 전체 브랜드(접힘) → 방법·출처.

    목업에서 **뺀 것**: ③의 브랜드 칩(최근 1년 미국 출원 건수).
    바로 아래 '🪧 해외 상표 출원' 섹션의 .tm-chip이 같은 걸 이미 그린다.

    🔴 목업은 분야가 항상 5개이고 자외선차단이 항상 있는 하루치 스냅샷으로만
    돌았다. 실데이터는 매일 달라지므로 비는 경우를 전부 막는다 —
    분야 0개, 자외선차단 없음, 4곳 이상인 분야 없음, 이번 주 0건.
    """
    rows = (fl or {}).get("rows") or []
    if not rows:
        return ""

    try:
        asof = datetime.fromisoformat(fl["asof"]).date()
    except Exception:
        asof = datetime.utcnow().date()
    nb = len(rows)
    win = int(fl.get("days") or 60)

    # ── 분야로 묶기 ───────────────────────────────────────────────────────
    order = {"판매 중": 2, "발표함": 1, "발표 전": 0}
    bucket = defaultdict(list)
    for r in rows:
        bucket[r.get("g") or "기타"].append(r)

    fields = []
    for cat, rs in sorted(bucket.items(), key=lambda x: (-len(x[1]), x[0])):
        rs.sort(key=lambda r: (order.get(r["stage"], 0), r.get("days", 0)))
        pre = [r for r in rs if r["stage"] == "발표 전"]
        ann = [r for r in rs if r["stage"] == "발표함"]
        sold = [r for r in rs if r["stage"] == "판매 중"]
        fields.append({"cat": cat, "rs": rs, "n": len(rs), "pre": pre, "ann": ann,
                       "sold": sold, "open": len(pre) + len(ann)})
    if not fields:
        return ""

    nmax = max(f["n"] for f in fields)      # 막대 길이 기준 — 칸마다 다르면 비교 불가
    top = fields[0]

    # ── 제품 단위: 아직 기사에 이름이 안 나온 제품 ────────────────────────
    # 브랜드 단계('발표 전')와 **다른 축**이다. 브랜드가 A제품 보도자료를 내면
    # 아직 아무도 모르는 B제품까지 '발표함'이 된다. 실측으로 브랜드 단계
    # '발표 전'은 0곳인데 안 알려진 제품은 100개였다. 숨어 있던 쪽이 이쪽이다.
    untold = []
    for r in rows:
        ps = sorted((p for p in r["prods"] if p.get("told") is False),
                    key=lambda p: p["date"], reverse=True)
        if ps:
            untold.append((r, ps))
    # 최근에 신고한 브랜드가 먼저. 같은 날이면 많이 쌓인 쪽이 먼저.
    untold.sort(key=lambda x: (x[1][0]["date"], len(x[1])), reverse=True)
    n_untold = sum(len(ps) for _r, ps in untold)
    n_unknown = sum(1 for r in rows for p in r["prods"] if p.get("told") is None)
    untold_keys = {(r["ko"], p["name"]) for r, ps in untold for p in ps}
    untold_by_field = Counter()
    for r, ps in untold:
        untold_by_field[r.get("g") or "기타"] += len(ps)
    # 규모가 있으면서 가장 조용한 칸. 2곳짜리 칸은 비교 대상이 못 된다(1/2도 50%다).
    cold = min((f for f in fields if f["n"] >= 4),
               key=lambda f: (f["open"] / f["n"], -f["n"]), default=None)

    # ── 이번 주 움직임 ────────────────────────────────────────────────────
    wk_from = asof - timedelta(days=7)
    week = []
    for r in rows:
        for p in r["prods"]:
            try:
                d = datetime.fromisoformat(p["date"]).date()
            except Exception:
                continue
            if wk_from <= d <= asof:
                week.append({"date": p["date"], "ko": r["ko"], "g": r.get("g") or "",
                             "name": p["name"], "spf": p.get("spf", ""),
                             "pa": p.get("pa", ""), "shades": p.get("shades", 1),
                             # 금색 줄은 '이 제품이 아직 기사에 안 나왔다'는 뜻이다.
                             # 화면 어디서나 금색의 뜻을 하나로 맞춘다.
                             "pre": p.get("told") is False})
    week.sort(key=lambda x: (x["date"], x["ko"]), reverse=True)
    wk_by = Counter(w["g"] for w in week)
    wk_top = wk_by.most_common(1)[0] if wk_by else ("", 0)

    # ── 해외 ──────────────────────────────────────────────────────────────
    intl = (fl or {}).get("intl") or {}
    us, jp = intl.get("us") or {}, intl.get("jp") or {}
    us_n = sum(len(v) for v in us.values())
    jp_n = sum(len(v) for v in jp.values())
    us_year = Counter(d[:4] for v in us.values() for _m, d, _e in v)
    jp_year = Counter(d[:4] for v in jp.values() for _m, d, _e in v)
    years = [str(y) for y in range(asof.year - 4, asof.year + 1)]
    ymax = max([max(us_year[y], jp_year[y]) for y in years] or [0]) or 1
    cur_us = us_year[str(asof.year)]
    # 🔴 '역대 최다'는 계산해서 적는다. 목업은 이 문장을 **고정 문자열로** 박아뒀다 —
    # 그때 우연히 참이었을 뿐, 내년에 덜 나오면 화면이 거짓말을 한다.
    peak = bool(us_year) and cur_us >= max(us_year.values()) and cur_us > 0
    jp_raw = (intl.get("raw") or {}).get("JP", 0)
    jp_blank = (intl.get("blank") or {}).get("JP", 0)
    us_raw = (intl.get("raw") or {}).get("US", 0)
    us_blank = (intl.get("blank") or {}).get("US", 0)

    # ══ 조각 ══════════════════════════════════════════════════════════════
    def chips(f):
        """단계가 바뀌는 자리에 칸막이. 순서가 있다는 걸 보이게 한다."""
        out = []
        for cls, rs in (("fl-c0", f["pre"]), ("fl-c1", f["ann"]), ("fl-c2", f["sold"])):
            if not rs:
                continue
            if out:
                out.append('<span class="fl-csep" aria-hidden="true"></span>')
            out += ['<span class="fl-chip %s">%s</span>' % (cls, _esc(r["ko"]))
                    for r in rs]
        return "".join(out)

    kpi = [("경쟁사", "%d곳" % nb, "%d개 분야로 나뉩니다" % len(fields), ""),
           ("최근 7일 신고", "%d건" % len(week),
            ("%s%s %d건으로 가장 많습니다"
             % (wk_top[0], _fl_josa(wk_top[0], ("이", "가")), wk_top[1]))
            if wk_top[1] else "이번 주는 새 신고가 없습니다", ""),
           ("안 알려진 제품", "%d개" % n_untold,
            ("%d곳에 걸쳐 있습니다" % len(untold)) if untold
            else "지금은 없습니다 — 신고된 제품이 모두 기사에 나왔습니다",
            "fl-hot" if untold else ""),
           ("미국 상표 %d년" % asof.year, "%d건" % cur_us,
            "역대 최다입니다" if peak else "직전 해 %d건" % us_year[str(asof.year - 1)], "")]
    kpis = "".join(
        '<div class="fl-kpi %s"><span class="fl-kl">%s</span>'
        '<b class="fl-kn">%s</b><span class="fl-kd">%s</span></div>'
        % (k, _esc(l), _esc(n), _esc(d)) for l, n, d, k in kpi)

    bars = []
    for f in fields:
        tag = ""
        if f is top:
            tag = '<span class="fl-tag">가장 많다</span>'
        elif cold is not None and f is cold:
            tag = '<span class="fl-tag fl-cold">가장 조용하다</span>'
        segs = "".join(
            '<i class="%s" style="--w:%.4f%%" title="%s %d곳"></i>'
            % (cls, len(rs) / nmax * 100, nm, len(rs))
            for cls, rs, nm in (("fl-s0", f["pre"], "발표 전"),
                                ("fl-s1", f["ann"], "발표함"),
                                ("fl-s2", f["sold"], "판매 중")) if rs)
        bars.append(
            '<div class="fl-fr"><div class="fl-fh"><b>%s</b>%s'
            '<u>%d<small>곳</small></u></div><div class="fl-fb">%s</div>'
            '<div class="fl-fm">아직 안 파는 곳 <b>%d</b>'
            '<span>안 알려진 제품 <b>%d</b></span></div>'
            '<div class="fl-fc">%s</div></div>'
            % (_esc(f["cat"]), tag, f["n"], segs, f["open"],
               untold_by_field.get(f["cat"], 0), chips(f)))

    _DOW = "월화수목금토일"
    wk_rows, _cur = [], None
    for w in week:
        if w["date"] != _cur:
            _cur = w["date"]
            d = datetime.fromisoformat(_cur).date()
            wk_rows.append('<li class="fl-dh"><span>%s (%s)</span><em>%d건</em></li>'
                           % (d.strftime("%m/%d"), _DOW[d.weekday()],
                              sum(1 for x in week if x["date"] == _cur)))
        sp = _fl_spec(w["spf"], w["pa"], w["shades"])
        wk_rows.append(
            '<li%s title="%s"><b>%s</b><span class="fl-wn">%s</span>%s</li>'
            % (' class="fl-pre"' if w["pre"] else "",
               _esc("%s · %s" % (w["ko"], w["name"])), _esc(w["ko"]), _esc(w["name"]),
               ('<em class="fl-ws">%s</em>' % _esc(sp)) if sp else ""))
    if not wk_rows:
        wk_rows.append('<li class="fl-dh"><span>최근 7일 신고 없음</span></li>')

    # ② 카드 — 브랜드 하나가 카드 하나다. 제품이 100개쯤 되므로 브랜드로
    # 묶지 않으면 그냥 긴 목록이 된다. 카드마다 6개까지만 펴고 나머지는 센다.
    _SHOW = 6
    fast = []
    for r, ps in untold:
        li = []
        for p in ps[:_SHOW]:
            sp = _fl_spec(p.get("spf"), p.get("pa"), p.get("shades", 1))
            li.append('<li><span class="fl-pd">%s</span>'
                      '<span class="fl-pn">%s</span>%s</li>'
                      % (_esc(p["date"][5:].replace("-", "/")), _esc(p["name"]),
                         ('<em>%s</em>' % _esc(sp)) if sp else ""))
        if len(ps) > _SHOW:
            li.append('<li class="fl-more">외 %d개 — 전체는 아래 표에</li>'
                      % (len(ps) - _SHOW))
        # '12개 중 12개'는 읽는 사람을 멈춰 세운다. 전부면 전부라고 쓴다.
        npd = r.get("n_prod", len(r["prods"]))
        scope = ("신고한 제품 전부" if len(ps) >= npd else "신고한 제품 %d개 중" % npd)
        fast.append(
            '<div class="fl-fast"><h5>%s<em>%s</em><b>%d개</b></h5>'
            '<p>가장 최근 신고 %s · %s</p><ul>%s</ul></div>'
            % (_esc(r["ko"]), _esc(r.get("g") or ""), len(ps),
               _esc(ps[0]["date"]), scope, "".join(li)))

    cov_spec = [
        ("미국", "fl-ok", 100 if us_n else 0, "%d건" % us_n, "%d곳" % len(us),
         "출원인 이름까지 확인됨"),
        ("일본", "fl-est", round(jp_n / max(us_n, 1) * 100), "%d건" % jp_n,
         "%d곳" % len(jp), "출원인 칸이 비어 상표명으로 <b>추정</b>"),
        ("유럽", "fl-off", 0, "—", "", "수집 경로 없음"),
        ("중국", "fl-off", 0, "—", "", "수집 경로 없음 — API가 지원 안 함"),
        ("동남아", "fl-off", 0, "—", "", "수집 경로 없음 — API가 지원 안 함"),
    ]
    cov = "".join(
        '<div class="fl-cv %s"><span class="fl-cc">%s</span>'
        '<span class="fl-bar"><i style="--p:%d%%"></i></span>'
        '<b class="fl-num">%s</b><span class="fl-br">%s</span>'
        '<span class="fl-st">%s</span></div>'
        % (k, _esc(c), min(p, 100), _esc(n), _esc(b), st)
        for c, k, p, n, b, st in cov_spec)

    ybars = "".join(
        '<div class="fl-yr%s"><span class="fl-yl">%s</span><span class="fl-yt">'
        '<span class="fl-tk" title="미국 %d건"><i class="fl-u" style="--p:%.1f%%"></i></span>'
        '<span class="fl-tk" title="일본 %d건(추정)"><i class="fl-j" style="--p:%.1f%%"></i></span>'
        '</span><span class="fl-yn"><b>%d</b><em>%d</em></span></div>'
        % (" fl-now" if y == str(asof.year) else "", y,
           us_year[y], us_year[y] / ymax * 100,
           jp_year[y], jp_year[y] / ymax * 100, us_year[y], jp_year[y])
        for y in years)

    jp_recent = sorted(((k, m, d) for k, v in jp.items() for m, d, _e in v),
                       key=lambda x: x[2], reverse=True)[:6]
    jlost = "".join(
        '<tr><td class="fl-d">%s</td><td class="fl-b">%s</td>'
        '<td class="fl-m">%s</td></tr>' % (_esc(d), _esc(k), _esc(m))
        for k, m, d in jp_recent)

    trows = []
    for r in sorted(rows, key=lambda r: (order.get(r["stage"], 0), r.get("days", 0))):
        ev = []
        # 전체 표는 '외 N개'의 행선지다. 신고는 전부 싣고, 안 알려진 건 표시한다.
        for p in sorted(r["prods"], key=lambda p: p["date"], reverse=True):
            mark = ('<b class="fl-u">안 알려짐</b>' if p.get("told") is False
                    else ('<span class="fl-q">판정 불가</span>'
                          if p.get("told") is None else ""))
            ev.append('<tr><td class="fl-d">%s</td><td class="fl-s">신고</td>'
                      '<td>%s<em>%s</em>%s</td></tr>'
                      % (_esc(p["date"]), _esc(p["name"]),
                         _esc(_fl_spec(p.get("spf"), p.get("pa"), p.get("shades", 1))),
                         mark))
        for m in (r.get("marks") or [])[:2]:
            ev.append('<tr><td class="fl-d">%s</td><td class="fl-s">%s상표</td>'
                      '<td>%s</td></tr>'
                      % (_esc(m["date"]), _esc(m["country"]), _esc(m["mark"])))
        for n in (r.get("news") or [])[:2]:
            ev.append('<tr><td class="fl-d">%s</td><td class="fl-s">기사</td>'
                      '<td>%s</td></tr>' % (_esc(n["date"]), _esc(n["title"][:74])))
        nev = len(r["prods"]) + len(r.get("marks") or []) + len(r.get("news") or [])
        nu = r.get("n_untold", 0)
        utag = ('<i class="fl-u">· 안 알려진 제품 %d</i>' % nu) if nu else ""
        trows.append(
            '<details class="fl-brow"><summary><b class="fl-bn">%s</b>'
            '<span class="fl-f">%s</span><span class="fl-sg %s">%s</span>'
            '<span class="fl-ev">근거 %d%s</span>'
            '<time class="fl-dt">%s</time></summary>'
            '<table class="fl-evt"><tbody>%s</tbody></table></details>'
            % (_esc(r["ko"]), _esc(r.get("g") or ""),
               {"판매 중": "fl-x2", "발표함": "fl-x1"}.get(r["stage"], "fl-x0"),
               _esc(r["stage"]), nev, utag, _esc(r["last"]), "".join(ev)))

    # 자외선차단은 늘 있는 게 아니다 — 없으면 그 각주만 뺀다.
    uv = next((f for f in fields if f["cat"] == "자외선차단"), None)
    uv_foot = ""
    if uv:
        uv_items = [p for r in uv["rs"] for p in r["prods"] if (p.get("spf") or "").strip()]
        uv50 = sum(1 for p in uv_items if (p.get("spf") or "").startswith("50"))
        if uv_items:
            uv_foot = ('<p><b>자외선차단 숫자</b> — SPF 값이 적혀 있으면 이름과 상관없이 '
                       '자외선차단으로 넣습니다. 이름만 보면 밤·기타인데 SPF50+로 신고된 '
                       '제품이 있기 때문입니다. 신고된 자외선차단 제품 %d개 중 '
                       '%d개가 SPF50+입니다.</p>' % (len(uv_items), uv50))

    # 본문에 쓸 예시는 **고르는 게 아니라 계산한다.** 기사가 가장 많이 났는데도
    # 신고 제품이 하나도 기사에 안 나온 브랜드 — 그게 이 섹션이 필요한 이유다.
    _eg = ""
    _cand = [(r, ps) for r, ps in untold
             if r.get("n_news", 0) >= 5 and len(ps) == r.get("n_prod", 0)]
    if _cand:
        _r, _ps = max(_cand, key=lambda x: x[0].get("n_news", 0))
        _eg = (' 실제로 <b>%s</b>는 최근 %d일 신제품 기사가 <b>%d건</b>이나 났는데, '
               '식약처에 신고한 제품 %d개는 <b>하나도</b> 그 기사에 안 나옵니다.'
               % (_esc(_r["ko"]), win, _r["n_news"], len(_ps)))

    # 판정을 못 한 제품이 있으면 숨기지 않고 적는다. 안 보이면 없는 것이나 같다.
    _unknown_note = ""
    if n_unknown:
        _unknown_note = ('<p class="fl-note">제품 <b>%d개</b>는 이름에서 브랜드를 뺀 '
                         '고유 부분이 너무 짧아(4자 미만) <b>판정하지 않았습니다.</b> '
                         '위 숫자에 안 들어 있습니다.</p>' % n_unknown)

    cold_line = ""
    if cold is not None and cold is not top:
        cold_line = (' %s%s %d곳이나 들어왔는데 아직 안 파는 곳이 %d곳뿐이라 '
                     '이미 자리가 잡힌 시장입니다.'
                     % (_esc(cold["cat"]), _fl_eun(cold["cat"]), cold["n"], cold["open"]))

    return f"""
<p class="fl-lead">지금 가장 붐비는 곳은 <u>{_esc(top['cat'])}</u>입니다.
   {top['n']}곳이 들어와 있고, 그중 <b>{top['open']}곳은 아직 안 팔고 있습니다.</b>{cold_line}</p>

<div class="fl-kpis">{kpis}</div>

<h4 class="fl-h4"><i>1</i>어디가 붐비나<em>분야 {len(fields)}개 · 브랜드 {nb}곳</em></h4>
<p class="fl-note">막대가 길수록 그 분야에 들어온 브랜드가 많고,
   <b>노란 쪽이 아직 안 끝난 싸움</b>입니다. 브랜드는 <b>제품을 가장 많이 낸 분야
   하나</b>에만 넣었습니다 — 그래야 막대를 다 더해서 {nb}곳이 됩니다.
   칩은 왼쪽부터 <b>발표 전 → 발표함 → 판매 중</b> 순이고(칸막이로 구분),
   같은 묶음 안에서는 <b>최근에 움직인 곳이 앞</b>입니다.</p>
<div class="fl-stage">
  <div>
    <div class="fl-rank">{"".join(bars)}</div>
    <p class="fl-key">
      <span><i class="fl-k0"></i>발표 전 — 신고만 했고 기사도 랭킹도 없음</span>
      <span><i class="fl-k1"></i>발표함 — 기사는 났는데 아직 랭킹 없음</span>
      <span><i></i>판매 중 — 리테일 랭킹에 잡힘</span>
    </p>
  </div>
  <aside class="fl-side">
    <h5>이번 주 움직임</h5>
    <p class="fl-rng">{wk_from.strftime('%m/%d')} – {asof.strftime('%m/%d')} · 식약처 신고</p>
    <p class="fl-cnt"><b>{len(week)}</b>건이 새로 신고됐습니다.</p>
    <ul>{"".join(wk_rows)}</ul>
    <p class="fl-lgd"><i></i>금색 줄 = 아직 기사에 이름이 안 나온 제품 ·
       전체 이름은 아래 표에</p>
  </aside>
</div>

<h4 class="fl-h4"><i>2</i>아직 안 알려진 제품<em>제품 {n_untold}개 · 브랜드 {len(untold)}곳</em></h4>
<p class="fl-note">식약처 문서에는 <b>제품 이름과 규격이 이미 적혀 있는데</b>, 그 제품을
   이름으로 언급한 기사가 아직 없는 것들입니다. 옆 패널의 <b>금색 줄</b>과 같은 뜻입니다.
   <b>브랜드 단위로 보면 안 보입니다</b> — 한 브랜드가 A제품 보도자료를 내면 아직
   아무도 모르는 B제품까지 '발표함'으로 묶이기 때문입니다.{_eg}</p>
<div class="fl-fasts">{"".join(fast) or '<p class="fl-note">지금은 없습니다 — 신고된 제품이 모두 기사에 이름이 나왔습니다.</p>'}</div>
{_unknown_note}

<h4 class="fl-h4"><i>3</i>해외는 어디로 가나<em>상표 출원 · 경쟁사 {nb}곳 기준</em></h4>
<p class="fl-note">나라마다 <b>볼 수 있는 정도가 다릅니다.</b> 그래서 건수만 적지 않고
   그 나라를 얼마나 보고 있는지를 같이 적었습니다 — <b>0건과 "안 봤다"는 다릅니다.</b></p>
<div class="fl-cov">{cov}</div>
<p class="fl-note">해마다 <b>미국 막대 위, 일본 막대 아래</b>로 나란히 놓았습니다.
   두 막대는 각자의 칸에서 자라므로 길이를 바로 비교하실 수 있습니다.</p>
<p class="fl-ykey"><span><i class="fl-ku"></i>미국 — 출원인 확인됨</span>
   <span><i class="fl-kj"></i>일본 — 상표명으로 추정</span></p>
<div class="fl-yrs">{ybars}</div>
<details class="fl-fold"><summary>일본 {jp_n}건은 왜 '추정'인가</summary>
  <p class="fl-note" style="margin-top:12px">KIPRIS 해외상표 API가
     <b>일본 건에는 출원인 이름을 거의 안 줍니다</b> — {jp_raw}건 중 <b>{jp_blank}건</b>이
     빈칸입니다(미국은 {us_raw}건 중 {us_blank}건). "출원인이 그 브랜드 운영사인가"로
     판정하던 규칙에서는 이름이 없으면 전부 남의 것으로 떨어져, 화면에
     <b>일본 0건</b>으로 떠 있었습니다. 0건이 아니라 판정 불가였습니다.</p>
  <p class="fl-note">지금은 출원인이 비었을 때만 <b>상표명이 브랜드 이름으로
     시작하는지</b>로 대신 봅니다. '정확히 같은 것'만 보는 브랜드도 따로 있습니다 —
     어뮤즈가 'AMUSEMENT PARK'를, GlowM이 'GLOW MANSION'을 물고 들어왔기 때문입니다.</p>
  <table class="fl-lost"><tbody>{jlost}</tbody></table>
</details>

<details class="fl-fold"><summary>브랜드 {nb}곳 전체 보기 — 줄을 누르면 그 브랜드의 근거가 열립니다</summary>
  <div class="fl-all">{"".join(trows)}</div>
</details>

<div class="fl-foot">
  <p><b>단계는 코드가 정합니다</b> — 리테일 랭킹에 잡히면 '판매 중', 최근 {win}일
     신제품 기사가 있으면 '발표함', 식약처 신고만 있으면 '발표 전'입니다.
     문장이 아니라 규칙이고, 각 줄의 근거는 위 전체 보기에서 확인하실 수 있습니다.</p>
  <p><b>분야를 묶은 이유</b> — 잘게 쪼개면 2곳짜리 칸이 여럿 생겨 비교가 안 됩니다.
     소비자가 같은 자리에서 고르는 것끼리 묶었습니다 — 마스크팩과 패치는 붙이는 것,
     토너·크림·클렌징은 바르는 기초입니다.</p>
  {uv_foot}
  <p><b>출처</b> — 식약처 기능성화장품 보고품목(공공데이터포털, 최근 {win}일) ·
     KIPRIS 해외상표(US·JP, 마지막 수집 {_esc(intl.get('fetched') or '—')}) ·
     뉴스 RSS·네이버 · 올리브영 등 리테일 랭킹. 색상 변형은 묶어서 제품 1건으로 셉니다.
     <b>유럽·중국·동남아는 수집 경로가 없어 0건이 아니라 미수집입니다.</b></p>
</div>
"""


def _render_trademark(sig: dict) -> str:
    """해외 상표 출원 선행신호 — 최근 자기출원(화장품) 피드 + 브랜드 요약."""
    def _tbko(b):
        v = BRAND_KO_NAMES.get(b)
        return (v[0] if isinstance(v, list) and v else (v or b))
    feed = (sig or {}).get("feed") or []
    brands = (sig or {}).get("brands") or []
    intent = (sig or {}).get("intent") or []
    # next_bet까지 봐야 한다. 해외 피드가 비는 날에도 국내 신호만으로 결론이
    # 서는데, 여기서 먼저 빠져나가면 그 결론이 통째로 사라진다.
    if not feed and not brands and not intent and not (sig or {}).get("next_bet"):
        return ('<p class="no-data">상표 데이터 없음 '
                '(KIPRIS 수집 전 · 해외 매월 4일 · 국내 매주 월요일 갱신)</p>')

    # ── 무엇을 만들려 하는가(국내 출원 + 지정상품) ──────────────────────────
    # 지정상품은 출원인이 '이 상표를 어떤 상품에 쓰겠다'고 직접 적은 문서다.
    # 9·10·11류가 보이면 하던 일과 다른 일 — 디바이스 진입이라 먼저 띄운다.
    _CLS = {3: "화장품", 5: "의약·기능성", 9: "전자기기", 10: "의료기기",
            11: "가전·LED", 21: "미용도구", 35: "판매·유통", 44: "미용·의료서비스"}
    intent_rows = []
    for b in sorted(intent, key=lambda x: (not x.get("device"), -(x.get("filings") or 0)))[:12]:
        if not b.get("goods_count"):
            continue
        tags = "".join(
            f'<span class="in-cls{" in-dev" if c in (9, 10, 11) else ""}">{c}류 {_CLS.get(c, "")}</span>'
            for c in (b.get("classes") or [])[:6])
        goods = (b.get("goods_lines") or [""])[0]
        goods = goods[:150] + ("…" if len(goods) > 150 else "")
        intent_rows.append(
            f'<div class="in-row{" in-row-dev" if b.get("device") else ""}">'
            f'<div class="in-head">{"🔧 " if b.get("device") else ""}'
            f'<b>{_esc(_tbko(b["brand"]))}</b>'
            f'<span class="in-n">출원 {b["filings"]}건 · 지정상품 {b["goods_count"]}종 · '
            f'최근 {_esc(b.get("latest") or "")}</span></div>'
            f'<div class="in-tags">{tags}</div>'
            f'<div class="in-goods">{_esc(goods)}</div></div>')
    intent_html = (
        '<div class="in-wrap"><div class="in-h">🧭 무엇을 만들려 하는가 — 국내 상표 지정상품</div>'
        '<div class="in-sub">출원인이 직접 <b>“이 상표를 어떤 상품에 쓰겠다”</b>고 적은 문서입니다. '
        '추측이 아닙니다. <b>9·10·11류</b>가 보이면 디바이스 진입 신호입니다.</div>'
        + "".join(intent_rows) + '</div>') if intent_rows else ""

    # 브랜드 요약 칩 (최근 출원 많은 순)
    chips = []
    for b in brands[:10]:
        if not b["recent"]:
            continue
        flag = COUNTRY_FLAGS.get(b["country"], "🌐")
        chips.append(
            f'<span class="tm-chip"><span class="tm-chip-flag">{flag}</span>'
            f'<b>{_esc(_tbko(b["brand"]))}</b> <span class="tm-chip-n">최근 {b["recent"]}건</span></span>'
        )
    chips_html = f'<div class="tm-chips">{"".join(chips)}</div>' if chips else ""

    # AI 의미 유추(판독) — 상표 조합이 시사하는 방향.
    # 근거와 확신도를 같이 보여준다. 근거 없이 그럴듯한 한 줄만 띄우면 받는 사람이
    # 실측인지 추측인지 구분할 수 없다 — 실제로 틀린 판독이 단정적으로 나갔었다.
    reads = (sig or {}).get("reads") or {}
    full = (sig or {}).get("reads_full") or {}
    nb = (sig or {}).get("next_bet") or {}
    acts = nb.get("actions") or {}
    _CONF = {"high": ("확실", "tm-conf-hi"), "medium": ("추정", "tm-conf-mid")}
    read_rows, unsure, routine = [], [], []
    # 판독 대상은 '해외 피드 브랜드'만이 아니다. 국내에만 출원한 브랜드를 빼면
    # 국내 신호밖에 없는 곳(b.plain의 10류 의료기기 9종)이 화면에서 사라진다.
    _iter, _seen_b = [(b["brand"], b.get("country")) for b in brands], {b["brand"] for b in brands}
    for bn in list(reads) + list(full):
        if bn not in _seen_b:
            _seen_b.add(bn)
            _iter.append((bn, "KR"))
    for bn, _cc in _iter:
        rd = reads.get(bn)
        info = full.get(bn) or {}
        if not rd:
            # '평소와 같음'과 '확인 필요'는 다른 말이다 — 전자는 봤는데 특별한 게
            # 없다는 뜻이고, 후자는 아예 못 봤다는 뜻이다. 섞으면 뭘 모르는지 가려진다.
            if info.get("routine"):
                routine.append((bn, info))
            elif info.get("needs_check"):
                unsure.append((bn, info))
            continue
        flag = COUNTRY_FLAGS.get(_cc, "🌐")
        lab, cls = _CONF.get(info.get("confidence") or "", ("", ""))
        badge = f'<span class="tm-conf {cls}">{lab}</span>' if lab else ""
        basis = info.get("basis") or info.get("basis_kind") or ""
        basis_html = f'<span class="tm-basis">근거: {_esc(basis[:60])}</span>' if basis else ""
        # '뭘 만들려 하나'에서 끊으면 받는 사람이 "그래서?"를 스스로 메워야 한다.
        act = acts.get(bn)
        act_html = (f'<div class="tm-act"><span class="tm-act-k">→ 우리는</span>'
                    f'{_esc(act)}</div>') if act else ""
        read_rows.append(
            f'<div class="tm-read"><span class="tm-read-brand">{flag} {_esc(_tbko(bn))}</span>'
            f'<span class="tm-read-txt">{badge}{_esc(rd)}{basis_html}{act_html}</span></div>')
    # 모르는 건 조용히 빼지 않는다 — 안 보이면 없는 것이나 마찬가지다.
    if unsure:
        items = []
        for bn, info in unsure[:10]:
            why = info.get("basis_kind") or "근거 없음"
            uk = ", ".join((info.get("unknown") or [])[:4])
            items.append(f'<span class="tm-unsure-i"><b>{_esc(_tbko(bn))}</b> '
                         f'{_esc(why)}{(" · " + _esc(uk)) if uk else ""}</span>')
        read_rows.append(
            f'<div class="tm-unsure"><b>❓ 확인 필요</b> — 근거를 못 찾아 판독하지 않았습니다'
            f'<div class="tm-unsure-l">{"".join(items)}</div></div>')
    if routine:
        names = " · ".join(_esc(_tbko(bn)) for bn, _ in routine[:14])
        read_rows.append(
            f'<div class="tm-unsure tm-routine"><b>· 평소와 같음 {len(routine)}곳</b> — '
            f'늘 내던 일반 화장품·판매업 출원만 있었습니다'
            f'<div class="tm-unsure-l"><span class="tm-unsure-i">{names}</span></div></div>')
    reads_html = (f'<div class="tm-reads"><div class="tm-reads-h">🔮 상표 판독 — 평소와 다른 움직임</div>'
                  f'{"".join(read_rows)}</div>') if read_rows else ""

    # ── 다음 먹거리 — 한 곳이 아니라 **여러 곳이 같은 쪽으로** 움직일 때가 신호다.
    # 분모(수집이 끝난 브랜드 수)를 반드시 같이 적는다. 국내 상표는 아직 전수
    # 수집 중이라 '7곳'만 쓰면 전체 58곳 중 7곳으로 읽힌다.
    nb_html = ""
    conv = nb.get("converge") or {}
    bet = nb.get("bet") or {}
    if conv.get("axes"):
        ncol = conv.get("n_collected") or 0
        ax_rows = []
        for a in conv["axes"]:
            if a["n"] < 1:
                continue
            hot = " nb-hot" if a["n"] >= 3 else ""
            bs = " · ".join(_esc(_tbko(x)) for x in a["brands"])
            # 디바이스 축만 드릴인을 건다. 다른 축은 경쟁사 탭에 대응하는
            # 필터가 없어서 눌러도 갈 곳이 없다 — 눌리는 것처럼 보이게만
            # 해두면 누른 사람이 고장으로 읽는다.
            _drill = a.get("key") == "device"
            _open = ((''' class="nb-ax%s nb-drill" role="button" tabindex="0"'''
                      ''' onclick="nbToDevice()"'''
                      ''' onkeydown="if(event.key==='Enter')nbToDevice()"''')
                     % hot) if _drill else f' class="nb-ax{hot}"'
            _cue = ('<span class="nb-go">경쟁사에서 디바이스만 보기 ›</span>'
                    if _drill else '')
            ax_rows.append(
                f'<div{_open}><div class="nb-axh"><b>{_esc(a["name"])}</b>'
                f'<span class="nb-cnt">{ncol}곳 중 <b>{a["n"]}곳</b></span>'
                f'<span class="nb-cls">{_esc(" · ".join(str(c) + "류" for c in a["classes"]))}</span>'
                f'{_cue}</div>'
                f'<div class="nb-axb">{bs}</div>'
                f'<div class="nb-axd">{_esc(a["desc"])}</div></div>')
        watch = "".join(f'<span class="nb-w">{_esc(w)}</span>' for w in (bet.get("watch") or []))
        nb_html = (
            '<div class="nb-wrap"><div class="nb-h">🎯 다음 먹거리 — 경쟁사들이 어디로 몰리나</div>'
            + (f'<div class="nb-head">{_esc(bet["headline"])}</div>' if bet.get("headline") else "")
            + (f'<div class="nb-body">{_esc(bet["body"])}</div>' if bet.get("body") else "")
            + (f'<div class="nb-watchl"><b>지금 확인해볼 것</b>{watch}</div>' if watch else "")
            + "".join(ax_rows)
            + f'<div class="nb-note">※ 류(類)는 특허청 상품분류입니다. '
              f'<b>3류(화장품)·35류(판매업)는 뺐습니다</b> — 화장품 회사면 다 내는 것이라 '
              f'방향을 말해주지 않습니다. 분모 <b>{ncol}곳</b>은 국내 상표 수집이 '
              f'<b>끝난</b> 브랜드 수입니다(전수 수집 진행 중이라 매일 늘어납니다).</div>'
            '</div>')

    # 최근 출원 피드
    rows = []
    for f in feed:
        flag = COUNTRY_FLAGS.get(f["country"], "🌐")
        ingr = _tm_ingredients(f["mark"] or "")
        ingr_html = f'<span class="tm-ingr">💊 {_esc(ingr)}</span>' if ingr else ""
        rows.append(
            f'<div class="tm-row">'
            f'<span class="tm-date">{_esc(f["date"])}</span>'
            f'<span class="tm-flag">{flag}</span>'
            f'<span class="tm-brand">{_esc(_tbko(f["brand"]))}</span>'
            f'<span class="tm-mark">{_esc(f["mark"] or "")}{ingr_html}</span>'
            f'</div>'
        )
    return (nb_html + intent_html + chips_html + reads_html
            + '<div class="tm-list">' + "".join(rows) + '</div>')


def _yoy_badge_color(yoy) -> str:
    if yoy is None:
        return "var(--lo)"
    return "var(--good)" if yoy >= 15 else ("var(--critical)" if yoy <= -10 else "var(--mid)")



def _briefing_md_to_html(text: str) -> str:
    """브리핑 마크다운-라이트(### 헤더 / - 불릿 / *굵게*) → HTML."""
    import re as _re
    out, in_ul = [], False
    for raw in (text or "").split("\n"):
        ln = raw.rstrip()
        s = ln.strip()
        if not s:
            continue
        s_html = _esc(s)
        # *굵게* → <strong> (별표 한 쌍)
        s_html = _re.sub(r"\*([^*]+)\*", r"<strong>\1</strong>", s_html)
        if s.startswith("### "):
            if in_ul:
                out.append("</ul>"); in_ul = False
            out.append(f'<h4 class="bfa-h">{s_html[4:].strip()}</h4>')
        elif s.startswith(("- ", "•")):
            if not in_ul:
                out.append('<ul class="bfa-ul">'); in_ul = True
            item = s_html.lstrip("-• ").strip()
            out.append(f"<li>{item}</li>")
        else:
            if in_ul:
                out.append("</ul>"); in_ul = False
            # 들여쓴 분석 줄(→) 등
            out.append(f'<p class="bfa-p">{s_html}</p>')
    if in_ul:
        out.append("</ul>")
    return "".join(out)


def _render_briefing_archive(briefings: list) -> str:
    """브리핑 아카이브 — 날짜별 주간/일간 리포트 목록(클릭 시 펼침)."""
    if not briefings:
        return ""
    KIND = {"weekly": ("주간", "bfa-weekly"), "daily": ("일간", "bfa-daily")}
    items = []
    for b in briefings:
        kko, kcls = KIND.get(b["kind"], (b["kind"], "bfa-daily"))
        gen = (b.get("generated_at") or "")[:10]
        period = ""
        if b.get("period_from") and b.get("period_to"):
            period = f'{b["period_from"]} ~ {b["period_to"]}'
        stats = []
        if b.get("total") is not None:
            stats.append(f'{b["total"]}건')
        if b.get("high") is not None:
            stats.append(f'HIGH {b["high"]}')
        stat_str = " · ".join(stats)
        body = _briefing_md_to_html(b.get("content", ""))
        items.append(
            f'<details class="bfa-item">'
            f'<summary class="bfa-sum">'
            f'<span class="bfa-badge {kcls}">{kko}</span>'
            f'<span class="bfa-date">{_esc(gen)}</span>'
            f'<span class="bfa-period">{_esc(period)}</span>'
            f'<span class="bfa-stat">{_esc(stat_str)}</span>'
            f'</summary>'
            f'<div class="bfa-body">{body}</div>'
            f'</details>'
        )
    return (
        '<div class="section" id="briefing-archive">'
        '<div class="section-title">📚 브리핑 아카이브'
        '<span class="section-sub">지난 주간·일간 브리핑 (클릭하면 전문 펼침) · '
        '날짜=리포트 생성일 · 기간=뉴스 발행일 범위</span>'
        '</div>'
        f'<div class="bfa-list">{"".join(items)}</div>'
        '</div>'
    )


def _render_brand_activity_bar(brand_act: list) -> str:
    """브랜드별 활동 유형 수평 스택바 (Canvas)."""
    if not brand_act:
        return '<p class="no-data">데이터 없음</p>'
    return '<div class="stacked-wrap"><canvas id="stackedBar"></canvas></div>'


def _build_stacked_bar_script(brand_act: list) -> str:
    """브랜드별 활동유형 스택바 Canvas 스크립트 — 4대분류(제품·마케팅·채널·투자BD)+기타.
    실적_공시는 표시 제외(적재만)라 스택에서 빼 '기타' 과다 문제도 완화."""
    if not brand_act:
        return ""
    groups = ACTIVITY_GROUP_ORDER            # [제품, 마케팅, 채널, 투자·BD, 기타]
    group_colors = {"제품": "var(--good)", "마케팅": "var(--serious)", "채널": "var(--blue)",
                    "투자·BD": "var(--violet)", "기타": "var(--text-muted)"}
    act_labels_list = list(groups)
    act_colors = [group_colors[g] for g in groups]

    def _grp_total(activities: dict, g: str) -> int:
        if g == "기타":
            return activities.get("기타", {}).get("total", 0)   # 실적_공시는 미포함
        return sum(activities.get(t, {}).get("total", 0) for t in ACTIVITY_GROUPS.get(g, []))

    # [{brand, acts: [group counts...]}]
    rows_data = []
    for d in brand_act:
        acts = [_grp_total(d["activities"], g) for g in groups]
        rows_data.append({"brand": d["brand"], "acts": acts})

    data_json = json.dumps({
        "brands": [r["brand"] for r in rows_data],
        "act_labels": act_labels_list,
        "act_colors": act_colors,
        "rows": [r["acts"] for r in rows_data],
    })
    return f"""
(function() {{
  var d = {data_json};
  window._drawStacked = function() {{
  var canvas = document.getElementById('stackedBar');
  if (!canvas) return;
  var dpr = window.devicePixelRatio || 1;
  var BAR_H = 34, GAP = 14, LABEL_W = 110, PAD_R = 16, PAD_T = 8, PAD_B = 28;
  var n = d.brands.length;
  var totalH = PAD_T + n * BAR_H + (n - 1) * GAP + PAD_B;
  var W = canvas.parentElement.getBoundingClientRect().width;
  if (!W) return;
  canvas.width = W * dpr; canvas.height = totalH * dpr;
  canvas.style.width = W + 'px'; canvas.style.height = totalH + 'px';
  var ctx = canvas.getContext('2d');
  ctx.scale(dpr, dpr);
  var chartW = W - LABEL_W - PAD_R;
  d.brands.forEach(function(brand, ri) {{
    var acts = d.rows[ri];
    var total = acts.reduce(function(s, v) {{ return s + v; }}, 0);
    var y = PAD_T + ri * (BAR_H + GAP);
    ctx.fillStyle = cssv('var(--text-muted)');
    ctx.font = '600 11px system-ui,-apple-system,sans-serif';
    ctx.textAlign = 'right'; ctx.textBaseline = 'middle';
    ctx.fillText(brand, LABEL_W - 8, y + BAR_H / 2);
    var x = LABEL_W;
    acts.forEach(function(v, ki) {{
      if (!v || !total) return;
      var segW = (v / total) * chartW;
      ctx.fillStyle = d.act_colors[ki];
      ctx.beginPath();
      if (typeof ctx.roundRect === 'function') {{
        ctx.roundRect(x, y, segW, BAR_H, 3);
      }} else {{ ctx.rect(x, y, segW, BAR_H); }}
      ctx.fill();
      if (v / total > 0.1) {{
        ctx.fillStyle = '#fff';
        ctx.font = '500 10px system-ui';
        ctx.textAlign = 'center'; ctx.textBaseline = 'middle';
        ctx.fillText(d.act_labels[ki], x + segW / 2, y + BAR_H / 2);
      }}
      x += segW;
    }});
    ctx.fillStyle = cssv('var(--text-muted)');
    ctx.font = '11px system-ui';
    ctx.textAlign = 'left';
    ctx.fillText(total + '건', x + 5, y + BAR_H / 2);
  }});
  // Legend
  var leg = document.getElementById('stacked-legend');
  if (leg) {{
    leg.innerHTML = '';
    d.act_labels.forEach(function(lb, i) {{
      var el = document.createElement('div');
      el.className = 'legend-item';
      el.innerHTML = '<span class="legend-dot" style="background:' + d.act_colors[i] + '"></span>' + lb;
      leg.appendChild(el);
    }});
  }}
  }};
  window._drawStacked();
}})();"""


def _build_insights_script(brand_insights: dict) -> str:
    """window._renderInsights(data) 함수 정의 + 초기 렌더링 스크립트."""
    if not brand_insights:
        return ""

    # 브라우저로 넘기는 국기표. 8개만 박아 뒀던 탓에 나머지 나라는 JS에서 빈칸이었다.
    # vocab이 ISO 코드로 만들어 주므로 사전에 있는 나라를 전부 넘긴다.
    from config.vocab import COUNTRY_KO as _VK, COUNTRY_REGION as _VR
    flag_json = json.dumps({c: COUNTRY_FLAGS.get(c, "") for c in (set(_VK) | set(_VR))
                            if COUNTRY_FLAGS.get(c, "")}, ensure_ascii=False)
    imp_json  = json.dumps({"high": "var(--critical)", "medium": "var(--serious)", "low": "var(--text-secondary)"})

    return f"""
// ── Brand Insight Cards ──
function _fmtInsightStrategy(raw) {{
  if (!raw) return '';
  var parts = raw.split(/###\\s+/).filter(function(s) {{ return s.trim(); }});
  if (parts.length === 0) return '<div class="insight-strat-body">' + raw + '</div>';
  return parts.map(function(chunk) {{
    var nl = chunk.indexOf('\\n');
    var label = nl === -1 ? chunk.trim() : chunk.slice(0, nl).trim();
    var body  = nl === -1 ? '' : chunk.slice(nl + 1).trim();
    body = _mdBold(body).replace(/\\n/g, ' ');
    var watch = label.indexOf('관전') !== -1;
    return '<div class="insight-strat-sec"><div class="insight-strat-h' + (watch ? ' watch' : '') + '">'
      + _mdBold(label) + '</div><div class="insight-strat-body">' + body + '</div></div>';
  }}).join('');
}}

window._renderInsights = function(data) {{
  var FLAGS = {flag_json};
  var IMP_C = {imp_json};
  var ACT_COLORS_MAP = {{"유통_채널":"var(--blue)","신시장_진출":"var(--violet)","신제품_런칭":"var(--good)","인플루언서_협업":"var(--blue)","투자_BD":"var(--critical)","브랜드_마케팅":"var(--serious)","실적_공시":"var(--aqua)","가격_프로모션":"var(--magenta)","기타":"var(--text-muted)"}};
  var grid = document.getElementById('insight-grid');
  if (!grid || !data) return;
  var html = '';
  // 저활동 브랜드(기사 0~1건)는 하단으로 — 근거기사 수 desc 정렬(스크롤 낭비 방지)
  var _bkeys = Object.keys(data).sort(function(a, b) {{
    return (data[b].key_articles || []).length - (data[a].key_articles || []).length;
  }});
  _bkeys.forEach(function(brand) {{
    var ins = data[brand];
    var highCls = ins.high_pct >= 15 ? 'insight-badge-high-hot'
                : ins.high_pct >= 8  ? 'insight-badge-high-warm'
                :                      'insight-badge-high-low';
    var actColor = ACT_COLORS_MAP[ins.top_act] || 'var(--text-muted)';
    var mkts = (ins.top_countries || []).map(function(cc_cnt) {{
      return '<span class="insight-market-item mkt-click" data-brand="' + escH(brand) + '" data-country="' + escH(cc_cnt[0]) + '" title="' + escH(brand) + ' × ' + escH(cc_cnt[0]) + ' 요약 보기">' + (FLAGS[cc_cnt[0]] || cc_cnt[0]) +
             ' <span class="insight-market-cnt">' + cc_cnt[1] + '건</span></span>';
    }}).join('');
    var nart = (ins.key_articles || []).length;
    var safeId = 'insight-' + brand.replace(/\\s/g, '_');
    html += '<div class="insight-card" id="' + safeId + '">' +
      '<div class="insight-hdr">' +
        '<span class="insight-brand">' + brand + '</span>' +
        '<span class="insight-badge insight-badge-act" style="background:' + actColor + '">' + ins.top_act + ' ' + ins.top_pct + '%</span>' +
        '<span class="insight-badge ' + highCls + '">HIGH ' + ins.high_pct + '%</span>' +
      '</div>' +
      '<div class="insight-strategy clamp" id="strat-' + safeId + '">' + _fmtInsightStrategy(ins.strategy || '') + '</div>' +
      '<button class="insight-more" onclick="toggleStrat(\\'' + safeId + '\\')">더보기 ▾</button>' +
      '<div class="insight-markets">' + mkts + '</div>' +
      (nart ? '<div class="insight-src" onclick="switchTab(\\'feed\\')">핵심 근거 기사 ' + nart + '건 · 기록 탭에서 보기 →</div>' : '') +
    '</div>';
  }});
  grid.innerHTML = html;
}};
// 초기 렌더링 — 현재 기간의 PERIOD_DATA insights 사용
(function() {{
  // 국가 칩 클릭 → 히트맵 드릴다운 (위임 방식 — 카드 재렌더에도 유지)
  var grid = document.getElementById('insight-grid');
  if (grid && !grid._mktBound) {{
    grid._mktBound = true;
    grid.addEventListener('click', function(e) {{
      var t = e.target.closest ? e.target.closest('.mkt-click') : null;
      if (t && t.dataset.country && typeof openHeatmapDrilldown === 'function') {{
        openHeatmapDrilldown(t.dataset.brand, t.dataset.country);
      }}
    }});
  }}
  var d = PERIOD_DATA[String(_currentPeriod)];
  if (d && d.insights) window._renderInsights(d.insights);
  if (d && window._renderMarket) window._renderMarket(d.market || '');
}})();"""


def _build_market_script() -> str:
    """window._renderMarket(text) — 시장 종합 인사이트 렌더."""
    return """
window._mdUrgency = function(t) {
  var m = /\\[?\\s*시급\\s*[:\\-]?\\s*(높음|중간|낮음|high|medium|low)\\s*\\]?/i.exec(t || '');
  if (!m) return { text: t, badge: '' };
  var lv = m[1].toLowerCase();
  var map = {
    '높음': ['insight-badge-high-hot','주목 높음'], 'high': ['insight-badge-high-hot','주목 높음'],
    '중간': ['insight-badge-high-warm','주목 중간'], 'medium': ['insight-badge-high-warm','주목 중간'],
    '낮음': ['insight-badge-high-low','주목 낮음'], 'low': ['insight-badge-high-low','주목 낮음']
  };
  var d = map[lv] || ['insight-badge-high-warm','시급'];
  var clean = (t || '').replace(/\\s*\\[?\\s*시급\\s*[:\\-]?\\s*(높음|중간|낮음|high|medium|low)\\s*\\]?\\s*/ig, '').replace(/[\\s·\\-—]+$/, '');
  return { text: clean, badge: '<span class="insight-badge ' + d[0] + '">' + d[1] + '</span>' };
};
window._renderMarket = function(raw) {
  var el = document.getElementById('market-body');
  if (!el) return;
  if (!raw) { el.innerHTML = '<div class="market-empty">종합할 만한 최근 경쟁 활동이 없습니다.</div>'; return; }
  var parts = raw.split(/###\\s+/).filter(function(s) { return s.trim(); });
  if (!parts.length) { el.innerHTML = '<div class="market-sec-b">' + raw + '</div>'; return; }
  el.innerHTML = parts.map(function(chunk) {
    var nl = chunk.indexOf('\\n');
    var label = nl === -1 ? chunk.trim() : chunk.slice(0, nl).trim();
    var body  = nl === -1 ? '' : chunk.slice(nl + 1).trim();
    // 버킷 판별: 대응/기회/점검(확인)
    var kind = 'check';
    if (label.indexOf('대응') !== -1) kind = 'respond';
    else if (label.indexOf('기회') !== -1) kind = 'opportunity';
    var lines = body.split(/\\n/).map(function(l) { return l.trim(); }).filter(Boolean);
    var items = lines.map(function(l) { return l.replace(/^\\s*[-•\\d.]+\\s*/, '').trim(); }).filter(Boolean);
    var inner = items.length
      ? '<ul class="market-list">' + items.map(function(i) {
          var u = _mdUrgency(i);
          return '<li>' + _mdBold(u.text) + u.badge + '</li>';
        }).join('') + '</ul>'
      : '<div class="market-sec-b">' + _mdBold(body).replace(/\\n/g, '<br>') + '</div>';
    return '<div class="market-sec ' + kind + '">'
      + '<div class="market-sec-h ' + kind + '">' + _mdBold(label) + '</div>' + inner + '</div>';
  }).join('');
};"""


# Natural Earth 110m land polygons [lon, lat].
# Generated via tools/extract_world_map.py (RDP eps=1.0, span>=2° filter).
# Ring 0=Afro-Eurasia, Ring 1=Americas, Ring 2=Antarctica (excluded at runtime),
# Ring 3=Greenland, Ring 4=Australia, Rings 5+=islands/Japan/Britain/etc.
_NE_LAND_POLYS = [
  [[39.2,-4.7],[40.8,-14.7],[34.8,-19.8],[35.5,-24.1],[32.6,-25.7],[32.2,-28.8],[28.2,-32.8],[19.6,-34.8],[11.8,-18.1],[13.7,-10.7],[11.9,-5.0],[8.8,-1.1],[9.4,3.7],[5.9,4.3],[4.3,6.3],[-8.0,4.4],[-12.9,7.8],[-17.6,14.7],[-16.0,23.7],[-5.9,35.8],[9.5,37.4],[11.1,36.9],[10.3,33.8],[19.1,30.3],[21.5,32.8],[33.8,31.0],[36.2,36.7],[27.6,36.7],[26.2,39.5],[33.5,42.0],[41.6,41.5],[36.7,45.2],[39.1,47.3],[35.0,46.3],[36.3,45.1],[33.9,44.4],[32.5,45.3],[33.3,46.1],[30.7,46.6],[27.7,42.6],[28.8,41.1],[22.6,40.3],[24.0,37.7],[22.5,36.4],[19.5,41.7],[13.1,45.7],[12.6,44.1],[18.5,40.2],[16.9,40.4],[16.1,38.0],[15.4,40.0],[8.9,44.4],[3.1,43.1],[-2.1,36.7],[-8.9,36.9],[-9.4,43.0],[-1.4,44.0],[-1.2,46.0],[-4.6,48.7],[-1.6,48.6],[-1.9,49.8],[8.1,53.5],[8.5,57.1],[10.6,57.7],[9.6,55.5],[10.9,54.0],[19.7,54.4],[21.6,57.4],[24.1,57.0],[23.3,59.2],[29.1,60.0],[21.3,60.7],[21.5,63.2],[25.4,65.1],[23.9,66.0],[17.8,62.7],[17.1,61.3],[18.8,60.1],[15.9,56.1],[12.9,55.4],[10.4,59.5],[5.7,58.6],[5.0,62.0],[14.8,67.8],[28.2,71.2],[41.1,67.5],[38.4,66.0],[33.2,66.6],[37.0,63.9],[37.2,65.1],[44.0,66.1],[43.5,68.6],[46.3,68.2],[46.3,66.7],[53.7,68.9],[59.9,68.3],[60.6,69.9],[68.5,68.1],[66.7,71.0],[69.9,73.0],[72.8,72.2],[71.8,71.4],[73.7,68.4],[71.3,66.3],[72.4,66.2],[75.1,67.8],[73.1,71.4],[74.7,72.8],[76.4,71.2],[81.5,71.7],[80.5,73.6],[104.4,77.7],[114.1,75.8],[109.4,74.2],[127.0,73.6],[131.3,70.8],[139.9,71.5],[139.1,72.4],[140.5,72.8],[159.0,70.9],[160.9,69.4],[178.6,69.4],[-180.0,69.0],[-169.9,66.0],[-173.0,64.3],[-178.7,66.1],[-180.0,65.0],[180.0,65.0],[177.4,64.6],[179.2,62.3],[170.3,59.9],[163.5,59.9],[162.0,58.2],[163.2,57.6],[162.1,54.9],[156.8,51.0],[155.9,56.8],[164.5,62.6],[160.1,60.5],[156.7,61.4],[154.2,59.8],[155.0,59.1],[142.2,59.0],[135.1,54.7],[139.9,54.2],[141.4,52.2],[138.2,46.3],[127.5,39.8],[129.1,35.1],[126.5,34.4],[125.3,39.6],[121.1,38.9],[121.6,40.9],[118.0,39.2],[118.9,37.4],[122.4,37.5],[119.2,34.9],[121.9,31.7],[121.7,28.2],[115.9,22.8],[110.4,20.3],[108.5,21.7],[105.9,19.8],[109.3,13.4],[109.2,11.7],[105.2,8.6],[100.1,13.4],[99.2,9.2],[103.0,5.5],[104.2,1.3],[101.4,2.8],[98.3,7.8],[97.2,16.9],[94.2,16.0],[91.4,22.8],[87.0,21.5],[80.3,15.9],[79.9,10.4],[77.5,8.0],[72.6,21.4],[70.5,20.9],[66.4,25.4],[57.4,25.7],[56.5,27.1],[51.5,27.9],[50.1,30.1],[48.0,30.0],[51.8,24.0],[56.4,26.4],[56.8,24.2],[59.8,22.3],[55.3,17.2],[43.5,12.6],[42.6,16.8],[34.9,29.5],[33.9,27.6],[32.4,29.9],[37.5,18.6],[42.7,11.7],[44.6,10.4],[51.1,12.0],[48.6,5.3],[39.6,-4.3]],
  [[-141.0,69.7],[-136.5,68.9],[-128.1,70.5],[-113.5,67.7],[-106.1,68.8],[-101.5,67.6],[-97.7,68.6],[-96.1,67.3],[-94.2,69.1],[-96.5,70.1],[-95.2,71.9],[-87.3,67.2],[-85.5,69.9],[-82.6,69.7],[-81.4,67.1],[-85.8,66.6],[-94.2,60.9],[-94.7,58.9],[-92.3,57.1],[-82.3,55.1],[-79.9,51.2],[-78.6,52.6],[-79.8,54.7],[-76.5,56.5],[-78.5,58.8],[-77.3,59.9],[-78.1,62.3],[-73.8,62.4],[-69.6,61.1],[-67.7,58.2],[-64.6,60.3],[-61.8,56.3],[-55.8,53.3],[-60.0,50.2],[-66.4,50.2],[-71.1,46.8],[-65.1,49.2],[-64.5,46.2],[-60.5,47.0],[-59.8,45.9],[-65.4,43.5],[-66.2,44.5],[-64.4,45.3],[-67.1,45.1],[-70.6,43.1],[-70.0,41.6],[-75.5,39.5],[-75.9,37.2],[-76.4,39.1],[-75.7,35.6],[-81.3,31.4],[-80.4,25.2],[-83.7,29.9],[-86.4,30.4],[-93.8,29.7],[-97.4,27.4],[-97.9,22.4],[-95.9,18.8],[-91.4,18.9],[-90.3,21.0],[-87.1,21.5],[-88.9,15.9],[-83.4,15.3],[-83.8,11.1],[-82.2,9.0],[-76.8,8.6],[-71.8,12.4],[-71.7,9.1],[-69.9,12.2],[-68.2,10.6],[-61.9,10.7],[-57.1,6.0],[-51.3,4.2],[-50.7,0.2],[-48.6,-1.2],[-40.0,-2.9],[-35.2,-5.5],[-35.1,-9.0],[-38.7,-13.1],[-40.9,-21.9],[-47.6,-24.9],[-48.9,-28.7],[-53.8,-34.4],[-58.4,-33.9],[-56.8,-36.9],[-62.3,-38.8],[-62.7,-41.0],[-65.1,-41.1],[-63.5,-42.6],[-67.3,-45.6],[-66.0,-48.1],[-69.1,-50.7],[-68.2,-52.4],[-71.4,-53.9],[-74.9,-52.3],[-75.6,-48.7],[-74.1,-46.9],[-75.6,-46.6],[-72.7,-42.4],[-74.3,-43.2],[-70.2,-19.8],[-76.0,-14.6],[-81.3,-6.1],[-79.8,-2.7],[-80.9,-1.1],[-77.1,3.8],[-78.2,8.3],[-79.6,8.9],[-80.9,7.2],[-85.7,9.9],[-87.5,13.3],[-103.5,18.3],[-113.9,31.6],[-114.7,30.2],[-109.4,23.4],[-112.2,24.7],[-117.3,33.0],[-120.6,34.6],[-124.4,40.3],[-124.7,48.2],[-122.6,47.1],[-122.8,49.0],[-127.4,50.8],[-134.1,58.1],[-147.1,60.9],[-151.7,59.2],[-150.6,61.3],[-158.4,56.0],[-164.9,54.6],[-157.0,58.9],[-162.0,58.7],[-165.3,60.5],[-165.7,62.1],[-160.8,64.8],[-168.1,65.7],[-161.7,66.1],[-166.2,68.9],[-156.6,71.4],[-142.1,69.9]],
  [[-46.8,82.6],[-27.1,83.5],[-20.8,82.7],[-31.4,82.0],[-12.2,81.3],[-20.0,80.2],[-17.7,80.1],[-19.7,78.8],[-18.5,77.0],[-21.7,76.6],[-19.4,74.3],[-24.8,72.3],[-21.8,70.7],[-25.5,71.4],[-26.4,70.2],[-22.3,70.1],[-39.8,65.5],[-44.8,60.0],[-51.6,63.6],[-54.0,67.2],[-50.9,69.9],[-54.7,69.6],[-54.4,70.8],[-51.4,70.6],[-55.8,71.7],[-54.7,72.6],[-58.6,75.5],[-68.5,76.1],[-71.4,77.0],[-66.8,77.4],[-73.3,78.0],[-65.7,79.4],[-68.0,80.1],[-62.6,81.8],[-46.9,82.2]],
  [[126.1,-32.2],[118.0,-35.1],[115.0,-34.2],[115.7,-31.6],[113.3,-26.1],[114.1,-21.8],[120.9,-19.7],[125.7,-14.2],[129.6,-15.0],[132.4,-11.1],[136.5,-11.9],[135.5,-15.0],[140.2,-17.7],[142.5,-10.7],[146.4,-19.0],[153.1,-26.1],[153.1,-30.9],[150.0,-37.4],[143.6,-38.8],[140.6,-38.0],[138.2,-34.4],[136.8,-35.3],[137.8,-32.9],[136.0,-34.9],[131.3,-31.5],[127.1,-32.3]],
  [[-78.8,72.4],[-68.8,70.5],[-67.0,69.2],[-68.8,68.7],[-61.9,66.9],[-63.9,65.0],[-68.0,66.3],[-64.7,63.4],[-68.8,63.7],[-66.2,61.9],[-78.6,64.6],[-74.0,65.5],[-72.7,67.3],[-77.3,69.8],[-89.5,70.8],[-88.5,71.2],[-90.2,72.2],[-88.4,73.5],[-85.8,73.8],[-85.8,72.5],[-82.3,73.8],[-80.8,72.1]],
  [[141.0,-2.6],[147.6,-6.1],[147.2,-7.4],[150.8,-10.3],[147.9,-10.1],[144.7,-7.6],[141.0,-9.1],[137.6,-8.4],[137.9,-5.4],[133.0,-4.1],[132.0,-2.8],[133.7,-2.2],[130.5,-0.9],[134.0,-0.8],[135.5,-3.4],[137.4,-1.7],[139.9,-2.4]],
  [[-91.6,81.9],[-61.9,82.6],[-76.9,79.3],[-75.4,78.5],[-80.6,76.2],[-89.5,76.5],[-88.3,77.9],[-85.0,77.5],[-88.0,78.4],[-85.1,79.3],[-86.9,80.3],[-81.8,80.5],[-91.4,81.6]],
  [[-3.1,53.4],[-6.2,56.8],[-5.0,58.6],[-3.0,58.6],[-4.1,57.6],[-2.0,57.7],[-3.1,56.0],[1.7,52.7],[1.4,51.3],[-5.2,50.0],[-3.4,51.4],[-5.3,52.0],[-4.6,53.5]],
  [[-106.5,73.1],[-101.1,69.6],[-113.3,68.5],[-117.3,70.0],[-112.4,70.4],[-117.9,70.5],[-116.1,71.3],[-119.4,71.6],[-118.6,72.3],[-115.2,73.3],[-108.2,71.7],[-107.5,73.2]],
  [[122.9,0.9],[125.1,1.6],[124.4,0.4],[120.0,-0.5],[123.3,-0.6],[121.5,-1.9],[123.2,-5.3],[121.0,-2.6],[119.8,-5.7],[118.8,-2.8],[120.0,0.6],[121.7,1.0]],
  [[141.9,39.2],[140.3,35.1],[135.8,33.5],[135.1,34.6],[131.0,33.9],[132.0,33.1],[130.7,31.0],[129.4,33.3],[139.4,38.2],[140.3,41.2],[141.9,40.0]],
  [[115.5,5.4],[117.1,6.9],[119.2,5.4],[117.3,3.2],[119.0,0.9],[116.1,-4.0],[110.2,-2.9],[109.1,-0.5],[109.7,2.0],[114.6,4.9]],
  [[-107.8,75.8],[-105.9,76.0],[-106.3,75.0],[-112.2,74.4],[-117.7,75.2],[-115.4,76.5],[-108.2,76.2]],
  [[-100.4,72.7],[-101.5,73.4],[-100.4,73.8],[-97.4,73.8],[-96.7,71.7],[-98.4,71.3],[-102.5,72.8]],
  [[53.5,73.8],[68.2,76.9],[58.5,74.3],[55.4,72.4],[57.5,70.7],[51.6,71.5],[54.4,73.6]],
  [[176.9,-40.1],[174.7,-41.3],[174.7,-37.4],[172.6,-34.5],[176.0,-37.6],[178.5,-37.7],[177.0,-39.9]],
  [[-55.6,51.3],[-56.8,49.8],[-53.5,49.2],[-53.1,46.7],[-59.4,47.9],[-55.4,51.6]],
  [[-121.5,74.4],[-115.5,73.5],[-123.1,70.9],[-125.9,71.9],[-123.9,73.7],[-124.9,74.3]],
  [[-68.6,-52.6],[-65.1,-54.7],[-69.2,-55.5],[-74.7,-52.8],[-71.1,-54.1],[-69.3,-52.5]],
]

_DASHBOARD_CSS = """
/* 탭 안 목차 — 본문 맨 위 가로 띠. 스크롤해도 따라붙어 현재 섹션을 알려준다.
   오른쪽 고정 패널로 만들었더니 본문이 넓어 1700px 미만에서 겹쳤고, 그래서 숨기다 보니
   정작 대부분의 화면에서 안 보였다. 가로 띠는 폭을 전혀 안 뺏는다. */
.toc{position:sticky;top:0;z-index:40;display:none;align-items:center;gap:6px;
  flex-wrap:wrap;padding:9px 0 11px;margin:0 0 4px;
  background:linear-gradient(180deg,var(--bg) 76%,transparent)}
/* 목차를 눌러 점프했을 때 제목이 목차 띠 밑으로 숨지 않게 */
.section{scroll-margin-top:62px}
.toc.on{display:flex}
.toc-h{font-size:11px;color:var(--text-muted);font-weight:700;letter-spacing:.3px;margin-right:4px;
  white-space:nowrap}
.toc-i{font-size:12.5px;color:var(--text-secondary);text-decoration:none;white-space:nowrap;
  padding:5px 11px;border:1px solid var(--baseline);border-radius:var(--r-pill);
  transition:color .12s,border-color .12s,background .12s}
.toc-i:hover{color:var(--text-primary);border-color:var(--baseline)}
.toc-i.on{color:var(--blue);border-color:color-mix(in srgb, var(--blue) 60%, transparent);background:color-mix(in srgb, var(--blue) 13%, transparent)}
*, *::before, *::after { box-sizing: border-box; margin: 0; padding: 0; }
:root {
  /* ══ CELLFUSION INTEL 디자인 시스템 (요청사항/CELLFUSION-INTEL-DESIGN-SYSTEM.md)
     기존 변수명을 별칭으로 남긴다 → var(--...) 590곳이 자동 리테마된다.
     문서 7장(Streamlit/Plotly)은 우리 스택(생성형 HTML + Chart.js)과 달라 미적용. ══ */

  /* ── 표면 ── */
  --page:      #0d0d0d;
  --surface-1: #1a1a19;   /* 카드 */
  --surface-2: #222221;   /* 카드 내부 구분 */
  --surface-3: #2c2c2a;   /* 호버/활성 */
  --bg:      var(--page);      --void:  var(--page);
  --surface: var(--surface-1); --ink:   var(--surface-1);
  --ink2:    var(--surface-2); --elevated: var(--surface-2);
  --deep:    var(--surface-3); --raise: var(--surface-3);

  /* ── 텍스트 ── */
  --text-primary:   #f0efec;
  --text-secondary: #c3c2b7;
  --text-muted:     #898781;
  --hi:  var(--text-primary);
  --mid: var(--text-secondary);
  --lo:  var(--text-muted);

  /* ── 카테고리컬 (CVD 검증, 슬롯 순서 고정) ── */
  --blue:    #3987e5;   /* 슬롯1 = 기본 액센트 */
  --orange:  #d95926;
  --aqua:    #199e70;
  --yellow:  #c98500;
  --magenta: #d55181;
  --green:   #008300;
  --violet:  #9085e9;
  --red:     #e66767;

  /* ── 상태 (테마 무관 고정) ── */
  --good:     #0ca30c;
  --warning:  #fab219;
  --serious:  #ec835a;
  --critical: #d03b3b;
  --high:  var(--critical);  --coral: var(--critical);
  --med:   var(--warning);   --amber: var(--warning);
  --teal:  var(--aqua);

  /* 액센트 별칭 — 구 라벤더(#8b95ff) 계열을 슬롯1 블루로 */
  --champ:   var(--blue);  --gold: var(--blue);  --accent: var(--blue);
  --cobalt:  var(--blue);
  --champ2:  #6ba3ec;      /* 밝은 블루(구 quartz-lavender 자리) */
  --champ-d: var(--text-muted);

  /* ── 크롬 ── */
  --border:   rgba(255,255,255,0.08);
  --gridline: #2c2c2a;
  --baseline: #383835;
  --bhi:      rgba(255,255,255,0.14);
  --shadow:   none;    /* 문서 규칙: box-shadow 금지, 표면색+border로 깊이 */

  /* ── 서체 ── */
  --font-display: 'Plus Jakarta Sans', 'Pretendard', system-ui, sans-serif;
  --font-body:    'Inter', 'Pretendard', system-ui, sans-serif;
  --sans: var(--font-body);
  --mono: ui-monospace, "SF Mono", "JetBrains Mono", Menlo, Consolas, monospace;

  /* ── 간격 (8px 그리드) ── */
  --space-xs: 4px;  --space-sm: 8px;  --space-md: 16px;
  --space-lg: 24px; --space-xl: 32px; --space-2xl: 48px;
  --space-1: 4px; --space-2: 8px; --space-3: 12px; --space-4: 16px; --space-5: 24px;

  /* ── 크기 ── */
  /* 모서리 반경 눈금. 토큰 3개를 만들어 두고도 실제로는 14가지 값이 171곳에
     흩어져 있었다(1·2·3·4·5·6·7·8·9·10·11·12·20·999px). 눈대중으로 박은 값이
     쌓인 것이라 한 화면에 5종이 같이 보였다. 네 단계 + 알약으로 접는다. */
  --r-xs: 3px;        /* 1·2·3  — 막대, 칩, 작은 표식 */
  --r-sm: 6px;        /* 4·5·6·7 — 배지, 입력, 작은 버튼 */
  --r-md: 10px;       /* 8·9·10·11 — 패널, 표 테두리 */
  --r-lg: 12px;       /* 12 — 카드 */
  --r-pill: 999px;    /* 20·999 — 알약(둘 다 작은 배지·버튼이라 같은 의도였다) */
  --radius: var(--r-lg); --radius-sm: var(--r-md); --pad-card: 20px; --badge-r: var(--r-sm);

  /* ── 타이포 스케일 ── */
  --text-hero: 36px; --text-xl: 24px; --text-lg: 18px;
  --text-base: 14px; --text-sm: 13px; --text-xs: 12px; --text-xxs: 11px;
  --fs-hero: var(--text-hero); --fs-num: var(--text-xl);
  --fs-title: var(--text-lg);  --fs-body: var(--text-base);
  --fs-small: var(--text-sm);  --fs-label: var(--text-xs);
  --fw-bold: 700; --fw-semi: 600; --fw-med: 500;

  --card: var(--surface-1); --card-bd: 1px solid var(--border);
}
/* ── v2 공통 카드/배지 시스템 ── */
.card-sys { background: var(--card); border: var(--card-bd); border-radius: var(--radius); padding: var(--pad-card); }
.badge { font-family: var(--mono); font-size: 13.5px; font-weight: 700; padding: 2px 7px;
  border-radius: var(--badge-r); letter-spacing: .04em; white-space: nowrap; display: inline-block; }
.badge.b-high{ background: color-mix(in srgb, var(--critical) 15%, transparent); color: var(--coral); }
.badge.b-med { background: color-mix(in srgb, var(--serious) 16%, transparent); color: var(--amber); }
.badge.b-real{ background: color-mix(in srgb, var(--aqua) 15%, transparent); color: var(--teal); }
.badge.b-gold{ background: color-mix(in srgb, var(--blue) 16%, transparent); color: var(--champ); }
.badge.b-mute{ background: color-mix(in srgb, var(--text-muted) 16%, transparent); color: var(--mid); }
/* 정보 (?) 툴팁 */
.info { position: relative; display: inline-flex; align-items: center; justify-content: center;
  width: 14px; height: 14px; border: 1px solid var(--bhi); border-radius: 50%; color: var(--lo);
  font-size: 13.5px; font-family: var(--mono); cursor: help; margin-left: 6px; }
.info:hover::after { content: attr(data-tip); position: absolute; bottom: 150%; left: 50%; transform: translateX(-50%);
  width: 240px; background: var(--page); border: 1px solid var(--bhi); border-radius: var(--r-sm); padding: 8px 10px;
  font-family: var(--sans, system-ui); font-size: 14px; font-weight: 400; line-height: 1.5; color: var(--mid);
  letter-spacing: 0; text-transform: none; z-index: 50; box-shadow: 0 6px 20px rgba(0,0,0,.5); }
body {
  /* 영문·숫자는 Inter, 한글은 Pretendard가 받는다(Inter엔 한글 글리프가 없다).
     둘의 골격이 맞아 한 줄에 섞여도 굵기·높이가 따로 놀지 않는다. */
  font-family: var(--font-body), "Malgun Gothic", sans-serif;
  background: var(--page);
  color: var(--hi);
  font-size: 15.5px;
  line-height: 1.6;
}
a { color: var(--blue); text-decoration: none; }
a:hover { color: var(--gold); }

/* ── Header ── */
.page-header {
  background: var(--surface);
  border-bottom: 1px solid var(--border);
  padding: 0 28px;
  height: 52px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  position: static;
  z-index: 100;
}
.page-header-brand {
  display: flex;
  align-items: center;
  gap: 14px;
}
.page-header-accent {
  width: 3px;
  height: 22px;
  background: linear-gradient(180deg, var(--gold), transparent);
  border-radius: var(--r-xs);
  flex-shrink: 0;
}
.page-header h1 {
  font-size: 14px;
  font-weight: 800;
  letter-spacing: 0.22em;
  text-transform: uppercase;
  color: var(--hi);
}
.page-header .meta {
  font-size: 14px;
  color: var(--mid);
  letter-spacing: 0.02em;
}
.page-header .meta span { color: var(--gold); }

/* ── Layout ── */
.page-body { max-width: 1500px; margin: 0 auto; padding: 20px 24px 64px; }
.section {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--r-lg);
  padding: 20px 22px;
  margin-bottom: 26px;
  box-shadow: var(--shadow);
  transition: box-shadow 0.2s ease, transform 0.2s ease, border-color 0.2s ease;
}
.section:hover {
  box-shadow: 0 6px 20px rgba(0,0,0,.45);
  transform: translateY(-2px);
  border-color: color-mix(in srgb, var(--blue) 22%, transparent);
}
.section-title {
  /* 🔴 --font-display(Plus Jakarta Sans)를 구글에서 받아오면서 한 군데도 쓰지
     않고 있었다. 제목까지 본문 서체로 그리면 위계를 만들 재료가 놀고 있는 셈이다.
     제목만 표시용 서체로 돌린다 — 본문은 그대로 Inter 다. */
  font-family: var(--font-display);
  font-size: 14.5px;
  font-weight: 700;
  color: var(--hi);
  letter-spacing: 0.1em;
  text-transform: uppercase;
  margin-bottom: 16px;
  padding-bottom: 10px;
  border-bottom: 1px solid var(--border);
  display: flex;
  align-items: center;
  gap: 10px;
}
.section-title::before {
  content: '';
  display: block;
  width: 2px;
  height: 12px;
  background: var(--gold);
  border-radius: var(--r-xs);
  flex-shrink: 0;
}
.section-sub {
  font-size: 13px;
  color: var(--lo);
  font-weight: 400;
  letter-spacing: 0.02em;
  text-transform: none;
  flex: 1;
  min-width: 0;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.section-basis {
  flex-shrink: 0;
  font-size: 11.5px;
  font-weight: 600;
  color: var(--teal);
  background: color-mix(in srgb, var(--aqua) 10%, transparent);
  border: 1px solid color-mix(in srgb, var(--aqua) 28%, transparent);
  border-radius: var(--r-xs);
  padding: 1px 7px;
  letter-spacing: 0.01em;
  white-space: nowrap;
  margin-left: 6px;
}
.collapse-btn {
  flex-shrink: 0;
  background: none;
  border: 1px solid var(--border);
  border-radius: var(--r-xs);
  padding: 2px 8px;
  font-size: 13px;
  color: var(--mid);
  cursor: pointer;
  font-family: inherit;
  white-space: nowrap;
  letter-spacing: 0.04em;
  transition: all 0.15s;
}
.collapse-btn:hover { border-color: var(--gold); color: var(--gold); }

/* ── Period row ── */
/* ── 탭바 ── */
.tabbar {
  position: static; z-index: 40;
  background: var(--surface);
  border-bottom: 1px solid var(--border);
  padding: 9px 28px;
  display: flex; align-items: center; justify-content: space-between;
  gap: 16px; flex-wrap: wrap;
  box-shadow: 0 1px 6px color-mix(in srgb, var(--surface-3) 4%, transparent);
}
.tabbar-tabs { display: flex; gap: 6px; flex-wrap: wrap; }
.tab-btn {
  background: transparent; border: 1px solid transparent;
  border-radius: var(--r-md); padding: 8px 16px;
  font-size: 15px; font-weight: 700; color: var(--lo);
  cursor: pointer; transition: all 0.15s; font-family: inherit;
}
.tab-btn:hover { color: var(--hi); background: var(--deep); }
.tab-btn.active { color: var(--gold); background: color-mix(in srgb, var(--blue) 12%, transparent); border-color: color-mix(in srgb, var(--blue) 30%, transparent); }
.tab-panel { display: none; }
.tab-panel.active { display: block; animation: tabfade 0.18s ease; }
@keyframes tabfade { from { opacity: 0; transform: translateY(3px); } to { opacity: 1; transform: none; } }

/* ── 개요 종합 요약 (digest) ── */
.dg-grid { display: grid; grid-template-columns: repeat(3, 1fr); gap: 12px; margin-bottom: 14px; }
@media (max-width: 860px) { .dg-grid { grid-template-columns: 1fr; } }
.dg-card { background: var(--deep); border: 1px solid var(--border); border-radius: var(--r-md); padding: 13px 15px; }
.dg-card-h, .dg-block-h { font-size: 14.5px; font-weight: 800; color: var(--hi); margin-bottom: 10px; display: flex; align-items: center; gap: 8px; }
.dg-jump { margin-left: auto; font-size: 14px; font-weight: 700; color: var(--gold); background: color-mix(in srgb, var(--blue) 10%, transparent); border: 1px solid color-mix(in srgb, var(--blue) 28%, transparent); border-radius: var(--r-pill); padding: 3px 10px; cursor: pointer; font-family: inherit; transition: all .15s; }
.dg-jump:hover { background: color-mix(in srgb, var(--blue) 20%, transparent); }
.dg-li { display: flex; align-items: center; gap: 7px; font-size: 14px; padding: 5px 0; border-top: 1px solid var(--border); color: var(--hi); flex-wrap: wrap; }
.dg-li:first-of-type { border-top: 0; }
.dg-li b { font-weight: 800; }
.dg-up { color: var(--good); font-weight: 800; } .dg-down { color: var(--high); font-weight: 800; }
.dg-x { color: var(--good); font-weight: 800; font-size: 13.5px; } .dg-x-dn { color: var(--high); }
.dg-cnt { font-weight: 700; color: var(--mid); font-variant-numeric: tabular-nums; }
.dg-hi { color: var(--high); font-weight: 800; }
.dg-sub { margin-left: auto; font-size: 14px; color: var(--lo); }
.dg-empty { font-size: 13.5px; color: var(--lo); font-style: italic; padding: 6px 0; }
.dg-block { background: var(--deep); border: 1px solid var(--border); border-radius: var(--r-md); padding: 13px 15px; margin-bottom: 14px; }
.dg-block:last-child { margin-bottom: 0; }
.dg-moves { display: flex; flex-direction: column; }
.dg-move { display: flex; align-items: center; gap: 9px; padding: 7px 0; border-top: 1px solid var(--border); font-size: 14px; }
.dg-move:first-child { border-top: 0; }
.dg-badge { font-size: 11px; font-weight: 800; padding: 2px 6px; border-radius: var(--r-sm); flex-shrink: 0; }
.dg-imp-high { background: color-mix(in srgb, var(--critical) 14%, transparent); color: var(--critical); } .dg-imp-med { background: color-mix(in srgb, var(--serious) 16%, transparent); color: var(--serious); }
.dg-sc { font-weight: 800; color: var(--gold); font-variant-numeric: tabular-nums; min-width: 24px; text-align: right; flex-shrink: 0; }
.dg-mv-b { font-weight: 800; color: var(--hi); flex-shrink: 0; }
.dg-mv-cc { color: var(--lo); font-size: 13px; flex-shrink: 0; }
.dg-mv-act { font-size: 13.5px; color: var(--violet); font-weight: 700; flex-shrink: 0; }
.dg-mv-t { color: var(--mid); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.dg-mv-t a { color: var(--mid); } .dg-mv-t a:hover { color: var(--gold); }
.dg-insight { }
.dg-ins-ul { margin: 0; padding-left: 2px; list-style: none; }
.dg-ins-ul li { position: relative; padding-left: 15px; margin: 5px 0; font-size: 14.5px; line-height: 1.6; color: var(--hi); }
.dg-ins-ul li::before { content: '▸'; position: absolute; left: 0; color: var(--gold); }
/* digest v2: KPI 라인 · 내러티브 · 무브 카드 */
.dg-kpi { display: flex; gap: 18px; flex-wrap: wrap; margin-bottom: 14px; font-size: 14.5px; color: var(--mid); }
.dg-kpi b { color: var(--hi); font-weight: 800; font-variant-numeric: tabular-nums; margin-left: 2px; }
/* 3색 인사이트 컬럼 */
.dg-cols { display: grid; grid-template-columns: repeat(3, 1fr); gap: 12px; }
@media (max-width: 860px) { .dg-cols { grid-template-columns: 1fr; } }
.dg-col { border-radius: var(--r-md); padding: 13px 15px; border: 1px solid var(--border); }
.dg-col-respond { background: color-mix(in srgb, var(--critical) 6%, transparent); border-color: color-mix(in srgb, var(--critical) 22%, transparent); }
.dg-col-opportunity { background: color-mix(in srgb, var(--good) 6%, transparent); border-color: color-mix(in srgb, var(--good) 22%, transparent); }
.dg-col-check { background: color-mix(in srgb, var(--blue) 6%, transparent); border-color: color-mix(in srgb, var(--blue) 22%, transparent); }
.dg-col-h { font-size: 14px; font-weight: 800; margin-bottom: 9px; letter-spacing: 0.01em; }
.dg-col-respond .dg-col-h { color: var(--critical); }
.dg-col-opportunity .dg-col-h { color: var(--good); }
.dg-col-check .dg-col-h { color: var(--serious); }
.dg-col ul { margin: 0; padding-left: 2px; list-style: none; }
.dg-col li { position: relative; padding-left: 14px; margin: 7px 0; font-size: 14px; line-height: 1.6; color: var(--hi); }
.dg-col li::before { content: '▸'; position: absolute; left: 0; opacity: 0.6; }
.dg-move2 { padding: 9px 0; border-top: 1px solid var(--border); }
.dg-move2:first-child { border-top: 0; }
.dg-move2-top { display: flex; align-items: center; gap: 9px; flex-wrap: wrap; }
.dg-move2 .dg-mv-t { white-space: normal; margin-top: 4px; color: var(--hi); font-weight: 500; font-size: 14.5px; line-height: 1.5; }
.dg-move2 .dg-mv-t a { color: var(--hi); } .dg-move2 .dg-mv-t a:hover { color: var(--gold); }
.dg-mv-det { font-size: 13.5px; color: var(--lo); margin-top: 3px; line-height: 1.5; }
@media (max-width: 640px) { .dg-mv-t { white-space: normal; } .dg-move { flex-wrap: wrap; } }

.period-row {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
/* 탭바 안에 들어온 기간 컨트롤은 컴팩트하게 (자체 카드 스타일 제거) */
.tabbar .period-row { margin-bottom: 0; }
.period-row-label {
  font-size: 13.5px;
  font-weight: 700;
  text-transform: uppercase;
  letter-spacing: 0.1em;
  color: var(--lo);
  white-space: nowrap;
}
.period-basis-hint { margin-left:7px; font-size: 11px; font-weight:600; color:var(--champ);
  background:color-mix(in srgb, var(--blue) 12%, transparent); border-radius:var(--r-sm); padding:1px 7px; letter-spacing:0; cursor:help; text-transform:none; }
.period-presets { display: flex; gap: 4px; }
.period-btn {
  background: transparent;
  border: 1px solid var(--border);
  border-radius: var(--r-xs);
  padding: 3px 12px;
  font-size: 14px;
  font-weight: 600;
  color: var(--mid);
  cursor: pointer;
  transition: all 0.15s;
  font-family: inherit;
  white-space: nowrap;
  letter-spacing: 0.03em;
}
.period-btn:hover { border-color: var(--gold); color: var(--gold); }
.period-btn.active { background: var(--gold); color: var(--bg); border-color: var(--gold); font-weight: 700; }
.period-vsep { width: 1px; height: 20px; background: var(--border); flex-shrink: 0; }
.period-range { display: flex; align-items: center; gap: 6px; flex-wrap: nowrap; }
.period-date-input {
  padding: 3px 8px;
  border: 1px solid var(--border);
  border-radius: var(--r-xs);
  font-size: 14px;
  font-family: inherit;
  color: var(--hi);
  background: var(--bg);
  width: 126px;
  cursor: pointer;
}
.period-date-input:focus { outline: none; border-color: var(--gold); box-shadow: 0 0 0 2px color-mix(in srgb, var(--warning) 15%, transparent); }
.period-date-sep { font-size: 14px; color: var(--lo); }
.period-apply-btn {
  background: color-mix(in srgb, var(--blue) 12%, transparent);
  color: var(--blue);
  border: 1px solid color-mix(in srgb, var(--blue) 35%, transparent);
  border-radius: var(--r-xs);
  padding: 3px 12px;
  font-size: 14px;
  font-weight: 600;
  cursor: pointer;
  font-family: inherit;
  white-space: nowrap;
  transition: all 0.15s;
}
.period-apply-btn:hover { background: color-mix(in srgb, var(--blue) 22%, transparent); }
.admin-unlock {
  background: transparent;
  color: var(--muted, var(--text-muted));
  border: 1px solid color-mix(in srgb, var(--text-muted) 35%, transparent);
  border-radius: var(--r-xs);
  padding: 3px 10px;
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
  font-family: inherit;
  opacity: 0.6;
  transition: all 0.15s;
}
.admin-unlock:hover { opacity: 1; border-color: color-mix(in srgb, var(--blue) 50%, transparent); color: var(--blue, var(--blue)); }
.period-msg { width: 100%; font-size: 13px; color: var(--serious); font-weight: 500; margin-top: 2px; }

/* ── KPI ── */
.kpi-grid { display: grid; grid-template-columns: repeat(4, 1fr); gap: 12px; }
@media (max-width: 680px) { .kpi-grid { grid-template-columns: repeat(2, 1fr); } }
.kpi-card {
  background: var(--elevated);
  border: 1px solid var(--border);
  border-radius: var(--r-lg);
  padding: 20px 18px 16px;
  position: relative;
  overflow: hidden;
  box-shadow: var(--shadow);
}
.kpi-card::after {
  content: '';
  position: absolute;
  bottom: 0; left: 0;
  width: 100%; height: 1px;
  background: var(--gold);
  opacity: 0.3;
}
.kpi-value {
  font-size: 34px;
  font-weight: 800;
  line-height: 1.05;
  font-variant-numeric: tabular-nums;
  letter-spacing: -0.02em;
}
.kpi-unit { font-size: 14.5px; font-weight: 400; margin-left: 2px; color: var(--mid); }
.kpi-label {
  font-size: 14px;
  color: var(--mid);
  margin-top: 8px;
  font-weight: 700;
  text-transform: uppercase;
  letter-spacing: 0.1em;
}

/* ── Tables ── */
.table-wrap { overflow-x: auto; overflow-y: auto; max-height: 620px; }
.data-table { width: 100%; border-collapse: collapse; font-size: 14.5px; }
.data-table th {
  background: var(--deep);
  color: var(--mid);
  font-weight: 700;
  font-size: 13.5px;
  text-transform: uppercase;
  letter-spacing: 0.1em;
  padding: 9px 10px;
  text-align: left;
  white-space: nowrap;
  position: sticky;
  top: 0;
  z-index: 3;
  border-bottom: 1px solid var(--border);
  box-shadow: 0 1px 0 var(--border);
}
.data-table td {
  padding: 7px 10px;
  border-bottom: 1px solid var(--border);
  vertical-align: top;
  color: var(--hi);
}
.data-table tbody .main-row:hover td { background: var(--elevated); }
.main-row { cursor: pointer; }
.main-row td { transition: background 0.1s; }

/* ── Drilldown rows ── */
.detail-row.hidden { display: none; }
.detail-box {
  background: var(--elevated);
  border-left: 2px solid var(--blue);
  padding: 10px 14px;
  border-radius: 0 3px 3px 0;
  margin: 2px 0;
}
.detail-box p { margin-bottom: 5px; color: var(--hi); font-size: 13.5px; }
.detail-box .note-line { color: var(--med); }
.detail-box .src-info { color: var(--mid); font-size: 13px; margin-top: 6px; }
.detail-box .title-ko-line { color: var(--blue); font-size: 14px; margin-bottom: 4px; }
.body-orig { margin-top: 8px; }
.body-orig summary { font-size: 13px; color: var(--mid); cursor: pointer; }
.body-text {
  font-size: 13px; line-height: 1.5; color: var(--mid);
  background: var(--bg); padding: 8px 10px; border-radius: var(--r-xs);
  margin-top: 4px; white-space: pre-wrap; word-break: break-word;
  max-height: 180px; overflow-y: auto;
}

/* ── Tags / badges ── */
.imp-badge {
  display: inline-block;
  padding: 1px 5px; border-radius: var(--r-xs);
  font-size: 13.5px; font-weight: 700; white-space: nowrap;
  vertical-align: middle; margin-right: 2px;
  letter-spacing: 0.06em;
}
.imp-high { background: color-mix(in srgb, var(--critical) 15%, transparent); color: var(--critical); }
.imp-med  { background: color-mix(in srgb, var(--serious) 15%, transparent); color: var(--serious); }
.brand-tag {
  background: color-mix(in srgb, var(--blue) 10%, transparent);
  color: var(--blue);
  padding: 1px 7px; border-radius: var(--r-xs);
  font-size: 13px; font-weight: 700; white-space: nowrap;
  letter-spacing: 0.04em;
}
.act-tag {
  background: color-mix(in srgb, var(--warning) 10%, transparent);
  color: var(--gold);
  padding: 1px 7px; border-radius: var(--r-xs);
  font-size: 13px; white-space: nowrap;
}
.date-cell { color: var(--mid); font-size: 14px; white-space: nowrap; font-variant-numeric: tabular-nums; }
.flag-cell { white-space: nowrap; }
.conf-cell { color: var(--mid); font-size: 14px; text-align: right; white-space: nowrap; font-variant-numeric: tabular-nums; }
.title-cell { max-width: 480px; word-break: break-word; }

/* ── Heatmap ── */
.heatmap-wrap { overflow-x: auto; overflow-y: auto; max-height: 560px; }
.heatmap-table th {
  position: sticky; top: 0; z-index: 3;
  background: var(--deep);
  box-shadow: 0 1px 0 var(--border);
}
.heatmap-table .sticky-col {
  position: sticky; left: 0;
  background: var(--deep) !important;
  color: var(--mid) !important;
  z-index: 3; min-width: 110px;
}
.heatmap-table thead .sticky-col { z-index: 4; }
.heatmap-table td {
  text-align: center; min-width: 44px; max-width: 60px;
  font-size: 14px; font-weight: 600; font-variant-numeric: tabular-nums;
  border-bottom: 1px solid rgba(255,255,255,0.04);
}
.brand-name { font-weight: 600; font-size: 14px; }
.total-cell {
  background: var(--deep) !important;
  color: var(--hi) !important;
  font-weight: 700;
  border-left: 1px solid var(--border);
  position: sticky; right: 0; z-index: 1;
  font-variant-numeric: tabular-nums;
}
.total-row td {
  background: var(--deep) !important;
  color: var(--mid) !important;
  font-weight: 700;
}

/* ── Charts layout ── */
.charts-row { display: grid; grid-template-columns: 3fr 2fr; gap: 16px; }
@media (max-width: 900px) { .charts-row { grid-template-columns: 1fr; } }
.chart-section {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--r-lg);
  padding: 20px 22px;
  box-shadow: var(--shadow);
}
.chart-container { position: relative; height: 260px; }
.chart-sm { height: 240px; }
.no-data { color: var(--lo); font-style: italic; padding: 12px 0; font-size: 13.5px; }

/* ── Filter bar ── */
.filter-bar {
  display: flex; gap: 6px; flex-wrap: wrap; align-items: center;
  padding: 10px 12px;
  background: var(--elevated);
  border: 1px solid var(--border);
  border-radius: var(--r-xs);
  margin-bottom: 14px;
}
.filter-group { display: flex; gap: 4px; flex-wrap: wrap; align-items: center; }
.filter-sep { width: 1px; height: 18px; background: var(--border); margin: 0 4px; }
.filter-label {
  font-size: 13.5px; font-weight: 700; text-transform: uppercase;
  letter-spacing: 0.1em; color: var(--lo); margin-right: 2px; white-space: nowrap;
}
.filter-pill {
  background: transparent;
  border: 1px solid var(--border);
  border-radius: var(--r-xs);
  padding: 2px 10px;
  font-size: 13px; font-weight: 500; color: var(--mid);
  cursor: pointer; transition: all 0.12s; white-space: nowrap; font-family: inherit;
  letter-spacing: 0.02em;
}
.filter-pill:hover { border-color: var(--gold); color: var(--gold); }
.filter-pill.active { background: var(--gold); color: var(--bg); border-color: var(--gold); font-weight: 700; }
.filter-pill.act-active { background: color-mix(in srgb, var(--blue) 15%, transparent); color: var(--blue); border-color: var(--blue); }
.filter-count { font-size: 13px; color: var(--lo); margin-left: 4px; white-space: nowrap; }

/* ── Lower 2-col ── */
.lower-row { display: grid; grid-template-columns: minmax(0, 1fr) 300px; gap: 16px; margin-bottom: 16px; }
.lower-row > * { min-width: 0; }
@media (max-width: 900px) { .lower-row { grid-template-columns: 1fr; } }

/* ── Brand HIGH ratio ── */
.high-ratio-wrap { display: flex; flex-direction: column; gap: 10px; }
.hr-row { display: flex; align-items: center; gap: 8px; }
.hr-brand { font-size: 14px; font-weight: 600; color: var(--hi); min-width: 86px; white-space: nowrap; }
.hr-bar-bg { flex: 1; height: 12px; background: var(--elevated); border-radius: var(--r-xs); overflow: hidden; }
.hr-bar-fill {
  height: 100%;
  /* 같은 색을 두 번 적은 그라디언트였다 — 눈에는 단색인데 브라우저는 54곳에서
     그라디언트를 합성한다. 문법만 남고 뜻은 없던 자리라 단색으로 되돌린다. */
  background: var(--critical);
  border-radius: var(--r-xs);
  transition: width 0.5s ease;
}
.hr-badge { font-size: 13px; font-weight: 700; color: var(--critical); min-width: 36px; text-align: right; font-variant-numeric: tabular-nums; }
.hr-meta { font-size: 13px; color: var(--mid); white-space: nowrap; min-width: 55px; font-variant-numeric: tabular-nums; }

/* ── Stacked bar ── */
.stacked-wrap { position: relative; }
.legend-row { display: flex; gap: 12px; flex-wrap: wrap; margin-top: 10px; }
.legend-item { display: flex; align-items: center; gap: 4px; font-size: 13px; color: var(--mid); }
.legend-dot { width: 7px; height: 7px; border-radius: 50%; display: inline-block; flex-shrink: 0; }

/* ── Drilldown panel ── */
.dd-overlay {
  position: fixed; inset: 0; background: rgba(0,0,0,0.65); z-index: 200;
  display: none; backdrop-filter: blur(2px);
}
.dd-panel {
  position: fixed; top: 0; right: 0; width: 400px; max-width: 92vw;
  height: 100%; background: var(--surface); overflow-y: auto; z-index: 201;
  transform: translateX(100%); transition: transform 0.22s ease;
  border-left: 1px solid var(--border);
}
.dd-panel.open { transform: translateX(0); }
.dd-header {
  position: sticky; top: 0;
  background: var(--deep);
  border-bottom: 1px solid var(--border);
  padding: 14px 16px;
  display: flex; justify-content: space-between; align-items: flex-start; gap: 10px;
}
.dd-header h3 { font-size: 15px; font-weight: 700; margin: 0; color: var(--hi); letter-spacing: 0.02em; }
.dd-header p { font-size: 13px; color: var(--mid); margin: 3px 0 0; }
.dd-close {
  background: rgba(255,255,255,0.05); border: 1px solid var(--border); color: var(--mid);
  width: 24px; height: 24px; border-radius: var(--r-xs); cursor: pointer;
  font-size: 15.5px; display: flex; align-items: center; justify-content: center; flex-shrink: 0;
}
.dd-close:hover { color: var(--hi); border-color: var(--gold); }
.dd-body { padding: 12px 16px; }
.dd-empty { text-align: center; padding: 40px 20px; color: var(--lo); font-size: 13.5px; }
.dd-item {
  border: 1px solid var(--border); border-radius: var(--r-xs); padding: 10px 12px;
  margin-bottom: 8px; background: var(--elevated);
}
.dd-item-top { display: flex; gap: 6px; align-items: center; margin-bottom: 5px; }
.dd-date { font-size: 14px; color: var(--mid); white-space: nowrap; font-variant-numeric: tabular-nums; }
.dd-act-chip {
  font-size: 13.5px; font-weight: 700; padding: 1px 8px;
  border-radius: var(--r-xs); white-space: nowrap;
  background: color-mix(in srgb, var(--blue) 14%, transparent); color: var(--blue);
  letter-spacing: 0.04em;
}
.dd-title { font-size: 15px; color: var(--hi); line-height: 1.5; font-weight: 500; }
.dd-link { display: inline-block; margin-top: 5px; font-size: 14px; color: var(--blue); }
.dd-link:hover { color: var(--gold); }
/* 브랜드×국가 전략 요약 카드 */
.dd-summary {
  margin: 14px 16px 0;
  padding: 12px 14px 13px 15px;
  background: linear-gradient(180deg, color-mix(in srgb, var(--warning) 9%, transparent), color-mix(in srgb, var(--warning) 3%, transparent));
  border: 1px solid color-mix(in srgb, var(--warning) 22%, transparent);
  border-left: 3px solid var(--gold);
  border-radius: var(--r-xs);
}
.dd-sum-label {
  font-size: 14px; font-weight: 800; letter-spacing: 0.14em; text-transform: uppercase;
  color: var(--gold); margin-bottom: 7px;
}
.dd-sum-body { font-size: 15px; line-height: 1.7; color: var(--hi); }
.dd-sum-spin {
  display: inline-block; width: 11px; height: 11px; margin-right: 7px; vertical-align: -1px;
  border: 2px solid color-mix(in srgb, var(--warning) 25%, transparent); border-top-color: var(--gold);
  border-radius: 50%; animation: ddspin 0.8s linear infinite;
}
@keyframes ddspin { to { transform: rotate(360deg); } }
/* 주력 활동 칩 (1차 직관성) */
.dd-act-row { margin-bottom: 12px; }
.dd-act-row-h {
  font-size: 13px; font-weight: 700; letter-spacing: 0.12em; text-transform: uppercase;
  color: var(--lo); margin-bottom: 6px;
}
.dd-act-chips { display: flex; flex-wrap: wrap; gap: 6px; }
.dd-act-focus {
  font-size: 13.5px; font-weight: 600; padding: 3px 9px;
  border: 1px solid; border-radius: var(--r-lg); white-space: nowrap;
  background: rgba(255,255,255,0.025);
}
.dd-act-focus b { font-weight: 800; }
/* 구조화 요약 섹션 */
.dd-sum-sec { margin-bottom: 12px; }
.dd-sum-sec:last-child { margin-bottom: 0; }
.dd-sum-sec-h {
  font-size: 13.5px; font-weight: 800; color: var(--gold);
  margin-bottom: 4px; letter-spacing: 0.02em;
}
.dd-sum-sec-b { font-size: 15px; line-height: 1.68; color: var(--hi); }

/* ── Brand Radar ── */
.radar-list { display: flex; flex-direction: column; gap: 7px; }
.radar-row {
  display: flex; align-items: center; gap: 8px;
  padding: 7px 10px;
  background: var(--elevated); border: 1px solid var(--border); border-radius: var(--r-xs);
}
.radar-icon { font-size: 13px; font-weight: 700; flex-shrink: 0; width: 12px; text-align: center; }
.radar-brand { font-size: 13.5px; font-weight: 600; color: var(--hi); min-width: 130px; white-space: nowrap; }
.radar-tier1 {
  font-size: 13.5px; font-weight: 700; padding: 1px 6px; border-radius: var(--r-xs);
  background: color-mix(in srgb, var(--warning) 12%, transparent); color: var(--gold);
  letter-spacing: 0.06em; white-space: nowrap; flex-shrink: 0;
}
.radar-tier2 {
  font-size: 13.5px; font-weight: 700; padding: 1px 6px; border-radius: var(--r-xs);
  background: color-mix(in srgb, var(--text-muted) 30%, transparent); color: var(--mid);
  letter-spacing: 0.06em; white-space: nowrap; flex-shrink: 0;
}
.radar-bar-bg { flex: 1; height: 6px; background: var(--deep); border-radius: var(--r-xs); overflow: hidden; min-width: 60px; }
.radar-bar-fill { height: 100%; border-radius: var(--r-xs); transition: width 0.5s ease; }
.radar-score { font-size: 14px; font-weight: 700; min-width: 36px; text-align: right; font-variant-numeric: tabular-nums; }
.radar-meta { font-size: 13px; color: var(--lo); white-space: nowrap; min-width: 80px; font-variant-numeric: tabular-nums; }
.radar-promo {
  font-size: 13.5px; font-weight: 700; padding: 1px 6px; border-radius: var(--r-xs); white-space: nowrap;
  background: color-mix(in srgb, var(--good) 15%, transparent); color: var(--good); letter-spacing: 0.04em; flex-shrink: 0;
}
.radar-demote {
  font-size: 13.5px; font-weight: 700; padding: 1px 6px; border-radius: var(--r-xs); white-space: nowrap;
  background: color-mix(in srgb, var(--critical) 12%, transparent); color: var(--critical); letter-spacing: 0.04em; flex-shrink: 0;
}

/* ── 수요 검증 (뉴스 vs 검색) ── */
.ds-help { font-size: 13.5px; color: var(--lo); margin-bottom: 9px; display: flex; flex-wrap: wrap; align-items: center; gap: 4px; }
.ds-list { display: flex; flex-direction: column; gap: 7px; }
.ds-row {
  display: flex; align-items: center; gap: 10px; flex-wrap: wrap;
  padding: 7px 10px; background: var(--elevated); border: 1px solid var(--border); border-radius: var(--r-xs);
}
.ds-brand { font-size: 13.5px; font-weight: 600; color: var(--hi); min-width: 130px; white-space: nowrap; }
.ds-badge { font-size: 13.5px; font-weight: 700; padding: 1px 7px; border-radius: var(--r-xs); letter-spacing: 0.04em; white-space: nowrap; flex-shrink: 0; }
.ds-real   { background: color-mix(in srgb, var(--good) 16%, transparent); color: var(--good); }
.ds-latent { background: color-mix(in srgb, var(--warning) 16%, transparent); color: var(--gold); }
.ds-pr     { background: color-mix(in srgb, var(--critical) 13%, transparent); color: var(--critical); }
.ds-stable { background: color-mix(in srgb, var(--text-muted) 28%, transparent); color: var(--mid); }
.ds-leg { font-size: 14px; color: var(--lo); white-space: nowrap; font-variant-numeric: tabular-nums; }
.ds-idx { font-size: 13px; color: var(--lo); margin-left: auto; white-space: nowrap; font-variant-numeric: tabular-nums; }

/* ── 화장품 수출 성장 (관세청) ── */
.xg-help { font-size: 13.5px; color: var(--lo); margin-bottom: 9px; }
.xg-list { display: flex; flex-direction: column; gap: 6px; }
.xg-row { display: flex; align-items: center; gap: 9px; padding: 6px 10px;
  background: var(--elevated); border: 1px solid var(--border); border-radius: var(--r-xs); }
.xg-flag { font-size: 15px; flex-shrink: 0; }
.xg-name { font-size: 13.5px; font-weight: 600; color: var(--hi); min-width: 84px; white-space: nowrap; }
.xg-bar-bg { position: relative; flex: 1; height: 11px; background: var(--deep); border-radius: var(--r-xs); overflow: hidden; min-width: 60px; }
.xg-bar-cur { position: absolute; left: 0; top: 0; height: 100%; border-radius: var(--r-xs);
  background: linear-gradient(90deg, color-mix(in srgb, var(--aqua) 50%, transparent), color-mix(in srgb, var(--aqua) 85%, transparent)); }
.xg-bar-prev { position: absolute; left: 0; top: 0; height: 100%; border-radius: 2px 0 0 2px;
  background: color-mix(in srgb, var(--text-muted) 32%, transparent); }
.xg-val { font-size: 13px; font-weight: 700; color: var(--hi); min-width: 128px; text-align: right; font-variant-numeric: tabular-nums; white-space: nowrap; }
.xg-val .xg-prevv { color: var(--lo); font-weight: 500; font-size: 13.5px; }
.xg-yoy { font-size: 13.5px; font-weight: 700; min-width: 48px; text-align: right; font-variant-numeric: tabular-nums; }

/* ── 시장 성장 스토리 (수출 x 활동) ── */
.gs-grid { display: grid; grid-template-columns: repeat(2, 1fr); gap: 13px; }
@media (max-width: 760px) { .gs-grid { grid-template-columns: 1fr; } }
.gs-card { background: rgba(255,255,255,0.025); border: 1px solid var(--border); border-radius: var(--r-md); padding: 13px 15px; }
.gs-head { display: flex; align-items: center; gap: 9px; }
.gs-flag { font-size: 20px; }
.gs-name { font-size: 15px; font-weight: 700; color: var(--hi); }
.gs-yoy { font-size: 19px; font-weight: 800; margin-left: auto; font-variant-numeric: tabular-nums; letter-spacing: -0.01em; }
.gs-exp { font-size: 13.5px; color: var(--mid); margin-top: 3px; font-variant-numeric: tabular-nums; }
.gs-delta { color: var(--good); font-weight: 600; }
.gs-why { font-size: 13.5px; font-weight: 700; color: var(--lo); letter-spacing: 0.04em;
  text-transform: uppercase; margin: 11px 0 6px; padding-top: 9px; border-top: 1px solid var(--border); }
.gs-moves { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 6px; }
.gs-move { display: flex; align-items: baseline; gap: 7px; flex-wrap: wrap; font-size: 13.5px; line-height: 1.4; }
.gs-mv-brand { font-weight: 700; color: var(--hi); flex-shrink: 0; }
.gs-mv-act { font-size: 11px; font-weight: 700; padding: 1px 6px; border-radius: var(--r-xs); flex-shrink: 0;
  background: color-mix(in srgb, var(--blue) 14%, transparent); color: var(--blue); letter-spacing: 0.03em; }
.gs-move.gs-mv-hi .gs-mv-act { background: color-mix(in srgb, var(--critical) 14%, transparent); color: var(--critical); }
.gs-mv-title { color: var(--mid); flex: 1; min-width: 160px; }
.gs-mv-title a { color: var(--mid); text-decoration: none; border-bottom: 1px dotted var(--border); }
.gs-mv-title a:hover { color: var(--hi); }
.gs-nomv { font-size: 13px; color: var(--lo); font-style: italic; }

/* ── 경쟁사 실적(DART) ── */
.fin-table td { vertical-align: middle; }
.fin-brand { font-weight: 700; color: var(--hi); white-space: nowrap; }
.fin-corp { color: var(--mid); white-space: nowrap; }
.fin-num { text-align: right; font-variant-numeric: tabular-nums; white-space: nowrap; }
.fin-rev { font-weight: 700; color: var(--hi); }
.fin-yoy { font-weight: 700; }
.fin-tag { font-size: 13.5px; font-weight: 700; padding: 1px 5px; border-radius: var(--r-xs); margin-left: 6px; letter-spacing: 0.04em; }
.fin-listed { background: color-mix(in srgb, var(--good) 14%, transparent); color: var(--good); }
.fin-unlisted { background: color-mix(in srgb, var(--text-muted) 28%, transparent); color: var(--mid); }
.fin-whole { font-size: 13.5px; color: var(--lo); margin-left: 6px; padding: 1px 5px; border: 1px solid var(--border); border-radius: var(--r-xs); }
.fin-single { background: color-mix(in srgb, var(--blue) 14%, transparent); color: var(--champ2, var(--warning)); }
/* ── 브랜드 신호 요약(직관형) ── */
.bsig { display:flex; flex-direction:column; }
.bsig-row { display:flex; align-items:center; gap:11px; padding:11px 8px; border-bottom:1px solid var(--border); cursor:pointer; }
.bsig-row:hover { background:var(--ink2); }
.bsig-rank { flex-shrink:0; width:20px; font-family:var(--mono); font-size: 14.5px; color:var(--lo); text-align:right; }
.bsig-brand { flex-shrink:0; width:150px; font-size: 16px; font-weight:700; color:var(--hi); }
.bsig-tier { font-size: 11.5px; font-weight:700; color:var(--champ); background:color-mix(in srgb, var(--blue) 14%, transparent); border-radius:var(--r-sm); padding:1px 5px; margin-left:6px; }
.bsig-chips { display:flex; flex-wrap:wrap; gap:6px; flex:1; }
.bsig-chip { font-size: 14px; font-weight:600; border-radius:var(--r-sm); padding:3px 9px; white-space:nowrap; }
.bsig-chip.t-up { color:var(--aqua); background:color-mix(in srgb, var(--aqua) 13%, transparent); }
.bsig-chip.t-down { color:var(--critical); background:color-mix(in srgb, var(--critical) 14%, transparent); }
.bsig-chip.t-flat { color:var(--mid); background:rgba(255,255,255,.05); }
.bsig-note { font-size: 13.5px; color:var(--lo); padding:12px 8px 2px; line-height:1.6; }
.bsig-empty { padding:16px; color:var(--lo); }
/* ── 성분 지형 ── */
.ing-list { display:flex; flex-direction:column; gap:7px; }
.ing-row { display:grid; grid-template-columns:120px 1fr 90px 1fr; align-items:center; gap:10px; font-size: 14.5px; }
.ing-name { font-weight:700; color:var(--champ2); }
.ing-bar-wrap { background:var(--deep); border-radius:var(--r-sm); height:10px; overflow:hidden; }
/* 데이터 막대에 두 색 그라디언트를 깔면 길이가 아니라 색이 값을 말하는 것처럼
   읽힌다(같은 길이인데 끝 색이 달라 보인다). 막대는 단색, 강조는 길이로 한다. */
.ing-bar { height:100%; background:var(--cobalt); border-radius:var(--r-sm); }
.ing-n { font-family:var(--mono); font-size: 13.5px; color:var(--mid); white-space:nowrap; }
.ing-who { font-size: 13.5px; color:var(--lo); overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
/* ── 제품 전성분 인텔 ── */
.pii-list { display:grid; grid-template-columns:1fr 1fr; gap:11px; }
@media (max-width:900px){ .pii-list { grid-template-columns:1fr; } }
.pii-card { background:var(--deep); border:1px solid var(--border); border-radius:var(--r-md); padding:11px 13px; }
.pii-top { display:flex; align-items:center; gap:8px; margin-bottom:8px; flex-wrap:wrap; }
.pii-brand { font-size:13.5px; font-weight:800; color:var(--hi); }
.pii-prod { font-size:12px; color:var(--lo); flex:1; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
.pii-src { font-size:10px; font-weight:800; padding:2px 7px; border-radius:var(--r-sm); white-space:nowrap; }
.pii-src.real { background:color-mix(in srgb, var(--aqua) 14%, transparent); color:var(--teal); }
.pii-src.est { background:color-mix(in srgb, var(--serious) 16%, transparent); color:var(--amber); }
.pii-ings { display:flex; flex-wrap:wrap; gap:5px; margin-bottom:7px; }
.pii-ing { font-size:11.5px; font-weight:600; color:var(--champ); background:color-mix(in srgb, var(--blue) 12%, transparent);
  border-radius:var(--r-sm); padding:2px 8px; }
.pii-ben { font-size:12.5px; color:var(--mid); margin-bottom:5px; }
.pii-skin { color:var(--champ2); }
.pii-angle { font-size:12.5px; color:var(--teal); font-weight:600; }
/* ── 자사(셀퓨전씨) 위치 ── */
.sp-cmp { display:grid; grid-template-columns:1fr 1fr; gap:12px; margin-bottom:12px; }
@media (max-width:700px){ .sp-cmp { grid-template-columns:1fr; } }
.sp-metric { background:var(--elevated); border:1px solid var(--border); border-radius:var(--r-md); padding:13px 16px; }
.sp-ml { font-size:12px; font-weight:700; color:var(--lo); margin-bottom:4px; }
.sp-mv { font-size:28px; font-weight:800; font-family:var(--mono); line-height:1.1; }
.sp-mb { font-size:12px; color:var(--mid); margin-top:4px; }
.sp-read { font-size:14px; color:var(--hi); background:color-mix(in srgb, var(--blue) 8%, transparent); border-left:3px solid var(--champ);
  border-radius:var(--r-md); padding:10px 13px; margin-bottom:14px; line-height:1.55; }
.sp-read b { color:var(--champ2); }
.sp-grid { display:grid; grid-template-columns:1fr 1fr; gap:var(--space-lg); margin-top:var(--space-md); }
@media (max-width:900px){ .sp-grid { grid-template-columns:1fr; } }
.sp-block { background:var(--surface-2); border:1px solid var(--border);
  border-radius:var(--radius); padding:18px 20px; }
/* 같은 축 비교 블록 — 우리 줄을 강조해야 '어디쯤인지'가 한눈에 들어온다 */
.sp-rank { min-width:30px; font-size:12px; color:var(--text-muted); font-variant-numeric:tabular-nums; }
/* 가로전체 블록. 몇 번째가 혼자 남는지는 파이썬에서 세어 sp-wide를 붙인다 —
   nth-child(odd)로는 가로전체 블록이 섞인 순간 계산이 틀어진다. */
.sp-bench { gap:var(--space-lg); }
.sp-bench .sp-wide { grid-column: 1 / -1; }
/* 가로로 넓은 블록은 목록을 2열로 흘려 세로로 길어지지 않게 */
.sp-cols { columns:2; column-gap:28px; }
@media (max-width:900px){ .sp-cols { columns:1; } }
.sp-cols .sp-prow { break-inside:avoid; }
.sp-prow.me { background:color-mix(in srgb, var(--blue) 14%, transparent);
  margin:0 -20px; padding-left:20px; padding-right:20px; }
.sp-prow.me .sp-pn { color:var(--text-primary); font-weight:600; }
.sp-prow.me .sp-rank { color:var(--blue); font-weight:700; }
.sp-me { font-size:var(--text-sm); color:var(--text-secondary);
  margin:0 0 var(--space-sm); line-height:1.6; }
.sp-me b { color:var(--text-primary); }
.sp-zero { display:block; font-size:11.5px; color:var(--text-muted); margin-top:3px; }
.sp-sub { float:right; font-size:var(--text-xs); font-weight:400; color:var(--text-muted); }
.sp-bt { font-size:var(--text-base); font-weight:var(--fw-bold); color:var(--text-primary);
  margin-bottom:var(--space-sm); padding-bottom:var(--space-sm);
  border-bottom:1px solid var(--border); overflow:hidden; }
.sp-prow { display:flex; align-items:baseline; gap:10px; padding:9px 0; line-height:1.5;
  border-bottom:1px solid var(--border); }
.sp-prow:last-child { border-bottom:none; }
.sp-star { font-family:var(--mono); font-size:13px; font-weight:800; color:var(--teal); white-space:nowrap; }
.sp-pn { flex:1; font-size:12.5px; color:var(--mid); overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
.sp-rc { font-size:11.5px; color:var(--lo); white-space:nowrap; }
.sp-kws { display:flex; flex-wrap:wrap; align-items:center; gap:5px; margin-bottom:7px; }
.sp-kl { font-size:11px; font-weight:800; color:var(--lo); margin-right:3px; }
.sp-kw { font-size:11.5px; font-weight:600; padding:2px 8px; border-radius:var(--r-sm); }
.sp-kw.pos { background:color-mix(in srgb, var(--aqua) 12%, transparent); color:var(--teal); }
.sp-kw.neg { background:color-mix(in srgb, var(--critical) 13%, transparent); color:var(--coral); }
/* ── 경쟁사 악재 ── */
.neg-list { display:flex; flex-direction:column; gap:9px; }
.neg-row { padding:11px 13px; background:color-mix(in srgb, var(--critical) 6%, transparent); border:1px solid color-mix(in srgb, var(--critical) 20%, transparent);
  border-left:3px solid var(--coral); border-radius:var(--r-md); cursor:pointer; }
.neg-row:hover { background:color-mix(in srgb, var(--critical) 11%, transparent); }
.neg-top { display:flex; align-items:center; gap:9px; margin-bottom:5px; }
.neg-imp { font-family:var(--mono); font-size: 12px; font-weight:800; color:var(--coral); }
.neg-brand { font-size: 15.5px; font-weight:700; color:var(--hi); }
.neg-cc { font-size: 13.5px; color:var(--lo); }
.neg-title { font-size: 15px; color:var(--mid); line-height:1.5; }
.neg-src { color:var(--champ); font-size: 13px; white-space:nowrap; }
/* ── 판매 경로(채널이 주인공인 기사) ── */
.cm-list { display:flex; flex-direction:column; gap:8px; }
.cm-row { display:grid; grid-template-columns:58px 1fr; gap:12px; align-items:start;
  padding:11px 13px; background:color-mix(in srgb, var(--blue) 5%, transparent);
  border:1px solid color-mix(in srgb, var(--blue) 18%, transparent);
  border-left:3px solid var(--blue); border-radius:var(--r-md); }
.cm-cc { display:flex; flex-direction:column; align-items:center; gap:2px; font-size:17px; line-height:1.1; flex:0 0 46px; }
/* 코드(2글자) 대신 한국어명이 들어가므로 좁은 칸에서 줄이 깨지지 않게 잡아 둔다. */
.cm-cc span { font-size:10.5px; font-weight:700; color:var(--lo); text-align:center; word-break:keep-all; line-height:1.25; }
.cm-title { font-size:15px; font-weight:650; color:var(--hi); line-height:1.5; }
.cm-det { font-size:13.5px; color:var(--mid); line-height:1.5; margin-top:3px; }
.cm-meta { font-family:var(--mono); font-size:12px; color:var(--lo); margin-top:4px; }
.cm-src { color:var(--champ); font-size:13px; text-decoration:none; white-space:nowrap; }
.cm-note { font-size:13px; color:var(--lo); line-height:1.6; margin:10px 2px 0; }
/* ── 아마존 리테일 순위 추세 ── */
.rt-head, .rt-row { display:grid; grid-template-columns:140px 1fr 62px 120px 74px; align-items:center; gap:12px; }
.rt-head { font-size: 13.5px; font-weight:800; color:var(--champ); text-transform:uppercase; letter-spacing:.04em;
  padding:0 12px 8px; border-bottom:1px solid var(--border); }
.rt-list { display:flex; flex-direction:column; }
.rt-row { padding:11px 12px; border-bottom:1px solid color-mix(in srgb, var(--blue) 35%, transparent); cursor:pointer; transition:background .12s; }
.rt-row:hover { background:var(--elevated); }
.rt-brand { font-size: 15.5px; font-weight:700; color:var(--hi); overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
.rt-cat { font-size: 14px; color:var(--lo); overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
.rt-now { font-family:var(--mono); font-size:15px; font-weight:800; color:var(--champ2); }
.rt-spark { display:block; }
.rt-spark .spark { display:block; width:110px; height:22px; overflow:visible; }
/* path 스타일이 없으면 SVG 기본값(검정 채움)으로 그려져 라인이 '검은 덩어리'가 된다.
   .met/.fin-spark에는 있었고 .rt-spark만 빠져 있어 아마존 추세 칸이 통째로 깨졌음. */
.rt-spark .spark path { fill:none; stroke:var(--champ); stroke-width:1.4; vector-effect:non-scaling-stroke; }
.rt-spark .spark .fill { fill:color-mix(in srgb, var(--blue) 10%, transparent); stroke:none; }
.rt-spark .spark .end { fill:var(--champ); }
.rt-delta { font-family:var(--mono); font-size: 14.5px; font-weight:800; text-align:right; white-space:nowrap; }
.rt-note { font-size: 14px; color:var(--lo); padding:10px 12px 0; }
/* ── 국내 올리브영 ── */
.oy-wrap { display:grid; grid-template-columns:1fr 1fr; gap:16px; }
@media (max-width:900px) { .oy-wrap { grid-template-columns:1fr; } }
.oy-block { background:var(--elevated); border:1px solid var(--border); border-radius:var(--r-md); padding:14px 15px; }
.oy-bt { font-size: 15.5px; font-weight:800; color:var(--hi); margin-bottom:10px; }
.oy-sub { font-size: 13.5px; font-weight:500; color:var(--lo); margin-left:6px; }
.oy-list { display:flex; flex-direction:column; }
.oy-row { display:grid; grid-template-columns:38px 44px 1fr; align-items:center; gap:8px;
  padding:7px 4px; border-bottom:1px solid color-mix(in srgb, var(--blue) 32%, transparent); }
.oy-row:last-child, .oy-mv:last-child { border-bottom:none; }
.oy-rank { font-family:var(--mono); font-size: 15.5px; font-weight:800; color:var(--champ2); }
.oy-d { font-family:var(--mono); font-size: 14.5px; font-weight:800; text-align:center; }
.oy-d.up { color:var(--teal); } .oy-d.dn { color:var(--coral); } .oy-d.fl { color:var(--lo); }
.oy-brand { grid-column:3; font-size: 14.5px; font-weight:700; color:var(--mid); display:flex; align-items:center; gap:6px; }
.oy-brand.oy-mon { color:var(--champ); } .oy-brand.oy-our { color:var(--teal); }
.oy-prod { grid-column:3; font-size: 14px; color:var(--lo); overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
.oy-tag { font-size: 12.5px; font-weight:800; padding:1px 5px; border-radius:var(--r-xs); }
.oy-tag.mon { background:color-mix(in srgb, var(--blue) 18%, transparent); color:var(--champ); }
.oy-tag.our { background:color-mix(in srgb, var(--aqua) 16%, transparent); color:var(--teal); }
.oy-mv { display:grid; grid-template-columns:64px 1fr 42px 36px; align-items:center; gap:8px;
  padding:7px 4px; border-bottom:1px solid color-mix(in srgb, var(--blue) 32%, transparent); }
.oy-cat { font-size: 13px; font-weight:700; color:var(--champ); background:var(--deep);
  border-radius:var(--r-sm); padding:2px 6px; text-align:center; white-space:nowrap; }
.oy-mvname { font-size: 14.5px; color:var(--mid); overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
.oy-mvname.oy-mon { color:var(--hi); font-weight:700; }
.oy-mvrank { font-family:var(--mono); font-size: 14px; font-weight:700; color:var(--champ2); text-align:right; }
.oy-rev-block { margin-top:16px; }
.oy-rev-list { display:grid; grid-template-columns:1fr 1fr; gap:10px; }
@media (max-width:900px) { .oy-rev-list { grid-template-columns:1fr; } }
.oy-rev { background:var(--deep); border:1px solid var(--border); border-radius:var(--r-md); padding:10px 12px; }
.oy-rev-top { display:flex; align-items:center; gap:8px; margin-bottom:7px; }
.oy-rev-brand { font-size: 14.5px; font-weight:700; color:var(--hi); display:flex; align-items:center; gap:5px; }
.oy-score { font-family:var(--mono); font-size: 14.5px; font-weight:800; }
.oy-score.low { color:var(--coral); } .oy-score.mid { color:var(--champ2); } .oy-score.hi { color:var(--teal); }
.oy-rev-cnt { font-size: 13.5px; color:var(--lo); margin-left:auto; white-space:nowrap; }
.oy-kws { display:flex; flex-wrap:wrap; gap:4px; }
.oy-kw { font-size: 13.5px; font-weight:600; padding:2px 7px; border-radius:var(--r-sm); }
.oy-kw.neg { background:color-mix(in srgb, var(--critical) 14%, transparent); color:var(--coral); }
.oy-kw.pos { background:color-mix(in srgb, var(--aqua) 12%, transparent); color:var(--teal); }
/* ── 검색 탭 (MCP 챗봇) ── */
.search-examples { display:flex; flex-wrap:wrap; gap:8px; margin-bottom:14px; }
.se-chip { font-size: 14px; color:var(--mid); background:var(--deep); border:1px solid var(--border);
  border-radius:var(--r-pill); padding:6px 13px; cursor:pointer; font-family:inherit; transition:all .15s; }
.se-chip:hover { color:var(--hi); border-color:var(--champ); background:var(--elevated); }
.search-box { display:flex; gap:8px; margin-bottom:18px; }
.search-input { flex:1; background:var(--deep); border:1px solid var(--border); border-radius:var(--radius-sm);
  padding:12px 15px; color:var(--hi); font-size: 15.5px; font-family:inherit; outline:none; }
.search-input:focus { border-color:var(--champ); }
.search-send { background:var(--cobalt); color:#fff; border:none; border-radius:var(--radius-sm);
  padding:0 22px; font-size: 15.5px; font-weight:700; cursor:pointer; font-family:inherit; }
.search-send:hover { filter:brightness(1.12); }
.search-chat { display:flex; flex-direction:column; gap:16px; }
.sc-pair { border-bottom:1px solid var(--border); padding-bottom:16px; }
.sc-q { font-size: 16px; font-weight:700; color:var(--champ2); margin-bottom:8px; }
.sc-q::before { content:"Q  "; color:var(--champ); font-family:var(--mono); }
.sc-a { font-size: 15.5px; color:var(--hi); line-height:1.65; white-space:normal; }
.sc-load { color:var(--mid); font-size:14px; }
.sc-load b { color:var(--champ); font-weight:600; font-variant-numeric:tabular-nums; }
.sc-err { color:var(--critical); font-size:14.5px; }
.sc-retry { margin-left:8px; background:color-mix(in srgb, var(--blue) 14%, transparent); color:var(--blue);
  border:1px solid color-mix(in srgb, var(--blue) 40%, transparent); border-radius:var(--r-sm); padding:2px 10px;
  font-size:13px; font-weight:600; cursor:pointer; font-family:inherit; }
.sc-retry:hover { background:color-mix(in srgb, var(--blue) 24%, transparent); }
.fin-sub { font-size: 13px; color: var(--lo); font-weight: 400; }
.fin-rev { font-variant-numeric: tabular-nums; }
.fin-note { font-size: 13.5px; color: var(--lo); line-height: 1.5; margin-top: 8px; }
.fin-basis { font-size: 13px; font-weight: 700; color: var(--champ); margin-bottom: 10px;
  padding: 7px 12px; background: color-mix(in srgb, var(--blue) 8%, transparent); border-radius: var(--r-md); display: inline-block; }
.fin-basis-src { font-weight: 400; color: var(--lo); margin-left: 4px; }
.fin-spark { display: inline-block; vertical-align: middle; width: 58px; height: 18px; margin-left: 6px; }
.fin-spark .spark { width: 58px; height: 18px; overflow: visible; }
.fin-spark .spark path { stroke: var(--teal); } .fin-spark .spark .fill { fill: color-mix(in srgb, var(--aqua) 12%, transparent); stroke: none; }
.fin-spark .spark .end { fill: var(--teal); }

/* ── 글로벌 검색 급등(구글) ── */
.sp-list { display: flex; flex-direction: column; gap: 6px; }
.sp-row { display: flex; align-items: center; gap: 10px; padding: 7px 10px;
  background: var(--elevated); border: 1px solid var(--border); border-radius: var(--r-xs); }
.sp-brand { font-size: 13.5px; font-weight: 700; color: var(--hi); min-width: 120px; white-space: nowrap; }
.sp-geo { font-size: 13px; color: var(--mid); min-width: 74px; white-space: nowrap; }
.sp-x { font-size: 13.5px; font-weight: 800; color: var(--critical); white-space: nowrap; font-variant-numeric: tabular-nums; }
.sp-idx { font-size: 13.5px; color: var(--lo); margin-left: auto; white-space: nowrap; font-variant-numeric: tabular-nums; }

/* ── 해외 상표 출원 선행신호 ── */
.tm-chips { display: flex; flex-wrap: wrap; gap: 7px; margin-bottom: 11px; }
.tm-chip { display: inline-flex; align-items: center; gap: 5px; font-size: 13px;
  background: color-mix(in srgb, var(--warning) 10%, transparent); border: 1px solid color-mix(in srgb, var(--warning) 28%, transparent);
  color: var(--hi); border-radius: var(--r-pill); padding: 4px 11px; }
.tm-chip-flag { font-size: 14.5px; }
.tm-chip-n { color: var(--gold); font-weight: 700; font-variant-numeric: tabular-nums; }
.tm-reads { margin: 4px 0 12px; padding: 11px 13px; background: color-mix(in srgb, var(--blue) 7%, transparent);
  border: 1px solid var(--border); border-left: 3px solid var(--champ); border-radius: var(--r-md); }
.tm-reads-h { font-size: 12.5px; font-weight: 800; color: var(--champ); margin-bottom: 8px; }
.tm-read { display: flex; gap: 10px; align-items: baseline; padding: 4px 0; font-size: 13.5px; }
.tm-read-brand { font-weight: 700; color: var(--hi); white-space: nowrap; min-width: 120px; }
.tm-read-txt { color: var(--mid); }
.tm-conf { display: inline-block; margin-right: 6px; padding: 1px 6px; border-radius: var(--r-sm);
           font-size: 11px; font-weight: 800; vertical-align: 1px; }
.tm-conf-hi  { background: color-mix(in srgb, var(--good) 22%, transparent); color: var(--good); }
.tm-conf-mid { background: color-mix(in srgb, var(--mid) 18%, transparent); color: var(--mid); }
.tm-basis { display: block; margin-top: 2px; font-size: 11.5px; color: var(--lo); }
.tm-unsure { margin-top: 9px; padding-top: 8px; border-top: 1px dashed var(--border);
             font-size: 12px; color: var(--lo); }
.tm-unsure-l { display: flex; flex-wrap: wrap; gap: 6px 14px; margin-top: 5px; }
.tm-unsure-i { font-size: 11.5px; }
.tm-unsure-i b { color: var(--mid); }
.tm-routine { opacity: .72; }
.tm-act { margin-top: 3px; font-size: 12.5px; color: var(--hi); }
.tm-act-k { display: inline-block; margin-right: 6px; padding: 1px 6px; border-radius: var(--r-sm);
  font-size: 10.5px; font-weight: 800; vertical-align: 1px;
  background: color-mix(in srgb, var(--good) 20%, transparent); color: var(--good); }
/* 다음 먹거리 — 여러 경쟁사가 같은 쪽으로 움직일 때만 올라오는 블록 */
.nb-wrap { margin: 4px 0 14px; padding: 13px 15px; border-radius: var(--r-md);
  background: color-mix(in srgb, var(--good) 7%, transparent);
  border: 1px solid color-mix(in srgb, var(--good) 26%, transparent);
  border-left: 3px solid var(--good); }
.nb-h { font-size: 13px; font-weight: 800; color: var(--good); }
.nb-head { font-size: 15px; font-weight: 800; color: var(--hi); margin: 7px 0 5px; }
.nb-body { font-size: 13px; color: var(--mid); line-height: 1.65; }
.nb-watchl { margin: 9px 0 4px; font-size: 12px; color: var(--lo);
  display: flex; flex-wrap: wrap; gap: 6px; align-items: center; }
.nb-w { background: color-mix(in srgb, var(--warning) 14%, transparent);
  border: 1px solid color-mix(in srgb, var(--warning) 30%, transparent);
  color: var(--hi); border-radius: var(--r-pill); padding: 2px 10px; font-size: 11.5px; }
.nb-ax { margin-top: 8px; padding: 7px 0 0; border-top: 1px solid var(--border); }
.nb-axh { display: flex; flex-wrap: wrap; gap: 8px; align-items: baseline; font-size: 13px; }
.nb-axh b { color: var(--hi); }
.nb-hot .nb-axh b { color: var(--good); }
.nb-cnt { font-size: 12px; color: var(--lo); font-variant-numeric: tabular-nums; }
.nb-cnt b { color: var(--good); }
.nb-cls { font-size: 11px; color: var(--lo); }
.nb-axb { font-size: 12px; color: var(--mid); margin-top: 2px; }
.nb-drill { cursor: pointer; border-radius: var(--r-md); margin-left: -8px; margin-right: -8px;
  padding-left: 8px; padding-right: 8px; transition: background .12s; }
.nb-drill:hover, .nb-drill:focus-visible { background: color-mix(in srgb, var(--good) 9%, transparent); }
.nb-go { font-size: 11.5px; color: var(--good); font-weight: 700; margin-left: auto; white-space: nowrap; }
.nb-axd { font-size: 11.5px; color: var(--lo); margin-top: 1px; }
.nb-note { margin-top: 10px; padding-top: 8px; border-top: 1px dashed var(--border);
  font-size: 11px; color: var(--lo); line-height: 1.6; }
.in-wrap { margin: 4px 0 14px; padding: 12px 14px; border-radius: var(--r-md);
           background: color-mix(in srgb, var(--champ) 6%, transparent);
           border: 1px solid color-mix(in srgb, var(--champ) 22%, transparent); }
.in-h { font-size: 13px; font-weight: 800; color: var(--champ); }
.in-sub { font-size: 11.5px; color: var(--lo); margin: 3px 0 9px; }
.in-row { padding: 7px 0; border-top: 1px solid var(--border); }
.in-row:first-of-type { border-top: 0; }
.in-row-dev { background: color-mix(in srgb, var(--critical) 6%, transparent);
              margin: 0 -8px; padding: 7px 8px; border-radius: var(--r-sm); }
.in-head { display: flex; gap: 8px; align-items: baseline; flex-wrap: wrap; font-size: 13.5px; }
.in-head b { color: var(--hi); }
.in-n { font-size: 11px; color: var(--lo); }
.in-tags { display: flex; flex-wrap: wrap; gap: 4px; margin: 4px 0 3px; }
.in-cls { font-size: 10.5px; padding: 1px 6px; border-radius: var(--r-sm);
          background: color-mix(in srgb, var(--mid) 14%, transparent); color: var(--mid); }
.in-dev { background: color-mix(in srgb, var(--critical) 20%, transparent);
          color: var(--critical); font-weight: 800; }
.in-goods { font-size: 11.5px; color: var(--mid); line-height: 1.5; }
/* 접이식 섹션 (백단 근거자료 — 기본 접기, 클릭 펼침) */
.collapse-sec > summary { list-style:none; cursor:pointer; display:flex; flex-direction:column; gap:3px;
  padding:10px 14px; background:var(--elevated); border:1px solid var(--border); border-radius:var(--r-md); }
.collapse-sec > summary::-webkit-details-marker { display:none; }
.collapse-title { font-size: 17px; font-weight:800; color:var(--hi); }
.collapse-title::before { content:"▸ "; color:var(--champ); font-weight:800; }
.collapse-sec[open] > summary .collapse-title::before { content:"▾ "; }
.collapse-sec > summary:hover { border-color:var(--champ); }
.collapse-body { margin-top:12px; }
.tm-list { display: flex; flex-direction: column; gap: 5px; }
.tm-row { display: flex; align-items: baseline; gap: 10px; padding: 6px 10px;
  background: var(--elevated); border: 1px solid var(--border); border-radius: var(--r-xs); font-size: 13.5px; }
.tm-date { color: var(--lo); font-variant-numeric: tabular-nums; white-space: nowrap; flex-shrink: 0; font-size: 14px; }
.tm-flag { flex-shrink: 0; }
.tm-brand { font-weight: 700; color: var(--hi); min-width: 120px; white-space: nowrap; flex-shrink: 0; }
.tm-mark { color: var(--mid); letter-spacing: 0.02em; }
.tm-ingr { display: block; margin-top: 2px; font-size: 11px; color: var(--text-secondary); letter-spacing: 0; }

/* ── 개요 성장 헤드라인 배너 ── */
.gh-band { display: flex; gap: 20px; flex-wrap: wrap; align-items: stretch;
  background: linear-gradient(120deg, color-mix(in srgb, var(--good) 7%, transparent), color-mix(in srgb, var(--blue) 5%, transparent));
  border: 1px solid var(--border); border-radius: var(--r-lg); padding: 16px 20px; margin-bottom: 18px; }
.gh-left { display: flex; flex-direction: column; justify-content: center; min-width: 190px;
  padding-right: 20px; border-right: 1px solid var(--border); }
.gh-label { font-size: 14px; color: var(--lo); letter-spacing: 0.02em; }
.gh-big { font-size: 38px; font-weight: 800; line-height: 1.05; margin: 4px 0; font-variant-numeric: tabular-nums; letter-spacing: -0.02em; }
.gh-sub { font-size: 13px; color: var(--mid); font-variant-numeric: tabular-nums; }
.gh-right { flex: 1; min-width: 240px; display: flex; flex-direction: column; gap: 8px; }
.gh-right-lbl { font-size: 14px; font-weight: 700; color: var(--mid); letter-spacing: 0.02em; }
.gh-chips { display: flex; flex-wrap: wrap; gap: 7px; }
.gh-chip { display: inline-flex; align-items: center; gap: 6px; cursor: pointer;
  background: var(--elevated); border: 1px solid var(--border); border-radius: var(--r-pill);
  padding: 5px 12px; font-size: 13.5px; color: var(--hi); transition: border-color 0.15s, background 0.15s; }
.gh-chip:hover { border-color: color-mix(in srgb, var(--good) 50%, transparent); background: color-mix(in srgb, var(--good) 8%, transparent); }
.gh-chip-flag { font-size: 15.5px; }
.gh-chip-name { font-weight: 700; }
.gh-chip-yoy { font-weight: 800; font-variant-numeric: tabular-nums; }
.gh-chip-ctx { font-size: 13.5px; color: var(--lo); }
@media (max-width: 640px) { .gh-left { border-right: none; padding-right: 0; } .gh-big { font-size: 30px; } }

/* ── 카테고리 대결 뷰 ── */
.catb-list { display: flex; flex-direction: column; gap: 12px; }
.catb-row { display: grid; grid-template-columns: 96px 1fr; gap: 12px 14px; align-items: center; }
.catb-name { font-size: 15px; font-weight: 700; color: var(--hi); text-align: right; }
.catb-bar-wrap { display: flex; align-items: center; gap: 10px; }
.catb-bar {
  height: 22px; border-radius: var(--r-sm); min-width: 3px;
  /* 막대 채움은 단색 — 그라디언트를 깔면 같은 길이가 끝 색 때문에 달라 보인다. */
  background: color-mix(in srgb, var(--blue) 48%, transparent);
  position: relative; display: flex; align-items: center;
}
.catb-bar-hi { position: absolute; left: 0; top: 0; height: 100%; border-radius: var(--r-sm) 0 0 var(--r-sm);
  background: color-mix(in srgb, var(--critical) 65%, transparent); }
.catb-cnt { font-size: 14px; color: var(--mid); white-space: nowrap; font-variant-numeric: tabular-nums; }
.catb-hi-cnt { color: var(--critical); font-weight: 700; margin-left: 2px; }
.catb-top { grid-column: 2; font-size: 14px; color: var(--lo); margin-top: -4px; }
.catb-top b { color: var(--mid); }
@media (max-width: 640px) { .catb-row { grid-template-columns: 70px 1fr; } .catb-name { font-size: 13.5px; } }

/* ── 해외 진출 플레이북 ── */
.pb-grid { display: grid; grid-template-columns: repeat(3, 1fr); gap: 12px; }
@media (max-width: 900px) { .pb-grid { grid-template-columns: repeat(2, 1fr); } }
@media (max-width: 600px) { .pb-grid { grid-template-columns: 1fr; } }
.pb-card {
  background: rgba(255,255,255,0.025); border: 1px solid var(--border);
  border-radius: var(--r-md); padding: 13px 14px; display: flex; flex-direction: column; gap: 9px;
}
.pb-head { display: flex; align-items: center; gap: 7px; flex-wrap: wrap; }
.pb-flag { font-size: 17px; }
.pb-name { font-size: 15.5px; font-weight: 800; color: var(--hi); }
.pb-stat { margin-left: auto; font-size: 14px; color: var(--lo); white-space: nowrap; font-variant-numeric: tabular-nums; }
.pb-chips { display: flex; flex-wrap: wrap; gap: 5px; align-items: center; }
.pb-chips-lbl { font-size: 13.5px; color: var(--lo); margin-right: 2px; }
.pb-chip {
  font-size: 14px; font-weight: 700; color: var(--good);
  background: color-mix(in srgb, var(--good) 12%, transparent); border: 1px solid color-mix(in srgb, var(--good) 30%, transparent);
  border-radius: var(--r-pill); padding: 2px 8px;
}
.pb-chips-empty { font-size: 14px; color: var(--lo); font-style: italic; }
.pb-moves { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 7px; }
.pb-moves li { font-size: 13.5px; line-height: 1.5; color: var(--mid); border-top: 1px solid var(--border); padding-top: 6px; }
.pb-moves li:first-child { border-top: 0; padding-top: 0; }
.pb-mv-b { font-weight: 800; color: var(--hi); }
.pb-mv-act { font-size: 13.5px; color: var(--violet); font-weight: 700; }
.pb-mv-ch { color: var(--good); font-weight: 700; }
.pb-moves a { color: var(--mid); text-decoration: none; }
.pb-moves a:hover { color: var(--accent); text-decoration: underline; }

/* ── 브리핑 아카이브 ── */
.bfa-list { display: flex; flex-direction: column; gap: 8px; }
.bfa-item { background: rgba(255,255,255,0.025); border: 1px solid var(--border); border-radius: var(--r-md); overflow: hidden; }
.bfa-sum { list-style: none; cursor: pointer; padding: 11px 14px; display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
.bfa-sum::-webkit-details-marker { display: none; }
.bfa-sum::before { content: '▸'; color: var(--lo); font-size: 13.5px; transition: transform .15s; }
.bfa-item[open] .bfa-sum::before { transform: rotate(90deg); }
.bfa-item[open] .bfa-sum { border-bottom: 1px solid var(--border); }
.bfa-badge { font-size: 14px; font-weight: 800; padding: 2px 9px; border-radius: var(--r-pill); }
.bfa-weekly { color: var(--blue); background: color-mix(in srgb, var(--blue) 14%, transparent); border: 1px solid color-mix(in srgb, var(--blue) 35%, transparent); }
.bfa-daily { color: var(--serious); background: color-mix(in srgb, var(--serious) 16%, transparent); border: 1px solid color-mix(in srgb, var(--serious) 38%, transparent); }
.bfa-date { font-size: 14.5px; font-weight: 700; color: var(--hi); font-variant-numeric: tabular-nums; }
.bfa-period { font-size: 13px; color: var(--lo); }
.bfa-stat { font-size: 13px; color: var(--mid); margin-left: auto; white-space: nowrap; }
.bfa-body { padding: 6px 16px 16px; }
.bfa-h { margin: 14px 0 6px; font-size: 15px; color: var(--accent); font-weight: 800; }
.bfa-h:first-child { margin-top: 4px; }
.bfa-ul { margin: 0 0 4px; padding-left: 4px; list-style: none; }
.bfa-ul li { position: relative; padding-left: 14px; margin: 4px 0; font-size: 14.5px; line-height: 1.6; color: var(--hi); }
.bfa-ul li::before { content: '·'; position: absolute; left: 3px; color: var(--accent); font-weight: 700; }
.bfa-p { margin: 3px 0; font-size: 14px; color: var(--mid); line-height: 1.6; padding-left: 8px; }
.bfa-body strong { color: var(--hi); font-weight: 800; }

/* ── 시장 종합 인사이트 (대응/기회/점검 3버킷) ── */
.market-body { display: grid; grid-template-columns: 1fr 1fr; gap: 14px; }
@media (max-width: 800px) { .market-body { grid-template-columns: 1fr; } }
.market-empty { color: var(--lo); font-size: 14.5px; padding: 8px; grid-column: 1 / -1; }
.market-sec {
  background: var(--bg); border: 1px solid var(--border); border-radius: var(--r-sm);
  padding: 14px 16px; border-left: 3px solid var(--border);
}
/* 대응해야 할 것: 최우선 → full-width + 적색 긴급 */
.market-sec.respond {
  grid-column: 1 / -1;
  background: linear-gradient(180deg, color-mix(in srgb, var(--critical) 10%, transparent), color-mix(in srgb, var(--critical) 3%, transparent));
  border: 1px solid color-mix(in srgb, var(--critical) 28%, transparent); border-left: 3px solid var(--high);
}
.market-sec.opportunity { border-left-color: var(--good); }
.market-sec.check { border-left-color: var(--gold); }
.market-sec-h {
  font-size: 14px; font-weight: 800; letter-spacing: 0.06em; margin-bottom: 8px;
}
.market-sec-h.respond { color: var(--critical); }
.market-sec-h.opportunity { color: var(--good); }
.market-sec-h.check { color: var(--gold); }
.market-sec-b { font-size: 15px; line-height: 1.72; color: var(--hi); }
.market-list { margin: 0; padding-left: 4px; list-style: none; }
.market-list li {
  font-size: 15px; line-height: 1.64; color: var(--hi);
  padding: 5px 0 5px 18px; position: relative;
}
.market-sec.respond .market-list li::before { content: '▸'; color: var(--high); }
.market-sec.opportunity .market-list li::before { content: '▸'; color: var(--good); }
.market-sec.check .market-list li::before { content: '▸'; color: var(--gold); }
.market-list li::before { position: absolute; left: 2px; font-weight: 700; }

/* ── Insight Cards ── */
.insight-grid { display: grid; grid-template-columns: repeat(3, 1fr); gap: 12px; }
@media (max-width: 1100px) { .insight-grid { grid-template-columns: 1fr 1fr; } }
@media (max-width: 700px)  { .insight-grid { grid-template-columns: 1fr; } }
.insight-card {
  border: 1px solid var(--border);
  border-radius: var(--r-xs);
  padding: 14px;
  background: var(--elevated);
  transition: border-color 0.15s;
  position: relative;
  overflow: hidden;
}
.insight-card::before {
  content: '';
  position: absolute; top: 0; left: 0;
  width: 2px; height: 100%;
  background: var(--gold);
  opacity: 0.45;
  transition: opacity 0.15s;
}
.insight-card:hover { border-color: var(--bhi); }
.insight-card:hover::before { opacity: 1; }
.insight-hdr { display: flex; align-items: center; gap: 6px; margin-bottom: 10px; flex-wrap: wrap; }
.insight-brand { font-size: 14.5px; font-weight: 700; color: var(--hi); }
.insight-badge {
  font-size: 13.5px; font-weight: 700; padding: 2px 7px;
  border-radius: var(--r-xs); white-space: nowrap; letter-spacing: 0.06em;
}
.insight-badge-act          { color: var(--bg); }
.insight-badge-high-hot     { background: color-mix(in srgb, var(--serious) 18%, transparent); color: var(--serious); }
.insight-badge-high-warm    { background: color-mix(in srgb, var(--blue) 18%, transparent); color: var(--champ); }
.insight-badge-high-low     { background: color-mix(in srgb, var(--baseline) 50%, transparent); color: var(--mid); }
.insight-strategy {
  font-size: 14px; color: var(--hi); line-height: 1.6; margin-bottom: 10px;
  padding: 10px 12px; background: var(--bg); border-radius: var(--r-xs);
  border-left: 2px solid color-mix(in srgb, var(--blue) 35%, transparent);
}
.insight-strat-sec { margin-bottom: 8px; }
.insight-strat-sec:last-child { margin-bottom: 0; }
.insight-strat-h {
  font-size: 13.5px; font-weight: 800; letter-spacing: 0.04em;
  color: var(--blue); margin-bottom: 3px;
}
.insight-strat-h.watch { color: var(--gold); }
.insight-strat-body { font-size: 14px; color: var(--hi); line-height: 1.6; }
/* v2: 요약 클램프 + 더보기 */
.insight-strategy.clamp { max-height: 48px; overflow: hidden; position: relative; }
.insight-strategy.clamp::after { content:""; position:absolute; left:0; right:0; bottom:0; height:28px;
  background:linear-gradient(transparent, var(--ink)); pointer-events:none; }
.insight-strategy.expanded { max-height: none; }
.insight-strategy.expanded::after { display:none; }
.insight-more { background:none; border:none; color:var(--champ); font-size: 14px; font-family:var(--mono);
  cursor:pointer; padding:2px 0 8px; letter-spacing:.04em; }
.insight-more:hover { color:var(--champ2); }
.insight-src { font-size: 14px; color:var(--lo); cursor:pointer; padding-top:8px; border-top:1px solid var(--border); margin-top:8px; }
.insight-src:hover { color:var(--champ); }
.insight-markets { display: flex; gap: 8px; flex-wrap: wrap; margin-bottom: 8px; }
.insight-market-item { font-size: 14px; color: var(--mid); display: flex; align-items: center; gap: 3px; }
.insight-market-item.mkt-click {
  cursor: pointer; padding: 1px 6px; border-radius: var(--r-xs);
  border: 1px solid transparent; transition: border-color 0.15s, background 0.15s;
}
.insight-market-item.mkt-click:hover {
  border-color: color-mix(in srgb, var(--warning) 40%, transparent); background: color-mix(in srgb, var(--warning) 8%, transparent);
}
.insight-market-cnt { font-weight: 700; color: var(--hi); font-variant-numeric: tabular-nums; }
.insight-articles-hdr {
  font-size: 13.5px; font-weight: 700; text-transform: uppercase;
  letter-spacing: 0.1em; color: var(--lo); margin-bottom: 6px;
  padding-top: 8px; border-top: 1px solid var(--border);
}
.insight-art-row {
  display: flex; align-items: flex-start; gap: 6px;
  padding: 4px 0; border-top: 1px solid var(--border); font-size: 14px;
}
.insight-art-imp { width: 5px; height: 5px; border-radius: 50%; flex-shrink: 0; margin-top: 4px; }
.insight-art-title { flex: 1; color: var(--hi); line-height: 1.4; }
.insight-art-meta  { color: var(--lo); white-space: nowrap; font-size: 13px; font-variant-numeric: tabular-nums; }
.insight-art-link  { color: var(--blue); font-size: 13px; white-space: nowrap; }
.insight-art-link:hover { color: var(--gold); }

/* ══════════ COMMAND CENTER (개편) ══════════ */
.mast { display:flex; align-items:center; gap:16px; padding:18px 4px 12px; }
.mast .mk { display:flex; align-items:baseline; gap:11px; }
.mast .sq { width:9px; height:9px; background:var(--champ); transform:rotate(45deg); box-shadow:0 0 12px color-mix(in srgb, var(--blue) 60%, transparent); }
.mast h1 { font-family:var(--font-display); font-size:16px; margin:0; font-weight:700; letter-spacing:.32em; color:var(--hi); }
.mast h1 span { color:var(--champ); }
.mast .live { font-family:var(--mono); font-size: 13.5px; color:var(--teal); letter-spacing:.12em; display:flex; align-items:center; gap:7px; }
.mast .live .bl { width:6px; height:6px; border-radius:50%; background:var(--teal); box-shadow:0 0 8px var(--teal); animation:cc-bl 1.8s infinite; }
@keyframes cc-bl { 0%,100%{opacity:1} 50%{opacity:.25} }
.mast .sp { flex:1; }
.mast .clk { font-family:var(--mono); font-size: 14px; color:var(--lo); letter-spacing:.06em; }

/* segmented tabs (골드 언더라인) */
/* 🔴 탭이 9개다. flex 기본값은 nowrap 이라 좁은 화면에서 버튼이 찌그러지거나
   화면 밖으로 밀려 나간다 — '점검' 탭을 더하면서 실제로 그 선을 넘었다.
   줄바꿈 대신 가로 스크롤로 둔다(줄바꿈하면 탭 바 높이가 들쭉날쭉해져
   아래 본문이 위아래로 튄다). 스크롤바는 숨기고 버튼은 안 찌그러지게 고정. */
.tabbar-tabs { display:flex; gap:2px; overflow-x:auto; -webkit-overflow-scrolling:touch;
  scrollbar-width:none; -ms-overflow-style:none; }
.tabbar-tabs::-webkit-scrollbar { display:none; }
.tab-btn { position:relative; font-family:var(--mono); font-size: 13px; letter-spacing:.13em; background:none;
  border:none; color:var(--lo); padding:11px 16px; cursor:pointer; text-transform:uppercase;
  white-space:nowrap; flex:0 0 auto; }
.tab-btn:hover { color:var(--mid); }
.tab-btn.active { color:var(--hi); }
.tab-btn.active::after { content:""; position:absolute; left:14px; right:14px; bottom:-1px; height:2px;
  background:var(--champ); box-shadow:0 0 10px color-mix(in srgb, var(--blue) 50%, transparent); }

/* eyebrow section label */
.eyebrow { display:flex; align-items:center; gap:12px; margin:24px 0 13px; }
.eyebrow .lab { font-family:var(--mono); font-size: 13.5px; letter-spacing:.22em; color:var(--champ-d); text-transform:uppercase; white-space:nowrap; }
.eyebrow .rule { flex:1; height:1px; background:var(--bhi); }
.eyebrow .rt { font-family:var(--mono); font-size: 13px; color:var(--lo); letter-spacing:.06em; }
.eyebrow .rt.jump { color:var(--champ); cursor:pointer; }
.box { background:var(--ink); border:1px solid var(--border); border-radius:var(--r-sm); overflow:hidden; }
.hud { position:relative; }
.hud::before, .hud::after { content:""; position:absolute; width:13px; height:13px; pointer-events:none; opacity:.55; z-index:3; }
.hud::before { left:9px; top:34px; border-left:1px solid var(--champ); border-top:1px solid var(--champ); }
.hud::after { right:9px; bottom:9px; border-right:1px solid var(--champ); border-bottom:1px solid var(--champ); }
.box .ph { display:flex; align-items:center; gap:8px; padding:11px 14px; border-bottom:1px solid var(--border);
  font-family:var(--mono); font-size: 13px; letter-spacing:.15em; color:var(--mid); text-transform:uppercase; }
.box .ph .c { margin-left:auto; color:var(--lo); letter-spacing:.05em; }

/* synthesis */
.synth { display:grid; grid-template-columns:1.5fr 1fr; border:1px solid var(--border); border-radius:var(--r-sm); overflow:hidden;
  background:linear-gradient(120deg, color-mix(in srgb, var(--blue) 5%, transparent), transparent 55%); }
.synth .lead { padding:22px 26px; border-right:1px solid var(--border); }
.synth .lead .tl { font-family:var(--mono); font-size: 13px; letter-spacing:.2em; color:var(--champ); text-transform:uppercase; margin-bottom:12px; }
.synth .lead h2 { font-family:var(--font-display); font-size:22px; line-height:1.4; margin:0; font-weight:650; letter-spacing:-.01em;
  border-left:2px solid var(--champ); padding-left:16px; color:var(--hi); }
.synth .lead h2 b { color:var(--champ2); }
.synth .lead .synth-body { font-size: 14.5px; line-height:1.7; color:var(--mid); margin:14px 0 0; max-width:64ch; }
.synth .lead .synth-body b { color:var(--hi); font-weight:600; }
.synth .lead .synth-facts { display:flex; gap:10px; flex-wrap:wrap; margin-top:14px; }
.synth .lead .sf { font-family:var(--mono); font-size: 14px; color:var(--hi); background:color-mix(in srgb, var(--blue) 8%, transparent);
  border:1px solid var(--border); border-radius:var(--r-sm); padding:5px 11px; display:inline-flex; gap:7px; align-items:baseline; }
.synth .lead .sf i { font-style:normal; font-size: 13.5px; letter-spacing:.1em; color:var(--champ-d); text-transform:uppercase; }
.synth .lead .by { font-family:var(--mono); font-size: 13px; color:var(--lo); margin-top:16px; letter-spacing:.05em; }
.synth .cols { display:flex; flex-direction:column; }
.synth .scol { padding:12px 20px; border-bottom:1px solid var(--border); }
.synth .scol:last-child { border-bottom:none; }
.synth .scol .h { font-family:var(--mono); font-size: 13px; letter-spacing:.13em; text-transform:uppercase; margin-bottom:5px; display:flex; gap:7px; align-items:center; }
.synth .scol .h::before { content:""; width:5px; height:5px; border-radius:50%; }
.scol.respond .h { color:var(--coral); } .scol.respond .h::before { background:var(--coral); }
.scol.opportunity .h { color:var(--champ); } .scol.opportunity .h::before { background:var(--champ); }
.scol.check .h { color:var(--teal); } .scol.check .h::before { background:var(--teal); }
.synth .scol ul { margin:0; padding-left:15px; }
.synth .scol li { font-size: 13.5px; color:var(--mid); line-height:1.5; margin-bottom:2px; }

/* metric rail */
/* 🔴 6열 고정이면 폰에서 글자가 세로로 터진다 — 실측 390px 에서 "직전 동기"가
   "직전 동 / 기"로 쪼개졌다. 칸 수를 폭에 따라 줄인다. auto-fit 을 안 쓰는 이유는
   칸마다 숫자 길이가 달라 제멋대로 접히기 때문이다 — 단계를 손으로 정한다. */
.rail { display:grid; grid-template-columns:repeat(6,1fr); border:1px solid var(--border); border-radius:var(--radius-sm); overflow:hidden; margin-top:14px; }
@media (max-width: 1100px) { .rail { grid-template-columns:repeat(3,1fr); } }
@media (max-width: 560px)  { .rail { grid-template-columns:repeat(2,1fr); } }
@media (max-width: 360px)  { .rail { grid-template-columns:1fr; } }
.met { padding:13px 16px; border-right:1px solid var(--border); position:relative; transition:background 0.18s ease; }
.met:last-child { border-right:none; }
/* 칸이 접히면 '마지막 칸'이 줄 끝이 아니므로, 줄 끝 칸의 세로선을 따로 지운다.
   안 지우면 접힌 줄 오른쪽에 선이 떠 있는다. 아래선은 접힌 줄 사이를 갈라 준다. */
@media (max-width: 1100px) {
  .rail .met:nth-child(3n) { border-right:none; }
  .rail .met:nth-child(-n+3) { border-bottom:1px solid var(--border); }
}
@media (max-width: 560px) {
  .rail .met { border-right:1px solid var(--border); border-bottom:1px solid var(--border); }
  .rail .met:nth-child(2n) { border-right:none; }
  .rail .met:nth-child(n+5) { border-bottom:none; }
  /* 지표가 홀수개로 끝나면 마지막 칸 옆에 테두리만 있는 빈 상자가 남는다
     (실측 390px: 지표 5개 → 3번째 줄에 빈 칸 1개). 마지막 하나는 가로로 편다. */
  .rail .met:last-child:nth-child(odd) { grid-column:1 / -1; border-right:none; border-bottom:none; }
}
@media (max-width: 360px) {
  .rail .met { border-right:none; }
  .rail .met:last-child { border-bottom:none; }
}
/* 증감 줄은 숫자와 캡션이 한 덩어리다 — 좁으면 캡션만 아래로 내린다.
   "▼ 11% / vs 직전 동기" 는 읽히지만 "▼ vs 직전 동 / 11% 기" 는 안 읽힌다. */
@media (max-width: 1100px) {
  .met .d { flex-wrap:wrap; gap:0 5px; }
  .met .d .cap { flex-basis:100%; }
}
.met:hover { background:color-mix(in srgb, var(--blue) 7%, transparent); }
.met .l { font-family:var(--mono); font-size: 11px; letter-spacing:.12em; color:var(--lo); text-transform:uppercase; }
.met .v { font-family:var(--mono); font-size:25px; font-weight:700; margin-top:5px; letter-spacing:-.02em; color:var(--hi); }
.met .d { font-family:var(--mono); font-size: 13.5px; margin-top:2px; display:flex; align-items:center; gap:5px; }
.met .d.pos { color:var(--teal); } .met .d.neg { color:var(--coral); } .met .d.neu { color:var(--lo); }
.met .d .cap { color:var(--lo); }
.met .spark { display:block; width:100%; height:20px; margin-top:6px; overflow:visible; }
.met .spark path { fill:none; stroke:var(--champ); stroke-width:1.4; vector-effect:non-scaling-stroke; }
.met .spark .fill { fill:color-mix(in srgb, var(--blue) 10%, transparent); stroke:none; }
.met .spark .end { fill:var(--champ); }

/* command grid */
.cmd { display:grid; grid-template-columns:250px minmax(0,1fr) 232px; gap:14px; align-items:start; }
.cmd > .box, .cmd > div { min-width:0; }
.stream { max-height:520px; overflow:auto; }
.ev { padding:11px 14px; border-bottom:1px solid var(--border); cursor:pointer; }
.ev:hover { background:var(--ink2); }
.ev .m { display:flex; align-items:center; gap:6px; font-family:var(--mono); font-size: 11px; color:var(--lo); letter-spacing:.04em; margin-bottom:5px; text-transform:uppercase; }
.ev .t { font-size: 14px; line-height:1.4; color:var(--hi); }
.ev .vb { font-family:var(--mono); font-size: 10px; font-weight:700; padding:2px 6px; border-radius:var(--r-xs); letter-spacing:.04em; margin-left:auto; white-space:nowrap; }
.vb-real { background:color-mix(in srgb, var(--aqua) 15%, transparent); color:var(--teal); }
.vb-pr { background:color-mix(in srgb, var(--critical) 15%, transparent); color:var(--coral); }
.vb-latent { background:color-mix(in srgb, var(--blue) 16%, transparent); color:var(--champ); }
.dot-h { color:var(--coral); } .dot-m { color:var(--amber); } .dot-l { color:var(--teal); }

/* composite leaderboard */
.lb { max-height:520px; overflow:auto; }
.lb .r { display:flex; align-items:center; gap:9px; padding:9px 12px; border-bottom:1px solid var(--border); cursor:pointer; }
.lb .r:hover { background:var(--ink2); }
.lb .rk { font-family:var(--mono); font-size: 13px; color:var(--lo); width:14px; }
.lb .nm { font-size: 13.5px; flex:1; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; color:var(--hi); }
.lb .subs { display:flex; gap:2px; height:20px; align-items:flex-end; width:38px; flex-shrink:0; }
.lb .subs i { flex:1; border-radius:var(--r-xs); min-height:1px; }
.sub-mom { background:var(--violet); } .sub-fin { background:var(--teal); } .sub-tm { background:var(--champ); } .sub-dem { background:var(--amber); }
.lb .sc { font-family:var(--mono); font-size:15px; font-weight:700; width:26px; text-align:right; color:var(--hi); }
.lb .lb-tr { font-family:var(--mono); font-size: 13px; font-weight:700; margin-left:5px; width:26px; text-align:left; }
.lb-key { display:flex; gap:13px; flex-wrap:wrap; padding:10px 12px; font-family:var(--mono); font-size: 13px; color:var(--lo); letter-spacing:.03em; border-top:1px solid var(--border); }
.lb-key span { display:inline-flex; align-items:center; cursor:default; }
.lb-key i { display:inline-block; width:9px; height:9px; border-radius:var(--r-xs); margin-right:5px; vertical-align:middle; }

/* market + heatmap duo */
.duo { display:grid; grid-template-columns:minmax(0,1fr) minmax(0,1.4fr); gap:14px; align-items:start; }
.duo .box > div:not(.ph) { padding:6px 8px; }
.mkl .mk-row { display:flex; align-items:center; gap:11px; padding:10px 12px; border-bottom:1px solid var(--border); cursor:pointer; }
.mkl .mk-row:hover { background:var(--ink2); }
.mkl .flag { font-size:16px; } .mkl .nm { font-weight:600; font-size: 14px; color:var(--hi); }
.mkl .why { color:var(--lo); font-size: 13.5px; } .mkl .yoy { margin-left:auto; font-family:var(--mono); font-weight:700; color:var(--teal); }
.cmd-2 { grid-template-columns: 1fr 300px; }   /* 지도 제거 → 무브 | 스코어 2열 */
/* .rail 은 여기서 빼고 제 정의 옆(`metric rail` 블록)에 모았다. 이 규칙이 파일
   뒤쪽에 있어서, 앞에서 선언한 560px·360px 분기를 같은 특정도로 덮어썼다 —
   실측으로 뷰포트 544px 에서도 3열이 유지됐다. 같은 선택자를 두 곳에서 손대면
   어느 쪽이 이기는지는 '나중에 쓴 쪽'이라 읽는 사람이 알 길이 없다. */
@media (max-width:1080px){ .cmd,.cmd-2,.duo,.synth{ grid-template-columns:1fr; } }

/* ── 기회 스토리 카드 (핵심 서사: 나라·브랜드·무브·제품·성과 → 우리가 할 것) ── */
.ostory-grid { display:grid; grid-template-columns:repeat(auto-fill, minmax(340px,1fr)); gap:12px; margin-bottom:16px; }
.ostory { background:var(--surface); border:1px solid var(--border); border-left:3px solid var(--champ);
  border-radius:var(--radius); padding:13px 15px; cursor:pointer; transition:transform .15s ease, box-shadow .15s ease, border-color .15s ease; }
.ostory:hover { transform:translateY(-2px); box-shadow:0 6px 20px rgba(0,0,0,.4); border-left-color:var(--champ2); }
.os-head { display:flex; align-items:center; gap:8px; margin-bottom:9px; }
.os-loc { font-size: 14px; color:var(--mid); }
.os-brand { font-size:15px; font-weight:700; color:var(--hi); }
.os-neg { font-family:var(--mono); font-size: 13px; font-weight:700; color:var(--coral);
  background:color-mix(in srgb, var(--critical) 12%, transparent); border-radius:var(--r-xs); padding:1px 6px; }
.os-score { margin-left:auto; font-family:var(--mono); font-size:16px; font-weight:800; color:var(--champ); }
.os-loc b { color:var(--hi); font-size:15px; font-weight:700; }
/* BLUF 판독(결론) */
.os-verdict { font-size: 14px; font-weight:800; padding:6px 10px; border-radius:var(--r-sm);
  border-left:3px solid; background:rgba(255,255,255,.03); margin-bottom:11px; cursor:help; }
.os-read-hot { color:var(--coral); border-left-color:var(--coral); background:color-mix(in srgb, var(--critical) 10%, transparent); }
.os-read-opp { color:var(--champ2); border-left-color:var(--champ); background:color-mix(in srgb, var(--blue) 10%, transparent); }
.os-read-stealth { color:var(--teal); border-left-color:var(--teal); background:color-mix(in srgb, var(--aqua) 10%, transparent); }
.os-read-grow { color:var(--mid); border-left-color:var(--border); background:rgba(255,255,255,.03); }
/* 섹션(제품·왜·포지션) */
.os-sec { margin-bottom:10px; }
.os-k { font-family:var(--mono); font-size: 11px; letter-spacing:.07em; color:var(--lo);
  text-transform:uppercase; margin-bottom:4px; }
.os-prod { font-size: 16px; font-weight:700; color:var(--hi); line-height:1.35; }
.os-rank { font-family:var(--mono); font-size: 13.5px; color:var(--coral); font-weight:700; margin-top:3px; }
.os-rank b { color:var(--coral); font-size: 15px; }
.os-why { display:flex; flex-wrap:wrap; gap:5px; }
.os-wchip { font-size: 13px; font-weight:600; color:var(--champ2); background:color-mix(in srgb, var(--blue) 12%, transparent);
  border:1px solid color-mix(in srgb, var(--blue) 25%, transparent); border-radius:var(--r-sm); padding:2px 7px; }
.os-ing { display:inline-block; font-family:var(--mono); font-size: 13px; color:var(--mid);
  background:rgba(255,255,255,.04); border:1px solid var(--border); border-radius:var(--r-sm); padding:1px 6px; }
.os-pos { font-family:var(--mono); font-size: 13px; color:var(--mid); margin-bottom:3px; line-height:1.5; }
.os-tag { font-size: 11px; font-weight:800; padding:1px 6px; border-radius:var(--r-sm); margin-right:6px; }
.os-tag.our { color:var(--teal); background:color-mix(in srgb, var(--aqua) 14%, transparent); }
.os-tag.exp { color:var(--champ); background:color-mix(in srgb, var(--blue) 14%, transparent); }
.os-move { font-size: 13px; color:var(--lo); line-height:1.4; margin-bottom:2px; }
.os-move .os-act { color:var(--mid); font-weight:700; }
.os-src { color:var(--champ); font-size: 13.5px; white-space:nowrap; text-decoration:none; }
.os-src:hover { text-decoration:underline; }
.os-dim { color:var(--lo); font-style:italic; font-weight:400; }
.os-action { display:flex; gap:8px; align-items:baseline; margin-top:11px; padding-top:10px;
  border-top:1px dashed var(--border); }
.os-ac-k { flex-shrink:0; font-size: 14px; font-weight:800; color:var(--champ); white-space:nowrap; }
.os-ac-v { flex:1; font-size: 15px; font-weight:700; color:var(--hi); }

/* ── v2: 액션 배너 (최우선 정보, 크게) ── */
.action-banner { display:flex; gap:16px; align-items:flex-start;
  background:linear-gradient(100deg, color-mix(in srgb, var(--blue) 6%, transparent), color-mix(in srgb, var(--blue) 1%, transparent) 60%);
  border:1px solid color-mix(in srgb, var(--blue) 22%, transparent); border-left:4px solid var(--champ);
  border-radius:var(--radius); padding:16px 20px; margin-bottom:14px; }
.action-banner .ab-label { font-family:var(--mono); font-size: 13.5px; font-weight:800; letter-spacing:.06em;
  color:var(--champ); white-space:nowrap; padding-top:2px; min-width:150px; text-transform:uppercase; }
.action-banner .ab-list { margin:0; padding:0; list-style:none; flex:1; display:flex; flex-direction:column; gap:10px; }
.action-banner .ab-list li { font-size: 16px; font-weight:600; line-height:1.5; color:var(--hi); position:relative; padding-left:16px; }
.action-banner .ab-list li::before { content:"›"; position:absolute; left:0; color:var(--coral); font-weight:800; }
.action-banner .ab-list li .insight-badge { margin-left:7px; vertical-align:middle; }
.action-banner .ab-label .ab-sub { display:block; font-size: 11px; font-weight:600; color:var(--lo);
  letter-spacing:0; text-transform:none; margin-top:3px; }
.action-banner .ab-list li { display:flex; gap:9px; align-items:baseline; padding-left:0; }
.action-banner .ab-list li::before { content:none; }
.ab-day { flex:0 0 auto; font-family:var(--mono); font-size: 12px; font-weight:800; color:var(--champ);
  background:color-mix(in srgb, var(--blue) 14%, transparent); border-radius:var(--r-sm); padding:2px 7px; min-width:34px; text-align:center; }
.ab-txt { flex:1; }
@media (max-width:760px){ .action-banner{ flex-direction:column; gap:8px; } }
/* ── 지금 대응 '근거 보기' ── */
.ab-ev { margin-top:7px; font-weight:400; }
.ab-ev > summary { display:inline-flex; align-items:center; gap:6px; cursor:pointer; list-style:none;
  font-size: 13px; font-weight:700; color:var(--champ); font-family:var(--mono);
  border:1px solid var(--border); border-radius:var(--r-sm); padding:3px 10px; width:fit-content;
  background:var(--elevated); transition:all .12s; }
.ab-ev > summary::-webkit-details-marker { display:none; }
.ab-ev > summary::before { content:"▸"; color:var(--coral); }
.ab-ev[open] > summary::before { content:"▾"; }
.ab-ev > summary:hover { border-color:var(--champ); color:var(--hi); }
.ab-ev-brand { color:var(--champ2); font-weight:800; }
.ab-ev-body { margin-top:9px; padding:11px 13px; background:var(--deep); border:1px solid var(--border);
  border-radius:var(--r-md); }
.ab-ev-sig { display:flex; flex-wrap:wrap; gap:7px; margin-bottom:10px; }
.ev-chip { font-size: 13px; font-weight:600; color:var(--mid); background:var(--elevated);
  border:1px solid var(--border); border-radius:var(--r-sm); padding:4px 9px; }
.ev-chip b { color:var(--hi); font-weight:800; }
.ev-chip .ev-sub { color:var(--lo); font-size: 11.5px; margin-left:5px; }
.ab-ev-arts { margin:0 0 9px; padding:0; list-style:none; display:flex; flex-direction:column; gap:6px; }
.ab-ev-arts li { font-size: 13.5px; color:var(--mid); line-height:1.45; padding-left:0; }
.ab-ev-arts li::before { content:none; }
.ev-date { font-family:var(--mono); font-size: 12px; color:var(--champ); margin-right:4px; }
.ev-ttl { color:var(--hi); }
.ev-src { color:var(--lo); font-size: 12px; margin-left:5px; }
.ev-link { color:var(--teal); text-decoration:none; font-weight:800; margin-left:3px; }
.ev-all { font-size: 12.5px; font-weight:700; color:var(--champ); font-family:inherit; cursor:pointer;
  background:none; border:none; padding:0; }
.ev-all:hover { color:var(--hi); text-decoration:underline; }

/* ── v2: 통합 범례 ── */
.legend { border:1px solid var(--border); border-radius:var(--radius); background:var(--ink); margin-bottom:16px; }
.legend > summary { cursor:pointer; list-style:none; padding:9px 14px; font-family:var(--mono); font-size: 14px;
  letter-spacing:.08em; color:var(--mid); text-transform:uppercase; }
.legend > summary::-webkit-details-marker { display:none; }
.legend .lg-hint { color:var(--lo); }
.legend .lg-body { display:flex; flex-wrap:wrap; gap:8px 22px; padding:4px 16px 14px; }
.lg-grp { display:flex; align-items:center; gap:8px; flex-wrap:wrap; }
.lg-t { font-family:var(--mono); font-size: 13px; letter-spacing:.08em; color:var(--champ-d); text-transform:uppercase; }
.lg-item { display:inline-flex; align-items:center; gap:5px; font-size: 13px; color:var(--mid); }
.lg-dot { width:9px; height:9px; border-radius:var(--r-xs); display:inline-block; }

/* ── v2: 시각 위계 강화 (섹션타이틀·이벤트 헤드라인) ── */
.section-title { font-size: var(--fs-title); }
.ev .t { font-size: 14.5px; font-weight: 500; }
.synth .lead h2 { font-size: var(--fs-hero); }
"""

_WORLDMAP_CSS = """
/* ── World Map ── */
.wm-section { background: var(--page); border-color: color-mix(in srgb, var(--blue) 30%, transparent); }
.wm-section .section-title { color: var(--text-secondary); border-bottom-color: color-mix(in srgb, var(--blue) 30%, transparent); }
.wm-section .section-sub   { color: var(--text-muted); }
.worldmap-container {
  position: relative;
  overflow: hidden;
  border-radius: var(--r-sm);
  background: var(--page);
  line-height: 0;
  border: 1px solid color-mix(in srgb, var(--blue) 25%, transparent);
  box-shadow: 0 0 40px color-mix(in srgb, var(--blue) 20%, transparent), inset 0 0 60px rgba(0,0,0,0.4);
}
#worldmap-canvas {
  display: block;
  position: relative;
  z-index: 1;
  background: transparent;
}
.wm-tooltip {
  position: absolute;
  background: color-mix(in srgb, var(--page) 97%, transparent);
  color: var(--text-primary);
  padding: 7px 14px;
  border-radius: var(--r-sm);
  font-size: 13.5px;
  font-weight: 500;
  pointer-events: none;
  display: none;
  white-space: nowrap;
  border: 1px solid color-mix(in srgb, var(--blue) 30%, transparent);
  box-shadow: 0 4px 20px rgba(0,0,0,0.7), 0 0 10px color-mix(in srgb, var(--blue) 10%, transparent);
  z-index: 10;
  line-height: 1.8;
  font-family: monospace;
}
.wm-legend-overlay {
  position: absolute;
  top: 10px; right: 12px;
  display: flex; flex-direction: column; gap: 5px; z-index: 5;
  background: color-mix(in srgb, var(--page) 85%, transparent);
  padding: 8px 12px;
  border-radius: var(--r-sm);
  border: 1px solid color-mix(in srgb, var(--blue) 30%, transparent);
  line-height: 1.5;
}
.wm-lo-row { display: flex; gap: 10px; }
.wm-lo-item {
  font-size: 13px; font-family: monospace; font-weight: 700;
  letter-spacing: 0.5px; opacity: 0.85;
}
.wm-lo-size {
  font-size: 13.5px; font-family: monospace; opacity: 0.7;
  color: var(--text-muted); letter-spacing: 0.3px;
}
.wm-lo-high { color: var(--critical); }
.wm-lo-med  { color: var(--warning); }
.wm-lo-low  { color: var(--aqua); }
.wm-lo-hint {
  margin-top: 5px; padding-top: 5px; border-top: 1px solid rgba(255,255,255,0.08);
  font-size: 13.5px; font-family: monospace; color: var(--text-secondary); letter-spacing: 0.2px;
}
/* ── HIGH 기사 하단 알림 스트립 ── */
.wm-alert-strip { margin-top: 14px; }
.wm-alert-head {
  font-size: 13px; font-weight: 800; color: var(--critical);
  letter-spacing: 0.1em; text-transform: uppercase;
  margin-bottom: 10px; display: flex; align-items: center; gap: 6px;
}
/* 카드 그리드 → 한 줄 리스트. 같은 기사가 기록 탭에 전부 있으므로 여기선 훑기만 하면 된다. */
.wm-alert-grid { border: 1px solid color-mix(in srgb, var(--blue) 16%, transparent); border-radius: var(--r-md); overflow: hidden; }
.wm-alert-line {
  display: grid; grid-template-columns: 116px 84px 1fr 52px;
  align-items: center; gap: 12px;
  padding: 10px 14px; cursor: pointer;
  border-bottom: 1px solid color-mix(in srgb, var(--blue) 12%, transparent);
  border-left: 3px solid var(--critical);
  transition: background 0.12s;
}
.wm-alert-line:last-child { border-bottom: 0; }
.wm-alert-line:hover { background: color-mix(in srgb, var(--blue) 9%, transparent); }
.wm-l-brand { font-size: 14.5px; font-weight: 700; color: var(--blue);
  white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.wm-l-cc { font-size: 13.5px; font-weight: 600; color: var(--text-secondary); white-space: nowrap; }
.wm-l-title { font-size: 14.5px; color: var(--text-primary); line-height: 1.5;
  white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.wm-l-date { font-size: 13px; color: var(--text-muted); text-align: right;
  font-variant-numeric: tabular-nums; white-space: nowrap; }
@media (max-width: 900px) {
  .wm-alert-line { grid-template-columns: 1fr auto; }
  .wm-l-title { grid-column: 1 / -1; white-space: normal; }
}
.wm-alert-empty { padding: 16px; color: var(--text-muted); font-size: 14px; }
"""


def _render_worldmap_section(high_articles: list | None = None) -> str:
    # 카드 8장은 기록 탭 기사 목록과 100% 겹쳐(실측 8/8) 같은 내용을 두 번 읽게 했다.
    # 지도가 이미 '어디서 신호가 뜨는지'를 보여주므로 여기는 한 줄 리스트로 줄인다.
    alert_cards = []
    high_only = [a for a in (high_articles or []) if a.get("importance") == "high"][:8]
    for a in high_only:
        cc = a.get("country", "")
        date = _fmt_date(a.get("published_date", ""))[5:10]
        brand = _esc(a.get("brand", ""))
        brand_js = brand.replace("'", "")
        title = _esc(a.get("title_ko") or a.get("title") or (a.get("details") or "")[:90])
        alert_cards.append(
            f'<div class="wm-alert-line" onclick="openHeatmapDrilldown(\'{brand_js}\',\'{_esc(cc)}\')" '
            f'title="{brand} · {_esc(cc)} 전략 요약 보기">'
            f'<span class="wm-l-brand">{brand}</span>'
            f'<span class="wm-l-cc">{_esc(_bf_cty(cc) if cc else "")}</span>'
            f'<span class="wm-l-title">{title}</span>'
            f'<span class="wm-l-date">{_esc(date)}</span>'
            f'</div>'
        )

    strip_inner = "".join(alert_cards) if alert_cards else (
        '<div class="wm-alert-empty">최근 HIGH 기사 없음</div>'
    )

    return (
        '<div class="section wm-section" id="worldmap-section">'
        '<div class="section-title">'
        '🌍 글로벌 신호 지도'
        '<span class="section-sub">마커 클릭 → 해당국 기사 상세</span>'
        '</div>'
        '<div class="worldmap-container">'
        '<canvas id="worldmap-canvas"></canvas>'
        '<div id="worldmap-tooltip" class="wm-tooltip"></div>'
        '<div class="wm-legend-overlay">'
        '<div class="wm-lo-row">'
        '<span class="wm-lo-item wm-lo-high">● HIGH</span>'
        '<span class="wm-lo-item wm-lo-med">● MED</span>'
        '<span class="wm-lo-item wm-lo-low">● LOW</span>'
        '</div>'
        '<div class="wm-lo-size">● 점 크기 = HIGH 기사 수</div>'
        '<div class="wm-lo-size">○ glow 크기 = 전체 기사 수</div>'
        '<div class="wm-lo-hint">🖱 휠 확대 · 드래그 이동 · 더블클릭 초기화</div>'
        '</div>'
        '</div>'
        '<div class="wm-alert-strip">'
        '<div class="wm-alert-head">⚡ 실시간 HIGH 신호</div>'
        f'<div class="wm-alert-grid">{strip_inner}</div>'
        '</div>'
        '</div>'
    )


def _build_worldmap_script(country_stats: dict) -> str:
    stats_json = json.dumps(country_stats or {}, ensure_ascii=False)
    land_json  = json.dumps(_NE_LAND_POLYS)
    return f"""
// ── World Map (Full Canvas — Intel Dashboard) ──
(function() {{
  var container = document.querySelector('.worldmap-container');
  var canvas    = document.getElementById('worldmap-canvas');
  if (!canvas || !container) return;

  var STATS = {stats_json};
  window._wmSetStats = function(ns) {{
    STATS = ns;
    rebuildActive();
    drawStaticLayer();
  }};

  var COORDS = {{
    US:[38,-97],  CA:[56,-96], GB:[54,-2],  DE:[51,10],  FR:[46,2],
    PL:[52,20],   JP:[36,138], KR:[37,128], CN:[35,105], TH:[15,101],
    SG:[1.3,104], MY:[4,109],  ID:[-5,120], VN:[14,108], AU:[-27,133],
    IT:[42,13],   PH:[13,122], IN:[22,79],  AE:[24,54],  SA:[24,45],
    BR:[-10,-52], MX:[23,-102], ZA:[-29,24],
    RU:[56,60],   KZ:[48,67],  UZ:[41,64],  BY:[53,28]
  }};
  var CNAMES = {{
    US:'미국', CA:'캐나다', GB:'영국', DE:'독일', FR:'프랑스',
    PL:'폴란드', JP:'일본', KR:'한국', CN:'중국', TH:'태국',
    SG:'싱가포르', MY:'말레이시아', ID:'인도네시아', VN:'베트남', AU:'호주',
    IT:'이탈리아', PH:'필리핀', IN:'인도', AE:'UAE', SA:'사우디',
    BR:'브라질', MX:'멕시코', ZA:'남아공',
    RU:'러시아', KZ:'카자흐스탄', UZ:'우즈베키스탄', BY:'벨라루스'
  }};
  var LAND = {land_json};

  var DPR  = window.devicePixelRatio || 1;
  var W = 0, H = 0, tick = 0, animId = null;
  var ctx  = canvas.getContext('2d');
  var off  = document.createElement('canvas').getContext('2d');
  var activeCC = [];

  // ── 뷰 변환(줌·팬) — 밀집 지역(유럽) 겹침을 마우스휠 확대로 해소 ──
  var VIEW = {{ s: 1, x: 0, y: 0 }};
  var MINS = 1, MAXS = 5.5;
  var EU = {{ GB:1, DE:1, FR:1, PL:1, IT:1 }};   // 겹치는 유럽권 → 축소 시 클러스터
  var CLUSTER_ZOOM = 1.6;                          // 이 배율 미만이면 유럽 마커를 하나로 묶음
  var clusterBox = null;                           // {{x,y,r,n}} 화면좌표 — 히트테스트용
  function clampView() {{
    if (VIEW.s < MINS) VIEW.s = MINS;
    if (VIEW.s > MAXS) VIEW.s = MAXS;
    // 팬 한계: 지도가 화면 밖으로 완전히 빠지지 않도록
    var minX = W - W * VIEW.s, minY = H - H * VIEW.s;
    if (VIEW.x > 0) VIEW.x = 0; if (VIEW.x < minX) VIEW.x = minX;
    if (VIEW.y > 0) VIEW.y = 0; if (VIEW.y < minY) VIEW.y = minY;
  }}
  function euCentroid() {{
    var xs = 0, ys = 0, n = 0, tot = 0, hi = 0;
    Object.keys(EU).forEach(function(cc) {{
      var st = STATS[cc]; if (!st || !st.total) return;
      var co = COORDS[cc]; xs += pX(co[1]); ys += pY(co[0]); n++;
      tot += st.total; hi += (st.high || 0);
    }});
    if (!n) return null;
    return {{ x: xs / n, y: ys / n, n: n, total: tot, high: hi }};
  }}

  // 크롭 + 상단 페이드로 북극권 가로 이음새를 어둠에 녹임. 국가는 전부 위도 56 이하.
  var LAT_TOP = 74, LAT_BOT = -56;
  function pX(lon) {{ return (lon + 180) / 360 * W; }}
  function pY(lat) {{ return (LAT_TOP - lat) / (LAT_TOP - LAT_BOT) * H; }}
  // 부드러운 곡선 대륙 path — 거친 정점을 곡선으로 라운딩(중점 경유 2차 베지어) → 매끄러운 해안
  function landPath(c2, poly) {{
    var n = poly.length; if (n < 3) return;
    var f = poly[0], l = poly[n - 1];
    c2.moveTo((pX(l[0]) + pX(f[0])) / 2, (pY(l[1]) + pY(f[1])) / 2);
    for (var i = 0; i < n; i++) {{
      var c = poly[i], x2 = poly[(i + 1) % n];
      c2.quadraticCurveTo(pX(c[0]), pY(c[1]),
                          (pX(c[0]) + pX(x2[0])) / 2, (pY(c[1]) + pY(x2[1])) / 2);
    }}
    c2.closePath();
  }}

  function rebuildActive() {{
    activeCC = Object.keys(COORDS).filter(function(cc) {{
      var s = STATS[cc]; return s && s.total > 0;
    }});
  }}

  /* ── Static layer (ocean + grid + land + country glows) ── */
  function drawStaticLayer() {{
    var oc = off.canvas;
    oc.width  = W * DPR;
    oc.height = H * DPR;
    off.setTransform(DPR, 0, 0, DPR, 0, 0);

    // Ocean (은은한 방사형 — 가운데가 살짝 밝은 딥네이비)
    var bg = off.createRadialGradient(W*0.5, H*0.42, H*0.1, W*0.5, H*0.5, W*0.65);
    bg.addColorStop(0, cssv('var(--surface-1)')); bg.addColorStop(1, cssv('var(--page)'));
    off.fillStyle = bg; off.fillRect(0, 0, W, H);

    // 대륙 = 매끄러운 곡선 채우기 + 소프트 글로우 (부드럽고 이쁘게)
    var lg = off.createLinearGradient(0, 0, 0, H);
    lg.addColorStop(0, cssv('var(--baseline)')); lg.addColorStop(1, cssv('var(--surface-3)'));
    off.save();
    off.shadowColor = cssv('color-mix(in srgb, var(--blue) 45%, transparent)');
    off.shadowBlur = 18;
    off.fillStyle = lg;
    LAND.forEach(function(poly) {{ off.beginPath(); landPath(off, poly); off.fill(); }});
    off.restore();
    // 부드러운 해안선 하이라이트
    off.strokeStyle = cssv('color-mix(in srgb, var(--blue) 30%, transparent)'); off.lineWidth = 0.9;
    LAND.forEach(function(poly) {{ off.beginPath(); landPath(off, poly); off.stroke(); }});

    // 상·하단 페이드 — 북극권 해안선 '가로 이음새'와 크롭 경계를 어둠으로 부드럽게 녹임
    var topf = off.createLinearGradient(0, 0, 0, H * 0.22);
    topf.addColorStop(0, cssv('var(--page)')); topf.addColorStop(1, cssv('color-mix(in srgb, var(--page) 0%, transparent)'));
    off.fillStyle = topf; off.fillRect(0, 0, W, H * 0.22);
    var botf = off.createLinearGradient(0, H * 0.80, 0, H);
    botf.addColorStop(0, cssv('color-mix(in srgb, var(--page) 0%, transparent)')); botf.addColorStop(1, cssv('var(--page)'));
    off.fillStyle = botf; off.fillRect(0, H * 0.80, W, H * 0.20);

    // Country signal glows (radial blobs on land)
    Object.keys(COORDS).forEach(function(cc) {{
      var st = STATS[cc]; if (!st || !st.total) return;
      var co = COORDS[cc], x = pX(co[1]), y = pY(co[0]);
      var r   = 55 + Math.min(st.total * 4, 70);
      var col = st.high > 0 ? 'rgba(208,59,59,' : st.medium > 0 ? 'rgba(250,178,25,' : 'rgba(25,158,112,';
      var al  = st.high > 0 ? 0.28  : st.medium > 0 ? 0.18 : 0.12;
      var grd = off.createRadialGradient(x, y, 0, x, y, r);
      grd.addColorStop(0, col + al + ')'); grd.addColorStop(1, col + '0)');
      off.beginPath(); off.arc(x, y, r, 0, Math.PI*2);
      off.fillStyle = grd; off.fill();
    }});
  }}

  /* ── Dynamic: signal arcs from KR ── */
  function drawArcs() {{
    var kr = STATS['KR']; if (!kr || !kr.total) return;
    var krx = pX(COORDS['KR'][1]), kry = pY(COORDS['KR'][0]);
    activeCC.forEach(function(cc) {{
      if (cc === 'KR') return;
      var st = STATS[cc], co = COORDS[cc];
      var tx = pX(co[1]), ty = pY(co[0]);
      var mx = (krx + tx) / 2, my = (kry + ty) / 2 - Math.abs(tx - krx) * 0.28;
      var g = ctx.createLinearGradient(krx, kry, tx, ty);
      g.addColorStop(0, cssv('color-mix(in srgb, var(--blue) 55%, transparent)'));
      g.addColorStop(0.6, cssv('color-mix(in srgb, var(--blue) 20%, transparent)'));
      g.addColorStop(1,   cssv(st.high > 0 ? 'color-mix(in srgb, var(--critical) 40%, transparent)' : 'color-mix(in srgb, var(--warning) 30%, transparent)'));
      ctx.beginPath(); ctx.moveTo(krx, kry);
      ctx.quadraticCurveTo(mx, my, tx, ty);
      ctx.strokeStyle = g;
      ctx.lineWidth = st.high > 0 ? 1.1 : 0.7;
      ctx.setLineDash([4, 6]); ctx.stroke(); ctx.setLineDash([]);
    }});
  }}

  /* ── Dynamic: scan sweep ── */
  function drawScan() {{
    var y = ((tick * 0.35) % (H + 100)) - 50;
    var sg = ctx.createLinearGradient(0, y-50, 0, y+50);
    sg.addColorStop(0, cssv('color-mix(in srgb, var(--blue) 0%, transparent)'));
    sg.addColorStop(0.5, cssv('color-mix(in srgb, var(--blue) 4%, transparent)'));
    sg.addColorStop(1, cssv('color-mix(in srgb, var(--blue) 0%, transparent)'));
    ctx.fillStyle = sg; ctx.fillRect(0, y-50, W, 100);
  }}

  /* ── Dynamic: markers ── */
  function drawMarkers() {{
    var labels = [];
    var clustered = VIEW.s < CLUSTER_ZOOM;
    clusterBox = null;
    Object.keys(COORDS).forEach(function(cc) {{
      if (clustered && EU[cc]) return;   // 축소 상태 → 유럽 개별마커 생략(클러스터로 대체)
      var co = COORDS[cc], st = STATS[cc] || {{total:0,high:0,medium:0}};
      var x = pX(co[1]), y = pY(co[0]);
      if (!st.total) {{
        ctx.beginPath(); ctx.arc(x, y, 2, 0, Math.PI*2);
        ctx.fillStyle = cssv('var(--baseline)'); ctx.fill(); return;
      }}
      var isH = st.high > 0, isM = st.medium > 0;
      var col  = cssv(isH ? 'var(--critical)' : isM ? 'var(--warning)' : 'var(--aqua)');
      var glC  = isH ? 'rgba(208,59,59,' : isM ? 'rgba(250,178,25,' : 'rgba(25,158,112,';
      var base = isH ? 5 + Math.min(Math.sqrt(st.high)*1.6, 7) : 4;

      // 3 staggered pulse rings (반경 축소 → 밀집 지역 뭉침 방지)
      [0, 0.33, 0.66].forEach(function(off2) {{
        var ph = ((tick / 65) + off2) % 1;
        var pr = base + ph * 17, pa = (1 - ph) * (isH ? 0.6 : 0.4);
        ctx.beginPath(); ctx.arc(x, y, pr, 0, Math.PI*2);
        ctx.strokeStyle = glC + pa + ')';
        ctx.lineWidth = isH ? 1.5 : 1.0; ctx.stroke();
      }});

      // Outer glow halo (축소)
      var grd = ctx.createRadialGradient(x, y, 0, x, y, base*3.4);
      grd.addColorStop(0, glC+'0.5)'); grd.addColorStop(1, glC+'0)');
      ctx.beginPath(); ctx.arc(x, y, base*3.4, 0, Math.PI*2);
      ctx.fillStyle = grd; ctx.fill();

      // Core — bright highlight + color
      var cg = ctx.createRadialGradient(x-base*0.3, y-base*0.3, 0, x, y, base);
      cg.addColorStop(0, cssv('var(--text-primary)')); cg.addColorStop(0.45, col); cg.addColorStop(1, glC+'0.7)');
      ctx.beginPath(); ctx.arc(x, y, base, 0, Math.PI*2);
      ctx.fillStyle = cg; ctx.fill();

      labels.push({{cc: cc, x: x, y: y, base: base, isH: isH, isM: isM,
                    pri: isH ? st.high * 10 : (isM ? st.medium : 0)}});
    }});

    // ── 유럽 클러스터 마커 (축소 상태) — 숫자 배지 + 클릭 시 확대 ──
    if (clustered) {{
      var eu = euCentroid();
      if (eu) {{
        var isH2 = eu.high > 0;
        var col2 = cssv(isH2 ? 'var(--critical)' : 'var(--warning)');
        var glC2 = isH2 ? 'rgba(208,59,59,' : 'rgba(250,178,25,';
        var cr   = 12;
        // halo
        var gg = ctx.createRadialGradient(eu.x, eu.y, 0, eu.x, eu.y, cr*2.6);
        gg.addColorStop(0, glC2+'0.45)'); gg.addColorStop(1, glC2+'0)');
        ctx.beginPath(); ctx.arc(eu.x, eu.y, cr*2.6, 0, Math.PI*2); ctx.fillStyle = gg; ctx.fill();
        // ring
        ctx.beginPath(); ctx.arc(eu.x, eu.y, cr, 0, Math.PI*2);
        ctx.fillStyle = cssv('color-mix(in srgb, var(--page) 92%, transparent)'); ctx.fill();
        ctx.lineWidth = 2; ctx.strokeStyle = col2; ctx.stroke();
        // count badge (국가 수)
        var fs2 = 12;
        ctx.font = 'bold ' + fs2 + 'px monospace';
        ctx.textAlign = 'center'; ctx.textBaseline = 'middle';
        ctx.fillStyle = col2; ctx.fillText(String(eu.n), eu.x, eu.y + 0.5);
        ctx.textBaseline = 'alphabetic';
        // label
        ctx.font = 'bold 10px monospace';
        ctx.fillStyle = 'rgba(0,0,0,0.7)'; ctx.fillText('유럽', eu.x + 0.5, eu.y + cr + 12.5);
        ctx.fillStyle = cssv(isH2 ? 'var(--critical)' : 'var(--warning)'); ctx.fillText('유럽', eu.x, eu.y + cr + 12);
        clusterBox = {{ x: eu.x, y: eu.y, r: cr + 4 }};
      }}
    }}

    // ── 라벨: 겹침 회피 (HIGH 우선, 겹치면 아래/위로 비켜서 배치) ──
    if (W > 440) {{
      var fs = Math.max(9, Math.round(W * 0.010));
      ctx.font = 'bold ' + fs + 'px monospace';
      ctx.textAlign = 'center'; ctx.textBaseline = 'alphabetic';
      labels.sort(function(a, b) {{ return b.pri - a.pri; }});
      var placed = [];
      labels.forEach(function(L) {{
        var w = ctx.measureText(L.cc).width;
        var above = L.y - L.base - 4, below = L.y + L.base + fs + 2;
        // 상단 가까운 마커는 라벨을 아래로(윗잘림 방지)
        var cands = (L.y < fs + L.base + 10)
          ? [below, below + (fs + 3), above]
          : [above, below, above - (fs + 3), below + (fs + 3)];
        var ly = cands[0];
        for (var ci = 0; ci < cands.length; ci++) {{
          var yy = cands[ci];
          var box = [L.x - w/2 - 2, yy - fs, L.x + w/2 + 2, yy + 3];
          var hit = false;
          for (var pi = 0; pi < placed.length; pi++) {{
            var p = placed[pi];
            if (box[0] < p[2] && box[2] > p[0] && box[1] < p[3] && box[3] > p[1]) {{ hit = true; break; }}
          }}
          if (!hit || ci === cands.length - 1) {{ ly = yy; placed.push(box); break; }}
        }}
        ctx.fillStyle = 'rgba(0,0,0,0.7)';
        ctx.fillText(L.cc, L.x + 0.5, ly + 0.5);
        ctx.fillStyle = cssv(L.isH ? 'var(--critical)' : L.isM ? 'var(--warning)' : 'var(--aqua)');
        ctx.fillText(L.cc, L.x, ly);
      }});
    }}
  }}

  /* ── 은은한 비네트 (깊이감만, 코너·좌표라벨 제거) ── */
  function drawHUD() {{
    var vig = ctx.createRadialGradient(W/2, H/2, H*0.35, W/2, H/2, H*0.95);
    vig.addColorStop(0, 'rgba(0,0,0,0)'); vig.addColorStop(1, 'rgba(0,0,0,0.35)');
    ctx.fillStyle = vig; ctx.fillRect(0, 0, W, H);
  }}

  /* ── Main loop ── */
  function loop() {{
    ctx.setTransform(DPR, 0, 0, DPR, 0, 0);
    ctx.clearRect(0, 0, W, H);
    // 뷰 변환(줌·팬) 적용 → 정적 레이어 + 마커 함께 스케일
    ctx.save();
    ctx.translate(VIEW.x, VIEW.y);
    ctx.scale(VIEW.s, VIEW.s);
    ctx.drawImage(off.canvas, 0, 0, W, H);
    drawMarkers();
    ctx.restore();
    drawHUD();
    tick++;
    animId = requestAnimationFrame(loop);
  }}

  function resize() {{
    W = container.clientWidth || 800;
    H = Math.round(W * (LAT_TOP - LAT_BOT) / 360);
    canvas.width  = W * DPR; canvas.height = H * DPR;
    canvas.style.width = W + 'px'; canvas.style.height = H + 'px';
    container.style.height = H + 'px';
    clampView();
    drawStaticLayer();
  }}

  rebuildActive(); resize();
  if (animId) cancelAnimationFrame(animId);
  loop();

  window.addEventListener('resize', function() {{
    if (animId) {{ cancelAnimationFrame(animId); animId = null; }}
    resize(); loop();
  }});

  // Tooltip + click + 줌/팬
  var tooltip = document.getElementById('worldmap-tooltip');
  function toWorld(mx, my) {{ return [(mx - VIEW.x) / VIEW.s, (my - VIEW.y) / VIEW.s]; }}
  function overCluster(mx, my) {{
    if (!clusterBox) return false;
    var wx = (mx - VIEW.x) / VIEW.s, wy = (my - VIEW.y) / VIEW.s;
    var d = Math.sqrt((wx-clusterBox.x)*(wx-clusterBox.x)+(wy-clusterBox.y)*(wy-clusterBox.y));
    return d < (clusterBox.r + 8);
  }}
  function hitTest(mx, my) {{
    var wpt = toWorld(mx, my), wx = wpt[0], wy = wpt[1];
    var clustered = VIEW.s < CLUSTER_ZOOM;
    var hit = null, minD = 24;
    Object.keys(COORDS).forEach(function(cc) {{
      if (clustered && EU[cc]) return;   // 클러스터에 묶인 개별국은 히트 제외
      var co = COORDS[cc], x = pX(co[1]), y = pY(co[0]);
      var d = Math.sqrt((wx-x)*(wx-x)+(wy-y)*(wy-y));
      if (d < minD) {{ minD = d; hit = cc; }}
    }});
    return hit;
  }}
  function zoomToEurope() {{
    var eu = euCentroid(); if (!eu) return;
    VIEW.s = 3.0;
    VIEW.x = W/2 - eu.x * VIEW.s;
    VIEW.y = H/2 - eu.y * VIEW.s;
    clampView();
  }}

  var dragging = false, dragMoved = false, lastX = 0, lastY = 0;
  canvas.addEventListener('mousedown', function(e) {{
    dragging = true; dragMoved = false;
    lastX = e.clientX; lastY = e.clientY;
  }});
  window.addEventListener('mouseup', function() {{ dragging = false; }});
  canvas.addEventListener('mousemove', function(e) {{
    var r = canvas.getBoundingClientRect();
    var mx = e.clientX - r.left, my = e.clientY - r.top;
    if (dragging) {{
      var dx = e.clientX - lastX, dy = e.clientY - lastY;
      if (Math.abs(dx) + Math.abs(dy) > 2) dragMoved = true;
      VIEW.x += dx; VIEW.y += dy; lastX = e.clientX; lastY = e.clientY;
      clampView();
      tooltip.style.display = 'none';
      canvas.style.cursor = 'grabbing';
      return;
    }}
    if (overCluster(mx, my)) {{
      var eu = euCentroid();
      tooltip.style.display = 'block';
      tooltip.style.left = (mx+16)+'px'; tooltip.style.top = (my-16)+'px';
      tooltip.innerHTML = '<strong style="color:var(--text-primary)">유럽 ' + (eu?eu.n:0) + '개국</strong><br>'
        + '<span style="color:var(--text-secondary)">클릭 → 확대</span>';
      canvas.style.cursor = 'pointer';
      return;
    }}
    var hit = hitTest(mx, my);
    if (hit) {{
      var st = STATS[hit] || {{total:0,high:0,medium:0}};
      var sig = st.high   > 0 ? '<span style="color:var(--critical);font-weight:700">● HIGH '   + st.high   + '건</span>'
              : st.medium > 0 ? '<span style="color:var(--warning)">● MED '  + st.medium + '건</span>'
              : st.total  > 0 ? '<span style="color:var(--aqua)">● LOW '  + st.total  + '건</span>'
              :                  '<span style="color:var(--baseline)">● 신호 없음</span>';
      tooltip.style.display = 'block';
      tooltip.style.left = (mx+16)+'px'; tooltip.style.top = (my-16)+'px';
      tooltip.innerHTML = '<strong style="color:var(--text-primary)">' + (CNAMES[hit]||hit) + '</strong><br>' + sig;
      canvas.style.cursor = 'pointer';
    }} else {{
      tooltip.style.display = 'none';
      canvas.style.cursor = VIEW.s > 1 ? 'grab' : 'default';
    }}
  }});
  canvas.addEventListener('mouseleave', function() {{ if (tooltip) tooltip.style.display='none'; dragging = false; }});
  canvas.addEventListener('click', function(e) {{
    if (dragMoved) return;   // 드래그(팬)였으면 클릭 무시
    var r = canvas.getBoundingClientRect();
    var mx = e.clientX - r.left, my = e.clientY - r.top;
    if (overCluster(mx, my)) {{ zoomToEurope(); return; }}
    var hit = hitTest(mx, my);
    if (hit) openHeatmapDrilldown('all', hit);
  }});
  canvas.addEventListener('dblclick', function(e) {{
    e.preventDefault();
    VIEW.s = 1; VIEW.x = 0; VIEW.y = 0;   // 더블클릭 → 초기화
  }});
  canvas.addEventListener('wheel', function(e) {{
    e.preventDefault();
    var r = canvas.getBoundingClientRect();
    var mx = e.clientX - r.left, my = e.clientY - r.top;
    var wx = (mx - VIEW.x) / VIEW.s, wy = (my - VIEW.y) / VIEW.s;
    var factor = e.deltaY < 0 ? 1.18 : 1/1.18;
    VIEW.s *= factor;
    if (VIEW.s < MINS) VIEW.s = MINS;
    if (VIEW.s > MAXS) VIEW.s = MAXS;
    // 커서 지점을 고정점으로 유지
    VIEW.x = mx - wx * VIEW.s;
    VIEW.y = my - wy * VIEW.s;
    clampView();
    tooltip.style.display = 'none';
  }}, {{ passive: false }});
}})();"""


def _build_chart_scripts(trend: dict, distribution: list) -> str:
    """Chart.js 초기화 스크립트 (Chart.js 로드 후 실행될 코드)."""
    scripts = []

    if trend["weeks"]:
        data_json = json.dumps({
            "labels": trend["weeks"],
            "high":   trend["high"],
            "medium": trend["medium"],
            "low":    trend["low"],
        })
        scripts.append(f"""
(function() {{
  // Chart.js는 <canvas>에 그린다. canvas 2D 컨텍스트는 CSS var()·color-mix()를
  // 해석하지 못해 그대로 넘기면 선이 안 그려진다. 탐침 엘리먼트에 한 번 먹여
  // getComputedStyle로 실제 rgb 값을 받아온다.
  var d = {data_json};
  var ctx = document.getElementById('trendChart');
  if (!ctx || typeof Chart === 'undefined') return;
  new Chart(ctx, {{
    type: 'line',
    data: {{
      labels: d.labels,
      datasets: [
        {{ label: 'HIGH',   data: d.high,   borderColor:cssv('var(--critical)'), backgroundColor:cssv('color-mix(in srgb, var(--critical) 8%, transparent)'), tension:0.35, fill:true,  pointRadius:3, borderWidth:2 }},
        {{ label: 'MEDIUM', data: d.medium, borderColor:cssv('var(--serious)'),  backgroundColor:cssv('color-mix(in srgb, var(--serious) 5%, transparent)'),  tension:0.35, fill:false, pointRadius:2, borderWidth:1.5 }},
        {{ label: 'LOW',    data: d.low,    borderColor:cssv('var(--text-secondary)'), backgroundColor:'transparent',      tension:0.35, fill:false, pointRadius:2, borderWidth:1 }}
      ]
    }},
    options: {{
      responsive: true, maintainAspectRatio: false,
      plugins: {{ legend: {{ position: 'top', labels: {{ font: {{ size: 11 }}, color:cssv('var(--text-muted)'), boxWidth:12 }} }} }},
      scales: {{
        y: {{ beginAtZero: true, grid: {{ color:cssv('var(--gridline)') }}, ticks: {{ color:cssv('var(--text-muted)'), precision: 0, font: {{ size: 10 }} }} }},
        x: {{ grid: {{ color:cssv('var(--gridline)') }}, ticks: {{ color:cssv('var(--text-muted)'), font: {{ size: 10 }}, maxRotation: 45 }} }}
      }}
    }}
  }});
}})();""")

    if distribution:
        # 4대분류로 집계 + 실적_공시 제외(적재만)
        _grp_color = {"제품": "var(--good)", "마케팅": "var(--serious)", "채널": "var(--blue)",
                      "투자·BD": "var(--violet)", "기타": "var(--text-muted)"}
        _gt = {g: 0 for g in ACTIVITY_GROUP_ORDER}
        for d in distribution:
            at = d["activity_type"]
            if at in STORE_ONLY_ACTS:
                continue
            _gt[ACTIVITY_GROUP_OF.get(at, "기타")] += d["total"]
        labels = [g for g in ACTIVITY_GROUP_ORDER if _gt[g] > 0]
        totals = [_gt[g] for g in labels]
        colors = [_grp_color[g] for g in labels]
        data_json = json.dumps({"labels": labels, "data": totals, "colors": colors})
        scripts.append(f"""
(function() {{
  var d = {data_json};
  var ctx = document.getElementById('actChart');
  var cv = window.cssv || function(x) {{ return x; }};
  if (!ctx || typeof Chart === 'undefined') return;
  new Chart(ctx, {{
    type: 'doughnut',
    data: {{
      labels: d.labels,
      datasets: [{{ data: d.data, backgroundColor: d.colors.map(cv), borderWidth: 2, borderColor: cv('var(--surface-1)') }}]
    }},
    options: {{
      responsive: true, maintainAspectRatio: false,
      plugins: {{
        legend: {{ position: 'right', labels: {{ font: {{ size: 10 }}, color:cv('var(--text-muted)'), boxWidth: 12 }} }},
        tooltip: {{ callbacks: {{ label: function(c) {{ return c.label + ': ' + c.parsed + '건'; }} }} }}
      }}
    }}
  }});
}})();""")

    return "\n".join(scripts)


# ---------------------------------------------------------------------------
# 커맨드센터 (개편) 렌더러
# ---------------------------------------------------------------------------

def _delta_html(cur: int, prev: int, cap: str = "직전 동기") -> str:
    """직전 동일기간 대비 증감 → ▲/▼/– + % (.d.pos/.neg/.neu). prev 없으면 캡션만."""
    if not prev:
        return f'<div class="d neu"><span class="cap">{cap} 데이터 없음</span></div>'
    pct = (cur - prev) / prev * 100
    if pct >= 0.5:
        cls, arw = "pos", "▲"
    elif pct <= -0.5:
        cls, arw = "neg", "▼"
    else:
        cls, arw = "neu", "–"
    return (f'<div class="d {cls}">{arw} {abs(pct):.0f}%'
            f'<span class="cap">vs {cap}</span></div>')


def _sparkline_svg(series: list, w: int = 96, h: int = 20) -> str:
    """일자별 수치 → 면적형 스파크라인 SVG. 데이터 < 2개면 빈 문자열."""
    vals = [float(v) for v in (series or [])]
    if len(vals) < 2:
        return ""
    lo, hi = min(vals), max(vals)
    rng = (hi - lo) or 1.0
    n = len(vals)
    def _pt(i, v):
        x = i / (n - 1) * w
        y = h - ((v - lo) / rng) * (h - 2) - 1
        return f"{x:.1f},{y:.1f}"
    pts = " ".join(_pt(i, v) for i, v in enumerate(vals))
    line = "M" + " L".join(pts.split(" "))
    area = f"M0,{h} L" + " L".join(pts.split(" ")) + f" L{w},{h} Z"
    ex, ey = _pt(n - 1, vals[-1]).split(",")
    return (f'<svg class="spark" viewBox="0 0 {w} {h}" preserveAspectRatio="none" aria-hidden="true">'
            f'<path class="fill" d="{area}"/><path d="{line}"/>'
            f'<circle class="end" cx="{ex}" cy="{ey}" r="1.7"/></svg>')


def _render_metric_rail(stats: dict, growth_story: dict, spikes: list, days: int) -> str:
    """상단 지표 레일 6종 (kpi-* id 보존 → setPeriod 연동). 직전 동기 증감 + 수집 스파크라인."""
    o = (growth_story or {}).get("overall") or {}
    yoy = o.get("yoy_pct")
    yoy_txt = (f'{"+" if yoy >= 0 else ""}{yoy:.0f}%') if yoy is not None else "—"
    nsp = len(spikes or [])
    spark = _sparkline_svg(stats.get("spark") or [])
    d_total = _delta_html(stats.get("total", 0), stats.get("prev_total", 0))
    d_high  = _delta_html(stats.get("high", 0), stats.get("prev_high", 0))
    d_brand = _delta_html(stats.get("brands_active", 0), stats.get("prev_brands_active", 0))
    d_ctry  = _delta_html(stats.get("countries_active", 0), stats.get("prev_countries_active", 0))
    return (
        '<div class="rail">'
        # '수집 N건'은 시스템 관리자용 지표다. 사용자는 몇 건 긁었는지 알 필요가 없다.
        # (kpi-total·kpi-spark를 쓰는 JS는 모두 null 가드가 있어 제거해도 안전)
        f'<div class="met"><div class="l">HIGH 신호</div><div class="v tnum" style="color:var(--coral)"><span id="kpi-high">{stats.get("high",0)}</span></div><div id="kpi-d-high">{d_high}</div></div>'
        f'<div class="met"><div class="l">활성 브랜드</div><div class="v tnum"><span id="kpi-brands">{stats.get("brands_active",0)}</span></div><div id="kpi-d-brands">{d_brand}</div></div>'
        f'<div class="met"><div class="l">커버 국가</div><div class="v tnum"><span id="kpi-countries">{stats.get("countries_active",0)}</span></div><div id="kpi-d-countries">{d_ctry}</div></div>'
        f'<div class="met"><div class="l">주요국 수출 YoY</div><div class="v tnum" style="color:var(--teal)">{yoy_txt}</div><div class="d pos">{o.get("growers",0)}개국↑<span class="cap">전년동기</span></div></div>'
        f'<div class="met"><div class="l">검색 급등</div><div class="v tnum" style="color:var(--amber)">{nsp}</div><div class="d neu"><span class="cap">글로벌·해외</span></div></div>'
        '</div>'
    )


def _render_move_stream(high_articles: list, demand_tri: list) -> str:
    """핵심 무브 스트림 — HIGH 중복제거(브랜드·국가·활동) + 수요 verdict 라벨."""
    verdict_by_brand = {t["brand"]: t.get("verdict") for t in (demand_tri or [])}
    # 실제 판별된 것만 배지(실질/PR우세/숨은수요). stable·미판별은 배지 없음(대부분
    # stable이라 '안정'이 전부 붙어 무의미했음).
    _VB = {"real": ("실질", "vb-real"), "pr": ("PR우세", "vb-pr"),
           "latent": ("숨은수요", "vb-latent")}
    seen, rows = set(), []
    for a in sorted(high_articles or [], key=lambda x: -(x.get("score") or 0)):
        k = (a.get("brand"), a.get("country"), a.get("activity_type"))
        if k in seen:
            continue
        seen.add(k)
        cc = a.get("country", "")
        flag = COUNTRY_FLAGS.get(cc, "🌐")
        act = ACTIVITY_LABELS.get(a.get("activity_type", ""), a.get("activity_type", ""))
        title = _esc((a.get("title_ko") or a.get("title") or "")[:76])
        v = verdict_by_brand.get(a.get("brand"))
        vb = (f'<span class="vb {_VB[v][1]}">{_VB[v][0]}</span>' if v in _VB else "")
        dcls = "dot-h" if a.get("importance") == "high" else "dot-m"
        rows.append(
            f'<div class="ev" onclick="openHeatmapDrilldown(\'{_esc(a.get("brand",""))}\',\'{cc}\',\'all\')">'
            f'<div class="m"><span class="{dcls}">●</span>{flag}{_esc(cc)} · {_esc(act)}{vb}</div>'
            f'<div class="t">{title}</div></div>'
        )
        if len(rows) >= 7:
            break
    body = "".join(rows) or '<div class="ev"><div class="t" style="color:var(--lo)">이번 기간 핵심 무브 없음</div></div>'
    return f'<div class="stream">{body}</div>'


def _render_brand_signals(summary: list) -> str:
    """브랜드 신호 요약(직관형) — 불투명 막대 대신 실수치+라벨 칩. '왜 강한지' 바로 보이게."""
    if not summary:
        return ('<div class="bsig"><div class="bsig-empty">신호 데이터 축적 중</div></div>')
    rows = []
    for i, b in enumerate(summary, 1):
        chips = "".join(
            f'<span class="bsig-chip t-{sg["tone"]}">{sg["icon"]} {_esc(sg["text"])}</span>'
            for sg in b["signals"])
        tier = '<span class="bsig-tier">1군</span>' if b.get("tier") == 1 else ""
        rows.append(
            f'<div class="bsig-row" onclick="openHeatmapDrilldown(\'{_esc(b["brand"])}\',\'all\',\'all\')">'
            f'<span class="bsig-rank">{i}</span>'
            f'<span class="bsig-brand">{_esc(b["brand"])}{tier}</span>'
            f'<div class="bsig-chips">{chips}</div></div>'
        )
    note = ('<div class="bsig-note">📰 기사=최근 4주 보도량(괄호=직전 4주 대비 배수) · '
            '🔍 검색=구글 급등비 · 💰 매출=최신 연간 YoY · 🪧 상표=US·JP 출원 · 🛒 리테일=아마존 순위. '
            '초록=상승·강세.</div>')
    return f'<div class="bsig">{"".join(rows)}</div>{note}'


def _parse_market_sections(market_text: str) -> dict:
    """시장요약 텍스트(### 대응/기회/점검) → {respond,opportunity,check: [bullets]}."""
    import re as _re
    out = {"respond": [], "opportunity": [], "check": []}
    for part in _re.split(r"###\s+", market_text or ""):
        part = part.strip()
        if not part:
            continue
        nl = part.find("\n")
        label = (part if nl < 0 else part[:nl]).strip()
        seg = "" if nl < 0 else part[nl + 1:]
        bullets = [ln.strip().lstrip("-•").strip().replace("**", "")
                   for ln in seg.split("\n") if ln.strip().startswith(("-", "•"))]
        if not bullets:
            continue
        if "대응" in label:
            out["respond"] += bullets
        elif "기회" in label or "확장" in label:
            out["opportunity"] += bullets
        else:
            out["check"] += bullets
    return out


def _urgency_badge(text: str) -> tuple:
    """'[시급:높음/중간/낮음]' 패턴 추출 → (본문에서 제거된 텍스트, 기존 insight-badge span)."""
    import re as _re
    m = _re.search(r"\[?\s*시급\s*[:\-]?\s*(높음|중간|낮음|high|medium|low)\s*\]?", text, _re.I)
    if not m:
        return text, ""
    lvl = m.group(1).lower()
    cls, lab = {
        "높음": ("insight-badge-high-hot", "주목 높음"), "high": ("insight-badge-high-hot", "주목 높음"),
        "중간": ("insight-badge-high-warm", "주목 중간"), "medium": ("insight-badge-high-warm", "주목 중간"),
        "낮음": ("insight-badge-high-low", "주목 낮음"), "low": ("insight-badge-high-low", "주목 낮음"),
    }.get(lvl, ("insight-badge-high-warm", "시급"))
    clean = _re.sub(r"\s*\[?\s*시급\s*[:\-]?\s*(높음|중간|낮음|high|medium|low)\s*\]?\s*", "", text, flags=_re.I).strip(" ·-—")
    return clean, f'<span class="insight-badge {cls}">{lab}</span>'


def _urgency_li(bullet: str) -> str:
    """시장 인사이트 bullet → <li>본문 + 시급 배지</li>. [시급:X] 없으면 배지 생략."""
    clean, badge = _urgency_badge(bullet)
    return f"<li>{_esc(clean)}{badge}</li>"


def _clean_product_name(name: str, brand: str) -> str:
    """제품명 정리 — 프로모 대괄호·선행 브랜드명 트림. (헤더에 브랜드 있으니 중복 제거)"""
    import re as _re
    n = name or ""
    # 대괄호를 그냥 지우면 구분자 역할을 하던 자리가 붙어버린다
    # ('식물나라[산리오에디션]식물나라 보송' → '식물나라식물나라 보송'). 공백으로 바꾼다.
    n = _re.sub(r"\[[^\]]*\]", " ", n)                   # [Hudson's Pick] 등 프로모 태그 제거
    n = _re.sub(r"^\s*(?:" + _re.escape(brand) + r"|d'?alba|skin1004|anua|cosrx)[\s\W]*", "",
                n, flags=_re.I)                          # 선행 브랜드명 트림
    # 첫 구절만 남겨 장황한 SEO 꼬리를 자르되, **천단위 쉼표에서는 자르지 않는다**
    # ('Exosome Shot Zero 2,000 PPM Serum' → 'Exosome Shot Zero 2'가 되던 버그).
    n = _re.split(r",(?!\d{3}(?:\D|$))", n)[0]
    n = _re.sub(r"\s{2,}", " ", n)
    return n.strip(" -–—·")[:48] or (name or "")[:48]


def _retail_rank_line(rt: dict) -> str:
    """리테일 순위 한 줄 — 광역/전문 라벨 + 국기 + 별점·리뷰. 순위 해석 명확화."""
    rflag = COUNTRY_FLAGS.get(rt.get("country", ""), "")
    cat = _esc(rt.get("category", ""))
    scope = "뷰티 전체" if rt.get("is_broad") else cat   # 광역 노드면 '전체' 명시
    rate = f" · ⭐{rt['rating']}" if rt.get("rating") else ""
    rev = rt.get("reviews")
    rev_txt = f" · {rev // 1000}K리뷰" if rev and rev >= 1000 else (f" · {rev}리뷰" if rev else "")
    return f'🛒 {rflag}아마존 {scope} <b>#{rt["rank"]}</b>{rate}{rev_txt}'


def _render_opportunity_stories(stories: list) -> str:
    """핵심 서사 카드(재구성) — 판독→제품(순위)→왜→시장포지션(우리/확장)→액션. BLUF·5W."""
    if not stories:
        return ""
    _ACT = {"신시장_진출": "신시장 진출", "유통_채널": "유통 채널", "신제품_런칭": "신제품 런칭",
            "인플루언서_협업": "인플루언서 협업", "투자_BD": "투자·BD", "브랜드_마케팅": "브랜드 마케팅",
            "실적_공시": "실적·공시", "가격_프로모션": "가격·프로모션", "기타": "기타"}

    def _pos_line(items, limit=3):
        seen, out = set(), []
        for z in items:                                  # 이미 rank asc 정렬 → (국가,카테고리)별 최고만
            key = (z["country"], z["category"])
            if key in seen:
                continue
            seen.add(key)
            lbl = "뷰티 전체" if z.get("is_broad") else z["category"]
            out.append(f'{COUNTRY_FLAGS.get(z["country"], "")}{_esc(lbl)} #{z["rank"]}')
            if len(out) >= limit:
                break
        return " · ".join(out) or "—"

    cards = []
    for s in stories[:6]:
        brand = s.get("brand", "")
        cc = s.get("country", "")
        flag = COUNTRY_FLAGS.get(cc, "🌐")
        neg = '<span class="os-neg">⚠️ 악재</span>' if s.get("has_negative") else ""
        # BLUF: 판독(결론)
        sr = s.get("signal_read") or {}
        verdict = (f'<div class="os-verdict os-read-{sr.get("tone","grow")}" title="{_esc(sr.get("why",""))}">'
                   f'{_esc(sr.get("label",""))}</div>') if sr.get("label") else ""
        # 🏆 잘 나가는 제품 = 순위를 낸 리테일 제품
        perf = s.get("perf", {})
        rt = perf.get("retail")
        mv = s.get("move", {})
        if rt and rt.get("rank"):
            prod = _clean_product_name(rt.get("product") or "", brand) or "(제품명 미상)"
            prod_block = (f'<div class="os-sec"><div class="os-k">🏆 잘 나가는 제품</div>'
                          f'<div class="os-prod">{_esc(prod)}</div>'
                          f'<div class="os-rank">{_retail_rank_line(rt)}</div></div>')
        else:
            # 리테일 매칭 없음 → 뉴스 신호 기반임을 명시(오해 방지)
            npd = (s.get("products") or [None])[0]
            prod_block = ('<div class="os-sec"><div class="os-k">🏆 잘 나가는 제품</div>'
                          f'<div class="os-prod os-dim">{_esc(npd) if npd else "리테일 순위 매칭 없음"}</div>'
                          '<div class="os-rank os-dim">뉴스·검색 신호 기반 (아마존 순위권 밖)</div></div>')
        # 💡 왜 높나
        why_chips = "".join(f'<span class="os-wchip">{_esc(w)}</span>' for w in (s.get("why") or []))
        ing_extra = "".join(f'<span class="os-ing">{_esc(i)}</span>' for i in (s.get("ingredients") or [])[:4])
        why_block = (f'<div class="os-sec"><div class="os-k">💡 왜 높나</div>'
                     f'<div class="os-why">{why_chips}{ing_extra}</div></div>')
        # 🗺 시장 포지션 — 우리영역 / 확장후보 (동등)
        areas = s.get("retail_areas") or {"our": [], "expansion": []}
        pos_block = (f'<div class="os-sec"><div class="os-k">🗺 시장 포지션</div>'
                     f'<div class="os-pos"><span class="os-tag our">우리영역</span> {_pos_line(areas.get("our", []))}</div>'
                     f'<div class="os-pos"><span class="os-tag exp">확장후보</span> {_pos_line(areas.get("expansion", []))}</div></div>')
        # 무브(맥락) — 접힘성 한 줄 + 원문
        url = mv.get("url") or ""
        src = (f'<a class="os-src" href="{_esc(url)}" target="_blank" rel="noopener">원문 ↗</a>'
               if url.startswith("http") else "")
        move_line = (f'<div class="os-move"><span class="os-act">{_esc(_ACT.get(mv.get("activity_type",""), ""))}</span> '
                     f'{_esc((mv.get("title") or "")[:70])} {src}</div>')
        # 👉 우리가 할 것
        action = _esc(s.get("action") or "")
        action_block = (f'<div class="os-action"><span class="os-ac-k">👉 우리가 할 것</span>'
                        f'<span class="os-ac-v">{action}</span></div>') if action else ""
        cards.append(
            f'<div class="ostory" onclick="openHeatmapDrilldown(\'{_esc(brand)}\',\'{_esc(cc)}\',\'all\')">'
            f'<div class="os-head"><span class="os-loc">{flag} {_esc(s.get("country_name",""))} · '
            f'<b>{_esc(brand)}</b></span>{neg}</div>'
            f'{verdict}{prod_block}{why_block}{pos_block}{move_line}{action_block}'
            f'</div>'
        )
    return f'<div class="ostory-grid">{"".join(cards)}</div>'


def _detect_bullet_brand(text: str) -> "str | None":
    """액션 문장에서 가장 먼저 등장하는 모니터링 브랜드(주어) 추출 — 영문·한국어명."""
    best, pos = None, 10 ** 9
    for b in ALL_BRANDS:
        i = text.find(b)
        if 0 <= i < pos:
            pos, best = i, b
        for ko in BRAND_KO_NAMES.get(b, []):
            j = text.find(ko)
            if 0 <= j < pos:
                pos, best = j, b
    return best


_EV_STOP = {"우리", "및", "통해", "전략", "등", "강화", "대응", "고려", "검토", "할", "것",
            "수", "있다", "보인다", "시장", "제품", "라인", "진출", "확대", "선점", "맞대응",
            "점검", "필요", "소구", "셀퓨전씨", "선케어", "더마", "관련", "위해", "있는", "통한",
            "높음", "중간", "시급", "주목", "우세", "실질"}


def _claim_tokens(text: str) -> set:
    """주장/기사에서 매칭용 내용 토큰(2자+, 불용어·자사어 제외)."""
    import re as _re
    toks = _re.findall(r"[가-힣A-Za-z0-9]{2,}", text or "")
    return {t for t in toks if t not in _EV_STOP and not t.isdigit()}


def _action_evidence(brand: str, ctx: dict, claim: str = "") -> tuple:
    """브랜드의 '지금 대응' 근거 = 신호 칩 + 근거 기사. 기사는 주장(claim) 키워드와
    겹치는 것 우선 — 브랜드 top 기사만 뽑아 본문과 무관한 기사가 붙던 문제 해결."""
    signals = []
    m = next((x for x in (ctx.get("momentum") or []) if x.get("brand") == brand), None)
    if m and m.get("momentum"):
        arw = {"rising": "▲", "cooling": "▼"}.get(m.get("signal"), "▶")
        signals.append(f'{arw} 모멘텀 <b>{m["momentum"]}x</b>'
                       f'<span class="ev-sub">최근4주 {m.get("recent_4w",0)}건·HIGH {m.get("recent_high",0)}</span>')
    rt = next((x for x in (ctx.get("rank_trends") or []) if x.get("brand") == brand), None)
    if rt and rt.get("latest"):
        signals.append(f'🛒 아마존 {_esc(rt.get("category",""))} <b>#{rt["latest"]}</b>')
    oy_rank, oy_cat = None, ""
    for e in (ctx.get("oy_flagship") or {}).get("entries", []):
        if e.get("brand") == brand:
            oy_rank, oy_cat = e.get("rank"), (ctx.get("oy_flagship") or {}).get("category", "")
            break
    if oy_rank is None:
        for e in (ctx.get("oy_movers") or []):
            if e.get("brand") == brand:
                oy_rank, oy_cat = e.get("rank"), e.get("category", "")
                break
    if oy_rank is not None:
        signals.append(f'🇰🇷 올영 {_esc(oy_cat)} <b>#{oy_rank}</b>')
    sp = next((x for x in (ctx.get("search_spikes") or []) if x.get("brand") == brand), None)
    if sp and sp.get("spike_ratio"):
        signals.append(f'🔺 검색 {_esc(sp.get("geo",""))} <b>{sp["spike_ratio"]}x</b>')
    arts = [a for a in (ctx.get("high_articles") or []) if a.get("brand") == brand]
    ct = _claim_tokens(claim)
    if ct:
        def _ov(a):
            hay = f'{a.get("title_ko","")} {a.get("title","")} {a.get("details","") or ""}'
            return len(ct & _claim_tokens(hay))
        matched = sorted([a for a in arts if _ov(a) >= 1], key=lambda a: -_ov(a))
        if matched:
            return signals, matched[:3]   # 주장과 겹치는 기사만
    # 폴백(주장 토큰 없거나 매칭 0): 브랜드 HIGH·스코어순
    arts.sort(key=lambda a: (a.get("importance") != "high", -(a.get("score") or 0)))
    return signals, arts[:3]


_URGENCY_BADGE = {
    "높음": ("insight-badge-high-hot", "주목 높음"),
    "중간": ("insight-badge-high-warm", "주목 중간"),
    "낮음": ("insight-badge-high-low", "주목 낮음"),
}


def _ev_details(brand: str, ctx: dict, claim: str = "") -> str:
    """브랜드 '근거 보기' 펼침(신호 칩 + 근거 기사 + 전체 드릴다운). 없으면 빈 문자열."""
    if not brand:
        return ""
    signals, arts = _action_evidence(brand, ctx, claim)
    if not (signals or arts):
        return ""
    sig_html = "".join(f'<span class="ev-chip">{s}</span>' for s in signals) if signals else ""
    art_html = ""
    for a in arts:
        ttl = _esc((a.get("title_ko") or a.get("title") or "")[:90])
        dt = _fmt_date(a.get("published_date"))
        flag = COUNTRY_FLAGS.get(a.get("country", ""), "🌐")
        src = _esc(a.get("source_name") or "")
        url = a.get("source_url") or ""
        link = (f'<a href="{_esc(url)}" target="_blank" rel="noopener" class="ev-link">↗</a>'
                if url else "")
        art_html += (f'<li><span class="ev-date">{_esc(dt)}</span> {flag} '
                     f'<span class="ev-ttl">{ttl}</span> {link}'
                     + (f'<span class="ev-src">{src}</span>' if src else "") + '</li>')
    more = (f'<button class="ev-all" onclick="openHeatmapDrilldown(\'{_esc(brand)}\',\'all\',\'all\')">'
            f'{_esc(brand)} 전체 기사 보기 →</button>')
    return (f'<details class="ab-ev"><summary>근거 보기 <span class="ab-ev-brand">{_esc(brand)}</span></summary>'
            f'<div class="ab-ev-body">'
            + (f'<div class="ab-ev-sig">{sig_html}</div>' if sig_html else "")
            + (f'<ul class="ab-ev-arts">{art_html}</ul>' if art_html else "")
            + more + '</div></details>')


def _mmdd(datestr: str) -> str:
    """'2026-09-02' → '9/2'. 실패 시 원본."""
    try:
        _, m, d = datestr.split("-")
        return f"{int(m)}/{int(d)}"
    except Exception:
        return datestr or ""


def _render_action_banner(market_text: str, ctx: dict = None, feed: list = None) -> str:
    """'지금 대응' — 최근 7일 롤링 피드(날짜별 누적, 오래되면 소멸) + 항목별 '근거 보기'.

    feed 있으면 롤링 피드로 렌더(매일 새 항목이 위로 쌓이고 7일 지나면 사라짐).
    feed 없으면(초기·폴백) market_text의 respond 섹션을 파싱해 렌더.
    """
    ctx = ctx or {}
    feed = feed or []
    lis = ""
    if feed:
        from datetime import datetime as _dt
        _today = (_dt.utcnow().strftime("%Y-%m-%d"))
        for it in feed[:12]:
            cls, lab = _URGENCY_BADGE.get(it.get("urgency"), ("", ""))
            badge = f'<span class="insight-badge {cls}">{lab}</span>' if cls else ""
            d = it.get("date", "")
            dlabel = "오늘" if d == _today else _mmdd(d)
            ev = _ev_details(it.get("brand"), ctx, it.get("text", ""))
            lis += (f'<li><span class="ab-day">{_esc(dlabel)}</span>'
                    f'<span class="ab-txt">{_esc(it.get("text",""))}{badge}{ev}</span></li>')
    else:
        resp = _parse_market_sections(market_text)["respond"][:3]
        if not resp:
            return ""
        for b in resp:
            clean, badge = _urgency_badge(b)
            ev = _ev_details(_detect_bullet_brand(clean), ctx, clean)
            lis += f'<li>{_esc(clean)}{badge}{ev}</li>'
    return (
        '<div class="action-banner">'
        '<div class="ab-label">💡 이번 주 주목 관점<span class="ab-sub">최근 7일 · 매일 갱신</span></div>'
        f'<ul class="ab-list">{lis}</ul>'
        '</div>'
    )


def _josa_iga(word: str) -> str:
    """한글 받침 유무로 주격조사 이/가 선택(비한글은 '가')."""
    w = (word or "").strip()
    if not w:
        return "가"
    ch = w[-1]
    if "가" <= ch <= "힣":
        return "이" if (ord(ch) - 0xAC00) % 28 else "가"
    return "가"


def _render_synth(stats7: dict, market_text: str, growth_story: dict, composite: list) -> str:
    """AI 종합 인사이트 — 데이터 리드 + 합성문단 + 기회/점검(대응은 상단 배너로 분리)."""
    o = (growth_story or {}).get("overall") or {}
    mkts = (growth_story or {}).get("markets") or []
    top_mkt = mkts[0] if mkts else None
    top_brand = composite[0] if composite else None
    yoy = o.get("yoy_pct")
    high7 = (stats7 or {}).get("high", 0)
    growers = o.get("growers")
    top3 = ", ".join(_esc(b["brand"]) for b in composite[:3]) if composite else ""
    top_mkt_name = _esc(_cc_lbl(top_mkt["country_code"], top_mkt["country_name"])) if top_mkt else ""

    # 수출(관세청)은 신빙성 있는 지표라 유지하되, 헤드라인 과대강조 대신 기준(실제 월범위)을
    # 붙여 표기. 작은 베이스(우즈벡류)는 get_market_growth_story에서 무브 우선순위로 걸러짐.
    _pl = (growth_story or {}).get("period") or {}
    _exp_basis = (f'{_pl["cur_from"]}~{_pl["cur_to"]} 기준' if _pl.get("cur_from") else '최근 3개월')
    bits = []
    if high7:
        bits.append(f'최근 7일 HIGH 신호 <b>{high7}건</b>')
    if top_brand:
        bits.append(f'종합 스코어 1위 <b>{_esc(top_brand["brand"])}</b>')
    if yoy is not None:
        bits.append(f'주요국 수출 <b>{"+" if yoy>=0 else ""}{yoy:.0f}%</b>')
    lead = " · ".join(bits) if bits else "최근 7일 경쟁 신호를 뉴스·검색·재무·상표·리테일로 교차검증했습니다."

    sents = []
    if high7:
        sents.append(f'최근 7일 HIGH 신호 <b>{high7}건</b>이 포착됐습니다.')
    if top3:
        sents.append(f'브랜드 종합 스코어(모멘텀·실적·상표·수요·아마존·올영)는 <b>{top3}</b> 순으로 높습니다.')
    if yoy is not None and growers is not None:
        _topm = f'그중 <b>{top_mkt_name}</b>{_josa_iga(top_mkt_name)} 가장 가팔랐습니다' if top_mkt_name else '증가했습니다'
        sents.append(f'관세청 스킨케어 수출(<b>{_exp_basis}</b>·전년동기 대비)은 <b>{growers}개국</b>에서 늘었고, {_topm}.')
    para = " ".join(sents) or "뉴스·검색·재무·상표·리테일 신호를 교차검증해 정리했습니다."

    facts = []
    if high7:
        facts.append(f'<span class="sf"><i>HIGH</i>{high7}건</span>')
    if composite:
        facts.append(f'<span class="sf"><i>종합 스코어</i>{len(composite)}브랜드</span>')
    if growers is not None:
        facts.append(f'<span class="sf"><i>수출 성장국</i>{growers}개</span>')
    facts_html = f'<div class="synth-facts">{"".join(facts)}</div>' if facts else ""

    sec = _parse_market_sections(market_text)
    cols = []
    for kind, klabel in (("opportunity", "선점할 기회"), ("check", "확인·점검")):
        b = sec[kind][:3]
        if not b:
            continue
        lis = "".join(_urgency_li(x) for x in b)
        cols.append(f'<div class="scol {kind}"><div class="h">{klabel}</div><ul>{lis}</ul></div>')
    cols_html = "".join(cols) or '<div class="scol check"><div class="h">점검</div><ul><li>시장 인사이트 생성 중</li></ul></div>'

    return (
        '<div class="synth hud">'
        '<div class="lead"><div class="tl">Weekly Synthesis · AI 종합</div>'
        f'<h2>{lead}</h2>'
        f'<p class="synth-body">{para}</p>'
        f'{facts_html}'
        '<div class="by">최근 7일 · 뉴스·검색·수출·재무·상표 5축 교차검증</div></div>'
        f'<div class="cols">{cols_html}</div>'
        '</div>'
    )


def _render_legend() -> str:
    """통합 범례 — 페이지의 모든 배지/색 의미를 한 곳에서(접이식). 처음 보는 사람도 해석 가능."""
    def grp(title, items):
        chips = "".join(
            f'<span class="lg-item"><span class="lg-dot" style="background:{c}"></span>{_esc(lab)}</span>'
            for lab, c in items)
        return f'<div class="lg-grp"><span class="lg-t">{title}</span>{chips}</div>'
    groups = [
        grp("검증(뉴스vs수요)", [("실질", "var(--teal)"), ("PR우세", "var(--coral)"),
                                ("숨은수요", "var(--champ)"), ("안정", "var(--mid)")]),
        grp("중요도", [("HIGH", "var(--coral)"), ("MED", "var(--amber)")]),
        grp("모멘텀", [("▲ 급상승", "var(--teal)"), ("▶ 안정", "var(--mid)"), ("▼ 둔화", "var(--coral)")]),
        grp("종합 스코어 축", [("모멘텀", "var(--violet)"), ("재무", "var(--teal)"),
                              ("상표", "var(--champ)"), ("수요", "var(--amber)")]),
        grp("수출 YoY", [("성장 +15%↑", "var(--teal)"), ("둔화 -10%↓", "var(--coral)")]),
    ]
    return (
        '<details class="legend"><summary>범례 · 배지/색상 의미 <span class="lg-hint">(클릭)</span></summary>'
        '<div class="lg-body">' + "".join(groups) + '</div></details>'
    )


# ---------------------------------------------------------------------------
# HTML 조립
# ---------------------------------------------------------------------------

# ── 경쟁사 탭: 근거형 리더보드 + 드릴인 ─────────────────────────────
# 축 메타(내부키·화면라벨·강점표현·색·가중치%). 가중치는 get_brand_composite_score의 W와 일치.
_CX_AX = [
    ("momentum",   "성장세",   "성장 빠름",     "var(--blue)", 22),
    ("retail",     "해외판매", "해외 판매 좋음", "var(--blue)", 20),
    ("google",     "해외검색", "해외 검색 급증", "var(--aqua)", 16),
    ("financial",  "매출",     "매출 탄탄",     "var(--aqua)", 14),
    ("demand",     "국내검색", "국내 관심 많음", "var(--warning)", 10),
    ("oliveyoung", "올리브영", "올영 판매 좋음", "var(--critical)",  8),
    ("trademark",  "진출준비", "해외 진출 준비", "var(--good)", 10),
]
def _cx_geo(code: str, default: str = "해외") -> str:
    """상표 출원 지역코드 → 한국어명. 4개국짜리 사본을 vocab으로 돌렸다."""
    c = (code or "").strip().upper()
    if not c or c in ("GLOBAL", "WORLD"):
        return "글로벌"
    from config.vocab import country_ko as _vk, norm_country as _vn
    ko = _vk(c)
    return ko if ko != _vn(c) else default

_CX_STYLE = """<style>
#cxtab{--cxink:var(--text-primary);--cxmut:var(--text-secondary);--cxdim:var(--text-muted);--cxline:var(--baseline);--cxline2:var(--baseline);
  --cxpanel:var(--surface-2);--cxpanel2:var(--surface-3);--cxcobalt:var(--blue);--cxteal:var(--aqua);--cxgold:var(--warning);
  color:var(--cxink);font-variant-numeric:tabular-nums}
#cxtab .cx-crit{background:var(--cxpanel);border:1px solid var(--cxline);border-radius:var(--r-lg);padding:15px 17px;margin:0 0 14px}
#cxtab .cx-crit-top{display:flex;align-items:center;gap:9px;flex-wrap:wrap;margin-bottom:11px}
#cxtab .cx-crit-t{font-size:14px;font-weight:700}
#cxtab .cx-q{font-size:11px;color:var(--cxcobalt);border:1px solid color-mix(in srgb, var(--blue) 35%, transparent);border-radius:var(--r-pill);padding:2px 8px;cursor:help}
#cxtab .cx-weights{display:flex;flex-wrap:wrap;gap:6px}
#cxtab .cx-wchip{font-size:11px;padding:3px 8px;border-radius:var(--r-sm);font-weight:600;background:var(--cxpanel2);border:1px solid var(--cxline)}
#cxtab .cx-wchip i{display:inline-block;width:8px;height:8px;border-radius:var(--r-xs);margin-right:5px;vertical-align:middle}
#cxtab .cx-method{font-size:12px;color:var(--cxmut);line-height:1.6;margin-top:11px;padding-top:11px;border-top:1px dashed var(--cxline);display:none}
#cxtab .cx-method.show{display:block}
#cxtab .cx-method b{color:var(--cxink)}
#cxtab .cx-method2{font-size:12.5px;color:var(--cxmut);margin-top:8px;line-height:1.55}
#cxtab .cx-method2 b{color:var(--cxink)}
#cxtab .cx-sortbar{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin:0 0 10px}
#cxtab .cx-lbl{font-size:12px;color:var(--cxdim)}
#cxtab .cx-sbtn{font-size:12.5px;font-weight:600;padding:6px 12px;border-radius:var(--r-pill);cursor:pointer;background:var(--cxpanel);border:1px solid var(--cxline);color:var(--cxmut)}
#cxtab .cx-sbtn.on{background:color-mix(in srgb, var(--blue) 16%, transparent);border-color:var(--cxcobalt);color:var(--text-primary)}
#cxtab .cx-board{background:var(--cxpanel);border:1px solid var(--cxline);border-radius:var(--r-lg);overflow:hidden}
#cxtab .cx-bhead,#cxtab .cx-lrow{display:grid;grid-template-columns:52px 132px 1fr 78px 16px;align-items:center;gap:12px}
#cxtab .cx-summ{font-size:13px;color:var(--text-primary);line-height:1.5;overflow:hidden;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical}
#cxtab .cx-psec{margin:0 0 16px}
#cxtab .cx-psec .cx-t2{font-size:12.5px;font-weight:700;color:var(--cxteal);margin-bottom:8px}
#cxtab .cx-prow{display:grid;grid-template-columns:58px 1fr;gap:10px;padding:7px 0;border-bottom:1px solid color-mix(in srgb, var(--baseline) 50%, transparent);font-size:13px}
#cxtab .cx-prow:last-child{border-bottom:none}
#cxtab .cx-pflag{font-size:11px;font-weight:600;color:var(--cxdim)}
#cxtab .cx-pn{font-weight:650;color:var(--text-primary)}
#cxtab .cx-pmeta{color:var(--cxmut);font-size:12px}
#cxtab .cx-bhead{padding:10px 16px;border-bottom:1px solid var(--cxline);font-size:11px;color:var(--cxdim);text-transform:uppercase;letter-spacing:.04em;font-weight:600}
#cxtab .cx-bhead .cx-r{text-align:right}
#cxtab .cx-lrow{padding:12px 16px;cursor:pointer;border-bottom:1px solid color-mix(in srgb, var(--baseline) 55%, transparent)}
#cxtab .cx-lrow:last-child{border-bottom:none}
#cxtab .cx-lrow:hover{background:var(--cxpanel2)}
#cxtab .cx-lrow.sel{background:linear-gradient(90deg,color-mix(in srgb, var(--blue) 13%, transparent),transparent);box-shadow:inset 3px 0 0 var(--cxcobalt)}
#cxtab .cx-rank{display:flex;align-items:center;gap:6px}
#cxtab .cx-rnum{font-size:19px;font-weight:750;width:22px;text-align:center}
#cxtab .cx-rnum.top{color:var(--cxgold)}
#cxtab .cx-rdelta{font-size:10.5px;font-weight:700}
#cxtab .cx-up{color:var(--cxteal)} #cxtab .cx-flat{color:var(--cxmut)} #cxtab .cx-dn{color:var(--critical)}
#cxtab .cx-bname{font-weight:650;font-size:15px}
#cxtab .cx-btier{font-size:10px;color:var(--cxgold);margin-left:4px}
#cxtab .cx-scorewrap{display:flex;flex-direction:column;gap:5px}
#cxtab .cx-scoretop{display:flex;align-items:baseline;gap:8px}
#cxtab .cx-scoreval{font-size:17px;font-weight:750}
#cxtab .cx-scorewhy{font-size:11px;color:var(--cxdim)}
#cxtab .cx-stack{display:flex;height:8px;border-radius:var(--r-sm);overflow:hidden;background:var(--surface-1)}
#cxtab .cx-seg{height:100%}
#cxtab .cx-mo{font-weight:700;font-size:13.5px;text-align:right}
#cxtab .cx-spark{display:block}
#cxtab .cx-verd{font-size:11px;font-weight:600;padding:2px 8px;border-radius:var(--r-pill);text-align:center;white-space:nowrap}
#cxtab .cx-chev{color:var(--cxdim);text-align:center}
#cxtab .cx-legend{display:flex;flex-wrap:wrap;align-items:center;gap:6px 12px;margin:11px 2px 0;font-size:11.5px;color:var(--cxmut)}
#cxtab .cx-lg-t{font-weight:700;color:var(--cxink)}
#cxtab .cx-lg-d{color:var(--cxdim)}
#cxtab .cx-lg-i i{display:inline-block;width:9px;height:9px;border-radius:50%;margin-right:5px;vertical-align:middle}
#cxtab .cx-basis{font-size:11.5px;color:var(--cxdim);margin:8px 2px 0}
#cxtab #cx-detail{background:linear-gradient(180deg,var(--surface-3),var(--surface-2));border:1px solid var(--cxcobalt);border-radius:var(--r-lg);margin:22px 0 0;overflow:hidden;box-shadow:0 12px 40px rgba(0,0,0,.4)}
#cxtab .cx-empty{padding:32px 18px;text-align:center;color:var(--cxdim);font-size:13.5px}
#cxtab .cx-dhead{display:flex;align-items:center;gap:10px;padding:15px 18px 12px;border-bottom:1px solid var(--cxline)}
#cxtab .cx-dpin{font-size:11px;font-weight:700;color:var(--cxcobalt);background:color-mix(in srgb, var(--blue) 14%, transparent);border:1px solid color-mix(in srgb, var(--blue) 30%, transparent);padding:2px 8px;border-radius:var(--r-sm)}
#cxtab .cx-dname{font-size:19px;font-weight:750}
#cxtab .cx-dtier{font-size:11px;color:var(--cxgold);border:1px solid color-mix(in srgb, var(--warning) 40%, transparent);border-radius:var(--r-sm);padding:1px 6px}
#cxtab .cx-dbody{padding:15px 18px 17px}
#cxtab .cx-dlead{font-size:15.5px;line-height:1.55;margin:0 0 15px;color:var(--text-primary)}
#cxtab .cx-dlead b{color:#fff}
#cxtab .cx-why{background:color-mix(in srgb, var(--blue) 6%, transparent);border:1px solid var(--cxline);border-radius:var(--r-md);padding:13px 14px;margin:0 0 15px}
#cxtab .cx-why-h{display:flex;align-items:baseline;gap:8px;margin-bottom:11px}
#cxtab .cx-why-h .cx-lab{font-size:12px;color:var(--cxmut);font-weight:600}
#cxtab .cx-why-h .cx-sc{font-size:22px;font-weight:800}
#cxtab .cx-why-h .cx-rk{font-size:12px;color:var(--cxdim)}
#cxtab .cx-axes{display:flex;flex-direction:column;gap:7px}
#cxtab .cx-axis{display:grid;grid-template-columns:60px 1fr 92px;align-items:center;gap:9px;font-size:11.5px}
#cxtab .cx-an{color:var(--cxmut);white-space:nowrap}
#cxtab .cx-abar{display:block;height:9px;border-radius:var(--r-sm);background:var(--surface-1);overflow:hidden}
#cxtab .cx-afill{display:block;height:9px;border-radius:var(--r-sm);min-width:2px}
#cxtab .cx-av{text-align:right;color:var(--cxdim)}
#cxtab .cx-av b{color:var(--cxink);font-weight:700}
#cxtab .cx-chips{display:flex;flex-wrap:wrap;gap:8px;margin:0 0 15px}
#cxtab .cx-chip{background:var(--cxpanel2);border:1px solid var(--cxline);border-radius:var(--r-sm);padding:6px 10px;font-size:12px}
#cxtab .cx-chip .cx-k{color:var(--cxdim);font-size:10.5px;text-transform:uppercase;letter-spacing:.04em;display:block}
#cxtab .cx-chip .cx-v{font-weight:700;font-size:14px}
#cxtab .cx-dmoves{margin:0 0 14px}
#cxtab .cx-dmoves .cx-t{font-size:12px;color:var(--cxmut);margin:0 0 6px;font-weight:600}
#cxtab .cx-dmoves ul{margin:0;padding:0;list-style:none;display:flex;flex-direction:column;gap:5px}
#cxtab .cx-dmoves li{font-size:13px;padding-left:16px;position:relative;color:var(--text-primary)}
#cxtab .cx-dmoves li::before{content:"▸";position:absolute;left:0;color:var(--cxcobalt)}
#cxtab .cx-angle{background:linear-gradient(90deg,color-mix(in srgb, var(--aqua) 12%, transparent),color-mix(in srgb, var(--blue) 6%, transparent));border:1px solid color-mix(in srgb, var(--aqua) 35%, transparent);border-left:3px solid var(--cxteal);border-radius:var(--r-md);padding:12px 14px;margin:0 0 6px}
#cxtab .cx-angle-t{font-size:12.5px;font-weight:700;color:var(--cxteal);margin-bottom:6px}
#cxtab .cx-angle-b{font-size:13.5px;line-height:1.6;color:var(--text-primary)}
#cxtab .cx-synth{background:color-mix(in srgb, var(--blue) 8%, transparent);border:1px solid color-mix(in srgb, var(--blue) 32%, transparent);
  border-left:3px solid var(--blue);border-radius:var(--r-md);padding:12px 14px;margin:10px 0 6px}
#cxtab .cx-synth-t{font-size:12.5px;font-weight:700;color:var(--blue);margin-bottom:6px}
#cxtab .cx-synth-b{font-size:13.5px;line-height:1.65;color:var(--text-primary)}
#cxtab .cx-ev{border-top:1px solid var(--cxline);margin-top:12px}
#cxtab .cx-ev summary{cursor:pointer;padding:11px 0 2px;font-size:12.5px;color:var(--cxmut);font-weight:600;list-style:none}
#cxtab .cx-ev summary::-webkit-details-marker{display:none}
#cxtab .cx-ev summary::before{content:"▸ ";color:var(--cxdim)}
#cxtab .cx-ev[open] summary::before{content:"▾ "}
#cxtab .cx-evtext{font-size:13px;color:var(--text-secondary);line-height:1.65;padding:8px 0 4px}
#cxtab .cx-evtext .cx-h{color:var(--cxteal);font-weight:700;display:block;margin-top:9px}
#cxtab .cx-dbasis{margin-top:13px;padding-top:11px;border-top:1px dashed var(--cxline);font-size:11.5px;color:var(--cxdim)}
#cxtab .cx-dbasis b{color:var(--cxmut);font-weight:600}
@media(max-width:720px){
  #cxtab .cx-bhead,#cxtab .cx-lrow{grid-template-columns:40px 1fr 62px 14px}
  #cxtab .cx-summ{display:none}
}
.evidence-fold{margin-top:22px;border:1px solid var(--baseline);border-radius:var(--r-lg);background:color-mix(in srgb, var(--surface-2) 40%, transparent);padding:0 16px}
.evidence-fold>summary{cursor:pointer;padding:14px 2px;font-size:13.5px;font-weight:600;color:var(--text-secondary);list-style:none}
.evidence-fold>summary::-webkit-details-marker{display:none}
.evidence-fold>summary::before{content:"▸ ";color:var(--text-muted)}
.evidence-fold[open]>summary::before{content:"▾ "}
.evidence-fold .section:first-of-type{margin-top:4px}
.cxc-panel{margin:0 0 16px;border:1px solid color-mix(in srgb, var(--warning) 40%, transparent);border-left:3px solid var(--warning);
  border-radius:var(--r-md);background:linear-gradient(90deg,color-mix(in srgb, var(--warning) 10%, transparent),color-mix(in srgb, var(--warning) 2%, transparent));padding:13px 15px}
.cxc-head{font-size:14px;font-weight:700;color:var(--text-primary)}
.cxc-head b{color:var(--warning)}
.cxc-sub{display:block;font-size:11.5px;font-weight:400;color:var(--text-secondary);margin-top:3px}
.cxc-sub code{background:rgba(255,255,255,.08);padding:1px 5px;border-radius:var(--r-sm);color:var(--text-primary)}
.cxc-list{display:flex;flex-direction:column;gap:6px;margin-top:10px}
.cxc-item{display:flex;align-items:baseline;gap:9px;font-size:12.5px;flex-wrap:wrap}
.cxc-name{font-weight:650;color:var(--text-primary)}
.cxc-ko{color:var(--text-secondary);font-weight:400}
.cxc-cnt{font-size:11px;color:var(--warning);background:color-mix(in srgb, var(--warning) 14%, transparent);padding:1px 7px;border-radius:var(--r-pill)}
.cxc-smp{color:var(--text-muted);font-size:11.5px}
</style>"""

_CX_SHELL = """<div id="cxtab">
  <div class="cx-crit">
    <div class="cx-crit-top"><span class="cx-crit-t">\U0001F94A 경쟁 브랜드 — 최근 주목도순</span></div>
    <div class="cx-method2">브랜드를 <b>클릭</b>하면 종합 의견·신제품·확인 포인트가 열립니다. 정렬을 바꿔 다른 기준(성장세·해외판매 등)으로도 볼 수 있어요.</div>
  </div>
  <div class="cx-sortbar"><span class="cx-lbl">이 기준으로 정렬</span>
    <button class="cx-sbtn on" data-k="attn">주목도</button>
    <button class="cx-sbtn" data-k="mo">성장세</button>
    <button class="cx-sbtn" data-k="retail">해외판매</button>
    <button class="cx-sbtn" data-k="google">해외검색</button>
    <button class="cx-sbtn" data-k="demand">국내검색</button>
  </div>
  <div class="cx-segbar"><span class="cx-lbl">사업 구분</span>
    <button class="cx-gbtn on" data-g="all">전체</button>
    <button class="cx-gbtn" data-g="skincare">스킨케어</button>
    <button class="cx-gbtn" data-g="device">디바이스</button>
    <span class="cx-ghint" id="cx-ghint"></span>
  </div>
  <div class="cx-board">
    <div class="cx-bhead"><span>순위</span><span>브랜드</span><span>종합 요약</span><span class="cx-r">성장세</span><span></span></div>
    <div id="cx-rows"></div>
  </div>
  <div class="cx-legend">
    <span class="cx-lg-t">국내 반응</span><span class="cx-lg-d">기사(홍보) vs 네이버 검색(관심) 비교 —</span>
    <span class="cx-lg-i"><i style="background:var(--aqua)"></i>실제 수요=둘 다 늚</span>
    <span class="cx-lg-i"><i style="background:var(--warning)"></i>숨은 수요=검색이 먼저</span>
    <span class="cx-lg-i"><i style="background:var(--critical)"></i>홍보 위주=기사만</span>
    <span class="cx-lg-i"><i style="background:var(--text-secondary)"></i>조용함=변화 적음</span>
  </div>
  <div class="cx-basis">\U0001F4C5 __BASIS__</div>
  <div class="cx-basis">\U0001F504 __CADENCE__</div>
  <div id="cx-detail"><div class="cx-empty">브랜드 행을 클릭하면 “왜 이 점수·이 순위인지” 상세가 열립니다.</div></div>
</div>"""

_CX_SEG_STYLE = """<style>
#cxtab .cx-segbar{display:flex;align-items:center;flex-wrap:wrap;gap:7px;margin:9px 0 2px}
#cxtab .cx-gbtn{background:var(--surface-2);border:1px solid var(--baseline);color:var(--text-secondary);
  border-radius:var(--r-pill);padding:5px 13px;font-size:12px;font-weight:700;cursor:pointer;transition:all .12s}
#cxtab .cx-gbtn:hover{border-color:var(--blue);color:var(--text-primary)}
#cxtab .cx-gbtn.on{background:color-mix(in srgb, var(--blue) 18%, transparent);
  border-color:var(--blue);color:var(--text-primary)}
#cxtab .cx-ghint{font-size:11.5px;color:var(--text-muted);margin-left:4px;line-height:1.5}
#cxtab .cx-ghint b{color:var(--text-secondary);font-weight:700}
#cxtab .cx-summ.cx-pend{color:var(--text-muted);font-style:italic}
#cxtab .cx-empty{padding:18px 16px;font-size:13px;color:var(--text-secondary);line-height:1.7}
#cxtab .cx-empty b{color:var(--text-primary)}
</style>"""

_CX_SCRIPT = r"""<script>
(function(){
  var AX=window.CX_AX, DATA=window.CX_DATA||{};
  var B=Object.keys(DATA).map(function(k){return DATA[k];});
  var VERD={real:{lab:"실제 수요",c:"var(--aqua)",bg:"color-mix(in srgb, var(--aqua) 16%, transparent)",desc:"기사도 늘고 검색도 늚"},
    latent:{lab:"숨은 수요",c:"var(--warning)",bg:"color-mix(in srgb, var(--warning) 16%, transparent)",desc:"검색이 기사보다 먼저 늚"},
    pr:{lab:"홍보 위주",c:"var(--critical)",bg:"color-mix(in srgb, var(--critical) 16%, transparent)",desc:"기사만 늘고 검색은 그대로"},
    stable:{lab:"조용함",c:"var(--text-secondary)",bg:"color-mix(in srgb, var(--text-secondary) 14%, transparent)",desc:"큰 변화 없음"}};
  var curSort="attn", curSeg="all", sel=null;
  // 겸업(both)은 스킨케어·디바이스 양쪽에 모두 나온다. 메디큐브는 스킨케어
  // 경쟁사이면서 동시에 기기 경쟁사다 — 한쪽에만 넣으면 어느 쪽을 보든 빠진다.
  function segOK(b){
    if(curSeg==="all") return true;
    var g=b.seg||"skincare";
    return g===curSeg || g==="both";
  }
  function segList(){return B.filter(segOK);}
  var GEO_KO={US:"미국",USA:"미국",JP:"일본",CN:"중국",EU:"유럽",KR:"한국",GB:"영국",VN:"베트남"};
  function esc(s){return (s==null?"":String(s)).replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;");}
  function tmGeoShort(b){
    var ks=Object.keys(b.tmGeo||{}); if(!ks.length) return b.tm+"건";
    ks.sort(function(x,y){return b.tmGeo[y]-b.tmGeo[x];});
    return ks.slice(0,2).map(function(c){return GEO_KO[c]||c;}).join("·");
  }
  function tmGeoFull(b){
    var ks=Object.keys(b.tmGeo||{}); if(!ks.length) return b.tm+"건 출원";
    ks.sort(function(x,y){return b.tmGeo[y]-b.tmGeo[x];});
    return ks.map(function(c){return (GEO_KO[c]||c)+" "+b.tmGeo[c]+"건";}).join(" · ");
  }
  function moClass(m){return m>=1.15?"cx-up":(m<=0.9?"cx-dn":"cx-flat");}
  function moArrow(m){return m>=1.15?"▲":(m<=0.9?"▼":"▶");}
  function vinfo(v){return VERD[v]||VERD.stable;}
  function sparkSVG(a,w,h,color){
    if(!a||a.length<2) return "";
    var mn=Math.min.apply(null,a),mx=Math.max.apply(null,a),rng=(mx-mn)||1;
    var pts=a.map(function(v,i){return (i/(a.length-1)*(w-2)+1).toFixed(1)+","+(h-1-((v-mn)/rng)*(h-2)).toFixed(1);}).join(" ");
    var lx=w-1,ly=h-1-((a[a.length-1]-mn)/rng)*(h-2);
    return '<svg class="cx-spark" width="'+w+'" height="'+h+'"><polyline points="'+pts+'" fill="none" stroke="'+color+'" stroke-width="1.6" stroke-linejoin="round"/><circle cx="'+lx+'" cy="'+ly.toFixed(1)+'" r="2" fill="'+color+'"/></svg>';
  }
  function topSp(b){
    return AX.map(function(a){return {sp:a.sp,c:a.w*(b.subs[a.k]||0)};}).sort(function(x,y){return y.c-x.c;}).slice(0,2).map(function(x){return x.sp;}).join(" · ");
  }
  function stack(b){
    var tot=0; AX.forEach(function(a){var s=b.subs[a.k]; if(s!=null) tot+=a.w*s;});
    if(tot<=0) return '<div class="cx-stack"></div>';
    var segs=AX.map(function(a){var s=b.subs[a.k]; if(s==null) return "";
      var wpct=(a.w*s/tot)*(b.score||0); return '<div class="cx-seg" style="width:'+wpct.toFixed(1)+'%;background:'+a.c+'"></div>';}).join("");
    return '<div class="cx-stack">'+segs+'</div>';
  }
  function keyOf(b,k){
    if(k==="attn")return (b.high||0)*2+(b.recent4w||0);
    if(k==="mo")return b.mult;
    return (b.subs&&b.subs[k]!=null)?b.subs[k]:-1;
  }
  function firstSent(t){
    t=(t||"").replace(/\*\*(.+?)\*\*/g,"$1").replace(/\s+/g," ").trim();
    var i=t.search(/[.。]\s/); if(i>0&&i<120) t=t.slice(0,i+1);
    return t.slice(0,120);
  }
  // 기사가 한 건도 없는 브랜드는 '조용한 것'이 아니라 '아직 안 걷힌 것'이다.
  // 둘을 같은 빈칸으로 두면 보는 사람이 "이 브랜드는 잠잠하구나"로 읽는다 —
  // 전업 디바이스 9곳이 실제로 그런 상태였다. 말해주는 편이 낫다.
  function notYet(b){ return !(b.recent4w>0) && !b.synth && !b.headline; }
  function summaryLine(b){
    if(notYet(b)) return "아직 기사가 수집되지 않았습니다 — 주간 풀스캔 대기";
    return firstSent(b.synth||b.headline)|| (esc(b.n)+" 최근 신호");
  }
  function fmtMd(t){ return esc(t||"").replace(/\*\*(.+?)\*\*/g,"<b>$1</b>").replace(/\n/g,"<br>"); }
  function fmtMdB(t){ return esc(t||"").replace(/\*\*(.+?)\*\*/g,"<b>$1</b>").replace(/(^|\n)\s*[-•]\s*/g,"$1• ").replace(/\n/g,"<br>"); }
  function productsHTML(b){
    var p=b.products||{}, g=p.global||[], d=p.domestic||[];
    if(!g.length&&!d.length) return "";
    function rows(list,flag){ return list.map(function(x){
      return '<div class="cx-prow"><div class="cx-pflag">'+flag+'</div><div><span class="cx-pn">'+esc(x.name)+'</span>'
        +(x.note?' <span class="cx-pmeta">— '+esc(x.note)+'</span>':'')+'</div></div>'; }).join(""); }
    return '<div class="cx-psec"><div class="cx-t2">🧴 신제품 · 리뉴얼</div>'
      + rows(g,"🌐 해외") + rows(d,"🇰🇷 국내") + '</div>';
  }
  function ruleHead(b){
    var p=[];
    if(b.mult>=1.3)p.push("<b>성장세 가파름</b>(4주 "+b.mult.toFixed(1)+"배)");
    else if(b.mult<=0.8)p.push("<b>성장세 둔화</b>");
    if(b.gt)p.push("해외("+esc(b.gt.geo)+") 검색 급등");
    if(b.verdict)p.push(vinfo(b.verdict).lab);
    if(notYet(b)) return "<b>아직 기사가 수집되지 않았습니다.</b> 점수는 유튜브·상표 등 "
      + "뉴스 밖 신호로만 매겨진 값이라 낮게 보입니다 — 조용하다는 뜻이 아닙니다.";
    return p.join(" · ")||(esc(b.n)+"의 최근 신호 요약");
  }
  function render(){
    var arr=segList().sort(function(a,b){return keyOf(b,curSort)-keyOf(a,curSort);});
    var hint=document.getElementById("cx-ghint");
    if(hint){
      var nb=B.filter(function(x){return (x.seg||"skincare")==="both";}).length;
      hint.innerHTML = curSeg==="all"
        ? "전체 <b>"+B.length+"곳</b>"
        : "<b>"+arr.length+"곳</b>" + (nb?" (스킨케어·디바이스 겸업 "+nb+"곳 포함)":"");
    }
    if(!arr.length){
      document.getElementById("cx-rows").innerHTML=
        '<div class="cx-empty">이 구분에 <b>표시할 브랜드가 없습니다.</b><br>'
        +'등록은 돼 있으나 아직 기사가 쌓이지 않았으면 순위에 오르지 않습니다.</div>';
      return;
    }
    document.getElementById("cx-rows").innerHTML=arr.map(function(b,i){
      var rank=i+1;
      return '<div class="cx-lrow" data-n="'+esc(b.n)+'">'
        +'<div class="cx-rank"><span class="cx-rnum '+(rank===1?"top":"")+'">'+rank+'</span></div>'
        +'<div><span class="cx-bname">'+esc(b.n)+'</span>'+(b.tier===1?'<span class="cx-btier">★1군</span>':'')+'</div>'
        +'<div class="cx-summ'+(notYet(b)?" cx-pend":"")+'">'+esc(summaryLine(b))+'</div>'
        +'<div class="cx-mo '+moClass(b.mult)+'">'+moArrow(b.mult)+' '+b.mult.toFixed(1)+'배</div>'
        +'<div class="cx-chev">›</div></div>';
    }).join("");
    var rows=document.querySelectorAll("#cxtab .cx-lrow");
    Array.prototype.forEach.call(rows,function(r){
      r.addEventListener("click",function(){pick(r.getAttribute("data-n"));});
      if(r.getAttribute("data-n")===sel)r.classList.add("sel");
    });
  }
  function pick(name){
    sel=name;
    var b=null; for(var i=0;i<B.length;i++){if(B[i].n===name){b=B[i];break;}}
    if(!b)return;
    // 목록에서 본 순위와 상세의 순위가 달라지면 안 된다 — 같은 필터로 센다.
    var arr=segList().sort(function(a,c){return keyOf(c,curSort)-keyOf(a,curSort);});
    var rank=0; for(var j=0;j<arr.length;j++){if(arr[j].n===name){rank=j+1;break;}}
    var v=vinfo(b.verdict);
    var evParts=[];
    if(b.arts&&b.arts.length) evParts.push('<span class="cx-h">핵심 기사</span>'+b.arts.map(function(a){
        var link=a.u?' <a href="'+esc(a.u)+'" target="_blank" rel="noopener" style="color:var(--blue);font-weight:600">원문↗</a>':'';
        return "· "+esc(a.t)+link+(a.s?'<br><span style="color:var(--text-muted)">'+esc(a.s)+'</span>':"");
      }).join("<br>"));
    if(b.moves&&b.moves.length) evParts.push('<span class="cx-h">최근 움직임</span>'+b.moves.map(function(m){return "· "+esc(m);}).join("<br>"));
    if(b.tm>0){
      var _mk=(b.tmMarks&&b.tmMarks.length)?' · 출원명 예: '+b.tmMarks.map(esc).join(", "):'';
      evParts.push('<span class="cx-h">해외 상표</span>'+tmGeoFull(b)+_mk+' — 진출 준비 정황 '
        +'<a href="#" onclick="cxJumpTM();return false;" style="color:var(--blue);font-weight:600">상표 자세히 →</a>');
    }
    if(b.neg) evParts.push('<span class="cx-h">악재</span>'+esc(b.neg));
    var evHTML=evParts.length?('<details class="cx-ev"><summary>근거 자세히 (핵심 기사·최근 움직임·상표·악재)</summary><div class="cx-evtext">'+evParts.join("")+'</div></details>'):"";
    document.getElementById("cx-detail").innerHTML=
      '<div class="cx-dhead"><span class="cx-dpin">📌 선택 브랜드</span><span class="cx-dname">'+esc(b.n)+'</span>'+(b.tier===1?'<span class="cx-dtier">1군</span>':'')+'</div>'
      +'<div class="cx-dbody">'
      +(b.synth?'<div class="cx-synth"><div class="cx-synth-t">🧭 종합 — 이 브랜드는 어디로 크고 있나</div><div class="cx-synth-b">'+fmtMd(b.synth)+'</div></div>'
              :'<p class="cx-dlead">'+(b.headline?fmtMd(b.headline):ruleHead(b))+'</p>')
      +'<div class="cx-chips">'
        +'<div class="cx-chip"><span class="cx-k">성장세(4주)</span><span class="cx-v '+moClass(b.mult)+'">'+moArrow(b.mult)+' '+b.mult.toFixed(1)+'배</span></div>'
        +'<div class="cx-chip"><span class="cx-k">주요 뉴스</span><span class="cx-v">'+b.high+'건</span></div>'
        +(b.gt?'<div class="cx-chip"><span class="cx-k">해외 검색 '+esc(b.gt.geo)+'</span><span class="cx-v cx-up">▲'+b.gt.mult.toFixed(1)+'배</span></div>':'<div class="cx-chip"><span class="cx-k">해외 검색</span><span class="cx-v" style="color:var(--text-muted)">잠잠</span></div>')
        +'<div class="cx-chip"><span class="cx-k">국내 반응</span><span class="cx-v" style="color:'+v.c+'">'+v.lab+'</span></div>'
      +'</div>'
      +productsHTML(b)
      +(b.angle?'<div class="cx-angle"><div class="cx-angle-t">🔎 확인·주시 포인트</div><div class="cx-angle-b">'+fmtMdB(b.angle)+'</div></div>':"")
      +evHTML
      +'<div class="cx-dbasis">📅 <b>'+(window.CX_BASIS||"최근 4주")+'</b> 기준 · 기사·네이버검색·구글검색·아마존·올리브영·상표 데이터를 합쳐 자동으로 만든 요약입니다.</div>'
      +'</div>';
    render();
    try{document.getElementById("cx-detail").scrollIntoView({behavior:"smooth",block:"nearest"});}catch(e){}
  }
  window.cxJumpTM=function(){
    var f=document.querySelector(".evidence-fold"); if(f) f.open=true;
    var el=document.getElementById("cx-ev-tm");
    if(el) try{el.scrollIntoView({behavior:"smooth",block:"start"});}catch(e){}
  };
  function init(){
    if(!document.getElementById("cxtab"))return;
    var btns=document.querySelectorAll("#cxtab .cx-sbtn");
    Array.prototype.forEach.call(btns,function(btn){
      btn.addEventListener("click",function(){
        Array.prototype.forEach.call(btns,function(x){x.classList.remove("on");});
        btn.classList.add("on"); curSort=btn.getAttribute("data-k"); render();
      });
    });
    var gbt=document.querySelectorAll("#cxtab .cx-gbtn");
    Array.prototype.forEach.call(gbt,function(btn){
      btn.addEventListener("click",function(){
        Array.prototype.forEach.call(gbt,function(x){x.classList.remove("on");});
        btn.classList.add("on"); curSeg=btn.getAttribute("data-g"); sel=null; render();
      });
    });
    window.cxFilterSegment=function(g){            // 다음 먹거리에서 드릴인으로 부른다
      Array.prototype.forEach.call(gbt,function(x){
        x.classList.toggle("on", x.getAttribute("data-g")===g);});
      curSeg=g; sel=null; render();
    };
    render();
  }
  if(document.readyState==="loading")document.addEventListener("DOMContentLoaded",init);
  else init();
})();
</script>"""


def _parse_insight_sections(strategy: str):
    """LLM 전략 텍스트(### 한줄 요약/### 최근 움직임/### 관전 포인트) → (headline, moves[], angle)."""
    secs, cur = {}, None
    for line in (strategy or "").splitlines():
        if line.startswith("### "):
            cur = line[4:].strip()
            secs[cur] = []
        elif cur is not None:
            secs[cur].append(line)

    def grab(*names):
        for want in names:
            for k, v in secs.items():
                if want in k:
                    return "\n".join(v).strip()
        return ""

    headline = grab("한줄 요약", "전략 요약")
    tag = grab("전략 태그").strip().lstrip("-•*·∙◦ ").strip().split("\n")[0][:40]
    angle = grab("관전 포인트", "시사점")
    synth = grab("종합 의견", "종합")
    moves = []
    for ln in grab("최근 움직임").splitlines():
        t = _strip_bullet(ln)
        if t:
            moves.append(t)
    if not headline and not moves and not angle:          # 섹션 없는 폴백 텍스트
        headline = (strategy or "").strip().split("\n")[0][:200]
    return headline, tag, moves[:4], angle, synth


def _build_competitor_dossier(composite, brand_radar, demand_tri, search_spikes,
                              negative_signals, trademark_sig, brand_insights, score_trend,
                              brand_products=None, segments=None):
    """경쟁사 드릴인용 — 브랜드별 신호를 하나로 병합해 JSON 문자열로. (데이터 로직 변경 없음)"""
    radar = {r["brand"]: r for r in (brand_radar or [])}
    demand = {d["brand"]: d for d in (demand_tri or [])}
    gspk: dict = {}
    for s in (search_spikes or []):
        b = s.get("brand")
        if not b:
            continue
        if b not in gspk or (s.get("spike_ratio", 0) > gspk[b]["mult"]):
            gspk[b] = {"mult": round(s.get("spike_ratio", 0), 1),
                       "geo": _cx_geo(s.get("geo") or "", s.get("geo") or "해외")}
    neg: dict = {}
    for n in (negative_signals or []):
        b = n.get("brand")
        if b and b not in neg:
            neg[b] = ((n.get("title") or "").strip()[:120]) or "리스크 신호 포착"
    tmb: dict = {}
    for tb in (trademark_sig or {}).get("brands", []):
        tmb[tb["brand"]] = tmb.get(tb["brand"], 0) + (tb.get("recent") or 0)
    # 상표 국가 분포 + 출원명 샘플(어디에 뭘 냈나)
    tm_geo: dict = {}
    tm_marks: dict = {}
    for f in (trademark_sig or {}).get("feed", []):
        b = f.get("brand")
        if not b:
            continue
        cc = (f.get("country") or "").upper() or "기타"
        tm_geo.setdefault(b, {})
        tm_geo[b][cc] = tm_geo[b].get(cc, 0) + 1
        tm_marks.setdefault(b, [])
        if f.get("mark") and len(tm_marks[b]) < 4 and f["mark"] not in tm_marks[b]:
            tm_marks[b].append(f["mark"])
    # 지난 스냅샷 순위(순위 변동용)
    prev_scores = {b: o["scores"][-2] for b, o in (score_trend or {}).items()
                   if o.get("scores") and len(o["scores"]) >= 2}
    prev_rank = {b: i for i, b in
                 enumerate(sorted(prev_scores, key=lambda x: prev_scores[x], reverse=True), 1)}

    out: dict = {}
    for c in (composite or []):
        b = c["brand"]
        subs = c.get("subs") or {}
        r = radar.get(b, {})
        d = demand.get(b, {})
        ins = (brand_insights or {}).get(b, {})
        headline, tag, moves, angle, synth = _parse_insight_sections(ins.get("strategy", ""))
        arts = []
        for a in (ins.get("key_articles") or []):
            _t = (a.get("title_ko") or a.get("title") or "").strip()
            if not _t:
                continue
            arts.append({"t": _t, "s": (a.get("details") or "").strip()[:120],
                         "u": (a.get("url") or "").strip()})
            if len(arts) >= 3:
                break
        st = (score_trend or {}).get(b, {})
        _ko = BRAND_KO_NAMES.get(b)
        _name = (_ko[0] if isinstance(_ko, list) and _ko else (_ko or b))
        out[b] = {
            "n": _name,
            "tier": c.get("tier", 2),
            "score": c.get("score") or 0,
            "rank": c.get("rank"),
            "prevRank": prev_rank.get(b),
            "subs": {k: (round(v * 100) if v is not None else None) for k, v in subs.items()},
            "present": c.get("present") or {},
            "mult": round(float(r.get("momentum") or 1.0), 2),
            "recent4w": r.get("recent_4w", 0),
            "high": r.get("recent_high", 0),
            "verdict": c.get("verdict") or d.get("verdict"),
            "gt": gspk.get(b),
            "neg": neg.get(b),
            "tm": tmb.get(b, 0),
            "tmGeo": tm_geo.get(b, {}),
            "tmMarks": tm_marks.get(b, []),
            "spark": list(st.get("scores") or [])[-8:],
            "headline": headline,
            "tag": tag,
            "moves": moves,
            "angle": angle,
            "synth": synth,
            "arts": arts,
            "products": (brand_products or {}).get(b, {"global": [], "domestic": []}),
            # 사업 구분. 값이 없으면 스킨케어로 본다 — '구분 없음' 칸을 만들면
            # 거기에 대부분이 쌓여 필터가 무의미해진다.
            "seg": (segments or {}).get(b, "skincare"),
        }
    return json.dumps(out, ensure_ascii=False)


def _render_competitor_tab(dossier_json: str, basis_text: str,
                           detail_basis: str, cadence_text: str) -> str:
    """경쟁사 탭 본문 — 리더보드 + 드릴인 상세(JS). 근거자료 접이식은 호출측 f-string에서 붙임."""
    ax_js = ",".join(
        "{k:'%s',n:'%s',sp:'%s',c:'%s',w:%d}" % (k, n, sp, c, w)
        for (k, n, sp, c, w) in _CX_AX)
    return (_CX_STYLE + _CX_SEG_STYLE
            + _CX_SHELL.replace("__BASIS__", html_lib.escape(basis_text))
                       .replace("__CADENCE__", html_lib.escape(cadence_text))
            + "<script>window.CX_DATA=" + dossier_json
            + ";window.CX_AX=[" + ax_js + "]"
            + ";window.CX_BASIS=" + json.dumps(detail_basis, ensure_ascii=False)
            + ";</script>"
            + _CX_SCRIPT)


_VERDICT_KO = {"real": "실제 수요", "latent": "숨은 수요", "pr": "홍보 위주", "stable": "조용함"}
_BRIEF_LABEL = {
    "market":   {"t": "뜨는 시장",   "c": "var(--good)", "d": "국가 자체가 성장 — 여러 브랜드 동시 반응"},
    "verified": {"t": "판매까지 검증", "c": "var(--critical)", "d": "리테일 상위 + 검색 동반"},
    "pr":       {"t": "홍보 우세",    "c": "var(--warning)", "d": "보도는 많으나 검색·판매 미동반"},
    "watch":    {"t": "관찰 대상",    "c": "var(--blue)", "d": "신호는 있으나 아직 한 축 중심"},
    "early":    {"t": "초기 신호",    "c": "var(--text-secondary)", "d": "아직 뉴스 한 축뿐"},
}
_BRIEF_STYLE = """<style>
#bf2{margin-top:4px}
#bf2 .tongp{padding:16px 18px;background:linear-gradient(135deg,var(--surface-3),var(--surface-2));border:1px solid var(--baseline);border-left:3px solid var(--warning);border-radius:var(--r-lg);margin:0 0 14px}
#bf2 .tongp .tl{font-size:11px;letter-spacing:.14em;color:var(--warning);font-weight:800;margin-bottom:8px}
#bf2 .tongp p{margin:0;font-size:15.5px;line-height:1.7;color:var(--text-primary);font-weight:600}
#bf2 .tw{margin-top:12px;padding-top:11px;border-top:1px solid color-mix(in srgb, var(--warning) 22%, transparent)}
#bf2 .twl{font-size:10.5px;letter-spacing:.12em;color:var(--warning);font-weight:800}
#bf2 .tw ul{margin:6px 0 0;padding-left:16px}
#bf2 .tw li{font-size:13px;color:var(--text-secondary);line-height:1.6}
#bf2 .bf-strip{display:flex;flex-wrap:wrap;gap:8px;margin:0 0 8px}
#bf2 .bf-kpi{background:var(--surface-2);border:1px solid var(--baseline);border-radius:var(--r-md);padding:8px 13px;min-width:96px}
#bf2 .bf-kpi .n{font-size:19px;font-weight:800;color:var(--text-primary);font-variant-numeric:tabular-nums}
#bf2 .bf-kpi .k{font-size:11px;color:var(--text-muted);display:block}
#bf2 .bsec{font-size:14px;font-weight:800;margin:24px 0 11px;display:flex;align-items:center;gap:9px;flex-wrap:wrap}
#bf2 .bsec .sub{font-size:11px;color:var(--text-muted);font-weight:500}
#bf2 .mkt{background:var(--surface-2);border:1px solid var(--baseline);border-radius:var(--r-lg);padding:15px 18px}
#bf2 .mrow{display:grid;grid-template-columns:120px 1fr 54px;align-items:center;gap:11px;padding:4px 0}
#bf2 .mc{font-size:12.5px;color:var(--text-primary);font-weight:600}
#bf2 .mbar{position:relative;background:rgba(255,255,255,.05);border-radius:var(--r-sm);height:18px;overflow:hidden}
#bf2 .mbar>div{height:100%;background:linear-gradient(90deg,var(--blue),var(--blue));border-radius:var(--r-sm)}
#bf2 .ml{position:absolute;right:8px;top:0;height:100%;display:flex;align-items:center;font-size:11px;color:var(--text-primary);font-weight:700}
#bf2 .my{font-size:12px;font-weight:700;text-align:right;color:var(--text-secondary);font-variant-numeric:tabular-nums}
#bf2 .bigcap{margin-top:10px;padding-top:10px;border-top:1px solid var(--baseline);font-size:11px;color:var(--text-muted)}
#bf2 .list{border:1px solid var(--baseline);border-radius:var(--r-lg);overflow:hidden;background:var(--surface-2)}
#bf2 .brow{padding:13px 16px;cursor:pointer;border-bottom:1px solid color-mix(in srgb, var(--baseline) 55%, transparent);transition:background .12s}
#bf2 .brow:hover{background:color-mix(in srgb, var(--blue) 6%, transparent)}
#bf2 .bhead{display:grid;grid-template-columns:20px 118px 1fr auto 76px;align-items:center;gap:12px}
#bf2 .bsum{font-size:12.5px;color:var(--text-secondary);line-height:1.55;margin:7px 0 0 32px;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
#bf2 .bsigs{margin:7px 0 0 32px;font-size:11.5px;color:var(--text-muted);display:flex;flex-wrap:wrap;
  align-items:baseline;gap:0 18px}
#bf2 .bsigs span{white-space:nowrap;cursor:help;position:relative;padding-left:11px}
#bf2 .bsigs span::before{content:"";position:absolute;left:0;top:50%;width:3px;height:3px;
  border-radius:50%;background:var(--text-muted);transform:translateY(-50%)}
#bf2 .bsigs i{font-style:normal;color:var(--text-muted)}
#bf2 .bsigs b{color:var(--text-primary);font-weight:700;font-variant-numeric:tabular-nums}
#bf2 .bsigs u{text-decoration:none;color:var(--text-muted);margin-left:6px}
#bf2 .bbasis{font-size:11px;color:var(--text-muted);margin:10px 2px 0;line-height:1.65}
#bf2 .bbasis b{color:var(--text-secondary);font-weight:600}
#bf2 .tri{color:var(--text-muted);font-size:12px;transition:transform .15s;display:inline-block}
#bf2 .tri.op{transform:rotate(90deg);color:var(--warning)}
#bf2 .bname{font-size:16px;font-weight:800;color:var(--text-primary)}
#bf2 .bflags{font-size:12px;color:var(--text-secondary);font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
#bf2 .bctry{font-size:12px;color:var(--text-muted);font-weight:600;white-space:nowrap}
#bf2 .battn{width:76px;height:6px;background:rgba(255,255,255,.08);border-radius:var(--r-sm);overflow:hidden;display:inline-block}
/* 주황→호박 그라디언트였다. 주의도 막대라 색이 값을 말하는 것처럼 읽혔다 —
   채움 길이만 값을 말하게 단색으로 둔다. */
#bf2 .battn>span{display:block;height:100%;background:var(--warning)}
#bf2 .bexp{display:none;padding:4px 16px 16px 48px;background:var(--surface-1);border-bottom:1px solid color-mix(in srgb, var(--baseline) 55%, transparent)}
#bf2 .bexp.op{display:block}
#bf2 .ccb{padding:12px 0;border-top:1px solid color-mix(in srgb, var(--baseline) 50%, transparent)}
#bf2 .ccb:first-child{border-top:0}
#bf2 .cch{font-size:14px;font-weight:700;display:flex;align-items:center;gap:8px;margin-bottom:6px;color:var(--text-primary)}
#bf2 .cdot{width:8px;height:8px;border-radius:50%;background:var(--warning);flex:none}
#bf2 .clab{font-size:10px;font-weight:800;padding:2px 7px;border-radius:var(--r-pill)}
#bf2 .cprod{font-size:13.5px;color:var(--text-primary);margin:3px 0}
#bf2 .cprod b{font-weight:700}
#bf2 .cprod a{color:var(--text-primary);text-decoration:none;border-bottom:1px dashed var(--text-muted)}
#bf2 .cprod a:hover{color:var(--blue)}
#bf2 .cpm{display:block;font-size:11.5px;color:var(--text-secondary);margin-top:2px}
#bf2 .cwhy{font-size:13px;color:var(--text-secondary);margin:5px 0 0;line-height:1.55}
#bf2 .cstrat{font-size:13px;color:var(--blue);margin:6px 0 0;line-height:1.55}
#bf2 .quiet{font-size:11.5px;color:var(--text-muted);margin:12px 0 0;padding:10px 14px;background:var(--surface-1);border:1px solid var(--baseline);border-radius:var(--r-md);line-height:1.6}
#bf2 .quiet>summary{cursor:pointer;list-style:none;color:var(--text-muted)}
#bf2 .quiet>summary::-webkit-details-marker{display:none}
#bf2 .quiet>summary::before{content:"▸ ";color:var(--text-muted)}
#bf2 .quiet[open]>summary::before{content:"▾ "}
#bf2 .quiet .qnames{margin-top:7px;color:var(--text-muted)}
#bf2 .bhint{font-size:11.5px;color:var(--text-muted);margin:10px 2px 0;text-align:center}
#bf2 .bf-empty{color:var(--text-muted);font-size:13px;padding:16px}
</style>"""

_BF_TAC = {"신시장_진출": ("🚩", "신흥시장 선점"), "유통_채널": ("🏬", "유통망 확대"),
           "신제품_런칭": ("🧪", "신제품 출시"), "브랜드_마케팅": ("📣", "브랜드 마케팅"),
           "인플루언서_협업": ("👥", "인플루언서"), "가격_프로모션": ("🏷️", "프로모션"),
           "투자_BD": ("🤝", "투자·제휴")}
_BF_CHNORM = {"ulta beauty": "얼타뷰티", "ulta": "얼타뷰티", "얼타뷰티": "얼타뷰티", "얼타": "얼타뷰티",
              "sephora": "세포라", "세포라": "세포라", "amazon": "아마존", "아마존": "아마존",
              "olive young": "올리브영", "올리브영": "올리브영", "oliveyoung": "올리브영",
              "qoo10": "큐텐", "큐텐": "큐텐", "큐텐재팬": "큐텐재팬", "coupang": "쿠팡", "쿠팡": "쿠팡",
              "costco": "코스트코", "코스트코": "코스트코", "boots": "부츠", "iherb": "아이허브",
              "콜스": "콜스", "kohls": "콜스", "kohl's": "콜스", "나이카": "나이카", "무신사": "무신사",
              "다이소": "다이소", "cj온스타일": "CJ온스타일", "롯데온": "롯데온", "plaza": "플라자",
              "플라자": "플라자", "로프트": "로프트", "walmart": "월마트"}
_BF_PROD_PRE = [r"^d[\'’]?alba\s*(piedmont)?", r"^SKIN1004", r"^Beauty of Joseon", r"^Abib",
                r"^Anua", r"^ANUA\([^)]*\)", r"^CENTELLIAN\s*24", r"^MEDIHEAL", r"^medicube",
                r"^COSRX", r"^VT", r"^Numbuzin", r"^numbuzin", r"^Mixsoon", r"^mixsoon"]


# 런타임 승인 매핑(value_mappings active) — generate_report에서 채움. 코드배포 없이 반영.
_BF_CC_RUNTIME: dict = {}


def _bf_cty(c):
    """브리핑 본문용 국가 한국어명(긴 표기 — '아랍에미리트').

    표를 여기 복사해 두지 않는다. 예전엔 복사본이 있어서 한쪽에만 코드를
    추가하면 다른 쪽에 'MN'·'NP'가 코드 그대로 노출됐다. 정본은 config/vocab이고,
    DB 승인 매핑(_BF_CC_RUNTIME)만 그 위에 덮는다.
    """
    c = _ncc(c)
    return _BF_CC_RUNTIME.get(c) or _vocab_country_ko(c)


def _bf_prod_name(p):
    import re as _re
    if not p:
        return None
    p = _re.sub(r"\[[^\]]*\]", "", p)
    p = _re.sub(r"\s+", " ", p).strip(" ,·-")
    for pre in _BF_PROD_PRE:
        p = _re.sub(pre, "", p, flags=_re.I).strip(" ,·-")
    return p[:48] or None


def _brand_signal_strip(brand, velocity=None, social=None, hits=None) -> str:
    """브랜드 신호 한 줄 — 판매속도·소셜판정·발표안착.

    색칠한 배지를 옆으로 늘어놓으면 난잡하고 '이 숫자가 어디서 온 건지'가 안 보인다.
    → 출처를 접두어로 앞세우고(아마존 리뷰 / 유튜브 / 발표→안착), 값만 강조하는
      한 줄 텍스트로. 상세 근거는 title 툴팁 + 섹션 하단 기준 캡션.
    """
    parts = []
    v = (velocity or {}).get(brand)
    if v and v.get("velocity"):
        tip = (f"아마존 리뷰 증가 속도 · 최근 35일 · 상품 {v.get('products',0)}개"
               f"(같은 ASIN의 마켓 중복 제거) · 상품당 중앙값 {v.get('median',0):,.0f}/일")
        parts.append(f'<span title="{_esc(tip)}"><i>아마존 리뷰</i> '
                     f'<b>+{v["velocity"]:,.0f}</b>/일'
                     f'<u>상품당 {v.get("median",0):,.0f}</u></span>')
    s = (social or {}).get(brand)
    if s and s.get("views"):
        tip = (f"유튜브 최근 30일 조회 {s['views']:,}회 · 전용 콘텐츠 {s['focus_pct']}% · "
               f"공식채널(광고) {s['official_pct']}% · 참여율 {s['engagement']}% → {s['desc']}")
        parts.append(f'<span title="{_esc(tip)}"><i>유튜브</i> '
                     f'<b>{s["views"]/10000:,.0f}만</b>회'
                     f'<u>{_esc(s["label"])}</u></span>')
    # get_launch_hits는 {brand, announced[], retail[{product,country,category,rank,reviews}]}
    # 구조라 country·rank가 최상위에 없다. 최상위에서 찾다가 KeyError가 나 이 신호가
    # 통째로 죽고 있었다(브리핑 신호줄에 '신제품 순위 진입'이 한 번도 안 떴다).
    hb = [h for h in (hits or []) if h.get("brand") == brand]
    items = [r for h in hb for r in (h.get("retail") or []) if r.get("rank")]
    if items:
        ranked = sorted(items, key=lambda x: x.get("rank") or 999)
        top = ranked[0]
        _tip_parts = [_bf_cty(r.get("country") or "") + " " + str(r.get("rank")) + "위" for r in ranked[:3]]
        tip = "뉴스로 출시를 알린 신제품이 실제 아마존 판매 순위에 오른 사례(리뷰 100+ 기준) · " + " / ".join(_tip_parts)
        parts.append(f'<span title="{_esc(tip)}"><i>신제품 순위 진입</i> '
                     f'<b>{len(items)}</b>건'
                     f'<u>최고 {_esc(_bf_cty(top.get("country") or ""))} {top.get("rank")}위</u></span>')
    return f'<div class="bsigs">{"".join(parts)}</div>' if parts else ""


def _render_brief_feed(records, rp=None, mkt=None, strat_data=None, asof="",
                       monitored=None, days_label="", velocity=None, social=None,
                       launch_hits=None) -> str:
    """브리핑 — 종합 총평 + 급성장 시장 + 브랜드별 국가 공략(접힘/펼침, 나라별 제품·왜·전략).
    strat_data: build_brief_strategy 반환({strat,why,bsum,tongp,active}). 없으면 총평·해석 생략.
    velocity/social/launch_hits: 브랜드 단위 보조 신호(있으면 카드에 한 줄로 얹음)."""
    if not records:
        return _BRIEF_STYLE + '<div id="bf2"><p class="bf-empty">최근 기간에 잡힌 경쟁 활동이 없습니다.</p></div>'
    rp = rp or {}
    mkt = mkt or []
    sd = strat_data or {}
    strat = sd.get("strat", {})
    why = sd.get("why", {})
    bsum = sd.get("bsum", {})
    tongp = sd.get("tongp", "")
    watch = sd.get("watch") or []

    def _bko(b):
        v = BRAND_KO_NAMES.get(b)
        return (v[0] if isinstance(v, list) and v else (v or b))

    def _line_of(r):
        from analytics.brief_strategy import is_meaningful_line
        v = strat.get((r["brand"], r["country"]))
        return v.strip() if (v and is_meaningful_line(v)) else None

    def _channels(r, k=3):
        agg = {}
        for name, cnt in (r.get("channels") or {}).items():
            nn = _BF_CHNORM.get(str(name).strip().lower(), str(name).strip())
            agg[nn] = agg.get(nn, 0) + cnt
        return [x for x, _ in sorted(agg.items(), key=lambda z: -z[1])][:k]

    def _tactics(r, k=2):
        t = r.get("tactics") or {}
        return [kk for kk, _ in sorted(t.items(), key=lambda z: -z[1]) if kk in _BF_TAC][:k]

    from collections import defaultdict as _dd
    g = _dd(list)
    for r in records:
        g[r["brand"]].append(r)

    def _brand_countries(b, rs):
        cc_map = {}
        bc = (rp.get(b) or {}).get("by_country") or {}
        for cc, it in bc.items():
            if (it.get("review_count") or 0) < 100:
                continue
            cc_map.setdefault(cc, {})["prod"] = it
            cc_map[cc]["why"] = why.get((b, cc))
        for r in rs:
            ln = _line_of(r)
            if not ln:
                continue
            d = cc_map.setdefault(r["country"], {})
            d["strat"] = ln
            d["label"] = r["label"]
        def keyf(kv):
            cc, d = kv
            return (0 if d.get("prod") else 1, d.get("prod", {}).get("rank", 999))
        return sorted(cc_map.items(), key=keyf)

    brands = sorted(g.items(), key=lambda x: -sum(r.get("attn", 0) for r in x[1]))
    maxb = max((sum(r.get("attn", 0) for r in rs) for _, rs in brands), default=1)

    rows_html = ""
    idx = 0
    shown_brands = set()
    for b, rs in brands:
        ccs = _brand_countries(b, rs)
        if not ccs:
            continue
        idx += 1
        shown_brands.add(b)
        battn = sum(r.get("attn", 0) for r in rs)
        aw = battn / maxb * 100
        _cn = [_bf_cty(cc) for cc, _ in ccs]
        ctrytxt = " · ".join(_cn[:4]) + (f" 외 {len(_cn)-4}" if len(_cn) > 4 else "")
        blocks = ""
        for cc, d in ccs[:6]:
            lab = ""
            if d.get("label"):
                lm = _BRIEF_LABEL.get(d["label"], _BRIEF_LABEL["watch"])
                lab = f'<span class="clab" style="color:{lm["c"]};background:{lm["c"]}1a">{lm["t"]}</span>'
            prodhtml = ""
            if d.get("prod"):
                it = d["prod"]
                pn = _bf_prod_name(it.get("product")) or "제품"
                rk = it["rank"]
                cat = it.get("category") or ""
                rv = it.get("review_count") or 0
                rating = it.get("rating")
                url = it.get("url")
                star = f" · ★{rating}" if rating else ""
                pn_h = (f'<a href="{_esc(url)}" target="_blank" rel="noopener">{_esc(pn)}</a>'
                        if url else _esc(pn))
                prodhtml = (f'<div class="cprod">🛒 <b>{pn_h}</b>'
                            f'<span class="cpm">아마존 {_esc(cat)} {rk}위 · 리뷰 {rv:,}{star}</span></div>')
                if d.get("why"):
                    prodhtml += f'<div class="cwhy">💡 {_esc(d["why"])}</div>'
            strat_h = f'<div class="cstrat">📈 {_esc(d["strat"])}</div>' if d.get("strat") else ""
            blocks += (f'<div class="ccb"><div class="cch"><span class="cdot"></span>'
                       f'<b>{_esc(_bf_cty(cc))}</b> {lab}</div>{prodhtml}{strat_h}</div>')
        bs = _esc(bsum.get(b) or "")
        sig_strip = _brand_signal_strip(b, velocity, social, launch_hits)
        rows_html += (
            f'<div class="brow" onclick="bf2tg({idx})"><div class="bhead">'
            f'<span class="tri" id="bf2t{idx}">▸</span>'
            f'<span class="bname">{_esc(_bko(b))}</span>'
            f'<span class="bflags">{ctrytxt}</span>'
            f'<span class="bctry">{len(ccs)}개국</span>'
            f'<span class="battn"><span style="width:{aw:.0f}%"></span></span></div>'
            f'<div class="bsum">{bs}</div>{sig_strip}</div>'
            f'<div class="bexp" id="bf2e{idx}">{blocks}</div>')

    # ── 급성장 시장(성장률 순, $8M+) ──
    mk = [m for m in mkt if m.get("yoy_pct") is not None and m.get("exp_usd_3m", 0) >= 8e6]
    mk = sorted(mk, key=lambda z: -z["yoy_pct"])[:6]
    ymax = max((m["yoy_pct"] for m in mk), default=1)
    mbars = ""
    for m in mk:
        w = max(m["yoy_pct"] / ymax * 100, 7)
        usd = m["exp_usd_3m"] / 1e6
        mbars += (f'<div class="mrow"><span class="mc">{_esc(m["country_name"])}</span>'
                  f'<div class="mbar"><div style="width:{w:.0f}%"></div>'
                  f'<span class="ml">전년比 ▲{m["yoy_pct"]:.0f}%</span></div>'
                  f'<span class="my">${usd:,.0f}M</span></div>')
    big = sorted([m for m in mkt if m.get("exp_usd_3m")], key=lambda z: -z["exp_usd_3m"])[:3]
    big_cap = " · ".join(f'{_esc(m["country_name"])} ${m["exp_usd_3m"]/1e6:,.0f}M' for m in big)
    mkt_html = (f'<div class="bsec">🔥 급성장 중인 시장 <span class="sub">수출 증가율 순 · '
                f'관세청 확정월 vs 전년동기 · HS330499</span></div>'
                f'<div class="mkt">{mbars}<div class="bigcap">규모 최대 시장(절대 수출액): {big_cap}</div></div>') if mk else ""

    # ── KPI ──
    n = len(records)
    nh = sum(1 for r in records if r.get("importance") == "high" or (r.get("high_cnt") or 0) > 0)
    nver = len({r["brand"] for r in records if r["label"] == "verified"})
    nmkt = len({r["country"] for r in records if r["label"] == "market"})
    kpis = (f'<div class="bf-strip">'
            f'<div class="bf-kpi"><span class="n">{n}</span><span class="k">이번 주 신호</span></div>'
            f'<div class="bf-kpi"><span class="n">{nh}</span><span class="k">HIGH 중요</span></div>'
            f'<div class="bf-kpi"><span class="n">{nver}</span><span class="k">판매 검증</span></div>'
            f'<div class="bf-kpi"><span class="n">{nmkt}</span><span class="k">뜨는 시장(국)</span></div>'
            f'</div>')

    # ── 이번 주의 한 방(+지켜볼 것) — 슬랙 브리핑과 동일 문구(brief_strategy 단일 출처) ──
    _wh = ("".join(f'<li>{_esc(w)}</li>' for w in watch[:2])) if watch else ""
    watch_html = (f'<div class="tw"><span class="twl">지켜볼 것</span><ul>{_wh}</ul></div>') if _wh else ""
    tongp_html = (f'<div class="tongp"><div class="tl">📌 이번 주의 한 방</div>'
                  f'<p>{_esc(tongp)}</p>{watch_html}</div>') if tongp else ""

    # ── 조용 브랜드 ──
    quiet_html = ""
    if monitored:
        quiet = sorted(_bko(m) for m in monitored if m not in shown_brands)
        if quiet:
            # 안 움직인 브랜드 이름을 전부 나열하면 소음이다. 기획팀의 '하단 표기'
            # 요구는 지키되 기본은 한 줄로 접고, 눌러야 이름이 보이게 한다.
            quiet_html = (
                '<details class="quiet"><summary>'
                f'외 {len(quiet)}개 브랜드 이번 주 활동 없음</summary>'
                '<div class="qnames">' + " · ".join(_esc(q) for q in quiet)
                + '</div></details>')
    mon_n = len(monitored) if monitored else len(shown_brands)

    basis = f'{days_label}'
    if asof:
        basis += f' · 데이터 기준 {asof}(KST) · 매일 자동 수집'
    # 신호 칩은 출처·기준이 제각각이라(아마존/유튜브/뉴스) 반드시 기준을 같이 표기
    _has_sig = any([velocity, social, launch_hits])
    _sig_basis = (
        '<p class="bbasis">'
        '<b>아마존 리뷰 +N/일</b> 그 브랜드 상품의 리뷰가 하루 몇 개씩 늘어나는지(최근 35일). '
        '같은 상품은 ASIN 기준으로 묶어 마켓 중복을 뺐다. 판매 '
        '<b>규모</b>가 아니라 <b>반응이 쌓이는 속도</b>이고, 나라마다 리뷰 남기는 비율이 달라 그대로 비교하면 안 된다.<br>'
        '<b>유튜브</b> 최근 30일 조회수와 그 성격 — 브랜드 전용 영상 비중·공식채널(광고) 비중·참여율로 '
        '<b>자발 바이럴 / 광고 주도 / 스침 언급</b>을 가른다(바이럴은 30만 조회 이상일 때만).<br>'
        '<b>신제품 순위 진입</b> 뉴스로 출시를 알린 신제품(최근 90일)이 실제 아마존 판매 순위(리뷰 100+)에 '
        '오른 건수 — <b>발표만 하고 마는 것</b>과 구분하려는 지표. '
        '순위에 없다고 실패는 아니다(국내 전용 출시·상위권 밖 판매는 확인할 수 없음).'
        '</p>') if _has_sig else ""
    brand_sec = (f'<div class="bsec">🎯 브랜드별 국가 공략 <span class="sub">'
                 f'브랜드를 누르면 나라별 주력 제품·왜 잘나가나·전략이 펼쳐집니다{(" · " + basis) if basis else ""}</span></div>'
                 f'<div class="list">{rows_html}</div>{quiet_html}{_sig_basis}'
                 f'<p class="bhint">▸ 브랜드 행을 클릭해 상세를 펼쳐 보세요 · '
                 f'모니터링 {mon_n}개 중 이번 주 활동 {len(shown_brands)}개</p>')

    script = ("<script>function bf2tg(i){var e=document.getElementById('bf2e'+i),"
              "t=document.getElementById('bf2t'+i);if(e){e.classList.toggle('op');"
              "t.classList.toggle('op');}}</script>")

    return (_BRIEF_STYLE + '<div id="bf2">' + tongp_html + kpis
            + mkt_html + brand_sec + '</div>' + script)


def _render_brand_candidates(cands: list) -> str:
    """신흥 브랜드 발견 후보(대기) 상시 패널 — 슬랙 알림을 놓쳐도 대시보드에서 항상 보임."""
    if not cands:
        return ""
    items = []
    for c in cands[:8]:
        ko = c.get("ko") or ""
        lbl = _esc(c["name"]) + (f' <span class="cxc-ko">({_esc(ko)})</span>' if ko and ko != c["name"] else "")
        smp = f'<span class="cxc-smp">{_esc((c.get("sample") or "")[:64])}</span>' if c.get("sample") else ""
        items.append(f'<div class="cxc-item"><span class="cxc-name">{lbl}</span>'
                     f'<span class="cxc-cnt">언급 {c.get("count", 0)}</span>{smp}</div>')
    return (
        '<div class="cxc-panel">'
        f'<div class="cxc-head">🆕 신흥 브랜드 후보 <b>{len(cands)}</b>'
        '<span class="cxc-sub">레이더 밖에서 뜬 브랜드 · 슬랙 봇에게 <code>승인 &lt;브랜드&gt;</code>로 모니터링 등록</span></div>'
        f'<div class="cxc-list">{"".join(items)}</div>'
        '</div>'
    )


def _build_full_html(
    stats: dict,
    high_articles: list,
    matrix: dict,
    trend: dict,
    distribution: list,
    brand_act: list,
    brand_high: list,
    brand_insights: dict,
    chartjs_src: str,
    days: int,
    country_stats: dict = None,
    period_data: dict = None,
    respond_feed: list = None,
    brand_radar: list = None,
    category_battle: list = None,
    market_countries: dict = None,
    briefing_archive: list = None,
    momentum: list = None,
    market_text: str = "",
    digest: dict = None,
    demand_tri: list = None,
    export_growth: list = None,
    export_period: dict = None,
    export_total_series: list = None,
    export_stacked: dict = None,
    growth_story: dict = None,
    ingredient_trends: list = None,
    ingredient_intel: list = None,
    self_position: dict = None,
    negative_signals: list = None,
    channel_moves: list = None,
    trademark_sig: dict = None,
    field_landscape: dict = None,
    search_spikes: list = None,
    composite: list = None,
    score_trend: dict = None,
    brand_candidates: list = None,
    brand_products: dict = None,
    brand_signals: list = None,
    stories: list = None,
    rank_trends: list = None,
    oliveyoung_movers: list = None,
    oliveyoung_flagship: dict = None,
    oliveyoung_reviews: list = None,
    brief_feed_html: str = "",
    all_companies: dict = None,
    quarterly_series: dict = None,
    scoreboard: dict = None,
    upcoming: list = None,
    dart_yoy: dict = None,
) -> str:
    has_chartjs = bool(chartjs_src)
    generated = datetime.utcnow() + timedelta(hours=9)
    generated_str = generated.strftime("%Y-%m-%d %H:%M KST")

    # ── 데이터 기준일 표기(모든 섹션 '언제~언제') ── 생성 시점(KST)에서 절대 날짜 산출.
    #    상대 창(최근 N일)이라도 실제 날짜를 박아 신빙성을 준다.
    _g = generated.date()
    def _bden(n):   # n일 전 → YYYY-MM-DD
        return (_g - timedelta(days=n)).strftime("%Y-%m-%d")
    _bt = _g.strftime("%Y-%m-%d")                       # 오늘(수집 최신)
    def _basis(days_back, tail=""):                     # 공통 기준칩 라벨
        return f'📅 {_bden(days_back)} ~ {_bt} 기준{(" · " + tail) if tail else ""}'
    b_kpi     = _basis(days)                            # KPI·기사·지도·브랜드요약 = 기간토글
    b_radar   = f'📅 최근 4주({_bden(28)}~{_bt}) vs 직전 4주({_bden(56)}~{_bden(28)})'
    b_demand  = f'📅 최근 7일({_bden(7)}~{_bt}) 보도·검색 대조'
    b_spike   = f'📅 최근 7일({_bden(7)}~{_bt}) vs 직전 28일({_bden(35)}~{_bden(7)})'
    b_neg     = _basis(days)                            # 악재도 기간토글 창
    b_ingr    = _basis(30)                              # 성분 지형 최근 30일
    b_amazon  = _basis(15)                              # 아마존 스냅샷 최근 15일
    b_high    = _basis(days)                            # HIGH 신호 기간토글
    b_7d      = f"{_bden(7)}~{_bt}"                     # 최근 7일 절대 날짜(인라인용)

    kpi_html          = _render_kpi_cards(stats)
    brands_list       = matrix.get("brands", [])
    act_types_list    = sorted({d["activity_type"] for d in distribution})
    filter_bar_html   = _render_filter_bar(brands_list, act_types_list)
    high_html         = _render_high_table(high_articles)
    heatmap_html      = _render_heatmap(matrix)
    brand_high_html   = _render_brand_high_ratio(brand_high)
    brand_act_html    = _render_brand_activity_bar(brand_act)
    category_battle_html = _render_category_battle(category_battle or [])
    market_countries_html = _render_market_countries(market_countries or {})
    briefing_archive_html = _render_briefing_archive(briefing_archive or [])
    _dg = digest or {}
    radar_html        = _render_brand_radar(brand_radar or [])
    demand_html       = _render_demand_signal(demand_tri or [])
    export_growth_html = _render_export_growth(export_growth or [], export_period or {}, export_stacked or {})
    all_companies_html = _render_all_companies(all_companies or {}, dart_yoy or {},
                                               qseries=quarterly_series or {})
    from dashboard._scoreboard_render import render_scoreboard
    scoreboard_html = render_scoreboard(scoreboard or {}, _esc, upcoming or [])
    ingredient_trends_html = _render_ingredient_trends(ingredient_trends or [])
    ingredient_intel_html = _render_ingredient_intel(ingredient_intel or [])
    self_position_html = _render_self_position(self_position or {})
    negative_signals_html = _render_negative_signals(negative_signals or [])
    channel_moves_html = _render_channel_moves(channel_moves or [])
    rank_trends_html  = _render_rank_trends(rank_trends or [])
    oliveyoung_html   = _render_oliveyoung(oliveyoung_flagship or {}, oliveyoung_movers or [], oliveyoung_reviews or [])
    trademark_html    = _render_trademark(trademark_sig or {})
    field_landscape_html = _render_field_landscape(field_landscape or {})
    search_spikes_html = _render_search_spikes(search_spikes or [])
    # ── 커맨드센터(브리핑 탭) 신규 블록 ──
    metric_rail_html  = _render_metric_rail(stats, growth_story or {}, search_spikes or [], days)
    move_stream_html  = _render_move_stream(_dg.get("high") or high_articles, demand_tri or [])
    brand_signals_html = _render_brand_signals(brand_signals or [])
    _market7 = _dg.get("market") or market_text
    action_banner_html = _render_action_banner(_market7, {
        "high_articles": _dg.get("high") or high_articles,
        "momentum": momentum,
        "rank_trends": rank_trends,
        "oy_flagship": oliveyoung_flagship,
        "oy_movers": oliveyoung_movers,
        "search_spikes": search_spikes,
    }, feed=respond_feed or [])
    stories_html      = _render_opportunity_stories(stories or [])
    legend_html       = _render_legend()
    synth_html        = _render_synth(_dg.get("stats") or stats,
                                      _market7, growth_story or {}, composite or [])
    _mk = (growth_story or {}).get("markets") or []
    market_list_html = "".join(
        f'<div class="mk-row" onclick="switchTab(\'strategy\')">'
        f'<span class="flag">{COUNTRY_FLAGS.get(m["country_code"], "🌐")}</span>'
        f'<div><div class="nm">{_esc(_cc_lbl(m["country_code"], m["country_name"]))}</div>'
        f'<div class="why">{_esc((m["moves"][0]["brand"] + " · " + ACTIVITY_LABELS.get(m["moves"][0]["activity_type"], "")) if m.get("moves") else "활동 축적 중")}</div></div>'
        f'<span class="yoy">{"+" if m["yoy_pct"] >= 0 else ""}{m["yoy_pct"]:.0f}%</span></div>'
        for m in _mk[:7]
    ) or '<div class="mk-row"><div class="why" style="padding:10px">수출 데이터 축적 중 (관세청 수집 후)</div></div>'
    insights_script   = _build_insights_script(brand_insights)
    # 경쟁사 탭 — 근거형 리더보드 + 드릴인(브랜드 신호 병합 JSON)
    try:
        # 이 함수엔 세션이 안 넘어온다. 브랜드 58행짜리 단발 조회라 여기서
        # 열고 닫는다 — 안 그러면 조용히 실패해 전부 '스킨케어'로 떨어진다.
        from analytics.queries import brand_segments as _bsg
        _sg_sess = get_session()
        try:
            _segments = _bsg(_sg_sess)
        finally:
            _sg_sess.close()
    except Exception as _se:
        logger.warning("브랜드 사업구분 조회 실패 — 필터는 전체만 보입니다: %s", _se)
        _segments = {}
    competitor_json     = _build_competitor_dossier(
        composite, brand_radar, demand_tri, search_spikes,
        negative_signals, trademark_sig, brand_insights, score_trend, brand_products,
        segments=_segments)
    competitor_tab_html = _render_competitor_tab(
        competitor_json,
        f"{_bden(28)} ~ {_bt} (최근 4주) 기준 · 기사·네이버검색·구글검색·아마존·올리브영·매출·상표 "
        f"7가지 데이터 통합 · 순위 변동은 지난주 대비",
        f"{_bden(28)} ~ {_bt} (최근 4주)",
        "데이터는 매일 자동 수집·갱신 — 뉴스·리테일·올리브영 매일 · 상표 주기적 · 재무(NICE) 월 1회")
    brand_candidates_html = _render_brand_candidates(brand_candidates or [])
    market_script     = _build_market_script()
    trend_html        = _canvas_or_table_trend(trend, has_chartjs)
    activity_html     = _canvas_or_table_activity(distribution, has_chartjs)
    chart_scripts     = _build_chart_scripts(trend, distribution) if has_chartjs else ""
    stacked_script    = _build_stacked_bar_script(brand_act)

    chartjs_tag = f"<script>{chartjs_src}</script>" if has_chartjs else ""

    worldmap_css     = _WORLDMAP_CSS
    worldmap_section = _render_worldmap_section(high_articles)
    worldmap_script  = _build_worldmap_script(country_stats or {})

    # HIGH_DATA는 PERIOD_DATA[기본기간].articles와 **완전히 같은 배열**이었다
    # (실측 833건 · 364KB). 두 번 싣느라 페이지가 그만큼 무거웠다. 이제 JS에서
    # 기본 기간 것을 가리키게 하고 여기서는 만들지 않는다.

    # Period data for client-side switching (30/60/90일 presets)
    def _esc_s(s: str) -> str:
        return html_lib.escape(str(s or ""), quote=True)

    _pd = period_data or {}
    # 기본 기간만 기사를 싣는다. 30·60·90을 다 박으면 1.8MB인데 95%가 이 배열이고,
    # 대부분의 사람은 기간을 바꾸지 않는다. 나머지는 /api/articles로 받는다.
    period_data_for_js = {}
    for p, v in _pd.items():
        entry = _period_entry(v, _esc_s, growth_story, composite)
        if str(p) != str(days):
            entry["articles"] = None      # null = 아직 안 받음(빈 배열과 구분)
        period_data_for_js[str(p)] = entry
    period_data_json = json.dumps(period_data_for_js, ensure_ascii=False)

    return f"""<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600&family=Plus+Jakarta+Sans:wght@600;700&display=swap">
<link rel="stylesheet" href="https://cdn.jsdelivr.net/gh/orioncactus/pretendard@v1.3.9/dist/web/variable/pretendardvariable.min.css">
<script>
/* canvas 2D 컨텍스트는 CSS var()·color-mix()를 해석하지 못한다.
   그대로 넘기면 선·면이 아예 안 그려진다(차트·세계지도가 그래서 빈 화면이 됐다).
   탐침 엘리먼트에 한 번 먹여 브라우저가 계산한 rgb 값을 받아온다. */
window.cssv = (function () {{
  var p = null, cache = {{}};
  return function (expr) {{
    if (!expr || (expr.indexOf('var(') < 0 && expr.indexOf('color-mix(') < 0)) return expr;
    if (expr in cache) return cache[expr];
    if (!p) {{
      p = document.createElement('span');
      p.style.display = 'none';
      (document.body || document.documentElement).appendChild(p);
    }}
    /* 센티넬을 먼저 넣는다. 표현식이 거부되면 센티넬이 그대로 남아 실패를
       구분할 수 있다. 투명색(rgba(0,0,0,0))은 정상 결과이지 실패가 아니다 —
       예전엔 이걸 실패로 보고 원본 문자열을 canvas에 넘겼고, addColorStop이
       잘못된 색에 예외를 던져 지도 그리기가 통째로 중단됐다. */
    try {{
      p.style.color = 'rgb(1, 2, 3)';
      p.style.color = expr;
      var v = getComputedStyle(p).color;
      cache[expr] = (v === 'rgb(1, 2, 3)') ? 'transparent' : v;
    }} catch (err) {{
      /* 여기서 터지면 지도·차트 그리기가 통째로 멈춘다. 색 하나 틀리는 쪽이 낫다. */
      cache[expr] = 'transparent';
    }}
    return cache[expr];
  }};
}})();
</script>
<title>K-뷰티 경쟁사 인텔리전스 — 최근 {days}일</title>
{chartjs_tag}
<style>{_DASHBOARD_CSS}{worldmap_css}{_FIELD_LANDSCAPE_CSS}</style>
</head>
<body>
<div class="mast">
  <div class="mk"><span class="sq"></span><h1>CELLFUSION <span>INTEL</span></h1></div>
  <span class="live"><span class="bl"></span>LIVE</span>
  <span class="sp"></span>
  <span class="clk">최근 <span id="period-label">{days}</span>D · {_esc(generated_str)}</span>
</div>

<div class="tabbar">
  <div class="tabbar-tabs">
    <button class="tab-btn active" data-tab="overview" onclick="switchTab('overview')">브리핑</button>
    <button class="tab-btn" data-tab="brands" onclick="switchTab('brands')">경쟁사</button>
    <button class="tab-btn" data-tab="product" onclick="switchTab('product')">제품·상표</button>
    <button class="tab-btn" data-tab="strategy" onclick="switchTab('strategy')">시장</button>
    <button class="tab-btn" data-tab="finance" onclick="switchTab('finance')">재무</button>
    <button class="tab-btn" data-tab="feed" onclick="switchTab('feed')">기록</button>
    <button class="tab-btn" data-tab="search" onclick="switchTab('search')">검색</button>
    <button class="tab-btn" data-tab="data" onclick="switchTab('data')">데이터</button>
    <button class="tab-btn" data-tab="signals" onclick="switchTab('signals')">점검</button>
  </div>
  <button class="admin-unlock" id="admin-unlock" onclick="adminUnlock()">🔒 관리자</button>
  <div class="period-row" id="admin-bar" style="display:none">
    <span class="period-row-label">🔓 관리자<span class="period-basis-hint" title="상단 기간은 뉴스 수집 범위(KPI·기사·지도·브랜드동향)에 적용됩니다. 검색=주간, 수출=월간, 재무=연간처럼 데이터 성격상 자체 기준을 쓰는 모듈은 각 섹션에 기준을 표기합니다.">ⓘ 뉴스 기준</span></span>
    <div class="period-presets" id="pb-presets">
      <button class="period-btn{"" if days != 30 else " active"}" data-days="30" onclick="setPeriod(30)">30일</button>
      <button class="period-btn{"" if days != 60 else " active"}" data-days="60" onclick="setPeriod(60)">60일</button>
      <button class="period-btn{"" if days != 90 else " active"}" data-days="90" onclick="setPeriod(90)">90일</button>
    </div>
    <div class="period-vsep"></div>
    <div class="period-range">
      <input type="date" id="from-date" class="period-date-input" />
      <span class="period-date-sep">~</span>
      <input type="date" id="to-date" class="period-date-input" />
      <button class="period-apply-btn" onclick="applyDateRange()">조회</button>
    </div>
    <div class="period-vsep"></div>
    <button class="period-apply-btn" onclick="adminRefresh()" title="최신 DB로 대시보드 재생성">🔄 실시간 새로고침</button>
    <span id="period-msg" class="period-msg" style="display:none"></span>
  </div>
  <script>
  // 비밀번호는 더 이상 브라우저에 들고 있지 않는다. 로그인 한 번으로 서버가
  // HttpOnly 쿠키를 내리고, 이후 호출은 그 쿠키로 인증된다. 예전처럼 URL에
  // ?key=를 붙이면 주소창·브라우저 기록·서버 로그에 평문으로 남는다.
  window.ADMIN_OK = false;
  function adminLogin(onOk){{
    if (window.ADMIN_OK) {{ onOk && onOk(); return; }}
    var k = prompt('관리자 비밀번호를 입력하세요');
    if (k === null) return;
    fetch('/api/admin-check', {{
        method: 'POST', credentials: 'same-origin',
        headers: {{'Content-Type': 'application/json'}},
        body: JSON.stringify({{key: k}})
      }})
      .then(function(r){{ return r.json().catch(function(){{ return {{}}; }}); }})
      .then(function(d){{
        if (d && d.ok) {{ window.ADMIN_OK = true; onOk && onOk(); }}
        else alert('비밀번호가 틀렸습니다.');
      }})
      .catch(function(){{ alert('확인 실패 — 잠시 후 다시 시도하세요.'); }});
  }}
  function adminUnlock(){{
    adminLogin(function(){{
      var bar=document.getElementById('admin-bar'); if(bar) bar.style.display='';
      var btn=document.getElementById('admin-unlock'); if(btn) btn.style.display='none';
    }});
  }}
  function adminRefresh(){{
    var msg=document.getElementById('period-msg');
    if(msg){{ msg.style.display=''; msg.textContent='재생성 요청 중…'; }}
    fetch('/api/refresh', {{method:'POST', credentials:'same-origin'}})
      .then(function(r){{return r.json();}})
      .then(function(d){{ if(msg){{ msg.style.display=''; msg.textContent=(d.message||d.error||'요청됨')+' (30~60초 후 새로고침)'; }} }})
      .catch(function(e){{ if(msg){{ msg.style.display=''; msg.textContent='실패: '+e; }} }});
  }}
  </script>
</div>

<div class="page-body">

  <!-- 탭 안 목차(섹션 3개 이상인 탭에만 뜬다). 가로 띠라 본문 폭을 전혀 뺏지 않는다.
       오른쪽 고정 패널로 뒀더니 1700px 미만에서 본문과 겹쳐 아예 숨겨야 했다. -->
  <nav class="toc" id="toc" aria-label="이 탭의 섹션"></nav>

  <!-- ===== 탭: 브리핑 (심플 종합 — 지금 대응→오늘→이번주→스토리) ===== -->
  <div class="tab-panel active" id="tab-overview">
    <!-- (제거) 이번 주 주목 관점 — 주간 총평이 대체. action_banner는 숨김 보존 -->
    <div style="display:none">{action_banner_html}</div>

    <!-- 1) 오늘 핵심 지표 — 짧고 익숙한 것으로 먼저 방향을 잡는다 -->
    {metric_rail_html}

    <!-- (이동) 우리 위치 → 경쟁사 탭으로 이동 -->

    <!-- 3) 주간 브리핑 — 종합 총평 → 급성장 시장 → 브랜드별 국가 공략(접힘/펼침) -->
    <div class="eyebrow"><span class="lab">주간 브리핑</span><span class="rule"></span><span class="rt">📅 {b_7d} · 매일 갱신</span></div>
    {brief_feed_html}

    <!-- (숨김) 이전 섹션 대체: 동향→시장탭, 브랜드신호→경쟁사탭, 스토리→접힘 근거 -->
    <!-- 마지막) 지난 판단, 맞았나 — 회고라 브리핑을 다 읽은 뒤에 본다.
         아래 띠가 '언제 판가름나는지'를 같이 보여준다. -->
    {scoreboard_html}

    <div style="display:none">{synth_html}{market_list_html}{move_stream_html}{brand_signals_html}{stories_html}{legend_html}</div>
  </div>

  <!-- ===== 탭: 경쟁사 ===== -->
  <div class="tab-panel" id="tab-brands">
    {brand_candidates_html}

    <!-- 우리(셀퓨전씨) 위치 (브리핑에서 이동) — 경쟁사 대비 기준선 -->
    <div class="eyebrow"><span class="lab">🪞 우리(셀퓨전씨) 위치</span><span class="rule"></span><span class="rt">경쟁사 대비 기준선</span></div>
    {self_position_html}

    {competitor_tab_html}

    <!-- 근거 자료: cross-brand 원자료 상세표(기본 접힘) -->
    <details class="evidence-fold">
      <summary>📂 근거 자료 — 원자료 상세표 (수요검증·검색급등·악재·성분·상표·활동유형). 필요할 때 펼치기</summary>

      <div class="section">
        <div class="section-title">📡 수요 검증 <span class="section-sub">보도량(공급) vs 네이버 검색량(수요) 대조</span><span class="section-basis">{b_demand}</span></div>
        {demand_html}
      </div>
      <div class="section">
        <div class="section-title">🔺 글로벌 검색 급등 <span class="section-sub">구글 트렌드 글로벌·미국·일본 급증</span><span class="section-basis">{b_spike}</span></div>
        {search_spikes_html}
      </div>
      <div class="section">
        <div class="section-title">⚠️ 경쟁사 악재 <span class="section-sub">리콜·품질이슈·논란·규제 — 우리 반사 기회</span><span class="section-basis">{b_neg}</span></div>
        {negative_signals_html}
      </div>
      <div class="section">
        <div class="section-title">🧪 경쟁사 성분 지형 <span class="section-sub">경쟁 신제품에 뜨는 성분·주도 브랜드</span><span class="section-basis">{b_ingr}</span></div>
        {ingredient_trends_html}
      </div>
      <div class="section">
        <div class="section-title">브랜드별 HIGH 비중</div>
        {brand_high_html}
      </div>
      <div class="section">
        <div class="section-title">브랜드별 활동 유형 구성 <span class="section-sub">전략 포지셔닝 비교</span></div>
        {brand_act_html}
        <div class="legend-row" id="stacked-legend"></div>
      </div>
      <div id="insight-grid" style="display:none"></div>
    </details>
  </div>

  <!-- ===== 탭: 제품·상표 ===== -->
  <!-- 경쟁사 탭 하나가 "누가"와 "무엇"을 같이 담고 있어서 한참 스크롤해야 했다.
       (실측: 펼쳐진 마크업 65KB — 다음으로 긴 탭의 3배. 제품 줄 85 · 상표 판독 48)
       브랜드 축(신규후보·우리위치·리더보드·근거접힘)은 경쟁사에 두고,
       제품 축 세 덩어리를 이리로 옮긴다. 마크업만 이동했다 — 이 세 렌더 함수는
       스크립트·스타일 블록을 안 뿜고 CSS도 #tab-brands에 안 묶여 있다. -->
  <div class="tab-panel" id="tab-product">
    <!-- 분야 판세 — 어디가 붐비고 누가 아직 안 팔고 있나 -->
    <div class="section" id="cx-field-landscape">
      <div class="section-title">📊 분야 판세 <span class="section-sub">경쟁사가 어느 분야에 몰려 있고 어디까지 와 있나</span><span class="section-basis">📅 식약처 신고 기준</span></div>
      {field_landscape_html}
    </div>

    <!-- 상표 제품 추측 + 전성분 (근거 접힘에서 승격 — 잘 보이게) -->
    <div class="section" id="cx-ev-tm">
      <div class="section-title">🪧 해외 상표 출원 · 제품 추측 <span class="section-sub">미국·일본 출원 조합으로 어떤 제품·전략인지 판독(추측)</span><span class="section-basis">📅 최근 18개월({_bden(547)}~{_bt}) 출원분</span></div>
      {trademark_html}
    </div>
    <div class="section">
      <div class="section-title">🧴 제품 전성분 인텔 <span class="section-sub">전성분→핵심성분·효능→셀퓨전씨 대응각</span></div>
      {ingredient_intel_html}
    </div>

  </div>

  <!-- ===== 탭: 우리 관점 ===== -->
  <div class="tab-panel" id="tab-strategy">
    <!-- 글로벌 신호 지도 (브리핑에서 이동 — 공간 여유 있는 시장 탭 상단) -->
    {worldmap_section}

    <!-- 시장별 현황 — 옛 '뜨는 시장'(수출 YoY) + '해외 진출 플레이북'(진입 채널)을 통합.
         둘이 같은 기사를 다른 형식으로 두 번 보여주고 있어 국가 카드 하나로 합쳤다. -->
    {market_countries_html}

    <!-- 판매 경로 — 브랜드가 아니라 채널이 주인공인 기사.
         brand_focus incidental/unrelated라 모든 브랜드 집계에서 빠져 저장만 되던 기사들의 자리. -->
    <div class="section">
      <div class="section-title">
        🛒 새로 열리는 판매 경로 <span class="section-sub">최근 90일 — 특정 브랜드가 아니라 파는 곳 자체가 바뀌는 소식</span>
      </div>
      {channel_moves_html}
    </div>

    <!-- 화장품 수출 규모·성장 전체 랭킹 (스킨케어 330499) -->
    <div class="section">
      <div class="section-title">
        🌍 한국 화장품, 어느 나라에 많이 파나 <span class="section-sub">관세청 실측 수출액 — 수출 추이와 많이 팔린 나라(우리 진출 우선순위 참고)</span>
      </div>
      {export_growth_html}
    </div>

    <!-- 우리 카테고리 vs 경쟁 활동 — 시장(어디) 다음에 제품군(무엇) 순서로 읽히게 아래로 -->
    {category_battle_html}

    <!-- 아마존 리테일 순위 추세 — 길어서 접어둠(차트라 요약 줄이 따로 필요 없다) -->
    <div class="section">
      <details class="collapse-sec">
        <summary class="collapse-summary">
          <span class="collapse-title">🛒 아마존 리테일 순위 추세</span>
          <span class="section-sub">아마존 베스트셀러 실순위(공식 BSR) 일별 스냅샷 — 첫날 대비 순위 변동으로 누가 뜨고 지는지 · 최근 15일 · 클릭해 펼치기</span>
        </summary>
        <div class="collapse-body">{rank_trends_html}</div>
      </details>
    </div>

    <!-- 브랜드 × 국가 분포 (근거자료 — 기본 접기) -->
    <div class="section">
      <details class="collapse-sec">
        <summary class="collapse-summary">
          <span class="collapse-title">브랜드 × 국가 분포</span>
          <span class="section-sub">어느 시장에 경쟁이 집중되나 · 근거자료라 접어둠 — 클릭해 펼치기(셀 클릭 시 기사 목록). 국내(KR)는 건수가 압도적이라 열에서 제외</span>
        </summary>
        <div class="collapse-body">{heatmap_html}</div>
      </details>
    </div>

    <!-- 국내 올리브영 — 해외 흐름을 끊지 않도록 맨 뒤로 보내고 접어둠 -->
    <div class="section">
      <details class="collapse-sec">
        <summary class="collapse-summary">
          <span class="collapse-title">🇰🇷 국내 올리브영</span>
          <span class="section-sub">해외 시장 흐름과 구분해 맨 뒤에 접어둠 — 선케어 국내 랭킹 + 급변동 + 경쟁사 리뷰 감성 · 궁금할 때 클릭해 펼치기</span>
        </summary>
        <div class="collapse-body">{oliveyoung_html}</div>
      </details>
    </div>
  </div>

  <!-- ===== 탭: 재무 (NICE BizLine · 연 단위 · 비상장 포함) ===== -->
  <div class="tab-panel" id="tab-finance">
    {all_companies_html}
  </div>

  <!-- ===== 탭: 데이터 (기획팀 전체 조회·내려받기) ===== -->
  <!-- ===== 탭: 점검 (신호등) =====
       30개 잡과 데이터 축의 지금 상태. **서버에서 매번 조회한다** — 대시보드
       HTML은 하루 몇 번만 다시 구워지므로, 여기 상태를 구워 넣으면 '멈춘 걸
       보려고 연 화면이 멈춘 값'을 보여주게 된다. 관리자만 데이터를 받는다. -->
  <div class="tab-panel" id="tab-signals">
    <div class="section">
      <h2 class="sec-title" id="sec-signals">수집 신호등</h2>
      <p class="sec-sub">
        🟢 제때 돌았고 양도 평소치 · 🟡 돌긴 했는데 양이 평소의 60% 미만 ·
        🔴 기한 내 안 돌았거나 실패 · ⬜ 판정 대상 아님<br>
        <b>수집</b> 잡이 멈추면 그날 데이터는 영영 안 돌아옵니다(지나간 랭킹은 소급 수집 불가).
        <b>가공</b> 잡은 멈춰도 다시 돌리면 복구됩니다 — 그래서 같은 '안 돎'이라도 급을 나눕니다.
      </p>
      <div id="sig-summary" class="sig-summary"></div>
      <div id="sig-body"><p class="muted">불러오는 중…</p></div>
      <p class="muted" id="sig-foot"></p>
    </div>
  </div>

  <div class="tab-panel" id="tab-data">
    {_DX_STYLE}
    <div class="section" id="dx">
      <div class="section-title">📦 데이터 탐색 <span class="section-sub">
        지금까지 모은 데이터를 종류·기간·브랜드·국가로 걸러 보고 엑셀로 받아간다</span></div>

      <div class="dx-cards" id="dx-cards"></div>

      <div class="dx-bar">
        <span id="dx-datewrap">
          <label>기간<input type="date" id="dx-from"> ~ <input type="date" id="dx-to"></label>
          <span class="dx-quick">
            <button onclick="dxSpan(7)">최근 7일</button>
            <button onclick="dxSpan(30)">30일</button>
            <button onclick="dxSpan(90)">90일</button>
            <button onclick="dxSpan(0)">전체</button>
          </span>
        </span>
        <select class="dx-f" id="dx-brand"><option value="">브랜드 전체</option></select>
        <select class="dx-f" id="dx-country"><option value="">국가 전체</option></select>
        <button class="dx-go" onclick="dxLoad(0)">조회</button>
        <label class="dx-bodychk" id="dx-bodychk" hidden>
          <input type="checkbox" id="dx-withbody"> 본문 포함</label>
        <button class="dx-csv" onclick="dxCsv()">🔒 CSV 내려받기<span id="dx-csvspan"></span></button>
      </div>

      <div class="dx-meta" id="dx-meta">위에서 데이터 종류를 고르세요.</div>
      <div class="dx-wrap"><table id="dx-tbl"><thead id="dx-head"></thead><tbody id="dx-body"></tbody></table></div>
      <div class="dx-page" id="dx-page"></div>
      <p class="dx-note">한 번에 200행씩 보여준다. <b>🔒 CSV 내려받기</b>는 위에 걸어둔
        <b>기간·브랜드·국가</b>가 그대로 적용된 채 최대 5만 행을 받는다(엑셀에서 바로 열린다).
        받을 기간은 버튼에 표시되고 파일명에도 남는다. 대량 추출이라 <b>관리자 비밀번호</b>가
        필요하고, 상한에 걸려 일부만 담기면 파일명에 <code>partial</code>로 표시된다.
        뉴스는 <b>본문 포함</b>을 켜면 기사 전문이 열로 붙는다 — 한 건이 평균 3,300자라
        파일이 무거워지므로 이때는 8천 행까지만 담는다.<br>
        모든 건수는 <b>분석에 쓰는 기준</b>으로 걸러진 수다 — 뉴스는 중복·자사 기사를 빼고,
        아마존 순위는 모니터링 대상만, 해외 상표는 타사 출원분만 센다.
        <b>재무는 우리가 등록한 브랜드의 회사만</b> 담는다(NICE 전체 7,209개사가 아니다).<br>
        기간을 비우면 전체 구간이다. 해외 상표 321건 중 <b>36건은 출원일이 공란</b>이라 기간을 걸면 빠진다.</p>
    </div>
    {_DX_SCRIPT}
  </div>

  <!-- ===== 탭: 검색 (MCP+챗봇 자연어 질의) ===== -->
  <div class="tab-panel" id="tab-search">
    <div class="section">
      <div class="section-title">기간·브랜드·국가 검색
        <span class="section-sub">자연어로 물어보면 데이터(뉴스·수출·재무·상표·검색·리테일)를 조회해 답합니다</span>
      </div>
      <div class="search-examples">
        <button class="se-chip" onclick="askExample(this)">아누아가 최근 미국에서 뭐 했어?</button>
        <button class="se-chip" onclick="askExample(this)">최근 30일 브라질에서 활발한 브랜드는?</button>
        <button class="se-chip" onclick="askExample(this)">토리든 재무 실적 알려줘</button>
        <button class="se-chip" onclick="askExample(this)">조선미녀가 유럽에서 한 활동은?</button>
      </div>
      <div class="search-box">
        <input id="search-q" class="search-input" placeholder="예: 스킨1004가 일본에서 최근 뭐 하고 있어?" onkeydown="if(event.key==='Enter')runSearch()"/>
        <button class="search-send" onclick="runSearch()">검색</button>
      </div>
      <div id="search-chat" class="search-chat"></div>
    </div>
  </div>
  <script>
  function askExample(el){{ document.getElementById('search-q').value=el.textContent; runSearch(); }}
  // 조회는 LLM+DB라 수십 초 걸릴 수 있다. 무한 로딩이면 사용자는 '고장인지 느린 건지'
  // 알 수 없으므로 경과 시간 표시 + 상한(ASK_TIMEOUT) + 실패 시 재시도 버튼을 제공한다.
  var ASK_TIMEOUT=60000;
  function _ans(id){{ return document.getElementById(id); }}
  function _esc2(t){{ return (t||'').replace(/&/g,'&amp;').replace(/</g,'&lt;'); }}
  function _retryBtn(q){{
    return '<button class="sc-retry" onclick="runSearch('+JSON.stringify(q).replace(/"/g,'&quot;')+')">다시 시도</button>';
  }}
  async function runSearch(preset){{
    var inp=document.getElementById('search-q');
    var q=(preset!==undefined&&preset!==null)?String(preset):((inp.value||'').trim());
    if(!q) return;
    var chat=document.getElementById('search-chat');
    var id='m'+Date.now()+Math.floor(Math.random()*999);
    chat.insertAdjacentHTML('afterbegin','<div class="sc-pair"><div class="sc-q">'+_esc2(q)+
      '</div><div class="sc-a" id="'+id+'"><span class="sc-load">답변 생성 중… <b id="'+id+'t">0초</b></span></div></div>');
    if(preset===undefined||preset===null) inp.value='';
    // 경과 시간 카운터 — '멈춘 건지' 불안하지 않게
    var t0=Date.now();
    var tick=setInterval(function(){{
      var el=document.getElementById(id+'t');
      if(!el){{ clearInterval(tick); return; }}
      var s=Math.floor((Date.now()-t0)/1000);
      el.textContent=s+'초'+(s>=20?' · 데이터가 많은 질문은 오래 걸려요':'');
    }},1000);
    var ctrl=new AbortController();
    var killer=setTimeout(function(){{ ctrl.abort(); }}, ASK_TIMEOUT);
    try{{
      var r=await fetch('/api/ask',{{method:'POST',headers:{{'Content-Type':'application/json'}},
        body:JSON.stringify({{question:q}}), signal:ctrl.signal}});
      var d=await r.json().catch(function(){{ return {{}}; }});
      clearInterval(tick); clearTimeout(killer);
      if(!r.ok){{
        var msg=d.answer||('서버 오류('+r.status+')');
        _ans(id).innerHTML='<span class="sc-err">'+_esc2(msg)+'</span> '+_retryBtn(q);
        return;
      }}
      var ans=_esc2(d.answer||'답을 찾지 못했어요.').replace(/\\n/g,'<br>');
      // 출처 URL을 클릭 가능한 링크로(근거 표기)
      ans=ans.replace(/(https?:\\/\\/[^\\s<]+)/g,'<a href="$1" target="_blank" rel="noopener" style="color:var(--teal);font-weight:600">원문↗</a>');
      _ans(id).innerHTML=ans;
    }}catch(e){{
      clearInterval(tick); clearTimeout(killer);
      var aborted=(e&&e.name==='AbortError');
      _ans(id).innerHTML='<span class="sc-err">'+(aborted
        ? '응답이 '+(ASK_TIMEOUT/1000)+'초를 넘겨 중단했어요. 서버가 깨어나는 중일 수 있으니 다시 시도해 보세요.'
        : '연결 오류: '+_esc2(String(e)))+'</span> '+_retryBtn(q);
    }}
  }}
  </script>

  <script>
  window.rebuildMoveStream = function(){{
    var wrap=document.getElementById('move-stream-wrap');
    if(!wrap || !window.HIGH_DATA) return;
    var arr=HIGH_DATA.slice().sort(function(a,b){{return (b.score||0)-(a.score||0);}});
    var seen={{}}, rows=[], n=0;
    for(var i=0;i<arr.length && n<7;i++){{
      var a=arr[i];
      if(a.imp!=='high' && a.imp!=='medium') continue;
      var k=(a.brand||'')+'|'+(a.country||'')+'|'+(a.act||'');
      if(seen[k]) continue; seen[k]=1;
      var dot=(a.imp==='high')?'dot-h':'dot-m';
      var t=String(a.title||'').slice(0,76).replace(/&/g,'&amp;').replace(/</g,'&lt;');
      var ac=String(a.act||'').replace(/</g,'&lt;');
      var bb=String(a.brand||'').replace(/"/g,'');
      rows.push('<div class="ev" data-b="'+bb+'" data-c="'+(a.country||'')+'"><div class="m"><span class="'+dot+'">●</span>'+(a.country||'')+' · '+ac+'</div><div class="t">'+t+'</div></div>');
      n++;
    }}
    wrap.innerHTML='<div class="stream">'+(rows.join('')||'<div class="ev"><div class="t" style="color:var(--lo)">이 기간 핵심 무브 없음</div></div>')+'</div>';
    wrap.onclick=function(e){{ var el=e.target.closest('.ev'); if(el && el.dataset.b) openHeatmapDrilldown(el.dataset.b, el.dataset.c||'all','all'); }};
  }};
  </script>

  <!-- ===== 탭: 기록 ===== -->
  <div class="tab-panel" id="tab-feed">
    <div class="section">
      <div class="section-title">
        HIGH/MED 기사 목록
        <span class="section-sub" id="high-count-label">{len(high_articles)}건</span><span class="section-basis">{b_high}</span>
        <button class="collapse-btn" id="articles-toggle" onclick="toggleArticlesSection()">▲ 접기</button>
      </div>
      <div id="articles-content">
        {filter_bar_html}
        {high_html}
      </div>
    </div>

    {briefing_archive_html}

    <div class="chart-section">
      <div class="section-title">주별 수집 트렌드<span class="section-sub">전체 브랜드 주간 수집량 추이</span></div>
      {trend_html}
    </div>
  </div>

</div>

<!-- Drilldown panel -->
<div class="dd-overlay" id="dd-overlay" onclick="closeDrilldown()"></div>
<div class="dd-panel" id="dd-panel">
  <div class="dd-header">
    <div><h3 id="dd-title">—</h3><p id="dd-subtitle">HIGH importance 기사</p></div>
    <button class="dd-close" onclick="closeDrilldown()">✕</button>
  </div>
  <div class="dd-summary" id="dd-summary" style="display:none;"></div>
  <div class="dd-body" id="dd-body"></div>
</div>

<script>
// ── Period data (client-side switching) ──
var PERIOD_DATA = {period_data_json};
var _currentPeriod = {days};

// HIGH articles for current period (drilldown) — 기본 기간 배열을 가리킨다.
// 따로 싣던 시절엔 같은 833건이 두 번 들어가 364KB를 더 먹었다.
var HIGH_DATA = (PERIOD_DATA[String(_currentPeriod)] || {{}}).articles || [];

function escH(s) {{
  return String(s||'').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');
}}

var _FLAGS2 = {{US:'🇺🇸',JP:'🇯🇵',KR:'🇰🇷',CN:'🇨🇳',GB:'🇬🇧',PL:'🇵🇱',
               SG:'🇸🇬',TH:'🇹🇭',CA:'🇨🇦',AU:'🇦🇺',DE:'🇩🇪',FR:'🇫🇷',
               ID:'🇮🇩',MY:'🇲🇾',VN:'🇻🇳',PH:'🇵🇭',IT:'🇮🇹'}};

function renderArticlesTable(arts) {{
  var tbody = document.getElementById('articles-tbody');
  if (!tbody) return;
  if (!arts || !arts.length) {{
    tbody.innerHTML = '<tr><td colspan="7" style="padding:20px;color:var(--text-secondary);font-style:italic">HIGH/MEDIUM 기사 없음</td></tr>';
    var lbl = document.getElementById('high-count-label');
    if (lbl) lbl.textContent = '0건 — 행 클릭 시 상세 펼침';
    return;
  }}
  var rows = '';
  arts.forEach(function(a, i) {{
    var flag = _FLAGS2[a.country] || '🌐';
    var impB = a.imp === 'high'
      ? '<span class="imp-badge imp-high">HIGH</span>'
      : '<span class="imp-badge imp-med">MED</span>';
    var urlCell = a.url ? '<a href="' + escH(a.url) + '" target="_blank" onclick="event.stopPropagation()">원문↗</a>' : '';
    var t = String(a.title||''); if(t.length > 160) t = t.substring(0,160)+'…';
    rows += '<tr class="main-row" data-brand="' + escH(a.brand) + '" data-act="' + escH(a.act) + '" data-grp="' + escH(a.grp||'기타') + '" onclick="toggleRow(' + i + ')">'
      + '<td class="date-cell">' + escH(a.date) + '</td>'
      + '<td>' + impB + ' <span class="brand-tag">' + escH(a.brand) + '</span></td>'
      + '<td class="flag-cell">' + flag + ' ' + escH(a.country) + '</td>'
      + '<td><span class="act-tag">' + escH(a.act) + '</span></td>'
      + '<td class="title-cell">' + escH(t) + '</td>'
      + '<td class="conf-cell">' + escH(a.conf||'') + '</td>'
      + '<td>' + urlCell + '</td>'
      + '</tr>'
      + '<tr id="dr-' + i + '" class="detail-row hidden"><td colspan="7">'
      + '<div class="detail-box">'
      + '<p><strong>요약(한):</strong> ' + escH(a.details||'') + '</p>'
      + (a.source ? '<p class="src-info">출처: ' + escH(a.source) + '</p>' : '')
      + '</div></td></tr>';
  }});
  tbody.innerHTML = rows;
  applyFilter();
}}

function _setDelta(elId, cur, prev) {{
  var el = document.getElementById(elId);
  if (!el) return;
  cur = cur || 0; prev = prev || 0;
  if (!prev) {{ el.innerHTML = '<div class="d neu"><span class="cap">직전 동기 데이터 없음</span></div>'; return; }}
  var pct = (cur - prev) / prev * 100;
  var cls = 'neu', arw = '–';
  if (pct >= 0.5) {{ cls = 'pos'; arw = '▲'; }}
  else if (pct <= -0.5) {{ cls = 'neg'; arw = '▼'; }}
  el.innerHTML = '<div class="d ' + cls + '">' + arw + ' ' + Math.abs(pct).toFixed(0) +
                 '%<span class="cap">vs 직전 동기</span></div>';
}}
function _sparkSvg(series) {{
  series = series || [];
  if (series.length < 2) return '';
  var w = 96, h = 20, n = series.length;
  var lo = Math.min.apply(null, series), hi = Math.max.apply(null, series);
  var rng = (hi - lo) || 1;
  function pt(i, v) {{
    var x = i / (n - 1) * w;
    var y = h - ((v - lo) / rng) * (h - 2) - 1;
    return x.toFixed(1) + ',' + y.toFixed(1);
  }}
  var pts = []; for (var i = 0; i < n; i++) pts.push(pt(i, series[i]));
  var line = 'M' + pts.join(' L');
  var area = 'M0,' + h + ' L' + pts.join(' L') + ' L' + w + ',' + h + ' Z';
  var last = pt(n - 1, series[n - 1]).split(',');
  return '<svg class="spark" viewBox="0 0 ' + w + ' ' + h + '" preserveAspectRatio="none" aria-hidden="true">' +
         '<path class="fill" d="' + area + '"/><path d="' + line + '"/>' +
         '<circle class="end" cx="' + last[0] + '" cy="' + last[1] + '" r="1.7"/></svg>';
}}
// 기사 배열은 기본 기간만 실려 있다(페이지 3.8MB의 95%였다). 다른 기간을 처음
// 누르면 여기서 받아온 뒤 캐시한다.
function _ensureArticles(days, done) {{
  var key = String(days), d = PERIOD_DATA[key];
  if (!d) {{ done(false); return; }}
  if (d.articles) {{ done(true); return; }}          // null이면 아직 안 받음
  var msgEl = document.getElementById('period-msg');
  if (msgEl) {{ msgEl.style.display=''; msgEl.textContent = days + '일 기사를 불러오는 중…'; }}
  fetch('/api/articles?days=' + encodeURIComponent(days))
    .then(function(r) {{ return r.json(); }})
    .then(function(j) {{
      if (j && j.articles) {{ d.articles = j.articles; done(true); }}
      else {{ done(false); }}
    }})
    .catch(function() {{ done(false); }});
}}

function setPeriod(days) {{
  var key = String(days);
  var d = PERIOD_DATA[key];
  var msgEl = document.getElementById('period-msg');
  if (d && !d.articles) {{                  // 기사만 아직 없는 경우 — 받아서 다시 부른다
    _ensureArticles(days, function(ok) {{
      if (ok) setPeriod(days);
      else if (msgEl) {{ msgEl.style.display='';
        msgEl.textContent = days + '일 기사를 불러오지 못했습니다. 잠시 후 다시 시도하세요.'; }}
    }});
    return;
  }}
  if (!d) {{
    if (msgEl) {{
      msgEl.style.display = '';
      msgEl.textContent = days + '일 데이터가 없습니다. 재생성: python cli.py report --days ' + days;
    }}
    return;
  }}
  if (msgEl) msgEl.style.display = 'none';
  _currentPeriod = days;

  // Button active state
  document.querySelectorAll('.period-btn').forEach(function(b) {{
    b.classList.toggle('active', +b.dataset.days === days);
  }});

  // Update date pickers
  _initDatePicker(days);

  // Header label
  var lbl = document.getElementById('period-label');
  if (lbl) lbl.textContent = days;

  // KPI cards
  var k = d.kpi;
  var totEl = document.getElementById('kpi-total');   if (totEl) totEl.textContent = (k.total||0).toLocaleString();
  var hiEl  = document.getElementById('kpi-high');    if (hiEl)  hiEl.textContent  = (k.high||0).toLocaleString();
  var brEl  = document.getElementById('kpi-brands');  if (brEl)  brEl.textContent  = (k.brands||0).toLocaleString();
  var coEl  = document.getElementById('kpi-countries'); if (coEl) coEl.textContent = (k.countries||0).toLocaleString();
  _setDelta('kpi-d-total', k.total, k.prev_total);
  _setDelta('kpi-d-high', k.high, k.prev_high);
  _setDelta('kpi-d-brands', k.brands, k.prev_brands);
  _setDelta('kpi-d-countries', k.countries, k.prev_countries);
  var spEl = document.getElementById('kpi-spark'); if (spEl) spEl.innerHTML = _sparkSvg(k.spark);

  // Articles table + drilldown data
  HIGH_DATA = d.articles;
  renderArticlesTable(d.articles);
  if (window.rebuildMoveStream) window.rebuildMoveStream();

  // Reset filters + collapse
  _fBrand = 'all'; _fAct = 'all';
  document.querySelectorAll('#brand-filters .filter-pill').forEach(function(p) {{
    p.classList.toggle('active', p.dataset.brand === 'all');
  }});
  document.querySelectorAll('#act-filters .filter-pill').forEach(function(p) {{
    p.classList.remove('active', 'act-active');
    if (p.dataset.grp === 'all') p.classList.add('active');
  }});

  // World map
  if (window._wmSetStats) window._wmSetStats(d.country_stats);

  // Insight cards + 시장 종합 + synth(주간 종합) 프리셋 스왑
  if (d.insights && window._renderInsights) window._renderInsights(d.insights);
  if (window._renderMarket) window._renderMarket(d.market || '');
  if (d.synth_html) {{ var sw=document.getElementById('synth-wrap'); if(sw) sw.innerHTML=d.synth_html; }}
}}

// ── Date picker helpers ──
function _isoDate(d) {{
  return d.getFullYear() + '-' +
    String(d.getMonth()+1).padStart(2,'0') + '-' +
    String(d.getDate()).padStart(2,'0');
}}
function _initDatePicker(days) {{
  var today = new Date(); today.setHours(0,0,0,0);
  var from  = new Date(today.getTime() - days * 86400000);
  var fEl   = document.getElementById('from-date');
  var tEl   = document.getElementById('to-date');
  if (fEl) fEl.value = _isoDate(from);
  if (tEl) tEl.value = _isoDate(today);
}}
// 검색 탭은 90일 전체를 기준으로 쓴다. 이제 90일 기사는 기본으로 안 실리므로
// 없으면 현재 기간 것으로 시작하고, 검색 탭을 처음 열 때 90일을 받아 교체한다.
var BASE_ARTICLES = (PERIOD_DATA['90'] && PERIOD_DATA['90'].articles) ? PERIOD_DATA['90'].articles : HIGH_DATA;
var _BASE_FULL = !!(PERIOD_DATA['90'] && PERIOD_DATA['90'].articles);
window.ensureSearchBase = ensureSearchBase;
function ensureSearchBase(cb) {{
  if (_BASE_FULL) {{ if (cb) cb(); return; }}
  _ensureArticles(90, function(ok) {{
    if (ok) {{ BASE_ARTICLES = PERIOD_DATA['90'].articles; _BASE_FULL = true; }}
    var m = document.getElementById('period-msg'); if (m) m.style.display = 'none';
    if (cb) cb();
  }});
}}

function applyDateRange() {{
  var fEl   = document.getElementById('from-date');
  var tEl   = document.getElementById('to-date');
  var msgEl = document.getElementById('period-msg');
  if (!fEl || !fEl.value || !tEl || !tEl.value) return;
  var fromStr = fEl.value, toStr = tEl.value;
  if (fromStr > toStr) {{
    if (msgEl) {{ msgEl.style.display=''; msgEl.textContent='시작일이 종료일보다 늦습니다.'; }}
    return;
  }}
  if (msgEl) {{ msgEl.style.display = ''; msgEl.textContent = '구간 조회 중…'; }}
  document.querySelectorAll('.period-btn').forEach(function(b) {{ b.classList.remove('active'); }});
  var lbl = document.getElementById('period-label'); if (lbl) lbl.textContent = fromStr + ' ~ ' + toStr;

  // 서버 조회 — 임의 구간(과거 포함, 90일 제한 없음). DB에서 KPI·기사·synth 계산.
  fetch('/api/period?from=' + encodeURIComponent(fromStr) + '&to=' + encodeURIComponent(toStr),
        {{credentials: 'same-origin'}})
    .then(function(r) {{ return r.json(); }})
    .then(function(d) {{
      if (d.error) {{ if (msgEl) {{ msgEl.style.display=''; msgEl.textContent=d.error; }} return; }}
      if (msgEl) msgEl.style.display = 'none';
      var arts = d.articles || [];
      HIGH_DATA = arts; renderArticlesTable(arts);
      if (window.rebuildMoveStream) window.rebuildMoveStream();
      var s = d.stats || {{}};
      var set = function(id, v) {{ var e=document.getElementById(id); if(e) e.textContent=(v||0).toLocaleString(); }};
      set('kpi-total', s.total); set('kpi-high', s.high);
      set('kpi-brands', s.brands_active); set('kpi-countries', s.countries_active);
      ['kpi-d-total','kpi-d-high','kpi-d-brands','kpi-d-countries'].forEach(function(id) {{
        var de=document.getElementById(id); if(de) de.innerHTML='<div class="d neu"><span class="cap">사용자 지정 구간</span></div>';
      }});
      var byDay={{}}; arts.forEach(function(a){{ if(a.date) byDay[a.date]=(byDay[a.date]||0)+1; }});
      var ds=Object.keys(byDay).sort();
      var spEl=document.getElementById('kpi-spark'); if(spEl) spEl.innerHTML=_sparkSvg(ds.map(function(x){{return byDay[x];}}));
      var cStats={{}}; arts.forEach(function(a){{ if(!cStats[a.country])cStats[a.country]={{total:0,high:0,medium:0}}; cStats[a.country].total++; if(a.imp==='high')cStats[a.country].high++; else cStats[a.country].medium++; }});
      if(window._wmSetStats) window._wmSetStats(cStats);
      if(d.synth_html){{ var sw=document.getElementById('synth-wrap'); if(sw) sw.innerHTML=d.synth_html; }}
      _fetchInsights(fromStr, toStr);
    }})
    .catch(function(e) {{ if (msgEl) {{ msgEl.style.display=''; msgEl.textContent='구간 조회 실패: '+e; }} }});
}}

function _fetchInsights(fromStr, toStr) {{
  var grid = document.getElementById('insight-grid');
  if (!grid) return;
  grid.innerHTML = '<div style="padding:32px;text-align:center;color:var(--text-secondary);font-size: 14.5px;">인사이트 생성 중...</div>';
  fetch('/api/insights?from_date=' + encodeURIComponent(fromStr) + '&to_date=' + encodeURIComponent(toStr),
        {{credentials: 'same-origin'}})
    .then(function(r) {{ return r.json(); }})
    .then(function(data) {{
      if (window._renderInsights) window._renderInsights(data);
    }})
    .catch(function() {{
      grid.innerHTML = '<div style="padding:32px;text-align:center;color:var(--critical);font-size: 14.5px;">인사이트 로드 실패 — 서버 연결 확인</div>';
    }});
}}

var COLLAPSE_LIMIT = 10;
var _articlesCollapsed = true;
// 섹션 하나를 접었다 폈다. 기존 collapse-btn 모양을 그대로 쓴다.
// 접힘 상태는 이 브라우저에만 기억한다(사람마다 보고 싶은 게 다르다).
function toggleSec(id, btn) {{
  var el = document.getElementById(id);
  if (!el) return;
  var hide = el.style.display !== 'none';
  el.style.display = hide ? 'none' : '';
  if (btn) btn.textContent = hide ? '▼ 펼치기' : '▲ 접기';
  try {{ localStorage.setItem('sec:' + id, hide ? '0' : '1'); }} catch (e) {{}}
}}
function initSec(id, openByDefault) {{
  var el = document.getElementById(id);
  if (!el) return;
  var v = null;
  try {{ v = localStorage.getItem('sec:' + id); }} catch (e) {{}}
  var open = (v === null) ? openByDefault : (v === '1');
  el.style.display = open ? '' : 'none';
  var btn = document.querySelector('[data-sec="' + id + '"]');
  if (btn) btn.textContent = open ? '▲ 접기' : '▼ 펼치기';
}}

function toggleArticlesSection() {{
  _articlesCollapsed = !_articlesCollapsed;
  _applyCollapseAndFilter();
}}

function toggleStrat(id) {{
  var el = document.getElementById('strat-' + id);
  if (!el) return;
  var exp = el.classList.toggle('expanded');
  el.classList.toggle('clamp', !exp);
  var btn = el.nextElementSibling;
  if (btn && btn.classList.contains('insight-more')) btn.textContent = exp ? '접기 ▴' : '더보기 ▾';
}}
function nbToDevice() {{
  // 경쟁사 탭으로 옮긴 뒤 디바이스 필터를 건다. 탭을 먼저 켜야 숨은 패널에
  // 대고 그리지 않는다.
  switchTab('brands');
  if (window.cxFilterSegment) {{ window.cxFilterSegment('device'); }}
  var el = document.getElementById('cxtab');
  if (el && el.scrollIntoView) {{ el.scrollIntoView({{behavior: 'smooth', block: 'start'}}); }}
}}

function switchTab(name) {{
  document.querySelectorAll('.tab-btn').forEach(function(b) {{
    b.classList.toggle('active', b.dataset.tab === name);
  }});
  document.querySelectorAll('.tab-panel').forEach(function(p) {{
    p.classList.toggle('active', p.id === 'tab-' + name);
  }});
  // 숨겨진 탭에서 width=0으로 그려진 캔버스 차트 재그리기
  if (name === 'brands' && window._drawStacked) {{ window._drawStacked(); }}
  // 데이터 탐색은 첫 진입 때 적재 현황을 불러온다(첫 로딩 부담을 피하려고 지연 초기화)
  if (name === 'data' && window.dxInit) {{ window.dxInit(); }}
  // 검색은 90일 전체를 훑는다 — 기사 배열이 기본으로 안 실리므로 첫 진입 때 받는다
  if (name === 'search' && window.ensureSearchBase) {{ window.ensureSearchBase(); }}
  // 신호등은 들어올 때마다 다시 받는다. 캐시하면 '멈춘 걸 보려고 연 화면'이 멈춘다.
  if (name === 'signals' && window.sigLoad) {{ window.sigLoad(); }}
  try {{ window.dispatchEvent(new Event('resize')); }} catch (e) {{}}
  window.scrollTo({{ top: 0, behavior: 'smooth' }});
  buildToc(name);
}}

// ── 신호등 ────────────────────────────────────────────────────────────────
// 서버(/api/signals)가 판정까지 끝내서 준다. 여기서는 색만 칠한다 —
// 같은 판정을 슬랙봇도 써야 해서 규칙을 화면에 두면 두 벌이 되고, 두 벌은
// 반드시 어긋난다(scheduler/health.py 가 단일 출처다).
function sigEsc(s) {{
  return String(s == null ? '' : s).replace(/[&<>"]/g, function(c) {{
    return {{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}}[c];
  }});
}}
var SIG_ICON = {{red:'🔴', yellow:'🟡', green:'🟢', grey:'⬜'}};
var SIG_BG   = {{red:'#fdecea', yellow:'#fff6e0', green:'transparent', grey:'transparent'}};

function sigRender(d) {{
  var sum = document.getElementById('sig-summary');
  var body = document.getElementById('sig-body');
  var foot = document.getElementById('sig-foot');
  var c = (d && d.counts) || {{}};
  var rows = (d && d.rows) || [];
  sum.innerHTML =
    '<span style="font-size:20px;font-weight:700">' +
    '🔴 ' + (c.red || 0) + ' &nbsp; 🟡 ' + (c.yellow || 0) +
    ' &nbsp; ⬜ ' + (c.grey || 0) + ' &nbsp; 🟢 ' + (c.green || 0) + '</span>' +
    '<span class="muted"> &nbsp;/ 전체 ' + rows.length + '개</span>';

  function table(list, title) {{
    if (!list.length) return '';
    var h = '<h3 style="margin:18px 0 6px">' + title + ' <span class="muted">(' +
            list.length + ')</span></h3>' +
            '<table class="tbl" style="width:100%;border-collapse:collapse">' +
            '<thead><tr>' +
            '<th style="text-align:left;width:34px"></th>' +
            '<th style="text-align:left">항목</th>' +
            '<th style="text-align:left">상태</th>' +
            '<th style="text-align:left">양</th>' +
            '</tr></thead><tbody>';
    list.forEach(function(r) {{
      h += '<tr style="background:' + (SIG_BG[r.color] || 'transparent') + '">' +
           '<td style="font-size:15px">' + (SIG_ICON[r.color] || '') + '</td>' +
           '<td><b>' + sigEsc(r.label) + '</b><br>' +
           '<span class="muted" style="font-size:11px">' + sigEsc(r.job_id) +
           ' · 주기 ' + (r.cadence_days ? r.cadence_days + '일' : '미상') + '</span></td>' +
           '<td>' + sigEsc(r.headline) +
           (r.detail ? '<br><span class="muted" style="font-size:11px">' +
                       sigEsc(r.detail) + '</span>' : '') + '</td>' +
           '<td class="muted" style="font-size:12px">' + sigEsc(r.volume || '') + '</td>' +
           '</tr>';
    }});
    return h + '</tbody></table>';
  }}
  body.innerHTML =
    table(rows.filter(function(r) {{ return r.is_collect; }}),
          '수집 — 멈추면 그날 데이터가 영영 안 돌아옵니다') +
    table(rows.filter(function(r) {{ return !r.is_collect; }}),
          '가공 — 멈춰도 다시 돌리면 복구됩니다');
  foot.textContent = '조회 시각 ' + new Date().toLocaleString('ko-KR') +
                     ' · 탭에 들어올 때마다 서버에서 다시 받습니다';
}}

window.sigLoad = function() {{
  var body = document.getElementById('sig-body');
  var sum = document.getElementById('sig-summary');
  if (!body) return;
  body.innerHTML = '<p class="muted">불러오는 중…</p>';
  fetch('/api/signals', {{credentials: 'same-origin'}})
    .then(function(r) {{
      if (r.status === 403) throw new Error('403');
      return r.json();
    }})
    .then(function(d) {{
      if (d && d.error) throw new Error(d.error);
      sigRender(d);
    }})
    .catch(function(e) {{
      sum.innerHTML = '';
      if (String(e).indexOf('403') >= 0) {{
        body.innerHTML = '<p>운영 상태는 관리자만 봅니다. ' +
          '<button onclick="adminLogin(function(){{window.sigLoad();}})">관리자 로그인</button></p>';
      }} else {{
        body.innerHTML = '<p class="muted">신호등을 불러오지 못했습니다 — ' +
                         sigEsc(e) + '</p>';
      }}
    }});
}};

// ── 탭 안 목차 ────────────────────────────────────────────────────────────
// 섹션이 여럿 쌓인 탭은 한참 스크롤해야 하고 지금 어디쯤인지 알 수가 없었다.
// 접힘 밖 섹션이 3개 이상인 탭에만 목차를 띄우고 현재 섹션을 표시한다.
var _tocObs = null;
function buildToc(tab) {{
  var box = document.getElementById('toc');
  if (!box) return;
  if (_tocObs) {{ _tocObs.disconnect(); _tocObs = null; }}
  var panel = document.getElementById('tab-' + tab);
  // 깊이를 가리지 않고 찾는다. ':scope > .section'으로 두면 한 단계 안쪽에 있는
  // 섹션을 놓친다. 섹션 안의 섹션은 중복이니 제외한다.
  // 🔴 <details> 안쪽도 제외한다. 경쟁사 탭을 '경쟁사/제품·상표'로 쪼갠 뒤 그 탭에
  //    남은 섹션 6개가 전부 '근거 자료' 접힘 속이라, 목차를 눌러도 닫힌 접힘으로
  //    점프해 아무 데도 안 가는 상태가 됐다. 접힘은 '필요할 때 펼치기'로 일부러
  //    숨긴 부록이니 목차에 올리지 않는다. 결과: 그 탭은 목차가 안 뜬다(섹션 0개).
  var all = panel ? panel.querySelectorAll('.section') : [];
  var secs = Array.prototype.filter.call(all, function(el) {{
    var pa = el.parentElement;
    while (pa && pa !== panel) {{
      if (pa.tagName === 'DETAILS') return false;
      if (pa.classList && pa.classList.contains('section')) return false;
      pa = pa.parentElement;
    }}
    return true;
  }});
  if (!secs || secs.length < 3) {{ box.classList.remove('on'); box.innerHTML = ''; return; }}
  var items = [];
  Array.prototype.forEach.call(secs, function(sec, i) {{
    var t = sec.querySelector('.section-title');
    if (!t) return;
    if (!sec.id) sec.id = 'sec-' + tab + '-' + i;       // 대부분 id가 없어 여기서 붙인다
    // 제목에서 이모지·부제를 떼어 목차는 짧게
    var label = (t.childNodes[0] && t.childNodes[0].nodeValue || t.textContent || '').trim();
    label = label.replace(/^[^가-힣A-Za-z0-9]+/, '').trim();
    items.push({{ id: sec.id, label: label || ('섹션 ' + (i + 1)), el: sec }});
  }});
  if (items.length < 3) {{ box.classList.remove('on'); box.innerHTML = ''; return; }}
  box.innerHTML = '<span class="toc-h">바로가기</span>' + items.map(function(it) {{
    return '<a class="toc-i" href="#' + it.id + '" data-id="' + it.id + '">'
         + escH(it.label) + '</a>';
  }}).join('');
  box.classList.add('on');
  box.querySelectorAll('.toc-i').forEach(function(a2) {{
    a2.addEventListener('click', function(e) {{
      e.preventDefault();
      var el = document.getElementById(a2.dataset.id);
      if (el) el.scrollIntoView({{ behavior: 'smooth', block: 'start' }});
    }});
  }});
  // 화면에 보이는 섹션을 표시 — 스크롤 위치를 눈으로 알 수 있게
  if (!('IntersectionObserver' in window)) return;
  _tocObs = new IntersectionObserver(function(ents) {{
    ents.forEach(function(en) {{
      if (!en.isIntersecting) return;
      box.querySelectorAll('.toc-i').forEach(function(a3) {{
        a3.classList.toggle('on', a3.dataset.id === en.target.id);
      }});
    }});
  }}, {{ rootMargin: '-96px 0px -68% 0px', threshold: 0 }});
  items.forEach(function(it) {{ _tocObs.observe(it.el); }});
}}

function toggleRow(i) {{
  var row = document.getElementById('dr-' + i);
  if (row) row.classList.toggle('hidden');
}}

// ── Heatmap drilldown ──
var _CN2 = {{US:'미국',JP:'일본',KR:'한국',CN:'중국',PL:'폴란드',SG:'싱가포르',TH:'태국',GB:'영국',CA:'캐나다',AU:'호주',DE:'독일',FR:'프랑스',ID:'인도네시아',MY:'말레이시아',VN:'베트남',PH:'필리핀',IT:'이탈리아',BR:'브라질',MX:'멕시코',IN:'인도',AE:'UAE',SA:'사우디',ZA:'남아공',RU:'러시아',KZ:'카자흐스탄',UZ:'우즈베키스탄',BY:'벨라루스'}};

function _currentRange() {{
  var fEl = document.getElementById('from-date');
  var tEl = document.getElementById('to-date');
  if (fEl && fEl.value && tEl && tEl.value) return {{from: fEl.value, to: tEl.value}};
  var today = new Date(); today.setHours(0,0,0,0);
  var from = new Date(today.getTime() - (_currentPeriod || 30) * 86400000);
  return {{from: _isoDate(from), to: _isoDate(today)}};
}}

var _ACT_META = {{
  '유통_채널':{{l:'유통 채널',c:'var(--blue)'}},
  '신시장_진출':{{l:'신시장 진출',c:'var(--violet)'}},
  '신제품_런칭':{{l:'신제품 런칭',c:'var(--good)'}},
  '인플루언서_협업':{{l:'인플루언서',c:'var(--blue)'}},
  '투자_BD':{{l:'투자·BD',c:'var(--critical)'}},
  '브랜드_마케팅':{{l:'브랜드 마케팅',c:'var(--serious)'}},
  '실적_공시':{{l:'실적·공시',c:'var(--aqua)'}},
  '가격_프로모션':{{l:'가격·프로모션',c:'var(--magenta)'}},
  '기타':{{l:'기타',c:'var(--text-muted)'}}
}};

function _renderActChips(acts) {{
  if (!acts || !acts.length) return '';
  var chips = acts.map(function(a) {{
    var m = _ACT_META[a.act] || {{l:a.act, c:'var(--text-muted)'}};
    return '<span class="dd-act-focus" style="border-color:' + m.c + '55;color:' + m.c + '">'
      + m.l + ' <b>' + a.pct + '%</b></span>';
  }}).join('');
  return '<div class="dd-act-row"><div class="dd-act-row-h">주력 활동</div><div class="dd-act-chips">' + chips + '</div></div>';
}}

// 마크다운 인라인 변환: **굵게** → <strong>, 앞머리 '- '·'1.' 불릿 정리
function _mdBold(s) {{
  return String(s || '').replace(/\\*\\*([^*]+?)\\*\\*/g, '<strong>$1</strong>');
}}

function _renderSummarySections(raw) {{
  // 서버가 html-escape한 '### 라벨\\n본문' 텍스트를 소제목 블록으로 분할
  var parts = raw.split(/###\\s+/).filter(function(s) {{ return s.trim(); }});
  if (parts.length === 0) return '<div class="dd-sum-body">' + _mdBold(raw) + '</div>';
  return parts.map(function(chunk) {{
    var nl = chunk.indexOf('\\n');
    var label = nl === -1 ? chunk.trim() : chunk.slice(0, nl).trim();
    var body  = nl === -1 ? '' : chunk.slice(nl + 1).trim();
    body = _mdBold(body).replace(/\\n/g, '<br>');
    return '<div class="dd-sum-sec"><div class="dd-sum-sec-h">' + _mdBold(label) + '</div>'
      + '<div class="dd-sum-sec-b">' + body + '</div></div>';
  }}).join('');
}}

var _ddToken = 0;
function _renderCellSummary(brand, country) {{
  var sumEl = document.getElementById('dd-summary');
  if (!sumEl) return;
  if (brand === 'all' || country === 'all') {{ sumEl.style.display = 'none'; sumEl.innerHTML = ''; return; }}
  var myToken = ++_ddToken;
  sumEl.style.display = '';
  sumEl.innerHTML = '<div class="dd-sum-label">전략 인사이트</div>'
    + '<div class="dd-sum-body"><span class="dd-sum-spin"></span>분석 생성 중… (최초 1회 수 초 소요)</div>';
  var rng = _currentRange();
  fetch('/api/cell-insight?brand=' + encodeURIComponent(brand)
        + '&country=' + encodeURIComponent(country)
        + '&from_date=' + encodeURIComponent(rng.from)
        + '&to_date=' + encodeURIComponent(rng.to))
    .then(function(r) {{ return r.json(); }})
    .then(function(data) {{
      if (myToken !== _ddToken) return;  // 다른 셀로 이동함 — 무시
      if (data && (data.summary || (data.activities && data.activities.length))) {{
        sumEl.innerHTML = '<div class="dd-sum-label">전략 인사이트</div>'
          + _renderActChips(data.activities)
          + _renderSummarySections(data.summary || '');
      }} else {{
        sumEl.style.display = 'none';
      }}
    }})
    .catch(function() {{
      if (myToken !== _ddToken) return;
      sumEl.style.display = 'none';
    }});
}}

function openHeatmapDrilldown(brand, country, total) {{
  var _CN = _CN2;
  var arts = HIGH_DATA.filter(function(a) {{ return (brand === 'all' || a.brand === brand) && (country === 'all' || a.country === country); }});
  document.getElementById('dd-title').textContent = brand === 'all' ? (_CN[country] || country) + ' 전체' : brand + ' · ' + (country === 'all' ? '전체 시장' : (_CN[country] || country));
  var highCount = arts.filter(function(a){{ return a.imp === 'high'; }}).length;
  var medCount  = arts.length - highCount;
  var countText = (typeof total === 'number' ? '전체 ' + total + '건 · ' : '') + 'HIGH ' + highCount + '건' + (medCount > 0 ? ' · MED ' + medCount + '건' : '');
  document.getElementById('dd-subtitle').textContent = countText;
  _renderCellSummary(brand, country);
  var body = document.getElementById('dd-body');
  if (!arts.length) {{
    body.innerHTML = '<div class="dd-empty">이 셀에 HIGH/MEDIUM 기사 없음</div>';
  }} else {{
    body.innerHTML = arts.map(function(a) {{
      var link = a.url ? '<a class="dd-link" href="' + a.url + '" target="_blank" rel="noopener">원문 보기 ↗</a>' : '';
      var badge = a.imp === 'high'
        ? '<span style="background:color-mix(in srgb, var(--critical) 15%, transparent);color:var(--critical);padding:1px 6px;border-radius:var(--r-xs);font-size: 14px;font-weight:700;margin-right:5px">HIGH</span>'
        : '<span style="background:color-mix(in srgb, var(--serious) 18%, transparent);color:var(--serious);padding:1px 6px;border-radius:var(--r-xs);font-size: 14px;font-weight:700;margin-right:5px">MED</span>';
      var scoreBadge = a.score ? '<span style="background:color-mix(in srgb, var(--warning) 16%, transparent);color:var(--gold);padding:1px 6px;border-radius:var(--r-xs);font-size: 14px;font-weight:700;margin-left:auto">' + a.score + '점</span>' : '';
      var meta = [];
      if (a.channel) meta.push('🏪 ' + a.channel);
      if (a.city) meta.push('📍 ' + a.city);
      if (a.price) meta.push('💰 ' + a.price);
      if (a.evidence) meta.push(a.evidence);
      var metaLine = meta.length ? '<div style="font-size: 13px;color:var(--lo);margin-top:5px;">' + meta.join(' · ') + '</div>' : '';
      return '<div class="dd-item">'
        + '<div class="dd-item-top"><span class="dd-date">' + a.date + '</span>'
        + badge + '<span class="dd-act-chip">' + a.act + '</span>' + scoreBadge + '</div>'
        + '<div class="dd-title">' + a.title + '</div>'
        + (a.details ? '<div style="font-size: 14.5px;color:var(--mid);margin-top:4px;line-height:1.5;">' + a.details + '</div>' : '')
        + metaLine + link + '</div>';
    }}).join('');
  }}
  document.getElementById('dd-panel').classList.add('open');
  document.getElementById('dd-overlay').style.display = 'block';
}}

function closeDrilldown() {{
  document.getElementById('dd-panel').classList.remove('open');
  document.getElementById('dd-overlay').style.display = 'none';
}}

// ── Filter + Collapse ──
var _fBrand = 'all', _fAct = 'all';

function _applyCollapseAndFilter() {{
  var tbody = document.getElementById('articles-tbody');
  if (!tbody) return;
  var mainRows = Array.from(tbody.querySelectorAll('tr.main-row'));
  var shown = 0, total = 0;
  mainRows.forEach(function(tr, idx) {{
    var filterOk = tr._filterVisible !== false;
    if (filterOk) total++;
    var show = filterOk && (!_articlesCollapsed || shown < COLLAPSE_LIMIT);
    if (show) shown++;
    tr.style.display = show ? '' : 'none';
    var detailRow = document.getElementById('dr-' + idx);
    if (detailRow) detailRow.style.display = (show && !detailRow.classList.contains('hidden')) ? '' : 'none';
  }});
  var suffix = (_fBrand !== 'all' || _fAct !== 'all') ? ' (필터됨)' : '';
  var countText = _articlesCollapsed ? (shown + '/' + total + '건') : (total + '건');
  var lbl = document.getElementById('high-count-label');
  if (lbl) lbl.textContent = countText + suffix;
  var btn = document.getElementById('articles-toggle');
  if (btn) btn.textContent = _articlesCollapsed ? ('▼ 전체보기 (+' + (total - shown) + '건)') : '▲ 접기';
}}

function applyFilter() {{
  var tbody = document.getElementById('articles-tbody');
  if (!tbody) return;
  tbody.querySelectorAll('tr.main-row').forEach(function(tr) {{
    tr._filterVisible = (_fBrand === 'all' || tr.dataset.brand === _fBrand)
                     && (_fAct   === 'all' || tr.dataset.grp   === _fAct);
  }});
  _applyCollapseAndFilter();
  document.querySelectorAll('.heatmap-table tbody tr').forEach(function(tr) {{
    var bc = tr.querySelector('.brand-name');
    if (!bc) return;
    tr.style.opacity = (_fBrand === 'all' || bc.textContent.trim() === _fBrand || bc.textContent === '합계') ? '1' : '0.35';
  }});
}}
document.addEventListener('DOMContentLoaded', function() {{
  // 적중표 접힘 상태(브라우저에 기억된다)
  initSec('sb-body', true);
  // 첫 화면 탭의 목차도 만들어 둔다(탭을 눌러야 생기면 처음엔 안 보인다)
  try {{
    var _active = document.querySelector('.tab-btn.active');
    buildToc(_active ? _active.dataset.tab : 'overview');
  }} catch (e) {{}}
  // Init collapsed state
  _applyCollapseAndFilter();
  // Init date pickers
  _initDatePicker(_currentPeriod);
  // from-date / to-date: apply on Enter key
  ['from-date','to-date'].forEach(function(id) {{
    var el = document.getElementById(id);
    if (el) el.addEventListener('keydown', function(e) {{ if(e.key==='Enter') applyDateRange(); }});
  }});

  var bf = document.getElementById('brand-filters');
  if (bf) bf.addEventListener('click', function(e) {{
    var pill = e.target.closest('.filter-pill');
    if (!pill) return;
    bf.querySelectorAll('.filter-pill').forEach(function(p) {{ p.classList.remove('active'); }});
    pill.classList.add('active');
    _fBrand = pill.dataset.brand;
    applyFilter();
  }});
  var af = document.getElementById('act-filters');
  if (af) af.addEventListener('click', function(e) {{
    var pill = e.target.closest('.filter-pill');
    if (!pill) return;
    af.querySelectorAll('.filter-pill').forEach(function(p) {{ p.classList.remove('active', 'act-active'); }});
    pill.classList.add(pill.dataset.grp === 'all' ? 'active' : 'act-active');
    _fAct = pill.dataset.grp;
    applyFilter();
  }});
}});

{chart_scripts}
{stacked_script}
{market_script}
{insights_script}
{worldmap_script}
</script>
</body>
</html>"""


# ---------------------------------------------------------------------------
# 공개 API
# ---------------------------------------------------------------------------

def build_period_articles(days: int) -> list:
    """기간별 기사 목록만 — /api/articles용.

    30·60·90일 기사를 전부 HTML에 박아두니 페이지가 3.8MB였고, 그중 95%가
    이 배열이었다. 기본 기간만 싣고 나머지는 눌렀을 때 여기서 받는다.
    """
    from analytics.queries import get_high_articles
    from storage.models import get_session
    session = get_session()
    try:
        arts = get_high_articles(session, days=int(days))
    finally:
        session.close()
    return [_fmt_art_for_js(a) for a in arts]


def build_period_payload(from_date: str, to_date: str) -> dict:
    """임의 구간(from~to, 과거 포함) 브리핑 데이터 서버 조회 — /api/period용.

    반환 {stats:{total,high,brands,countries}, articles:[js], synth_html}.
    클라 90일 캐시로 못 보는 과거 구간(예: 26년 1분기)을 DB에서 직접 조회.
    """
    from storage.models import get_session
    session = get_session()
    try:
        stats = get_collection_stats_range(session, from_date, to_date)
        arts = get_high_articles(session, from_date=from_date, to_date=to_date)
        arts_js = [_fmt_art_for_js(a) for a in arts]
        # 구간 synth (범위 인사이트 → 시장종합 LLM → 렌더)
        market_text = ""
        try:
            raw = get_brand_insights_raw_by_range(session, from_date, to_date)
            if raw:
                market_text = generate_market_overview(raw)
        except Exception as e:
            logger.warning("구간 synth 실패: %s", e)
        try:
            growth = get_market_growth_story(session)
        except Exception:
            growth = {}
        try:
            composite = get_brand_composite_score(session)
        except Exception:
            composite = []
        stats_kpi = {"total": stats["total"], "high": stats["high"],
                     "brands_active": stats["brands_active"], "countries_active": stats["countries_active"]}
        synth_html = _render_synth(stats_kpi, market_text, growth, composite)
        return {"stats": stats, "articles": arts_js, "synth_html": synth_html,
                "from": from_date, "to": to_date}
    finally:
        session.close()


def generate_report(output_path: str = "rival_report.html", days: int = 30) -> str:
    """
    DB 조회 → self-contained HTML 대시보드 생성.

    Returns:
        생성된 파일의 절대 경로
    """
    session = get_session()
    try:
        stats         = get_collection_stats(session, days=days)
        matrix        = get_brand_country_matrix(session, days=days)
        trend         = get_weekly_trend(session, weeks=12)
        distribution  = get_activity_distribution(session, days=days)
        brand_act     = get_brand_activity_matrix(session, days=days)
        brand_high    = get_brand_high_ratio(session, days=days)
        country_stats = get_country_signal_stats(session, days=days)
        category_battle = get_category_battle(session, days=days)
        # 시장별 현황(통합) — 수출 YoY + 진입 채널 + 경쟁사 무브. 진입 이벤트가 드물어
        # 뉴스 윈도우를 넓게(최소 90일) 잡아 밀도를 확보한다.
        try:
            market_countries = get_market_countries(session, days=max(days, 90))
        except Exception as _e:
            logger.warning("시장별 현황 조회 실패: %s", _e)
            market_countries = {"overall": None, "countries": []}
        briefing_archive = get_briefings_list(session, limit=24)
        try:
            brand_radar = get_brand_radar(session)
        except Exception:
            brand_radar = []
        # 수요 검증(뉴스 vs 네이버 검색 트렌드) — search_trends 없으면 빈 리스트
        try:
            demand_tri = get_demand_triangulation(session)
        except Exception:
            demand_tri = []
        # 화장품 수출 성장(관세청, 스킨케어 330499) — export_stats 없으면 빈 리스트
        try:
            export_growth = get_market_export_growth(session, hs_like="330499", trailing=3)
            export_period = get_export_period_label(session, trailing=3)
            export_total_series = get_export_total_series(session, hs_like="330499", months=6)
            export_stacked = get_export_stacked_series(session, hs_like="330499", months=6, top_n=4)
        except Exception:
            export_growth, export_period, export_total_series, export_stacked = [], {}, [], {}
        # 시장 성장 스토리(수출 YoY x 그 시장 경쟁사 활동) — 삼각검증 통합 뷰
        try:
            growth_story = get_market_growth_story(session)
            growth_story["period"] = export_period    # 주간요약 수출 기준 표기용
        except Exception:
            growth_story = {"overall": None, "markets": []}
        # 브리핑 탭(재설계) — 브랜드×국가 레코드 + 리테일 성과 + 모니터링/기준시점
        try:
            brief_records = get_brief_records(session, days=7)
            brief_rp      = get_retail_performance(session)
        except Exception:
            brief_records, brief_rp = [], {}
        # 브랜드 보조 신호(판매속도·소셜판정·발표안착) — 실패해도 브리핑은 그대로
        try:
            brief_velocity = get_sales_velocity(session)
        except Exception:
            brief_velocity = {}
        try:
            brief_social = get_social_verdict(session)
        except Exception:
            brief_social = {}
        try:
            brief_hit_cand = get_launch_hits(session)
        except Exception:
            brief_hit_cand = []
        # 승인된 국가 매핑(value_mappings active)을 런타임 병합 — 코드배포 없이 반영
        try:
            from storage.repository import get_active_mappings
            globals()["_BF_CC_RUNTIME"] = get_active_mappings(session, "country")
        except Exception:
            globals()["_BF_CC_RUNTIME"] = {}
        try:
            _mon_rows = session.execute(_sql_text(
                f"SELECT name FROM {DB_SCHEMA}.monitored_brands WHERE is_active")).fetchall()
            brief_monitored = [r[0] for r in _mon_rows]
        except Exception:
            brief_monitored = []
        try:
            _last_col = session.execute(_sql_text(
                f"SELECT MAX(collected_at) FROM {DB_SCHEMA}.news_articles")).scalar()
            from datetime import timezone as _tz, timedelta as _td
            brief_asof = (_last_col.astimezone(_tz(_td(hours=9))).strftime("%Y.%m.%d %H:%M")
                          if _last_col else "")
        except Exception:
            brief_asof = ""
        # 재무 탭 — NICE BizLine 전체 기업(비상장 포함, 연 단위) + DART 최신 실적/YoY.
        # 모니터링 브랜드 / 화장품업 / 전체를 한 표에서 전환하므로 조회도 한 번이면 된다.
        try:
            all_companies = get_all_company_financials(session)
            dart_yoy = get_dart_yoy(session)
        except Exception as _e:
            logger.warning("전체 기업 재무 조회 실패: %s", _e)
            all_companies, dart_yoy = {"years": [], "rows": []}, {}
        # 곧 나올 것 — 기다릴 거리. 근거 있는 날짜만 나온다.
        try:
            from analytics.upcoming import get_upcoming
            upcoming = get_upcoming(session)
        except Exception as _e:
            logger.warning("곧 나올 것 조회 실패: %s", _e)
            upcoming = []

        # 적중표 — 브리핑이 짚은 것과 그 뒤 실제 결과. 실패해도 나머지는 그대로.
        try:
            from analytics.watch_scoreboard import get_scoreboard
            scoreboard = get_scoreboard(session, limit=12)
        except Exception as _e:
            logger.warning("적중표 조회 실패: %s", _e)
            scoreboard = {}

        # 분기 시계열(과거 DART 확정 + 앞으로 증권사 추정). 실패해도 표는 그대로 뜬다.
        try:
            from analytics.queries import get_quarterly_series
            quarterly_series = get_quarterly_series(session)
        except Exception as _e:
            logger.warning("분기 시계열 조회 실패: %s", _e)
            quarterly_series = {}
        try:
            ingredient_trends = get_ingredient_trends(session, days=30, limit=12)
        except Exception:
            ingredient_trends = []
        try:
            ingredient_intel = get_product_ingredient_intel(session, limit=8)
        except Exception:
            ingredient_intel = []
        try:
            self_position = get_self_position(session)
        except Exception:
            self_position = {}
        try:
            negative_signals = get_negative_signals(session, days=30, limit=10)
        except Exception:
            negative_signals = []
        # 판매 경로 — 브랜드 집계에서 빠지는 '채널이 주인공'인 기사
        try:
            channel_moves = get_channel_moves(session, days=90, limit=8)
        except Exception:
            channel_moves = []
        # 아마존 리테일 순위 추세(일별 스냅샷) — retail_rankings 없으면 빈 리스트
        try:
            rank_trends = get_retail_rank_history(session, days=30)
        except Exception:
            rank_trends = []
        # 국내 올리브영 랭킹(원격 채널 MCP 적재) — oliveyoung_rankings 없으면 빈 값
        try:
            oliveyoung_movers = get_oliveyoung_movers(session, limit=10)
            oliveyoung_flagship = get_oliveyoung_category_rank(session, "선케어", 12)
            oliveyoung_reviews = get_oliveyoung_review_landscape(session, limit=8)
        except Exception:
            oliveyoung_movers, oliveyoung_flagship, oliveyoung_reviews = [], {}, []
        # 해외 상표 출원 선행신호(KIPRIS) — trademark_filings 없으면 빈 dict
        try:
            trademark_sig = get_trademark_signals(session)
            # 국내 상표 = '무엇을 만들려 하는가'. 해외(진출 신호)와 다른 축이라 따로 싣는다.
            try:
                from analytics.queries import get_intent_signals
                from analytics.trademark_read import goods_evidence as _ge
                _it = get_intent_signals(session).get("brands") or []
                for _b in _it:
                    _g = _ge(session, _b["brand"])
                    _b["goods_lines"] = _g["lines"][:3]
                    _b["goods_count"] = _g["n_goods"]
                trademark_sig["intent"] = _it
            except Exception as _ie:
                logger.warning("국내 상표(의도) 집계 스킵: %s", _ie)
        except Exception:
            trademark_sig = {"feed": [], "brands": []}
        # 분야 판세 — 식약처 신고 기준. mfds_items 비면 {}라서 섹션이 안 그려진다.
        try:
            field_landscape = get_field_landscape(session)
        except Exception as _fe:
            logger.warning("분야 판세 조회 실패: %s", _fe)
            field_landscape = {}
        # 글로벌 검색 급등(구글 트렌드) — google_trends 없으면 빈 리스트
        try:
            search_spikes = get_google_spikes(session)
        except Exception:
            search_spikes = []
        # 브랜드 종합 스코어(7축 통합, 해외 중심) — 실패 시 빈 리스트
        try:
            composite = get_brand_composite_score(session)
        except Exception:
            composite = []
        # 브랜드별 종합점수 주간 추세(스파크라인·순위변동용) — 히스토리 없으면 {}
        try:
            score_trend = get_score_trend(session, weeks=12)
        except Exception:
            score_trend = {}
        # 신흥 브랜드 발견 후보(대기) — 대시보드 상시 표시
        try:
            brand_candidates_pending = get_pending_brand_candidates(session)
        except Exception:
            brand_candidates_pending = []
        # 브랜드별 신제품·리뉴얼(드릴인 제품 섹션)
        try:
            brand_products = get_brand_products_map(session)
        except Exception:
            brand_products = {}
        # 브랜드 신호 요약(직관형 — 실수치 라벨) : #2 재설계
        try:
            brand_signals = get_brand_signal_summary(session, limit=12)
        except Exception:
            brand_signals = []
        # 핵심 서사 '기회 스토리' 합성 + AI 액션('우리가 할 것') — 실패해도 대시보드 무해
        try:
            stories = get_opportunity_stories(session, days=days, limit=6)
            if stories:
                # 국내 올영 리뷰 약점 요약 → 액션 생성 근거로 주입(왜/우리가 할 것 연결)
                _oy_intel = "\n".join(
                    f"- [{r.get('category','')}] {_oy_clean_brand(r.get('brand_name',''))} "
                    f"★{r.get('avg_score')}"
                    + (f" 약점: {', '.join((r.get('neg') or [])[:4])}" if r.get('neg') else "")
                    for r in (oliveyoung_reviews or [])[:6]
                    if r.get("avg_score") is not None and (r.get("avg_score") < 4.3 or r.get("neg"))
                )
                _acts = generate_opportunity_actions(stories, oy_review_intel=_oy_intel)
                for _s in stories:
                    _s["action"] = _acts.get(f"{_s.get('brand','')}|{_s.get('country','')}", "")
        except Exception as _e:
            logger.warning("기회 스토리 생성 실패: %s", _e)
            stories = []
        # 시장 인사이트 정량 근거: 브랜드 모멘텀(최근4주 속도) — 기간 무관 단일 계산
        try:
            market_momentum = compute_brand_momentum(session)
        except Exception:
            market_momentum = []

        # ── 개요 '이번 주 종합 요약' 전용 데이터 (기간 토글과 무관, 최근 7일) ──
        DG_DAYS = 7
        dg_stats = get_collection_stats(session, days=DG_DAYS)
        dg_cat   = get_category_battle(session, days=DG_DAYS)
        dg_raw   = get_brand_insights_raw(session, days=DG_DAYS)

        # 기간 선택기용 멀티 기간 데이터 (30/60/90일 + 현재 days)
        preset_periods = sorted(set([30, 60, 90, days]))
        _today = datetime.utcnow().date()
        max_period = max(preset_periods)

        # 기사 최대 기간(90일) 1회만 로드 — 작은 기간은 날짜 필터링으로 재사용
        # article_body(2000자 영문 원문)는 SELECT에서 제외 — OOM 방지 (LIMIT 400)
        _all_articles = get_high_articles(session, days=max_period)
        high_articles = [
            a for a in _all_articles
            if _fmt_date(a.get("published_date", "")) >= (_today - timedelta(days=days)).isoformat()
        ] if days < max_period else _all_articles

        # 다이제스트용 최근 7일 기사 (score순은 _all_articles 정렬 유지)
        _dg_cut = (_today - timedelta(days=DG_DAYS)).isoformat()
        dg_high = [a for a in _all_articles if _fmt_date(a.get("published_date", "")) >= _dg_cut]

        period_data: dict = {}
        period_insights_raw: dict = {}
        period_cache: dict = {}
        period_date_ranges: dict = {}
        period_cat_battle: dict = {}
        for p in preset_periods:
            p_cutoff_str = (_today - timedelta(days=p)).isoformat()
            p_arts = [
                a for a in _all_articles
                if _fmt_date(a.get("published_date", "")) >= p_cutoff_str
            ] if p < max_period else _all_articles
            p_stats  = get_collection_stats(session, days=p)
            p_cstats = get_country_signal_stats(session, days=p)
            period_insights_raw[p] = get_brand_insights_raw(session, days=p)
            period_cat_battle[p] = get_category_battle(session, days=p)
            _from = p_cutoff_str
            _to   = _today.isoformat()
            period_date_ranges[p]  = (_from, _to)
            # 정확 날짜 대신 기간 길이 기준 최근(7일) 캐시 재사용 → 매일 재생성 방지
            period_cache[p]        = get_insights_cache_by_period(session, p, max_age_days=7)
            period_data[p] = {
                "kpi": {
                    "total":     p_stats["total"],
                    "high":      p_stats["high"],
                    "brands":    p_stats["brands_active"],
                    "countries": p_stats["countries_active"],
                    "prev_total":      p_stats.get("prev_total", 0),
                    "prev_high":       p_stats.get("prev_high", 0),
                    "prev_brands":     p_stats.get("prev_brands_active", 0),
                    "prev_countries":  p_stats.get("prev_countries_active", 0),
                    "spark":           p_stats.get("spark", []),
                },
                "articles":      [_fmt_art_for_js(a) for a in p_arts],
                "country_stats": p_cstats,
            }
    finally:
        session.close()

    # 기간별 AI 인사이트 생성 (캐시 히트 → DB, 캐시 미스 → OpenAI API → DB 저장)
    insight_session = get_session()
    try:
        for p in preset_periods:
            p_raw    = period_insights_raw[p]
            cached_p = period_cache[p]
            p_brand_insights: dict = {}
            # 비용 최적화: 기본 기간만 미리 생성한다. 다른 기간(60·90일) 인사이트는
            # 숨겨진 #insight-grid에만 렌더돼 화면에 안 나오는데도 브랜드마다 gpt-4o를
            # 호출해 23×3=69콜/일이 나갔다(2/3 낭비). 캐시가 있으면 쓰고, 없으면 비워둔다
            # — 관리자가 실제로 그 구간을 조회하면 /api/insights가 온디맨드로 생성.
            _pregen = (p == days)
            for brand, data in p_raw.items():
                if brand in cached_p and cached_p[brand].get("summary"):
                    summary = cached_p[brand]["summary"]
                elif not _pregen:
                    summary = ""          # 지연 생성(온디맨드)
                else:
                    summary = generate_brand_strategy_summary(brand, data.get("articles", []))
                    _from, _to = period_date_ranges[p]
                    upsert_insight_cache(insight_session, brand, _from, _to, {
                        "summary":  summary,
                        "top_act":  data["top_act"],
                        "top_pct":  data["top_pct"],
                        "high_pct": data["high_pct"],
                    })
                p_brand_insights[brand] = {
                    "top_act":       data["top_act"],
                    "top_pct":       data["top_pct"],
                    "high_pct":      data["high_pct"],
                    "strategy":      summary,
                    "top_countries": data["top_countries"],
                    "key_articles":  data.get("articles", [])[:3],
                }
            period_data[p]["insights"] = p_brand_insights

            # 시장 종합 인사이트 + 셀퓨전씨 맞춤 조언 (__MARKET__ 센티넬로 캐시)
            m_cached = cached_p.get("__MARKET__", {}).get("summary")
            if m_cached:
                market = m_cached
            elif not _pregen:
                market = ""               # 기본 기간 외에는 지연 생성(위와 동일 이유)
            else:
                market = generate_market_overview(
                    p_raw, momentum=market_momentum,
                    category_battle=period_cat_battle.get(p),
                    composite=composite,
                )
                if market:
                    _from, _to = period_date_ranges[p]
                    upsert_insight_cache(insight_session, "__MARKET__", _from, _to, {
                        "summary": market, "top_act": None, "top_pct": 0, "high_pct": 0.0,
                    })
            period_data[p]["market"] = market

        # ── 개요 다이제스트용 7일 시장 내러티브 (하루 1회 캐시) ──
        dg_market = get_digest_cache(insight_session, "__DIGEST7__")
        if not dg_market:
            try:
                dg_market = generate_market_overview(
                    dg_raw, momentum=market_momentum, category_battle=dg_cat,
                    composite=composite)
            except Exception:
                dg_market = ""
            if dg_market:
                _dg_from = datetime.utcnow() - timedelta(days=DG_DAYS)
                _dg_to = datetime.utcnow()
                upsert_insight_cache(insight_session, "__DIGEST7__", _dg_from, _dg_to, {
                    "summary": dg_market, "top_act": None, "top_pct": 0, "high_pct": 0.0,
                })
        # 상표 의미 유추(하루 1회 캐시) — 상표 조합이 시사하는 방향
        try:
            _tm_cached = get_digest_cache(insight_session, "__TRADEMARK_READS__")
            if _tm_cached:
                _c = json.loads(_tm_cached)
                # 캐시에는 근거까지 담긴 형태({brand:{read,...}})로 넣는다.
                # 옛 캐시({brand:"판독문"})도 남아 있으므로 둘 다 받는다.
                if _c and isinstance(next(iter(_c.values())), dict):
                    trademark_sig["reads_full"] = _c
                    trademark_sig["reads"] = {b: v.get("read") for b, v in _c.items() if v.get("read")}
                else:
                    trademark_sig["reads"] = _c
            else:
                # 화면 피드(전체 24행 상한)가 아니라 브랜드별로 모은 상표를 쓴다.
                # 피드를 쓰면 출원이 많은 브랜드가 잘려 한두 건으로 방향을 유추하게 된다.
                _bm = dict(trademark_sig.get("marks_by_brand") or {})
                if not _bm:
                    for _f in (trademark_sig.get("feed") or []):
                        if _f.get("mark"):
                            _bm.setdefault(_f["brand"], []).append(_f["mark"])
                # marks_by_brand는 **해외 출원**에서만 만들어진다. 국내에만 낸
                # 브랜드는 여기 없어서 판독 자체를 건너뛴다 — 실측으로 b.plain이
                # 10류(의료기기) 9종을 냈는데도 화면에 한 줄도 안 나왔다.
                # 백필이 58개로 늘면 그만큼 더 샌다. 국내 쪽을 보태 둔다.
                try:
                    from analytics.next_bet import collected_brands as _cb
                    from analytics.trademark_read import goods_evidence as _ge2
                    for _kb in _cb(insight_session):
                        if _kb in _bm:
                            continue
                        _kg = _ge2(insight_session, _kb)
                        if _kg["lines"] and _kg["marks"]:
                            _bm[_kb] = _kg["marks"][:12]
                except Exception as _ke:
                    logger.warning("국내 전용 브랜드 판독 대상 추가 실패: %s", _ke)
                # 근거(국내 지정상품·뉴스·검색)를 먼저 모아 읽는다. 상표명만 보고
                # 물으면 모르는 걸 지어낸다 — 'DAILY ANTI-CIPATION'을 안티에이징으로
                # 읽은 사고가 그래서 났다. 새 경로가 안 되면 옛 경로로 떨어진다.
                try:
                    from analytics.trademark_read import read_all as _read_all
                    _labels = {b: (BRAND_KO_NAMES.get(b)[0]
                                   if isinstance(BRAND_KO_NAMES.get(b), list) and BRAND_KO_NAMES.get(b)
                                   else (BRAND_KO_NAMES.get(b) or b)) for b in _bm}
                    _full = _read_all(insight_session, _bm, labels=_labels)
                    trademark_sig["reads_full"] = _full
                    _reads = {b: v["read"] for b, v in _full.items() if v.get("read")}
                except Exception as _re:
                    logger.warning("근거기반 상표 판독 실패 — 기존 경로 사용: %s", _re)
                    _reads = generate_trademark_reads(_bm)
                trademark_sig["reads"] = _reads
                _to_cache = trademark_sig.get("reads_full") or _reads
                if _to_cache:
                    upsert_insight_cache(insight_session, "__TRADEMARK_READS__",
                                         datetime.utcnow() - timedelta(days=1), datetime.utcnow(),
                                         {"summary": json.dumps(_to_cache, ensure_ascii=False),
                                          "top_act": None, "top_pct": 0, "high_pct": 0.0})
        except Exception as _e:
            logger.warning("상표 판독 생성 스킵: %s", _e)
        # 다음 먹거리(하루 1회 캐시) — 판독을 '우리 대응'과 '어디로 몰리나'로 잇는다.
        # 집계(몇 곳이 어느 류로)는 코드가 세고, LLM은 문장만 쓴다. 숫자를 모델에
        # 맡기면 틀려도 확인할 길이 없다.
        try:
            _nb_cached = get_digest_cache(insight_session, "__NEXT_BET__")
            if _nb_cached:
                trademark_sig["next_bet"] = json.loads(_nb_cached)
            else:
                from analytics.next_bet import build as _nb_build
                _nb_labels = {b: (BRAND_KO_NAMES.get(b)[0]
                                  if isinstance(BRAND_KO_NAMES.get(b), list) and BRAND_KO_NAMES.get(b)
                                  else (BRAND_KO_NAMES.get(b) or b)) for b in BRAND_KO_NAMES}
                _nb = _nb_build(insight_session,
                                reads=trademark_sig.get("reads_full") or {},
                                labels=_nb_labels)
                if _nb:
                    trademark_sig["next_bet"] = _nb
                    upsert_insight_cache(insight_session, "__NEXT_BET__",
                                         datetime.utcnow() - timedelta(days=1), datetime.utcnow(),
                                         {"summary": json.dumps(_nb, ensure_ascii=False),
                                          "top_act": None, "top_pct": 0, "high_pct": 0.0})
        except Exception as _e:
            logger.warning("다음 먹거리 생성 스킵: %s", _e)
        # 브리핑 탭(재설계) — 나라별 전략 해석·왜 잘나가나·브랜드 종합·주간 총평 생성/캐시
        try:
            _bf_to = datetime.utcnow().date().isoformat()
            _bf_from = (datetime.utcnow() - timedelta(days=7)).date().isoformat()
            def _bf_bko(b):
                v = BRAND_KO_NAMES.get(b)
                return (v[0] if isinstance(v, list) and v else (v or b))
            brief_strat = build_brief_strategy(insight_session, brief_records, brief_rp,
                                               export_growth, _bf_from, _bf_to, bko=_bf_bko)
            try:    # 발표→안착 매칭(브랜드당 1콜, BHIT| 캐시)
                from analytics.brief_strategy import build_launch_hits
                brief_hits = build_launch_hits(insight_session, brief_hit_cand,
                                               _bf_from, _bf_to, bko=_bf_bko)
            except Exception as _e:
                logger.warning("발표-안착 매칭 스킵: %s", _e)
                brief_hits = []
        except Exception as _e:
            logger.warning("브리핑 전략 생성 실패: %s", _e)
            brief_strat = {}
            brief_hits = []
            _bf_from = (datetime.utcnow() - timedelta(days=7)).date().isoformat()
            _bf_to = datetime.utcnow().date().isoformat()
        # 오래된 캐시행 정리(무한 증가 방지) — 리포트 생성 1회당 1 DELETE(경미).
        purge_old_insights(insight_session, keep_days=45)
        try:    # 슬랙봇 대화 로그도 함께 정리(기억은 유지, 원문 대화만 90일)
            from storage.repository import purge_bot_conversations
            purge_bot_conversations(insight_session, keep_days=90)
        except Exception:
            pass
    finally:
        insight_session.close()

    # 브리핑 피드 렌더(세션 불필요) — 총평+급성장시장+브랜드별 국가 공략(접힘/펼침)
    _bf_days_label = f"최근 7일({_bf_from[5:].replace('-', '.')}~{_bf_to[5:].replace('-', '.')})"
    brief_feed_html = _render_brief_feed(
        brief_records, rp=brief_rp, mkt=export_growth, strat_data=brief_strat,
        asof=brief_asof, monitored=brief_monitored, days_label=_bf_days_label,
        velocity=brief_velocity, social=brief_social, launch_hits=brief_hits)

    # 현재 기간 brand_insights (하위 호환용)
    brand_insights = period_data.get(days, {}).get("insights", {})

    # '지금 대응' 롤링 주간 피드 — 오늘의 대응항목을 날짜 달아 적재(중복 이벤트 스킵) →
    # 최근 7일치를 위로 쌓아 표시, 오래되면 자동 소멸. (편중은 피드 회전으로 자연 해소)
    try:
        _resp_items = []
        for _b in _parse_market_sections(dg_market or "")["respond"]:
            _clean, _ = _urgency_badge(_b)      # 시급 태그 제거한 본문
            _urg = ("높음" if "높음" in _b else "중간" if "중간" in _b
                    else "낮음" if "낮음" in _b else None)
            _resp_items.append({"brand": _detect_bullet_brand(_clean), "text": _clean,
                                "urgency": _urg})
        # 위쪽 session은 이미 닫혔다(6291줄 finally). 닫힌 세션에 쿼리하면
        # SQLAlchemy가 조용히 새 트랜잭션을 여는데, 그걸 닫을 finally는 이미
        # 지나간 뒤라 커넥션이 'idle in transaction'으로 남았다. 전용 세션을 쓴다.
        _rf_session = get_session()
        try:
            record_respond_items(_rf_session, _resp_items)
            purge_respond_feed(_rf_session, keep_days=21)
            respond_feed = get_respond_feed(_rf_session, days=7)
        finally:
            _rf_session.close()
    except Exception as _e:
        logger.warning("대응 피드 처리 실패: %s", _e)
        respond_feed = []

    chartjs_src  = _get_chartjs()
    html_content = _build_full_html(
        stats, high_articles, matrix, trend, distribution,
        brand_act, brand_high, brand_insights, chartjs_src, days,
        country_stats=country_stats,
        period_data=period_data,
        brand_radar=brand_radar,
        demand_tri=demand_tri,
        export_growth=export_growth,
        export_period=export_period,
        export_total_series=export_total_series,
        export_stacked=export_stacked,
        growth_story=growth_story,
        ingredient_trends=ingredient_trends,
        ingredient_intel=ingredient_intel,
        self_position=self_position,
        negative_signals=negative_signals,
        channel_moves=channel_moves,
        rank_trends=rank_trends,
        oliveyoung_movers=oliveyoung_movers,
        oliveyoung_flagship=oliveyoung_flagship,
        oliveyoung_reviews=oliveyoung_reviews,
        trademark_sig=trademark_sig,
        field_landscape=field_landscape,
        search_spikes=search_spikes,
        composite=composite,
        score_trend=score_trend,
        brand_candidates=brand_candidates_pending,
        brand_products=brand_products,
        brand_signals=brand_signals,
        brief_feed_html=brief_feed_html,
        all_companies=all_companies,
        quarterly_series=quarterly_series,
        scoreboard=scoreboard,
        upcoming=upcoming,
        dart_yoy=dart_yoy,
        stories=stories,
        category_battle=category_battle,
        market_countries=market_countries,
        briefing_archive=briefing_archive,
        momentum=market_momentum,
        market_text=period_data.get(days, {}).get("market", ""),
        digest={
            "stats": dg_stats, "cat": dg_cat, "high": dg_high,
            "expansion": (market_countries or {}).get("countries") or [],
            "market": dg_market,
            "ref_date": (datetime.utcnow() + timedelta(hours=9)).strftime("%-m/%-d")
                        if os.name != "nt" else (datetime.utcnow() + timedelta(hours=9)).strftime("%#m/%#d"),
        },
        respond_feed=respond_feed,
    )

    abs_path = os.path.abspath(output_path)
    with open(abs_path, "w", encoding="utf-8") as f:
        f.write(html_content)

    logger.info("보고서 생성 완료: %s (%.1f KB)", abs_path, len(html_content) / 1024)
    return abs_path


# 데이터 탐색 탭 — f-string 밖의 평문 상수로 둔다(CSS/JS 중괄호를 일일이 escape 하지 않으려고).
# 시장 탭 통합 국가 카드 — '뜨는 시장'과 '해외 진출 플레이북'을 한 카드로.
# 접힌 줄만으로 판단이 서도록 수출 성장률·경쟁 활동·진입 채널을 한 줄에 싣는다.
_MKC_STYLE = """<style>
#mkc .mk-tog{display:flex;flex-wrap:wrap;gap:6px;margin:0 0 14px}
#mkc .mk-tog button{background:rgba(255,255,255,.04);border:1px solid var(--baseline);color:var(--text-secondary);
  border-radius:var(--r-sm);padding:8px 15px;font-size:13.5px;font-weight:600;cursor:pointer;font-family:inherit}
#mkc .mk-tog button:hover{color:var(--text-primary);border-color:var(--baseline)}
#mkc .mk-tog button.on{background:color-mix(in srgb, var(--blue) 18%, transparent);border-color:color-mix(in srgb, var(--blue) 50%, transparent);color:var(--blue)}
#mkc .mk-list{border:1px solid var(--baseline);border-radius:var(--r-md);overflow:hidden}
#mkc .mrow{padding:14px 16px;cursor:pointer;border-bottom:1px solid color-mix(in srgb, var(--baseline) 55%, transparent);
  transition:background .12s}
#mkc .mrow:last-child{border-bottom:0}
#mkc .mrow:hover{background:color-mix(in srgb, var(--blue) 7%, transparent)}
#mkc .mhead{display:grid;grid-template-columns:18px 128px 108px 1fr;align-items:center;gap:14px}
#mkc .tri{color:var(--text-muted);font-size:13px;transition:transform .15s;display:inline-block}
#mkc .tri.op{transform:rotate(90deg);color:var(--warning)}
#mkc .mname{font-size:17px;font-weight:800;color:var(--text-primary)}
#mkc .myoy{font-size:16px;font-weight:800;font-variant-numeric:tabular-nums;text-align:right}
#mkc .up{color:var(--good)} #mkc .dn{color:var(--critical)} #mkc .na{color:var(--text-muted);font-weight:600;font-size:13px}
#mkc .mmeta{font-size:13.5px;color:var(--text-secondary);display:flex;flex-wrap:wrap;gap:0 16px;align-items:baseline}
#mkc .mmeta b{color:var(--text-primary);font-weight:700;font-variant-numeric:tabular-nums}
#mkc .mbl{color:var(--text-primary);font-weight:600}
#mkc .mchip{display:inline-block;font-size:12.5px;color:var(--blue);background:color-mix(in srgb, var(--blue) 12%, transparent);
  border:1px solid color-mix(in srgb, var(--blue) 26%, transparent);border-radius:var(--r-sm);padding:2px 8px;margin:0 5px 0 0}
#mkc .mexp{display:none;padding:2px 16px 18px 50px;background:var(--surface-1);
  border-bottom:1px solid color-mix(in srgb, var(--baseline) 55%, transparent)}
#mkc .mexp.op{display:block}
#mkc .mitem{padding:11px 0;border-top:1px solid color-mix(in srgb, var(--baseline) 50%, transparent);font-size:14.5px;line-height:1.6}
#mkc .mitem:first-child{border-top:0}
#mkc .mbrand{font-weight:800;color:var(--text-primary);margin-right:9px;font-size:15px}
#mkc .mact{font-size:12px;font-weight:700;color:var(--warning);background:color-mix(in srgb, var(--warning) 12%, transparent);
  border-radius:var(--r-sm);padding:2px 8px;margin-right:8px}
#mkc .mch{font-size:12.5px;color:var(--blue);margin-right:8px}
#mkc .mitem a{color:var(--text-primary);text-decoration:none}
#mkc .mitem a:hover{color:var(--blue);text-decoration:underline}
#mkc .mnone{padding:16px;color:var(--text-muted);font-size:14px}
#mkc .mk-note{font-size:12.5px;color:var(--text-muted);margin-top:11px;line-height:1.75}
#mkc .mk-note b{color:var(--text-secondary)}
</style>"""


def _render_market_countries(data: dict, limit: int = 18) -> str:
    """국가 하나에 수출 성장·진입 채널·경쟁사 무브를 모아 접기/펼치기로 보여준다."""
    countries = (data or {}).get("countries") or []
    if not countries:
        return '<p class="no-data">시장 데이터 축적 중(관세청 수출 + 경쟁사 활동 기사)</p>'
    payload = [{
        "cc": c["cc"], "n": c["name"],
        "y": c["yoy_pct"], "e": c["exp_musd"],
        "m": c["moves"], "b": c["brand_count"],
        "ch": c["channels"][:4], "bl": c.get("brands") or [],
        "it": [{"b": i.get("brand") or "", "a": (i.get("activity_type") or "").replace("_", " "),
                "c": i.get("channel") or "", "t": (i.get("title") or "")[:120],
                "u": i.get("url") or ""} for i in c["items"]],
    } for c in countries[:limit]]
    js = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    n_exp = sum(1 for c in countries[:limit] if c["yoy_pct"] is not None)
    return (_MKC_STYLE + f'''
    <div class="section" id="mkc">
      <div class="section-title">🌏 시장별 현황 <span class="section-sub">
        수출 성장률(관세청)과 그 시장에서 경쟁사가 한 일(진입 채널·뉴스)을 한 곳에서 —
        상위 {len(payload)}개국 중 수출 통계 보유 {n_exp}개국 · 줄을 누르면 상세</span></div>
      <div class="mk-tog">
        <button id="mk-y" class="on" onclick="mkSort('y')">수출 성장률순</button>
        <button id="mk-m" onclick="mkSort('m')">경쟁사 활동 많은 순</button>
        <button id="mk-b" onclick="mkSort('b')">진입 브랜드 많은 순</button>
      </div>
      <div class="mk-list" id="mk-list"></div>
      <p class="mk-note">수출 성장률은 <b>관세청 화장품(HS 3304) 최근 3개월 누적</b>을 전년 같은 기간과 비교한 값이다.
        수출 통계가 없는 국가는 <b>—</b>로 두고 경쟁사 활동만 보여준다.<br>
        진입 채널은 기사에 적힌 리테일러를 모은 것이라 <b>그 시장의 전부는 아니다</b> — 경쟁사가 쓴 경로의 표본으로 읽어야 한다.
        국내(KR)는 해외 진출 관점이 아니므로 제외했다.</p>
    </div>
    <script>
    var MKC={js}, MK_SORT='y';
    function mkEsc(s){{ return String(s==null?'':s)
      .replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;')
      .replace(/"/g,'&quot;').replace(/'/g,'&#39;'); }}
    function mkTg(i){{ var e=document.getElementById('mke'+i), t=document.getElementById('mkt'+i);
      if(e){{ e.classList.toggle('op'); t.classList.toggle('op'); }} }}
    function mkSort(k){{ MK_SORT=k;
      ['y','m','b'].forEach(function(x){{ document.getElementById('mk-'+x).className=(x===k)?'on':''; }});
      mkRender(); }}
    function mkRender(){{
      var list=MKC.slice().sort(function(a,b){{
        // 수출 통계가 없는 국가는 성장률 정렬에서 맨 뒤로(0%로 오해하면 안 된다)
        if(MK_SORT==='y'){{
          var av=(a.y===null||a.y===undefined)?-1e9:a.y, bv=(b.y===null||b.y===undefined)?-1e9:b.y;
          return bv-av; }}
        return (b[MK_SORT]||0)-(a[MK_SORT]||0); }});
      document.getElementById('mk-list').innerHTML=list.map(function(c,i){{
        var yo = (c.y===null||c.y===undefined) ? '<span class="na">수출 —</span>'
               : '<span class="'+(c.y>=0?'up':'dn')+'">'+(c.y>=0?'+':'')+Math.round(c.y)+'%</span>';
        var chips=(c.ch||[]).map(function(x){{ return '<span class="mchip">'+mkEsc(x)+'</span>'; }}).join('');
        // 접힌 줄에서 '누가 · 어디로' 들어갔는지가 한 번에 읽히게 브랜드와 채널을 같이 보여준다
        var bl=(c.bl||[]).map(mkEsc).join(', ');
        var meta='<span>활동 <b>'+(c.m||0)+'</b>건</span>'
               + (bl?'<span class="mbl">'+bl+(c.b>(c.bl||[]).length?' 외 '+(c.b-(c.bl||[]).length):'')+'</span>':'')
               + (chips?'<span>'+chips+'</span>':'');
        var items=(c.it||[]).map(function(t){{
          var a=t.u?('<a href="'+mkEsc(t.u)+'" target="_blank" rel="noopener">'+mkEsc(t.t)+'</a>')
                   :mkEsc(t.t);
          return '<div class="mitem"><span class="mbrand">'+mkEsc(t.b)+'</span>'
               + (t.a?'<span class="mact">'+mkEsc(t.a)+'</span>':'')
               + (t.c?'<span class="mch">'+mkEsc(t.c)+'</span>':'')+a+'</div>'; }}).join('')
          || '<div class="mnone">이 시장에서 잡힌 경쟁사 활동 기사가 아직 없다.</div>';
        return '<div class="mrow" onclick="mkTg('+i+')"><div class="mhead">'
             + '<span class="tri" id="mkt'+i+'">▸</span>'
             + '<span class="mname">'+mkEsc(c.n)+'</span>'
             + '<span class="myoy">'+yo+'</span>'
             + '<span class="mmeta">'+meta+'</span></div></div>'
             + '<div class="mexp" id="mke'+i+'">'+items+'</div>'; }}).join('');
    }}
    mkRender();
    </script>''')


_DX_STYLE = """<style>
#dx .dx-cards{display:grid;grid-template-columns:repeat(auto-fill,minmax(168px,1fr));gap:10px;margin:0 0 16px}
#dx .dx-card{background:var(--surface-1);border:1px solid var(--baseline);border-radius:var(--r-md);padding:12px 14px;cursor:pointer;
  transition:border-color .12s,background .12s}
#dx .dx-card:hover{border-color:var(--baseline);background:var(--surface-2)}
#dx .dx-card.on{border-color:color-mix(in srgb, var(--blue) 65%, transparent);background:color-mix(in srgb, var(--blue) 12%, transparent)}
#dx .dx-card .n{font-size:14.5px;font-weight:700;color:var(--text-primary)}
#dx .dx-card.on .n{color:var(--blue)}
#dx .dx-card .c{font-size:17px;font-weight:700;color:var(--text-primary);font-variant-numeric:tabular-nums;margin-top:6px}
#dx .dx-card .s{font-size:11.5px;color:var(--text-muted);margin-top:3px}
#dx .dx-bar{display:flex;flex-wrap:wrap;gap:9px;align-items:center;margin:0 0 12px}
#dx .dx-bar label{font-size:13px;color:var(--text-secondary);display:flex;align-items:center;gap:6px}
#dx input[type=date],#dx select.dx-f{background:var(--surface-1);border:1px solid var(--baseline);border-radius:var(--r-sm);
  color:var(--text-primary);padding:7px 11px;font-size:13.5px;font-family:inherit}
#dx select.dx-f{min-width:150px;max-width:220px;cursor:pointer}
#dx #dx-datewrap{display:inline-flex;gap:9px;align-items:center;flex-wrap:wrap}
#dx .dx-warn{color:var(--warning);font-size:12.5px}
#dx input[type=date]::-webkit-calendar-picker-indicator{filter:invert(.7)}
#dx .dx-quick{display:flex;gap:5px}
#dx .dx-quick button{background:rgba(255,255,255,.04);border:1px solid var(--baseline);color:var(--text-secondary);border-radius:var(--r-sm);
  padding:6px 11px;font-size:12.5px;cursor:pointer;font-family:inherit}
#dx .dx-quick button:hover{color:var(--blue);border-color:var(--baseline)}
#dx .dx-go,#dx .dx-csv{border-radius:var(--r-sm);padding:7px 16px;font-size:13.5px;font-weight:700;cursor:pointer;
  font-family:inherit;border:1px solid}
#dx .dx-go{background:color-mix(in srgb, var(--blue) 20%, transparent);border-color:color-mix(in srgb, var(--blue) 55%, transparent);color:var(--blue)}
#dx .dx-csv{background:color-mix(in srgb, var(--good) 12%, transparent);border-color:color-mix(in srgb, var(--good) 42%, transparent);color:var(--good);white-space:nowrap}
#dx .dx-csv #dx-csvspan{font-weight:500;opacity:.8;font-variant-numeric:tabular-nums}
#dx .dx-bodychk{margin-left:auto;font-size:13px;color:var(--text-secondary);display:flex;align-items:center;gap:6px;cursor:pointer}
#dx .dx-bodychk input{accent-color:var(--good);cursor:pointer}
#dx .dx-go:hover{background:color-mix(in srgb, var(--blue) 32%, transparent)}
#dx .dx-csv:hover{background:color-mix(in srgb, var(--good) 22%, transparent)}
#dx .dx-meta{font-size:13px;color:var(--text-secondary);margin:0 0 8px}
#dx .dx-wrap{max-height:620px;overflow:auto;border:1px solid var(--baseline);border-radius:var(--r-md)}
#dx table{border-collapse:collapse;width:100%;font-size:14px}
#dx thead th{position:sticky;top:0;z-index:2;background:var(--surface-2);color:var(--text-secondary);font-size:12.5px;font-weight:700;
  padding:10px 12px;text-align:left;border-bottom:2px solid var(--baseline);white-space:nowrap}
#dx tbody td{padding:9px 12px;border-bottom:1px solid color-mix(in srgb, var(--baseline) 55%, transparent);color:var(--text-primary);
  vertical-align:top;max-width:420px}
#dx tbody tr:nth-child(even){background:rgba(255,255,255,.018)}
#dx tbody tr:hover{background:color-mix(in srgb, var(--blue) 9%, transparent)}
#dx tbody td.num{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
#dx tbody td a{color:var(--blue);text-decoration:none}
#dx tbody td a:hover{text-decoration:underline}
#dx .dx-page{display:flex;gap:8px;align-items:center;justify-content:center;padding:12px;font-size:13px;color:var(--text-secondary)}
#dx .dx-page button{background:rgba(255,255,255,.04);border:1px solid var(--baseline);color:var(--text-secondary);border-radius:var(--r-sm);
  padding:6px 14px;font-size:13px;cursor:pointer;font-family:inherit}
#dx .dx-page button:hover:not(:disabled){color:var(--blue);border-color:var(--baseline)}
#dx .dx-page button:disabled{opacity:.35;cursor:default}
#dx .dx-note{font-size:12.5px;color:var(--text-muted);margin-top:10px;line-height:1.75}
#dx .dx-note b{color:var(--text-secondary)}
</style>"""


_DX_SCRIPT = """<script>
var DX_DS='news', DX_OFF=0, DX_LIMIT=200, DX_TOTAL=0, DX_LABEL='', DX_SPEC={};

function dxEsc(s){ return String(s==null?'':s)
  .replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;')
  .replace(/"/g,'&quot;').replace(/'/g,'&#39;'); }

function dxCards(){
  fetch('/api/explore/summary').then(function(r){ return r.json(); }).then(function(d){
    var el=document.getElementById('dx-cards');
    (d.datasets||[]).forEach(function(x){ DX_SPEC[x.key]=x; });
    el.innerHTML=(d.datasets||[]).map(function(x){
      var span = x.from ? (x.from.slice(2)+' ~ '+x.to.slice(2)) : '기간 없음';
      return '<div class="dx-card'+(x.key===DX_DS?' on':'')+'" data-k="'+dxEsc(x.key)+'">'+
             '<div class="n">'+dxEsc(x.label)+'</div>'+
             '<div class="c">'+(x.count||0).toLocaleString()+'</div>'+
             '<div class="s">'+span+'</div></div>';
    }).join('');
    // onclick 속성에 값을 끼워넣지 않고 이벤트로 붙인다(값이 코드가 될 여지를 없앤다)
    el.querySelectorAll('.dx-card').forEach(function(c){
      c.addEventListener('click', function(){ dxPick(c.dataset.k); });
    });
    dxSyncFilters();
    dxLoad(0);
  }).catch(function(){
    // 래치를 풀어야 탭을 다시 눌렀을 때 재시도된다. 안 풀면 새로고침 전까지 빈 화면이다.
    DX_INIT=false;
    document.getElementById('dx-meta').innerHTML=
      '적재 현황을 불러오지 못했습니다. <b>데이터 탭을 다시 눌러</b> 재시도하세요.';
  });
}

// 이 데이터셋에 없는 필터는 감춘다 — 걸어도 무시되는 칸을 보여주면
// 전체 결과를 필터 결과로 오독한다(재무에 '2099년' 걸어도 46,719건이 그대로 떴다)
function dxSyncFilters(){
  var sp=DX_SPEC[DX_DS]||{};
  var dw=document.getElementById('dx-datewrap');
  if(dw) dw.style.display = sp.has_date ? '' : 'none';
  // 본문 열은 뉴스에만 있다 — 없는 데이터셋에서 켤 수 있으면 켜도 안 나오는 칸이 된다
  var bc=document.getElementById('dx-bodychk');
  if(bc) bc.hidden = !sp.has_body;
  dxCsvLabel();
  [['dx-brand','brands','브랜드'],['dx-country','countries','국가']].forEach(function(t){
    var sel=document.getElementById(t[0]), vals=sp[t[1]]||[];
    if(!sel) return;
    sel.style.display = vals.length ? '' : 'none';
    var keep=sel.value;
    sel.innerHTML='<option value="">'+t[2]+' 전체</option>'+vals.map(function(v){
      return '<option value="'+dxEsc(v)+'">'+dxEsc(v)+'</option>'; }).join('');
    if(vals.indexOf(keep)>=0) sel.value=keep;
  });
}

function dxPick(k){
  DX_DS=k;
  document.querySelectorAll('#dx .dx-card').forEach(function(c){ c.classList.toggle('on', c.dataset.k===k); });
  dxSyncFilters();
  dxLoad(0);
}

function dxSpan(days){
  var f=document.getElementById('dx-from'), t=document.getElementById('dx-to');
  if(!days){ f.value=''; t.value=''; dxCsvLabel(); dxLoad(0); return; }
  // toISOString()은 UTC라 한국 오전 9시 이전에는 하루 전 날짜가 나온다.
  // 사용자가 보는 '오늘'과 어긋나면 당일 수집분이 통째로 빠진다 → 현지 날짜로 만든다.
  var iso=function(d){
    return d.getFullYear()+'-'+String(d.getMonth()+1).padStart(2,'0')+'-'+String(d.getDate()).padStart(2,'0'); };
  var to=new Date(), from=new Date(to.getTime()-(days-1)*86400000);
  f.value=iso(from); t.value=iso(to); dxCsvLabel(); dxLoad(0);
}

function dxParams(){
  var p=new URLSearchParams({dataset:DX_DS});
  var v;
  if((v=document.getElementById('dx-from').value)) p.set('from', v);
  if((v=document.getElementById('dx-to').value)) p.set('to', v);
  if((v=document.getElementById('dx-brand').value.trim())) p.set('brand', v);
  if((v=document.getElementById('dx-country').value.trim())) p.set('country', v);
  return p;
}

function dxLoad(off){
  DX_OFF=off||0;
  var meta=document.getElementById('dx-meta');
  meta.textContent='불러오는 중…';
  var p=dxParams(); p.set('limit', DX_LIMIT); p.set('offset', DX_OFF);
  fetch('/api/explore?'+p.toString()).then(function(r){ return r.json(); }).then(function(d){
    if(d.error){ meta.textContent='오류: '+d.error; return; }
    DX_TOTAL=d.total||0; DX_LABEL=d.label||'';
    document.getElementById('dx-head').innerHTML =
      '<tr>'+(d.cols||[]).map(function(c){ return '<th>'+dxEsc(c)+'</th>'; }).join('')+'</tr>';
    document.getElementById('dx-body').innerHTML=(d.rows||[]).map(function(row){
      return '<tr>'+row.map(function(v){
        var s=String(v==null?'':v);
        // 링크 칸은 눌러서 원문으로 갈 수 있게, 숫자 칸은 오른쪽 정렬로
        if(/^https?:\\/\\//.test(s)) return '<td><a href="'+dxEsc(s)+'" target="_blank" rel="noopener">원문 →</a></td>';
        // 음수도 숫자다. 앞자리 '-'를 배제하면 같은 금액 열에서 적자만 좌측으로 떨어져
        // 자릿수가 어긋난다(재무 1쪽 200행 중 42칸). 날짜(2026-09-17)는 Number()가 NaN이라 걸러진다.
        var num = s!=='' && s.trim()!=='' && !isNaN(Number(s));
        return '<td'+(num?' class="num"':'')+'>'+dxEsc(s)+'</td>';
      }).join('')+'</tr>';
    }).join('');
    var shown=(d.rows||[]).length;
    // 적용되지 않은 필터는 반드시 알린다 — 조용히 무시되면 전체를 필터 결과로 읽는다
    var ig=(d.ignored||[]).length
      ? ' <span class="dx-warn">※ 이 데이터에는 '+dxEsc((d.ignored||[]).join('·'))+' 구분이 없어 해당 조건은 적용되지 않았습니다</span>' : '';
    meta.innerHTML = (shown
      ? '<b>'+dxEsc(DX_LABEL)+'</b> — 조건에 맞는 '+DX_TOTAL.toLocaleString()+'건 중 '+
        (DX_OFF+1).toLocaleString()+'~'+(DX_OFF+shown).toLocaleString()+'번째 표시'
      : '<b>'+dxEsc(DX_LABEL)+'</b> — 조건에 맞는 데이터가 없습니다. 기간이나 필터를 넓혀보세요.') + ig;
    dxPager(shown);
  }).catch(function(){ meta.textContent='조회에 실패했습니다. 잠시 후 다시 시도해 주세요.'; });
}

function dxPager(shown){
  var pg=document.getElementById('dx-page');
  if(!DX_TOTAL){ pg.innerHTML=''; return; }   // 결과 0건에 '1쪽 중 0쪽'은 없는 상태다
  var last=Math.ceil(DX_TOTAL/DX_LIMIT);
  // 필터가 바뀌어 total이 줄면 offset이 남아 '3 / 2 쪽'이 될 수 있어 상한으로 묶는다
  var cur=Math.min(Math.floor(DX_OFF/DX_LIMIT)+1, last);
  var hasPrev=DX_OFF>0, hasNext=(DX_OFF+shown)<DX_TOTAL;
  pg.innerHTML =
    '<button onclick="dxLoad(Math.max(0,DX_OFF-DX_LIMIT))"'+(hasPrev?'':' disabled')+'>← 이전</button>'+
    '<span>'+cur+' / '+last+' 쪽</span>'+
    '<button onclick="dxLoad(DX_OFF+DX_LIMIT)"'+(hasNext?'':' disabled')+'>다음 →</button>';
}

// 받기 직전에 어떤 기간이 담기는지 버튼에 그대로 보여준다 — 화면의 기간이
// 내려받기에도 걸린다는 걸 눌러보기 전에 알 수 있게.
function dxCsvLabel(){
  var el=document.getElementById('dx-csvspan');
  if(!el) return;
  var sp=DX_SPEC[DX_DS]||{};
  if(!sp.has_date){ el.textContent=''; return; }
  var f=(document.getElementById('dx-from')||{}).value||'';
  var t=(document.getElementById('dx-to')||{}).value||'';
  el.textContent = (f||t) ? ' · '+(f||'처음')+'~'+(t||'지금') : ' · 전체 기간';
}

// CSV는 대량 추출이라 관리자만 — 잠겨 있으면 여기서 바로 비밀번호를 받는다
function dxCsv(){
  var cb=document.getElementById('dx-withbody');
  var wb=(cb && !cb.disabled && cb.checked && !document.getElementById('dx-bodychk').hidden) ? '&body=1' : '';
  var go=function(){ window.location.href='/api/explore/csv?'+dxParams().toString()+wb; };
  adminLogin(go);   // 쿠키가 이미 있으면 바로 내려받고, 없으면 비밀번호를 묻는다
}

// 탭을 처음 열 때만 불러온다 — 대시보드 첫 로딩을 무겁게 만들지 않으려고
var DX_INIT=false;
function dxInit(){ if(DX_INIT) return; DX_INIT=true; dxCards(); }
['dx-brand','dx-country','dx-from','dx-to'].forEach(function(id){
  var el=document.getElementById(id);
  if(el) el.addEventListener('change', function(){ dxCsvLabel(); dxLoad(0); });
});
</script>"""


_ALLCO_STYLE = """<style>
/* 올해 예상(컨센서스) 열 — DART 주황 두 칸과 구분되게 푸른 계열로.
   헤더는 sticky라 **반투명이면 안 된다** — 스크롤한 행이 헤더를 뚫고 비쳐
   글자가 겹쳐 보인다(DART 열이 th만 불투명 #1b2440인 것도 같은 이유). */
#allco td.ac-ecol{background:color-mix(in srgb, var(--blue) 7%, transparent)}
#allco th.ac-ecol{background:var(--surface-3);color:var(--blue)}
#allco td.ac-ecol{border-left:1px solid color-mix(in srgb, var(--blue) 22%, transparent)}
#allco .ac-none{color:var(--text-muted);font-size:12.5px}
#allco .ac-csv{margin-left:auto;background:color-mix(in srgb, var(--good) 12%, transparent);border:1px solid color-mix(in srgb, var(--good) 42%, transparent);
  color:var(--good);border-radius:var(--r-sm);padding:7px 16px;font-size:13.5px;font-weight:700;
  font-family:inherit;cursor:pointer;white-space:nowrap}
#allco .ac-csv:hover{background:color-mix(in srgb, var(--good) 22%, transparent)}
/* 분기 추이 펼치기 */
#allco button.ac-x{margin-left:8px;background:transparent;border:1px solid var(--baseline);border-radius:var(--r-sm);
  color:var(--text-muted);font-size:11px;font-family:inherit;padding:1px 6px;cursor:pointer;vertical-align:middle}
#allco button.ac-x:hover{border-color:var(--blue);color:var(--text-primary)}
#allco tr.ac-qrow td{background:var(--surface-1);padding:14px 18px}
#allco .acq-h{font-size:13px;font-weight:700;color:var(--text-primary);margin:0 0 12px}
#allco .acq-h span{font-weight:400;color:var(--text-muted);font-size:11.5px;margin-left:8px}
#allco .acq-bars{display:flex;gap:14px;align-items:flex-end}
#allco .acq-i{display:flex;flex-direction:column;align-items:center;gap:5px;min-width:56px}
#allco .acq-v{font-size:12px;color:var(--text-primary);font-variant-numeric:tabular-nums}
#allco .acq-b{width:100%;background:linear-gradient(180deg,var(--blue),var(--blue));border-radius:3px 3px 0 0}
#allco .acq-i.est .acq-b{background:repeating-linear-gradient(135deg,var(--blue),var(--blue) 4px,var(--baseline) 4px,var(--baseline) 8px)}
#allco .acq-i.est .acq-v{color:var(--text-muted)}
#allco .acq-l{font-size:11px;color:var(--text-muted);font-variant-numeric:tabular-nums;text-align:center}
#allco .acq-l i{display:block;font-style:normal;font-size:10px;color:var(--text-muted)}
/* 열이 9개라 page-body(1500px) 안에서는 가로 스크롤바가 생긴다. 이 표만 좌우로
   내밀어 한 화면에 담는다. 화면이 좁아지면 내밀기를 거둬 넘치지 않게 한다. */
#allco{margin-left:-120px;margin-right:-120px}
@media (max-width:1790px){#allco{margin-left:0;margin-right:0}}
#allco .ac-bar{display:flex;flex-wrap:wrap;gap:10px;align-items:center;margin:0 0 12px}
#allco input.ac-q{flex:1;min-width:200px;background:var(--surface-1);border:1px solid var(--baseline);border-radius:var(--r-sm);
  color:var(--text-primary);padding:7px 12px;font-size:14px;font-family:inherit}
#allco .ac-tog{display:flex;gap:6px}
#allco .ac-tog button{background:rgba(255,255,255,.04);border:1px solid var(--baseline);color:var(--text-secondary);
  border-radius:var(--r-sm);padding:6px 14px;font-size:13px;font-weight:600;cursor:pointer;font-family:inherit}
#allco .ac-tog button.on{background:color-mix(in srgb, var(--blue) 18%, transparent);border-color:color-mix(in srgb, var(--blue) 50%, transparent);color:var(--blue)}
#allco .ac-meta{font-size:13px;color:var(--text-secondary);margin-left:auto}
#allco .ac-unit{display:inline-block;font-size:12.5px;color:var(--warning);background:color-mix(in srgb, var(--warning) 12%, transparent);
  border:1px solid color-mix(in srgb, var(--warning) 28%, transparent);border-radius:var(--r-sm);padding:3px 10px;margin:0 0 10px}
/* 600px면 24개 회사 중 대여섯 줄만 보여 계속 스크롤해야 한다. 화면 높이에
   맞춰 늘리되(최대 80vh) 너무 짧아지지 않게 하한을 둔다. */
#allco .ac-wrap{max-height:min(80vh,900px);min-height:420px;overflow:auto;
  border:1px solid var(--baseline);border-radius:var(--r-md)}
#allco table{border-collapse:collapse;width:100%;font-size:15px}
#allco thead th{position:sticky;top:0;z-index:2;background:var(--surface-2);color:var(--text-secondary);font-size:13px;font-weight:700;
  padding:11px 9px;text-align:right;border-bottom:2px solid var(--baseline);white-space:nowrap;cursor:pointer;
  vertical-align:bottom}
#allco thead th:hover{color:var(--text-primary)}
#allco thead th:first-child,#allco thead th:nth-child(2){text-align:left}
/* 열이 9개라 좁은 화면에선 가로 스크롤을 없앨 수 없다. 대신 브랜드·회사 열을
   고정해 옆으로 밀어도 '어느 회사 줄인지'가 남게 한다. */
#allco tbody td:first-child{position:sticky;left:0;z-index:1;background:var(--surface-1)}
#allco tbody tr:nth-child(even) td:first-child{background:var(--surface-2)}
#allco tbody tr:hover td:first-child{background:var(--surface-3)}
#allco thead th:first-child{position:sticky;left:0;z-index:3;background:var(--surface-2)}
#allco tbody td:first-child,#allco thead th:first-child{box-shadow:1px 0 0 color-mix(in srgb, var(--baseline) 90%, transparent)}
/* 분기 펼침 행은 colspan 한 칸이라 위 규칙에 걸리면 패널 전체가 왼쪽에 붙어버린다 */
#allco tbody tr.ac-qrow td{position:static;box-shadow:none}
#allco tbody td{padding:11px 9px;border-bottom:1px solid color-mix(in srgb, var(--baseline) 55%, transparent);text-align:right;
  font-variant-numeric:tabular-nums;color:var(--text-primary);white-space:nowrap;letter-spacing:.2px}
#allco tbody tr:nth-child(even){background:rgba(255,255,255,.018)}
#allco tbody td:first-child{text-align:left;color:var(--text-primary);font-weight:700;font-size:15px}
/* 업종명이 '그 외 기타 분류 안 된 화학제품 제조업'처럼 길어 폭을 크게 먹는다.
   잘라서 고정폭으로 두되, 마우스를 올리면 전체가 보이게 title을 단다. */
#allco tbody td:nth-child(2){text-align:left;color:var(--text-muted);font-size:12.5px;
  max-width:170px;overflow:hidden;text-overflow:ellipsis}
#allco thead th:nth-child(2){max-width:170px}
#allco tbody tr:hover{background:color-mix(in srgb, var(--blue) 10%, transparent)}
/* 최신 연도 매출 = 표를 훑을 때 기준이 되는 값이라 흰색으로 세워둔다 */
#allco .ac-lead{color:var(--text-primary);font-weight:700}
#allco .yoy-up{color:var(--good);font-weight:700;font-size:15.5px}
#allco .yoy-dn{color:var(--critical);font-weight:700;font-size:15.5px}
/* 부제목이 길면(‘억원 (전년비) · 증권사 컨센서스’) th의 nowrap 때문에 줄바꿈을
   못 하고 왼쪽 칸 위로 넘쳐 글자가 겹친다. 여기서만 줄바꿈을 허용한다. */
#allco .ac-sub{display:block;font-size:12px;color:var(--text-muted);font-weight:400;margin-top:3px;
  white-space:normal;line-height:1.35;max-width:150px;margin-left:auto}
#allco thead th:first-child .ac-sub,#allco thead th:nth-child(2) .ac-sub{margin-left:0}
#allco .ac-brand{display:block;font-size:12.5px;color:var(--blue);font-weight:500;margin-top:4px;
  max-width:300px;white-space:normal;line-height:1.45}
#allco .ac-mon{font-size:15.5px;font-weight:700;color:var(--text-primary)}
#allco .ac-co{font-size:12.5px;color:var(--text-muted);font-weight:500;margin-left:7px}
#allco .ac-tag{display:inline-block;font-size:10.5px;font-weight:700;padding:1px 6px;
  border-radius:var(--r-sm);margin-left:5px;vertical-align:middle}
#allco .ac-listed{background:color-mix(in srgb, var(--good) 14%, transparent);color:var(--good)}
#allco .ac-single{background:color-mix(in srgb, var(--blue) 16%, transparent);color:var(--blue)}
#allco .ac-whole{background:rgba(255,255,255,.06);color:var(--text-muted)}
#allco .ac-pct{font-size:11.5px;color:var(--text-muted);font-weight:400}
#allco thead th .ac-sub{color:var(--text-muted);font-weight:600;font-size:11.5px}
#allco td.ac-dcol{background:color-mix(in srgb, var(--warning) 6%, transparent)}
#allco th.ac-dcol{background:var(--surface-3);color:var(--warning)}
#allco .ac-more{text-align:center;padding:12px;color:var(--text-secondary);font-size:13.5px;cursor:pointer;font-weight:600}
#allco .ac-more:hover{color:var(--blue)}
#allco .ac-note{font-size:12.5px;color:var(--text-muted);margin-top:10px;line-height:1.75}
#allco .ac-note b{color:var(--text-secondary)}
</style>"""



def _period_entry(v: dict, _esc_s, growth_story=None, composite=None) -> dict:
    """기간 하나를 JS가 쓰는 형태로 변환 — HTML 내장분과 /api/period-preset이 공유한다.

    두 곳이 각자 dict를 만들면 화면과 API의 형태가 조용히 어긋난다.
    """
    return {
            "kpi": {
                "total":     v["kpi"]["total"],
                "high":      v["kpi"]["high"],
                "brands":    v["kpi"]["brands"],
                "countries": v["kpi"]["countries"],
                "prev_total":     v["kpi"].get("prev_total", 0),
                "prev_high":      v["kpi"].get("prev_high", 0),
                "prev_brands":    v["kpi"].get("prev_brands", 0),
                "prev_countries": v["kpi"].get("prev_countries", 0),
                "spark":          v["kpi"].get("spark", []),
            },
            "articles":      v["articles"],
            "country_stats": v["country_stats"],
            "market":        _esc_s(v.get("market", "")),
            "synth_html":    _render_synth(
                {"total": v["kpi"]["total"], "high": v["kpi"]["high"],
                 "brands_active": v["kpi"]["brands"], "countries_active": v["kpi"]["countries"]},
                v.get("market", ""), growth_story or {}, composite or []),
            "insights": {
                brand: {
                    "top_act":       _esc_s(ins["top_act"]),
                    "top_pct":       ins["top_pct"],
                    "high_pct":      ins["high_pct"],
                    "strategy":      _esc_s(ins["strategy"]),
                    "top_countries": ins["top_countries"],
                    "key_articles":  [
                        {
                            "imp":      a.get("imp", "low"),
                            "date":     a.get("date", ""),
                            "act":      _esc_s(a.get("act", "")),
                            "title_ko": _esc_s(a.get("title_ko", "")),
                            "url":      a.get("url", ""),
                        }
                        for a in ins.get("key_articles", [])
                    ],
                }
                for brand, ins in v.get("insights", {}).items()
            },
    }

def _strip_bullet(t: str) -> str:
    """불릿 기호만 떼고 마크다운 강조는 텍스트로 되돌린다.

    lstrip("-•*·∙◦ ")은 문자 집합이라 '- **제목** — 본문'에서 **여는 `**`까지 먹고**
    닫는 `**`를 남긴다. 렌더러가 마크다운을 변환하지 않으므로 '제목** — 본문'이
    그대로 화면에 나갔다(실측: 최근 움직임 불릿 125개 중 63개).
    """
    import re as _re
    t = (t or "").strip()
    t = _re.sub(r"^[-•·∙◦]\s*", "", t)          # 불릿 기호 하나만
    t = _re.sub(r"\*\*(.+?)\*\*", r"\1", t)    # **강조** → 강조
    t = _re.sub(r"(?<!\*)\*(?!\*)(.+?)(?<!\*)\*(?!\*)", r"\1", t)   # *강조* → 강조
    return t.replace("**", "").strip()


def _render_all_companies(data: dict, dart: dict = None, _payload_only: bool = False,
                          qseries: dict = None):
    """NICE 전체 기업 재무 표 — 화장품업 기본 + 전체 전환, 검색·정렬, DART 최신 YoY 결합.

    단위 주의: nice_financials.amount는 **천원** 단위다(포스코인터내셔널 2.7e10 = 27조).
    화면은 억원으로 환산(÷100,000). DART(competitor_financials)는 **원** 단위(÷1e8).
    """
    rows = (data or {}).get("rows") or []
    years = (data or {}).get("years") or []
    if not rows:
        return [] if _payload_only else ""
    dart = dart or {}
    # DART는 브랜드 키 → 회사명으로 붙인다(기획팀은 회사명으로 봄).
    # NICE는 '(주)아모레퍼시픽', DART는 '아모레퍼시픽'처럼 법인 접두/접미가 달라
    # 정규화(법인격·공백·괄호 제거) 후 매칭해야 붙는다.
    def _norm_co(n):
        import re as _re
        t = _re.sub(r"\(주\)|\(유\)|㈜|㈐|주식회사|유한회사|_", "", n or "")
        return _re.sub(r"\s+", "", t).lower()

    dart_by_corp = {}
    for b, v in dart.items():
        if v.get("corp"):
            dart_by_corp.setdefault(_norm_co(v["corp"]), v)

    # 분기 시계열(과거 DART 확정 + 앞으로 네이버 추정)도 회사명으로 붙인다.
    qs_by_corp = {}
    for b, v in (qseries or {}).items():
        if v.get("corp"):
            qs_by_corp.setdefault(_norm_co(v["corp"]), v)

    # 정규화가 서로 다른 회사를 같은 키로 뭉갤 수 있다('(주)레토' vs '레토(주)' 등 10건).
    # 그런 키에 DART 회사가 걸리면 두 회사 모두에 같은 실적이 붙어버린다 — 조용히 틀리느니
    # 붙이지 않고 로그를 남긴다. 상장사가 늘어 충돌이 실제로 생기는 날을 대비한 안전장치.
    _collide: dict = {}
    for r in rows:
        _collide.setdefault(_norm_co(r["company"]), set()).add(r["company"])
    _ambiguous = {k for k, v in _collide.items() if len(v) > 1}
    _hit = _ambiguous & set(dart_by_corp)
    if _hit:
        logger.warning("DART 회사명 매칭 모호 — 실적 미표시: %s",
                       {k: sorted(_collide[k]) for k in _hit})
    def _row(r):
        _k = _norm_co(r["company"])
        d = None if _k in _ambiguous else dart_by_corp.get(_k)
        return {
            "c": r["company"], "i": (r["industry"] or "")[:24], "k": 1 if r["cosmetic"] else 0,
            "b": (r.get("brands") or "")[:90],
            # m: 모니터링 중인 경쟁 브랜드 / s: 회사≈브랜드 / l: 상장
            "m": r.get("matched") or "", "s": 1 if r.get("single") else 0,
            "l": 1 if (r["company"] in _NICE_LISTED or dart_by_corp.get(_norm_co(r["company"]))) else 0,
            "r": [r["rev"].get(y) for y in years],
            "o": [r["op"].get(y) for y in years],
            "a": [r["ad"].get(y) for y in years],
            # pv = 비교 대상(전년 같은 기간) 매출 — '무엇 대비'인지 화면에 그대로 적기 위해 같이 넘긴다
            "d": ({"y": d["year"], "p": d["reprt"], "v": d["revenue"],
                   "g": d["yoy"], "pv": d["prev"], "fs": d.get("fs", "")} if d else None),
            # q: 분기 시계열(펼쳤을 때) / e: 올해 예상 연간(열에 바로 표시)
            **_qcols(_k),
        }

    def _qcols(norm_key):
        """분기 시계열 + 올해 예상 한 줄. 비상장은 시계열 자체가 없다."""
        v = qs_by_corp.get(norm_key)
        if not v:
            return {"q": None, "e": None}
        ser = v.get("series") or []
        q = [{"l": x["label"], "v": round(x["revenue"]), "m": (round(x["op_margin"], 1)
              if x.get("op_margin") is not None else None), "e": 1 if x["est"] else 0}
             for x in ser[-10:]]
        _ = q  # (막대 표시용)
        # 올해 예상 = 추정 분기들의 합 + 올해 확정 분기들의 합
        cy = str(datetime.utcnow().year)
        cur = [x for x in ser if x["label"].startswith(cy)]
        e = None
        if cur and any(x["est"] for x in cur):
            tot = sum(x["revenue"] for x in cur)
            prev = [x for x in ser if x["label"].startswith(str(int(cy) - 1))]
            pv = sum(x["revenue"] for x in prev) if len(prev) == 4 else None
            # 올해 영업이익률 = 분기 영업이익 합 / 매출 합. 분기마다 이익률이 다르므로
            # 단순 평균이 아니라 금액으로 합산해야 맞는다.
            ops = [x for x in cur if x.get("op_income") is not None]
            m = (sum(x["op_income"] for x in ops) / sum(x["revenue"] for x in ops) * 100
                 if ops and sum(x["revenue"] for x in ops) else None)
            e = {"v": round(tot), "g": (round((tot / pv - 1) * 100, 1) if pv else None),
                 "n": sum(1 for x in cur if x["est"]),
                 "m": (round(m, 1) if m is not None else None)}
        return {"q": q or None, "e": e}

    # /api/companies는 HTML이 아니라 행 데이터만 필요하다(범위 필터는 호출부에서 끝냄).
    if _payload_only:
        return [_row(r) for r in rows]

    # HTML에는 기본 화면(모니터링 브랜드)만 싣는다. 7,209개사를 통째로 박으면 979KB가
    # 재무 탭을 열지 않는 사람에게도 매번 나가고, 구매 데이터(NICE)가 인증 없이 그대로
    # 노출된다. 나머지 범위는 눌렀을 때 /api/companies로 가져온다.
    payload = [_row(r) for r in rows if r.get("matched")]
    js = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    # 단위를 각 열 머리에 직접 박는다 — 표 밑 각주는 스크롤하면 안 보여서 '얼마 기준'인지 놓친다
    # 기획팀 요청(2026-09-29 엑셀): 화면엔 매출·영업이익률·광고비율만. 금액(영업이익·
    # 광고비)과 분기별 수치는 내려받기에서 본다. 2023년은 빼고 24년부터.
    _yrs = [y for y in years if int(y) >= 2024] or years
    _yi = {y: years.index(y) for y in _yrs}
    yhead = "".join(f"<th data-k='r{_yi[y]}'>{y} 매출<span class='ac-sub'>억원</span></th>"
                    for y in _yrs)
    est_y = datetime.utcnow().year
    mhead = "".join(f"<th data-k='m{_yi[y]}'>{y} 영업이익률<span class='ac-sub'>%</span></th>"
                    for y in _yrs)
    mhead += f"<th data-k='me' class='ac-ecol'>{est_y} 영업이익률<span class='ac-sub'>% · 추정</span></th>"
    # 광고비는 NICE만 있고 추정치가 없다 — 확정 연도만 낸다.
    ahead = "".join(f"<th data-k='p{_yi[y]}'>{y} 광고비율<span class='ac-sub'>매출 대비 %</span></th>"
                    for y in _yrs)
    last_y = years[-1] if years else ""
    n_cos = sum(1 for r in rows if r["cosmetic"])
    n_mon = sum(1 for r in rows if r.get("matched"))
    # 안내 문구의 커버리지는 하드코딩하지 않는다 — 태그가 늘면 문구가 거짓이 된다
    top100 = sorted((r for r in rows if r["cosmetic"]),
                    key=lambda r: -(r["rev"].get(last_y) or 0))[:100]
    n_tag100 = sum(1 for r in top100 if r.get("brands"))
    return (_ALLCO_STYLE + f'''
    <div class="section" id="allco">
      <div class="section-title">💰 재무 현황 <span class="section-sub">
        모니터링 브랜드 {n_mon}개 · 화장품업 {n_cos:,}개사 · 전체 {len(rows):,}개사 —
        NICE BizLine 연 결산(비상장 포함) + DART 최신 공시 · 브랜드/회사명 검색·열 클릭 정렬</span></div>
      <div class="ac-bar">
        <div class="ac-tog">
          <button id="ac-mon" class="on" onclick="acSetScope('mon')">모니터링 브랜드</button>
          <button id="ac-cos" onclick="acSetScope('cos')">화장품업 전체</button>
        </div>
        <input class="ac-q" id="ac-q" placeholder="회사명·브랜드명 검색 (예: 아모레, 설화수, 아누아)" oninput="acSearch()">
        <span class="ac-meta" id="ac-meta"></span>
        <button class="ac-csv" onclick="acCsv()">🔒 엑셀 내려받기</button>
      </div>
      <div class="ac-unit">모든 금액 단위 <b>억원</b> — 억원 미만은 반올림.
        예를 들어 <b>26,537</b>은 2조 6,537억원(≈ 2,653,700,000,000원)이다.</div>
      <div class="ac-wrap">
        <table><thead><tr>
          <th data-k="c">브랜드 · 회사</th>{yhead}
          <th data-k="e" class="ac-ecol">{est_y} 매출<span class="ac-sub">억원 (전년비) · 증권사 추정</span></th>
          {mhead}
          {ahead}
        </tr></thead><tbody id="ac-body"></tbody></table>
      </div>
      <div class="ac-more" id="ac-more" onclick="acMore()"></div>
      <p class="ac-note"><b>{years[0] if years else ''}~{last_y} 매출·영업이익·광고비</b>는 NICE BizLine
        <b>연간(1~12월)</b> 확정 실적이다(비상장 포함). 원본은 천원 단위이며 화면에는 억원으로 환산했다.<br>
        오른쪽 <b>주황 두 칸</b>은 상장사만 — 금융감독원 전자공시(DART)에 올라온 <b>가장 최근 보고서</b>다.
        분기 보고서는 연초부터의 <b>누적</b>이므로, 성장률은 언제나 <b>같은 누적 구간끼리</b> 비교한다
        (예: 2026년 1~6월 vs 2025년 1~6월). 아직 연간 실적 공시 전이면 분기 누적이 뜨고, 비교 대상 금액은 칸 안에 함께 적었다.<br>
        <b>왼쪽(NICE)과 오른쪽(DART)은 기준이 다르다</b> — NICE는 그 법인 단독(별도), DART는 자회사를 합친
        <b>연결</b>인 경우가 많다(칸 안에 표기). 지주·해외법인을 거느린 회사일수록 오른쪽이 크게 나오므로
        두 숫자를 직접 빼서 증감으로 읽으면 안 된다.<br>
        회사명 아래 <b style="color:var(--blue)">파란 글씨</b>는 그 회사의 대표 브랜드로, NICE 원본에 기재된 것만 표시한다
        (화장품업 매출 상위 100개사 중 {n_tag100}개사). 확인되지 않은 회사는 <b>추측하지 않고 비워둔다</b>.<br>
        <b class="ac-tag ac-single">회사=브랜드</b>는 회사 수치가 곧 그 브랜드다(아누아=더파운더즈).
        <b class="ac-tag ac-whole">회사전체</b>는 브랜드가 대기업의 일부라 <b>회사 전체 수치</b>이니
        브랜드 실적으로 읽으면 안 된다(구달=클리오, 센텔리안24=동국제약).
        Cos de Baha·b.plain·에스트라·제로이드는 NICE 미포함이다.</p>
    </div>
    <script>
    var AC_DATA={js}, AC_YEARS={json.dumps(years)}, AC_YI={json.dumps([_yi[y] for y in _yrs])},
        AC_SCOPE='mon', AC_LIMIT=60,
        AC_SORT='r{max(len(years)-1,0)}', AC_DESC=true;
    // 원본에 음수 광고비·음수 영업이익이 실제로 섞여 있다. 억원으로 반올림하면 -0.5억이
    // '-0'으로 찍혀 옆 칸의 '—'(결측)와 구분이 안 된다. 억 미만은 소수 1자리를 살려
    // 적자인지 결측인지 바로 읽히게 한다. 정확히 0일 때만 '0'.
    function acFmt(v){{ if(v===null||v===undefined) return '—';
      var n=v/100000;
      if(Math.abs(n)<0.05) return '0';          // 소수1자리로도 0이면 부호 없이 0
      if(Math.abs(n)<1) return n.toFixed(1);    // -0.5억을 '-0'이 아니라 '-0.5'로
      return n.toLocaleString(undefined,{{maximumFractionDigits:0}}); }}
    // 컨센서스(분기 시계열·올해 예상)는 DB에 **이미 억원**으로 들어 있다.
    // NICE용 acFmt(÷100,000)에 태우면 800억이 0.008 → '0'이 된다. 전용 포맷터를 쓴다.
    function acEok(v){{ if(v===null||v===undefined) return '—';
      if(Math.abs(v)<0.05) return '0';
      if(Math.abs(v)<1) return v.toFixed(1);
      return v.toLocaleString(undefined,{{maximumFractionDigits:0}}); }}
    // DART는 원 단위라 ÷1억. suffix=0이면 '억' 생략(열 머리에 단위가 이미 있음)
    function acDart(v,noSuffix){{ if(v===null||v===undefined) return '—';
      return (v/100000000).toLocaleString(undefined,{{maximumFractionDigits:0}})+(noSuffix===0?'':'억'); }}
    // 분기 보고서는 '연초부터 누적'이라 몇 월까지인지 적어줘야 오해가 없다
    var AC_SPAN={{'1분기':'1~3월 누적','상반기':'1~6월 누적','3분기누적':'1~9월 누적','연간':'연간(1~12월)'}};
    function acSpan(p){{ return AC_SPAN[p]||p; }}
    // HTML에는 모니터링 브랜드만 실려 있다. 나머지 범위는 처음 누를 때 한 번만
    // 받아와 캐시하고, 그 뒤로는 기존 클라이언트 정렬·검색 로직이 그대로 돈다.
    // '전체 기업'(7,200개사)은 뺐다 — 경쟁 인텔리전스에서 무관한 회사가 대부분이고
    // NICE 구매 데이터가 통째로 노출되는 경로이기도 했다. 모니터링/화장품업 둘만 둔다.
    var AC_CACHE={{mon:AC_DATA}}, AC_SCOPE_MAP={{cos:'cosmetic'}};
    function acSetScope(v){{
      // 'all' 버튼은 제거됐다. 없는 id에 .className을 대입하면 여기서 터져
      // 아래 fetch가 아예 실행되지 않는다(화장품업을 눌러도 아무것도 안 떴다).
      ['mon','cos'].forEach(function(k){{
        var b=document.getElementById('ac-'+k);
        if(b) b.className=(k===v)?'on':''; }});
      AC_SCOPE=v; AC_LIMIT=(v==='mon')?999:60;
      if(AC_CACHE[v]){{ AC_DATA=AC_CACHE[v]; acRender(); return; }}
      var meta=document.getElementById('ac-meta');
      meta.textContent='불러오는 중…';
      fetch('/api/companies?scope='+AC_SCOPE_MAP[v])
        .then(function(r){{ return r.json(); }})
        .then(function(d){{
          if(d.error){{ meta.textContent='불러오지 못했습니다: '+d.error; return; }}
          AC_CACHE[v]=d.rows||[]; AC_DATA=AC_CACHE[v]; acRender(); }})
        .catch(function(){{
          // 실패하면 눌렀던 버튼을 되돌려 빈 표를 보여주지 않는다
          meta.textContent='불러오지 못했습니다. 잠시 후 다시 시도해 주세요.';
          var bv=document.getElementById('ac-'+v); if(bv) bv.className='';
          var bm=document.getElementById('ac-mon'); if(bm) bm.className='on';
          AC_SCOPE='mon'; AC_DATA=AC_CACHE.mon; }});
    }}
    function acMore(){{ AC_LIMIT+=100; acRender(); }}

    // 화면엔 매출·영업이익률·광고비율만 둔다(기획팀 요청). 영업이익 금액·광고비
    // 금액·분기별 수치는 여기서 받는다. 범위는 화장품업 전체(화면 토글과 무관).
    // 대량 추출이라 관리자 비밀번호가 필요하다.
    function acCsv(){{
      adminLogin(function(){{ window.location.href='/api/finance/csv'; }});
    }}

    // 분기 추이 — 숫자 하나로는 방향이 안 보인다. 확정과 추정을 한 줄에 이어 그린다.
    var AC_SHOWN=[];
    function acQ(btn, i){{
      var tr=btn.closest('tr'), nx=tr.nextElementSibling;
      if(nx && nx.classList.contains('ac-qrow')){{
        nx.parentNode.removeChild(nx);
        btn.setAttribute('aria-expanded','false'); btn.textContent='▾'; return;
      }}
      var r=AC_SHOWN[i]; if(!r||!r.q) return;
      var mx=Math.max.apply(null, r.q.map(function(x){{ return x.v||0; }}));
      var bars=r.q.map(function(x){{
        // mx가 0이면 0/0=NaN이라 막대 높이가 통째로 깨진다
        var h=mx>0 ? Math.max(6, Math.round((x.v||0)/mx*72)) : 6;
        return '<div class="acq-i'+(x.e?' est':'')+'">'
             + '<div class="acq-v">'+acEok(x.v)+'</div>'
             + '<div class="acq-b" style="height:'+h+'px"></div>'
             + '<div class="acq-l">'+x.l+(x.e?'<i>추정</i>':'')+'</div></div>';
      }}).join('');
      var det=document.createElement('tr');
      det.className='ac-qrow';
      det.innerHTML='<td colspan="'+tr.children.length+'"><div class="acq">'
        +'<div class="acq-h">분기별 매출 <span>억원 · 색이 옅은 칸은 증권사 추정</span></div>'
        +'<div class="acq-bars">'+bars+'</div></div></td>';
      tr.parentNode.insertBefore(det, tr.nextSibling);
      btn.setAttribute('aria-expanded','true'); btn.textContent='▴';
    }}
    // 기본 화면은 모니터링 브랜드뿐이라 '설화수'를 쳐도 안 나온다. 검색을 시작하면
    // 화장품업 전체로 자동 전환해 준다('전체 기업' 범위는 제거됐다).
    var AC_STIMER=null;
    function acSearch(){{
      var q=(document.getElementById('ac-q').value||'').trim();
      if(q && AC_SCOPE==='mon'){{
        clearTimeout(AC_STIMER);
        AC_STIMER=setTimeout(function(){{ acSetScope('cos'); }}, 350);
        return;
      }}
      acRender();
    }}
    function acRender(){{
      var q=(document.getElementById('ac-q').value||'').trim().toLowerCase();
      var list=AC_DATA.filter(function(r){{
        if(AC_SCOPE==='mon' && !r.m) return false;      // 우리가 추적 중인 경쟁 브랜드만
        if(AC_SCOPE==='cos' && !r.k) return false;      // 화장품업 해당 기업
        // 회사명이 낯설어도 브랜드명('설화수','Anua')으로 찾을 수 있어야 한다
        if(q && r.c.toLowerCase().indexOf(q)<0 && (r.b||'').toLowerCase().indexOf(q)<0
             && (r.m||'').toLowerCase().indexOf(q)<0) return false;
        return true; }});
      var si=AC_SORT;
      list.sort(function(a,b){{
        var av,bv;
        var _rt=function(x,i,arr){{ var n=x[arr][i], d=x.r[i]; return (n!==null&&n!==undefined&&d)?n/d:null; }};
        if(si[0]==='r'){{ var i=+si.slice(1); av=a.r[i]; bv=b.r[i]; }}
        else if(si[0]==='m'&&si!=='me'){{ var i=+si.slice(1); av=_rt(a,i,'o'); bv=_rt(b,i,'o'); }}
        else if(si==='me'){{ av=a.e?a.e.m:null; bv=b.e?b.e.m:null; }}
        else if(si[0]==='p'){{ var i=+si.slice(1); av=_rt(a,i,'a'); bv=_rt(b,i,'a'); }}
        else if(si==='e'){{ av=a.e?a.e.v:null; bv=b.e?b.e.v:null; }}
        else {{ av=a[si]; bv=b[si]; }}
        if(typeof av==='string'||typeof bv==='string') return (AC_DESC?-1:1)*String(bv||'').localeCompare(String(av||''));
        av=(av===null||av===undefined)?-Infinity:av; bv=(bv===null||bv===undefined)?-Infinity:bv;
        return AC_DESC?(bv-av):(av-bv); }});
      var shown=list.slice(0,AC_LIMIT);
      AC_SHOWN=shown;
      document.getElementById('ac-body').innerHTML=shown.map(function(r,i){{
        // 화면엔 매출·영업이익률·광고비율만. 금액과 분기별은 내려받기에서 본다.
        var tds=AC_YI.map(function(i,n){{
          return '<td'+(n===AC_YI.length-1?' class="ac-lead"':'')+'>'+acFmt(r.r[i])+'</td>'; }}).join('');
        var rate=function(num,den){{ return (num!==null&&num!==undefined&&den)?
          (num/den*100).toFixed(1)+'%' : '—'; }};
        var mds=AC_YI.map(function(i){{
          return '<td>'+rate(r.o[i], r.r[i])+'</td>'; }}).join('');
        // 추정 영업이익률 — 올해 추정 분기들의 가중평균(매출로 가중)
        var em='—';
        if(r.e && r.e.m!==null && r.e.m!==undefined) em=r.e.m.toFixed(1)+'%';
        mds+='<td class="ac-ecol">'+em+'</td>';
        var ads=AC_YI.map(function(i){{
          return '<td>'+rate(r.a[i], r.r[i])+'</td>'; }}).join('');
        // 모니터링 브랜드는 브랜드명을 앞세운다 — 기획팀이 회사명보다 브랜드로 기억한다
        var head = r.m
          ? '<span class="ac-mon">'+r.m+'</span><span class="ac-co">'+r.c+'</span>'
          : r.c;
        var tag = (r.l?'<span class="ac-tag ac-listed">상장</span>':'')
                + (r.m ? (r.s?'<span class="ac-tag ac-single">회사=브랜드</span>'
                             :'<span class="ac-tag ac-whole">회사전체</span>') : '');
        var co = head + tag + (r.b?'<span class="ac-brand">'+r.b+'</span>':'');
        // 올해 예상 — 상장사만 있다. 비상장은 값이 '없는' 게 아니라 컨센서스가
        // 애초에 존재하지 않는다. 빈칸으로 두면 수집 누락으로 오해하니 그렇게 적는다.
        var ev='<td class="ac-ecol"><span class="ac-none">비상장</span></td>';
        if(r.e){{
          var g = (r.e.g===null||r.e.g===undefined) ? ''
                : '<span class="'+(r.e.g>=0?'yoy-up':'yoy-dn')+'">'+(r.e.g>=0?'+':'')+r.e.g.toFixed(1)+'%</span>';
          ev='<td class="ac-ecol"><b class="ac-lead">'+acEok(r.e.v)+'</b> '+g
            +'<span class="ac-sub">추정 '+r.e.n+'개 분기 포함</span></td>';
        }} else if(r.l){{
          ev='<td class="ac-ecol"><span class="ac-none">컨센서스 없음</span></td>';
        }}
        var exp = (r.q&&r.q.length)
          ? '<button class="ac-x" onclick="acQ(this,'+i+')" aria-expanded="false" title="분기 추이">▾</button>' : '';
        return '<tr><td>'+co+exp+'</td>'+tds+ev+mds+ads+'</tr>'; }}).join('');
      document.getElementById('ac-meta').textContent=list.length.toLocaleString()+'개사 중 '+shown.length+'개 표시';
      document.getElementById('ac-more').textContent = list.length>AC_LIMIT ? ('+ 더 보기 ('+(list.length-AC_LIMIT).toLocaleString()+'개 남음)') : '';
    }}
    document.querySelectorAll('#allco thead th').forEach(function(th){{
      th.addEventListener('click', function(){{
        var k=th.dataset.k; if(!k) return;
        if(AC_SORT===k) AC_DESC=!AC_DESC; else {{ AC_SORT=k; AC_DESC=true; }}
        AC_LIMIT=60; acRender(); }});
    }});
    acRender();
    </script>''')


def build_companies_payload(scope: str = "all") -> list:
    """재무 탭 행 데이터 — 대시보드 HTML과 /api/companies가 같은 형태를 쓰도록 공용.

    HTML에는 모니터링 브랜드만 싣고(979KB→30KB), '화장품업 전체'·'전체 기업'을
    누르면 이 함수가 만든 것을 API로 받아간다. 렌더러와 같은 코드 경로를 타야
    화면에서 열이 어긋나지 않는다.
    """
    from analytics.queries import (get_all_company_financials, get_dart_yoy,
                                   get_quarterly_series)
    session = get_session()
    try:
        data = get_all_company_financials(session)
        dart = get_dart_yoy(session)
        qs = get_quarterly_series(session)
    finally:
        session.close()
    rows = (data or {}).get("rows") or []
    if scope == "cosmetic":
        rows = [r for r in rows if r.get("cosmetic")]
    elif scope == "monitored":
        rows = [r for r in rows if r.get("matched")]
    # 렌더러가 만드는 것과 같은 dict를 얻으려고 같은 함수를 태운다.
    html = _render_all_companies({"years": (data or {}).get("years") or [], "rows": rows},
                                 dart, _payload_only=True, qseries=qs)
    return html

