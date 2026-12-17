"""후보를 슬랙에 올리기 전에 실제로 검색해서 확인한다.

사람이 후보를 받으면 가장 먼저 하는 일이 검색이다 — 'hy가 뭐지?' 찾아보면
유산균 음료 회사(옛 한국야쿠르트)고, 화장품 브랜드는 '아이오셀'이라는 게
바로 나온다. 그 과정을 자동화한다.

LLM에게 그냥 물으면 아는 척을 한다. 그래서 **먼저 검색으로 근거를 모으고,
그 근거만 보고 판단하게** 한다. 근거가 없으면 모른다고 답하게 둔다.

검색은 네이버 API를 쓴다 — 이미 붙어 있고(수집기가 쓴다), 국내 브랜드·회사는
백과사전·웹문서가 구글보다 정확하다. 실측으로 'hy 화장품' → 백과사전이
"㈜에치와이, 유산균 음료 제조업체", '아이오셀' → 웹문서가 "hy가 만든 웰니스
브랜드 IOCELL 공식몰"을 바로 집어냈다.
"""

import html
import logging
import os
import re
import json

import requests

logger = logging.getLogger(__name__)

_NAVER = "https://openapi.naver.com/v1/search/{kind}.json"
_MODEL = os.getenv("WATCHDOG_MODEL", "gpt-4o-mini")
_TIMEOUT = 10


def _headers() -> dict:
    cid = os.getenv("NAVER_CLIENT_ID")
    sec = os.getenv("NAVER_CLIENT_SECRET")
    if not cid or not sec:
        return {}
    return {"X-Naver-Client-Id": cid, "X-Naver-Client-Secret": sec}


def _strip(t: str) -> str:
    return html.unescape(re.sub(r"<.*?>", "", t or "")).strip()


def search(query: str, kinds: tuple = ("encyc", "webkr", "news"), each: int = 3) -> list[str]:
    """검색 결과를 '제목 — 설명' 줄로 모은다. 실패하면 빈 리스트(판단 보류용)."""
    h = _headers()
    if not h:
        logger.warning("네이버 검색 키 없음 — 검증 건너뜀")
        return []
    out = []
    for kind in kinds:
        try:
            r = requests.get(_NAVER.format(kind=kind), headers=h,
                             params={"query": query, "display": each}, timeout=_TIMEOUT)
            if r.status_code != 200:
                continue
            for it in r.json().get("items", []):
                t, d = _strip(it.get("title")), _strip(it.get("description"))
                if t:
                    out.append(f"[{kind}] {t} — {d[:160]}")
        except Exception as e:
            logger.debug("검색 실패(%s/%s): %s", kind, query, e)
    return out


def _ask(system: str, user: str, max_tokens: int = 400) -> dict:
    """근거를 주고 JSON 판정을 받는다. 실패하면 빈 dict(=판단 못 함)."""
    try:
        from openai import OpenAI
        cli = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))
        r = cli.chat.completions.create(
            model=_MODEL, max_tokens=max_tokens, temperature=0,
            response_format={"type": "json_object"},
            messages=[{"role": "system", "content": system},
                      {"role": "user", "content": user}])
        return json.loads(r.choices[0].message.content or "{}")
    except Exception as e:
        logger.warning("검증 LLM 실패: %s", e)
        return {}


_BRAND_SYS = """너는 K-뷰티 경쟁사 모니터링 담당이다. 이 이름의 정체를 판정하라.

**정체는 [encyc]·[webkr] 검색 결과로 판단한다.** 뉴스 제목은 이 이름이 어떻게
등장했는지를 보여줄 뿐이다 — 뉴스에 "뷰티 진출"이 있어도 백과사전이 그 이름을
회사로 설명하면 회사다. 검색 결과에 없는 내용은 지어내지 마라.

verdict 중 하나:
  brand      — 화장품·뷰티 디바이스 브랜드. **회사명과 브랜드명이 같으면 brand다**
               (예: 아로마티카, 토리든 — 회사이기도 하지만 그 이름으로 화장품을 판다).
  company    — 회사인데 **화장품 브랜드는 다른 이름**인 경우에만. 그 브랜드명을
               actual_brand에 적어라. 예: hy(옛 한국야쿠르트)의 화장품 브랜드는
               '아이오셀', 구다이글로벌의 브랜드는 '조선미녀'.
  retailer   — 유통사·플랫폼·쇼핑몰
  ingredient — 성분·원료명. **그 성분을 만드는 회사가 검색에 나와도 ingredient다.**
               예: PDRN은 파마리서치가 만들지만 PDRN 자체는 성분이다.
  category   — 카테고리·일반명사·행사명·기획전
  unrelated  — 뷰티와 무관
  unknown    — 검색 결과만으로는 판단 불가. **검색 결과가 이 이름을 직접
               다루지 않으면 반드시 unknown이다.** 비슷해 보이는 다른 것을
               끌어다 판정하지 마라 — 진짜 브랜드를 탈락시키는 것이 모른다고
               답하는 것보다 나쁘다. 이름이 영문 음차라 국내 검색이 비는 경우가
               흔하다(헤브블루를 'Haveblue'로 찾으면 안 나온다).

판정 순서: ①성분인가? → ingredient ②유통·플랫폼인가? → retailer
③이 이름으로 화장품을 파는가? → brand ④화장품 브랜드가 딴 이름인가? → company

**beauty 는 verdict 와 따로 판단하라.** "이 이름으로 화장품·뷰티 제품(스킨케어·
메이크업·헤어·바디·뷰티 디바이스 등)이 실제로 팔리는가"만 묻는 질문이다.
  yes    — 검색 결과가 이 이름의 뷰티 제품·브랜드를 보여준다
  no     — 뷰티와 무관한 회사·단체·인물이다. **"○○는 제약회사/협회/구단이고
           화장품 브랜드는 없다"고 쓸 상황이면 반드시 no다.**
  unsure — 검색 결과만으로는 모르겠다

JSON으로만:
{"verdict":"...", "beauty":"yes|no|unsure",
 "ko_name":"한국어 표기 또는 null", "actual_brand":"company일 때만, 그 외 null",
 "reason":"한 문장, 근거가 된 검색 결과를 인용", "confidence":"high|medium|low"}"""


def _norm(s: str) -> str:
    """비교용 정규화 — 대소문자·공백·점·하이픈을 지운다('S.NATURE'↔'에스네이처'는 별칭으로 처리)."""
    return "".join(c for c in (s or "").lower() if c.isalnum())


def _mentions_any(evidence: list, labels: list) -> bool:
    """검색 결과 중 하나라도 이 이름을 실제로 담고 있는가."""
    blob = _norm(" ".join(evidence))
    return any(_norm(lb) and _norm(lb) in blob for lb in labels)


def verify_brand(name: str, ko: str = "", samples: list = None) -> dict:
    """브랜드 후보 검증. 반환에 verdict·reason·evidence가 들어간다.

    검색이 안 되거나 LLM이 실패하면 verdict='unknown' — 막지 않는다.
    확신 없이 거르면 진짜 신흥 브랜드를 놓친다.
    """
    # 등록된 브랜드면 한글 별칭도 같이 검색한다. 등록명이 영문 음차라 국내
    # 매체가 그 철자를 안 쓰는 경우가 많다 — "Haveblue"로는 아무것도 안 나오고
    # "헤브블루"로는 나온다(수집기에서 같은 문제를 이미 겪었다).
    labels = [x for x in (name, ko) if x]
    try:
        from config.brands import BRAND_KO_NAMES
        for alias in (BRAND_KO_NAMES.get(name) or [])[:1]:
            if alias and alias not in labels:
                labels.append(alias)
    except Exception:
        pass

    ev = []
    for lb in labels[:2]:
        ev += search(f"{lb} 화장품") + search(lb, kinds=("encyc",))
    if not ev:
        return {"verdict": "unknown", "reason": "검색 결과 없음", "evidence": []}

    # 검색 결과가 이 이름을 실제로 다루는지 확인한다. 안 그러면 LLM이 엉뚱한
    # 결과를 끌어다 판정한다 — "Haveblue"를 찾다 'ACID BLUE 9'이라는 원료가
    # 걸려서 성분으로 판정하고 진짜 브랜드를 탈락시킨 적이 있다.
    if not _mentions_any(ev, labels):
        return {"verdict": "unknown",
                "reason": f"검색 결과에 '{name}'를 다룬 내용이 없음 — 판단 보류",
                "evidence": ev[:5]}

    # 근거(검색)를 먼저, 참고(뉴스)를 뒤에. 순서를 바꿨더니 뉴스 제목에 끌려가
    # hy를 브랜드로 판정했다 — 백과사전은 '유산균 음료 제조업체'라고 적고 있었는데도.
    user = (f"이름: {name}" + (f" (한국어 표기 후보: {ko})" if ko else "") +
            "\n\n== 검색 결과 (정체 판단의 근거) ==\n" +
            "\n".join(f"- {e}" for e in ev[:12]) +
            ("\n\n== 참고: 이 이름이 등장한 뉴스 제목 (정체 판단 근거 아님) ==\n" +
             "\n".join(f"- {t}" for t in (samples or [])[:3]) if samples else ""))
    out = _ask(_BRAND_SYS, user)
    if not out.get("verdict"):
        return {"verdict": "unknown", "reason": "판정 실패", "evidence": ev[:5]}

    beauty = (out.get("beauty") or "unsure").strip().lower()

    # 'company'는 **다른** 브랜드명을 댈 수 있을 때만 탈락 사유가 된다.
    # 회사명과 브랜드명이 같으면(에스트라·아로마티카) 추적해야 할 브랜드다.
    # 백과사전이 "○○는 …전문기업이다"라고 적어 두면 LLM이 회사로 기울어서,
    # 실제로 에스트라가 탈락할 뻔했다.
    #
    # 🔴 **단 '다른 브랜드명이 없다'에는 두 가지가 섞여 있다.**
    #   아로마티카 — 회사명으로 화장품을 판다           → brand (맞다)
    #   알테오젠   — 애초에 화장품을 안 판다(바이오 기업) → brand (틀렸다)
    # 둘 다 actual_brand가 비어서 코드가 구분하지 못했고, 실제로 알테오젠·
    # KLPGA가 후보로 올라왔다(2026-11-16). LLM은 이유 칸에 "제약 및 바이오
    # 분야의 기업으로 화장품 브랜드는 별도로 존재하지 않는다"고 제대로 써놓고
    # verdict만 company로 냈다 — 판단은 맞았는데 받는 쪽이 틀렸다.
    # 그래서 '뷰티인가'를 verdict와 **별개 축**으로 받아서 여기서 쓴다.
    if out["verdict"] == "company" and beauty != "no":
        actual = (out.get("actual_brand") or "").strip()
        if not actual or _norm(actual) == _norm(name) or _norm(actual) == _norm(ko):
            out["verdict"] = "brand"
            out["actual_brand"] = None
            out["reason"] = (out.get("reason") or "") + " (회사명=브랜드명이라 브랜드로 본다)"

    # 뷰티가 아니라고 판단했으면 정체가 무엇이든 추적 대상이 아니다.
    # unsure는 통과시킨다 — 확신 없이 거르면 진짜 신흥 브랜드를 놓친다.
    if beauty == "no" and out["verdict"] != "unrelated":
        out["reason"] = (out.get("reason") or "") + " (뷰티 제품을 팔지 않아 무관으로 본다)"
        out["verdict"] = "unrelated"

    out["beauty"] = beauty
    out["evidence"] = ev[:5]
    return out


_DEVICE_SYS = """너는 K-뷰티 경쟁사 모니터링 담당이다.
"이 브랜드가 뷰티 디바이스(가정용 미용기기)를 실제로 내놨는가"만 판정하라.

**기사 한 줄에 여러 브랜드가 섞여 있는 것이 가장 흔한 함정이다.**
실제 사고: "신라면세점 K뷰티 단독 상품 확대, 미용기기 '리페라'와 속눈썹 브랜드…"
라는 제목과 "에스트라가 …기획세트를 출시하였다"라는 요약이 한 기사에 있었다.
기기를 낸 건 리페라(다른 회사)인데 에스트라가 기기를 냈다고 알림이 갔다.
**그 문장에서 기기의 임자가 누구인지**를 먼저 보라. 묻고 있는 브랜드가 아니면 no다.

verdict 중 하나:
  yes     — 이 브랜드가 가정용 뷰티 디바이스를 출시했거나 출시한다고 밝혔다.
  no      — 아니다. 다음이 전부 no다:
            · 기기의 임자가 다른 브랜드·회사다
            · 기기가 아니라 화장품·기획세트·입점·할인 얘기다
            · 피부과 시술·병원 장비다(가정용이 아니다)
            · 업계 동향·시장 전망 기사에 이름만 끼었다
            · 전시회·팝업 참가, 판매 순위 기사다(출시가 아니다)
  unknown — 근거만으로는 모르겠다. **검색 결과가 이 브랜드를 직접 다루지
            않으면 반드시 unknown이다.** 지어내지 마라.

놓치는 쪽이 헛알림보다 비싸다. 애매하면 no가 아니라 unknown이다.

JSON으로만:
{"verdict":"yes|no|unknown",
 "device_owner":"그 문장에서 기기를 낸 주체 이름, 모르면 null",
 "reason":"한 문장. 근거가 된 문장이나 검색 결과를 인용",
 "confidence":"high|medium|low"}"""


def verify_device_entry(brand: str, ko: str = "", sentence: str = "",
                        title: str = "") -> dict:
    """디바이스 진출 신호 검수. {verdict, reason, device_owner, evidence}.

    브랜드 후보 검증(verify_brand)과 같은 정책을 따른다 —
    **근거를 먼저 모으고 그 근거로만 판단하게 하고, 모르면 막지 않는다.**
    검색·LLM이 실패하면 unknown이고, unknown은 통과시킨다(사람이 본다).
    """
    labels = [x for x in (brand, ko) if x]
    try:
        from config.brands import BRAND_KO_NAMES
        for alias in (BRAND_KO_NAMES.get(brand) or [])[:1]:
            if alias and alias not in labels:
                labels.append(alias)
    except Exception:
        pass
    if not labels:
        return {"verdict": "unknown", "reason": "브랜드명 없음", "evidence": []}

    ev = []
    for lb in labels[:2]:
        ev += search(f"{lb} 뷰티 디바이스", kinds=("news", "webkr"))
        ev += search(f"{lb} 미용기기", kinds=("news", "webkr"))
    if not ev:
        return {"verdict": "unknown", "reason": "검색 결과 없음", "evidence": []}

    # 검색이 이 브랜드를 실제로 다루는지 확인한다. 안 그러면 엉뚱한 결과를
    # 끌어다 판정한다(verify_brand에서 'Haveblue'→'ACID BLUE 9'으로 겪었다).
    if not _mentions_any(ev, labels):
        return {"verdict": "unknown",
                "reason": f"검색 결과에 '{brand}'를 다룬 내용이 없음 — 판단 보류",
                "evidence": ev[:5]}

    user = (f"묻는 브랜드: {brand}" + (f" (한국어 표기: {ko})" if ko else "") +
            "\n\n== 알림을 띄운 기사 ==\n" +
            (f"제목: {title}\n" if title else "") +
            (f"걸린 문장: {sentence}\n" if sentence else "") +
            "\n== 검색 결과 (뒷받침 근거) ==\n" +
            "\n".join(f"- {e}" for e in ev[:12]))
    out = _ask(_DEVICE_SYS, user)
    v = (out.get("verdict") or "").strip().lower()
    if v not in ("yes", "no", "unknown"):
        return {"verdict": "unknown", "reason": "판정 실패", "evidence": ev[:5]}
    return {"verdict": v,
            "reason": (out.get("reason") or "").strip(),
            "device_owner": (out.get("device_owner") or "").strip() or None,
            "confidence": (out.get("confidence") or "").strip() or None,
            "evidence": ev[:5]}


_COUNTRY_SYS = """주어진 코드가 실제 나라를 가리키는지 판정하라.
'global'·'null'·'other'·'unrelated'·'EMEA'·'LATAM' 같은 것은 나라가 아니다.

JSON으로만: {"is_country": true/false, "ko_name":"한국어 국가명 또는 null"}"""


def verify_country(code: str) -> dict:
    """국가코드 → {is_country, ko_name}. 확인 못 하면 ko_name=None."""
    c = (code or "").strip()
    if not c:
        return {"is_country": False, "ko_name": None}
    ev = search(f"{c} 국가 코드", kinds=("encyc", "webkr"), each=2)
    user = f"코드: {c}\n\n검색 결과:\n" + ("\n".join(f"- {e}" for e in ev[:6]) or "(없음)")
    out = _ask(_COUNTRY_SYS, user, max_tokens=120)
    if not out:
        return {"is_country": False, "ko_name": None}
    ko = (out.get("ko_name") or "").strip()
    # 코드를 그대로 돌려준 건 '모른다'와 같다 — 예전 폴백이 MN=MN을 내보냈다.
    if not ko or ko.upper() == c.upper():
        return {"is_country": bool(out.get("is_country")), "ko_name": None}
    return {"is_country": bool(out.get("is_country")), "ko_name": ko}
