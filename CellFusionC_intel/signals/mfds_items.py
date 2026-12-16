# -*- coding: utf-8 -*-
"""식약처 기능성화장품 보고품목 수집 (제품 확정 신호).

경쟁 브랜드가 식약처에 품목을 보고하면 = 제품명·SPF·PA가 **문서로 확정**된 것이다.
보도자료보다 앞선다. 실측으로 비플레인·메이크프렘은 신고만 돼 있고 기사는 아직 없었다.

자격증명: .env DATA_GO_KR_KEY (공공데이터포털 serviceKey).
엔드포인트: apis.data.go.kr/1471000/FtnltCosmRptPrdlstInfoService01/getRptPrdlstInq01

한계 — 이 API는 네 가지가 불편하다. 전부 실측으로 확인했다.
  ① **기간 필터가 없다.** 날짜로 좁혀 달라고 할 수가 없어서 페이지를 받아 걸러야 한다.
  ② **신고일 오름차순이다.** 그래서 **끝 페이지부터 거꾸로** 받아야 최신분이 먼저 온다.
  ③ **entp_name 필터가 안 먹는다.** 회사명을 넣어도 전량이 온다 — 받아서 우리가 거른다.
  ④ 🔴 **품목 고유 ID가 없다.** 아래 24개가 응답 필드 전부다(2026-12-16 실측,
     마지막 페이지 330건의 키 합집합 — 건마다 다르지 않고 고정이다):
       ITEM_NAME REPORT_FLAG_CODE REPORT_FLAG_NAME MANUF_NAME MANUF_COUNTRY_CODE
       MANUF_COUNTRY_NAME MANUF_PLACE COSMETIC_STD_CODE COSMETIC_STD_NAME
       ENTP_NAME ENTP_SEQ REPORT_DATE CANCEL_REQ_DATE CANCEL_APPROVAL_DATE
       CANCEL_APPROVAL_YN ETHANOL_OVER_YN EE_CODE EE_NAME SPF PA
       USAGE_DOSAGE EE_DOC_DATA NB_DOC_DATA BIZRNO
     COSMETIC_REPORT_SEQ·ITEM_SEQ·REPORT_SEQ·WATER_PROOFING_NAME은 **없다**.
     식별자는 _item_key()가 자연키로 만든다 — 그 함수 주석에 사고 경위가 있다.

회사 매칭만으로는 브랜드를 못 가린다. 아모레퍼시픽 1,716건이 에스트라와 메이크온
양쪽에 통째로 붙었다(실측). 대기업·ODM 한 곳이 여러 브랜드를 만들기 때문이다.
그래서 회사가 **여러 브랜드를 가진 경우에만** 제품명에 브랜드 한글명이 있는지 또 본다.
"""

import os
import re
import time
import hashlib
import logging
import datetime as dt

import requests
from sqlalchemy import text

from config.settings import DB_SCHEMA
from config.brands import BRAND_KO_NAMES
from storage.models import get_session

logger = logging.getLogger(__name__)

_URL = ("https://apis.data.go.kr/1471000/FtnltCosmRptPrdlstInfoService01"
        "/getRptPrdlstInq01")
_ROWS = 500                 # 한 페이지 건수(API 상한)
_PAGES_DAILY = 12           # 매일 훑는 끝쪽 페이지 수 — 하루치는 한 페이지도 안 된다
_PAGES_FIRST = 60           # 테이블이 비었을 때(첫 실행) 훑을 페이지 수 — 약 1년치
_SLEEP = 0.05


def _key() -> str:
    return os.getenv("DATA_GO_KR_KEY", "").strip()


# ── 이름 정규화 ───────────────────────────────────────────────────────────
_CORP = re.compile(r"\(주\)|주식회사|유한회사|\(유\)|㈜|\(有\)")


def norm_corp(s: str) -> str:
    """회사명에서 법인 표기와 공백을 턴다. '(주) 코스알엑스' == '주식회사코스알엑스'."""
    return re.sub(r"\s+", "", _CORP.sub("", s or ""))


def nospace(s: str) -> str:
    return re.sub(r"\s+", "", s or "")


# 색상·호수 꼬리를 떼어 '제품'으로 묶는다. 식약처는 색조 하나하나를 따로 신고해서
# 티르티르 쿠션 한 제품이 37건으로 잡힌다 — 그대로 세면 색상 많은 브랜드가 항상 1등이다.
#
# 🔴 1판은 _SHADE가 r"\d+[가-힣A-Za-z]*$"였다. 꼬리 길이에 제한이 없어서
#    **브랜드 이름에 숫자가 있으면 제품명을 통째로 먹었다**(실측):
#      센텔리안24마데카하이드라카밍히알루로닉겔마스크 → '센텔리안'  (35개 제품이 1개로)
#      스킨1004마다가스카르센텔라테카앰플            → '스킨'      (14개 → 1개)
#      코스알엑스5피디알엔레티날인텐시브리페어아이크림  → '코스알엑스'  (6개 → 1개)
#    색상 이름은 짧다('웜소프트베이지'). 꼬리 길이를 묶고, 깎은 결과가
#    브랜드 이름만 남을 만큼 짧아지면 그 깎기를 버린다. 두 겹으로 막는다.
_SHADE2 = re.compile(r"(에스|호|번|no|NO|N)\d+.*$")          # ...에스09말간복숭아
_SHADE = re.compile(r"\d{1,3}[가-힣A-Za-z]{0,7}$")           # ...24웜소프트베이지
_SIZE = re.compile(r"\d+(?:\.\d+)?(?:ml|g|mg|kg|l|밀리|그램|펌프|매|포|정)?$", re.I)
_TAIL = re.compile(r"[.\-_·,]+$")
_PK_MIN = 6                  # 이보다 짧아지는 깎기는 안 한 걸로 친다


def product_key(name: str) -> str:
    s = nospace(name)
    for rx in (_SHADE2, _SHADE, _TAIL, _SIZE, _TAIL):
        t = rx.sub("", s)
        if len(t) >= _PK_MIN:
            s = t
    return (s or nospace(name))[:200]


def _item_key(x: dict) -> str:
    """품목 한 건의 안정적인 식별자.

    🔴 이 API에는 품목 고유 ID가 없다(모듈 설명 ④). 처음 판은 COSMETIC_REPORT_SEQ를
    읽었는데 **그런 필드가 없어서** 전 행이 빈 문자열이 됐고, UNIQUE(brand, …)에
    걸려 1,074건이 브랜드당 1건(34행)으로 덮어써졌다. 로그는 '신규 34'라고 적어
    정상처럼 보였다 — 조용히 틀린 쪽이라 더 나빴다.

    그래서 자연키를 쓴다: 제품명 + 신고일 + 업체일련번호.
    실측(2026-12-16, 마지막 페이지 330건)에서 이 조합은 330/330 유일했다.
    제품명만으로도 그 페이지에선 유일했지만, 같은 이름을 다른 업체가 따로 신고하는
    경우가 전체 19만 건에는 있을 수 있어 업체·날짜를 같이 묶는다.

    해시를 쓰는 이유는 제품명이 400자까지 오기 때문이다. 값 자체는 의미가 없고
    원본은 item_name·report_date·entp_name 컬럼에 그대로 남는다.
    """
    raw = "|".join([
        nospace(x.get("ITEM_NAME") or ""),
        (x.get("REPORT_DATE") or "").strip(),
        str(x.get("ENTP_SEQ") or "").strip(),
    ])
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:32]


# ── 회사 → 브랜드 지도 ────────────────────────────────────────────────────
def company_map(session) -> "dict[str, set]":
    """국내 상표 출원인에서 '회사명 → 브랜드' 지도를 만든다.

    따로 회사명 표를 두지 않는 이유 — 손으로 적은 표는 브랜드가 추가될 때마다
    빠진다(늦게 추가한 브랜드가 config 곳곳에서 누락된 전례가 있다).
    국내 상표는 이미 브랜드별로 출원인 한글 법인명을 들고 있어서 저절로 따라온다.
    """
    out: dict = {}
    rows = session.execute(text(f"""
        SELECT DISTINCT applicant, brand FROM {DB_SCHEMA}.trademark_filings
        WHERE country = 'KR' AND COALESCE(applicant, '') <> ''
    """)).fetchall()
    for ap, brand in rows:
        k = norm_corp(ap)
        if k:
            out.setdefault(k, set()).add(brand)
    return out


def _attribute(entp: str, item: str, cmap: dict) -> "list[tuple]":
    """이 신고 건이 어느 브랜드 것인가. 반환 [(brand, 매칭된 이름)].

    **회사가 맞고 제품명에 브랜드 이름이 있을 때만** 인정한다. 두 조건 다 필요하다.

    회사만으로 정하면 틀린다. 한 회사가 여러 브랜드를 만들기 때문이다 — 우리
    목록에 그 회사 브랜드가 하나뿐이어도 그 회사의 **다른** 브랜드 제품이 딸려 온다.
    처음엔 '회사에 브랜드가 하나뿐이면 회사만 봐도 된다'고 했다가 실측에서 깨졌다:
      (주)네오팜        → '리얼베리어 테카세라...'  이 회사의 제로이드가 아니다
      올리브인터내셔널   → '케어먼트 애사비...'      마미케어가 아니다
    그래서 제품명 확인을 예외 없이 건다. 반대 방향 실수(놓치는 것)가
    틀리게 붙이는 것보다 낫다 — 틀린 귀속은 화면의 다른 숫자까지 같이 죽인다.

    놓치는 쪽의 비용은 안다. 식약처 제품명은 전부 한글 음차라서
    'AHC'는 '에이에이치씨...'로 적힌다. 영문 이름만 가진 브랜드는 BRAND_KO_NAMES에
    한글 음차 별칭이 있어야 잡힌다 — 없으면 그 브랜드는 0건으로 남는다.
    """
    brands = cmap.get(norm_corp(entp))
    if not brands:
        return []
    hit, it = [], nospace(item)
    for b in sorted(brands):
        for k in [b] + (BRAND_KO_NAMES.get(b) or []):
            if k and nospace(k) in it:
                hit.append((b, k[:20]))
                break
    return hit


# ── 테이블 ────────────────────────────────────────────────────────────────
def _ensure_table(session) -> None:
    session.execute(text(f"""
        CREATE TABLE IF NOT EXISTS {DB_SCHEMA}.mfds_items (
            id BIGSERIAL PRIMARY KEY,
            brand VARCHAR(100) NOT NULL,
            item_key VARCHAR(40) NOT NULL,   -- _item_key() 자연키 해시. API에 ID가 없다
            item_name VARCHAR(400),
            product_key VARCHAR(200),        -- 색상·호수 꼬리를 뗀 '제품' 단위 키
            entp_name VARCHAR(200),
            manuf_name VARCHAR(200),
            report_date DATE,
            report_flag VARCHAR(60),
            spf VARCHAR(20),
            pa VARCHAR(20),
            matched_on VARCHAR(20),          -- 제품명에서 실제로 걸린 브랜드 표기
            fetched_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
            UNIQUE(brand, item_key)
        )
    """))
    # ── 1판에서 넘어오는 자리 고치기 ──────────────────────────────────────
    # 1판은 없는 필드(COSMETIC_REPORT_SEQ)를 읽어 report_seq가 전 행 빈 문자열이
    # 됐고, water_proof도 없는 필드(WATER_PROOFING_NAME)라 항상 NULL이었다.
    # 컬럼 이름을 바꾸고, 키가 빈 행은 버린다 — 그 행들은 1,074건이 뭉개진 잔해다.
    session.execute(text(f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM information_schema.columns
                       WHERE table_schema = '{DB_SCHEMA}'
                         AND table_name = 'mfds_items'
                         AND column_name = 'report_seq') THEN
                EXECUTE 'ALTER TABLE {DB_SCHEMA}.mfds_items
                         RENAME COLUMN report_seq TO item_key';
            END IF;
        END $$;
    """))
    session.execute(text(
        f"ALTER TABLE {DB_SCHEMA}.mfds_items DROP COLUMN IF EXISTS water_proof"))
    gone = session.execute(text(
        f"DELETE FROM {DB_SCHEMA}.mfds_items WHERE COALESCE(item_key, '') = ''"
    )).rowcount
    if gone:
        logger.warning("식약처: 키가 빈 잔해 %d행 삭제 — 1판 버그(품목 ID 없는 필드를 읽음)", gone)

    session.execute(text(
        f"CREATE INDEX IF NOT EXISTS ix_mfds_brand_date "
        f"ON {DB_SCHEMA}.mfds_items (brand, report_date DESC)"))
    session.execute(text(
        f"CREATE INDEX IF NOT EXISTS ix_mfds_date "
        f"ON {DB_SCHEMA}.mfds_items (report_date DESC)"))
    session.commit()


def _parse_date(s: str) -> "dt.date | None":
    s = (s or "").strip()
    if len(s) != 8 or not s.isdigit():
        return None
    try:
        return dt.date(int(s[:4]), int(s[4:6]), int(s[6:8]))
    except ValueError:
        return None


def _save(session, brand: str, matched_on: str, x: dict) -> bool:
    row = session.execute(text(f"""
        INSERT INTO {DB_SCHEMA}.mfds_items
            (brand, item_key, item_name, product_key, entp_name, manuf_name,
             report_date, report_flag, spf, pa, matched_on)
        VALUES (:b, :sq, :it, :pk, :en, :mn, :rd, :fl, :spf, :pa, :md)
        ON CONFLICT (brand, item_key) DO UPDATE SET
            item_name = EXCLUDED.item_name, spf = EXCLUDED.spf, pa = EXCLUDED.pa,
            report_date = EXCLUDED.report_date, matched_on = EXCLUDED.matched_on,
            fetched_at = NOW()
        RETURNING (xmax = 0) AS inserted
    """), {
        "b": brand, "sq": _item_key(x),
        "it": (x.get("ITEM_NAME") or "")[:400],
        "pk": product_key(x.get("ITEM_NAME") or ""),
        "en": (x.get("ENTP_NAME") or "")[:200],
        "mn": (x.get("MANUF_NAME") or "")[:200],
        "rd": _parse_date(x.get("REPORT_DATE") or ""),
        "fl": (x.get("REPORT_FLAG_NAME") or "")[:60],
        "spf": (x.get("SPF") or "")[:20],
        "pa": (x.get("PA") or "")[:20],
        "md": matched_on,
    }).fetchone()
    return bool(row[0]) if row else False


class MfdsError(RuntimeError):
    """식약처 API가 에러를 돌려줬다. 0건과 구분하려고 따로 둔다."""


def _get(page: int, rows: int) -> dict:
    """한 번 호출하고 **헤더를 본다**.

    🔴 이 API는 장애일 때도 HTTP 200으로 답한다. 본문만 보면 그냥 빈 결과다 —
    실측으로 `{"header":{"resultCode":"01","resultMsg":"System Error!!"},"body":{}}`를
    받았고, 헤더를 안 보던 첫 판에서는 '총 0건'으로 조용히 넘어갔다.
    0건과 장애를 구분하지 않으면 수집이 멈춘 걸 아무도 모른다.
    """
    r = requests.get(_URL, timeout=60, params={
        "serviceKey": _key(), "pageNo": page, "numOfRows": rows, "type": "json"})
    r.raise_for_status()
    try:
        j = r.json()
    except ValueError:
        raise MfdsError("JSON이 아닌 응답(%s…)" % r.text[:80])
    code = ((j.get("header") or {}).get("resultCode") or "").strip()
    if code and code != "00":
        raise MfdsError("%s %s" % (code, (j.get("header") or {}).get("resultMsg")))
    return j


def _page(page: int) -> "list[dict]":
    body = (_get(page, _ROWS).get("body") or {})
    return [x.get("item", x) for x in (body.get("items") or [])]


def _total() -> int:
    n = int((_get(1, _ROWS).get("body") or {}).get("totalCount") or 0)
    if n <= 0:
        # 전체가 0건일 리는 없다(실측 199,329건). 0이면 응답이 이상한 것이다.
        raise MfdsError("totalCount가 0 — 응답 이상")
    return n


def run(pages: "int | None" = None) -> dict:
    """경쟁 브랜드 식약처 보고품목 수집. 반환 {scanned, matched, new, by_brand}."""
    if not _key():
        logger.warning("DATA_GO_KR_KEY 미설정 — 식약처 보고품목 수집 스킵")
        return {"scanned": 0, "matched": 0, "new": 0, "by_brand": {}}

    session = get_session()
    try:
        _ensure_table(session)
        cmap = company_map(session)
        if not cmap:
            logger.warning("회사→브랜드 지도가 비었다 — 국내상표(trademark_kr) 먼저 돌려야 한다")
            return {"scanned": 0, "matched": 0, "new": 0, "by_brand": {}}

        have = session.execute(text(
            f"SELECT COUNT(*) FROM {DB_SCHEMA}.mfds_items")).scalar() or 0
        n_pages = pages or (_PAGES_DAILY if have else _PAGES_FIRST)

        total = _total()
        last = (total + _ROWS - 1) // _ROWS
        logger.info("식약처 보고품목 총 %s건 · 마지막 페이지 %d · 끝에서 %d페이지 수집",
                    format(total, ","), last, n_pages)

        scanned = matched = new = 0
        by_brand: dict = {}
        new_items: list = []
        oldest = None
        # 끝 페이지부터 거꾸로 — 신고일 오름차순이라 최신분이 뒤에 있다.
        for p in range(last, max(last - n_pages, 0), -1):
            try:
                items = _page(p)
            except Exception as e:
                logger.warning("  식약처 page %d 실패: %s", p, e.__class__.__name__)
                continue
            scanned += len(items)
            for x in items:
                d = _parse_date(x.get("REPORT_DATE") or "")
                if d and (oldest is None or d < oldest):
                    oldest = d
                for brand, hit in _attribute(x.get("ENTP_NAME") or "",
                                             x.get("ITEM_NAME") or "", cmap):
                    inserted = _save(session, brand, hit, x)
                    matched += 1
                    by_brand[brand] = by_brand.get(brand, 0) + 1
                    if inserted:
                        new += 1
                        new_items.append({
                            "brand": brand, "item": (x.get("ITEM_NAME") or "")[:90],
                            "date": d.isoformat() if d else None,
                            "spf": x.get("SPF") or "", "on": hit})
            session.commit()
            time.sleep(_SLEEP)

        logger.info("식약처 수집 완료: %d건 훑어 %d건 매칭(신규 %d) · 브랜드 %d · 가장 오래된 신고일 %s",
                    scanned, matched, new, len(by_brand), oldest)
        return {"scanned": scanned, "matched": matched, "new": new,
                "by_brand": by_brand, "new_items": new_items,
                "oldest": oldest.isoformat() if oldest else None}
    finally:
        session.close()


if __name__ == "__main__":
    from dotenv import load_dotenv
    load_dotenv(os.path.join(os.path.dirname(__file__), "..", ".env"))
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    import sys
    r = run(int(sys.argv[1]) if len(sys.argv) > 1 else None)
    print({k: v for k, v in r.items() if k != "new_items"})
