"""
수집 → 중복제거 → 분류 → 저장 파이프라인 (스케줄러·CLI 공용)

컬렉터 종류:
  - google_rss  : 구글 뉴스 RSS (브랜드×국가 조합)
  - media_rss   : BeautyMatter / WWD / Glossy (글로벌 뷰티 미디어)
  - jangup      : 장업신문 (한국 뷰티 전문지)
  - prtimes     : PRTIMES Japan (JP 전용)
"""

import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta

from collectors.base_collector import BaseCollector
from collectors.google_rss import GoogleRSSCollector
from collectors.media_rss import MediaRSSCollector
from collectors.jangup import JangupCollector
from collectors.prtimes import PRTimesCollector
from collectors.naver_news import NaverNewsCollector
from collectors.reddit_collector import RedditCollector
from collectors.youtube import YouTubeCollector
from collectors.body_fetcher import fetch_body
from classifier.claude_classifier import classify_articles
from config.brands import SELF_BRANDS
from deduplication.url_hasher import url_hash, deduplicate_batch
from storage.models import NewsArticle, CollectionRun, get_session
from storage.repository import (
    existing_url_hashes, save_article, get_recent_titles, save_collection_run,
    high_alert_is_duplicate, record_high_alert,
)
from config.settings import (CLASSIFIER_MODEL_DETAIL, HIGH_ALERT_MIN_SCORE,
                             ALERT_MAX_AGE_DAYS, HIGH_ALERT_DEDUP_HOURS,
                             COLLECT_MAX_AGE_DAYS, HIGH_ALERT_INSTANT)
from notifications.slack import notify_high_importance, notify_negative_signal

logger = logging.getLogger(__name__)


def _collect_fresh(raw) -> bool:
    """발행일이 COLLECT_MAX_AGE_DAYS 이내인 기사만 분류·저장. 옛뉴스 재수집을 분류 전에 차단."""
    pd = getattr(raw, "published", None)
    if not pd:
        return True                      # 발행일 불명은 통과(과억제 방지)
    try:
        if getattr(pd, "tzinfo", None) is not None:
            pd = pd.replace(tzinfo=None)
        return (datetime.utcnow() - pd) <= timedelta(days=COLLECT_MAX_AGE_DAYS)
    except Exception:
        return True


def _alert_fresh(article) -> bool:
    """발행일이 ALERT_MAX_AGE_DAYS 이내여야 '속보' 발송. 옛뉴스 뒤늦은 재수집 차단."""
    pd = getattr(article, "published_date", None)
    if not pd:
        return True                      # 날짜 없으면 과억제 방지 위해 통과
    try:
        if getattr(pd, "tzinfo", None) is not None:
            pd = pd.replace(tzinfo=None)
        return (datetime.utcnow() - pd) <= timedelta(days=ALERT_MAX_AGE_DAYS)
    except Exception:
        return True

# 싱글턴 컬렉터 (피드 캐시 재사용)
_google = GoogleRSSCollector()
_media = MediaRSSCollector()
_jangup = JangupCollector()
_prtimes = PRTimesCollector()
_naver = NaverNewsCollector()
_reddit = RedditCollector()
_youtube = YouTubeCollector()

# ── Reddit 중단 (2026-12-29) ──────────────────────────────────────────────
#
# 🔴 **수집기를 지우지 않고 호출만 뺀 것이다.** 아래 플래그 하나만 True 로
#    되돌리면 그대로 다시 돈다 — RedditCollector 는 손대지 않았다.
#
# 왜 뺐나. Reddit 이 익명 접근 자체를 거절한다. 공식 문서가 "OAuth 나 로그인
# 자격 없는 트래픽은 차단되며 기본 레이트리밋이 적용되지 않는다"고 못박고 있고,
# 실측도 그대로다(12-29): 같은 피드가 우리 UA 로는 404, 브라우저 UA 로는 429,
# about.json 은 403. **UA 문제가 아니라 익명이라서** 거절되는 것이라
# 코드로는 못 뚫는다(뚫을 생각도 하지 말 것 — 약관 위반이다).
#
# 되살리려면 OAuth 앱 등록 + 앱 심사가 필요한데, 사내 경쟁사 모니터링은
# 상업적 이용이라 **서면 승인**을 받아야 한다. 할당량은 문제가 아니다 —
# 프리티어가 분당 100요청인데 우리가 쓰던 양은 하루 10.3건이다.
#
# 그 승인을 기다릴 값어치가 없다고 봤다. 누적 446건(7/03~11/16) 중
#   high 3건(0.7%) · medium 13 · low 430(96%)  ← 수집기 중 수율 꼴찌
#   (google_rss 29.5% · naver 28.3% · jangup 50.4%)
# "레딧만 잡은 날"도 37일치 있었지만 그 안은 low 47 · medium 2 · **high 0** 이었다.
#
# 마지막 기사는 2026-11-16. 그 뒤로는 어차피 0건이었으니 지금 빼도 잃는 게 없다.
# [[project_silent_feed_failure]]
REDDIT_ENABLED = False


@dataclass
class PipelineStats:
    brand: str
    country: str
    found: int = 0
    url_duped: int = 0
    title_duped: int = 0
    classified: int = 0
    saved: int = 0
    high: int = 0
    errors: int = 0
    duration: float = 0.0
    error_message: str = ""


def _run_single(
    collector: BaseCollector,
    brand: str,
    country: str,
    session,
    stats: PipelineStats,
) -> None:
    """단일 컬렉터로 수집 → 중복제거 → 분류 → 저장."""
    raw_articles = collector.collect(brand, country)
    stats.found += len(raw_articles)

    # 발행 최신성 필터 — 오래된 발행 기사는 분류 전에 제거(옛뉴스 재수집·분류비용 차단)
    _before = len(raw_articles)
    raw_articles = [a for a in raw_articles if _collect_fresh(a)]
    _stale = _before - len(raw_articles)
    if _stale:
        logger.info("옛뉴스 스킵(발행 %d일 초과): %s/%s %d건",
                    COLLECT_MAX_AGE_DAYS, brand, country, _stale)

    if not raw_articles:
        return

    # URL 해시 중복 제거 — 해시를 모아 한 번에 조회한다(건당 쿼리 금지).
    hashed = [(art, url_hash(art.url)) for art in raw_articles]
    seen = existing_url_hashes(session, [h for _, h in hashed])
    url_passed = []
    for art, h in hashed:
        if h in seen:
            stats.url_duped += 1
        else:
            seen.add(h)          # 같은 배치 안의 중복도 걸러낸다
            url_passed.append(art)

    if not url_passed:
        return

    # 제목 유사도 중복 제거
    existing_titles = get_recent_titles(session)
    deduped = deduplicate_batch(url_passed, existing_titles)
    stats.title_duped += len(url_passed) - len(deduped)

    if not deduped:
        return

    # 본문 수집 (필터 통과 기사만 fetch — 비용/속도 균형)
    for art in deduped:
        art.body = fetch_body(art.url)

    # GPT 분류
    classified = classify_articles(deduped, brand, country)
    stats.classified += len(classified)

    # DB 저장
    for raw, clf in classified:
        try:
            article = NewsArticle(
                url_hash=url_hash(raw.url),
                published_date=raw.published,
                brand=clf.brand,
                country=clf.country,
                source_country=country,      # 파이프라인 수집 국가 (크로스마켓 추적용)
                is_self=(brand in SELF_BRANDS),   # 자사(셀퓨전씨)면 경쟁사 집계서 분리
                activity_type=clf.activity_type,
                details=clf.details,
                product_name=clf.product_name,
                channel=getattr(clf, "channel", None),
                price_info=getattr(clf, "price_info", None),
                city=getattr(clf, "city", None),
                evidence_level=getattr(clf, "evidence_level", None),
                strategic_score=getattr(clf, "strategic_score", None),
                title_ko=clf.title_ko or None,
                article_body=raw.body or None,
                article_body_ko=clf.article_body_ko or None,
                source_url=raw.url,
                importance=clf.importance,
                note=clf.note,
                title=raw.title,
                source_name=raw.source_name,
                language=raw.language,
                brand_focus=getattr(clf, "brand_focus", None),
                key_ingredients=getattr(clf, "key_ingredients", None),
                sentiment=getattr(clf, "sentiment", None),
                classification_confidence=clf.confidence,
                classifier_model=CLASSIFIER_MODEL_DETAIL,
                collector_type=collector.collector_type,
            )
            save_article(session, article)
            stats.saved += 1

            _focus = getattr(clf, "brand_focus", None)
            _sent = getattr(clf, "sentiment", None)

            # high importance → 즉시 Slack 알림 (단, '완전 하이'만: score 문턱 이상 + 스쳐언급 제외)
            #
            # 🔴 HIGH_ALERT_INSTANT 가 꺼져 있으면(기본) 여기서 아무것도 하지 않는다.
            #    보내지도, **기록하지도** 않는다 — 기록만 남기면 13:00 오후 다이제스트가
            #    `already_alerted()` 로 "이미 나갔다"고 보고 전부 빼서, 결국 어디에도
            #    안 보이게 된다. 모아서 보내는 건 briefing 의 다이제스트가 맡는다.
            if clf.importance == "high":
                stats.high += 1
                _score = getattr(clf, "strategic_score", 0) or 0
                if (HIGH_ALERT_INSTANT and _score >= HIGH_ALERT_MIN_SCORE
                        and _focus != "incidental" and _alert_fresh(article)):
                    try:
                        # 같은 사건 중복 속보 억제(발송 로그 대조) — 첫 건만 발송
                        if high_alert_is_duplicate(session, article, window_hours=HIGH_ALERT_DEDUP_HOURS):
                            logger.info("HIGH 속보 중복 억제: %s/%s %s",
                                        article.brand, article.country,
                                        (getattr(article, "title_ko", "") or "")[:40])
                        else:
                            notify_high_importance(article)
                            record_high_alert(session, article)
                    except Exception:
                        pass

            # 경쟁사 악재(negative) → '기회 신호' 알림. HIGH로 이미 발송된 건은 중복 억제로 스킵.
            # 위와 같은 이유로 즉시알림이 꺼져 있으면 건너뛴다(다이제스트가 대신 싣는다).
            if (HIGH_ALERT_INSTANT and _sent == "negative" and _focus != "incidental"
                    and clf.importance in ("high", "medium") and _alert_fresh(article)):
                try:
                    if not high_alert_is_duplicate(session, article, window_hours=HIGH_ALERT_DEDUP_HOURS):
                        notify_negative_signal(article)
                        record_high_alert(session, article)
                except Exception:
                    pass

        except Exception as e:
            logger.error("저장 실패 (%s): %s", raw.title[:60], e)
            stats.errors += 1


def run_pipeline(brand: str, country: str) -> PipelineStats:
    """구글 RSS + 전문 미디어 + 장업신문 + PRTIMES 통합 파이프라인."""
    stats = PipelineStats(brand=brand, country=country)
    t0 = time.time()
    session = get_session()

    # 사용할 컬렉터 목록
    collectors: list[BaseCollector] = [_google, _media, _jangup]
    if country.upper() == "JP":
        collectors.append(_prtimes)
    if country.upper() == "KR":
        collectors.append(_naver)
    if REDDIT_ENABLED:           # 글로벌 커뮤니티 — 모든 국가. 위 주석 참조
        collectors.append(_reddit)
    collectors.append(_youtube)  # 영상 신호 — US 파이프라인에서만 1회(내부 게이트)

    try:
        for collector in collectors:
            try:
                _run_single(collector, brand, country, session, stats)
            except Exception as e:
                logger.error("[%s/%s] %s 오류: %s", brand, country, collector.collector_type, e)
                stats.errors += 1

    finally:
        stats.duration = round(time.time() - t0, 2)

        run = CollectionRun(
            collector_type="multi",
            brand=brand,
            country=country,
            articles_found=stats.found,
            articles_new=stats.saved,
            articles_duped=stats.url_duped + stats.title_duped,
            error_message=stats.error_message or None,
            duration_secs=stats.duration,
        )
        save_collection_run(session, run)
        session.close()

    logger.info(
        "[%s/%s] 수집 %d → URL중복 %d → 제목중복 %d → 분류 %d → 저장 %d (%.1fs)",
        brand, country,
        stats.found, stats.url_duped, stats.title_duped,
        stats.classified, stats.saved, stats.duration,
    )
    return stats


def reset_jangup_cache():
    """피드 캐시 초기화 (매일 첫 수집 전 호출) — 장업신문 + 미디어RSS + Reddit.
    모두 '피드를 run당 1회만 받아 모든 브랜드가 나눠 쓰는' 구조라, run이 바뀌면
    반드시 비워야 어제 피드를 오늘 것으로 착각하지 않는다."""
    _jangup.reset_cache()
    _media.reset_cache()
    if REDDIT_ENABLED:
        _reddit.reset_cache()
