"""
DART(전자공시) 공시 수집 — 경쟁사 '사건' 신호 (인수·공급계약·악재).

[[dart_financials]]는 같은 API로 **재무제표만** 받는다. 그런데 DART 의 진짜
값어치는 숫자가 아니라 **공시 그 자체**다. 공시는 법정 의무라 **뉴스보다 먼저
나오거나 같이 나온다**. 실측(2026-12-03):

    뉴스 11/18  "에이피알, 더마 브랜드 '닥터멜락신' 인수 검토"   ← 추측성
    공시 11/26  주요사항보고서(타법인주식및출자증권양수결정)      ← 확정·금액 포함

뉴스만 보면 '검토'에서 멈춘다. 공시를 보면 결정된 날짜가 잡힌다.

자격증명: .env OPENDART_KEY — **재무 수집과 같은 키다**(추가 발급 불필요).

운영사 매핑은 dart_financials.BRAND_CORP 를 그대로 쓴다.
🔴 **여기에 매핑을 다시 만들지 마라.** 두 벌이 되면 한쪽만 고쳐져서 갈라진다.

한계(정직히):
- 비상장사는 공시 의무가 거의 없다. 매핑된 운영사 중 상장사만 실질적으로 잡힌다
  (실측: 매핑 9개 중 stock_code 있는 곳만 건수가 나온다).
- `report_nm` 문자열로 분류한다. 새 유형이 나오면 '기타'로 떨어진다 —
  틀리게 분류하느니 기타로 두고 로그에 남긴다.
"""

import logging
import os
import time
from datetime import date, timedelta

import requests
from sqlalchemy import text

from config.settings import DB_SCHEMA
from storage.models import get_session
from storage.repository import get_active_brand_names

# 🔴 매핑·키·법인인덱스는 재무 쪽 단일 출처를 재사용한다.
from signals.dart_financials import BRAND_CORP, _key, _load_corp_index, _resolve

logger = logging.getLogger(__name__)

_LIST_URL = "https://opendart.fss.or.kr/api/list.json"
_VIEW_URL = "https://dart.fss.or.kr/dsaf001/main.do?rcpNo={}"

# 받아올 공시 구분.
#  B = 주요사항보고  — 인수·합병·증자 같은 '회사가 직접 신고하는 중대 사건'
#  I = 거래소공시    — 실적·공급계약·불성실공시 등 거래소 경유
# A(정기공시)는 사업보고서라 재무 쪽에서 이미 본다. 중복이라 안 받는다.
PBLNTF_TYPES = {"B": "주요사항보고", "I": "거래소공시"}

# report_nm → 굵은 분류. **앞에서부터 먼저 맞는 것**을 쓴다(순서가 의미 있다).
# '불성실공시'를 '공시'로 먼저 잡으면 악재가 기타로 샌다 — 악재를 위에 둔다.
_CATEGORY_RULES = [
    ("악재",     ("불성실공시", "횡령", "배임", "소송", "감사의견거절",
                 "거래정지", "관리종목", "회생절차", "영업정지")),
    ("인수합병", ("타법인주식", "출자증권", "합병", "분할", "영업양수", "영업양도",
                 "주식교환", "포괄적")),
    ("공급계약", ("단일판매", "공급계약", "수주")),
    ("자금조달", ("유상증자", "무상증자", "전환사채", "신주인수권", "교환사채",
                 "자기주식")),
    ("실적",     ("영업(잠정)실적", "결산실적", "매출액또는손익구조")),
    ("주주환원", ("현금ㆍ현물배당", "현금·현물배당", "배당")),
]


def _categorize(report_nm: str) -> str:
    nm = (report_nm or "").replace(" ", "")
    for cat, keys in _CATEGORY_RULES:
        if any(k.replace(" ", "") in nm for k in keys):
            return cat
    return "기타"


# 슬랙으로 띄울 분류. **전부 보내면 묻힌다** — 실적·IR·배당은 쌓아만 두고,
# '경쟁 지형이 실제로 움직인 것'만 올린다.
NOTIFY_CATEGORIES = ("인수합병", "악재", "공급계약")


def _notify_slack(items: list[dict]) -> None:
    """이번 회차에 **새로 들어온** 주요 공시만 한 덩어리로 보낸다.

    건당 한 통씩 보내면 합병 하나에 3통이 간다(주요사항보고·거래소공시·정정).
    멘션은 안 붙인다 — 승인받을 일이 아니라 알려주는 것이다.
    """
    if not items:
        return
    try:
        from notifications.slack import _post
    except Exception as e:
        logger.warning("슬랙 모듈 로드 실패: %s", e)
        return
    # 🔴 한 사건이 두세 건으로 들어온다 — 같은 인수를 '주요사항보고'와 '거래소공시'가
    # 따로 올린다(실측 11/26 에이피알 인수가 2건). 같은 (브랜드·날짜·분류)면 한 줄로
    # 합친다. 설명이 긴 쪽을 남긴다 — '타법인주식및출자증권취득결정'보다
    # '주요사항보고서(타법인주식및출자증권양수결정)'가 무슨 일인지 더 분명하다.
    merged: dict[tuple, dict] = {}
    for it in items:
        k = (it["brand"], it["rcept_dt"], it["category"])
        cur = merged.get(k)
        if cur is None:
            merged[k] = dict(it, _dups=0)
        else:
            cur["_dups"] += 1
            if len(it["report_nm"]) > len(cur["report_nm"]):
                cur["report_nm"], cur["url"] = it["report_nm"], it["url"]
    rows = sorted(merged.values(), key=lambda r: r["rcept_dt"], reverse=True)

    icon = {"인수합병": "🤝", "악재": "🔴", "공급계약": "📦"}
    lines = [f"*📄 경쟁사 공시 {len(rows)}건* — 전자공시(DART)에 새로 올라왔습니다",
             "_뉴스보다 먼저 뜨거나 같이 뜹니다. 금액·일자는 공시 원문에 있습니다._", ""]
    for it in rows[:10]:
        lines.append(
            "• {ic} *{brand}* ({corp}) — {cat}".format(
                ic=icon.get(it["category"], "•"), brand=it["brand"],
                corp=it["corp_name"], cat=it["category"]))
        tail = f"  _(관련 공시 {it['_dups'] + 1}건)_" if it.get("_dups") else ""
        lines.append("    ↳ {dt}  <{url}|{nm}>{t}".format(
            dt=it["rcept_dt"], url=it["url"], nm=it["report_nm"][:60], t=tail))
    if len(rows) > 10:
        lines.append(f"_…외 {len(rows) - 10}건_")
    _post({"text": "\n".join(lines)}, secondary=False)


def _ensure_table(session) -> None:
    session.execute(text(f"""
        CREATE TABLE IF NOT EXISTS {DB_SCHEMA}.dart_filings (
            rcept_no VARCHAR(20) PRIMARY KEY,
            brand VARCHAR(100) NOT NULL,
            corp_name VARCHAR(120),
            corp_code VARCHAR(12),
            stock_code VARCHAR(12),
            is_brand_level BOOLEAN DEFAULT TRUE,
            pblntf_ty VARCHAR(4),
            report_nm TEXT NOT NULL,
            category VARCHAR(20),
            rcept_dt DATE NOT NULL,
            flr_nm VARCHAR(120),
            url TEXT,
            fetched_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
        )
    """))
    # rcept_no 가 PK 라 재수집해도 중복이 안 쌓인다(같은 공시는 번호가 같다).
    session.execute(text(
        f"CREATE INDEX IF NOT EXISTS ix_dart_filings_brand_dt "
        f"ON {DB_SCHEMA}.dart_filings (brand, rcept_dt DESC)"))
    session.execute(text(
        f"CREATE INDEX IF NOT EXISTS ix_dart_filings_cat_dt "
        f"ON {DB_SCHEMA}.dart_filings (category, rcept_dt DESC)"))
    session.commit()


def _fetch(corp_code: str, ty: str, bgn: str, end: str) -> list:
    """공시 목록 1종. 실패해도 예외를 올리지 않는다 — 한 회사 때문에 전체가 서면 안 된다."""
    try:
        r = requests.get(_LIST_URL, timeout=30, params={
            "crtfc_key": _key(), "corp_code": corp_code,
            "bgn_de": bgn, "end_de": end,
            "pblntf_ty": ty, "page_count": "100"})
        d = r.json()
    except Exception as e:
        logger.warning("  공시 조회 실패 %s/%s: %s", corp_code, ty, e.__class__.__name__)
        return []
    st = d.get("status")
    if st == "013":          # 조회된 데이터 없음 — 정상이다. 경고로 올리지 않는다.
        return []
    if st != "000":
        logger.warning("  공시 조회 오류 %s/%s: status=%s %s",
                       corp_code, ty, st, d.get("message"))
        return []
    return d.get("list") or []


def _save(session, row: dict) -> bool:
    """새 공시면 True. 이미 있으면 False — '이번에 새로 뜬 것'만 세려고 구분한다."""
    res = session.execute(text(f"""
        INSERT INTO {DB_SCHEMA}.dart_filings
            (rcept_no, brand, corp_name, corp_code, stock_code, is_brand_level,
             pblntf_ty, report_nm, category, rcept_dt, flr_nm, url)
        VALUES (:rn, :b, :cn, :cc, :sc, :bl, :ty, :nm, :cat,
                to_date(:dt,'YYYYMMDD'), :flr, :url)
        ON CONFLICT (rcept_no) DO NOTHING
    """), row)
    session.commit()
    return bool(res.rowcount)


def run(days: int = 90, notify: bool = True) -> dict:
    """경쟁사 운영사 최근 days일 공시 수집.

    반환 {resolved, fetched, new, notified, unmatched, by_category}.
    notify=False 는 **백필용**이다. 테이블이 비어 있을 때 그냥 돌리면 90일치가
    전부 '신규'라 슬랙에 수십 건이 한꺼번에 간다.
    days 기본 90 — DART 가 corp_code 없는 조회를 3개월로 묶는 것과 맞춘다.
    매일 돌릴 때는 중복이 PK 에서 걸러지므로 90일을 그대로 둬도 비용이 거의 없다
    (회사당 2회 호출 × 매핑 수. 실측 9개사 = 18회).
    """
    if not _key():
        logger.warning("OPENDART_KEY 미설정 — DART 공시 수집 스킵")
        return {"resolved": 0, "fetched": 0, "new": 0, "notified": 0,
                "unmatched": [], "by_category": {}}

    end = date.today()
    bgn = end - timedelta(days=days)
    bgn_s, end_s = bgn.strftime("%Y%m%d"), end.strftime("%Y%m%d")

    idx = _load_corp_index()
    logger.info("corpCode 로드: 법인 %d개 · 구간 %s~%s", len(idx), bgn_s, end_s)

    resolved, fetched, new = 0, 0, 0
    unmatched: list[str] = []
    by_cat: dict[str, int] = {}
    notable: list[dict] = []       # 슬랙으로 올릴 것 — 이번에 새로 들어온 주요 공시만
    session = get_session()
    try:
        _ensure_table(session)
        for brand in get_active_brand_names(session):
            spec = BRAND_CORP.get(brand)
            if not spec:
                unmatched.append(brand)
                continue
            hit = _resolve(spec["names"], idx)
            if not hit:
                unmatched.append(brand)
                continue
            corp_name, corp_code, stock_code = hit
            resolved += 1
            for ty in PBLNTF_TYPES:
                for it in _fetch(corp_code, ty, bgn_s, end_s):
                    nm = (it.get("report_nm") or "").strip()
                    rn = (it.get("rcept_no") or "").strip()
                    if not rn or not nm:
                        continue
                    fetched += 1
                    cat = _categorize(nm)
                    is_new = _save(session, {
                        "rn": rn, "b": brand, "cn": corp_name, "cc": corp_code,
                        "sc": stock_code, "bl": spec["brand_level"], "ty": ty,
                        "nm": nm, "cat": cat,
                        "dt": (it.get("rcept_dt") or "").strip(),
                        "flr": (it.get("flr_nm") or "").strip()[:120],
                        "url": _VIEW_URL.format(rn)})
                    if is_new:
                        new += 1
                        by_cat[cat] = by_cat.get(cat, 0) + 1
                        logger.info("  + %-10s %-8s %s | %s",
                                    brand, cat, it.get("rcept_dt"), nm[:50])
                        if cat in NOTIFY_CATEGORIES:
                            notable.append({
                                "brand": brand, "corp_name": corp_name,
                                "category": cat, "report_nm": nm,
                                "rcept_dt": (it.get("rcept_dt") or "").strip(),
                                "url": _VIEW_URL.format(rn)})
                time.sleep(0.15)        # API 예의(초당 제한 회피)
    finally:
        session.close()

    # 슬랙은 DB 저장이 끝난 뒤에 보낸다 — 알림만 가고 데이터가 없으면 확인이 안 된다.
    if notify:
        _notify_slack(notable)

    logger.info("DART 공시 수집 완료 — 매핑 %d개사 · 조회 %d건 · 신규 %d건(알림 %d) %s",
                resolved, fetched, new, len(notable) if notify else 0, by_cat or "")
    return {"resolved": resolved, "fetched": fetched, "new": new,
            "notified": len(notable) if notify else 0,
            "unmatched": unmatched, "by_category": by_cat}


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    import json as _json
    print(_json.dumps(run(), ensure_ascii=False, indent=2))
