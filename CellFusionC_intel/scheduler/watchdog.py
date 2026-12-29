"""
파이프라인 AI 파수꾼(Watchdog) — 1단계: 수집 헬스 이상감지 + 실패 자동진단.

수집 완료 후 소스/리테일 이상(0건·급감·오래됨·오류율)과 잡 실패(traceback)를 감지하고,
AI(mini)로 '가장 가능성 높은 원인 + 확인/조치 방향'을 진단해 슬랙(개인/수집 채널)에 리포트.
자동 수정은 하지 않음(감지→진단→제안). 중복 알림은 high_alert_log 재사용해 쿨다운.
"""

import os
import logging
from datetime import date, datetime, timedelta

from sqlalchemy import text

from storage.models import get_session
from config.settings import DB_SCHEMA

logger = logging.getLogger(__name__)

_WD_MODEL = os.getenv("BRIEF_MODEL", "gpt-4o-mini")
_COOLDOWN_HOURS = 72          # 같은 이상은 3일에 한 번만 알림(나그 방지)

# 분류기가 실제 낼 수 있는 활동유형. 예전엔 config/brands.ACTIVITY_TYPES에
# '가격_프로모션'이 빠져 있어 여기에 목록을 따로 들고 있었다 — 사전이 두 벌이
# 되는 바로 그 경로라, 빠진 값을 config에 넣고 여기서는 import만 한다.
from config.brands import ACTIVITY_TYPES as _ACTIVITY_TYPES  # noqa: E402

_KNOWN_ACTIVITY = set(_ACTIVITY_TYPES)


# ── 중복 방지(high_alert_log 재사용) ─────────────────────────────────────────
def _dedup_ok(session, key: str) -> bool:
    """이 이상 키를 지금 알려도 되는지(쿨다운 내 기존 알림 없으면 True). fail-open."""
    try:
        row = session.execute(text(f"""
            SELECT 1 FROM {DB_SCHEMA}.high_alert_log
            WHERE brand = '__WATCHDOG__' AND sig = :k
              AND sent_at >= now() - (:h || ' hours')::interval
            LIMIT 1"""), {"k": key, "h": _COOLDOWN_HOURS}).fetchone()
        if row:
            return False
        session.execute(text(f"""
            INSERT INTO {DB_SCHEMA}.high_alert_log (brand, country, activity_type, sig, sent_at)
            VALUES ('__WATCHDOG__', '', 'watchdog', :k, now())"""), {"k": key})
        session.commit()
        return True
    except Exception as e:
        logger.debug("watchdog dedup 실패(알림 진행): %s", e)
        try:
            session.rollback()
        except Exception:
            pass
        return True


# ── 수집 헬스 이상감지 ───────────────────────────────────────────────────────
def check_collection_health(session, agg: dict | None = None) -> list[dict]:
    """소스별 급감·리테일 미갱신·오류율 이상을 찾아 findings 리스트로 반환."""
    findings: list[dict] = []

    # 1) 소스(collector_type)별 급감 판정.
    #
    #    기준일은 '오늘'이 아니라 **완결된 어제**다. 하루가 끝나기 전에 총량으로 재면
    #    수집이 아직 안 끝난 것을 급감으로 오판한다 — 실제 사고: 월요일 19:19에
    #    google_rss 2건으로 경보가 갔는데, 20시 주간 풀스캔이 돌자 최종 75건(중앙값의 4배)이었다.
    #    하루 늦게 알게 되지만 급감 대응은 어차피 같고, 매일 오는 오탐이 사라진다.
    #
    #    날짜는 KST로 끊는다. DB가 UTC라 그냥 ::date를 쓰면 하루 경계가 KST 09시가 되는데,
    #    바로 그 시각에 오전 수집이 돈다(실측 09:03~09:19). 몇 분만 당겨져도 전날로 밀린다.
    #    주간 풀스캔이 평균을 부풀리므로 평균 대신 '활동일수 + 중앙값'으로 판정한다.
    try:
        rows = session.execute(text(f"""
            SELECT collector_type,
                   (collected_at + interval '9 hours')::date AS dt,
                   count(*) AS c
            FROM {DB_SCHEMA}.news_articles
            WHERE collected_at >= now() - interval '16 days' AND collector_type IS NOT NULL
            GROUP BY 1, 2""")).fetchall()
        target = session.execute(text(
            "SELECT ((now() + interval '9 hours')::date - 1)")).scalar()   # 어제(KST)
        per: dict = {}
        for ct, dt, c in rows:
            if dt >= target + timedelta(days=1):
                continue                                   # 진행 중인 오늘은 판정에서 제외
            d = per.setdefault(ct, {"day": 0, "prior": []})
            if dt == target:
                d["day"] += int(c)
            else:
                d["prior"].append(int(c))
        # 여러 소스가 **같이** 줄면 우리 장애가 아니라 바깥 사정(연휴·주말·뉴스 비수기)이다.
        # 실제 오탐: 추석 연휴(9/24~) 기사량이 100건/일 → 6~12건/일로 떨어졌는데
        # naver_news 급감으로 3일 연속 경보가 갔다. 수집기·API는 정상이었다.
        _tot_t = sum(v["day"] for v in per.values())
        _tot_p = [sum(v["prior"][i] for v in per.values() if i < len(v["prior"]))
                  for i in range(max((len(v["prior"]) for v in per.values()), default=0))]
        _tot_med = sorted(_tot_p)[len(_tot_p) // 2] if _tot_p else 0
        _sitewide = bool(_tot_med) and _tot_t < _tot_med * 0.5
        if _sitewide:
            logger.info("전체 수집량이 중앙값의 %.0f%% — 소스별 급감 경보를 보류(바깥 사정 추정)",
                        _tot_t / _tot_med * 100)
            return findings

        for ct, d in per.items():
            prior = sorted(d["prior"])
            active_days = len(prior)                       # 그 이전 14일 중 수집된 날 수
            med = prior[len(prior) // 2] if prior else 0   # 중앙값(주간 스파이크 영향 적음)
            t = d["day"]
            # 저빈도 소스는 0건이 평소에도 흔하다 — reddit은 15일 중 11일만 들어오고
            # 중앙값이 2건이라 하루 0건이 정상 범위인데 경보가 갔다. 매일 꾸준히
            # 들어오던 소스(중앙값 3건 이상 + 14일 중 12일 이상)에만 0건 경보를 건다.
            if t == 0 and active_days >= 12 and med >= 3:
                # 거의 매일 오던 소스가 어제 0건 → 명백한 이상
                findings.append({
                    "type": "source_drop", "key": f"src:{ct}:{target}",
                    "title": f"수집 소스 '{ct}' 어제({target}) 0건 — 평소 거의 매일 수집",
                    "detail": (f"'{ct}'가 어제 0건. 그 전 14일 중 {active_days}일 수집(중앙값 {med}건/일)했는데 "
                               f"어제는 전무. 수집기를 단독 실행해 응답을 먼저 확인할 것."),
                })
            elif med >= 15 and active_days >= 10 and 0 < t < med * 0.2:
                # 고빈도 소스가 중앙값의 20% 미만으로 급감
                findings.append({
                    "type": "source_drop", "key": f"src:{ct}:{target}",
                    "title": f"수집 소스 '{ct}' 급감 — 어제({target}) {t}건 (중앙값 {med}건/일)",
                    "detail": (f"'{ct}'가 어제 {t}건으로 중앙값 {med}건의 {t/med*100:.0f}% 수준. "
                               f"수집기 단독 실행과 직전 잡 로그를 먼저 확인할 것."),
                })
    except Exception as e:
        logger.warning("소스 헬스 체크 실패: %s", e)

    # 2) 아마존 리테일 신선도 — 며칠째 미갱신(스크래핑 차단/구조변경 신호)
    try:
        _r = session.execute(text(
            f"SELECT MAX(capture_date), "
            f"       ((now() + interval '9 hours')::date - MAX(capture_date)) "
            f"FROM {DB_SCHEMA}.retail_rankings")).fetchone()
        cap = _r[0] if _r else None
        age = int(_r[1]) if _r and _r[1] is not None else None
        if cap and age is not None:
            if age >= 4:      # 주2회(월·목) 수집이라 4일 이상이면 이상
                findings.append({
                    "type": "retail_stale", "key": f"retail:{cap}",
                    "title": f"아마존 리테일 {age}일째 미갱신 (최신 {cap})",
                    "detail": (f"retail_rankings 최신 capture_date={cap} ({age}일 전). 아마존 베스트셀러 "
                               f"수집 잡 로그와 단독 실행 결과를 확인할 것."),
                })
    except Exception as e:
        logger.warning("리테일 신선도 체크 실패: %s", e)

    # 3) 이번 수집 오류율 — agg 전달 시
    if agg:
        attempts = (agg.get("brands", 0) * agg.get("countries", 0)) or 0
        errs = agg.get("errors", 0)
        if attempts and errs and errs / attempts > 0.4:
            samples = agg.get("error_samples") or []
            findings.append({
                "type": "error_rate", "key": "errrate",
                "title": f"수집 오류율 높음 — {errs}/{attempts}건 오류",
                "detail": (f"이번 수집에서 {attempts}건 중 {errs}건 오류(>40%). 예시: "
                           + " / ".join(samples[:3]) if samples else
                           f"이번 수집 {attempts}건 중 {errs}건 오류(>40%)."),
            })

    return findings


# ── AI 진단 ─────────────────────────────────────────────────────────────────
def _diagnose(findings: list[dict]) -> dict:
    """이상들에 대해 '가장 가능성 높은 원인 + 확인/조치 방향' 한 줄씩. {key: read}."""
    if not findings:
        return {}
    lines = [f"[{i}] {f['title']} — {f['detail']}" for i, f in enumerate(findings)]
    prompt = f"""너는 데이터 수집 파이프라인(뉴스·리테일 스크래핑, Python/APScheduler) 운영 엔지니어다.
아래 이상 항목마다 **무엇부터 확인해야 하는지**를 한 줄로 제시하라.

{chr(10).join(lines)}

규칙:
- 너에게 주어진 것은 **건수뿐이다.** 로그도, 응답 코드도, 소스 목록도 보지 못했다.
  그러니 원인을 단정하지 마라. "URL이 변경되었다", "차단되었다" 같은 서술은 금지다.
  실제로 이런 오진이 있었다 — 건수만 보고 "RSS 피드 URL 변경 추정"이라 했는데
  알고 보니 수집이 그 시각에 아직 안 끝났을 뿐 URL은 멀쩡했다.
- 대신 **사람이 바로 실행할 수 있는 확인 절차**를 쓴다.
  좋은 예: "해당 수집기 단독 실행해 응답 코드 확인"
           "직전 잡 로그에서 예외·타임아웃 유무 확인"
           "같은 날 다른 소스도 줄었는지 대조(네트워크 공통 문제 구분)"
  나쁜 예: "RSS URL 변경 추정", "봇 차단됨", "API 키 만료"
- 원인을 꼭 언급해야 하면 두 개 이상 병렬로 두고 구분법을 붙여라
  (예: "부분 실패인지 소스 변경인지 — 단독 실행 결과로 구분").
- 각 50자 내외, 한국어.
반드시 JSON만: {{"reads": [{{"i": 0, "read": "..."}}, ...]}} — 모든 인덱스 포함."""
    try:
        from openai import OpenAI
        import json as _json
        client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))
        resp = client.chat.completions.create(
            model=_WD_MODEL, max_tokens=500, temperature=0.3,
            response_format={"type": "json_object"},
            messages=[{"role": "user", "content": prompt}],
        )
        data = _json.loads(resp.choices[0].message.content or "{}")
        out = {}
        for it in data.get("reads", []):
            i = it.get("i")
            rd = (it.get("read") or "").strip()
            if isinstance(i, int) and 0 <= i < len(findings) and rd:
                out[findings[i]["key"]] = rd
        return out
    except Exception as e:
        logger.warning("watchdog 진단 실패: %s", e)
        return {}


# ── 2단계: 데이터 드리프트 감시 ──────────────────────────────────────────────
def _suggest_region(code: str, ko: str) -> str:
    """국가코드 → 권역. 사전에 있으면 그대로, 없으면 LLM에 묻는다.

    권역을 못 정하면 빈 문자열을 돌려준다 — 추측해서 엉뚱한 권역에 넣느니
    '기타'로 두는 편이 낫다(승인자가 보고 고칠 수 있다).
    """
    from config.vocab import REGION_ORDER, country_region
    r = country_region(code, "")
    if r and r != "기타":
        return r
    try:
        from openai import OpenAI
        allowed = [x for x in REGION_ORDER if x != "기타"]
        resp = OpenAI(api_key=os.getenv("OPENAI_API_KEY")).chat.completions.create(
            model=_WD_MODEL, max_tokens=20, temperature=0,
            messages=[{"role": "system", "content":
                       "국가를 K-뷰티 유통 권역 하나로 분류한다. 아래 중 하나만 답하라: "
                       + ", ".join(allowed) +
                       ". KR=한국, APAC=동아시아·오세아니아, SEA=동남아, NA=북미, "
                       "EU=유럽, ME=중동, LATAM=중남미, AF=아프리카, IN=인도, "
                       "SASIA=인도 외 남아시아, CIS=러시아·구소련권. "
                       "확신이 없으면 빈 문자열로 답하라."},
                      {"role": "user", "content": f"{code} ({ko})"}])
        out = (resp.choices[0].message.content or "").strip().upper()
        return out if out in allowed else ""
    except Exception as e:
        logger.debug("권역 제안 실패(%s): %s", code, e)
        return ""


def _suggest_country_ko(codes: list[str]) -> dict:
    """미매핑 국가코드 → {코드: 한국어명}. 확인 못 한 코드는 아예 빼서 돌려준다.

    예전에는 LLM이 실패하면 코드를 그대로 넣어 'MN=MN'을 제안했다. 받는 사람에게
    아무 정보가 없고, 그대로 승인하면 화면에 'MN'이 박힌다. 이제는 검색으로
    확인한 것만 제안하고, 나라가 아닌 토큰(global·unrelated·LATAM)은 제외한다.
    """
    out: dict = {}
    try:
        from signals.web_verify import verify_country
        for c in codes:
            v = verify_country(c)
            if v.get("is_country") and v.get("ko_name"):
                out[c] = v["ko_name"]
        if out or codes:
            return out
    except Exception as e:
        logger.warning("국가명 검색 확인 실패 — 구 방식으로: %s", e)

    out = {c: c for c in codes}
    try:
        from openai import OpenAI
        client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))
        resp = client.chat.completions.create(
            model=_WD_MODEL, max_tokens=200, temperature=0,
            messages=[{"role": "user", "content":
                       f"다음 국가코드(ISO 또는 약칭)를 한국어 국가명으로. 'CODE=한국어' 콤마구분 한 줄만: {', '.join(codes)}"}])
        txt = (resp.choices[0].message.content or "").strip()
        for pair in txt.replace("\n", ",").split(","):
            if "=" in pair:
                k, v = pair.split("=", 1)
                k, v = k.strip().upper(), v.strip()
                if k in out and v:
                    out[k] = v
    except Exception:
        pass
    return out



# 잡별 '이 주기 안에는 한 번 돌았어야 한다' 상한(일). 크론 주기보다 넉넉히 잡아
# 하루이틀 밀린 것으로는 안 울리게 한다.
#
# 🔴 **잡 id를 바꾸면 여기도 같이 바꿀 것.** 2026-11-12에 풀스캔을 월·화·수
# 세 조각으로 나누면서 id가 weekly_full → weekly_full_0/1/2로 바뀌었는데 이 표는
# 'weekly_full' 그대로였다. 그 id로는 앞으로 영영 기록이 안 쌓이므로, 마지막 기록
# (11-02)이 박제돼 **매번 '안 돌았다'고 울린다**. 실제로 11-13에 그렇게 울렸다.
# 없어진 id는 조용히 무시되는 게 아니라 영구 오탐이 된다.
_JOB_MAX_GAP_DAYS = {
    "daily_tier1": 2,
    # 풀스캔 3등분 — 조각마다 주 1회(월·화·수)라 상한은 조각 단위로 본다
    "weekly_full_0": 10, "weekly_full_1": 10, "weekly_full_2": 10,
    "weekly_momentum": 10,
    "brand_discovery": 3, "retail_ranking": 5, "oliveyoung_ranking": 3,
    "search_trends": 7, "google_trends": 5, "youtube_buzz": 3,
    "export_stats": 40, "dart_financials": 20, "trademark": 40,
    "score_snapshot": 10, "weekly_dedup": 10,
}


def check_job_runs(session) -> list[dict]:
    """예정대로 돌았어야 할 잡이 안 돈 것을 잡는다.

    지금까지는 실패(EVENT_JOB_ERROR)만 알렸고 '아예 실행되지 않은' 경우는 몰랐다.
    월간 잡은 한 번 걸러도 한 달을 모른다 — 실제로 상표 수집이 9/4에 안 돌았는데
    25일 뒤 수동 점검에서야 발견했다.

    job_runs 이력이 아직 없으면(기능 도입 직후) 조용히 넘어간다.
    """
    try:
        # 날짜는 KST로 끊는다. ran_at 은 timestamptz 인데 DB 세션이 UTC라
        # 그냥 ::date 를 쓰면 새벽 잡이 하루 전으로 밀려 보인다 — 11-03 06:00 에
        # 돈 모멘텀 잡이 알림에 "마지막 2026-11-02"로 찍혔다.
        rows = session.execute(text("""
            SELECT job_id,
                   MAX(ran_at + interval '9 hours')::date,
                   ((now() + interval '9 hours')::date
                    - MAX(ran_at + interval '9 hours')::date)
            FROM rival_intel.job_runs WHERE ok GROUP BY job_id""")).fetchall()
    except Exception:
        return []                       # 테이블 없음 = 아직 기록 시작 전
    if not rows:
        return []
    seen = {r[0]: (r[1], int(r[2] or 0)) for r in rows}
    late = []
    for jid, maxgap in _JOB_MAX_GAP_DAYS.items():
        if jid not in seen:
            continue                    # 한 번도 안 돈 잡은 도입 직후라 판단 보류
        last, gap = seen[jid]
        if gap > maxgap:
            late.append((jid, last, gap, maxgap))
    if not late:
        return []
    late.sort(key=lambda x: -x[2])
    body = " / ".join(f"{j} 마지막 {d}({g}일 전, 기준 {m}일)" for j, d, g, m in late[:5])
    return [{
        "type": "job_missed", "key": "job:missed:" + ",".join(j for j, *_ in late),
        "title": f"예정대로 안 돈 잡 {len(late)}건",
        "detail": (f"실패가 아니라 **실행 자체가 없었다**. {body}. "
                   f"스케줄러가 그 시각에 꺼져 있었거나 크론이 어긋났을 수 있다."),
        "read": "스케줄러 프로세스 가동 이력과 해당 잡의 CronTrigger 설정을 확인할 것",
    }]


# ── 데이터 신선도 ────────────────────────────────────────────────────────────
# 🔴 **잡이 돌았는지와 데이터가 늘었는지는 다른 질문이다.**
#
# 2026-11-07부터 올리브영 MCP가 401을 돌려주기 시작했는데, 수집 잡은 매일
# 정상 실행돼 "executed successfully"로 기록됐다. 위 check_job_runs는 잡 실행
# 이력만 보므로 7일 내내 정상이라고 판단했고, 11-13에 사람이 테이블을 직접
# 들여다보고서야 발견했다. 외부 소스가 조용히 끊기는 경로는 전부 이 모양이다.
#
# 임계값은 감이 아니라 최근 90일 실측 간격에서 잡았다(중앙/최대 기준).
#   news_articles 중앙1·최대1 → 3  |  retail_rankings 중앙1·최대2 → 4
#   oliveyoung_rankings 중앙1 → 3  |  oliveyoung_reviews 중앙7·최대8 → 12
#   social_metrics 중앙1 → 3       |  youtube_lang 중앙1 → 3
#   google_trends 중앙1 → 4        |  search_trends 중앙7(고정) → 12
#   brand_score_history 중앙7(고정) → 12
#
# 일부러 뺀 것 —
#   self_channel_products/meta : 90일 날짜 표본이 2·1개뿐이라 임계를 못 믿는다.
#                                같은 올영 MCP를 타므로 그룹 알림이 대신 잡는다.
#   trademark_goods            : fetched_at 날짜가 1개뿐(백필이라 불규칙).
#   watch_items                : 최대 간격 14일 — 정상인데도 울린다.
#   nice_financials/export_stats 등 월·연 단위 : check_job_runs가 이미 본다.
_DATA_MAX_AGE_DAYS = (
    # (소스 그룹, 테이블, 시간컬럼, 최대 허용 일수, 담당 잡 id)
    ("뉴스 수집",         "news_articles",       "collected_at",   3, "daily_tier1"),
    ("해외 리테일 랭킹",  "retail_rankings",     "capture_date",   4, "retail_ranking"),
    ("올리브영 채널",     "oliveyoung_rankings", "capture_date",   3, "oliveyoung_ranking"),
    ("올리브영 채널",     "oliveyoung_reviews",  "captured_at",   12, "oliveyoung_ranking"),
    ("소셜 지표",         "social_metrics",      "captured_date",  3, None),
    ("유튜브 버즈",       "youtube_lang",        "captured_date",  3, "youtube_buzz"),
    ("구글 트렌드",       "google_trends",       "period",         4, "google_trends"),
    ("네이버 검색트렌드", "search_trends",       "period",        12, "search_trends"),
    ("점수 스냅샷",       "brand_score_history", "capture_date",  12, "score_snapshot"),
)

_SILENT_FAIL_JOB_DAYS = 2   # 잡이 이 안에 돌았는데 데이터가 멈췄으면 '조용한 실패'


def check_data_freshness(session) -> list[dict]:
    """테이블이 실제로 갱신되고 있는지 본다. 멈춘 소스를 소스 그룹 단위로 묶어 알린다.

    잡 실행 이력과 대조해, 잡은 돌았는데 데이터만 멈춘 경우를 따로 짚는다.
    그게 외부 API 인증 만료·응답 변화의 전형적인 모양이고, 사람이 가장 늦게
    발견하는 종류다.

    테이블이나 컬럼이 없으면 조용히 건너뛴다(스키마가 앞서거나 뒤처질 수 있다).
    """
    try:
        jr = {r[0]: int(r[1] or 0) for r in session.execute(text(f"""
            SELECT job_id, ((now() + interval '9 hours')::date
                            - MAX(ran_at + interval '9 hours')::date)
            FROM {DB_SCHEMA}.job_runs WHERE ok GROUP BY job_id""")).fetchall()}
    except Exception:
        session.rollback()
        jr = {}

    groups: dict[str, list[tuple]] = {}
    for grp, tab, col, limit, job in _DATA_MAX_AGE_DAYS:
        try:
            row = session.execute(text(
                # date 컬럼이든 timestamptz 든 +9h 를 붙이면 둘 다 KST 날짜가 된다
                # (date 는 그날 09:00 이 될 뿐이라 날짜가 안 바뀐다).
                f"SELECT MAX({col} + interval '9 hours')::date, "
                f"       ((now() + interval '9 hours')::date "
                f"        - MAX({col} + interval '9 hours')::date) "
                f"FROM {DB_SCHEMA}.{tab}")).fetchone()
        except Exception:
            session.rollback()          # 없는 테이블/컬럼 — 트랜잭션만 되돌리고 통과
            continue
        if not row or row[0] is None:
            continue                    # 한 번도 안 쌓인 테이블은 판단 보류
        age = int(row[1] or 0)
        if age > limit:
            groups.setdefault(grp, []).append((tab, row[0], age, limit, job))

    findings: list[dict] = []
    for grp, items in groups.items():
        items.sort(key=lambda x: -x[2])
        body = " / ".join(f"`{t}` 마지막 {d}({a}일 전, 기준 {lim}일)"
                          for t, d, a, lim, _ in items)
        # 담당 잡이 최근 돌았는데 데이터가 멈췄나?
        silent = [t for t, _d, _a, _l, job in items
                  if job and jr.get(job) is not None and jr[job] <= _SILENT_FAIL_JOB_DAYS]
        if silent:
            detail = (f"**잡은 정상 실행됐는데 데이터가 늘지 않았다.** {body}. "
                      f"수집기가 외부에서 빈 응답을 받고도 성공으로 끝났을 수 있다 "
                      f"(인증 만료·응답 형식 변경·차단).")
            read = ("해당 수집기의 최근 HTTP 상태를 먼저 볼 것 — 401/403이면 키 만료, "
                    "200인데 0건이면 응답 형식 변경이다. 잡 실행 이력은 정상이므로 "
                    "스케줄러가 아니라 외부 소스 쪽을 봐야 한다")
        else:
            detail = (f"데이터가 멈췄다. {body}. 담당 잡이 돌지 않았을 수 있다.")
            read = "해당 잡의 실행 이력과 스케줄러 가동 상태를 확인할 것"
        findings.append({
            "type": "data_stale", "key": f"data:stale:{grp}",
            "title": f"{grp} — 데이터 갱신 멈춤",
            "detail": detail, "read": read,
        })
    return findings


# ── 축 단위 신선도 ───────────────────────────────────────────────────────────
# 🔴 **테이블이 살아 있다고 그 안이 다 살아 있는 건 아니다.**
#
# 위 check_data_freshness는 `SELECT MAX(period) FROM google_trends` 처럼
# 테이블 전체의 최신 날짜만 본다. 그래서 2026-11-01 이후 JP 지역이 6주간
# 한 줄도 안 들어왔는데도 GLOBAL·US가 매번 들어오는 바람에 MAX는 늘 어제였고,
# 파수꾼은 끝까지 '정상'이라고 했다(2026-12-17에 사람이 직접 세어서 발견).
# 원인은 지역 순서 고정 + 구글 429 누적이라 꼴찌 지역만 굶는 것이었다.
#
# 판정은 '오늘로부터 며칠'이 아니라 **'그 테이블의 최신 날짜로부터 며칠 뒤처졌나'**로
# 한다. 주기가 긴 소스(월간 상표)까지 같은 자로 잴 수 있다.
#
# 🔴 **아무 축에나 걸면 안 된다.** 축은 두 종류다.
#   정해둔 축  — 우리가 설정에 적어 둔 값(수집할 지역·국가·플랫폼). 빠지면 사고다.
#   발견되는 축 — 데이터에서 자연히 생기는 값(영상 언어 등). 들쭉날쭉이 정상이다.
# youtube_lang.lang으로 실측해 보니 발견형 축은 오탐이 10개 났다
# (no·si·sv·nl·mr… 한두 번 스친 언어들). 그래서 정해둔 축만 본다.
#
# (그룹, 테이블, 축 컬럼, 시간 컬럼, 허용 뒤처짐(일), 담당 잡)
# 🔴 구글 트렌드 임계가 4일에서 8일로 늘어난 건 느슨해진 게 아니라 **수집
# 체계가 바뀌어서**다. 세 지역을 한 회차에 받다가, 429 때문에 회차당 지역
# 하나로 바꿨다(GEO_DAY). 지역당 주 1회가 되면 정상 운영에서도 축 뒤처짐이
# 생긴다 — 아래는 실측이 아니라 **계산**이다(sim: 9주 관측):
#     정상 운영      축 뒤처짐 최대  5일 (GLOBAL 4 · US 5 · JP 5)
#     한 회차 결측   축 뒤처짐 최대 12일
# 4일로 두면 매주 정상인데도 울고, 12일로 두면 진짜 결측을 놓친다. 그 사이인
# 8일로 잡는다. 수집 요일(GEO_DAY)을 바꾸면 이 숫자도 다시 계산해야 한다.
_DATA_AXIS_MAX_LAG = (
    ("구글 트렌드",        "google_trends",     "geo",            "period",         8, "google_trends"),
    ("해외 리테일 랭킹",   "retail_rankings",   "country",        "capture_date",   7, "retail_ranking"),
    ("소셜 지표",          "social_metrics",    "platform",       "captured_date",  3, None),
    ("해외 상표",          "trademark_filings", "country",        "fetched_at",    45, "trademark"),
    ("뉴스 수집기",        "news_articles",     "collector_type", "collected_at",   7, "daily_tier1"),
)

_AXIS_MIN_DAYS = 5     # 90일 중 이만큼은 들어온 축만 본다(한두 번 스친 값 제외)
_AXIS_WINDOW_DAYS = 90


def check_axis_freshness(session) -> list[dict]:
    """테이블 안의 한 축만 멈춘 경우를 찾는다.

    테이블 전체는 매일 갱신되므로 check_data_freshness는 절대 못 잡는 종류다.
    없는 테이블/컬럼은 조용히 건너뛴다.
    """
    findings: list[dict] = []
    for grp, tab, axis, tcol, limit, job in _DATA_AXIS_MAX_LAG:
        try:
            rows = session.execute(text(f"""
                WITH t AS (
                  SELECT MAX(({tcol} + interval '9 hours')::date) AS tmax
                  FROM {DB_SCHEMA}.{tab}
                ), a AS (
                  SELECT COALESCE({axis}::text, '(없음)') AS k,
                         MAX(({tcol} + interval '9 hours')::date) AS amax,
                         COUNT(DISTINCT ({tcol} + interval '9 hours')::date) AS days
                  FROM {DB_SCHEMA}.{tab}
                  WHERE {tcol} >= now() - (:win || ' days')::interval
                  GROUP BY 1
                )
                SELECT a.k, a.amax::text, (t.tmax - a.amax) AS behind, a.days,
                       t.tmax::text
                FROM a CROSS JOIN t
                WHERE a.days >= :mind AND (t.tmax - a.amax) > :lim
                ORDER BY behind DESC
            """), {"win": _AXIS_WINDOW_DAYS, "mind": _AXIS_MIN_DAYS,
                   "lim": limit}).fetchall()
        except Exception:
            session.rollback()          # 없는 테이블/컬럼 — 통과
            continue
        # 사람이 내린 축(reddit 등)은 '이상'이 아니다. 신호등과 **같은 목록**을
        # 본다 — 여기만 안 빼두면 신호등은 초록인데 슬랙은 3일마다 계속 운다.
        try:
            from scheduler.health import retired_axis_values
            gone = retired_axis_values(tab, axis)
        except Exception:
            gone = set()
        rows = [r for r in rows if r[0] not in gone]
        if not rows:
            continue
        tmax = rows[0][4]
        body = " / ".join(f"`{k}` 마지막 {d}({b}일 뒤처짐)" for k, d, b, _n, _t in rows)
        findings.append({
            "type": "axis_stale",
            "key": "data:axis:%s:%s" % (tab, ",".join(sorted(r[0] for r in rows))),
            "title": f"{grp} — 일부만 멈춤 ({', '.join(r[0] for r in rows)})",
            "detail": (f"`{tab}` 전체는 {tmax}까지 들어오는데 {body}. "
                       f"테이블 단위로 보면 정상이라 일반 신선도 점검에는 안 걸린다 — "
                       f"그 축만 조용히 죽은 것이다."),
            "read": (f"해당 수집기가 이 축을 **실제로 호출하는지**, 호출했는데 빈 응답인지 "
                     f"먼저 가를 것. 순서가 고정된 반복문이면 늘 뒤쪽이 레이트리밋에 굶는다"
                     + (f" (담당 잡: {job})" if job else "")),
        })
    return findings


# ── 자격·이용기간 만료 ───────────────────────────────────────────────────────
# 🔴 **끊기고 나서 아는 것은 늦다.** 올리브영 MCP가 인증을 요구하기 시작했을 때
# 7일을 몰랐고, KIPRIS 월 예산이 바닥났을 때 닷새를 몰랐다. 끝나는 날을 미리
# 아는 것만이라도 먼저 알린다.
#
# 날짜는 사람이 발급처에서 보고 적는다 — API가 알려주지 않는다. 코드에 박아 두고
# 갱신하면 주석과 함께 바뀐다(환경변수로 빼면 어디 적혔는지 아무도 모른다).
_CREDENTIAL_DEADLINES = (
    # (이름, 끝나는 날, 며칠 전부터 알릴지, 무엇을 해야 하는지)
    ("KIPRIS Plus 오픈API 이용기간", date(2026, 12, 31), 45,
     "plus.kipris.or.kr → 마이페이지 → 서비스 구매내역에서 "
     "`상표 출원 속보`·`해외상표` 두 건을 재신청할 것. "
     "끊기면 국내·해외 상표 수집이 통째로 멈춘다"),
)


def check_credential_expiry(session) -> list[dict]:
    """발급처 이용기간이 끝나가는 것을 미리 알린다."""
    today = _today_kst()
    out = []
    for label, end, lead, todo in _CREDENTIAL_DEADLINES:
        left = (end - today).days
        if left > lead:
            continue
        if left < 0:
            title = f"{label} — **이미 끝났다**({end}, {-left}일 지남)"
            detail = f"{end} 로 이용기간이 끝났다. 지금 호출이 되고 있다면 유예일 뿐이다."
        else:
            title = f"{label} — {left}일 남음"
            detail = f"{end} 에 끝난다. 끝나고 나서 알면 그만큼 데이터가 빈다."
        out.append({
            "type": "cred_expiry",
            # 키에 남은 일수를 넣지 않는다 — 넣으면 매일 새 키가 되어 쿨다운을 빠져나간다.
            "key": f"cred:expiry:{label}:{end}",
            "title": title, "detail": detail, "read": todo,
        })
    return out


# 사옥 IP가 바뀌면 RDS 보안그룹에서 막힌다. 그때 증상은 '접속 거부'가 아니라
# **수집 0건**으로만 보여서, 원인을 찾는 데 하루가 통째로 날아간다.
# 2026-12-09 사옥 이전이 예정돼 있다 — 바뀐 IP를 위시켓에 통보해야 한다.
_EGRESS_ALLOWED = os.getenv("EGRESS_ALLOWED_IP", "125.143.163.67")
_EGRESS_SERVICES = ("https://checkip.amazonaws.com", "https://api.ipify.org")


def _public_ip() -> str | None:
    """나가는 공인 IP를 확인한다. 두 곳을 차례로 — 한 곳이 죽어도 되게."""
    import requests
    for url in _EGRESS_SERVICES:
        try:
            r = requests.get(url, timeout=5, headers={"User-Agent": "monitor/1.0"})
            if r.ok:
                ip = r.text.strip()
                if ip.count(".") == 3 and all(x.isdigit() for x in ip.split(".")):
                    return ip
        except Exception:
            continue
    return None


def check_egress_ip(session) -> list[dict]:
    """공인 IP가 허용목록과 달라졌는지 본다.

    키에 현재 IP를 넣는다 — IP가 또 바뀌면 새 키가 되어 다시 알린다.
    같은 IP로는 쿨다운에 걸려 조용하다.
    """
    if not _EGRESS_ALLOWED:
        return []
    now = _public_ip()
    if not now or now == _EGRESS_ALLOWED:
        return []
    return [{
        "type": "egress_ip",
        "key": f"net:egress_ip:{now}",
        "title": f"나가는 공인 IP가 바뀌었다 — {_EGRESS_ALLOWED} → {now}",
        "detail": ("AWS RDS 보안그룹은 등록된 IP만 받는다. 바뀐 IP가 등록돼 있지 않으면 "
                   "DB 접속이 막히는데, 겉으로는 '수집 0건'으로만 보인다."),
        "read": (f"위시켓에 새 IP({now}) 허용을 요청할 것. 반영 전까지 수집은 멈춘다. "
                 f"IP가 정상적으로 바뀐 것이라면 .env 의 EGRESS_ALLOWED_IP 도 같이 고쳐야 "
                 f"이 알림이 멎는다."),
    }]


def _today_kst() -> date:
    """DB가 UTC라 date.today()를 쓰면 새벽에 하루 어긋난다."""
    from datetime import timezone
    return (datetime.now(timezone.utc) + timedelta(hours=9)).date()


def check_data_drift(session) -> list[dict]:
    """미매핑 국가코드·새 활동유형·제품명 이상치를 감지 → 매핑/점검 제안."""
    findings: list[dict] = []
    # 1) 미매핑 국가코드(최근 7일 뉴스+리테일) — 화면에 코드로 노출될 위험
    try:
        from config.vocab import COUNTRY_KO as _COUNTRY_KO, COUNTRY_REGION, norm_country
        from storage.repository import known_mapping_codes, propose_mapping
        known = set(_COUNTRY_KO) | set(COUNTRY_REGION) | known_mapping_codes(session, "country")
        ccs = set()
        for (c,) in session.execute(text(
            f"SELECT DISTINCT country FROM {DB_SCHEMA}.news_articles "
            f"WHERE published_date >= now() - interval '7 days' AND country IS NOT NULL")):
            ccs.add(norm_country(c))      # ' GB'·'uk' 같은 표기차는 여기서 접힌다
        for (c,) in session.execute(text(
            f"SELECT DISTINCT country FROM {DB_SCHEMA}.retail_rankings "
            f"WHERE capture_date >= now()::date - 7 AND country IS NOT NULL")):
            ccs.add(norm_country(c))
        # 사전이 이미 아는 값은 뺀다. EU·NA·GCC처럼 나라는 아니지만 권역과
        # 한국어 라벨이 붙어 정상 표시되는 값까지 "문제"로 올리면 나그가 된다.
        from config.vocab import country_ko as _vko, country_region as _vreg
        handled = {c for c in ccs if _vko(c) != c or _vreg(c, "") not in ("", "기타")}
        unmapped = sorted(c for c in ccs
                          if c and c != "NULL" and c.isalpha() and len(c) <= 3
                          and c not in known and c not in handled)
        if unmapped:
            sugg = _suggest_country_ko(unmapped)
            # 검색으로 확인된 것만 제안한다. 못 믿을 제안을 올리면 그대로 승인돼
            # 화면에 코드가 박힌다.
            verified = [c for c in unmapped if sugg.get(c)]
            unknown = [c for c in unmapped if not sugg.get(c)]
            # 권역까지 같이 제안한다. 한국어명만 승인하면 그 나라는 여전히
            # 주간 브리핑에서 '기타'로 떨어진다 — 실제로 ES·PT·CZ 등
            # 42종 277건이 그렇게 새고 있었다.
            regs = {c: _suggest_region(c, sugg[c]) for c in verified}
            for c in verified:                       # 제안을 DB에 등록(pending)
                try:
                    propose_mapping(session, "country", c, sugg[c], region=regs.get(c))
                except Exception:
                    pass
            if verified:
                sugg_txt = ", ".join(
                    f"{c}={sugg[c]}" + (f"({regs[c]})" if regs.get(c) else "")
                    for c in verified)
                detail = (f"화면에 한국어명 없이 코드로 노출될 수 있음(예전 AE='UAE' 케이스). "
                          f"검색으로 확인한 제안: {sugg_txt}")
                if unknown:
                    detail += (f" · 나라가 아니거나 확인 못 한 값 {len(unknown)}개는 제외했습니다"
                               f"({', '.join(unknown[:6])}) — 분류기가 국가 칸에 엉뚱한 값을"
                               f" 넣고 있는지 봐야 합니다")
                findings.append({
                    "type": "drift_country", "key": "drift:cc:" + ",".join(verified),
                    "title": f"미매핑 국가코드 {len(verified)}개: {', '.join(verified)}",
                    "detail": detail,
                    "read": "슬랙봇에게 `매핑` 확인 후 `매핑 승인`(전체) 또는 `매핑 "
                            + verified[0] + "=" + sugg[verified[0]] + "`(개별)로 반영",
                })
            elif unknown:
                findings.append({
                    "type": "drift_country", "key": "drift:ccbad:" + ",".join(unknown),
                    "title": f"국가 칸에 나라가 아닌 값 {len(unknown)}개: {', '.join(unknown[:8])}",
                    "detail": "검색으로 확인해 보니 실제 나라가 아닙니다. 분류기가 국가 칸을"
                              " 잘못 채우고 있을 수 있어 매핑 제안은 올리지 않았습니다.",
                    "read": "분류 프롬프트의 country 규칙 점검 — 매핑으로 해결할 문제가 아닙니다",
                })
    except Exception as e:
        logger.warning("드리프트(국가) 체크 실패: %s", e)
    # 2) 새 활동유형 — 분류기 enum 밖 값(오분류/새 카테고리)
    try:
        known = _KNOWN_ACTIVITY
        ats = set()
        for (a,) in session.execute(text(
            f"SELECT DISTINCT activity_type FROM {DB_SCHEMA}.news_articles "
            f"WHERE published_date >= now() - interval '7 days' AND activity_type IS NOT NULL")):
            ats.add(a)
        newats = sorted(a for a in ats if a and a not in known)
        if newats:
            findings.append({
                "type": "drift_activity", "key": "drift:act:" + ",".join(newats),
                "title": f"새 활동유형 {len(newats)}개: {', '.join(newats)}",
                "detail": "분류기 정의(ACTIVITY_TYPES/enum) 밖 값. 오분류이거나 새 카테고리 등장.",
                "read": "classifier enum·config/brands.ACTIVITY_TYPES 정합성 점검",
            })
    except Exception as e:
        logger.warning("드리프트(활동유형) 체크 실패: %s", e)
    # 3) 제품명 이상치율 — 기사 제목/문장이 product_name에 섞임
    try:
        row = session.execute(text(f"""
            SELECT count(*) FILTER (WHERE product_name IS NOT NULL AND product_name <> ''),
                   count(*) FILTER (WHERE product_name IS NOT NULL AND product_name <> ''
                                    AND (char_length(product_name) > 40
                                         OR product_name ~ '[…?“”]'))
            FROM {DB_SCHEMA}.news_articles
            WHERE published_date >= now() - interval '7 days'""")).fetchone()
        tot, bad = int(row[0] or 0), int(row[1] or 0)
        if tot >= 20 and bad / tot > 0.35:
            findings.append({
                "type": "drift_product", "key": "drift:prod",
                "title": f"제품명 이상치 {bad}/{tot} ({bad/tot*100:.0f}%)",
                "detail": "product_name에 기사 제목·문장이 섞임(추출 규칙 이탈).",
                "read": "분류 프롬프트의 product_name 추출 규칙(제품명만) 점검",
            })
    except Exception as e:
        logger.warning("드리프트(제품명) 체크 실패: %s", e)
    return findings


# ── 2단계: 분류 품질 스팟체크 ────────────────────────────────────────────────
def check_classification_quality(session, sample: int = 10) -> list[dict]:
    """분류 품질 점검 — **코드로 확정할 수 있는 불일치만** 보고한다.

    예전엔 표본 10건을 LLM에 주고 "이상한 것을 지적하라"고 했는데, 판정 기준을 주지
    않아 취향 차이가 이견으로 나왔다("중요도를 medium으로 조정할 필요가 있음" 같은).
    게다가 '최대 5건'이 사실상 목표치가 돼 매번 5건을 채워 왔다.

    대신 규칙서에 명시된 두 가지만 본다. 둘 다 사람이 따질 여지가 없다.
      · importance ↔ strategic_score 불일치 (규칙: >=75 high, 55~74 medium, <=54 low)
      · 기사 어디에도 브랜드가 안 나오는데 incidental/unrelated가 아님
    """
    try:
        rows = session.execute(text(f"""
            SELECT id, brand, importance, COALESCE(strategic_score, 0),
                   title, COALESCE(title_ko, ''), COALESCE(details, ''),
                   COALESCE(brand_focus, '')
            FROM {DB_SCHEMA}.news_articles
            WHERE collected_at >= now() - interval '2 days'
              AND is_duplicate IS NOT TRUE AND is_self IS NOT TRUE
        """)).fetchall()
    except Exception as e:
        logger.warning("스팟체크 표본 조회 실패: %s", e)
        return []
    if not rows:
        return []

    try:
        from config.brands import BRAND_KO_NAMES
    except Exception:
        BRAND_KO_NAMES = {}

    def _expect(sc):
        return "high" if sc >= 75 else ("medium" if sc >= 55 else "low")

    def _cands(brand):
        return [c for c in ([brand, (brand or "").replace(" ", "")]
                            + list(BRAND_KO_NAMES.get(brand, []))) if c]

    def _mentioned(r):
        blob = " ".join([r[4] or "", r[5] or "", r[6] or ""]).lower()
        return any(c.lower() in blob for c in _cands(r[1]))

    def _confirm_ghosts(suspects):
        """1차(제목·요약)에서 안 걸린 것만 본문으로 재확인.

        예전엔 title·title_ko·details만 보고 '본문에도 없다'고 단정했다. details는
        분류가 만든 짧은 요약이라 브랜드명이 빠지는 일이 흔하다. 실측 24건 경고 중
        22건이 본문에는 멀쩡히 있던 오탐이었다(Beauty of Joseon 다수).
        본문을 162건 전수로 끌어오면 egress가 커지므로, 의심 건만 다시 읽는다.
        """
        if not suspects:
            return []
        ids = [r[0] for r in suspects]
        try:
            bodies = dict(session.execute(text(f"""
                SELECT id, lower(COALESCE(article_body,'') || ' '
                                 || COALESCE(article_body_ko,''))
                FROM {DB_SCHEMA}.news_articles WHERE id = ANY(:ids)
            """), {"ids": ids}).fetchall())
        except Exception as e:
            logger.warning("본문 재확인 실패(1차 결과 사용): %s", e)
            return suspects
        return [r for r in suspects
                if not any(c.lower() in bodies.get(r[0], "") for c in _cands(r[1]))]

    mism = [r for r in rows if r[3] and _expect(r[3]) != r[2]]
    ghost = _confirm_ghosts(
        [r for r in rows if r[7] not in ("incidental", "unrelated") and not _mentioned(r)])

    findings = []
    n = len(rows)
    if mism and len(mism) / n >= 0.10:      # 산발적 1~2건은 굳이 알리지 않는다
        ex = " / ".join(f"[{r[0]}] 점수 {r[3]}이면 {_expect(r[3])}인데 {r[2]}" for r in mism[:3])
        findings.append({
            "type": "classify_qa", "key": f"classify:score:{len(mism)}",
            "title": f"중요도가 점수 기준과 어긋남 — 최근 2일 {len(mism)}/{n}건",
            "detail": (f"분류 규칙은 strategic_score >=75 high, 55~74 medium, <=54 low인데 "
                       f"{len(mism)}건이 다르다. {ex}"),
            "read": "classifier/prompts.py의 점수↔중요도 정합 문구와 실제 출력 대조",
        })
    if ghost and len(ghost) / n >= 0.10:
        ex = " / ".join(f"[{r[0]}] {r[1]}" for r in ghost[:3])
        findings.append({
            "type": "classify_qa", "key": f"classify:ghost:{len(ghost)}",
            "title": f"브랜드가 기사에 없는데 무관 처리가 아님 — 최근 2일 {len(ghost)}/{n}건",
            "detail": (f"제목·요약·본문 어디에도 브랜드명(영문·한글 별칭 포함)이 없는데 "
                       f"brand_focus가 incidental/unrelated가 아니다. "
                       f"지표와 브리핑에 그대로 섞인다. {ex}"),
            "read": "brand_focus 'unrelated' 판정이 실제로 쓰이는지 분류 출력 확인",
        })
    return findings


def _daily_deep_ok(session) -> bool:
    """드리프트·스팟체크는 하루 1회만(수집이 하루 2회 돌아도 중복 방지)."""
    return _dedup_ok(session, "wd:deep_daily")


# ── 실행 진입점 ──────────────────────────────────────────────────────────────
def run_watchdog(agg: dict | None = None) -> int:
    """수집 완료 후 호출 — 헬스 이상 감지→쿨다운 필터→AI 진단→슬랙. 반환: 알린 건수."""
    session = get_session()
    try:
        findings = check_collection_health(session, agg)
        # 2단계 심층 체크(드리프트·분류 스팟체크)는 하루 1회만
        if _daily_deep_ok(session):
            try:
                findings += check_data_drift(session)
            except Exception as e:
                logger.warning("드리프트 체크 실패: %s", e)
            try:
                findings += check_classification_quality(session)
            except Exception as e:
                logger.warning("스팟체크 실패: %s", e)
            try:
                findings += check_job_runs(session)
            except Exception as e:
                logger.warning("잡 미실행 체크 실패: %s", e)
            try:
                findings += check_data_freshness(session)
            except Exception as e:
                logger.warning("데이터 신선도 체크 실패: %s", e)
            try:
                findings += check_axis_freshness(session)
            except Exception as e:
                logger.warning("축 단위 신선도 체크 실패: %s", e)
            try:
                findings += check_credential_expiry(session)
            except Exception as e:
                logger.warning("자격 만료 체크 실패: %s", e)
            try:
                findings += check_egress_ip(session)
            except Exception as e:
                logger.warning("공인 IP 체크 실패: %s", e)
        fresh = [f for f in findings if _dedup_ok(session, f["key"])]
        if not fresh:
            logger.info("watchdog: 새 이상 없음(전체 %d, 쿨다운 후 0)", len(findings))
            return 0
        # 사전 진단(read)이 없는 항목만 AI 진단
        need = [f for f in fresh if not f.get("read")]
        reads = _diagnose(need) if need else {}
        try:
            from notifications.slack import send_watchdog
            body_lines = []
            for f in fresh:
                rd = f.get("read") or reads.get(f["key"])
                body_lines.append(f"• *{f['title']}*\n{f['detail']}"
                                  + (f"\n🔧 _AI 진단:_ {rd}" if rd else ""))
            send_watchdog(f"🐕 파이프라인 파수꾼 — 이상 {len(fresh)}건 감지", "\n\n".join(body_lines))
        except Exception as e:
            logger.warning("watchdog 슬랙 전송 실패: %s", e)
        logger.info("watchdog: 이상 %d건 알림", len(fresh))
        return len(fresh)
    except Exception as e:
        logger.warning("watchdog 실행 실패: %s", e)
        return 0
    finally:
        session.close()


def diagnose_failure(job_id: str, exc: Exception, tb_str: str = "") -> None:
    """잡이 예기치 않게 크래시했을 때(APScheduler EVENT_JOB_ERROR) 원인·수정방향 AI 진단→슬랙."""
    tb_tail = (tb_str or "")[-1600:]
    prompt = f"""파이썬 데이터 수집 잡 '{job_id}'이 예기치 않게 실패했다. 아래 traceback을 보고
(1) 실패 원인 한 줄, (2) 수정 방향 한 줄을 한국어로 제시하라. 기술적·구체적으로.

에러: {type(exc).__name__}: {exc}

traceback(끝부분):
{tb_tail}"""
    summary = ""
    try:
        from openai import OpenAI
        client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))
        resp = client.chat.completions.create(
            model=_WD_MODEL, max_tokens=300, temperature=0.2,
            messages=[{"role": "user", "content": prompt}])
        summary = (resp.choices[0].message.content or "").strip()
    except Exception as e:
        logger.warning("실패 진단 LLM 실패: %s", e)
        summary = f"{type(exc).__name__}: {exc}"
    # 같은 잡 실패 쿨다운
    session = get_session()
    try:
        if not _dedup_ok(session, f"fail:{job_id}"):
            return
    finally:
        session.close()
    try:
        from notifications.slack import send_watchdog
        send_watchdog(f"🐕 파이프라인 실패 — 잡 '{job_id}' 크래시",
                      f"*{type(exc).__name__}:* {exc}\n\n🔧 _AI 진단:_\n{summary}")
    except Exception as e:
        logger.warning("실패 진단 슬랙 전송 실패: %s", e)
