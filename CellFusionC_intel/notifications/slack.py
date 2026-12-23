"""
Slack Incoming Webhook 알림

- high importance 기사 수집 즉시 알림
- 주간 브리핑 전송
- SLACK_WEBHOOK_URL 미설정 시 조용히 스킵
"""

import json
import logging
import os

import requests

logger = logging.getLogger(__name__)

# 국기는 config/vocab이 ISO 코드에서 직접 만든다(표 사본 금지).
from config.vocab import COUNTRY_FLAGS

ACTIVITY_EMOJI = {
    "신시장_진출":   "🌏",
    "유통_채널":     "🏪",
    "신제품_런칭":   "✨",
    "인플루언서_협업": "📱",
    "투자_BD":       "💰",
    "브랜드_마케팅": "📣",
    "실적_공시":     "📊",
    "기타":          "📌",
}


# 한 채널에 여러 시스템의 알림이 섞여 들어온다. 보는 사람이 "이건 어디서 온
# 거냐"를 매번 되묻지 않도록 모든 메시지 맨 위에 보낸 쪽 이름을 붙인다.
# 메시지 본문은 손대지 않는다 — context 블록 하나를 앞에 끼우고, 알림 미리보기
# (payload["text"])에만 대괄호를 두른다.
SYSTEM_LABEL = os.getenv("SLACK_SYSTEM_LABEL", "K뷰티 모니터링").strip()
_LABEL_EMOJI = "🧴"


def _label(payload: dict) -> dict:
    """payload 에 발신 시스템 이름을 얹는다(원본은 안 건드린다)."""
    if not SYSTEM_LABEL:
        return payload
    out = dict(payload)

    txt = str(out.get("text") or "")
    if not txt.startswith(f"[{SYSTEM_LABEL}]"):
        out["text"] = f"[{SYSTEM_LABEL}] {txt}".strip()

    blocks = list(out.get("blocks") or [])
    already = (blocks and blocks[0].get("type") == "context"
               and SYSTEM_LABEL in json.dumps(blocks[0], ensure_ascii=False))
    if blocks and not already:
        blocks.insert(0, {
            "type": "context",
            "elements": [{"type": "mrkdwn",
                          "text": f"{_LABEL_EMOJI} *{SYSTEM_LABEL}*"}],
        })
        out["blocks"] = blocks
    return out


def _get_webhook_url() -> str:
    return os.getenv("SLACK_WEBHOOK_URL", "")


def _post_to(url: str, payload: dict) -> bool:
    if not url:
        return False
    try:
        resp = requests.post(url, json=payload, timeout=8)
        return resp.status_code == 200
    except Exception as e:
        logger.warning("Slack 전송 실패: %s", e)
        return False


def mention_prefix() -> str:
    """관리자 멘션 문자열(`<@U123> <@U456> `) — 없으면 빈 문자열.

    채널을 음소거해도 **본인 멘션은 알림이 뜬다**(@channel은 음소거 채널에서 안 뜬다).
    그래서 사람이 승인·조치해야 하는 알림에만 붙인다. 정기 브리핑에까지 달면
    음소거한 이유가 그대로 돌아온다.

    ID는 SLACK_MENTION_IDS, 없으면 SLACK_BRAND_ADMINS를 쓴다(승인 권한자와 대체로 같다).
    슬랙 봇에게 `내 아이디`라고 물으면 본인 ID를 알려준다.
    """
    raw = (os.getenv("SLACK_MENTION_IDS", "")
           or os.getenv("SLACK_BRAND_ADMINS", "")).strip()
    ids = [x.strip() for x in raw.split(",") if x.strip()]
    if not ids:
        return ""
    # 이미 <@...> 형태로 넣어둔 경우도 받아준다
    return " ".join(i if i.startswith("<@") else f"<@{i}>" for i in ids) + " "


def _post(payload: dict, secondary: bool = False) -> bool:
    """기본 채널로 전송. secondary=True면 두 번째 채널(SLACK_WEBHOOK_URL_2)에도 함께 전송.

    두 번째 웹훅은 브리핑·HIGH 속보만 받고, 수집·시스템 요약은 기본 채널만.
    """
    primary = _get_webhook_url()
    if not primary:
        logger.debug("SLACK_WEBHOOK_URL 미설정 — 알림 스킵")
    payload = _label(payload)      # 모든 경로가 여기를 지나므로 한 곳에서만 붙인다
    ok = _post_to(primary, payload)
    if secondary:
        url2 = os.getenv("SLACK_WEBHOOK_URL_2", "").strip()
        if url2:
            _post_to(url2, payload)
    return ok


def send_text(text_msg: str) -> bool:
    """mrkdwn 한 덩어리만 보내는 단순 알림(티어 조정·검색 급등·신규 상표 등).

    예전엔 호출부마다 urllib 로 webhook 을 직접 쏴서, 발신 시스템 이름을 붙이려면
    세 군데를 똑같이 고쳐야 했다. 전부 이 함수로 모은다.
    """
    return _post({"text": text_msg})


def send_watchdog(title: str, body: str) -> bool:
    """AI 파수꾼 리포트(수집 이상·잡 실패 진단) — 개인/수집 채널만(시끄러워도 OK).

    사람이 들여다봐야 하는 이상 신호라 관리자를 멘션한다(음소거해도 멘션은 뜬다).
    """
    mp = mention_prefix()
    payload = {
        "text": f"{mp}{title}",
        "blocks": [
            {"type": "section",
             "text": {"type": "mrkdwn", "text": f"{mp}*{title}*\n\n{body}"[:2900]}},
            {"type": "divider"},
        ],
    }
    return _post(payload)   # secondary=False → 팀 채널로는 안 감


def notify_high_importance(article) -> bool:
    """high importance 기사 즉시 알림."""
    flag = COUNTRY_FLAGS.get(article.country, "🌐")
    act_emoji = ACTIVITY_EMOJI.get(article.activity_type, "📌")
    product_line = f"\n> *제품:* {article.product_name}" if article.product_name else ""
    source_line = f"\n<{article.source_url}|원문 보기>" if article.source_url else ""

    payload = {
        "text": f"🚨 *[HIGH]* {article.brand} · {flag} {article.country}",
        "blocks": [
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": (
                        f"🚨 *[HIGH IMPORTANCE]* {article.brand} · {flag} {article.country}\n"
                        f"{act_emoji} *{article.activity_type}*{product_line}\n\n"
                        f"{article.details}"
                        f"{source_line}"
                    ),
                },
            },
            {"type": "divider"},
        ],
    }
    return _post(payload)          # 실시간 속보 → 개인·수집 채널만(팀 채널 조용히)


def notify_negative_signal(article) -> bool:
    """경쟁사 악재(negative sentiment) 즉시 알림 — '경쟁사 리스크 = 우리 기회' 프레이밍."""
    flag = COUNTRY_FLAGS.get(article.country, "🌐")
    act_emoji = ACTIVITY_EMOJI.get(article.activity_type, "📌")
    title = (getattr(article, "title_ko", None) or article.title or "")[:120]
    source_line = f"\n<{article.source_url}|원문 보기>" if article.source_url else ""
    imp_txt = "HIGH" if article.importance == "high" else "MED"

    payload = {
        "text": f"⚠️ *[경쟁사 악재]* {article.brand} · {flag} {article.country}",
        "blocks": [
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": (
                        f"⚠️ *[경쟁사 악재 · {imp_txt}]* {article.brand} · {flag} {article.country}\n"
                        f"{act_emoji} *{article.activity_type}*\n\n"
                        f"*{title}*\n"
                        f"{article.details}"
                        f"{source_line}"
                    ),
                },
            },
            {"type": "context", "elements": [
                {"type": "mrkdwn", "text": "🎯 경쟁사 리스크 신호 — 반사 기회·대응 검토"}]},
            {"type": "divider"},
        ],
    }
    return _post(payload)          # 실시간 속보 → 개인·수집 채널만


def notify_ops(title: str, detail: str) -> bool:
    """운영 경보 — 사람이 바로 조치해야 하는 장애.

    수집 요약의 '오류 N건'에 묻히면 안 되는 것만 쓴다(크레딧 소진 등).
    """
    return _post({
        "text": title,
        "blocks": [
            {"type": "header", "text": {"type": "plain_text", "text": title[:150]}},
            {"type": "section", "text": {"type": "mrkdwn", "text": detail[:2800]}},
        ],
    })


def notify_collection_summary(label: str, agg: dict) -> bool:
    """수집 잡 완료 후 요약 리포트 전송.

    agg: {found, saved, classified, errors, brands, countries,
          duration, high, top_saved:[(brand,cnt),...]}
    """
    saved     = agg.get("saved", 0)
    found     = agg.get("found", 0)
    classified = agg.get("classified", 0)
    high      = agg.get("high", 0)
    errors    = agg.get("errors", 0)
    brands    = agg.get("brands", 0)
    countries = agg.get("countries", 0)
    duration  = agg.get("duration", 0)

    top_saved = agg.get("top_saved", [])
    top_line = "\n".join(f"• {b} — {c}건" for b, c in top_saved[:8]) or "• 신규 저장 없음"

    mins = int(duration // 60)
    secs = int(duration % 60)
    dur_str = f"{mins}분 {secs}초" if mins else f"{secs}초"
    err_line = f"  ·  ⚠️ 오류 {errors}건" if errors else ""

    cost = agg.get("cost_usd", 0)
    calls = agg.get("api_calls", 0)
    cost_line = f"  ·  🪙 OpenAI {calls}콜 ≈ ${cost:.3f}" if calls else ""

    payload = {
        "text": f"📥 수집 완료 — {label}  (신규 {saved}건)",
        "blocks": [
            {
                "type": "header",
                "text": {"type": "plain_text", "text": f"📥 수집 완료 — {label}"},
            },
            {
                "type": "section",
                "fields": [
                    {"type": "mrkdwn", "text": f"*신규 저장*\n{saved}건"},
                    {"type": "mrkdwn", "text": f"*그중 HIGH*\n{high}건"},
                    {"type": "mrkdwn", "text": f"*수집/분류*\n{found} → {classified}"},
                    {"type": "mrkdwn", "text": f"*브랜드×국가*\n{brands}×{countries}"},
                ],
            },
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": f"*신규 저장 브랜드*\n{top_line}"},
            },
            {
                "type": "context",
                "elements": [
                    {"type": "mrkdwn", "text": f"⏱ 소요 {dur_str}{err_line}{cost_line}"},
                ],
            },
            {"type": "divider"},
        ],
    }
    return _post(payload)


import re

# 섹션 라벨 → 이모지 (부분일치)
_SECTION_EMOJI = [
    ("Executive", "🎯"), ("권역", "🌍"), ("무브먼트", "🔥"), ("Watchlist", "👀"),
    ("Implication", "🧭"), ("어제의 핵심", "📰"), ("셀퓨전씨", "🧴"), ("종합", "🧠"),
]


def _sec_emoji(label: str) -> str:
    for k, e in _SECTION_EMOJI:
        if k in label:
            return e
    return "▪️"


def _clean_body(body: str) -> str:
    """마크다운 본문 → 슬랙 mrkdwn. `- `→`• `, `**`→`*`, 빈 줄 정리, 분석 줄 들여쓰기 유지."""
    out = []
    for ln in body.split("\n"):
        s = ln.rstrip()
        if not s.strip():
            continue
        s = s.replace("**", "*")               # 슬랙 볼드는 별표 하나
        st = s.lstrip()
        indent = len(s) - len(st)
        if st.startswith("- "):
            out.append("• " + st[2:])
        elif st.startswith(("→", "↳")) or indent >= 2:
            out.append("    " + st)             # 무브먼트 2번째 줄(분석) 들여쓰기
        else:
            out.append(st)
    return "\n".join(out)


def _chunk(text: str, limit: int) -> list:
    """줄 단위로 limit 이하 청크 분할."""
    chunks, buf = [], ""
    for ln in text.split("\n"):
        if len(buf) + len(ln) + 1 > limit:
            if buf:
                chunks.append(buf)
            buf = ln
        else:
            buf = f"{buf}\n{ln}" if buf else ln
    if buf:
        chunks.append(buf)
    return chunks


def _briefing_blocks(text: str, limit: int = 2900) -> list:
    """`### 섹션` 마크다운 → 정돈된 단일 블록(섹션 간 구분선 없이 볼드 헤더+본문).
    짧은 브리핑에 구분선·이모지 중복이 겹쳐 난잡해지던 문제 해소."""
    parts = re.split(r"###\s+", text or "")
    lines: list[str] = []
    for part in parts:
        part = part.strip()
        if not part:
            continue
        nl = part.find("\n")
        label = (part if nl == -1 else part[:nl]).strip()
        body = "" if nl == -1 else part[nl + 1:].strip()
        if lines:
            lines.append("")                 # 섹션 사이 빈 줄 하나만
        lines.append(f"*{label}*")           # 라벨에 이모지 이미 포함 → ▪️ 중복 제거
        bc = _clean_body(body)
        if bc:
            lines.append(bc)
    joined = "\n".join(lines)
    return [{"type": "section", "text": {"type": "mrkdwn", "text": c}}
            for c in _chunk(joined, limit)]


def _body_blocks(text: str, limit: int = 2900) -> list:
    """이미 정돈된 mrkdwn 본문을 그대로 섹션 블록으로(라벨 재가공·구분선 없음)."""
    return [{"type": "section", "text": {"type": "mrkdwn", "text": c}}
            for c in _chunk((text or "").strip(), limit) if c.strip()]


def _kst_date_label() -> str:
    """KST 기준 'M/D(요일)' 라벨."""
    from datetime import datetime, timedelta
    now = datetime.utcnow() + timedelta(hours=9)
    wd = ["월", "화", "수", "목", "금", "토", "일"][now.weekday()]
    return f"{now.month}/{now.day}({wd})"


def _dashboard_footer() -> dict:
    """Slack 브리핑 하단 — 대시보드 전체 보기 링크(원문은 항목별 링크로)."""
    url = os.getenv("RENDER_EXTERNAL_URL") or "https://cmslab-rival-monitor.onrender.com"
    return {"type": "context", "elements": [
        {"type": "mrkdwn", "text": f"<{url}|대시보드에서 브랜드별 전체 보기 →>"}]}


def _start_marker(name: str) -> dict:
    """메시지 시작 경계 — 앞 메시지와 확실히 구분."""
    return {"type": "context", "elements": [
        {"type": "mrkdwn", "text": f"┏━━━━━ ▼ 여기부터 · *{name}* ━━━━━┓"}]}


def _end_marker(name: str) -> dict:
    """메시지 끝 경계."""
    return {"type": "context", "elements": [
        {"type": "mrkdwn", "text": f"┗━━━━━ ▲ 여기까지 · *{name}* ━━━━━┛"}]}


def _meta_line(lead: str, stats: dict) -> dict:
    """헤더 아래 한 줄 메타(기준 + KPI). 컴팩트."""
    return {"type": "context", "elements": [{"type": "mrkdwn", "text": (
        f"{lead}  ·  신호 {stats.get('total',0)} · HIGH {stats.get('high',0)} · "
        f"판매검증 {stats.get('brands',0)} · 뜨는시장 {stats.get('countries',0)}")}]}


def send_weekly_briefing(briefing_text: str, stats: dict) -> bool:
    """주간 브리핑 Slack 전송 (긴 본문 자동 분할)."""
    d = _kst_date_label()
    payload = {
        "text": f"📊 위클리 브리핑 · {d}",
        "blocks": [
            {"type": "header", "text": {"type": "plain_text", "text": f"📊 위클리 브리핑 · {d}"}},
            _meta_line("지난 7일 종합 · 월요일", stats),
            *_body_blocks(briefing_text),
            _dashboard_footer(),
        ],
    }
    return _post(payload, secondary=True)


def send_afternoon_digest(briefing_text: str, stats: dict,
                          when_label: str = "오전") -> bool:
    """HIGH 다이제스트 — 하루 두 번(13:00 오전분 · 20:30 오후분). 팀+개인 채널.

    건건이 쏘던 속보를 여기로 모았다(2026-12-23). 실측으로 하루 평균 6통,
    많은 날 18통이 나가고 있었고 그게 쌓여서 정작 봐야 할 게 묻혔다.
    """
    d = _kst_date_label()
    title = f"🕐 {when_label} 업데이트 · {d}"
    payload = {
        "text": title,
        "blocks": [
            {"type": "header", "text": {"type": "plain_text", "text": title}},
            {"type": "context", "elements": [
                {"type": "mrkdwn",
                 "text": f"{when_label} 새 HIGH · 🔴 {stats.get('high',0)}건"}]},
            *_briefing_blocks(briefing_text),
            _dashboard_footer(),
        ],
    }
    return _post(payload, secondary=True)


def send_daily_briefing(briefing_text: str, stats: dict) -> bool:
    """일간 브리핑 Slack 전송."""
    d = _kst_date_label()
    payload = {
        "text": f"🌅 데일리 브리핑 · {d}",
        "blocks": [
            {"type": "header", "text": {"type": "plain_text", "text": f"🌅 데일리 브리핑 · {d}"}},
            _meta_line("최근 7일 · 화~금 아침", stats),
            *_body_blocks(briefing_text),
            _dashboard_footer(),
        ],
    }
    return _post(payload, secondary=True)
