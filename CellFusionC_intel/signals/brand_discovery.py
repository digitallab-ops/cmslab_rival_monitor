"""
신흥 브랜드 발견 — 미등록 K뷰티 브랜드를 광역 뉴스에서 자동 탐지 → '후보' 제안.

흐름: 광역 뉴스(구글 RSS, 카테고리 쿼리) → LLM으로 브랜드명 추출 → 이미 모니터링 중인
브랜드 제외 → 언급수 임계 이상만 brand_candidates 테이블에 적재(pending) →
새 후보를 슬랙으로 푸시(사람이 `추가 <브랜드>`로 승인해야 monitored_brands 등록).

자동 등록은 하지 않는다(오탐·잡음 브랜드 유입 방지). 제안만.
수동 실행: python -m signals.brand_discovery

brand_candidates.status — 다섯 가지뿐이고, 각각 '누가 왜 그렇게 뒀나'가 다르다.
  watching  기계가 한 번 봤다. 다른 날 또 잡히면 pending. 45일 조용하면 **삭제**
            (차단이 아니라 삭제 — 나중에 진짜 뜨면 처음부터 다시 발견되라고)
  pending   사람 판단 대기. 슬랙으로 주 1회 상기시킨다
  approved  monitored_brands 등록됨
  rejected  **영구 차단**. _known_set이 막아서 두 번 다시 안 올라온다
  deferred  사람이 보고 "지금은 아닌데 나중에 뜰 수 있다"고 보류. 알림에 안 뜨고
            만료 삭제도 안 되지만, 다른 날 두 번 재포착되면 pending으로 돌아온다.
            rejected와의 차이가 핵심이다 — 닫은 게 아니라 재워둔 것이다.
"""

import os
import re
import json
import time
import logging
from datetime import date
from urllib.parse import quote_plus

import feedparser

from sqlalchemy import text

from config.settings import DB_SCHEMA
from config.brands import ALL_BRANDS, SELF_BRANDS, BRAND_KO_NAMES, canonical_brand
from storage.models import get_session

logger = logging.getLogger(__name__)

_RSS = "https://news.google.com/rss/search?q={q}&hl={hl}&gl={gl}&ceid={ceid}"

# 카테고리 광역 쿼리 — 특정 브랜드가 아니라 '신흥 브랜드 조짐' 자체를 노림.
_QUERIES = [
    ("신상 (스킨케어 OR 화장품 OR 뷰티) 브랜드", "ko", "KR", "KR:ko"),
    ("K뷰티 (신흥 OR 급성장 OR 뜨는) 브랜드", "ko", "KR", "KR:ko"),
    ("올리브영 (신상 OR 인기 OR 랭킹) 브랜드", "ko", "KR", "KR:ko"),
    ("화장품 브랜드 (완판 OR 품절대란 OR 역주행 OR 매출 급증)", "ko", "KR", "KR:ko"),
    ('"korean skincare" brand (launch OR viral OR Sephora OR breakout)', "en-US", "US", "US:en"),
]

_MENTION_MIN = 2            # 한 번의 스냅샷에서 이 이상 언급돼야 관찰 대상
_WATCH_WINDOW_DAYS = 14     # 첫 목격 후 이 기간 안에 재등장해야 제안(넘으면 관찰 재시작)
_MAX_HEADLINES = 110        # LLM 입력 상한(토큰·비용 관리)

# 🔴 watching 은 **스스로 닫히지 않는다.** 재포착될 때마다 관찰 창이 리셋되니
# 영원히 남고, 몇 달 뒤 다시 잡히면 또 슬랙 알림이 난다(정샘물: 9/29 관찰 →
# 12/11 제안, 72일 뒤). 이 기간 동안 한 번도 안 잡히면 조용해진 것으로 보고 지운다.
# **rejected 로 닫지 않고 지우는 이유**: rejected 는 영구 차단이라, 지금은 작지만
# 나중에 진짜로 뜨는 브랜드를 영영 못 보게 된다. 지우면 다시 처음부터 관찰된다.
_WATCH_EXPIRE_DAYS = 45

# 제안(pending)이 이 기간 넘게 처리 안 되면 주 1회 상기시킨다.
# 승격 알림은 한 번만 가고 끝이라, 사람이 놓치면 그대로 묻힌다 —
# 실측으로 이퀄베리·설화수·헤라가 41일씩 방치돼 있었다.
_PENDING_STALE_DAYS = 7

# 브랜드가 아닌 것(유통사·플랫폼·제조사·그룹·일반명사) — LLM이 놓쳐도 여기서 확정 제거.
_BLOCK = {
    # 유통·플랫폼
    "olive young", "oliveyoung", "올리브영", "cj올리브영", "cj olive", "다이소", "daiso",
    "다이소몰", "쿠팡", "coupang", "무신사", "musinsa", "세포라", "sephora", "ulta", "아마존",
    "myntra", "nykaa", "notino", "lookfantastic", "asos", "shopee", "lazada",
    "rossmann", "watsons", "sociolla", "freemans", "macy", "boots",
    "amazon", "큐텐", "qoo10", "지그재그", "에이블리", "ably", "컬리", "kurly", "네이버", "naver",
    "카카오", "kakao", "gs샵", "홈쇼핑", "免税", "면세", "올영", "올리브", "더현대",
    "신세계", "롯데", "현대백화점", "이마트", "emart", "왓슨스", "watsons",
    "w컨셉", "wconcept", "11번가", "ssg", "티몬", "위메프", "오늘의집", "브랜디",
    # 유통사 기획전·전용관·행사 이름(브랜드가 아니다)
    "신상", "전용관", "기획전", "페스타", "festa", "세일", "위크", "week", "어워드", "award",
    "팝업", "popup", "pop-up", "챌린지", "challenge", "콜라보", "collabo",
    # 유통사·정부의 중소브랜드 육성·지원 프로그램 이름(브랜드가 아니다).
    # 실제 오탐: 'K-슈퍼루키'(CJ올리브영 동반성장 프로젝트)가 18건 언급으로 후보에 올라왔다.
    # 이런 기사는 "30개사 육성"처럼 브랜드를 '모아서 돕는' 내용이라 제품이 없다.
    "슈퍼루키", "super rookie", "위드 영", "with young", "동반성장", "상생",
    "육성", "지원사업", "공모", "중기부", "진흥원", "협약",
    # 제조사·그룹(모회사)
    "코스맥스", "cosmax", "한국콜마", "콜마", "kolmar", "아모레", "amore", "lg생활건강",
    "lg생건", "lg h&h", "애경", "cj", "cj제일제당",
    # 축약형도 막는다 — '구다이글로벌'은 걸리는데 기사가 '구다이'로만 쓰면 샜다.
    "구다이", "goodai", "더파운더즈", "달바글로벌", "에이피알",
}

# 위 _BLOCK은 부분일치라서 일반명사를 넣으면 진짜 브랜드까지 막는다.
# 실제로 'cosmetic'이 VT Cosmetics를, 'beauty'가 Beauty of Joseon을,
# '코스메틱'이 리쥬란코스메틱을 막고 있었다 — 이미 등록된 브랜드들이라
# 드러나지 않았을 뿐, 같은 형태의 신규 브랜드는 영영 제안되지 않았다.
# 카테고리 일반명사는 **이름 전체가 그 단어일 때만** 막는다.
_BLOCK_EXACT = {
    "k뷰티", "kbeauty", "k-beauty", "korean beauty", "화장품", "코스메틱", "cosmetic",
    "cosmetics", "skincare", "스킨케어", "뷰티", "beauty", "선크림", "앰플", "토너",
    "마스크팩",
    # 카테고리에 수식어가 붙은 형태 — '코스메틱'은 완전일치로 막는데
    # '더마 코스메틱'은 정규화해도 '더마코스메틱'이라 그물을 빠져나갔다.
    "더마코스메틱", "dermacosmetic", "더마화장품", "기능성화장품", "비건뷰티",
    "클린뷰티", "clean beauty", "vegan beauty", "인디브랜드", "인디뷰티",
    # 완전일치로만 — 부분일치에 두면 'apr'이 Apricot을, 'prizm'이 다른 이름을 막는다.
    "apr", "a.p.r.", "founders", "prizm", "프리즘",   # 프리즘=호텔 예약 서비스(뷰티 아님)
    # 성분명 — 프롬프트로만 "성분 제외"라 일러뒀더니 새지 않았다.
    # 실제 오탐: 'PDRN'이 5건 언급으로 슬랙 후보까지 올라왔다(쇼츠 해시태그 '#스킨케어 PDRN',
    # 성분 나열 기사 '펩타이드, PDRN, 콜라겐'). 성분은 여러 브랜드가 같이 쓰니 언급수가
    # 쉽게 쌓여 오히려 후보로 뜨기 좋다.
    # 완전일치로만 막는다 — 부분일치로 넣으면 Biodance 'Bio-Collagen',
    # '리쥬란' 계열처럼 성분명을 품은 진짜 브랜드가 영영 제안되지 않는다.
    "pdrn", "연어핵산", "엑소좀", "exosome", "콜라겐", "collagen", "레티놀", "retinol",
    "센텔라", "centella", "시카", "cica", "나이아신아마이드", "niacinamide",
    "펩타이드", "peptide", "히알루론산", "hyaluronic acid", "판테놀", "panthenol",
    "비타민c", "vitamin c", "아줄렌", "azulene", "세라마이드", "ceramide",
    "스쿠알란", "squalane", "마데카소사이드", "madecassoside", "트라넥삼산",
    "tranexamic acid", "살리실산", "salicylic acid", "글루타치온", "glutathione",
}


def _cmp_key(s: str) -> str:
    """비교용 정규화 — 하이픈·공백·점을 뗀다.

    'K-뷰티'가 차단어 'k뷰티'와 안 맞아 후보로 올라온 적이 있다.
    """
    return "".join(c for c in (s or "").lower() if c.isalnum())


_BLOCK_K = {_cmp_key(b) for b in _BLOCK if _cmp_key(b)}
_BLOCK_EXACT_K = {_cmp_key(b) for b in _BLOCK_EXACT if _cmp_key(b)}


def _strip_ver(k: str) -> str:
    """버전·회차 숫자를 뗀 형태. 'kbeauty20' → 'kbeauty'.

    일반명사는 완전일치로만 막는데(Beauty of Joseon을 살리려고), 뒤에 숫자가
    붙으면 그 그물을 빠져나간다. 실제로 신문 연재 제목 '[K-뷰티 2.0 시대]'에서
    딴 'K-Beauty 2.0'이 브랜드 후보로 슬랙까지 나갔다.
    숫자만 떼므로 Skin1004('skin')처럼 일반명사가 아닌 것은 영향이 없다.
    """
    return "".join(c for c in (k or "") if not c.isdigit())


# 'K-뷰티'처럼 **나라 한 글자 + 뷰티/beauty**는 전부 카테고리 용어다.
# K만 막아놨더니 'C-Beauty'(중국 뷰티)가 브랜드 후보로 슬랙에 나갔다.
# J-Beauty·C-Beauty·K-Beauty… 어느 글자가 와도 같은 성격이라 통째로 막는다.
_COUNTRY_CAT = re.compile(r"^[a-z가-힣](?:beauty|뷰티|cosmetic|코스메틱|스킨케어|skincare)$")


def _is_block(name: str, ko: str) -> bool:
    nk, kk = _cmp_key(name), _cmp_key(ko)
    for v in (nk, kk, _strip_ver(nk), _strip_ver(kk)):
        if not v:
            continue
        if v in _BLOCK_EXACT_K or _COUNTRY_CAT.match(v):
            return True
    return any(b in nk or (kk and b in kk) for b in _BLOCK_K)


def _ensure_tables(session) -> None:
    session.execute(text(f"""
        CREATE TABLE IF NOT EXISTS {DB_SCHEMA}.brand_candidates (
            name          VARCHAR(120) PRIMARY KEY,
            ko_name       VARCHAR(120),
            mention_count INTEGER DEFAULT 0,
            sample_titles TEXT,
            status        VARCHAR(20) DEFAULT 'pending',
            first_seen    DATE,
            last_seen     DATE,
            proposed_at   TIMESTAMP WITH TIME ZONE DEFAULT NOW()
        )
    """))
    session.commit()


def _recent_article_titles(session, days: int = 10, limit: int = 160) -> list[str]:
    """이미 수집한 기사 제목도 발견 재료로 쓴다.

    예전엔 광역 RSS 5개 쿼리(최대 110건)만 봤다. 그런데 신규 브랜드는 보통
    기존 브랜드 기사 안에서 먼저 언급된다 — 실제로 구다이글로벌의 신규 브랜드
    '뎁티'가 우리 DB에 18건이나 들어와 있었는데, 조선미녀·티르티르 브랜드
    쿼리로 수집된 것이라 발견 쪽 광역 쿼리에는 한 번도 안 걸렸다.
    이미 긁어온 기사를 다시 쓰는 것이라 수집 비용은 0이다.
    """
    try:
        rows = session.execute(text(f"""
            SELECT t FROM (
              SELECT COALESCE(NULLIF(title_ko,''), title) AS t,
                     MAX(published_date) AS pd
              FROM {DB_SCHEMA}.news_articles
              WHERE published_date >= CURRENT_DATE - :d
                AND is_duplicate IS NOT TRUE
                AND COALESCE(NULLIF(title_ko,''), title) <> ''
              GROUP BY 1
            ) q ORDER BY pd DESC LIMIT :n
        """), {"d": days, "n": limit}).fetchall()
        return [r[0].strip() for r in rows if r[0]]
    except Exception as e:
        logger.warning("발견: 기존 기사 제목 조회 실패: %s", e)
        return []


def _fetch_headlines() -> list[str]:
    seen, out = set(), []
    for q, hl, gl, ceid in _QUERIES:
        url = _RSS.format(q=quote_plus(q), hl=hl, gl=gl, ceid=ceid)
        try:
            feed = feedparser.parse(url)
        except Exception as e:
            logger.warning("발견 RSS 오류 [%s]: %s", q, e)
            continue
        for e in feed.entries[:40]:
            t = (getattr(e, "title", "") or "").strip()
            if t and t not in seen:
                seen.add(t)
                out.append(t)
        time.sleep(1.0)
    return out[:_MAX_HEADLINES]


def _known_set(session) -> tuple[set, set]:
    """이미 등록/제안된 브랜드 제외용. (영문 소문자 set, 한글 set)."""
    en = {b.lower() for b in ALL_BRANDS} | {b.lower() for b in SELF_BRANDS}
    ko = {a for aliases in BRAND_KO_NAMES.values() for a in aliases}
    # 셀퓨전씨 자체 한글명
    ko |= {"셀퓨전씨", "셀퓨전"}
    try:
        for r in session.execute(text(
                f"SELECT name, ko_names FROM {DB_SCHEMA}.monitored_brands")).fetchall():
            if r[0]:
                en.add(r[0].lower())
            for a in (r[1] or []):
                ko.add(a)
    except Exception:
        pass
    try:  # 이미 제안/처리(제외 포함)된 후보는 재제안 안 함.
        # 변형까지 넣어야 'A.P.R.'을 제외해도 'APR'로 다시 올라오는 일이 없다.
        # 단 watching·deferred는 빼면 안 된다 — 재포착돼야 pending으로 올라오기 때문이다.
        # deferred(보류)는 사람이 "지금은 아닌데 나중에 뜰 수 있다"고 판단해 재워둔 것이라,
        # 여기서 막아버리면 정작 그 브랜드가 해외로 나갔을 때 영영 안 올라온다.
        for r in session.execute(text(
                f"SELECT name, ko_name FROM {DB_SCHEMA}.brand_candidates "
                f"WHERE status NOT IN ('watching', 'deferred')")).fetchall():
            if r[0]:
                en |= {v.lower() for v in _corp_variants(r[0])}
            if r[1]:
                ko |= set(_corp_variants(r[1]))
    except Exception:
        pass
    # 운영사·지주사 이름은 브랜드가 아니다. '에이피알·구다이·달바글로벌, K-뷰티 엇갈린
    # 성장 셈법' 같은 운영사 비교 기사에서 회사명이 브랜드로 잡혀 올라온다(A.P.R. 실제 사례).
    # 승인하면 회사 뉴스(실적·M&A·주가)가 브랜드 활동으로 섞이고, 이미 등록된 산하
    # 브랜드(메디큐브)와 중복 집계된다. NICE 매핑에 있는 회사명을 그대로 제외어로 쓴다.
    # 단, 회사명이 곧 브랜드명인 곳((주)논픽션→논픽션, (주)토리든→토리든)은 빼면 안 된다.
    # 그 회사의 브랜드 태그 안에 회사 이름이 들어 있으면 '회사=브랜드'로 보고 건너뛴다.
    try:
        for co, tags in session.execute(text(
                f"SELECT DISTINCT company, COALESCE(brand_tags,'') FROM {DB_SCHEMA}.nice_company_brands "
                f"WHERE COALESCE(brand_tags,'') <> '' OR COALESCE(matched_brands,'') <> ''")):
            variants = _corp_variants(co)
            base = variants[0] if variants else ""
            for v in variants:      # 가장 짧은 형태가 브랜드명일 가능성이 높다
                if len(v) < len(base):
                    base = v
            if base and base in (tags or ""):
                continue            # 회사=브랜드 → 제외어로 쓰면 진짜 브랜드를 막는다
            for v in variants:
                en.add(v.lower())
                ko.add(v)
    except Exception:
        pass
    return en, ko


def _corp_variants(name: str) -> list:
    """'(주)에이피알' → ['(주)에이피알','에이피알','A.P.R.'처럼 점 제거한 형태'] 비교용 변형."""
    import re as _re
    base = _re.sub(r"\(주\)|\(유\)|㈜|주식회사|유한회사", "", name or "").strip()
    out = {name or "", base}
    out.add(base.replace(" ", ""))
    out.add(base.replace(".", ""))       # A.P.R. ↔ APR
    return [v for v in out if len(v) >= 2]


def _extract_brands(headlines: list[str]) -> list[dict]:
    """LLM으로 헤드라인에서 화장품 브랜드 고유명만 추출. 실패 시 []."""
    if not headlines:
        return []
    joined = "\n".join(f"- {h}" for h in headlines)
    prompt = f"""다음은 최근 뷰티/화장품 뉴스 헤드라인입니다.
여기서 **화장품·스킨케어 '브랜드' 고유명**만 뽑아주세요.

{joined}

규칙:
- 브랜드명만. 유통사(올리브영·쿠팡·무신사·세포라·아마존·큐텐), 성분(나이아신아마이드 등),
  일반명사(선크림·앰플·토너), 인물·매체명은 제외.
- **유통사의 기획전·전용관·행사 이름은 브랜드가 아니다.** 실제 오탐: '올영신상'(올리브영
  신상품 전용관)이 17건 언급으로 후보에 올라왔다. '○○페스타', '○○위크', '○○관',
  '○○신상'처럼 유통사가 만든 코너·행사명은 전부 제외하라.
  판단 기준: 그 이름으로 파는 **제품**이 있으면 브랜드, 제품을 **모아 파는 자리**면 아니다.
- **유통사·정부의 중소브랜드 육성·지원 프로그램 이름도 브랜드가 아니다.** 실제 오탐:
  'K-슈퍼루키'(CJ올리브영이 중기부와 운영하는 동반성장 프로젝트)가 18건 언급으로
  후보에 올라왔다. '○기 가동', '○○개사 육성', '동반성장', '자생력', '협약' 같은 말이
  함께 나오면 프로그램이다. 브랜드를 **모아서 돕는** 이름이지 제품을 파는 이름이 아니다.
- **운영사·제조사·지주사 이름은 브랜드가 아니다.** 대기업(아모레퍼시픽·LG생활건강)뿐 아니라
  신흥 운영사도 제외한다 — 에이피알(A.P.R.), 구다이글로벌, 달바글로벌, 더파운더즈,
  크레이버코퍼레이션, 엘앤피코스메틱, 해브앤비, 서린컴퍼니, 코스맥스, 한국콜마 등.
  판단 기준: '○○사(社)가 ~했다', '○○·○○·○○, 엇갈린 성장' 처럼 **기업 실적·M&A·상장·투자**
  맥락에서 나오는 이름은 회사다. 소비자가 제품에서 보는 이름만 브랜드다.
  (예: '에이피알'은 회사 → 제외, 그 회사의 '메디큐브'가 브랜드)
- 한 브랜드는 한 번만. 한글·영문 혼용이면 대표표기 하나로.
- 확실치 않으면 넣지 말 것(정밀도 우선).
JSON 배열만 출력: [{{"name":"영문 또는 대표표기","ko":"한글표기(없으면 빈문자열)"}}]"""
    try:
        from openai import OpenAI
        client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))
        resp = client.chat.completions.create(
            model="gpt-4o-mini",
            max_tokens=1200,   # 700이면 묶음에 따라 잘려 JSON 파싱이 깨졌다
            temperature=0.1,
            messages=[{"role": "user", "content": prompt}],
        )
        raw = (resp.choices[0].message.content or "").strip()
        raw = raw[raw.find("["): raw.rfind("]") + 1]
        data = json.loads(raw)
        return [d for d in data if isinstance(d, dict) and (d.get("name") or d.get("ko"))]
    except Exception as e:
        logger.warning("브랜드 추출 실패: %s", e)
        return []


# ── 같은 보도자료가 매체별로 다르게 실린 것을 한 건으로 묶기 ──────────────────
#
# 왜 문자 유사도가 아니라 의미 유사도인가 — 실측했다(2026-11-13).
# 같은 보도자료인데 매체가 제목을 다시 쓰면 글자는 거의 안 겹친다:
#   "싱클리, 숏폼 영상 23만 건 AI 분석…아누아·K18 부문별 소셜 영향력 1위"
#   "싱클리, 10월 소셜 지수 발표… 스킨케어 1위 '아누아' · 헤어 1위 'K18'"
#   → 문자 0.278 / 의미 0.681
# 반대로 다른 사건인데 글자는 많이 겹치는 경우도 있다:
#   "메디큐브, 울타뷰티 진출" vs "메디큐브, 나이카 입점" → 문자 0.623 / 의미 0.535
# 문자 유사도는 묶을 것(0.278~0.857)과 나눌 것(0.154~0.623)의 범위가 겹쳐서
# 어떤 임계값을 잡아도 멀쩡한 기사를 날린다. 의미 유사도는 겹치지 않는다.
#
# **임계값은 일부러 가운데(0.61)보다 높게 잡았다.** 안 묶어서 생기는 손해는
# 후보가 한 번 더 올라오는 것뿐이지만, 잘못 묶으면 진짜 사건이 사라진다.
# 같은 발표를 다루면서 해설을 덧붙인 기사는 0.508로 안전하게 분리된다.
_SYNDICATION_COS = 0.65

# ── 언어가 다른 같은 기사 ────────────────────────────────────────────────────
# 같은 글의 한글판·영문판은 의미 유사도가 생각보다 낮게 나온다. 실측:
#   "[K-뷰티 핫 이슈] … 셀리맥스(모공 관리)와 바렌(발 관리) 부각!"        ← 한글판
#   "11월 유튜브 폭발 인기! Celimax 모공 관리와 Baren 발 관리 … - Kagit"  ← 영문판
#   → 0.534. 임계(0.65) 아래라 따로 세서, 한 사건이 둘이 되고 최소 기준 2건을
#     채웠다. 'Baren'이 그렇게 후보로 올라왔다(2026-11-16).
#
# 🔴 **임계값을 낮추는 것은 답이 아니다.** 서로 다른 사건인데 표현이 겹치는
# 경우가 0.535였다 — 위 0.534보다 높다. 코사인 하나로는 절대 못 가른다.
#
# 두 번째 신호로 처음엔 "같은 브랜드 묶음을 말하는가"를 썼는데 **너무 헐렁했다.**
# 메디큐브 기사 8건(앱 다운로드·밀라노 팝업·울타 진출·나이카 입점·매출)이 전부
# {메디큐브, 에이피알}이라 한 덩어리로 뭉갰다 — 서로 다른 사건 5개가 1개가 됐다.
#
# 진짜 구분점은 "같은 브랜드를 말한다"가 아니라 **"같은 브랜드를 다른 글자로
# 적었다"**이다. 위 두 제목은 한쪽이 '셀리맥스/바렌', 다른 쪽이 'Celimax/Baren'이다.
# 한글 기사끼리는 이 뒤집힘이 없으므로 메디큐브 8건은 영향을 받지 않는다.
#
# 세 조건을 **모두** 만족해야 묶는다. 하나라도 빠지면 안 묶는다.
#   ① 의미 유사도가 _CROSSLANG_COS 이상 (완전 남남은 배제)
#   ② 두 제목이 짚는 브랜드 묶음이 정확히 같고, 2곳 이상
#      (1곳까지 허용하면 뷰앤디 면세점·뉴욕팝업·CES 세 사건이 뭉개진다)
#   ③ 그중 최소 한 브랜드를 **서로 다른 글자(한글↔로마자)로** 적었다
_CROSSLANG_COS = 0.45
_CROSSLANG_MIN_BRANDS = 2

_EMBED_CACHE: dict[str, list[float]] = {}
_SELF = "__self__"          # 아직 등록 안 된 후보 자신을 가리키는 자리표


def _title_brand_scripts(title: str, extra: list[str] | None = None) -> dict:
    """제목이 짚는 브랜드와 **어떤 글자로 적었는지**. {이름: {'hangul','latin'}}

    등록 브랜드는 config 별칭표로 대조하고(셀리맥스↔Celimax), 아직 등록 안 된
    후보는 호출자가 `extra`로 자기 표기들을 넘긴다(바렌↔Baren).
    """
    out: dict[str, set] = {}

    def _put(key: str, name: str) -> None:
        script = "hangul" if any("가" <= c <= "힣" for c in name) else "latin"
        out.setdefault(key, set()).add(script)

    extra_k = {(k or "").strip() for k in (extra or []) if (k or "").strip()}
    try:
        from config.brands import ALL_BRANDS, BRAND_KO_NAMES
        for b in ALL_BRANDS:
            # 후보로 들어온 이름이 마침 등록 브랜드이기도 하면(테스트·중복등록)
            # 같은 칸에 넣는다. 안 그러면 한 브랜드가 둘로 세어져 ②를 거저 통과한다.
            key = _SELF if b in extra_k else b
            for nm in [b] + list(BRAND_KO_NAMES.get(b) or []):
                if nm and _writes(title, nm):
                    _put(key, nm)
    except Exception as e:
        logger.debug("브랜드 대조 실패(%s): %s", title[:30], e)

    for k in extra_k:
        if _writes(title, k):
            _put(_SELF, k)
    return out


def _writes(title: str, name: str) -> bool:
    """제목이 이 표기를 그대로 담고 있는가. 로마자만 단어 경계를 본다.

    한글은 조사가 바로 붙어서(메디큐브가·메디큐브는) 뒤 경계를 둘 수 없다.
    """
    if any("가" <= c <= "힣" for c in name):
        return name in title
    return re.search(rf"(?<![0-9A-Za-z]){re.escape(name)}(?![0-9A-Za-z])",
                     title, re.IGNORECASE) is not None


def _distinct_stories(titles: list[str], keys: list[str] | None = None) -> list[list[str]]:
    """제목 목록을 '같은 사건'끼리 묶어서 그룹 목록으로 돌려준다.

    각 그룹의 첫 원소가 대표(가장 긴 제목 = 정보량이 많은 쪽).
    임베딩을 못 구하면 묶지 않고 전부 따로 돌려준다 — 묶기에 실패해서
    후보를 놓치는 것보다, 안 묶고 사람에게 보여주는 쪽이 낫다.

    `keys`는 지금 보고 있는 후보의 표기들(영문·한글). 언어가 다른 같은 기사를
    가려내는 데만 쓴다 — 위 _CROSSLANG_COS 주석 참조.
    """
    if len(titles) < 2:
        return [[t] for t in titles]

    try:
        from deduplication.semantic_dedup import embed_texts, _cosine
        todo = [t for t in titles if t not in _EMBED_CACHE]
        if todo:
            for t, v in zip(todo, embed_texts(todo)):
                _EMBED_CACHE[t] = v
        vecs = [_EMBED_CACHE[t] for t in titles]
    except Exception as e:
        logger.warning("보도자료 묶기 실패 — 묶지 않고 진행합니다: %s", e)
        return [[t] for t in titles]

    # union-find: A~B, B~C면 A·B·C가 한 사건
    parent = list(range(len(titles)))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    bmap = [_title_brand_scripts(t, keys) for t in titles]

    def _crosslang(a: dict, b: dict) -> bool:
        """같은 브랜드 묶음을 서로 다른 글자로 적었는가(= 언어만 다른 같은 기사)."""
        if len(a) < _CROSSLANG_MIN_BRANDS or a.keys() != b.keys():
            return False
        # 한쪽은 한글로만, 다른 쪽은 로마자로만 적은 브랜드가 하나라도 있어야
        return any(a[k].isdisjoint(b[k]) for k in a)

    for i in range(len(titles)):
        for j in range(i + 1, len(titles)):
            cos = _cosine(vecs[i], vecs[j])
            same = cos >= _SYNDICATION_COS
            if not same and cos >= _CROSSLANG_COS and _crosslang(bmap[i], bmap[j]):
                same = True
                logger.debug("언어 다른 같은 기사로 묶음(유사도 %.3f · 브랜드 %s): %s | %s",
                             cos, sorted(bmap[i]), titles[i][:40], titles[j][:40])
            if same:
                ri, rj = find(i), find(j)
                if ri != rj:
                    parent[ri] = rj

    buckets: dict[int, list[str]] = {}
    for i, t in enumerate(titles):
        buckets.setdefault(find(i), []).append(t)
    # 그룹 안은 긴 제목 먼저(대표), 그룹 순서는 원래 등장 순서를 지킨다
    out = [sorted(g, key=len, reverse=True) for g in buckets.values()]
    out.sort(key=lambda g: min(titles.index(t) for t in g))
    return out


def run() -> dict:
    cap = date.today()
    session = get_session()
    rss = _fetch_headlines()
    # 광역 RSS + 우리가 이미 수집한 기사 제목을 합쳐서 본다.
    mine = _recent_article_titles(session)
    seen, headlines = set(), []
    for t in rss + mine:
        if t and t not in seen:
            seen.add(t)
            headlines.append(t)
    logger.info("발견 재료: RSS %d + 기존기사 %d → 중복제거 %d건",
                len(rss), len(mine), len(headlines))
    if not headlines:
        logger.info("발견: 헤드라인 0건")
        session.close()
        return {"headlines": 0, "new": []}

    # 한 번에 270건을 넣으면 응답이 잘려 JSON 파싱이 깨진다(_MAX_HEADLINES가
    # 110인 이유). 묶음으로 나눠 호출하고 이름 기준으로 합친다.
    # 묶음이 크면 모델이 조용히 일부를 빠뜨린다 — 110건으로 돌렸을 때 '뎁티'가
    # 4번이나 나오는데도 추출 목록에서 빠졌다(4건만 따로 주면 바로 잡는다).
    _CHUNK = 55
    extracted, _seen_name = [], set()
    for i in range(0, len(headlines), _CHUNK):
        for d in _extract_brands(headlines[i:i + _CHUNK]):
            key = ((d.get("name") or d.get("ko") or "").strip().lower())
            if key and key not in _seen_name:
                _seen_name.add(key)
                extracted.append(d)
    logger.info("발견: 묶음 %d회 추출 → 후보명 %d개",
                (len(headlines) + _CHUNK - 1) // _CHUNK, len(extracted))
    new_candidates: list[dict] = []
    try:
        _ensure_tables(session)
        known_en, known_ko = _known_set(session)

        for d in extracted:
            name = (d.get("name") or d.get("ko") or "").strip()
            ko = (d.get("ko") or "").strip()
            if not name or len(name) < 2:
                continue
            if _is_block(name, ko):
                continue
            # 'A.P.R.'과 '에이피알'이 같은 것으로 걸리도록 점·공백을 뗀 형태까지 대조한다
            # 이미 등록된 브랜드면 건너뛴다. LLM이 한글명을 name 칸에 넣는 일이
            # 잦은데(예: name='메디큐브', ko=''), 예전엔 영문 집합하고만 대조해서
            # 메디큐브·아누아·조선미녀 같은 등록 브랜드가 '신규 후보'로 올라왔다.
            # canonical_brand는 한글·영문 표기를 모두 되돌린다.
            if canonical_brand(name) or (ko and canonical_brand(ko)):
                continue
            forms_en = {v.lower() for v in _corp_variants(name)}
            forms_ko = set(_corp_variants(ko)) if ko else set()
            if (forms_en & known_en) or (forms_ko & known_ko):
                continue
            # 언급수 = 이 이름이 등장한 **서로 다른 사건**의 수.
            # 기사 수를 그대로 세면 보도자료 하나가 매체 3곳에 실린 것이 '언급 3건'이
            # 된다 — K18이 그렇게 올라왔다(싱클리 소셜지수 발표 1건이 3건으로).
            keys = [k for k in {name, ko} if k]
            mine_h = [h for h in headlines if any(k in h for k in keys)]
            groups = _distinct_stories(mine_h, keys)
            cnt = len(groups)
            if cnt < _MENTION_MIN:
                logger.debug("   건너뜀 %s: 기사 %d건이지만 서로 다른 사건은 %d건",
                             name, len(mine_h), cnt)
                continue
            # 대표 제목만 보여준다. 같은 사건이 여러 매체면 '외 N곳'을 붙여
            # 사람이 '보도자료가 퍼진 것'인지 '여러 사건'인지 바로 알게 한다.
            samples = " · ".join(
                (g[0] + (f" (외 {len(g) - 1}곳)" if len(g) > 1 else "")) for g in groups
            )[:400]

            # 하루치 스냅샷만 보고 제안하면 보도자료 하나가 여러 매체에 실린 것도
            # 후보가 된다(A.P.R.이 그 사례 — 같은 날 운영사 비교 기사 2건).
            # 첫 포착은 watching으로 재워두고, **다른 날** 또 잡혀야 pending으로 올린다.
            # 이름뿐 아니라 한글명으로도 찾는다. 안 그러면 같은 브랜드가 영문('Looncell')과
            # 한글('루온셀')로 각각 후보가 된다(실제로 둘 다 목록에 올라왔다).
            prev = session.execute(text(
                f"SELECT status, first_seen, last_seen, name FROM {DB_SCHEMA}.brand_candidates "
                f"WHERE name = :n OR (:ko <> '' AND (ko_name = :ko OR name = :ko))"),
                {"n": name, "ko": ko or ""}).fetchone()

            if prev is None:
                session.execute(text(f"""
                    INSERT INTO {DB_SCHEMA}.brand_candidates
                        (name, ko_name, mention_count, sample_titles, status, first_seen, last_seen)
                    VALUES (:n, :ko, :c, :s, 'watching', :cap, :cap)
                """), {"n": name, "ko": ko or None, "c": cnt, "s": samples, "cap": cap})
                logger.info("   👀 관찰 시작: %s (언급 %d건)", name, cnt)
                continue

            status, first_seen, last_seen, row_name = prev[0], prev[1], prev[2], prev[3]
            if status not in ("watching", "deferred"):
                continue                      # pending/approved/rejected는 건드리지 않는다

            # deferred(보류)도 watching과 똑같은 관문을 통과해야 다시 올라온다.
            # 보류는 "한 번 보고 지금은 아니라고 판단한" 상태라, 언급 한 번에
            # 바로 올리면 그 판단이 무의미해지고 같은 알림이 다시 돈다.
            # 보류 시점의 first_seen은 과거라 첫 재포착은 아래 '재시작' 가지로 빠지고
            # (status는 deferred 그대로), 14일 안에 또 잡혀야 pending으로 승격된다.
            # 즉 '다른 날 두 번' — 진짜 움직이기 시작했을 때만 사람을 부른다.

            if last_seen == cap:
                continue                      # 같은 날 재실행 — 새로운 목격이 아니다

            # 첫 목격이 오래됐으면 연속성이 끊긴 것 → 관찰을 처음부터 다시 센다
            if first_seen and (cap - first_seen).days > _WATCH_WINDOW_DAYS:
                session.execute(text(
                    f"UPDATE {DB_SCHEMA}.brand_candidates SET first_seen=:cap, last_seen=:cap, "
                    f"mention_count=:c, sample_titles=:s WHERE name=:n"),
                    {"n": row_name, "c": cnt, "s": samples, "cap": cap})
                logger.info("   %s %s(간격 초과): %s",
                            "⏸" if status == "deferred" else "👀",
                            "보류 중 재포착" if status == "deferred" else "관찰 재시작", name)
                continue

            session.execute(text(f"""
                UPDATE {DB_SCHEMA}.brand_candidates
                SET status='pending', last_seen=:cap, sample_titles=:s,
                    mention_count=GREATEST(mention_count, :c), proposed_at=NOW()
                WHERE name=:n
            """), {"n": row_name, "c": cnt, "s": samples, "cap": cap})
            days = (cap - first_seen).days if first_seen else 0
            logger.info("   ✅ 제안 승격%s: %s (%d일에 걸쳐 재등장)",
                        "(보류 해제)" if status == "deferred" else "", name, days)
            # 대표 제목은 그룹에서 바로 꺼낸다. samples를 " · "로 되쪼개면
            # 제목 안에 가운뎃점이 든 기사가 잘린다
            # ("…스킨케어 1위 '아누아' · 헤어 1위 'K18'"이 실제로 그렇다).
            dupe = _similar_existing(session, name, ko or "")
            if dupe:
                logger.info("   🔁 기존 후보와 같은 것일 수 있다: %s ↔ %s", name, ", ".join(dupe))
            new_candidates.append({"name": name, "ko": ko, "count": cnt, "days": days,
                                   "sample": groups[0][0] if groups else "",
                                   "_dupe": dupe})
        session.commit()
        logger.info("발견: 헤드라인 %d · 추출 %d · 신규 후보 %d",
                    len(headlines), len(extracted), len(new_candidates))
        # 쌓인 것 정리 — 조용해진 관찰은 닫고, 묵은 제안은 상기시킨다.
        # 수집 실패와 무관하게 돌아야 하므로 각각 따로 감싼다.
        try:
            expired = _expire_watching(session)
            if expired:
                logger.info("관찰 만료 정리: %d건 삭제(%d일 이상 조용)",
                            expired, _WATCH_EXPIRE_DAYS)
        except Exception as e:
            logger.warning("관찰 만료 정리 실패: %s", e)
        try:
            stale = _remind_pending(session)
            if stale:
                logger.info("미처리 제안 상기: %d건", stale)
        except Exception as e:
            logger.warning("미처리 제안 상기 실패: %s", e)
    finally:
        session.close()

    new_candidates = _verify_candidates(new_candidates)

    if new_candidates:
        _notify_slack(new_candidates)
    return {"headlines": len(headlines), "extracted": len(extracted), "new": new_candidates}


# 자동으로 닫는 판정. 'company'는 일부러 뺐다 — 회사명과 브랜드명이 같은
# 브랜드(에스트라·아로마티카)를 회사로 잘못 보는 일이 있었고, 닫아 버리면
# 다시는 안 올라와 진짜 브랜드를 영영 잃는다. 회사로 보이는 건 닫지 말고
# 경고를 달아 올려서 사람이 판단하게 한다(슬랙 한 줄이 훨씬 싸다).
# 아래 넷은 68회 판정에서 한 번도 진짜 브랜드를 오인하지 않았다.
_REJECT = {"retailer": "유통사·플랫폼", "ingredient": "성분명",
           "category": "카테고리·행사명", "unrelated": "뷰티 무관"}


def _verify_candidates(cands: list[dict]) -> list[dict]:
    """슬랙에 올리기 전에 검색으로 정체를 확인한다.

    차단 목록은 아는 것만 막는다. 'hy'(옛 한국야쿠르트)처럼 처음 보는 이름은
    막을 방법이 없어서, 회사인데 브랜드로 제안되는 일이 반복됐다. 사람이 후보를
    받으면 어차피 검색부터 하니 그 단계를 앞당긴다.

    판정 실패(unknown)는 그대로 올린다 — 확신 없이 거르면 진짜 신흥 브랜드를
    놓친다. 대신 슬랙에 '검증 못 함'이라고 적어 사람이 더 보게 한다.
    """
    if not cands:
        return cands
    try:
        from signals.web_verify import verify_brand
    except Exception as e:
        logger.warning("검증 모듈 로드 실패 — 검증 없이 제안: %s", e)
        return cands

    kept, dropped = [], []
    for c in cands:
        try:
            v = verify_brand(c["name"], c.get("ko") or "",
                             [c["sample"]] if c.get("sample") else [])
        except Exception as e:
            logger.warning("검증 실패(%s) — 그대로 제안: %s", c["name"], e)
            kept.append(c)
            continue
        verdict = v.get("verdict", "unknown")
        if verdict in _REJECT:
            c["_why"] = _REJECT[verdict]
            c["_reason"] = v.get("reason", "")
            c["_actual"] = v.get("actual_brand") or ""
            dropped.append(c)
            continue
        c["_verdict"] = verdict
        c["_reason"] = v.get("reason", "")
        c["_actual"] = v.get("actual_brand") or ""
        if not c.get("ko") and v.get("ko_name"):
            c["ko"] = v["ko_name"]
        kept.append(c)

    if dropped:
        _close_rejected(dropped)
        for d in dropped:
            logger.info("   🚫 검증 탈락: %s — %s%s", d["name"], d["_why"],
                        f" (실제 브랜드: {d['_actual']})" if d.get("_actual") else "")
    logger.info("검증: 제안 %d · 탈락 %d", len(kept), len(dropped))
    return kept


def _close_rejected(dropped: list[dict]) -> None:
    """검증에서 떨어진 후보를 rejected로 닫아 매일 다시 올라오지 않게 한다."""
    try:
        session = get_session()
        try:
            session.execute(text(f"""
                UPDATE {DB_SCHEMA}.brand_candidates SET status = 'rejected'
                WHERE name = ANY(:n) AND status IN ('pending', 'watching')
            """), {"n": [d["name"] for d in dropped]})
            session.commit()
        finally:
            session.close()
    except Exception as e:
        logger.warning("탈락 후보 닫기 실패: %s", e)


def _expire_watching(session) -> int:
    """오래 조용한 watching 후보를 지운다. 반환: 지운 수.

    지우기 전에 로그로 남긴다 — 어떤 이름이 사라졌는지 나중에 확인할 수 있어야 한다.

    🔴 deferred(보류)는 여기 걸리면 안 된다. watching은 '기계가 한 번 봤다'라
    조용해지면 지우는 게 맞지만, deferred는 사람이 보고 "지금은 아닌데 해외로
    나가면 다시 보자"고 결정한 것이다. 조용한 게 지울 이유가 아니라 보류한
    이유 그 자체다. 아래 두 쿼리의 status='watching' 조건이 그 방어선이다 —
    status IN (...) 으로 넓히지 말 것.
    """
    rows = session.execute(text(f"""
        SELECT name, ko_name, last_seen FROM {DB_SCHEMA}.brand_candidates
        WHERE status='watching' AND last_seen < CURRENT_DATE - :d
        ORDER BY last_seen
    """), {"d": _WATCH_EXPIRE_DAYS}).fetchall()
    if not rows:
        return 0
    for n, ko, ls in rows:
        logger.info("   🗑 관찰 만료(%s 이후 재포착 없음): %s%s",
                    ls, n, f" ({ko})" if ko and ko != n else "")
    session.execute(text(f"""
        DELETE FROM {DB_SCHEMA}.brand_candidates
        WHERE status='watching' AND last_seen < CURRENT_DATE - :d
    """), {"d": _WATCH_EXPIRE_DAYS})
    session.commit()
    return len(rows)


def _remind_pending(session) -> int:
    """처리 안 된 제안을 주 1회 상기시킨다. 반환: 미처리 수.

    승격 알림은 **한 번만** 가고 끝난다. 사람이 그때 못 보면 그대로 묻힌다 —
    로레알이 37일, 설화수·헤라가 41일씩 그렇게 방치됐다.
    월요일에만 보낸다. 매일 보내면 그것대로 소음이다.
    """
    from datetime import date
    if date.today().weekday() != 0:          # 0=월요일
        return 0
    rows = session.execute(text(f"""
        SELECT name, ko_name, mention_count, proposed_at::date,
               CURRENT_DATE - proposed_at::date AS age
        FROM {DB_SCHEMA}.brand_candidates
        WHERE status='pending' AND proposed_at::date <= CURRENT_DATE - :d
        ORDER BY proposed_at
    """), {"d": _PENDING_STALE_DAYS}).fetchall()
    if not rows:
        return 0
    try:
        from notifications.slack import _post, mention_prefix
    except Exception as e:
        logger.warning("슬랙 모듈 로드 실패: %s", e)
        return len(rows)
    lines = [f"{mention_prefix()}*📋 미처리 브랜드 후보 {len(rows)}건* — 승인/제외를 기다리고 있어요",
             "_봇에게(@멘션): `승인 <브랜드>` 등록 · `제외 <브랜드>` 무시_", ""]
    for n, ko, cnt, at, age in rows[:12]:
        label = n + (f" ({ko})" if ko and ko != n else "")
        lines.append(f"• *{label}* — 언급 {cnt}건 · {age}일 방치 (제안 {at})")
    if len(rows) > 12:
        lines.append(f"_…외 {len(rows) - 12}건_")
    _post({"text": "\n".join(lines)}, secondary=False)
    return len(rows)


def _similar_existing(session, name: str, ko: str) -> list:
    """같은 브랜드를 다른 표기로 적은 기존 후보가 있나 — **찾기만 한다. 합치지 않는다.**

    지금 중복 방지는 `name`·`ko_name` **완전일치**뿐이라(위 prev 조회) 이런 게 샌다:
        The History of Whoo(더후) ↔ Whoo(후)   HWAHAE(화해) ↔ 화해글로벌   앳홈 ↔ 앳홈 톰

    🔴 **자동으로 합치면 안 된다.** 실측(2026-12-23, 후보 91건 전수 대조)에서
       포함관계로 걸린 10쌍 중 **3쌍이 남남**이었다:
           Amuse(어뮤즈) ↔ Muse(뮤즈)      ← 'muse' 가 'amuse' 안에 있다
           LIPS(립스)    ↔ VIVID(립스티커즈)
       Amuse 는 이미 등록된 브랜드다. 합쳤으면 Muse 가 먹혀 조용히 사라졌다.
       그래서 사람이 보도록 슬랙 제안에 한 줄 붙이기만 한다.
    """
    try:
        rows = session.execute(text(
            f"SELECT name, COALESCE(ko_name,''), status FROM {DB_SCHEMA}.brand_candidates "
            f"WHERE name <> :n AND status <> 'rejected'"), {"n": name}).fetchall()
    except Exception:
        return []
    mine = {k for k in (_cmp_key(name), _cmp_key(ko)) if len(k) >= 2}
    hits = []
    for rn, rko, st in rows:
        theirs = {k for k in (_cmp_key(rn), _cmp_key(rko)) if len(k) >= 2}
        for a in mine:
            for b in theirs:
                if a in b or b in a:
                    hits.append("%s%s" % (rn, " (%s)" % rko if rko and rko != rn else ""))
                    break
            else:
                continue
            break
    return hits[:3]


def _notify_slack(cands: list[dict]) -> None:
    """새 후보를 슬랙으로 제안(제안만 — 승인은 봇에서 `추가 <브랜드>`)."""
    try:
        from notifications.slack import _post, mention_prefix
    except Exception as e:
        logger.warning("슬랙 모듈 로드 실패: %s", e)
        return
    # 승인해야 넘어가는 알림이라 관리자를 멘션한다 — 채널을 음소거해도 멘션은 뜬다
    lines = [f"{mention_prefix()}*🆕 신흥 브랜드 후보 {len(cands)}건* — 레이더에 없던 브랜드가 최근 뉴스에 떴어요",
             "_봇에게(@멘션): `승인 <브랜드>` 등록 · `후보` 목록 · `제외 <브랜드>` 무시_",
             "_※ 등록/제외는 관리자만(SLACK_BRAND_ADMINS). 내 ID는 `내 아이디`_", ""]
    for c in cands[:15]:
        label = c["name"] + (f" ({c['ko']})" if c.get("ko") and c["ko"] != c["name"] else "")
        lines.append(f"• *{label}* — 언급 {c['count']}건")
        if c.get("sample"):
            lines.append(f"    ↳ {c['sample'][:80]}")
        # 검색으로 확인한 내용을 같이 보여준다 — 승인 전에 또 찾아보지 않도록.
        if c.get("_verdict") == "unknown":
            lines.append("    ⚠️ 검색으로 확인 못 했습니다 — 직접 보고 판단해 주세요")
        elif c.get("_verdict") == "company":
            # 닫지 않고 올린다. 회사명=브랜드명인 진짜 브랜드일 수도 있어서다.
            tail = f" 실제 브랜드는 '{c['_actual']}'로 보입니다." if c.get("_actual") else ""
            lines.append(f"    ⚠️ 회사로 보입니다 —{tail} 회사면 `제외`, "
                         f"회사명이 곧 브랜드명이면 `승인` 해주세요")
            if c.get("_reason"):
                lines.append(f"    ↳ {c['_reason'][:110]}")
        elif c.get("_reason"):
            lines.append(f"    ✅ 확인: {c['_reason'][:110]}")
        # 같은 브랜드를 다른 표기로 적은 후보가 이미 있을 수 있다. 합치지 않고 알리기만 한다 —
        # 'Amuse(어뮤즈)'와 'Muse(뮤즈)'처럼 남남인데 포함관계인 쌍이 실제로 있다.
        if c.get("_dupe"):
            lines.append("    🔁 기존 후보와 같은 브랜드일 수 있습니다: %s"
                         % ", ".join(c["_dupe"]))
    _post({"text": "\n".join(lines)}, secondary=False)


if __name__ == "__main__":
    from dotenv import load_dotenv
    load_dotenv(os.path.join(os.path.dirname(__file__), "..", ".env"))
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    print(run())
