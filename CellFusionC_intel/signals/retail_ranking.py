"""
아마존 베스트셀러 리테일 랭킹 수집 (실판매 성과 신호 = 서사의 '잘 나간다' 고리).

경쟁 브랜드가 아마존 카테고리 베스트셀러에서 몇 위인지 + 별점·리뷰수 =
뉴스(공급)·검색(수요) 다음의 '실제로 팔리나' 실측. 미국 시장 핵심 채널.

무자격증(공개 베스트셀러 페이지) · requests+bs4 서버렌더 파싱 · 봇체크 없음 확인.
한계: 아마존 9개국(AMAZON_SITES), 상위 100위 내 K뷰티 브랜드만 매칭 저장.
"""

import os
import re
import time
import logging
from datetime import date

import requests
from bs4 import BeautifulSoup
from sqlalchemy import text

from config.settings import DB_SCHEMA
from config.brands import (canonical_brand, is_monitored_brand,
                           ALL_BRANDS, SELF_BRANDS)
from storage.models import get_session

logger = logging.getLogger(__name__)

_UA_STR = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
           "(KHTML, like Gecko) Chrome/125.0 Safari/537.36")

# 셀퓨전씨 핵심영역(특화): 선케어 + 베이스/BB(미국 주력). is_core=True로 강조·가중.
CORE_CATEGORIES = {"선케어", "BB크림", "CC크림", "파운데이션", "틴티드모이스처", "DD크림"}

# 다국가 아마존 사이트. US는 세부 카테고리(핵심영역 특화), JP·DE는 광역(스킨케어·메이크업).
# 나쁜 노드는 런타임에 스킵. 아마존 실노드ID 확인 완료(JP·DE 구조 US와 동일).
AMAZON_SITES = {
    "US": {"domain": "amazon.com", "lang": "en-US,en;q=0.9", "nodes": [
        # 핵심영역(선·베이스/BB)
        ("11062591", "선케어"), ("7792268011", "BB크림"), ("7792269011", "CC크림"),
        ("11058871", "파운데이션"), ("7792276011", "틴티드모이스처"), ("7792270011", "DD크림"),
        # 광역 스킨케어
        ("11060451", "스킨케어"), ("11061301", "크림·모이스처"), ("11060901", "클렌저"),
        ("11061931", "토너"), ("11062031", "트리트먼트·마스크"), ("11061091", "스크럽"),
        ("11061941", "아이케어"),
    ]},
    "JP": {"domain": "amazon.co.jp", "lang": "ja-JP,ja;q=0.9", "nodes": [
        ("5267100051", "스킨케어"), ("170240011", "메이크업·페이스"),
    ]},
    "DE": {"domain": "amazon.de", "lang": "de-DE,de;q=0.9", "nodes": [
        ("122878031", "스킨케어"), ("122880031", "메이크업"), ("122876031", "스킨케어세트"),
    ]},
    # 루트 뷰티 베스트셀러(node="")로 국가 브레드스 확보(세부노드 없이). 프로브로 접근성 확인.
    "GB": {"domain": "amazon.co.uk", "lang": "en-GB,en;q=0.9", "nodes": [("", "뷰티")]},
    "FR": {"domain": "amazon.fr",    "lang": "fr-FR,fr;q=0.9", "nodes": [("", "뷰티")]},
    "IT": {"domain": "amazon.it",    "lang": "it-IT,it;q=0.9", "nodes": [("", "뷰티")]},
    "ES": {"domain": "amazon.es",    "lang": "es-ES,es;q=0.9", "nodes": [("", "뷰티")]},
    "AU": {"domain": "amazon.com.au","lang": "en-AU,en;q=0.9", "nodes": [("", "뷰티")]},
    "AE": {"domain": "amazon.ae",    "lang": "en-AE,en;q=0.9", "nodes": [("", "뷰티")]},

    # 2026-12-17 추가. 뉴스는 27개국에서 들어오는데 '실제로 팔리나'를 볼 수 있는
    # 나라가 9곳뿐이었다. 아마존이 실재하는 후보 10곳을 **고친 매처로** 프로브해
    # 매칭이 나온 곳만 넣는다(고치기 전 매처로 재면 가짜가 섞인다 —
    # MX는 1건으로 보였는데 그게 'B(lush)'였고, 고친 뒤 0이 됐다).
    #   NL 13건(메디큐브·바이오던스·셀리맥스) · CA 4 · IN 4 · SG 1
    #   안 넣음: MX 0 · BR 0 · PL 0 · SA 0 · SE 1(우리 시장 목록 밖) · TR 4(로레알뿐)
    # CA·SG·IN은 Tier1 국가인데 리테일 눈이 아예 없던 곳이고,
    # NL은 후보 중 K뷰티 밀도가 가장 높다(EU는 DE·FR·IT·ES뿐이었다).
    "NL": {"domain": "amazon.nl",    "lang": "nl-NL,nl;q=0.9", "nodes": [("", "뷰티")]},
    "CA": {"domain": "amazon.ca",    "lang": "en-CA,en;q=0.9", "nodes": [("", "뷰티")]},
    "IN": {"domain": "amazon.in",    "lang": "en-IN,en;q=0.9", "nodes": [("", "뷰티")]},
    "SG": {"domain": "amazon.sg",    "lang": "en-SG,en;q=0.9", "nodes": [("", "뷰티")]},
}
_BS_URL = "https://www.{domain}/gp/bestsellers/beauty/{node}?pg={pg}"

# 비모니터링이지만 아마존 상위 K뷰티 메이저(경쟁 지형 파악용 — 브랜드 추가 후보)
KBEAUTY_MAJORS = [
    "COSRX", "Medicube", "Biodance", "TirTir", "Laneige", "Isntree", "Some By Mi",
    "Haruharu", "Purito", "Pyunkang Yul", "Axis-Y", "Innisfree", "Iunik", "Skinfood",
    "Beauty of Joseon", "Anua",  # (모니터링과 겹쳐도 무해 — 매칭 사전 보강용)
]
# 매칭 까다로운 브랜드 별칭(정규화 후 부분일치)
_BRAND_ALIASES = {
    "Beauty of Joseon": ["beautyofjoseon"], "Dr.Jart+": ["drjart"],
    "Round Lab": ["roundlab"], "Roundlab": ["roundlab"], "Cos de Baha": ["cosdebaha"],
    "By Wishtrend": ["wishtrend"], "VT Cosmetics": ["vtcosmetics"], "Centellian24": ["centellian"],
    "b.plain": ["bplain"], "Some By Mi": ["somebymi"], "Pyunkang Yul": ["pyunkangyul"],
    "Axis-Y": ["axisy"],
}


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def _build_dict() -> dict:
    """브랜드 → [정규화 키워드 목록]. 모니터링 + 메이저."""
    d: dict = {}
    # 자사도 넣는다 — 경쟁사와 같은 기준(해외 판매 순위)으로 '우리 위치'를 재려면
    # 같은 매칭 사전에 올라 있어야 한다. 아마존에 안 팔면 그냥 안 잡힐 뿐이다.
    for b in list(ALL_BRANDS) + list(SELF_BRANDS) + KBEAUTY_MAJORS:
        keys = set(_BRAND_ALIASES.get(b, []))
        keys.add(_norm(b))
        d[b] = [k for k in keys if len(k) >= 4]
    return d


_BRAND_DICT = _build_dict()
_MONITORED = set(ALL_BRANDS)

# 🔴 **낱말 경계** — 예전엔 정규화한 제목에 브랜드 키가 부분 문자열로만 있으면
# 맞다고 했다. 글자를 다 붙여 버리니 남의 낱말 속에서 걸렸다.
# 실측(2026-12-17, 전수 22,151행 중 367행 = 1.7%가 가짜였다):
#     Lush     ← "B(lush)"                     11행 중 11행 전부
#     Thome    ← "Radiant At-(Home)"           59행 중 59행 전부
#     GlowM    ← "Korea (Glow M)ilky Rice"     81행 중 81행 전부
#     Isoi     ← "Crema V(iso I)dratante"      23행 중 23행 전부
#     S.NATURE ← 정규화 'snature'가 남의 말 속에 53행 중 53행 전부
#     Ilso     ← "Penc(il So)ft"              118행 중  81행
#     Dalba    ← "Vi(dal Ba)gnoschiuma"      1,294행 중  53행
# 이름이 짧을수록 심하다. 대시보드의 '해외 리테일' 칸이 통째로 거짓이었다
# (GlowM·Thome은 아마존에 아예 없는데 각각 49·38로 찍혀 있었다).
#
# 고친 방식: 정규화한 제목이 아니라 **원래 제목**에 대고, 브랜드 이름의 마디
# 사이에만 구분자를 허용하고 양 끝에 경계를 요구한다.
#   "Dr.Jart+"  → dr[구분자]*jart   ("DrJart"·"Dr.Jart" 둘 다 잡는다)
#   "L'Oreal"   → l[구분자]*oreal   (굽은 따옴표 ’ 도 구분자다)
#   "Lush"      → (?<![a-z0-9])lush(?![a-z0-9])   ("blush"엔 안 걸린다)
_SEP = r"[\s\.\-_'\u2019\u02bc]*"


def _brand_regex(token: str) -> str:
    """브랜드 표기 → 경계 있는 정규식.

    구분자는 **마디 사이가 아니라 글자 사이**에 허용한다. 마디 단위로 했더니
    달바가 통째로 빠졌다 — 아마존 제목의 실제 표기가 `d'alba`(1,060행)·
    `d'Alba`(181행)·`d’Alba`(11행)인데 우리 등록명은 'Dalba'라 마디가 하나뿐이고,
    그 한 마디 안에 따옴표가 끼어 안 맞았다(실측 1,252행이 날아갈 뻔했다).
    글자 사이를 열어도 양 끝 경계가 있어 'blush' 속 'lush'는 여전히 안 걸린다.
    """
    chars = [c for c in token.lower() if c.isalnum()]
    if not chars:
        return ""
    return (r"(?<![a-z0-9])" + _SEP.join(re.escape(c) for c in chars)
            + r"(?![a-z0-9])")


def _build_patterns() -> dict:
    """브랜드 → 컴파일된 경계 패턴 목록."""
    out: dict = {}
    for b in list(ALL_BRANDS) + list(SELF_BRANDS) + KBEAUTY_MAJORS:
        pats = []
        for tok in set(_BRAND_ALIASES.get(b, [])) | {b}:
            if len(_norm(tok)) < 4:
                continue
            rx = _brand_regex(tok)
            if rx:
                pats.append(re.compile(rx, re.IGNORECASE))
        if pats:
            out[b] = pats
    return out


_BRAND_PATTERNS = _build_patterns()


def _match_brand(title: str) -> "str | None":
    t = (title or "").lower()
    if not t:
        return None
    for brand, pats in _BRAND_PATTERNS.items():
        if any(p.search(t) for p in pats):
            return brand
    return None


def _parse_reviews(txt: str) -> "int | None":
    """리뷰 수 파싱 — 로케일별 천단위 구분자를 모두 처리.

    기존엔 콤마만 인정해서 유럽 마켓(de/es/fr/it)의 '21.610 Bewertungen'이 21로 잘렸다
    (실측: DE·ES·FR·IT 리뷰수가 전부 1/1000로 축소 저장 → 유럽 성과가 항상 0처럼 보임).
    리뷰 수는 정수이므로 숫자 사이의 . , 공백(NBSP 포함)은 모두 구분자로 간주한다.
    """
    m = re.search(r"\d[\d.,\s  ']{0,12}\d|\d", txt or "")
    if not m:
        return None
    digits = re.sub(r"\D", "", m.group(0))
    if not digits:
        return None
    try:
        return int(digits)
    except ValueError:
        return None


def _parse_rating(txt: str) -> "float | None":
    m = re.search(r"([\d.]+)\s*out of", txt or "")
    if not m:
        return None
    try:
        return float(m.group(1))
    except ValueError:
        return None


def _fetch_node(node: str, country: str, category: str,
                domain: str = "amazon.com", lang: str = "en-US,en;q=0.9",
                pages: int = 2) -> list[dict]:
    """한 카테고리 베스트셀러에서 매칭된 K뷰티 브랜드 행 추출."""
    headers = {"User-Agent": _UA_STR, "Accept-Language": lang}
    out: list[dict] = []
    for pg in range(1, pages + 1):
        url = _BS_URL.format(domain=domain, node=node, pg=pg)
        try:
            r = requests.get(url, headers=headers, timeout=20)
            if r.status_code != 200:
                logger.info("리테일 노드 %s(%s) status=%s → 스킵", node, category, r.status_code)
                break
            soup = BeautifulSoup(r.text, "lxml")
        except Exception as e:
            logger.warning("리테일 노드 %s 실패: %s", node, e)
            break
        faceouts = soup.select("div.zg-grid-general-faceout")
        if not faceouts:
            break
        for fo in faceouts:
            nm = fo.select_one(
                "div._cDEzb_p13n-sc-css-line-clamp-3_g3dy1, "
                "div._cDEzb_p13n-sc-css-line-clamp-4_2q2cc, span.a-size-base-plus")
            if not nm:
                continue
            title = nm.get_text(strip=True)
            brand = _match_brand(title)
            if not brand:
                continue
            rk = fo.find_previous(class_="zg-bdg-text")
            rank = None
            if rk:
                mrk = re.search(r"\d+", rk.get_text(strip=True))
                rank = int(mrk.group(0)) if mrk else None
            rating = _parse_rating((fo.select_one("span.a-icon-alt") or _Empty()).get_text(strip=True))
            rev_el = fo.select_one("span.a-size-small, a.a-size-small")
            reviews = _parse_reviews(rev_el.get_text(strip=True)) if rev_el else None
            link = fo.select_one("a.a-link-normal[href]")
            href = (f"https://www.{domain}" + link["href"].split("?")[0]) if link and link.get("href", "").startswith("/") else ""
            out.append({
                "retailer": "amazon", "country": country, "category": category,
                "brand": canonical_brand(brand) or brand,
                "is_monitored": is_monitored_brand(brand),
                "is_core": category in CORE_CATEGORIES,
                "product_name": title[:300], "rank": rank,
                "rating": rating, "review_count": reviews, "product_url": href,
            })
        time.sleep(2)
    return out


class _Empty:
    def get_text(self, *a, **k): return ""


def _ensure_table(session) -> None:
    session.execute(text(f"""
        CREATE TABLE IF NOT EXISTS {DB_SCHEMA}.retail_rankings (
            id BIGSERIAL PRIMARY KEY,
            retailer VARCHAR(20) NOT NULL DEFAULT 'amazon',
            country VARCHAR(4) NOT NULL,
            category VARCHAR(40),
            brand VARCHAR(100),
            is_monitored BOOLEAN DEFAULT FALSE,
            is_core BOOLEAN DEFAULT FALSE,
            product_name VARCHAR(300),
            rank INTEGER,
            rating REAL,
            review_count INTEGER,
            product_url TEXT,
            capture_date DATE NOT NULL,
            captured_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
            UNIQUE(retailer, country, category, product_name, capture_date)
        )
    """))
    session.execute(text(
        f"ALTER TABLE {DB_SCHEMA}.retail_rankings "
        f"ADD COLUMN IF NOT EXISTS is_core BOOLEAN DEFAULT FALSE"))
    session.execute(text(
        f"CREATE INDEX IF NOT EXISTS ix_retail_brand_date "
        f"ON {DB_SCHEMA}.retail_rankings (brand, capture_date DESC)"))
    session.commit()


def _save(session, row: dict, cap_date: date) -> None:
    session.execute(text(f"""
        INSERT INTO {DB_SCHEMA}.retail_rankings
            (retailer, country, category, brand, is_monitored, is_core, product_name,
             rank, rating, review_count, product_url, capture_date)
        VALUES (:retailer, :country, :category, :brand, :is_monitored, :is_core, :product_name,
                :rank, :rating, :review_count, :product_url, :cap)
        ON CONFLICT (retailer, country, category, product_name, capture_date) DO UPDATE SET
            rank = EXCLUDED.rank, rating = EXCLUDED.rating, is_core = EXCLUDED.is_core,
            review_count = EXCLUDED.review_count, captured_at = NOW()
    """), {**row, "cap": cap_date})


def run() -> dict:
    """아마존 베스트셀러 리테일 랭킹 수집. 반환 {captured, monitored, by_brand}."""
    cap_date = date.today()
    captured, monitored = 0, 0
    by_brand: dict = {}
    session = get_session()
    try:
        _ensure_table(session)
        for country, site in AMAZON_SITES.items():
            for node, category in site["nodes"]:
                try:
                    rows = _fetch_node(node, country, category,
                                       domain=site["domain"], lang=site["lang"])
                except Exception as e:
                    logger.warning("리테일 %s/%s 노드 오류: %s", country, category, e)
                    continue
                for row in rows:
                    _save(session, row, cap_date)
                    captured += 1
                    if row["is_monitored"]:
                        monitored += 1
                    by_brand.setdefault(row["brand"], []).append((country, category, row["rank"]))
                session.commit()
                logger.info("  리테일 %s/%-12s → 매칭 %d건", country, category, len(rows))
    finally:
        session.close()
    logger.info("리테일 랭킹 수집: 저장 %d건(모니터링 %d) · 브랜드 %d",
                captured, monitored, len(by_brand))
    return {"captured": captured, "monitored": monitored, "by_brand": by_brand}


if __name__ == "__main__":
    from dotenv import load_dotenv
    load_dotenv(os.path.join(os.path.dirname(__file__), "..", ".env"))
    logging.basicConfig(level=logging.INFO)
    print(run())
