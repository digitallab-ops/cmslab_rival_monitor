import os
from dotenv import load_dotenv
from sqlalchemy.engine import URL

load_dotenv()

OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")

# Naver News Search API (https://developers.naver.com)
NAVER_CLIENT_ID = os.getenv("NAVER_CLIENT_ID", "")
NAVER_CLIENT_SECRET = os.getenv("NAVER_CLIENT_SECRET", "")

# YouTube Data API v3 (https://console.cloud.google.com — 무료 1만 유닛/일)
# 미설정 시 YouTube 수집기는 자동 스킵
YOUTUBE_API_KEY = os.getenv("YOUTUBE_API_KEY", "")

DB_SCHEMA = "rival_intel"

# DB 연결 — 비밀번호 특수문자 문제를 피하기 위해 SQLAlchemy URL.create() 사용
DATABASE_URL = URL.create(
    drivername="postgresql+psycopg2",
    username=os.getenv("DB_USER", "postgres"),
    password=os.getenv("DB_PASSWORD", "postgres"),
    host=os.getenv("DB_HOST", "localhost"),
    port=int(os.getenv("DB_PORT", "5432")),
    database=os.getenv("DB_NAME", "postgres"),
    # 🔴 **암호화는 기본값에 맡기지 않는다.**
    # psycopg2 기본은 sslmode=prefer 다 — 서버가 받아주면 평문으로도 붙는다.
    # 이관 대상 RDS 는 rds.force_ssl=1 이라 평문을 거부하는데, 그 사실을
    # 컷오버 당일에야 알게 되면 수집이 통째로 선다. 지금 Supabase 도 SSL 을
    # 받으므로 양쪽 모두에서 require 가 통한다. 환경변수로 낮출 수는 있게 둔다.
    query={"sslmode": os.getenv("DB_SSLMODE", "require")},
)

CLASSIFIER_MODEL_FILTER = "gpt-4o-mini"
CLASSIFIER_MODEL_DETAIL = "gpt-4o-mini"

# 인사이트 생성 모델
#  - 시장 종합 인사이트: 기간당 1회·7일 캐시라 실호출 주 10~20회 → 상위 모델 써도 비용 미미(주 $1 미만).
#    계정에서 열려 있는 더 강력한 모델(예: 차기 gpt-5 계열)로 바꾸려면 이 값만 교체.
#  - 브랜드 카드: 브랜드×기간 다회 호출이라 비용 위해 mini 유지.
INSIGHT_MODEL_MARKET = os.getenv("INSIGHT_MODEL_MARKET", "gpt-4o")
INSIGHT_MODEL_BRAND  = os.getenv("INSIGHT_MODEL_BRAND", "gpt-4o-mini")

# HIGH 속보 Slack 즉시알림 문턱 — 이 strategic_score 이상만 발송('완전 하이'만).
# 나머지 HIGH는 일간 브리핑으로 요약됨. (실측: 85↑ 하루 ~5건, 88↑ 하루 <1건)
HIGH_ALERT_MIN_SCORE = int(os.getenv("HIGH_ALERT_MIN_SCORE", "85"))
# 속보 발행 최신성 게이트 — 발행일이 이보다 오래된 기사는 '속보'로 안 보냄(뒤늦게 수집된 옛뉴스 차단).
# 예: 6월 발탁 기사가 9월에 재수집돼도 속보 X. (브리핑·대시보드에는 정상 반영)
ALERT_MAX_AGE_DAYS = int(os.getenv("ALERT_MAX_AGE_DAYS", "10"))
# 수집 발행 최신성 필터 — 발행일이 이보다 오래된 기사는 분류·저장 자체를 안 함(분류비용 절감).
# 구글 RSS가 몇 달 전 기사를 다른 URL로 재수집하는 것을 원천 차단. 최근 창(브리핑·기간토글)은 유지되게 넉넉히.
COLLECT_MAX_AGE_DAYS = int(os.getenv("COLLECT_MAX_AGE_DAYS", "30"))
# 같은 사건 속보 중복억제 창(시간). 72h → 168h(7일): 몇 주 걸쳐 찔끔 수집되는 같은 캠페인 반복 차단.
HIGH_ALERT_DEDUP_HOURS = int(os.getenv("HIGH_ALERT_DEDUP_HOURS", "168"))

# 🔴 HIGH 속보를 **건건이 즉시** 쏠 것인가. 기본은 끔(0) — 모아서 하루 두 번 보낸다.
#
# 실측(2026-12-23, 최근 14일): 하루 평균 6통, 많은 날 18통이 건건이 나갔다.
# 그게 쌓여서 정작 봐야 할 것이 묻힌다는 판단으로 다이제스트로 돌렸다.
#     13:00  오전분 — 09:00 Tier1(~12:15 종료) 직후
#     20:30  오후분 — 17:00 Tier1(~20:10 종료) 직후
#
# 🔴 끌 때는 **high_alert_log 기록도 같이 안 남긴다.** 보내지도 않고 기록만 남기면
#    오후 다이제스트가 `already_alerted()` 로 "이미 속보로 나갔다"고 판단해
#    전부 빼버린다 — 즉 **아무 데서도 안 보이게 된다.** 둘은 한 몸이다.
#
# 급한 건이 있어 되돌리려면 .env 에 HIGH_ALERT_INSTANT=1.
HIGH_ALERT_INSTANT = os.getenv("HIGH_ALERT_INSTANT", "0").strip().lower() in ("1", "true", "yes")

# 의미 중복 병합
EMBED_MODEL = "text-embedding-3-small"
DEDUP_COSINE_THRESHOLD = 0.60   # 전이적(union-find) 병합 임계값. 브랜드 내 같은 사건 체인
                                # (실측: 같은 사건 0.42~0.85 체인연결, 무관 기사 0.17~0.30 → 안전)

COLLECTION_INTERVAL_PRIORITY = 3600
COLLECTION_INTERVAL_ALL = 21600

RSS_REQUEST_DELAY = 3

TITLE_SIMILARITY_THRESHOLD = 0.85
DEDUP_WINDOW_DAYS = 3

DAILY_TOKEN_BUDGET = 500_000
