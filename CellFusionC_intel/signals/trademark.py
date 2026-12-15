"""
KIPRIS 해외상표 출원 수집 (진출 선행신호).

경쟁 브랜드가 미국·일본에 상표를 내면 = 해당 시장 진출 임박(뉴스보다 선행).
KIPRIS Plus '해외상표' API(ForeignTradeMark)로 브랜드 상표명 검색 → US/JP 상표를
rival_intel.trademark_filings에 적재.

자격증명: .env KIPRIS_KEY (plus.kipris.or.kr accessKey, data.go.kr 키와 다름).
한계: 이 API는 미국·일본 등록공보만. **EU·중국·동남아는 수집 경로가 아예 없다** —
      화면에 0건으로 적으면 거짓말이 되니 '안 봤다'로 적어야 한다.
      '등록'공보라 출원 직후엔 시차 가능(단 applicationDate로 실제 출원 시점 파악).
      화장품 NICE 03류로 정밀도 보정.
      🔴 일본은 출원인 칸이 거의 비어 온다(실측 265건 중 248건). 그래서 출원인이
      없을 때만 상표명으로 추정하고(_mark_match), 그 건은 mark_match 컬럼에 표시한다.
"""

import os
import logging
import xml.etree.ElementTree as ET
from datetime import date

import requests
from sqlalchemy import text

from config.settings import DB_SCHEMA
from storage.models import get_session
from storage.repository import get_active_brand_names

logger = logging.getLogger(__name__)

_URL = "http://plus.kipris.or.kr/openapi/rest/ForeignTradeMarkAdvencedSearchService/advancedSearch"
_COUNTRIES = ["US", "JP"]                 # 이 API 지원 국가(collectionValues)

# 브랜드 → 상표명 검색어(영문 우선; 해외 등록은 영문/현지어). 오탐 줄이려 NICE 03류 필터 병행.
SEARCH_TERMS: dict[str, str] = {
    "Anua": "Anua", "Mediheal": "Mediheal", "Dalba": "dalba",
    "Beauty of Joseon": "Beauty of Joseon", "Skin1004": "SKIN1004",
    "Dr.Jart+": "Dr.Jart", "Torriden": "Torriden", "Cos de Baha": "Cos De Baha",
    "By Wishtrend": "Wishtrend", "Roundlab": "Round Lab", "Centellian24": "Centellian",
    "VT Cosmetics": "VT COSMETICS", "Numbuzin": "numbuzin", "b.plain": "b.plain",
    "Goodal": "Goodal", "Abib": "Abib", "Rejuran": "Rejuran", "Mixsoon": "mixsoon",
    "Aestura": "Aestura", "Zeroid": "Zeroid", "Celimax": "Celimax",
}

# 브랜드별 '실제 운영사' 출원인 별칭(정규화 후 부분일치). 스쿼터·동명 오탐과 구분용.
#  라이브 응답에서 확인한 실제 출원인명 기반. (없는 브랜드는 is_own 판정 불가 → False)
OWN_APPLICANTS: dict[str, list[str]] = {
    "Anua": ["FOUNDERS"], "Aestura": ["AMOREPACIFIC", "PACIFICPHARMA"],
    "Beauty of Joseon": ["GOODAIGLOBAL"], "By Wishtrend": ["WISHCOMPANY", "SOUNGHOPARK", "PARKSOUNGHO"],
    "Celimax": ["ABSORBLAB"], "Centellian24": ["DONGKOOK"], "Cos de Baha": ["PARKSUNGIL"],
    "Dalba": ["GLOWKOREA", "DALBA"], "Dr.Jart+": ["HAVE&BE", "HAVEBE", "HAVE&"],
    "Goodal": ["CLIO"], "Mediheal": ["L&PCOSMETIC", "LPCOSMETIC", "L&PCOSMETICS"],
    "Mixsoon": ["PARKET"], "Numbuzin": ["BENOW"], "Rejuran": ["PHARMARESEARCH"],
    "Roundlab": ["ROUNDLAB"], "Skin1004": ["CRAVER", "SKIN1004"], "Torriden": ["TORRIDEN"],
    "VT Cosmetics": ["VTCOSMETIC", "VTGMP"], "Abib": ["FOURCOMPANY", "ABIB"], "Zeroid": ["ZEROID"],
    # 나중에 추가된 브랜드는 여기 별칭이 없으면 자사 출원을 전부 남의 것으로 본다.
    # 화면 피드가 is_own만 태우므로 브랜드가 통째로 사라진다 — 실측으로 메디큐브
    # 12건·티르티르 7건·어뮤즈 1건이 그렇게 빠져 있었다.
    "Medicube": ["APR", "APRILSKIN"], "Tirtir": ["TIRTIR"], "Amuse": ["AMUSEKOREA"],
    "Biodance": ["BIODANCE"], "COSRX": ["COSRX"], "Looncell": ["LOONCELL"],
    "b.plain": ["BPLAIN"], "Dr.G": ["GOWOONSESANG"], "Manyo": ["MANYO"],
}


def _norm_applicant(s: str) -> str:
    import re
    return re.sub(r"[^A-Z0-9&]", "", (s or "").upper())


def _is_own(brand: str, applicant: str) -> bool:
    """출원인이 이 브랜드 운영사인가.

    경계 없는 부분일치는 못 쓴다. 정규화가 공백·기호를 지우므로 'ABIB'가
    'HABIBAMERICANBANK'(하비브은행) 안에 들어가고, 'DALBA'가 'DALBAGAYLLC'
    (DAL BAGAY LLC) 안에 생긴다. 실측으로 Abib 자기출원 29건 중 25건이
    하비브은행·러그회사·우주건축 회사였다.

    별칭은 공백이 지워진 형태('GOODAIGLOBAL')로 저장돼 있어 원문 단어 경계와
    직접 비교할 수 없다. 그래서 **출원인 앞 토큰들을 순서대로 이어붙인 것**과
    별칭이 같은지 본다 — 회사명은 브랜드 운영사 이름으로 시작하기 때문이다.
      'GOODAI GLOBAL Inc.' → GOODAI / GOODAIGLOBAL / GOODAIGLOBALINC  → 일치 ✓
      'DAL BAGAY LLC'      → DAL / DALBAGAY / DALBAGAYLLC             → 불일치 ✓
      'Abiboo Corp'        → ABIBOO / ABIBOOCORP                      → 불일치 ✓
    """
    import re as _re
    aliases = OWN_APPLICANTS.get(brand)
    if not aliases:
        return False
    toks = [_norm_applicant(t) for t in _re.split(r"[\s,./()\-]+", (applicant or "").upper())]
    toks = [t for t in toks if t]
    # 앞에서부터만 이어붙이면 'THE FOUNDERS Co.'의 'FOUNDERS'를 놓친다.
    # 연속된 토큰 묶음을 전부 만들어 비교한다(토큰 경계는 지키므로 HABIB 안의 ABIB는 안 걸린다).
    runs = set()
    for i in range(len(toks)):
        acc = ""
        for j in range(i, len(toks)):
            acc += toks[j]
            runs.add(acc)
    for al in aliases:
        n = _norm_applicant(al)
        if n and len(n) >= 3 and n in runs:
            return True
    return False


_MARK_MIN = 4        # 이 길이 미만의 브랜드 이름은 이름매칭을 안 쓴다(아래 설명)

# 이름이 더 긴 단어의 앞부분과 겹치는 브랜드 — '정확히 같을 때'만 인정하고
# 뒤에 뭐가 더 붙은 건 안 본다. 전부 실제 일본 데이터에서 걸린 것이다.
#   Amuse → 'AMUSEMENT PARK'(유원지) · 'AMUSEMENT COLOR'
#   Manyo → '万葉の雫 MANYOUNOSIZUKU' · '万葉千華 MANYOSENKA'
#   Ilso  → 'ILSOLE'(이탈리아어 '태양')
#   GlowM → 'GLOW MANSION' · 'GLOW MELT' · 'GLOW MORE' · 'GLOW MOIST' (9건 전부 오탐)
MARK_PREFIX_UNSAFE = {"Amuse", "Manyo", "Ilso", "GlowM"}


def _mark_match(brand: str, mark: str) -> bool:
    """상표명이 이 브랜드 이름으로 **시작하는가**. 출원인이 없을 때의 대체 판정.

    일본 건은 KIPRIS가 출원인을 안 준다 — 실측으로 265건 중 248건이 빈칸이다
    (미국은 544건 중 3건). _is_own()은 출원인이 없으면 무조건 False라 일본이
    통째로 떨어져 화면에는 '일본 0건'으로 보였다. 0건이 아니라 판정 불가였고,
    그 사이에 메디큐브가 2026-11-13에 낸 일본 상표가 조용히 사라져 있었다.

    그래서 출원인이 비어 있을 때만 이름으로 대신 본다. 규칙은 둘이다.

    ① **시작**만 인정한다. 가운데 일치는 안 본다.
         'MEDICUBEBLACKRICEENZYME'.startswith('MEDICUBE') → ✓
         'SOAPMUSEUM'.startswith('EUM')                   → ✗  (Eum 오탐 차단)
       일본 응답은 공백을 지운 채로 온다('MEDICUBEBLACKRICEENZYME'). 그래서
       _is_own()이 쓰는 토큰 경계 방식을 여기 쓸 수 없다 — 통째로 한 토큰이라
       진짜 건까지 전부 떨어진다. 시작 비교가 이 데이터에 맞는 유일한 방식이다.

    ② **%d자 미만 이름은 아예 안 쓴다.** 시작 비교는 짧은 이름에서 쉽게 깨진다 —
       'AHC'는 'AHCHOO'(재채기)에, 'EUM'은 'EUMENIDES'에 걸린다. 짧은 이름은
       판정 불가로 남기는 게 틀리게 참이라고 하는 것보다 낫다.

    ③ 이름이 더 긴 단어의 앞부분과 겹치는 브랜드(MARK_PREFIX_UNSAFE)는 **정확히
       같을 때만** 인정한다. 어뮤즈가 'AMUSEMENT PARK'를, GlowM이 'GLOW MANSION'을
       물고 들어왔다 — 그 브랜드들은 뒤에 뭐가 붙으면 믿지 않는다.

    이건 '확인'이 아니라 '추정'이다. 호출부가 mark_match 컬럼에 따로 적어서,
    나중에 확인된 건과 추정된 건을 갈라 셀 수 있게 한다.
    """
    term = _norm_applicant(SEARCH_TERMS.get(brand, brand))
    if len(term) < _MARK_MIN:
        return False
    mk = _norm_applicant(mark)
    if brand in MARK_PREFIX_UNSAFE:
        return mk == term
    return mk.startswith(term)


_mark_match.__doc__ = (_mark_match.__doc__ or "") % _MARK_MIN


def _own_or_mark(brand: str, applicant: str, mark: str) -> bool:
    """자사 출원으로 볼 것인가. 출원인이 있으면 출원인이 **먼저**다.

    출원인이 적혀 있는데 남의 회사면 그건 남의 것이다 — 이름이 비슷해도 아니다
    ('HABIB AMERICAN BANK'가 Abib로 잡혔던 건이 그래서 걸러진다). 이름매칭은
    출원인 칸이 아예 비었을 때만 쓴다.
    """
    if (applicant or "").strip():
        return _is_own(brand, applicant)
    return _mark_match(brand, mark)


_FIELDS = {"applicant", "applicationNumber", "applicationDate", "registrationDate",
           "registrationNumber", "rightHolder", "niceCode",
           "tradeMarkClassificationCode", "tradeMarkName", "tradeMarkType",
           "viennaCode", "colString"}


def _key() -> str:
    return os.getenv("KIPRIS_KEY", "").strip()


def _parse_date(s: str) -> "date | None":
    s = (s or "").strip()
    if len(s) != 8 or not s.isdigit():
        return None
    try:
        return date(int(s[:4]), int(s[4:6]), int(s[6:8]))
    except ValueError:
        return None


def _nice_has_cosmetic(nice: str, cls: str) -> bool:
    """NICE 상품분류에 3류(화장품) 포함 여부. '003'(3자리) / '3' / '003005' 형식 대응."""
    import re
    classes = set()
    for tok in re.findall(r"\d+", (nice or "") + " " + (cls or "")):
        if len(tok) >= 3 and len(tok) % 3 == 0:      # '003', '003005' → 3자리씩
            classes.update(int(tok[i:i + 3]) for i in range(0, len(tok), 3))
        else:
            classes.add(int(tok))
    return 3 in classes


_DOCS_PER_PAGE = 500
_MAX_PAGES = 4               # 브랜드당 최대 2000건(상한 — 무한루프·과호출 방지)


def _search_page(term: str, country: str, page: int) -> "list[dict] | None":
    """한 페이지 조회·파싱. 에러면 None(상위서 중단)."""
    params = {
        "tradeMarkName": term, "collectionValues": country,
        "accessKey": _key(), "docsCount": _DOCS_PER_PAGE, "currentPage": page,
        "sortField": "applicationDate", "sortState": "true",
    }
    r = requests.get(_URL, params=params, timeout=30)
    r.raise_for_status()
    root = ET.fromstring(r.content)
    yn = root.findtext(".//successYN")
    if yn and yn.upper() == "N":
        logger.warning("KIPRIS 오류(%s/%s p%d): %s", term, country, page,
                       root.findtext(".//resultMsg") or root.findtext(".//resultCode"))
        return None
    parent = {c: p for p in root.iter() for c in p}
    recs: dict = {}
    for f in _FIELDS:
        for el in root.iter(f):
            p = parent.get(el)
            if p is None:
                continue
            recs.setdefault(id(p), {})[f] = (el.text or "").strip()
    return [rec for rec in recs.values()
            if rec.get("applicationNumber") or rec.get("tradeMarkName")]


def _search(term: str, country: str) -> list[dict]:
    """전 페이지 조회 — 한 페이지가 상한(500) 미만이면 마지막으로 보고 중단.
    예전엔 1페이지만 가져와 대형 브랜드는 500건 초과분이 조용히 유실됐다."""
    out: list[dict] = []
    for page in range(1, _MAX_PAGES + 1):
        recs = _search_page(term, country, page)
        if not recs:
            break
        out.extend(recs)
        if len(recs) < _DOCS_PER_PAGE:
            break
    return out


def _ensure_table(session) -> None:
    session.execute(text(f"""
        CREATE TABLE IF NOT EXISTS {DB_SCHEMA}.trademark_filings (
            id BIGSERIAL PRIMARY KEY,
            brand VARCHAR(100) NOT NULL,
            country VARCHAR(4) NOT NULL,          -- US | JP
            mark_name VARCHAR(200),
            applicant VARCHAR(200),
            right_holder VARCHAR(200),
            app_number VARCHAR(40) NOT NULL,
            app_date DATE,
            reg_date DATE,
            nice_code VARCHAR(80),
            cls_code VARCHAR(80),
            is_cosmetic BOOLEAN DEFAULT FALSE,
            is_own BOOLEAN DEFAULT FALSE,        -- 출원인이 실제 운영사(스쿼터·오탐 구분)
            mark_match BOOLEAN DEFAULT FALSE,    -- 출원인이 없어 상표명으로 추정한 건
            fetched_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
            UNIQUE(brand, country, app_number)
        )
    """))
    # 기존 테이블에 is_own 컬럼 보강(첫 실행 후 추가된 컬럼)
    session.execute(text(
        f"ALTER TABLE {DB_SCHEMA}.trademark_filings "
        f"ADD COLUMN IF NOT EXISTS is_own BOOLEAN DEFAULT FALSE"
    ))
    session.execute(text(
        f"ALTER TABLE {DB_SCHEMA}.trademark_filings "
        f"ADD COLUMN IF NOT EXISTS mark_match BOOLEAN DEFAULT FALSE"
    ))
    session.execute(text(
        f"CREATE INDEX IF NOT EXISTS ix_trademark_brand_date "
        f"ON {DB_SCHEMA}.trademark_filings (brand, app_date DESC)"
    ))
    session.commit()


def _save(session, brand: str, country: str, rec: dict) -> bool:
    """저장. 반환: 신규 insert면 True(기존 갱신이면 False) — 조기경보용."""
    # app_number 결측 시 '-'로 통일하면 UNIQUE(brand,country,app_number)에 걸려
    # 이름만 다른 상표들이 한 행으로 붕괴(데이터 손실) → 상표명 기반 대체키 사용.
    an = (rec.get("applicationNumber", "") or "").strip()[:40]
    if not an:
        mk = (rec.get("tradeMarkName", "") or "").strip()
        an = ("NM:" + mk[:36]) if mk else "-"
    row = session.execute(text(f"""
        INSERT INTO {DB_SCHEMA}.trademark_filings
            (brand, country, mark_name, applicant, right_holder, app_number,
             app_date, reg_date, nice_code, cls_code, is_cosmetic, is_own, mark_match)
        VALUES (:b, :c, :mk, :ap, :rh, :an, :ad, :rd, :nc, :cl, :cos, :own, :mm)
        ON CONFLICT (brand, country, app_number) DO UPDATE SET
            reg_date = EXCLUDED.reg_date, is_cosmetic = EXCLUDED.is_cosmetic,
            is_own = EXCLUDED.is_own, mark_match = EXCLUDED.mark_match, fetched_at = NOW()
        RETURNING (xmax = 0) AS inserted
    """), {
        "b": brand, "c": country,
        "mk": rec.get("tradeMarkName", "")[:200],
        "ap": rec.get("applicant", "")[:200],
        "rh": rec.get("rightHolder", "")[:200],
        "an": an,
        "ad": _parse_date(rec.get("applicationDate", "")),
        "rd": _parse_date(rec.get("registrationDate", "")),
        "nc": rec.get("niceCode", "")[:80],
        "cl": rec.get("tradeMarkClassificationCode", "")[:80],
        "cos": _nice_has_cosmetic(rec.get("niceCode", ""),
                                  rec.get("tradeMarkClassificationCode", "")),
        "own": _own_or_mark(brand, rec.get("applicant", ""),
                            rec.get("tradeMarkName", "")),
        # 출원인이 비어 이름으로 추정한 건인지 따로 남긴다 — '확인'과 '추정'을
        # 나중에 갈라 셀 수 있어야 한다.
        "mm": (not (rec.get("applicant", "") or "").strip()
               and _mark_match(brand, rec.get("tradeMarkName", ""))),
    }).fetchone()
    return bool(row[0]) if row else False


def run() -> dict:
    """경쟁 브랜드 US·JP 상표 수집. 반환 {searched, saved, cosmetic, by_brand}."""
    if not _key():
        logger.warning("KIPRIS_KEY 미설정 — 해외상표 수집 스킵")
        return {"searched": 0, "saved": 0, "cosmetic": 0, "by_brand": {}}

    from datetime import date, timedelta
    recent_cut = date.today() - timedelta(days=120)   # 조기경보: 최근 출원분만(백필 폭주 방지)
    saved, cosmetic, own = 0, 0, 0
    by_brand: dict = {}
    new_filings: list = []
    skipped_noncos = 0
    session = get_session()
    try:
        _ensure_table(session)
        brands = get_active_brand_names(session, include_self=True)
        for brand in brands:
            term = SEARCH_TERMS.get(brand, brand)
            n_b, n_own = 0, 0
            for cc in _COUNTRIES:
                try:
                    recs = _search(term, cc)
                except Exception as e:
                    logger.warning("해외상표 검색 실패 %s/%s: %s", brand, cc, e)
                    continue
                for rec in recs:
                    is_cos = _nice_has_cosmetic(rec.get("niceCode", ""),
                                                rec.get("tradeMarkClassificationCode", ""))
                    # 화장품류(니스 3류)가 아니면 저장하지 않는다.
                    # 영어 일반명사 브랜드는 검색어가 아무 상표나 긁어온다 — 실측으로
                    # Amuse 627건 중 화장품류는 36건(6%)뿐이었고 나머지는 'AMUSE-BOUCHE
                    # APPAREL'(의류 25류), 'SOS AMUSEMENT PARK'(완구 28류) 같은 것이었다.
                    # DB의 80%가 무관 상표라 '진출 선행신호'라는 목적 자체가 흐려진다.
                    if not is_cos:
                        skipped_noncos += 1
                        continue
                    inserted = _save(session, brand, cc, rec)
                    saved += 1
                    n_b += 1
                    is_own_ = _own_or_mark(brand, rec.get("applicant", ""),
                                           rec.get("tradeMarkName", ""))
                    if is_cos:
                        cosmetic += 1
                    if is_own_:
                        own += 1
                        n_own += 1
                    # 신규 insert + 자기출원 + 화장품 + 최근 출원 → 진출 선행 조기경보 대상
                    # 일본은 출원일이 자주 비어 있다(실측 265건 중 58건). 출원일이
                    # 없다고 알림에서 빼면 그 건은 영영 안 보인다 — 등록일로 대신 본다.
                    ad = (_parse_date(rec.get("applicationDate", ""))
                          or _parse_date(rec.get("registrationDate", "")))
                    if inserted and is_own_ and is_cos and ad and ad >= recent_cut:
                        new_filings.append({"brand": brand, "country": cc,
                                            "mark": (rec.get("tradeMarkName", "") or "")[:90],
                                            "date": ad.isoformat()})
            session.commit()
            if n_b:
                by_brand[brand] = n_b
                logger.info("  %-18s US+JP 상표 %d건(자기출원 %d)", brand, n_b, n_own)
    finally:
        session.close()
    logger.info("해외상표 수집: 저장 %d건(화장품류 %d · 자기출원 %d · 신규 %d) · 브랜드 %d"
                " · 비화장품 %d건 건너뜀",
                saved, cosmetic, own, len(new_filings), len(by_brand), skipped_noncos)
    return {"searched": len(brands), "saved": saved, "cosmetic": cosmetic,
            "own": own, "by_brand": by_brand, "new_filings": new_filings}


if __name__ == "__main__":
    from dotenv import load_dotenv
    load_dotenv(os.path.join(os.path.dirname(__file__), "..", ".env"))
    logging.basicConfig(level=logging.INFO)
    print(run())
