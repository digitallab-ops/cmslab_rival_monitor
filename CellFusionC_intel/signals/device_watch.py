"""디바이스 진출 감시 — 추적 중인 스킨케어 브랜드가 뷰티 디바이스를 내는지 지켜본다.

자사 디바이스 사업이 시작되면서 경쟁 구도가 바뀌었다. 지금 디바이스 경쟁사로
등록된 곳들(톰더글로우·쿼드쎄라·메이크온 등)은 처음부터 디바이스 회사지만,
진짜 위협은 **이미 스킨케어로 싸우고 있는 브랜드가 디바이스로 넘어오는 것**이다.
실제로 달바가 '시그니처 울쎄라 더블샷'으로 3분기 누적 30억을 냈는데, 우리는
달바를 스킨케어로만 보고 있었다.

사람이 매번 뉴스를 훑을 수는 없으니 수집된 기사에서 자동으로 잡아 슬랙에 올린다.
브랜드 발견(brand_discovery)과 같은 자리 — 제안만 하고 판단은 사람이 한다.

오탐을 줄이는 네 가지 장치:
  1) 업계 동향 기사 제외 — "K뷰티 다음은 K미용기기" 같은 기사에 브랜드가
     예시로 한 줄 끼는 경우가 대부분이다. brand_focus=primary만 본다.
  2) 출시 동사 요구 — '디바이스'라는 단어만으로는 부족하고, 내놨다는 말이
     같이 있어야 한다. 전시회 참관·시장 전망 기사가 이걸로 걸러진다.
  3) 🔴 **같은 문장 안에서** 요구 — 2)만으로는 두 단어가 서로 다른 브랜드
     얘기여도 통과한다. 2026-12-17 Aestura 오탐이 정확히 그랬다:
       제목 "…미용기기 '리페라'와 속눈썹 브랜드…"  → 디바이스어(리페라 얘기)
       요약 "에스트라가 …기획세트를 출시하였다"      → 출시어(에스트라 얘기)
     제목과 요약은 애초에 다른 문장인데 한 덩어리로 합쳐 검사하고 있었다.
  4) 🔴 자사 기기 제외 — 위 기사의 '리페라'는 **우리(셀퓨전씨) 디바이스
     브랜드**다. 우리 출시 기사를 경쟁사 진출 신호로 읽고 있었다.
     디바이스어·출시어가 걸린 그 문장이 자사 얘기면 넘긴다.

3)·4)를 넣어도 과거 정탐은 하나도 안 잃는다(실측 2026-12-17:
달바 4→4건 · 미샤 9→9건 · Missha 1→1건, Aestura 1→0건).
"""

import logging
import os
import re
from datetime import datetime

from sqlalchemy import text

from storage.models import get_session
from config.settings import DB_SCHEMA

logger = logging.getLogger(__name__)

# 디바이스 자체를 가리키는 말. 기전(LDM·HIFU·고주파)까지 넣는 이유는
# 제품명만 적고 '디바이스'라는 낱말은 안 쓰는 기사가 많아서다.
_DEVICE_TERMS = (
    r"디바이스|뷰티\s?디바이스|미용\s?기기|미용기기|뷰티\s?기기|홈케어\s?기기|"
    r"LED\s?마스크|고주파|초음파|갈바닉|EMS|리프팅\s?기기|뷰티테크|"
    r"HIFU|하이푸|LDM|울쎄라|슈링크|부스터기|관리기|beauty\s?device"
)

# '냈다'는 뜻의 말. 이게 없으면 전망·동향 기사다.
_LAUNCH_TERMS = (
    r"출시|론칭|런칭|공개|선보|내놓|출시한다|신제품|진출|사업\s?확대|"
    r"판매\s?개시|예약\s?판매|와디즈|펀딩|launch|unveil|release"
)

_RE_DEVICE = re.compile(_DEVICE_TERMS, re.I)
_RE_LAUNCH = re.compile(_LAUNCH_TERMS, re.I)

# 디바이스가 아닌 '시술'을 말하는 기사. 울쎄라·슈링크는 병원 시술명이기도 해서
# 이 말이 같이 있으면 가정용 기기 기사가 아니다.
_RE_CLINIC = re.compile(r"피부과\s?시술|병원\s?시술|시술\s?받|의원|클리닉\s?방문", re.I)

# 문장 경계. 한국어 기사 제목엔 마침표가 거의 없어서, 제목과 요약은
# 경계로 쪼개기 전에 **원래 서로 다른 문장**으로 따로 넘긴다.
_RE_SENT = re.compile(r"[.!?。]\s+|…")

# 자사(셀퓨전씨·리페라) 표기. config.brands가 '페리페라' 같은 겹침까지 처리한
# 패턴을 이미 들고 있으니 여기서 다시 적지 않는다(표를 복사하면 한쪽만 늙는다).
def _self_patterns():
    from config.brands import SELF_BRANDS, brand_mention_pattern
    pats = []
    for b in SELF_BRANDS:
        pats.extend(p for p in brand_mention_pattern(b) if p)
    return pats


def _sentences(title: str, details: str) -> list[str]:
    """제목과 요약을 각각 문장으로 쪼갠다. 둘을 이어 붙이지 않는다."""
    out = []
    for chunk in (title or "", details or ""):
        for line in chunk.splitlines():          # 줄바꿈이 1차 경계
            out.extend(x for x in _RE_SENT.split(line) if x and x.strip())
    return out


def _device_sentence(title: str, details: str, selfs: list) -> str:
    """디바이스어와 출시어가 **한 문장 안에** 있고 그 문장이 자사 얘기가
    아니면 그 문장을 돌려준다. 없으면 빈 문자열."""
    for sent in _sentences(title, details):
        if not (_RE_DEVICE.search(sent) and _RE_LAUNCH.search(sent)):
            continue
        if any(p.search(sent) for p in selfs):
            continue                      # 우리 기기 출시 기사다
        return sent
    return ""

# 1건부터 알린다. 2건으로 뒀더니 달바의 '90만원 미용기기 승부수'(실제 출시,
# 3분기 누적 30억)가 안 잡혔다. 위 세 필터(primary + 디바이스어 + 출시어)가
# 이미 충분히 조여서, 180일을 훑어도 걸리는 브랜드가 달바 하나뿐이다.
# 놓치는 비용이 헛알림 비용보다 크고, 한 번 알린 브랜드는 다시 안 올린다.
MIN_HITS = 1
LOOKBACK_DAYS = 90


def _ensure_table(session) -> None:
    """이미 알린 브랜드를 기억해 매주 같은 걸 또 올리지 않게 한다."""
    session.execute(text(f"""
        CREATE TABLE IF NOT EXISTS {DB_SCHEMA}.device_watch_log (
            brand       TEXT PRIMARY KEY,
            first_seen  DATE NOT NULL,
            notified_at TIMESTAMPTZ,
            hits        INTEGER DEFAULT 0,
            sample      TEXT
        )
    """))
    session.commit()


def _candidates(session) -> list[dict]:
    """스킨케어로만 등록된 브랜드 중 디바이스 신호가 잡힌 곳."""
    rows = session.execute(text(f"""
        SELECT a.brand,
               COALESCE(NULLIF(a.title_ko,''), a.title) AS title,
               COALESCE(a.details,'') AS details,
               a.published_date::date::text AS d,
               a.source_url
        FROM {DB_SCHEMA}.news_articles a
        JOIN {DB_SCHEMA}.monitored_brands m ON m.name = a.brand
        WHERE m.is_active
          AND m.segment = 'skincare'          -- 이미 device/both면 볼 필요 없다
          AND a.is_duplicate IS NOT TRUE
          AND a.is_self IS NOT TRUE
          AND a.brand_focus = 'primary'        -- 업계 동향 기사 제외(핵심 오탐 차단)
          AND a.published_date >= now() - (:days || ' days')::interval
    """), {"days": LOOKBACK_DAYS}).fetchall()

    selfs = _self_patterns()
    agg: dict[str, dict] = {}
    for brand, title, details, d, url in rows:
        if _RE_CLINIC.search(f"{title} {details}"):
            continue
        sent = _device_sentence(title, details, selfs)
        if not sent:
            continue
        e = agg.setdefault(brand, {"brand": brand, "hits": 0, "sample": "",
                                   "url": "", "date": d, "sentence": ""})
        e["hits"] += 1
        if not e["sample"]:
            e["sample"], e["url"], e["date"] = title, url or "", d
            e["sentence"] = sent
    return [v for v in agg.values() if v["hits"] >= MIN_HITS]


def run(notify: bool = True) -> dict:
    """감시 1회 실행. 새로 잡힌 브랜드만 슬랙으로 알린다."""
    session = get_session()
    try:
        _ensure_table(session)
        cands = _candidates(session)

        already = {r[0] for r in session.execute(text(
            f"SELECT brand FROM {DB_SCHEMA}.device_watch_log WHERE notified_at IS NOT NULL"
        )).fetchall()}
        fresh = [c for c in cands if c["brand"] not in already]

        for c in cands:
            session.execute(text(f"""
                INSERT INTO {DB_SCHEMA}.device_watch_log (brand, first_seen, hits, sample)
                VALUES (:b, CURRENT_DATE, :h, :s)
                ON CONFLICT (brand) DO UPDATE SET hits = :h, sample = :s
            """), {"b": c["brand"], "h": c["hits"], "s": c["sample"][:300]})
        session.commit()

        fresh = _ai_review(fresh)

        if fresh and notify:
            _notify_slack(fresh)
            session.execute(text(
                f"UPDATE {DB_SCHEMA}.device_watch_log SET notified_at = now() WHERE brand = ANY(:b)"
            ), {"b": [c["brand"] for c in fresh]})
            session.commit()

        logger.info("디바이스 진출 감시: 신호 %d개 브랜드 · 신규 %d", len(cands), len(fresh))
        return {"found": cands, "new": fresh}
    finally:
        session.close()


def _ai_review(cands: list[dict]) -> list[dict]:
    """슬랙에 올리기 전에 AI가 한 번 본다.

    정책은 브랜드 후보 검증(web_verify.verify_brand)과 같다 —
    **확신 있는 '아니오'만 막고, 모르면 통과시킨다.** 놓치는 비용이
    헛알림 비용보다 크기 때문이다(MIN_HITS=1을 그래서 뒀다).
    검수 자체가 실패해도 막지 않는다. 대신 알림에 '검증 못 함'이라고 적는다.

    왜 붙였나 — 2026-12-17 Aestura 오탐. 코드 필터(문장 단위·자사 제외)로
    그 건은 막았지만, '한 기사에 여러 브랜드가 섞여 기기의 임자가 뒤바뀌는'
    꼴은 글자 규칙으로 다 못 막는다. 임자를 가리는 건 읽어야 아는 일이다.

    여기서 막힌 브랜드는 notified_at이 안 찍히므로 다음 주에 다시 검수한다
    (호출부 run() 참고). 일부러 그렇게 뒀다 — 기사가 90일 창에 남아 있는 동안
    주 1회 LLM 한 콜을 더 쓰는 대신, 그 브랜드가 나중에 진짜로 기기를 내면
    그때는 알림이 간다. 한 번 막고 영영 닫으면 그걸 놓친다.
    """
    if not cands:
        return cands
    try:
        from signals.web_verify import verify_device_entry
    except Exception as e:
        logger.warning("검수 모듈 로드 실패 — 검수 없이 알림: %s", e)
        return cands

    kept, dropped = [], []
    for c in cands:
        try:
            v = verify_device_entry(c["brand"], _ko_name(c["brand"]),
                                    c.get("sentence") or "", c.get("sample") or "")
        except Exception as e:
            logger.warning("검수 실패(%s) — 그대로 알림: %s", c["brand"], e)
            kept.append(c)
            continue
        c["_verdict"] = v.get("verdict", "unknown")
        c["_reason"] = v.get("reason", "")
        c["_owner"] = v.get("device_owner") or ""
        if c["_verdict"] == "no":
            dropped.append(c)
        else:
            kept.append(c)

    for d in dropped:
        logger.info("   🚫 AI 검수 탈락: %s — %s%s", d["brand"], d["_reason"],
                    f" (기기 임자: {d['_owner']})" if d.get("_owner") else "")
    logger.info("AI 검수: 알림 %d · 탈락 %d", len(kept), len(dropped))
    return kept


def _ko_name(brand: str) -> str:
    try:
        from config.brands import BRAND_KO_NAMES
        return (BRAND_KO_NAMES.get(brand) or [""])[0]
    except Exception:
        return ""


def _notify_slack(cands: list[dict]) -> None:
    try:
        from notifications.slack import _post, mention_prefix
    except Exception as e:
        logger.warning("슬랙 모듈 로드 실패: %s", e)
        return
    lines = [f"{mention_prefix()}*🔌 디바이스 진출 신호 {len(cands)}건* — 스킨케어로 보던 브랜드가 기기를 냈어요",
             "_맞으면 디바이스 경쟁사로 옮겨야 합니다. 아니면 그냥 두세요(다시 안 알립니다)._", ""]
    for c in sorted(cands, key=lambda x: -x["hits"])[:10]:
        lines.append(f"• *{c['brand']}* — 관련 기사 {c['hits']}건 ({c['date']})")
        lines.append(f"    ↳ {c['sample'][:90]}")
        if c.get("_verdict") == "unknown":
            lines.append("    🤖 AI 검수: *확인 못 함* — 직접 보셔야 합니다"
                         + (f" ({c['_reason'][:70]})" if c.get("_reason") else ""))
        elif c.get("_reason"):
            lines.append(f"    🤖 AI 검수: 기기 출시 맞음 — {c['_reason'][:90]}")
        if c.get("url"):
            lines.append(f"    {c['url']}")
    _post({"text": "\n".join(lines)}, secondary=False)


if __name__ == "__main__":
    from dotenv import load_dotenv
    load_dotenv(os.path.join(os.path.dirname(__file__), "..", ".env"))
    logging.basicConfig(level=logging.INFO)
    import json
    r = run(notify=False)
    print(json.dumps(r, ensure_ascii=False, indent=2, default=str))
