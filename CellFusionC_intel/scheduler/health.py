# -*- coding: utf-8 -*-
"""신호등 — 잡 30개와 데이터 축의 상태를 한 장으로 본다.

## 왜 만들었나

파수꾼은 **'언제 들어왔나'만** 봤다. 그래서 두 번 놓쳤다.
  2026-12-19  JP가 두 회차 연속 0행인데 점검이 "이상 없음"이라고 했다.
              손으로 백필해 둔 period 가 차 있어서, 그 뒤 수집이 0행인 걸 가렸다.
  2026-12-20  올리브영이 160행에서 141행으로 줄었는데 아무 소리도 안 났다.
              날짜는 멀쩡했으니까.
둘 다 **'얼마나 들어왔나'**를 안 봐서 생긴 구멍이다. 여기서는 둘을 같이 본다.

## 손으로 적지 않는 것 두 가지

1. **잡 주기** — `create_scheduler()` 의 CronTrigger 에서 직접 캐낸다(`refresh_catalog`).
   표에 "구글 트렌드 5일"이라고 적어 두면 크론을 바꿨을 때 조용히 어긋난다.
   실제로 파수꾼의 `_JOB_MAX_GAP_DAYS` 가 그렇게 어긋나 영구 오탐을 냈었다
   (weekly_full → weekly_full_0/1/2 로 id 가 바뀐 2026-11-12).
2. **평소치** — 과거 회차의 중앙값으로 그때그때 구한다. 숫자를 박아두면 계절·
   브랜드 수가 바뀔 때마다 사람이 따라가야 한다.

## 🔴 오늘은 판정하지 않는다

09:00 수집이 **도는 중**에 그 반쪽 숫자를 어제들과 비교하면 21축 중 15축이
노랗게 변한다(2026-12-23 실측 — 뉴스가 380건 대신 22건으로 찍혔다).
노랑이 열 개씩 뜨는 화면은 사흘이면 아무도 안 본다. **마지막 '완결된' 회차만** 본다.

## 축은 세 종류이고 규칙이 각각 다르다

    snapshot  날짜가 키에 들어가서 회차마다 새 행이 쌓인다(올영 160·리테일·유튜브)
              → **데이터 테이블의 날짜별 행수가 곧 회차 양이다.** 160→141 이 여기서 잡힌다.
    run       같은 행을 덮어쓰면서 `fetched_at` 도 같이 옮긴다(구글·네이버 트렌드)
              → 🔴 **과거 회차의 양이 현재 회차로 빨려 들어간다.** 실측(12-23):
                12-21 11,590행 / 12-18 514행 — 12-18이 적게 받아서가 아니라
                그날 받은 6,000행이 뒤 회차로 끌려가서 514만 남은 것이다.
                데이터로는 못 잰다. **`job_runs.row_count` 에 남긴 회차 기록으로만** 본다.
    incr      신규분만 적재한다(뉴스·식약처·DART·상표)
              → 0건이 정상일 수 있다. **양으로는 판정하지 않는다.**
    upsert    같은 행을 덮어쓴다(자사 올영·전성분). 이력이 아예 없다.
              → 데이터 테이블로는 신선도도 양도 못 잰다. **잡 기록이 유일한 근거.**

양의 출처는 **`job_runs.row_count` 가 우선**이고, 없을 때만 데이터 테이블로 넘어간다.
로그에는 회차마다 양이 찍혀 있었지만 로그 파일은 사옥 PC에만 있다 — Render에서
도는 대시보드·슬랙봇은 못 읽는다. 그래서 DB에 남긴다.

## 등급

수집 잡이 멈추면 그날 데이터는 **영영 안 돌아온다**(지나간 랭킹은 소급 수집이
안 된다). 가공 잡은 멈춰도 다시 돌리면 복구된다. 그래서 같은 '안 돎'이라도
수집은 🔴, 가공은 🟡 로 나눈다.
"""

import logging
import math
from datetime import datetime, timedelta

from sqlalchemy import text

from config.settings import DB_SCHEMA

logger = logging.getLogger(__name__)

RED, YELLOW, GREEN, GREY = "red", "yellow", "green", "grey"

# ── 축 정의 ───────────────────────────────────────────────────────────────
# (잡id, 수집인가, 데이터테이블, 수집시각칼럼, 축종류, 한 줄 설명)
#
# 🔴 **데이터테이블을 None 으로 두는 건 '볼 게 없다'가 아니라 '잡 기록만으로
#    본다'는 뜻이다.** 풀스캔(weekly_full_*)·자사수집이 그렇다 — 둘 다
#    news_articles 에 쌓이는데 Tier1 이 같은 테이블을 채우므로, 풀스캔이 멈춰도
#    뉴스 축은 초록으로 보인다. 데이터로는 분간이 안 되니 잡 기록으로 잡는다.
_SPEC = (
    # ── 수집(멈추면 영구 결손) ───────────────────────────────────────────
    ("daily_tier1",        True,  "news_articles",         "collected_at",  "incr",
     "Tier1 브랜드x국가 뉴스"),
    ("weekly_full_0",      True,  None, None, None, "Tier2 풀스캔 1/3"),
    ("weekly_full_1",      True,  None, None, None, "Tier2 풀스캔 2/3"),
    ("weekly_full_2",      True,  None, None, None, "Tier2 풀스캔 3/3"),
    ("self_collection",    True,  None, None, None, "자사(셀퓨전씨) 뉴스"),
    ("google_trends",      True,  "google_trends",         "fetched_at",    "run",
     "구글 검색 관심도"),
    ("retail_ranking",     True,  "retail_rankings",       "captured_at",   "snapshot",
     "아마존 리테일 랭킹"),
    ("oliveyoung_ranking", True,  "oliveyoung_rankings",   "captured_at",   "snapshot",
     "올리브영 국내 랭킹"),
    ("self_oliveyoung",    True,  "self_channel_products", "captured_at",   "upsert",
     "자사 올영 성과"),
    ("youtube_buzz",       True,  "youtube_lang",          "fetched_at",    "snapshot",
     "유튜브 버즈·소셜 지표"),
    ("search_trends",      True,  "search_trends",         "fetched_at",    "run",
     "네이버 검색 트렌드"),
    ("mfds_items",         True,  "mfds_items",            "fetched_at",    "incr",
     "식약처 보고품목"),
    ("dart_filings",       True,  "dart_filings",          "fetched_at",    "incr",
     "DART 공시"),
    ("dart_financials",    True,  "competitor_financials", "fetched_at",    "incr",
     "DART 재무"),
    ("naver_consensus",    True,  "consensus_financials",  "fetched_at",    "incr",
     "증권 컨센서스"),
    ("trademark",          True,  "trademark_filings",     "fetched_at",    "incr",
     "KIPRIS 해외상표"),
    ("trademark_kr",       True,  "trademark_goods",       "fetched_at",    "incr",
     "KIPRIS 국내상표"),
    ("export_stats",       True,  "export_stats",          "fetched_at",    "incr",
     "관세청 수출통계"),
    ("ingredient_intel",   True,  "product_ingredients",   "updated_at",    "upsert",
     "제품 전성분"),
    ("device_watch",       True,  None, None, None, "디바이스 진출 감시"),
    ("brand_discovery",    True,  None, None, None, "신흥 브랜드 발견"),
    ("profile_sync",       True,  None, None, None, "자사 제품 프로필"),
    # ── 가공(멈춰도 다시 돌리면 복구된다) ────────────────────────────────
    ("daily_briefing",     False, None, None, None, "아침 브리핑"),
    ("weekly_briefing",    False, None, None, None, "주간 심층 브리핑"),
    ("afternoon_digest",   False, None, None, None, "HIGH 다이제스트(오전분)"),
    ("evening_digest",     False, None, None, None, "HIGH 다이제스트(오후분)"),
    ("semantic_dedup",     False, None, None, None, "의미 중복 병합"),
    ("weekly_dedup",       False, None, None, None, "주간 중복 정리"),
    ("score_snapshot",     False, "brand_score_history",   "captured_at",   "snapshot",
     "브랜드 스코어 스냅샷"),
    ("weekly_momentum",    False, None, None, None, "브랜드 모멘텀 계산"),
    ("watch_scoreboard",   False, "watch_items",           "scored_at",     "incr",
     "적중표 채점"),
    # 신호등 자신도 목록에 올린다. 이게 멈추면 아침 한 통이 안 오는 것으로 드러나지만,
    # '안 온 것'은 알아채기 어렵다 — 화면에서는 보이게 둔다.
    ("signals_digest",     False, None, None, None, "신호등 다이제스트"),
)

# ── 축 커버리지 — '테이블은 차는데 한 축만 죽은' 경우 ────────────────────
#
# 위 _SPEC 은 **잡 단위**다. 그래서 다음 두 가지를 구조적으로 못 본다.
#   2026-11-16~  reddit 이 42일째 0건인데 daily_tier1 은 계속 초록이었다.
#                naver_news·google_rss 가 같은 테이블을 채우니까 테이블은 멀쩡하다.
#   2026-12-17~  아마존 수집 국가가 13 → 7 로 줄었는데 retail_ranking 은 초록이었다.
#                행수가 60% 바닥 위라서(272행 → 180행) 양 판정에도 안 걸린다.
# 둘 다 '잡은 돌았다. 그런데 **안쪽 한 축이 통째로 빠졌다**'는 종류다.
#
# (라벨, 테이블, 축칼럼, 시각칼럼, 축단위, 담당잡, 꼬리말)
_AXIS_SPEC = (
    ("뉴스 수집기별 생사", "news_articles", "collector_type", "collected_at",
     "수집기", "daily_tier1",
     "수집기 하나가 조용히 죽어도 나머지가 테이블을 채워서 잡 신호등은 초록이다."),
    ("리테일 국가 커버리지", "retail_rankings", "country", "captured_at",
     "국가", "retail_ranking",
     "🔴 국가가 빠진 게 곧 수집 실패는 아니다 — 그 나라 상위 100위 안에 "
     "모니터링 브랜드가 하나도 안 들면 0행이 정상이다. 그래서 '평소 공백보다 "
     "훨씬 오래 비었을 때'만 빨강으로 본다."),
)

# 사람이 "이건 이제 안 받기로 했다"고 **결정해서** 뺀 축.
#
# 🔴 판정에서만 빼고 **화면에서 지우지는 않는다.** 지워버리면 '우리가 내린 것'과
#    '원래 없던 것'이 구별이 안 되고, 몇 달 뒤엔 왜 레딧이 없는지 아무도 모른다.
#    양 칸에 "은퇴 1곳(reddit)" 으로 계속 보이게 둔다.
# 🔴 여기 적지 않으면 신호등이 90일 창에서 그 축이 빠질 때까지 상시 빨강이다
#    (reddit 마지막 기사 11-16 → 2027-02-14까지 빨강). 내린 즉시 여기 적을 것.
# 🔴 반대로, 고장난 걸 여기 적어서 조용히 만드는 데 쓰면 이 모듈을 쓰는 의미가 없다.
#    적는 기준은 '못 받는다'가 아니라 **'안 받기로 정했다'** 다.
_AXIS_RETIRED = {
    ("news_articles", "collector_type"): {
        "reddit": "2026-12-29 중단 — Reddit이 익명 접근을 차단(OAuth 필수). "
                  "수집기 코드는 남겼고 파이프라인 호출만 뺐다(pipeline.REDDIT_ENABLED)",
    },
}

def retired_axis_values(table: str, axis: str) -> set:
    """사람이 '안 받기로 정한' 축 값들. **파수꾼도 이걸 본다.**

    목록이 두 벌이 되면 반드시 어긋난다 — 신호등에서는 내렸는데 파수꾼은
    3일마다 계속 슬랙으로 알리는 식으로. 단일 출처는 위 _AXIS_RETIRED 다.
    """
    return set(_AXIS_RETIRED.get((table, axis), {}))


# 축 판정에 쓰는 창. 이 안에서 축별로 '그동안 가장 길었던 공백'을 구해 기준 삼는다.
_AXIS_WINDOW_DAYS = 90
# 이만큼도 안 들어온 축은 판정하지 않는다(어제 처음 생긴 축을 죽었다고 하면 안 된다).
_AXIS_MIN_DAYS = 5
# 공백 기준의 바닥과 천장.
#
# 🔴 기준을 **그 축 자신의 최대 공백 + 1일**로 잡은 이유 — 실측(2026-12-28):
#    리테일 FR 은 12-21 다음이 12-28 로 **7일 공백**이 정상 범위에 있었고,
#    GB 는 지금 5일째 비어 있다. p90 공백(2일)으로 자르면 GB 가 빨강이 되는데
#    이건 오탐이다. 최대공백 기준이면 GB 한계가 9일이라 안 걸리고,
#    reddit(평소 최대 3일 → 한계 4일, 지금 42일)만 남는다. 13개 국가·6개 수집기
#    전부에 대해 오탐 0 · 탐지 1(reddit) 로 확인했다.
# 천장 21일이 필요한 이유 — 한 번 크게 멈춘 적이 있는 축은 그 사고가 최대공백이
#    되어 영영 안 걸리게 된다(구글트렌드 JP 가 45일 공백 전력이 있다).
#    무슨 사연이 있든 3주가 비면 그건 죽은 것이다.
_AXIS_GAP_FLOOR, _AXIS_GAP_CAP = 3, 21

# 양이 평소의 이 비율 밑으로 떨어지면 노랑. snapshot 축에만 적용한다.
#
# 0.6 인 근거(실측 2026-12-23, 최근 9회차):
#     올영 랭킹   160 160 160 141 160 160 160 160 160  → 141/160 = 0.88
#     유튜브       81  91  91  96 101 102  88 ...      → 최저/중앙 = 0.84
#     리테일      210 213 283 191 272 281 159 ...      → 최저/중앙 = 0.67
# 리테일이 원래 0.67까지 널뛰므로 0.7로 자르면 리테일이 상시 노랑이 된다.
# 0.6 이면 지금 데이터에서 오탐 0이고, 올영이 **반으로 줄면** 잡힌다.
# 🔴 141행(0.88)은 이 기준으로 **안 잡힌다** — 알고도 그렇게 뒀다. 0.9로 올리면
#    리테일·유튜브가 매일 노랑이 된다. 한 자리 결손까지 잡으려면 축마다 기대치를
#    따로 박아야 하는데, 그건 '손으로 적은 숫자'가 되어 또 늦는다.
_VOLUME_FLOOR = 0.6

# 평소치를 구할 때 볼 과거 회차 수.
_BASELINE_WINDOW = 8


def _ensure_catalog(session) -> None:
    session.execute(text(f"""
        CREATE TABLE IF NOT EXISTS {DB_SCHEMA}.job_catalog (
            job_id        VARCHAR(64) PRIMARY KEY,
            name          VARCHAR(200),
            cadence_days  REAL,
            updated_at    TIMESTAMP WITH TIME ZONE DEFAULT NOW()
        )"""))
    session.commit()


def refresh_catalog(session) -> int:
    """크론에서 잡 주기를 캐내 job_catalog 에 적는다. 스케줄러 기동 때 1회.

    왜 DB에 적어 두나 — 대시보드와 슬랙봇은 Render 에서 돈다. 거기서
    `create_scheduler()` 를 import 하면 수집기 전부가 딸려 올라간다(무겁고,
    로컬 전용 의존이 깨진다). 그래서 **캐내는 쪽은 로컬 스케줄러 하나**,
    읽는 쪽은 DB 로 나눈다. 단일 출처는 여전히 크론이다.
    """
    try:
        from scheduler.runner import create_scheduler
    except Exception as e:
        logger.warning("잡 주기 수집 실패(크론 introspection): %s", e)
        return 0
    _ensure_catalog(session)
    now = datetime.now()
    n = 0
    for job in create_scheduler().get_jobs():
        fires, prev, cur = [], None, now
        for _ in range(6):
            try:
                nxt = job.trigger.get_next_fire_time(prev, cur)
            except Exception:
                nxt = None
            if nxt is None:
                break
            fires.append(nxt)
            prev, cur = nxt, nxt + timedelta(seconds=1)
        gaps = [(fires[i + 1] - fires[i]).total_seconds() / 86400.0
                for i in range(len(fires) - 1)]
        if not gaps:
            logger.warning("잡 주기를 못 캤다: %s — 신호등에서 판정 보류된다", job.id)
            continue
        session.execute(text(f"""
            INSERT INTO {DB_SCHEMA}.job_catalog (job_id, name, cadence_days)
            VALUES (:i, :n, :c)
            ON CONFLICT (job_id) DO UPDATE SET
                name = EXCLUDED.name, cadence_days = EXCLUDED.cadence_days,
                updated_at = NOW()"""),
            {"i": job.id, "n": job.name, "c": round(max(gaps), 3)})
        n += 1
    session.commit()
    logger.info("신호등 잡 목록 갱신: %d개", n)
    return n


def _catalog(session) -> dict:
    try:
        rows = session.execute(text(
            f"SELECT job_id, name, cadence_days FROM {DB_SCHEMA}.job_catalog")).fetchall()
    except Exception:
        session.rollback()
        return {}
    return {r[0]: (r[1], float(r[2] or 0)) for r in rows}


def _last_runs(session) -> dict:
    """잡별 마지막 **성공** 시각과 마지막 시도의 성패.

    날짜는 KST로 끊는다. ran_at 은 timestamptz 인데 세션이 UTC라 그냥 ::date 를
    쓰면 새벽 잡이 하루 전으로 밀려 보인다(파수꾼에서 한 번 당했다).
    """
    try:
        rows = session.execute(text(f"""
            SELECT job_id,
                   MAX(ran_at + interval '9 hours') FILTER (WHERE ok),
                   (ARRAY_AGG(ok ORDER BY ran_at DESC))[1],
                   (ARRAY_AGG(COALESCE(detail,'') ORDER BY ran_at DESC))[1]
            FROM {DB_SCHEMA}.job_runs GROUP BY job_id""")).fetchall()
    except Exception:
        session.rollback()
        return {}
    return {r[0]: (r[1], bool(r[2]) if r[2] is not None else None, r[3]) for r in rows}


def _run_volume(session, job_id: str) -> "tuple | None":
    """회차 기록(job_runs.row_count)으로 본 양. 표본이 모자라면 None — 판정하지 않는다.

    표본 4회차 미만이면 중앙값이 한 회차에 휘둘린다. 그럴 바엔 '보류'가 낫다 —
    근거 없는 노랑은 화면 전체를 못 쓰게 만든다.
    """
    try:
        rows = session.execute(text(f"""
            SELECT (ran_at + interval '9 hours')::date::text, row_count
            FROM {DB_SCHEMA}.job_runs
            WHERE job_id = :j AND ok AND row_count IS NOT NULL
            ORDER BY ran_at DESC LIMIT {_BASELINE_WINDOW + 1}"""), {"j": job_id}).fetchall()
    except Exception:
        session.rollback()
        return None
    if len(rows) < 4:
        return None
    cur = rows[0][1]
    prior = sorted(r[1] for r in rows[1:])
    med = prior[len(prior) // 2]
    if not med:
        return None
    return (rows[0][0], cur, med, cur / med, "회차기록")


def _volume(session, table: str, col: str) -> tuple:
    """(마지막 완결 회차 날짜, 그 회차 행수, 직전 중앙값, 비율). 오늘은 뺀다."""
    kst = f"({col} + interval '9 hours')"
    try:
        rows = session.execute(text(f"""
            SELECT {kst}::date::text, COUNT(*) FROM {DB_SCHEMA}.{table}
            WHERE {kst}::date < (now() + interval '9 hours')::date
            GROUP BY 1 ORDER BY 1 DESC LIMIT {_BASELINE_WINDOW + 1}""")).fetchall()
    except Exception:
        session.rollback()
        return (None, None, None, None)
    if not rows:
        return (None, None, None, None)
    cur = rows[0][1]
    prior = sorted(r[1] for r in rows[1:])
    med = prior[len(prior) // 2] if prior else None
    ratio = (cur / med) if med else None
    return (rows[0][0], cur, med, ratio)


# 24시간 안에 스케줄러가 이보다 많이 기동했으면 '되살이 반복'으로 본다.
#
# 윈도 작업이 10분마다 기동을 시도하고 이미 돌고 있으면 건너뛴다(IgnoreNew).
# 즉 **기동 기록이 여러 번 남았다 = 그만큼 죽었다**는 뜻이다. 사람이 손으로
# 재시작하는 건 하루 한두 번이라 3을 넘기지 않는다. 4번째부터는 사람이 아니다.
_RESTART_LOOP = 3


def _scheduler_row(session) -> dict:
    """스케줄러 자체의 상태 — 되살이 반복을 잡는다.

    🔴 되살리기는 이미 있다(윈도 작업, 10분 간격). 없는 건 **되살아난 걸 아는 일**이다.
    죽고-살아나기를 반복하면 수집은 매번 중간에 끊기는데 잡 기록에는
    '안 돈 잡'으로만 남아 원인이 안 보인다.
    """
    try:
        r = session.execute(text(f"""
            SELECT MAX(ran_at + interval '9 hours'),
                   COUNT(*) FILTER (WHERE ran_at > NOW() - interval '24 hours')
            FROM {DB_SCHEMA}.job_runs WHERE job_id = '_scheduler_start'""")).fetchone()
    except Exception:
        session.rollback()
        r = None
    last, n24 = (r[0], int(r[1] or 0)) if r else (None, 0)
    if last is None:
        color, head = GREY, "기동 기록 없음 — 다음 재시작부터 쌓인다"
    elif n24 > _RESTART_LOOP:
        color = RED
        head = ("24시간 안에 %d번 기동 — **죽고 살아나기를 반복하고 있다.** "
                "10분마다 되살아나므로 조용했을 뿐이다" % n24)
    elif n24 > 1:
        color, head = YELLOW, "24시간 안에 %d번 기동 — 손으로 재시작한 게 아니면 확인할 것" % n24
    else:
        color, head = GREEN, "정상 (마지막 기동 %s)" % last.strftime("%m-%d %H:%M")
    return {"job_id": "_scheduler", "label": "스케줄러 프로세스", "name": "스케줄러 프로세스",
            "is_collect": True, "kind": "process", "cadence_days": 0,
            "color": color, "headline": head,
            "volume": "24시간 기동 %d회 (되살리기: 윈도 작업 10분 간격)" % n24,
            "last_ok": last.strftime("%Y-%m-%d %H:%M") if last else None, "detail": ""}


def _axis_rows(session, cat: dict) -> list:
    """수집기별·국가별 생사. 축마다 '자기 평소 공백'을 기준으로 본다.

    기준을 손으로 적지 않는 건 이 모듈의 다른 판정과 같은 이유다. '리테일은
    13개국'이라고 박아두면 국가를 하나 늘린 날 조용히 어긋난다. 축이 지난
    90일 동안 **실제로 어떻게 들어왔는지**에서만 기준을 뽑는다.
    """
    out = []
    for label, tab, axis, tcol, unit, job, note in _AXIS_SPEC:
        try:
            rows = session.execute(text(f"""
                WITH d AS (
                  SELECT COALESCE({axis}::text, '(없음)') AS k,
                         ({tcol} + interval '9 hours')::date AS dt
                  FROM {DB_SCHEMA}.{tab}
                  WHERE {tcol} >= now() - (:win || ' days')::interval
                  GROUP BY 1, 2
                ), t AS (
                  SELECT MAX(dt) AS tmax,
                         MAX(dt) FILTER (
                             WHERE dt < (now() + interval '9 hours')::date) AS tdone
                  FROM d
                ), g AS (
                  SELECT k, dt, (dt - LAG(dt) OVER (PARTITION BY k ORDER BY dt)) AS gap
                  FROM d
                ), a AS (
                  SELECT g.k, COUNT(*) AS days, MAX(g.dt) AS amax,
                         COALESCE(MAX(g.gap), 1) AS maxgap,
                         BOOL_OR(g.dt = t.tdone) AS on_done
                  FROM g CROSS JOIN t GROUP BY g.k
                ), z AS (SELECT COALESCE(tdone, tmax) AS tshow, tmax FROM t)
                SELECT a.k, a.days, a.amax::text, a.maxgap,
                       (z.tmax - a.amax) AS behind, z.tshow::text,
                       COALESCE(a.on_done, a.amax = z.tshow)
                FROM a CROSS JOIN z
                ORDER BY behind DESC, a.k"""),
                {"win": _AXIS_WINDOW_DAYS}).fetchall()
        except Exception:
            session.rollback()          # 없는 테이블/컬럼 — 판정 보류
            rows = []

        _n, cadence = cat.get(job, (None, 0.0))
        base = {"job_id": "축:%s.%s" % (tab, axis), "label": label, "name": label,
                "is_collect": True, "kind": "axis", "cadence_days": cadence,
                "detail": note}
        if not rows:
            out.append(dict(base, color=GREY, headline="데이터 없음 — 판정 보류",
                            volume="", last_ok=None))
            continue

        tshow = rows[0][5]
        gone = _AXIS_RETIRED.get((tab, axis), {})
        live, stale, young, retired, on_last, total = [], [], [], [], 0, 0
        for k, days, amax, maxgap, behind, _t, on_done in rows:
            if k in gone:
                retired.append(k)       # 사람이 내린 축 — 판정도 분모도 제외
                continue
            total += 1
            if on_done:
                on_last += 1
            if days < _AXIS_MIN_DAYS:
                young.append(k)         # 아직 평소치를 못 잡은 축 — 판정 제외
                continue
            limit = min(max(_AXIS_GAP_FLOOR, int(maxgap) + 1), _AXIS_GAP_CAP)
            (stale if behind > limit else live).append(
                (k, amax, int(behind), limit, int(maxgap)))

        if stale:
            color = RED
            head = " · ".join(
                "`%s` %d일째 안 들어온다 (평소 최대 공백 %d일)" % (k, b, g)
                for k, _a, b, _l, g in stale[:3])
            if len(stale) > 3:
                head += " 외 %d곳" % (len(stale) - 3)
        else:
            color = GREEN if live else GREY
            head = ("%d개 %s 전부 살아 있다" % (len(live), unit) if live
                    else "판정 대상이 없다 — 전부 은퇴했거나 표본 미달")
        # 🔴 **오늘로 세면 안 된다.** 09:30 다이제스트가 나가는 시점엔 아직
        #    naver·google 만 적재됐고 유튜브·장업·미디어는 오후에 들어온다 —
        #    그걸 "2/6 수집기"로 찍어서 넷이 죽은 것처럼 보냈다(2026-12-29 실측).
        #    이 모듈의 다른 판정과 같은 규칙으로, **마지막 완결 회차**로 센다.
        vol = "마지막 완결 회차 %s — %d/%d %s" % (tshow, on_last, total, unit)
        if retired:
            vol += " · 은퇴 %d곳(%s)" % (len(retired), ", ".join(retired))
        if young:
            vol += " · 신규 %d곳은 판정 제외(%s)" % (len(young), ", ".join(young[:4]))
        det = note
        if retired:
            det += "  /  은퇴: " + " · ".join("%s — %s" % (k, gone[k]) for k in retired)
        out.append(dict(base, color=color, headline=head, volume=vol,
                        last_ok=tshow, detail=det))
    return out


def status(session) -> list:
    """신호등 한 줄씩. [{job_id, label, color, headline, detail, is_collect, ...}]"""
    cat = _catalog(session)
    runs = _last_runs(session)
    now_kst = datetime.utcnow() + timedelta(hours=9)
    out = []

    for job_id, is_collect, table, col, kind, label in _SPEC:
        name, cadence = cat.get(job_id, (None, 0.0))
        last_ok, last_try_ok, detail = runs.get(job_id, (None, None, ""))

        # ① 잡이 제때 돌았나 — 신선도는 **데이터가 아니라 잡 기록**에서 본다.
        #    DART 공시는 신규 0건인 날 데이터가 안 늘어난다. 데이터로 재면
        #    "6일째 결손"으로 보이지만 잡은 7일 연속 정상이었다(2026-12-23 실측).
        if cadence <= 0:
            color, head = GREY, "주기 미상 — 판정 보류"
        elif last_ok is None:
            color, head = GREY, "실행 기록 없음 — 판정 보류"
        else:
            gap = (now_kst.date() - last_ok.date()).days
            limit = int(math.ceil(cadence)) + 1
            if gap > limit:
                color = RED if is_collect else YELLOW
                head = "%d일째 안 돌았다 (기준 %d일)" % (gap, limit)
            elif last_try_ok is False:
                color = RED if is_collect else YELLOW
                head = "마지막 시도 실패"
            else:
                color, head = GREEN, "정상 (%s)" % last_ok.strftime("%m-%d %H:%M")

        # ② 얼마나 받았나 — 양으로 판정하는 건 snapshot·run 둘뿐이다.
        #    incr(신규만 적재)은 0건이 정상일 수 있어 양으로 판정하면 안 되고,
        #    upsert(덮어쓰기)는 잴 수 있는 이력 자체가 없다.
        vol = ""
        if kind in ("snapshot", "run"):
            v = _run_volume(session, job_id)                 # 회차 기록이 먼저
            if v is None and kind == "snapshot" and table:   # 없으면 데이터 테이블
                d, cur, med, ratio = _volume(session, table, col)
                v = (d, cur, med, ratio, "데이터") if ratio is not None else None
            if v is None:
                vol = "양 판정 보류 — 회차 기록 4회분이 쌓이면 시작한다"
            else:
                when, cur, med, ratio, src = v
                vol = "%s %d행 (평소 %d · %d%% · %s)" % (when, cur, med, ratio * 100, src)
                if color == GREEN and ratio < _VOLUME_FLOOR:
                    color = YELLOW
                    head = "양이 평소의 %d%% — 절반만 성공한 회차다" % (ratio * 100)
        elif table:
            d, cur, _m, _r = _volume(session, table, col)
            if d:
                vol = "%s %d행 (증분형 — 0건도 정상)" % (d, cur) if kind == "incr" \
                      else "%s %d행 (갱신형 — 이력 없음)" % (d, cur)

        out.append({
            "job_id": job_id, "label": label, "name": name or job_id,
            "is_collect": bool(is_collect), "kind": kind or "job",
            "cadence_days": cadence, "color": color,
            "headline": head, "volume": vol,
            "last_ok": last_ok.strftime("%Y-%m-%d %H:%M") if last_ok else None,
            "detail": (detail or "")[:200],
        })

    out += _axis_rows(session, cat)

    order = {RED: 0, YELLOW: 1, GREY: 2, GREEN: 3}
    out.sort(key=lambda r: (order[r["color"]], not r["is_collect"], r["job_id"]))
    # 스케줄러 자체는 늘 맨 위. 이게 흔들리면 아래 30개는 전부 그 여파다.
    return [_scheduler_row(session)] + out


def summary(session) -> dict:
    rows = status(session)
    c = {RED: 0, YELLOW: 0, GREEN: 0, GREY: 0}
    for r in rows:
        c[r["color"]] += 1
    return {"rows": rows, "counts": c,
            "worst": RED if c[RED] else (YELLOW if c[YELLOW] else GREEN)}
