"""
APScheduler 스케줄

- Tier1 브랜드 × Tier1 국가: 매일 18:00 KST (업무시간 이후 — 피크 16시 이후 수집)
- 전체 브랜드 × 전체 국가: 매주 월·화·수 20:00 KST (풀스캔 3등분 — 하룻밤에
  다 못 돌아서 나눴다. 브랜드별 커버리지는 그대로 주 1회)
- 주간 모멘텀 계산: 매주 목요일 06:00 KST (수요일 밤에 풀스캔이 다 끝난 뒤)
- 주간 중복 정리: 매주 일요일 19:00 KST
(Render는 유료플랜 상시가동 — keep-alive 핑 불필요, 제거됨)
"""

import logging
import os
from datetime import datetime

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.events import EVENT_JOB_ERROR, EVENT_JOB_EXECUTED

from config.brands import TIER1_BRANDS, ALL_BRANDS, TIER1_COUNTRIES, COUNTRIES
from config.settings import TITLE_SIMILARITY_THRESHOLD
from scheduler.pipeline import run_pipeline, reset_jangup_cache
from scheduler.briefing import (generate_weekly_briefing, generate_daily_briefing,
                                generate_afternoon_digest)
from storage.models import get_session
from storage.repository import save_dedup_candidate, get_recent_titles
from deduplication.url_hasher import title_similarity

logger = logging.getLogger(__name__)


def _get_tier_brands(tier: int) -> list[str]:
    """monitored_brands DB에서 활성 브랜드 목록 조회. DB 실패 시 하드코딩 fallback."""
    try:
        from sqlalchemy import text
        session = get_session()
        try:
            rows = session.execute(text(
                "SELECT name FROM rival_intel.monitored_brands "
                "WHERE tier = :tier AND is_active = TRUE ORDER BY name"
            ), {"tier": tier}).fetchall()
        finally:
            session.close()
        brands = [r[0] for r in rows]
        if brands:
            return brands
    except Exception as e:
        logger.warning("DB 브랜드 목록 조회 실패, fallback 사용: %s", e)
    return TIER1_BRANDS if tier == 1 else ALL_BRANDS


# 디바이스 전업 브랜드가 도는 국가. 국내가 주전장이고 수출은 미국·일본에서만
# 기사가 나온다. 넓히려면 여기만 고치면 된다.
DEVICE_COUNTRIES = {"KR", "US", "JP"}


def _device_only_brands() -> set:
    """segment='device'인 브랜드 이름. 겸업(both)은 글로벌이라 제외한다."""
    try:
        from sqlalchemy import text
        session = get_session()
        try:
            rows = session.execute(text(
                "SELECT name FROM rival_intel.monitored_brands "
                "WHERE is_active = TRUE AND segment = 'device'"
            )).fetchall()
        finally:
            session.close()
        return {r[0] for r in rows}
    except Exception as e:
        logger.warning("디바이스 브랜드 조회 실패 — 전체 국가로 진행: %s", e)
        return set()


def _run_collection(label: str, brands: list[str], countries: list[str],
                    deep_query: bool = False) -> None:
    """브랜드×국가 수집 루프 + 완료 후 Slack 요약 리포트.

    deep_query: 구글뉴스 보조(활동) 쿼리 사용 여부. 주간 풀스캔만 True(비용 절감).
    """
    import time
    from collections import defaultdict
    from notifications.slack import notify_collection_summary
    from classifier.claude_classifier import reset_token_usage, get_token_usage
    import collectors.google_rss as _gr

    _gr.DEEP_QUERY = deep_query
    reset_token_usage()
    t0 = time.time()
    agg = {"found": 0, "saved": 0, "classified": 0, "high": 0, "errors": 0}
    saved_by_brand: dict = defaultdict(int)
    error_samples: list = []

    from classifier.claude_classifier import QuotaExhausted
    quota_out = False
    _dev_only = _device_only_brands()
    for brand in brands:
        if quota_out:
            break
        # 뷰티 디바이스 전업 브랜드는 국내 TV홈쇼핑·라이브커머스가 주전장이다.
        # 27개국을 다 돌면 시간만 먹고 기사는 안 나온다 — 쿼드쎄라·톰더글로우를
        # 유럽·중남미에서 찾을 일이 없다. 수출 언급이 실제로 나오는 미국·일본만
        # 남긴다. 메디큐브·센텔리안24처럼 스킨케어 겸업(both)은 글로벌이라 제외.
        _countries = countries
        if brand in _dev_only:
            _countries = [c for c in countries if c.upper() in DEVICE_COUNTRIES]
        for country in _countries:
            try:
                st = run_pipeline(brand, country)
                agg["found"]      += st.found
                agg["saved"]      += st.saved
                agg["classified"] += st.classified
                agg["high"]       += st.high
                agg["errors"]     += st.errors
                if st.saved:
                    saved_by_brand[brand] += st.saved
            except QuotaExhausted as e:
                # 크레딧이 없으면 남은 브랜드×국가를 돌아도 전부 실패한다.
                # 예전엔 끝까지 돌며 재시도 대기로만 90분을 버렸다.
                logger.error("OpenAI 크레딧 소진 — %s 수집을 여기서 중단합니다 "
                             "(%s/%s까지 진행). 충전 후 재실행하세요.", label, brand, country)
                agg["errors"] += 1
                error_samples.append(f"크레딧 소진: {str(e)[:90]}")
                quota_out = True
                try:    # 원인이 명확한 장애라 '오류 N건'에 묻히면 안 된다
                    from notifications.slack import notify_ops
                    notify_ops(
                        "🔴 OpenAI 크레딧 소진 — 분류가 멈췄습니다",
                        f"{label} 수집을 {brand}/{country}에서 중단했습니다."
                        + chr(10) + "수집·저장은 되지만 분류가 안 돼 기사가 쌓이지 않습니다."
                        + chr(10) + "OpenAI 결제/크레딧 충전 후 스케줄러를 재시작하세요.")
                except Exception:
                    pass
                break
            except Exception as e:
                agg["errors"] += 1
                if len(error_samples) < 5:
                    error_samples.append(f"{brand}/{country}: {e}")
                logger.error("오류 [%s/%s]: %s", brand, country, e)

    usage = get_token_usage()
    agg["brands"]    = len(brands)
    agg["countries"] = len(countries)
    agg["error_samples"] = error_samples
    agg["duration"]  = time.time() - t0
    agg["top_saved"] = sorted(saved_by_brand.items(), key=lambda x: -x[1])
    agg["tokens_in"]  = usage["in"]
    agg["tokens_out"] = usage["out"]
    agg["api_calls"]  = usage["calls"]
    agg["cost_usd"]   = usage["cost_usd"]

    logger.info("=== [%s] 수집 완료 — 신규 %d건(HIGH %d) / 오류 %d / OpenAI %d콜 $%.3f ===",
                label, agg["saved"], agg["high"], agg["errors"],
                usage["calls"], usage["cost_usd"])
    # 🔴 **정상이면 슬랙에 안 보낸다.** 예전엔 수집이 끝날 때마다 요약을 쐈다 —
    # 하루 2~3통이고 거의 다 "신규 42건 / 오류 0 / $0.03"이라 읽을 게 없었다.
    # 그게 쌓여서 진짜 봐야 할 속보·악재가 묻혔다.
    #
    # 조용해도 괜찮은 이유: 수집이 돌았다는 증거는 **아침 브리핑이 온 것**이고,
    # 멈추거나 이상해지는 건 watchdog 이 따로 본다. 로그에는 그대로 남는다.
    # 보내는 경우는 둘뿐이다 —
    #   · 오류가 있다            → 사람이 봐야 한다
    #   · 한 건도 못 건졌다      → '조용한 실패'일 수 있다(차단·키만료). 0건은 정상이 아니다.
    _quiet = not agg["errors"] and agg["saved"] > 0
    if _quiet:
        logger.info("[%s] 정상 — 수집 요약 슬랙 생략(신규 %d건, 오류 0)",
                    label, agg["saved"])
    else:
        try:
            notify_collection_summary(label, agg)
        except Exception as e:
            logger.warning("수집 요약 Slack 전송 실패: %s", e)
    # AI 파수꾼 — 수집 직후 소스/리테일/오류율 이상 감지→진단→슬랙(실패해도 무해)
    try:
        from scheduler.watchdog import run_watchdog
        run_watchdog(agg)
    except Exception as e:
        logger.warning("watchdog 실행 스킵: %s", e)
    ping_dashboard_refresh()   # 수집 직후 Render 대시보드 재생성 트리거


def ping_dashboard_refresh() -> None:
    """수집/스냅샷 후 Render 대시보드 재생성 트리거(POST /api/refresh).

    대시보드 HTML은 Render 프로세스 메모리에 캐시라 재배포 전엔 안 바뀜.
    로컬 수집이 최신 데이터를 DB에 넣은 뒤 이 핑으로 화면을 최신화. 실패해도 무해.
    """
    import os
    import requests
    url = os.getenv("RENDER_EXTERNAL_URL") or "https://cmslab-rival-monitor.onrender.com"
    # refresh는 관리자 게이팅이라 키를 동봉한다. 헤더로 보내는 게 맞다 —
    # 쿼리로 보내면 Render 접근 로그에 비밀번호가 평문으로 쌓인다.
    # Render에 구버전이 떠 있는 동안을 대비해 당분간 쿼리도 같이 보낸다.
    _key = os.getenv("ADMIN_KEY", "").strip()
    try:
        requests.post(url.rstrip("/") + "/api/refresh",
                      headers={"X-Admin-Key": _key}, params={"key": _key}, timeout=10)
        logger.info("대시보드 refresh 핑 전송: %s", url)
    except Exception as e:
        logger.warning("대시보드 refresh 핑 실패(무시): %s", e)


def job_daily_tier1() -> None:
    """Tier1 브랜드 × Tier1 국가 — 매일 수집 (구글RSS + 전문미디어 + 장업신문 + PRTIMES)."""
    reset_jangup_cache()
    tier1 = _get_tier_brands(1)
    logger.info("=== [일별] Tier1 수집 시작 (브랜드 %d개 x 국가 %d개) ===",
                len(tier1), len(TIER1_COUNTRIES))
    _run_collection("일별 Tier1", tier1, TIER1_COUNTRIES, deep_query=False)


FULLSCAN_CHUNKS = 3      # 풀스캔을 몇 밤에 나눠 돌 것인가 (월·화·수)


def _fullscan_chunk(brands: list[str], chunk: int | None) -> list[str]:
    """브랜드를 요일 조각으로 가른다.

    왜 나누나: 한 번에 58곳×27국을 돌면 하룻밤에 못 끝난다. 실측으로 35곳에
    8시간이 걸렸고, 58곳짜리 11-09 회차는 45시간을 돌다 재시작에 죽었다.
    설정을 바꾸면 재시작은 필수라 이 사고는 반복된다. 끝까지 못 가면 **뒤쪽
    브랜드가 통째로 안 걷힌다** — 디바이스 9곳이 실제로 기사 0건이었다.

    왜 순번(i%n)이 아니라 crc32인가: 순번으로 가르면 브랜드를 하나 추가할
    때마다 그 뒤 전체가 다른 요일로 밀린다. 슬랙 승인으로 브랜드가 계속
    느는 구조라 재배치가 잦다. crc32는 이름만 보므로 **목록이 바뀌어도 그
    브랜드의 요일은 그대로**다. 대신 균등하진 않다(58곳 기준 25/20/13) —
    가장 큰 조각도 25곳이라 하룻밤에 끝난다.
    """
    if chunk is None:
        return brands
    import zlib
    return [b for b in brands
            if zlib.crc32(b.encode("utf-8")) % FULLSCAN_CHUNKS == chunk]


def job_weekly_full(chunk: int | None = None) -> None:
    """전체 브랜드 × 전체 국가 — 주간 풀스캔(요일별 조각)."""
    all_countries = list(COUNTRIES.keys())
    try:
        from sqlalchemy import text
        session = get_session()
        try:
            rows = session.execute(text(
                "SELECT name FROM rival_intel.monitored_brands "
                "WHERE is_active = TRUE ORDER BY tier, name"
            )).fetchall()
        finally:
            session.close()
        all_active = [r[0] for r in rows] or ALL_BRANDS
    except Exception:
        all_active = ALL_BRANDS

    total = len(all_active)
    targets = _fullscan_chunk(all_active, chunk)
    label = "주간 풀스캔" if chunk is None else f"주간 풀스캔 {chunk + 1}/{FULLSCAN_CHUNKS}"
    if not targets:
        logger.warning("=== [%s] 대상 브랜드가 없습니다 (전체 %d곳) ===", label, total)
        return
    logger.info("=== [%s] 수집 시작 (브랜드 %d개/전체 %d개 x 국가 %d개) ===",
                label, len(targets), total, len(all_countries))
    _run_collection(label, targets, all_countries, deep_query=True)


TIER_CHANGE_COOLDOWN_DAYS = 14   # 최근 변경 후 이 기간 내 재변경 금지 (플립플롭 방지)

# 비율(모멘텀)과 무관하게 '활동량'만으로 승급시키는 기준. 기존 승급 조건이
# rising(비율>1.5)뿐이라 꾸준히 많은 브랜드가 영영 티어2에 남았다.
#
# 단 '건수'가 아니라 strategic_score 60점 이상 건수를 센다. 기사 수만 보면 증시 스침
# 기사가 실적_공시로 분류돼 물량을 채운다 — 실측 노이즈 비율이 Mediheal 67%,
# Goodal 75%였다. 반면 티어2인 Celimax는 17%로 훨씬 깨끗했다. 양이 아니라 질이다.
#
# 8인 근거: 티어2 상위가 Celimax 10 · Mixsoon 7이고 티어1 하위가 Numbuzin 7 · Abib 8이다.
# 8이면 오늘 Celimax만 올라가 급격한 변화가 없고, Mixsoon은 한 건만 더 쌓이면 자연히
# 올라온다. 70점+는 티어1 최소가 2건이라 표본이 작아 한두 건에 판정이 뒤집힌다.
TIER1_QUALITY_MIN = 8

# 승급은 품질로 바꿨지만 강등은 아직 건수 기준이다. 품질까지 강등에 넣으면 한 번에
# 여러 브랜드가 내려갈 수 있어(Goodal 등) 몇 주 관찰이 필요하다. 그 관찰을 사람 기억에
# 맡기지 않으려고, 기준 미달 티어1을 매주 슬랙으로 보고만 한다(자동 강등은 하지 않음).
TIER1_NOISE_WATCH_PCT = 60


def job_weekly_momentum() -> None:
    """브랜드 모멘텀 계산 → momentum_score 갱신 + tier 자동 승급/강등."""
    logger.info("=== [주간] 모멘텀 계산 시작 ===")
    from analytics.queries import (
        compute_brand_momentum, upsert_brand_momentum,
        update_brand_tier, days_since_tier_change,
    )
    session = get_session()
    promoted, demoted = [], []
    try:
        scores = compute_brand_momentum(session)
        for s in scores:
            upsert_brand_momentum(session, s["brand"], s["momentum"])

            # 자동 티어링 — 승급 경로 둘, 강등 하나.
            #  ① 급상승: rising(비율>1.5) & 최근4주≥5 — 작지만 빠르게 뜨는 브랜드
            #  ② 양질 활동: 60점+ 기사≥TIER1_QUALITY_MIN — 비율이 평평해도 알맹이가 많으면 자주 본다
            #  강등: cooling & 최근4주≤2 — 양까지 말랐을 때만(양이 많으면 비율이 꺾여도 유지)
            _rising = s["signal"] == "rising" and s["recent_4w"] >= 5
            _bulky = s.get("recent_q", 0) >= TIER1_QUALITY_MIN
            want_promote = s["tier"] == 2 and (_rising or _bulky)
            want_demote = (s["signal"] == "cooling" and s["tier"] == 1
                           and s["recent_4w"] <= 2)
            promote_why = "급상승" if _rising else "양질 활동"
            if not (want_promote or want_demote):
                continue

            # 히스테리시스: 최근 변경 후 쿨다운 기간 내면 스킵
            since = days_since_tier_change(session, s["brand"])
            if since is not None and since < TIER_CHANGE_COOLDOWN_DAYS:
                logger.info("… 티어 변경 보류(쿨다운 %.0f일): %s", since, s["brand"])
                continue

            new_tier = 1 if want_promote else 2
            update_brand_tier(session, s["brand"], new_tier)
            if want_promote:
                promoted.append(s["brand"])
                logger.info("⬆  승급 T2→1: %-20s  momentum=%.2fx  (최근4주=%d건 · 사유 %s)",
                            s["brand"], s["momentum"], s["recent_4w"], promote_why)
            else:
                demoted.append(s["brand"])
                logger.info("⬇  강등 T1→2: %-20s  momentum=%.2fx  (최근4주=%d건)",
                            s["brand"], s["momentum"], s["recent_4w"])

        # 강등에는 아직 품질을 안 넣었다(한 번에 여러 개가 내려갈 수 있어 관찰이 필요).
        # 그 관찰을 사람이 기억하지 않아도 되도록, 기준 미달 티어1을 매주 같이 올린다.
        watch = [s for s in scores
                 if s["tier"] == 1
                 and s.get("recent_q", 0) < TIER1_QUALITY_MIN
                 and s["recent_4w"] >= 3          # 표본이 너무 적으면 판단 보류
                 and s.get("noise_pct", 0) >= TIER1_NOISE_WATCH_PCT]
        watch.sort(key=lambda s: -s.get("noise_pct", 0))

        logger.info("모멘텀 갱신 완료 (%d개 브랜드, 승급 %d / 강등 %d / 품질관찰 %d)",
                    len(scores), len(promoted), len(demoted), len(watch))
        if promoted or demoted or watch:
            _notify_tier_changes(promoted, demoted, watch)
    except Exception as e:
        logger.error("모멘텀 계산 오류: %s", e)
        _mark_failed("weekly_momentum", e)
    finally:
        session.close()
    logger.info("=== [주간] 모멘텀 계산 완료 ===")


def _notify_tier_changes(promoted: list[str], demoted: list[str],
                         watch: list[dict] | None = None) -> None:
    """티어 변경 + 품질 관찰 대상 Slack 알림 (webhook 없으면 스킵)."""
    url = os.getenv("SLACK_WEBHOOK_URL", "")
    if not url:
        return
    lines = []
    if promoted:
        lines.append("⬆ *승급 (Tier2→1)*: " + ", ".join(promoted))
    if demoted:
        lines.append("⬇ *강등 (Tier1→2)*: " + ", ".join(demoted))
    if watch:
        lines.append("")
        lines.append(f"👀 *티어1인데 양질 기사가 {TIER1_QUALITY_MIN}건 미만* "
                     f"— 강등 후보지만 자동으로 내리진 않았어요")
        for s in watch[:8]:
            lines.append(f"   • {s['brand']} — 기사 {s['recent_4w']}건 중 "
                         f"쓸만한 건 {s.get('recent_q', 0)}건 (노이즈 {s.get('noise_pct', 0)}%)")
        lines.append("_몇 주 지켜보고 계속 이러면 강등 기준에 품질을 넣는 걸 검토하세요._")
    try:
        # 관찰 대상이 뜬 주에는 사람이 판단해야 하므로 멘션을 붙인다(음소거해도 알림이 뜬다).
        from notifications.slack import mention_prefix, send_text
        mp = mention_prefix() if watch else ""
        send_text(f"{mp}*브랜드 티어 자동 조정*\n" + "\n".join(lines))
    except Exception as e:
        logger.warning("티어 변경 Slack 알림 실패: %s", e)


def job_search_trends() -> None:
    """네이버 데이터랩 검색 트렌드 수집 (수요 신호). 주 2회 — 뉴스(공급)와 대조용."""
    logger.info("=== [주2회] 네이버 검색 트렌드 수집 시작 ===")
    try:
        from signals.naver_trends import run as run_search_trends
        r = run_search_trends(days=120)
        logger.info("검색 트렌드 수집 완료: 그룹 %d / 행 %d", r["groups"], r["rows"])
        _mark_rows("search_trends", r["rows"])
    except Exception as e:
        logger.warning("검색 트렌드 수집 스킵(자격증명/네트워크 확인): %s", e)
        _mark_failed("search_trends", e)


def job_export_stats() -> None:
    """관세청 화장품 수출통계 수집 (성과 신호). 월1회 — 데이터 월1회 갱신."""
    logger.info("=== [월간] 관세청 수출통계 수집 시작 ===")
    try:
        from signals.export_stats import run as run_export_stats
        r = run_export_stats()
        logger.info("수출통계 수집 완료: 행 %d", r["rows"])
        _mark_rows("export_stats", r["rows"])
    except Exception as e:
        logger.warning("수출통계 수집 스킵(DATA_GO_KR_KEY/네트워크 확인): %s", e)
        _mark_failed("export_stats", e)


def job_dart_financials() -> None:
    """DART 경쟁사 재무 수집 (성과 신호). 월1회 — 연간 실적이라 자주 안 바뀜."""
    logger.info("=== [월간] DART 경쟁사 재무 수집 시작 ===")
    try:
        from signals.dart_financials import run as run_dart
        r = run_dart()
        logger.info("DART 재무 수집 완료: 매칭 %d / 저장 %d행", r["resolved"], r["saved"])
    except Exception as e:
        logger.warning("DART 재무 수집 스킵(OPENDART_KEY/네트워크 확인): %s", e)
        _mark_failed("dart_financials", e)   # 아래 NICE 재계산은 부수작업이라 안 센다
    # DART 적재 후 NICE 브랜드 매칭을 다시 계산한다. 매칭은 NICE 엑셀 적재 시점에
    # 한 번만 계산돼서, 브랜드를 새로 등록하면 그 회사가 재무 탭에서 통째로 빠진다
    # (메디큐브·제로이드·에스트라가 실제로 그랬다).
    try:
        from signals.nice_financials import recompute_matches
        r = recompute_matches()
        logger.info("NICE 브랜드 매칭 재계산: 매칭 %d / 변경 %d", r["matched"], r["changed"])
    except Exception as e:
        logger.warning("NICE 매칭 재계산 스킵: %s", e)


def job_dart_filings() -> None:
    """DART 경쟁사 공시 수집 (사건 신호). 매일 — 재무와 달리 그날그날 나온다.

    재무(월2회)와 **주기가 다른 이유**: 실적은 분기에 한 번 바뀌지만 인수·공급계약·
    불성실공시는 아무 날에나 뜨고, 늦게 알면 값이 없다. 실측으로 에이피알의
    닥터멜락신 인수가 11/26 공시인데 뉴스는 11/18 '검토'까지만 잡았다.
    호출량은 매핑된 회사 × 2종이라 하루 20회 내외다(DART 일 2만 건 제한).
    """
    logger.info("=== [일간] DART 경쟁사 공시 수집 시작 ===")
    try:
        from signals.dart_filings import run as run_filings
        r = run_filings()
        logger.info("DART 공시 수집 완료: 매핑 %d개사 / 신규 %d건(슬랙 %d) %s",
                    r["resolved"], r["new"], r.get("notified", 0),
                    r["by_category"] or "")
    except Exception as e:
        logger.warning("DART 공시 수집 스킵(OPENDART_KEY/네트워크 확인): %s", e)
        _mark_failed("dart_filings", e)


def job_watch_scoreboard() -> None:
    """적중표 — 브리핑이 짚은 것을 추출하고, 기한이 된 것을 채점한다.

    브리핑 직후에 돌려야 그날 짚은 항목이 바로 표에 들어간다. 기한 전 항목은
    '지금까지 이렇다'를 매일 새로 계산하므로 매일 돌려야 한다.
    """
    logger.info("=== [일간] 적중표 추출·채점 시작 ===")
    try:
        from analytics.watch_scoreboard import extract, score
        from storage.models import get_session
        se = get_session()
        try:
            ex = extract(se)
            sc = score(se)
        finally:
            se.close()
        logger.info("적중표 완료: 신규 %d건 · 맞음 %d · 빗나감 %d · 잠정 %d",
                    ex["saved"], sc["hit"], sc["miss"], sc["progress"])
        _mark_rows("watch_scoreboard", ex["saved"])
    except Exception as e:
        logger.warning("적중표 스킵: %s", e)


def job_naver_consensus() -> None:
    """상장 경쟁사 확정·추정 실적(네이버 증권). 주1회 — 컨센서스는 자주 안 바뀐다.

    DART엔 없는 '앞으로 얼마 할 것 같은지'가 여기서만 온다. 공식 오픈API가
    아니라 화면 내부 엔드포인트라 실패할 수 있고, 실패해도 기존 재무는 그대로다.
    """
    logger.info("=== [주간] 네이버 컨센서스 수집 시작 ===")
    try:
        from signals.naver_consensus import run as run_cons
        r = run_cons()
        logger.info("컨센서스 수집 완료: 회사 %d / %d행 / 추정 %d",
                    r["companies"], r["rows"], r["estimates"])
        _mark_rows("naver_consensus", r["rows"])
    except Exception as e:
        logger.warning("컨센서스 수집 스킵(네이버 응답 확인): %s", e)


def job_google_trends() -> None:
    """구글 트렌드 수집 + 강한 검색 급등 Slack 알림.

    주3회지만 **회차마다 지역 하나씩**이라 지역당 주 1회다(GEO_DAY).
    'today 3-m'이라 한 번 받으면 90일치가 채워져 주 1회로 충분하다.
    """
    logger.info("=== [주3회] 구글 트렌드 수집 시작 ===")
    try:
        from signals.google_trends import run as run_gt
        r = run_gt()
        _empty = r.get("empty_geos") or []
        # 지역 하나가 비어도 잡 자체를 실패로 적지는 않는다 — 나머지 지역은
        # 실제로 수집했고, 실패로 적으면 check_job_runs까지 같이 울어 이중 알림이 된다.
        # 이 꼴을 잡는 건 파수꾼의 **축 단위** 신선도 점검이다(check_axis_freshness).
        logger.info("구글 트렌드 수집 완료: %s · 행 %d (실패배치 %d)%s",
                    ", ".join(r.get("geos") or []), r["rows"], r["failed"],
                    (" · 🔴 빈 지역 " + ", ".join(_empty)) if _empty else "")
        _mark_rows("google_trends", r["rows"])
        # 회차당 지역이 하나라 '한 지역이 비었다'는 곧 '이번 회차가 통째로 비었다'다.
        # 예전(3개 지역)엔 하나쯤 비어도 나머지가 들어왔지만 이제는 아니다.
        if not r["rows"]:
            logger.warning("구글 트렌드 이번 회차 **한 행도 못 받았다**(%s). "
                           "다음 차례는 일주일 뒤 — 파수꾼 축 점검이 잡는다.",
                           ", ".join(r.get("geos") or []) or "지역 미상")
    except Exception as e:
        logger.warning("구글 트렌드 수집 스킵(pytrends/네트워크 확인): %s", e)
        _mark_failed("google_trends", e)     # 아래 급등 알림은 부수작업이라 안 센다
        return
    # 강한 급등만 알림(오탐 억제): 급등 2배↑ & 최근지수 30↑
    try:
        from analytics.queries import get_google_spikes
        session = get_session()
        try:
            spikes = [x for x in get_google_spikes(session, spike_ratio=2.0, floor=30.0)]
        finally:
            session.close()
        if spikes:
            _notify_search_spikes(spikes[:6])
    except Exception as e:
        logger.warning("검색 급등 알림 스킵: %s", e)
    logger.info("=== [주3회] 구글 트렌드 완료 ===")


def _notify_search_spikes(spikes: list) -> None:
    """글로벌 검색 급등 Slack 알림 — 개인·수집 채널만(팀 채널 조용히). webhook 없으면 스킵."""
    url = os.getenv("SLACK_WEBHOOK_URL", "")
    if not url:
        return
    lines = [f"• *{s['brand']}* ({s['geo']}) 검색 {s['spike_ratio']}배↑ "
             f"(최근 {s['recent']} ← {s['baseline']})" for s in spikes]
    text_msg = "🔺 *글로벌 검색 급등 감지* (구글 트렌드, 최근7일 vs 직전28일)\n" + "\n".join(lines)
    try:
        from notifications.slack import send_text
        send_text(text_msg)
    except Exception as e:
        logger.warning("검색 급등 Slack 전송 실패: %s", e)


def _notify_new_trademarks(filings: list) -> None:
    """신규 해외 상표 출원 = 진출 임박 조기경보 — 개인·수집 채널만. webhook 없으면 스킵."""
    url = os.getenv("SLACK_WEBHOOK_URL", "")
    if not url:
        return
    # 국기는 vocab이 ISO 코드로 만든다 — 3개(US·JP·EU)만 박아 둬서 나머지
    # 나라는 상표 알림에 코드로 나갔다.
    from config.vocab import COUNTRY_FLAGS as _FL, country_ko as _FLKO
    lines = [f"• {f['date']} *{f['brand']}* {_FL.get(f['country'], '')}{_FLKO(f['country'])} — {f['mark']}"
             for f in filings]
    text_msg = ("🪧 *진출 임박 조기경보 — 신규 해외 상표 출원*\n"
                "_경쟁사가 해당 시장에 상표를 냈습니다. 뉴스보다 앞선 진출·신제품 신호._\n"
                + "\n".join(lines))
    try:
        from notifications.slack import send_text
        send_text(text_msg)
    except Exception as e:
        logger.warning("신규 상표 Slack 전송 실패: %s", e)


def _notify_new_mfds(items: list) -> None:
    """신규 식약처 보고품목 = 제품 확정 조기경보 — webhook 없으면 스킵.

    기사보다 앞선다. 신고는 그 회사가 **직접 낸 문서**라서, 제품명·SPF·PA가
    이미 확정돼 있다. 기사만 보고 있으면 이 시점을 통째로 놓친다.
    """
    url = os.getenv("SLACK_WEBHOOK_URL", "")
    if not url:
        return
    lines = []
    for it in items:
        spec = (" · SPF%s" % it["spf"]) if it.get("spf") else ""
        lines.append("• %s *%s* — %s%s" % (it.get("date") or "-", it["brand"],
                                           it["item"], spec))
    text_msg = ("🧾 *제품 확정 조기경보 — 식약처 신규 보고품목*\n"
                "_경쟁사가 품목을 신고했습니다. 제품명·규격이 문서로 확정된 시점입니다._\n"
                + "\n".join(lines))
    try:
        from notifications.slack import send_text
        send_text(text_msg)
    except Exception as e:
        logger.warning("신규 보고품목 Slack 전송 실패: %s", e)


def job_mfds_items() -> None:
    """식약처 기능성화장품 보고품목 수집(제품 확정 신호). 매일.

    매일 도는 이유 — 이 API는 기간 필터가 없고 신고일 오름차순이라 **끝 페이지부터
    거꾸로** 받는다. 하루치는 한 페이지도 안 되지만 끝쪽 12페이지(약 2~3개월)를
    매번 훑는다. 같은 건은 (brand, report_seq)가 유니크라 다시 받아도 안 쌓인다.
    """
    logger.info("=== [일간] 식약처 보고품목 수집 시작 ===")
    try:
        from signals.mfds_items import run as run_mfds
        r = run_mfds()
        new = r.get("new_items", [])
        logger.info("식약처 수집 완료: %d건 훑어 %d건 매칭(신규 %d)",
                    r["scanned"], r["matched"], r["new"])
        _mark_rows("mfds_items", r["matched"])
        if new:
            _notify_new_mfds(new[:8])
    except Exception as e:
        logger.warning("식약처 보고품목 수집 실패: %s", e)
        _mark_failed("mfds_items", e)


def job_trademark() -> None:
    """KIPRIS 해외상표 수집 (진출 선행신호) + 신규 출원 조기경보. 월1회."""
    logger.info("=== [월간] KIPRIS 해외상표 수집 시작 ===")
    try:
        from signals.trademark import run as run_tm
        r = run_tm()
        new = r.get("new_filings", [])
        logger.info("해외상표 수집 완료: 저장 %d(자기출원 %d · 신규 %d)",
                    r["saved"], r.get("own", 0), len(new))
        _mark_rows("trademark", r["saved"])
        if new:
            _notify_new_trademarks(new[:8])
    except Exception as e:
        logger.warning("해외상표 수집 스킵(KIPRIS_KEY/네트워크 확인): %s", e)
        _mark_failed("trademark", e)


def _notify_intent(stat: dict) -> None:
    """국내 신규 출원 중 **디바이스·의약류**만 따로 알린다 — 사업 방향 전환 신호.

    화장품(3류)은 늘 나오니 알리면 소음이다. 10류(의료기기)·9류(전자기기)는
    그 브랜드가 하던 일과 다른 일을 시작한다는 뜻이라 크다 — 실측으로 아누아·
    달바·메디큐브가 한 분기에 나란히 10류를 냈다.
    """
    rows = stat.get("device_new") or []
    if not rows:
        return
    try:
        from notifications.slack import _post, mention_prefix
    except Exception as e:
        logger.warning("슬랙 모듈 로드 실패: %s", e)
        return
    lines = [f"{mention_prefix()}*🔧 신규 국내 상표 — 디바이스·의약 영역 {len(rows)}건*",
             "_지정상품 명세에 적힌 내용입니다. 추측이 아니라 출원인이 직접 쓴 문서예요._", ""]
    for r in rows[:10]:
        lines.append(f"• *{r['brand']}* {r['date']} {r['cls']}류 — {r['mark'] or '(도형상표)'}")
        if r.get("goods"):
            lines.append(f"    ↳ {', '.join(r['goods'][:6])}")
    try:
        _post({"text": "\n".join(lines)}, secondary=False)
    except Exception as e:
        logger.warning("국내상표 알림 실패: %s", e)


def job_trademark_kr() -> None:
    """KIPRIS 국내상표 + 지정상품 수집 (무엇을 만들려는가 신호). 주1회(월)."""
    logger.info("=== [주간] KIPRIS 국내상표·지정상품 수집 시작 ===")
    try:
        from signals.trademark_kr import run as run_kr
        r = run_kr()
        logger.info("국내상표 완료: 브랜드 %d · 출원 %d(신규 %d) · 지정상품 %d · 확인대기 %d",
                    r.get("brands", 0), r.get("filings", 0), r.get("new", 0),
                    r.get("goods", 0), r.get("pending", 0))
        _mark_rows("trademark_kr", r.get("goods", 0))
        if r.get("quota_exhausted"):
            # 조용히 넘기면 '이 브랜드는 출원이 없구나'로 오해한다.
            logger.warning("KIPRIS 월 호출 예산 소진 — 남은 %d개 브랜드는 다음 회차: %s",
                           len(r.get("not_reached") or []),
                           ", ".join((r.get("not_reached") or [])[:12]))
        _notify_intent(r)
    except Exception as e:
        logger.warning("국내상표 수집 스킵(KIPRIS_KEY/네트워크 확인): %s", e, exc_info=True)


def job_trademark_kr_catchup() -> None:
    """🔴 **더 이상 스케줄에 걸지 않는다**(2026-11-16). 수동 실행용으로만 남긴다.

    원래는 전수 백필을 며칠에 나눠 받으려고 만들었다. 두 가지가 틀렸다.

    ① 한도가 일일이 아니라 **월간 1,000건**이었다. "내일이면 풀린다"는 전제로
       매일 돌렸는데 11-12~11-16 닷새 내내 호출 1번씩만 버리고 끝났다.
    ② 애초에 **과거 상표를 백필할 이유가 없다.** 상표는 '앞으로 뭐가 나오나'를
       보는 선행신호다. 매주 긁으면 그게 그대로 히스토리가 된다.

    그런데 backlog()는 '출원을 한 건도 못 받은 브랜드'를 밀린 것으로 센다 —
    백필을 안 하면 그 브랜드들이 **영원히** 밀린 것으로 남아 매일 헛돈다.
    그래서 끈다. 나중에 호출 건수를 사서 과거까지 채우려면 수동으로
    `run(only_backlog=True, first_days=730)` 을 부르면 된다.
    """
    try:
        from signals.trademark_kr import run as run_kr
        r = run_kr(only_backlog=True)
        if not r.get("brands") and not r.get("no_applicant"):
            return                                   # 밀린 것 없음 — 조용히 끝낸다
        logger.info("=== [일간] 국내상표 밀린 수집: 브랜드 %d · 출원 %d(신규 %d) · 지정상품 %d ===",
                    r.get("brands", 0), r.get("filings", 0), r.get("new", 0), r.get("goods", 0))
        if r.get("quota_exhausted"):
            logger.warning("KIPRIS 월 호출 예산 소진 — 남은 %d개는 다음 회차: %s",
                           len(r.get("not_reached") or []),
                           ", ".join((r.get("not_reached") or [])[:12]))
        _notify_intent(r)
    except Exception as e:
        logger.warning("국내상표 밀린 수집 스킵: %s", e, exc_info=True)


def job_score_snapshot() -> None:
    """브랜드 종합스코어·모멘텀·리테일 순위 주간 스냅샷 (시계열 추세용). 주1회."""
    logger.info("=== [주간] 브랜드 스코어 스냅샷 시작 ===")
    try:
        from storage.models import get_session
        from analytics.history import snapshot_now
        s = get_session()
        try:
            n = snapshot_now(s)
            logger.info("스코어 스냅샷 완료: %d개 브랜드", n)
            _mark_rows("score_snapshot", n)
        finally:
            s.close()
    except Exception as e:
        logger.warning("스코어 스냅샷 스킵: %s", e)
        _mark_failed("score_snapshot", e)


def _trends_days() -> str:
    """구글 트렌드 수집 요일. 지역 배정표(GEO_DAY)에서 뽑는다.

    손으로 'mon,wed,fri'라고 적어 두면 배정표를 고쳤을 때 조용히 어긋난다 —
    요일은 셋인데 지역이 넷이 되면 한 지역이 영영 안 받히는 식이다.
    """
    try:
        from signals.google_trends import _geo_days
        return _geo_days()
    except Exception:
        return "mon,wed,fri"


def _trends_geo_label() -> str:
    """잡 이름에 쓸 '월=GLOBAL · 수=US · 금=JP' 문자열."""
    try:
        from signals.google_trends import GEO_DAY, GEOS
        ko = ("월", "화", "수", "목", "금", "토", "일")
        return " · ".join("%s=%s" % (ko[i], GEOS[GEO_DAY[i]]) for i in sorted(GEO_DAY))
    except Exception:
        return "회차당 1개 지역"


def _amazon_countries() -> int:
    """아마존 수집 대상 나라 수. 잡 이름에 쓴다 — 손으로 적으면 늘 늦는다."""
    try:
        from signals.retail_ranking import AMAZON_SITES
        return len(AMAZON_SITES)
    except Exception:
        return 0


def job_retail_ranking() -> None:
    """아마존 베스트셀러 리테일 랭킹 수집 (실판매 성과 = '잘 나간다' 신호). 매일."""
    logger.info("=== [매일] 아마존 리테일 랭킹 수집 시작 (%d개국) ===", _amazon_countries())
    try:
        from signals.retail_ranking import run as run_retail
        r = run_retail()
        logger.info("리테일 랭킹 수집 완료: 저장 %d(모니터링 %d) · 브랜드 %d",
                    r.get("captured", 0), r.get("monitored", 0), len(r.get("by_brand", {})))
        _mark_rows("retail_ranking", r.get("captured", 0))
        ping_dashboard_refresh()
    except Exception as e:
        logger.warning("리테일 랭킹 수집 스킵(네트워크/차단 확인): %s", e)
        _mark_failed("retail_ranking", e)


def job_self_oliveyoung() -> None:
    """자사(셀퓨전씨) 올영 성과 수집 — 경쟁사 대비 위치 기준선. 매일."""
    logger.info("=== [매일] 자사 올영 성과 수집 시작 ===")
    try:
        from signals.self_oliveyoung import run as run_self_oy
        r = run_self_oy()
        logger.info("자사 올영 성과: 제품 %d", r.get("products", 0))
        ping_dashboard_refresh()
    except Exception as e:
        logger.warning("자사 올영 성과 수집 스킵: %s", e)


def job_ingredient_intel() -> None:
    """제품 전성분 인텔 — 전성분→효능→대응각 LLM 요약. 주1회(LLM 비용). 전성분 툴 없으면 추정."""
    logger.info("=== [주간] 제품 전성분 인텔 시작 ===")
    try:
        from signals.ingredient_intel import run as run_ing
        r = run_ing()
        logger.info("전성분 인텔 완료: %d개(실측 %d·추정 %d)",
                    r.get("enriched", 0), r.get("real", 0), r.get("estimated", 0))
        _mark_rows("ingredient_intel", r.get("enriched", 0))
        ping_dashboard_refresh()
    except Exception as e:
        logger.warning("전성분 인텔 스킵: %s", e)


def job_youtube_buzz() -> None:
    """유튜브 소셜 버즈 보정 — 오늘 지표 없는 브랜드(주로 Tier2)만 채워 전 브랜드 일별 시계열 확보."""
    logger.info("=== [매일] 유튜브 버즈 보정 시작 ===")
    try:
        from signals.youtube_buzz import run as run_buzz
        r = run_buzz()
        logger.info("유튜브 버즈 보정: 대상중 %d건 수집(이미완료 %d)",
                    r.get("collected", 0), r.get("skipped", 0))
        _mark_rows("youtube_buzz", r.get("collected", 0))
    except Exception as e:
        logger.warning("유튜브 버즈 보정 스킵: %s", e)
        _mark_failed("youtube_buzz", e)


def job_brand_discovery() -> None:
    """신흥 브랜드 발견 — 광역 뉴스에서 미등록 브랜드 탐지 → 슬랙 후보 제안(주1회). 승인은 봇에서."""
    logger.info("=== [주간] 신흥 브랜드 발견 시작 ===")
    try:
        from signals.brand_discovery import run as run_disc
        r = run_disc()
        logger.info("신흥 브랜드 발견: 헤드라인 %d · 신규 후보 %d",
                    r.get("headlines", 0), len(r.get("new", [])))
    except Exception as e:
        logger.warning("신흥 브랜드 발견 스킵: %s", e)
        _mark_failed("brand_discovery", e)


def job_device_watch() -> None:
    """디바이스 진출 감시 — 스킨케어로 보던 브랜드가 기기를 내면 슬랙 제안(주1회)."""
    logger.info("=== [주간] 디바이스 진출 감시 시작 ===")
    try:
        from signals.device_watch import run as run_dw
        r = run_dw()
        logger.info("디바이스 진출 감시: 신호 %d · 신규 %d",
                    len(r.get("found", [])), len(r.get("new", [])))
    except Exception as e:
        logger.warning("디바이스 진출 감시 스킵: %s", e)


def job_self_collection() -> None:
    """자사(셀퓨전씨) 뉴스 수집 — 경쟁사 대비 기준선(baseline). is_self=True로 분리 저장.

    경쟁사 집계 쿼리는 is_self 제외라 섞이지 않음. KR + 주요 수출시장에서 매일.
    """
    from config.brands import SELF_BRANDS
    logger.info("=== [매일] 자사(셀퓨전씨) 수집 시작 ===")
    self_countries = ["KR", "US", "JP", "VN", "TH", "SG"]
    try:
        saved = 0
        for brand in SELF_BRANDS:
            for country in self_countries:
                try:
                    st = run_pipeline(brand, country)
                    saved += st.saved
                except Exception as e:
                    logger.warning("자사 수집 오류 [%s/%s]: %s", brand, country, e)
        logger.info("자사 수집 완료: 신규 %d건", saved)
        _mark_rows("self_collection", saved)
        ping_dashboard_refresh()
    except Exception as e:
        logger.warning("자사 수집 스킵: %s", e)


def job_oliveyoung_ranking() -> None:
    """올리브영 국내 랭킹 수집(국내 최대 H&B 채널·시계열). 원격 채널 MCP 프록시. 매일."""
    logger.info("=== [매일] 올리브영 국내 랭킹 수집 시작 ===")
    try:
        from signals.oliveyoung_channel import run as run_oy
        r = run_oy()
        logger.info("올영 랭킹 수집 완료: 저장 %d · 모니터링 %d · 자사 %d · 브랜드 %d",
                    r.get("captured", 0), r.get("monitored", 0),
                    r.get("ours", 0), len(r.get("brands", {})))
        _mark_rows("oliveyoung_ranking", r.get("captured", 0))
        ping_dashboard_refresh()
    except Exception as e:
        logger.warning("올영 랭킹 수집 스킵(원격 MCP/네트워크 확인): %s", e)
        _mark_failed("oliveyoung_ranking", e)


def job_profile_sync() -> None:
    """Cafe24 → 자사 제품 라인 자동 동기화 (company_profile.md). 실패해도 파이프라인 무영향."""
    logger.info("=== 자사 제품 프로필 동기화 시작 ===")
    try:
        from analytics.product_sync import sync_company_profile
        sync_company_profile()
        logger.info("=== 제품 프로필 동기화 완료 ===")
    except Exception as e:
        logger.warning("제품 프로필 동기화 스킵(자격증명·연결 확인): %s", e)


def job_semantic_dedup() -> None:
    """의미 임베딩 기반 중복 병합 (매일 수집 후). 대표 외 is_duplicate 플래그."""
    logger.info("=== 의미 중복 병합 시작 ===")
    from deduplication.semantic_dedup import dedup_recent
    session = get_session()
    try:
        r = dedup_recent(session, days=10)
        logger.info("의미 중복 병합 완료: 임베딩 %d / 클러스터 %d / 중복 %d건",
                    r["embedded"], r["clusters"], r["marked"])
        # 판정이 끝난 뒤 보존기간 지난 임베딩을 비운다(용량 증가 억제).
        from deduplication.semantic_dedup import prune_embeddings
        prune_embeddings(session)
    except Exception as e:
        logger.error("의미 중복 병합 오류: %s", e)
    finally:
        session.close()


def job_weekly_dedup() -> None:
    """제목 유사도 기반 중복 쌍 기록."""
    logger.info("=== 주간 중복 정리 시작 ===")
    session = get_session()
    try:
        recent = get_recent_titles(session, days=7)
        count = 0
        for i in range(len(recent)):
            for j in range(i + 1, len(recent)):
                id1, title1 = recent[i]
                id2, title2 = recent[j]
                score = title_similarity(title1, title2)
                if score >= TITLE_SIMILARITY_THRESHOLD:
                    save_dedup_candidate(session, id1, id2, score)
                    count += 1
        logger.info("중복 후보 %d쌍 기록 완료", count)
        _prune_collection_runs(session)
    except Exception as e:
        logger.error("주간 중복 정리 오류: %s", e)
        _mark_failed("weekly_dedup", e)
    finally:
        session.close()
    logger.info("=== 주간 중복 정리 완료 ===")


def _prune_collection_runs(session, keep_days: int = 90) -> None:
    """수집 실행 로그 정리. 5만 행까지 쌓여 있었다 — 진단은 최근 것만 본다."""
    from sqlalchemy import text
    from config.settings import DB_SCHEMA
    try:
        n = session.execute(text(
            f"DELETE FROM {DB_SCHEMA}.collection_runs "
            f"WHERE run_at < NOW() - INTERVAL '{int(keep_days)} days'")).rowcount
        session.commit()
        if n:
            logger.info("수집 로그 정리: %d행 삭제(%d일 초과)", n, keep_days)
    except Exception as e:
        session.rollback()
        logger.warning("수집 로그 정리 실패: %s", e)


def _on_job_error(event) -> None:
    """잡이 예기치 않게 크래시하면 AI 파수꾼이 traceback 원인·수정방향 진단→슬랙.

    🔴 여기도 `_on_job_executed` 와 똑같이 **재시도 잡 이름을 원래 이름으로 되돌린다.**
    안 그러면 'google_trends__retry' 라는 유령 잡 이름으로 기록이 남아, 신호등은
    원래 잡이 성공한 적 없는 줄 알고 계속 🔴 를 띄운다.
    그리고 **예외로 죽은 잡도 한 번 더 돌린다** — DNS 한 번 끊기거나 DB 가 잠깐
    느린 것이 가장 흔한 크래시 사유이고, 그건 20분 뒤면 대개 지나가 있다.
    """
    try:
        jid = getattr(event, "job_id", "?")
        retry = jid.endswith("__retry")
        base = jid[:-7] if retry else jid
        why = str(getattr(event, "exception", ""))[:400]
        from scheduler.watchdog import diagnose_failure
        diagnose_failure(base, getattr(event, "exception", Exception("unknown")),
                         getattr(event, "traceback", "") or "")
        _log_job_run(base, ok=False, detail=("재시도: " + why) if retry else why)
        if not retry:
            _schedule_retry(base, why)
    except Exception as e:
        logger.warning("job error 리스너 처리 실패: %s", e)



def job_signals_digest() -> None:
    """신호등 다이제스트 — 잡마다 날아오던 알림을 모아서 하루 두 번만.

    🔴 **아침은 문제가 없어도 보낸다.** 저녁은 문제 있을 때만.
    아무 문제가 없을 때 아무것도 안 보내면, '전부 정상'과 '다이제스트가 고장나서
    안 온다'가 화면상 **똑같아진다** — 그게 지금 고치려는 바로 그 병이다.
    아침 한 통이 "이 알림 체계는 살아 있다"는 증거 노릇을 한다.
    저녁까지 매일 두 통이면 그건 또 소음이라, 저녁은 조용히 둔다.
    """
    from datetime import datetime
    try:
        from scheduler.health import summary
        from notifications.slack import send_text
        se = get_session()
        try:
            d = summary(se)
        finally:
            se.close()
        c, rows = d["counts"], d["rows"]
        bad = [r for r in rows if r["color"] in ("red", "yellow")]
        morning = datetime.now().hour < 12
        if not bad and not morning:
            logger.info("신호등 다이제스트: 이상 없음 — 저녁은 생략")
            return
        if not bad:
            n_ax = sum(1 for r in rows if r.get("kind") == "axis")
            send_text("🟢 *수집 신호등 — 전부 정상*\n"
                      "항목 %d개(스케줄러 + 잡 %d개 + 축 %d개) 모두 제때 돌았고 받은 양도 "
                      "평소치입니다." % (len(rows), len(rows) - 1 - n_ax, n_ax))
            logger.info("신호등 다이제스트 전송: 전부 정상(%d개)", len(rows))
            return
        ico = {"red": "🔴", "yellow": "🟡"}
        lines = ["%s *%s* — %s%s" % (ico[r["color"]], r["label"], r["headline"],
                                     ("\n    ↳ " + r["volume"]) if r["volume"] else "")
                 for r in bad[:10]]
        head = "🔴 *수집 신호등 — 손봐야 할 것 %d건* (🔴%d · 🟡%d / 전체 %d)" % (
            len(bad), c["red"], c["yellow"], len(rows))
        tail = ("\n\n_수집_ 이 🔴면 그날 데이터는 복구가 안 됩니다. _가공_ 은 다시 돌리면 됩니다."
                "\n자세한 건 대시보드 ‘점검’ 탭, 또는 저를 불러 `상태` 라고 물어보세요.")
        send_text(head + "\n" + "\n".join(lines) + tail)
        logger.info("신호등 다이제스트 전송: 🔴%d · 🟡%d", c["red"], c["yellow"])
    except Exception as e:
        logger.warning("신호등 다이제스트 실패: %s", e)
        _mark_failed("signals_digest", e)


def _ensure_job_log(session) -> None:
    from sqlalchemy import text
    session.execute(text("""
        CREATE TABLE IF NOT EXISTS rival_intel.job_runs (
            job_id      VARCHAR(60) NOT NULL,
            ran_at      TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
            ok          BOOLEAN NOT NULL DEFAULT TRUE,
            detail      TEXT,
            PRIMARY KEY (job_id, ran_at)
        )
    """))
    # 🔴 `ADD COLUMN IF NOT EXISTS` 를 그냥 때리지 않는다. 아무것도 안 바꿔도
    #    테이블 배타잠금을 잡아서, 대시보드가 조회 중이면 statement timeout 으로
    #    수집 한 회차가 통째로 날아간 적이 있다. 먼저 물어보고 없을 때만 건다
    #    (signals/trademark_kr.py 가 쓰는 패턴과 같다).
    have = session.execute(text(
        "SELECT 1 FROM information_schema.columns WHERE table_schema='rival_intel' "
        "AND table_name='job_runs' AND column_name='row_count'")).fetchone()
    if not have:
        session.execute(text("ALTER TABLE rival_intel.job_runs ADD COLUMN row_count INTEGER"))
    session.commit()


def _log_job_run(job_id: str, ok: bool = True, detail: str = "",
                 rows: "int | None" = None) -> None:
    """잡 실행 이력 기록.

    지금까지는 실패(EVENT_JOB_ERROR)만 잡고 '아예 안 돌았다'는 못 잡았다. 월간 잡은
    한 번 걸러도 한 달을 모른다 — 실제로 상표 수집이 9/4에 안 돌았는데 25일 뒤
    수동 점검에서야 발견했다. 파수꾼이 이 이력을 보고 미실행을 감지한다.
    """
    from sqlalchemy import text
    try:
        se = get_session()
        try:
            _ensure_job_log(se)
            se.execute(text("INSERT INTO rival_intel.job_runs (job_id, ok, detail, row_count) "
                            "VALUES (:j, :o, :d, :r)"),
                       {"j": job_id[:60], "o": bool(ok), "d": (detail or "")[:500],
                        "r": rows})
            se.commit()
        finally:
            se.close()
    except Exception as e:
        logger.warning("잡 이력 기록 실패 [%s]: %s", job_id, e)


# 🔴 **"돌았다"와 "됐다"는 다른 말이다.**
#
# 잡 함수는 전부 자기 예외를 삼키고 logger.warning 한 줄 남긴 뒤 정상 종료한다.
# 그러면 APScheduler는 EVENT_JOB_ERROR가 아니라 EVENT_JOB_EXECUTED를 쏘고,
# 아래 리스너가 job_runs에 ok=True를 적는다 — 실제로는 아무것도 못 했는데.
#
# 2026-11-10 06:00 모멘텀 잡이 그랬다. DNS가 죽어 DB에 닿지도 못했는데
# "모멘텀 계산 완료 / executed successfully"로 끝났다. 그날은 _log_job_run
# 자체도 DB를 못 찾아 기록이 안 남은 덕에 파수꾼이 '미실행'으로 걸렀을 뿐,
# DB만 멀쩡했으면 ok=True가 남고 2주간 아무도 몰랐을 것이다.
#
# 그래서 잡이 스스로 실패를 삼킬 때는 여기에 흔적을 남긴다. 성공 이벤트가
# 와도 이 흔적이 있으면 ok=False로 적는다.
_JOB_FAILED: dict[str, str] = {}


def _mark_failed(job_id: str, e: Exception) -> None:
    """예외를 직접 삼키는 잡이 호출 — 그래도 '성공'으로 기록되지 않게."""
    _JOB_FAILED[job_id] = str(e)[:400] or e.__class__.__name__


# 🔴 **회차별로 '얼마나 받았는지'를 남긴다.** 신호등이 양을 보려면 이게 있어야 한다.
#
# 데이터 테이블의 날짜별 행수로는 못 잰다. 구글·네이버 트렌드는 같은 행을 계속
# 덮어쓰는데 그때 `fetched_at`도 같이 옮겨간다 — 즉 **과거 회차의 양이 현재
# 회차로 빨려 들어간다.** 실측(2026-12-23): 12-21 11,590행 / 12-18 514행 /
# 12-17 240행. 12-18이 514행이라서가 아니라, 그날 받은 6,000행 대부분이
# 그 뒤 회차로 끌려가서 514만 남은 것이다. 이 수치로 비교하면 아무 의미가 없다.
#
# 반대로 올영·리테일처럼 날짜가 키에 들어가는 테이블은 날짜별 행수가 곧 회차 양이다.
# 그래서 신호등은 **여기 기록을 먼저 보고, 없으면 데이터 테이블로 넘어간다.**
_JOB_ROWS: dict[str, int] = {}


def _mark_rows(job_id: str, n) -> None:
    """이번 회차에 받은 양. 잡이 '완료' 로그를 찍는 자리에서 같이 부른다."""
    try:
        _JOB_ROWS[job_id] = int(n or 0)
    except Exception:
        pass


# ── 자동 재시도 ───────────────────────────────────────────────────────────
#
# 한 번 미끄러진 수집은 다음 차례까지 통째로 비는데, 그 '다음 차례'가 주 1회인
# 축도 있다(구글 트렌드는 지역당 주 1회다). 그래서 실패한 회차는 한 번 더 받는다.
#
# 🔴 **무작정 다시 때리면 더 나빠지는 실패가 있다.** 429·할당 초과가 그렇다 —
#    막힌 문을 20분 뒤에 또 두드리면 차단이 길어지고, KIPRIS·유튜브처럼 월·일
#    할당이 걸린 데는 남은 몫을 재시도가 까먹는다. 그런 실패는 **다시 안 한다.**
#
# 그리고 재시도는 **하루 한 번뿐**이다. 두 번째로 같은 잡이 실패하면 그건
# 일시적인 게 아니라 고장이므로, 또 돌리는 대신 사람을 부른다.
_RETRY_AFTER_MIN = 20

# 다시 때려도 되는 잡 — 네트워크·스크랩 실패가 대부분이고 외부 할당이 없다.
# (상표·수출통계·DART·유튜브는 **일부러 뺐다.** 전부 외부 할당이 걸려 있어
#  재시도가 남은 몫을 깎는다. KIPRIS 는 월 1,000건이 전부다.)
_RETRYABLE = {
    "google_trends", "oliveyoung_ranking", "self_oliveyoung", "retail_ranking",
    "search_trends", "self_collection", "naver_consensus", "ingredient_intel",
    "mfds_items", "brand_discovery",
}

# 이 말이 실패 사유에 들어 있으면 재시도하지 않는다 — 때릴수록 나빠진다.
_NO_RETRY_WORDS = ("429", "quota", "rate limit", "ratelimit", "too many requests",
                   "할당", "초과", "403", "unauthorized", "401")

_SCHED = None               # 재시도 예약에 필요하다. create_scheduler() 가 채운다.


def _retried_today(job_id: str) -> bool:
    from sqlalchemy import text
    try:
        se = get_session()
        try:
            r = se.execute(text(
                "SELECT COUNT(*) FROM rival_intel.job_runs "
                "WHERE job_id = :j AND detail LIKE '재시도%%' "
                "AND ran_at > NOW() - interval '20 hours'"), {"j": job_id}).fetchone()
            return bool(r and r[0])
        finally:
            se.close()
    except Exception:
        return True          # 못 세면 재시도하지 않는다 — 모르는 채로 또 때리지 않는다


def _schedule_retry(job_id: str, why: str) -> None:
    if _SCHED is None or job_id not in _RETRYABLE:
        return
    low = (why or "").lower()
    if any(w in low for w in _NO_RETRY_WORDS):
        logger.warning("[%s] 재시도 안 함 — 다시 때리면 더 나빠지는 실패다: %s",
                       job_id, (why or "")[:120])
        return
    if _retried_today(job_id):
        logger.warning("[%s] 오늘 이미 재시도했는데 또 실패 — 일시적 장애가 아니다. 사람이 봐야 한다.",
                       job_id)
        try:
            from notifications.slack import notify_ops
            notify_ops("수집 잡이 재시도 후에도 실패: %s" % job_id,
                       "오늘 한 번 다시 돌렸는데 또 실패했습니다. 자동 재시도는 여기서 멈춥니다.\n"
                       "사유: %s" % (why or "(미상)")[:300])
        except Exception:
            pass
        return
    job = _SCHED.get_job(job_id)
    if job is None:
        return
    from datetime import datetime, timedelta
    from apscheduler.triggers.date import DateTrigger
    when = datetime.now() + timedelta(minutes=_RETRY_AFTER_MIN)
    try:
        _SCHED.add_job(job.func, trigger=DateTrigger(run_date=when),
                       id=job_id + "__retry", name="[재시도] " + (job.name or job_id),
                       max_instances=1, coalesce=True, replace_existing=True)
        logger.info("[%s] 실패 — %d분 뒤 한 번 더 돌린다(%s)",
                    job_id, _RETRY_AFTER_MIN, when.strftime("%H:%M"))
    except Exception as e:
        logger.warning("[%s] 재시도 예약 실패: %s", job_id, e)


def _on_job_executed(event) -> None:
    try:
        jid = getattr(event, "job_id", "?")
        # 재시도 잡은 **원래 잡 이름으로** 기록한다. 잡 함수가 _mark_failed/_mark_rows 를
        # 부를 때 쓰는 이름이 원래 id 라서, 안 맞추면 실패·양이 통째로 유실된다.
        retry = jid.endswith("__retry")
        base = jid[:-7] if retry else jid
        why = _JOB_FAILED.pop(base, None)
        rows = _JOB_ROWS.pop(base, None)
        detail = why or ""
        if retry:
            detail = "재시도: " + (why or "성공")
        _log_job_run(base, ok=(why is None), detail=detail, rows=rows)
        if why and not retry:
            _schedule_retry(base, why)
    except Exception:
        pass


def create_scheduler() -> BackgroundScheduler:
    global _SCHED
    scheduler = BackgroundScheduler(timezone="Asia/Seoul")
    _SCHED = scheduler          # 실패한 잡을 한 번 더 예약할 때 쓴다(_schedule_retry)
    scheduler.add_listener(_on_job_error, EVENT_JOB_ERROR)      # 실패 자동진단
    scheduler.add_listener(_on_job_executed, EVENT_JOB_EXECUTED)  # 실행 이력(미실행 감지용)

    # 매일 09:00 & 17:00 KST — 하루 2회 수집(오전·저녁) → HIGH 속보를 오전/저녁 두 번 포착
    #
    # 저녁은 원래 18:00 이었다. 한 회차가 2시간 안팎이라(29개 브랜드 기준 1h42~2h05)
    # 20:00 주간 풀스캔과 꼬리가 겹쳤다 — 11-13 에 실제로 20:05 종료로 겹쳤다.
    # 모멘텀 승급으로 Tier1 이 34개가 되면서 상습적으로 겹치게 돼 한 시간 당긴다.
    # 수집 둘이 동시에 돌면 OpenAI 호출이 몰려 크레딧 소진·레이트리밋을 부른다.
    scheduler.add_job(
        job_daily_tier1,
        trigger=CronTrigger(hour="9,17", minute=0),
        id="daily_tier1",
        name="[일별] Tier1 브랜드x국가 수집 (오전·저녁)",
        max_instances=1,
        coalesce=True,
    )

    # 풀스캔을 월·화·수 20:00 세 밤으로 나눈다. 한 번에 다 돌면 하룻밤에
    # 못 끝나고, 재시작(설정 변경 시 필수)에 죽으면 뒤쪽 브랜드가 통째로
    # 안 걷힌다 — 실제로 디바이스 9곳이 기사 0건이었다. 조각마다 20곳
    # 안팎이라 자정 전후로 끝난다. 커버리지는 그대로 '주 1회'다.
    for _c, _dow in enumerate(("mon", "tue", "wed")):
        scheduler.add_job(
            job_weekly_full,
            trigger=CronTrigger(day_of_week=_dow, hour=20, minute=0),
            id=f"weekly_full_{_c}",
            name=f"[주간] 브랜드x국가 풀스캔 {_c + 1}/{FULLSCAN_CHUNKS}",
            kwargs={"chunk": _c},
            max_instances=1,
            coalesce=True,
        )

    # 매주 목요일 06:00 KST — 모멘텀 계산 + 티어 승급/강등.
    # 원칙은 "풀스캔이 끝난 뒤에 계산한다"이다. 풀스캔 전에 계산하면 그 주에
    # 모은 데이터가 다음 주에나 티어에 반영돼 판정이 일주일씩 밀린다.
    # 풀스캔을 월·화·수 세 밤으로 나눴으니 그 기준점도 화→목으로 옮긴다.
    # 화요일에 두면 월요일 조각 하나만 보고 티어를 올리고 내리게 된다.
    scheduler.add_job(
        job_weekly_momentum,
        trigger=CronTrigger(day_of_week="thu", hour=6, minute=0),
        id="weekly_momentum",
        name="[주간] 브랜드 모멘텀 계산",
        max_instances=1,
        coalesce=True,
    )

    # 매일 11:00 KST — 유튜브 버즈 보정(아침 수집 뒤라 Tier1은 이미 완료 → Tier2만 채움)
    scheduler.add_job(
        job_youtube_buzz,
        trigger=CronTrigger(hour=11, minute=0),
        id="youtube_buzz",
        name="[매일] 유튜브 버즈 보정(전 브랜드 커버)",
        max_instances=1,
        coalesce=True,
    )

    # 매일 09:10 KST — 신흥 브랜드 발견(미등록 브랜드 탐지 → 슬랙 후보 제안).
    # 주 1회였을 때는 '다른 날 재등장' 확인에 2주가 걸렸다. 매일 돌리면 이틀이면 된다.
    # 비용은 RSS + gpt-4o-mini 1회라 무시할 수준이다.
    scheduler.add_job(
        job_brand_discovery,
        trigger=CronTrigger(hour=9, minute=10),
        id="brand_discovery",
        name="[일별] 신흥 브랜드 발견",
        max_instances=1,
        coalesce=True,
    )

    # 목요일 09:20 KST — 디바이스 진출 감시. 풀스캔(Tier2 포함)이 전부 끝난
    # 뒤라야 스킨케어 브랜드의 기기 출시 기사가 들어와 있다. 풀스캔이 월·화·수
    # 세 밤으로 나뉘었으므로 화요일에 두면 3분의 1만 보고 판단하게 된다.
    scheduler.add_job(
        job_device_watch,
        trigger=CronTrigger(day_of_week="thu", hour=9, minute=20),
        id="device_watch",
        name="[주간] 디바이스 진출 감시",
        max_instances=1,
        coalesce=True,
    )

    # 월·목 07:00 KST — 네이버 검색 트렌드 수집(국내 수요 신호). 월요일분은 주간 브리핑(08:00) 전.
    scheduler.add_job(
        job_search_trends,
        trigger=CronTrigger(day_of_week="mon,thu", hour=7, minute=0),
        id="search_trends",
        name="[주2회] 네이버 검색 트렌드 수집",
        max_instances=1,
        coalesce=True,
    )

    # 09:30 · 18:30 KST — 수집 신호등 다이제스트.
    # 잡마다 끝날 때 알림을 쏘던 걸 여기로 모은다. 아침은 이상이 없어도 한 통
    # 보내 '알림 체계가 살아 있다'를 증명하고, 저녁은 이상이 있을 때만 보낸다.
    scheduler.add_job(
        job_signals_digest,
        trigger=CronTrigger(hour="9,18", minute=30),
        id="signals_digest",
        name="[하루2회] 수집 신호등 다이제스트",
        max_instances=1,
        coalesce=True,
    )

    # 07:20 KST — 구글 트렌드 수집 + 검색 급등 알림.
    # 요일은 손으로 적지 않는다. 한 회차에 지역 하나만 받으므로 요일과 지역이
    # 1:1로 묶여 있고, 둘이 어긋나면 그 지역이 조용히 굶는다(GEO_DAY가 단일 출처).
    scheduler.add_job(
        job_google_trends,
        trigger=CronTrigger(day_of_week=_trends_days(), hour=7, minute=20),
        id="google_trends",
        name="[주3회] 구글 트렌드 수집·급등감지(%s)" % _trends_geo_label(),
        max_instances=1,
        coalesce=True,
    )

    # 매월 3일 06:30 KST — 관세청 화장품 수출통계(성과 신호). 관세청 월1회 갱신.
    scheduler.add_job(
        job_export_stats,
        trigger=CronTrigger(day=3, hour=6, minute=30),
        id="export_stats",
        name="[월간] 관세청 화장품 수출통계 수집",
        max_instances=1,
        coalesce=True,
    )

    # 매일 08:30 KST — 적중표. 아침 브리핑(08:00) 직후라 그날 짚은 항목이 바로 들어간다.
    scheduler.add_job(
        job_watch_scoreboard,
        trigger=CronTrigger(hour=8, minute=30),
        id="watch_scoreboard",
        name="[일간] 적중표 추출·채점",
        max_instances=1,
        coalesce=True,
    )

    # 매주 목 07:10 KST — 네이버 컨센서스(추정 실적). 증권사 전망은 실적 발표
    # 전후로 바뀌므로 월1회는 늦고, 매일은 의미 없는 호출이라 주1회로 둔다.
    scheduler.add_job(
        job_naver_consensus,
        trigger=CronTrigger(day_of_week="thu", hour=7, minute=10),
        id="naver_consensus",
        name="[주간] 네이버 컨센서스(추정 실적)",
        max_instances=1,
        coalesce=True,
    )

    # 매월 4일·19일 06:40 KST — DART 경쟁사 재무(성과 신호). 수출통계(3일) 다음날.
    # 19일을 함께 도는 이유: 분기보고서 법정기한이 분기말+45일(11/14, 5/15 등)이라
    # 4일만 돌면 최대 3주 늦게 잡힌다. 19일을 끼우면 지연이 닷새로 줄어든다.
    scheduler.add_job(
        job_dart_financials,
        trigger=CronTrigger(day="4,19", hour=6, minute=40),
        id="dart_financials",
        name="[월2회] DART 경쟁사 재무 수집",
        max_instances=1,
        coalesce=True,
    )

    # 매일 06:45 KST — DART 경쟁사 공시(사건 신호). 재무(월2회)와 별개다.
    # 매일 도는 이유: 인수·공급계약·불성실공시는 아무 날에나 뜨고 늦으면 값이 없다.
    # 같은 공시는 rcept_no 가 PK 라 재수집해도 중복이 안 쌓인다 — 90일 창을 매일 훑어도
    # 새로 들어오는 것만 센다.
    scheduler.add_job(
        job_dart_filings,
        trigger=CronTrigger(hour=6, minute=45),
        id="dart_filings",
        name="[일간] DART 경쟁사 공시 수집",
        max_instances=1,
        coalesce=True,
    )

    # 매일 07:00 KST — 식약처 보고품목(제품 확정 신호). DART 다음, 국내상표 앞.
    # 이 신호는 기사보다 앞선다 — 신고만 돼 있고 기사가 없는 브랜드가 실제로 있다.
    scheduler.add_job(
        job_mfds_items,
        trigger=CronTrigger(hour=7, minute=0),
        id="mfds_items",
        name="[일간] 식약처 보고품목 수집",
        max_instances=1,
        coalesce=True,
    )

    # 매월 4일 06:50 KST — KIPRIS 해외상표(진출 선행신호). DART 다음.
    scheduler.add_job(
        job_trademark,
        trigger=CronTrigger(day=4, hour=6, minute=50),
        id="trademark",
        name="[월간] KIPRIS 해외상표 수집",
        max_instances=1,
        coalesce=True,
    )

    # 매주 월 07:10 KST — KIPRIS 국내상표 + 지정상품('무엇을 만들려는가' 신호).
    # 해외상표(월1회)보다 자주 본다 — 국내 출원이 해외보다 앞서기 때문이다.
    scheduler.add_job(
        job_trademark_kr,
        trigger=CronTrigger(day_of_week="mon", hour=7, minute=10),
        id="trademark_kr",
        name="[주간] KIPRIS 국내상표·지정상품",
        max_instances=1,
        coalesce=True,
    )

    # 🔴 [일간] KIPRIS 국내상표 밀린 수집(trademark_kr_catchup)은 **뺐다**(2026-11-16).
    # "한도가 자정에 풀린다"는 전제로 05:00에 걸어뒀는데, 한도는 일일이 아니라
    # 월간이었다. 게다가 과거 상표는 백필할 이유가 없어서 backlog()가 영원히
    # 비지 않는다. 자세한 사정은 job_trademark_kr_catchup 독스트링에 적었다.
    # 함수는 수동 실행용으로 남아 있다.

    # 매일 06:20 KST — 아마존 리테일 랭킹(실판매 성과·시계열). 랭킹 매일 변동 + 추세 축적.
    scheduler.add_job(
        job_retail_ranking,
        trigger=CronTrigger(hour=6, minute=20),
        id="retail_ranking",
        # 나라 수는 세어서 적는다. '9개국'이라고 박아 뒀더니 13개국이 된 뒤에도
        # 로그가 9개국이라고 말했다 — 손으로 적은 숫자는 늘 늦는다.
        name="[매일] 아마존 리테일 랭킹 수집(%d개국)" % _amazon_countries(),
        max_instances=1,
        coalesce=True,
    )

    # 매일 06:30 KST — 올리브영 국내 랭킹(국내 최대 H&B 채널·시계열). 원격 채널 MCP 프록시.
    scheduler.add_job(
        job_oliveyoung_ranking,
        trigger=CronTrigger(hour=6, minute=30),
        id="oliveyoung_ranking",
        name="[매일] 올리브영 국내 랭킹 수집",
        max_instances=1,
        coalesce=True,
    )

    # 매일 05:30 KST — 자사(셀퓨전씨) 뉴스 수집(경쟁사 기준선). is_self로 분리 저장.
    scheduler.add_job(
        job_self_collection,
        trigger=CronTrigger(hour=5, minute=30),
        id="self_collection",
        name="[매일] 자사(셀퓨전씨) 수집",
        max_instances=1,
        coalesce=True,
    )

    # 매일 06:40 KST — 자사(셀퓨전씨) 올영 성과(경쟁사 대비 위치 기준선).
    scheduler.add_job(
        job_self_oliveyoung,
        trigger=CronTrigger(hour=6, minute=40),
        id="self_oliveyoung",
        name="[매일] 자사 올영 성과 수집",
        max_instances=1,
        coalesce=True,
    )

    # 매주 화요일 07:20 KST — 제품 전성분 인텔(전성분→효능→대응각). 올영 수집 후, LLM.
    scheduler.add_job(
        job_ingredient_intel,
        trigger=CronTrigger(day_of_week="tue", hour=7, minute=20),
        id="ingredient_intel",
        name="[주간] 제품 전성분 인텔",
        max_instances=1,
        coalesce=True,
    )

    # 매주 월요일 07:40 KST — 브랜드 스코어 시계열 스냅샷(리테일 수집 후, 브리핑 전).
    scheduler.add_job(
        job_score_snapshot,
        trigger=CronTrigger(day_of_week="mon", hour=7, minute=40),
        id="score_snapshot",
        name="[주간] 브랜드 스코어 스냅샷",
        max_instances=1,
        coalesce=True,
    )

    # 매주 월요일 17:00 KST — 자사 제품 프로필 Cafe24 동기화 (인사이트 생성 전 최신화)
    scheduler.add_job(
        job_profile_sync,
        trigger=CronTrigger(day_of_week="mon", hour=17, minute=0),
        id="profile_sync",
        name="[주간] 자사 제품 프로필 동기화",
        max_instances=1,
        coalesce=True,
    )

    # 매주 일요일 19:00 KST
    scheduler.add_job(
        job_weekly_dedup,
        trigger=CronTrigger(day_of_week="sun", hour=19, minute=0),
        id="weekly_dedup",
        name="[주간] 중복 정리",
        max_instances=1,
    )

    # 매주 월요일 08:00 KST — 지난주(월~일) 심층 종합 브리핑
    scheduler.add_job(
        generate_weekly_briefing,
        trigger=CronTrigger(day_of_week="mon", hour=8, minute=0),
        id="weekly_briefing",
        name="[주간] 심층 브리핑 생성 및 Slack 전송",
        max_instances=1,
    )

    # 매일 23:00 KST — 의미 중복 병합 (수집 완료 후, 아침 브리핑 전)
    scheduler.add_job(
        job_semantic_dedup,
        trigger=CronTrigger(hour=23, minute=0),
        id="semantic_dedup",
        name="[일간] 의미 중복 병합",
        max_instances=1,
        coalesce=True,
    )

    # 화~금 08:00 KST — 아침 브리핑 (월요일은 주간 심층으로 대체 → 중복 방지)
    scheduler.add_job(
        generate_daily_briefing,
        trigger=CronTrigger(day_of_week="tue-fri", hour=8, minute=0),
        id="daily_briefing",
        name="[평일아침] 브리핑 생성 및 Slack 전송",
        max_instances=1,
        coalesce=True,
    )

    # 🔴 HIGH 속보를 건건이 쏘던 걸 여기 둘로 모았다(2026-12-23).
    #    실측 최근 14일: 하루 평균 6통, 많은 날 18통. 그게 쌓여서 봐야 할 게 묻혔다.
    #    시각은 **주요 수집이 끝난 직후**에 맞춘다 — 끝나기 전에 보내면 반쪽만 담긴다.
    #        13:00  09:00 Tier1 이 ~12:15 에 끝난다 (창 07:00~13:00)
    #        20:30  17:00 Tier1 이 ~20:10 에 끝난다 (창 12:30~20:30)
    #    두 창이 13:00 에서 맞닿아 사이에 빈 시간이 없다. 겹치는 30분은
    #    already_alerted() 가 걸러낸다.
    #
    # 평일 13:00 KST — 오전분
    scheduler.add_job(
        generate_afternoon_digest,
        trigger=CronTrigger(day_of_week="mon-fri", hour=13, minute=0),
        id="afternoon_digest",
        name="[평일오후] 신규 HIGH 다이제스트(있을때만)",
        max_instances=1,
        coalesce=True,
    )

    # 매일 20:30 KST — 오후분. **주말에도 돈다.**
    # 속보를 껐으므로 주말 HIGH 가 아무 데서도 안 보이면 안 된다
    # (오전분은 평일만 돈다 — 주말은 이 한 통이 유일한 창구다).
    scheduler.add_job(
        generate_afternoon_digest,
        kwargs={"hours": 8, "kind": "evening", "when_label": "오후"},
        trigger=CronTrigger(hour=20, minute=30),
        id="evening_digest",
        name="[매일저녁] 신규 HIGH 다이제스트(있을때만)",
        max_instances=1,
        coalesce=True,
    )

    # keep-alive 잡 제거 — Render 유료플랜은 유휴 슬립이 없어 핑 불필요.
    # (무료티어 시절 슬립 방지용이었음. 상시 핑이 오히려 사용시간을 소진했음.)

    return scheduler


def start() -> None:
    """스케줄러 독립 실행 (CLI용 — Ctrl+C 로 종료)."""
    import sys
    import time
    log_dir = os.path.join(os.path.dirname(__file__), "..", "logs")
    os.makedirs(log_dir, exist_ok=True)
    log_path = os.path.join(log_dir, "scheduler.log")
    file_handler = logging.FileHandler(log_path, encoding="utf-8")
    file_handler.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)s [%(name)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    ))
    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)s [%(name)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    ))
    if hasattr(stream_handler.stream, "reconfigure"):
        try:
            stream_handler.stream.reconfigure(encoding="utf-8")
        except Exception:
            pass
    # force=True: cli() 그룹이 이미 basicConfig를 호출했으므로 기존 핸들러를
    # 교체해야 file_handler가 실제로 붙는다 (없으면 no-op → scheduler.log 미기록).
    logging.basicConfig(level=logging.INFO, handlers=[file_handler, stream_handler], force=True)
    scheduler = create_scheduler()

    logger.info("스케줄러 시작")
    for job in scheduler.get_jobs():
        logger.info("  %-14s %s", job.id, job.name)

    # 🔴 **되살아난 것을 기록한다.** 윈도 작업(CMSLab_RivalScheduler)이 10분마다
    #    기동을 시도하고 IgnoreNew 로 중복만 막는다 — 즉 프로세스가 죽으면 10분 안에
    #    혼자 돌아온다. 좋은 설계지만 **죽었다는 사실 자체가 조용히 지워진다.**
    #    하루에 여덟 번 죽고 여덟 번 살아나도 아무도 모른다. 그래서 기동할 때마다
    #    흔적을 남기고, 신호등이 '24시간 내 기동 횟수'로 되살이 반복을 잡는다.
    _log_job_run("_scheduler_start", ok=True)

    # 잡 주기를 크론에서 캐내 신호등이 읽을 수 있게 DB에 적는다(단일 출처는 크론).
    try:
        from scheduler.health import refresh_catalog
        se = get_session()
        try:
            refresh_catalog(se)
        finally:
            se.close()
    except Exception as e:
        logger.warning("신호등 잡 목록 갱신 실패(수집에는 영향 없음): %s", e)

    scheduler.start()
    try:
        while True:
            time.sleep(60)
    except (KeyboardInterrupt, SystemExit):
        scheduler.shutdown()
        logger.info("스케줄러 종료")
