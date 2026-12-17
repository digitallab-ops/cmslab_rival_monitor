"""
기사 본문 수집기 — URL에서 실제 기사 본문 텍스트 추출

- Google News redirect URL은 원문 접근 불가 → 스킵
- 타임아웃 8초, 최대 2000자 저장
- 실패 시 빈 문자열 반환 (파이프라인 중단 없음)

🔴 **구글 뉴스 스킵을 풀려다 되돌린 기록 (2026-12-17).** 같은 길을 또 파지 말 것.

이게 본문 결측의 단일 최대 원인이다 — 최근 90일 해외 기사 본문 결측 1,178건
중 795건(67%)이 news.google.com URL이고, 전체 기간으로는 2,550건이다.
본문이 없으면 제품명 추출률이 31.0%→16.1%, 성분이 23.5%→6.3%로 떨어진다(실측).
그래서 풀어 보려고 네 가지를 전부 쏴 봤다:

  ① 리다이렉트 따라가기   → news.google.com 그대로. JS 껍데기 610KB.
  ② CBMi… base64 디코드  → 새 포맷이라 원문 URL이 안 들어 있다.
  ③ 응답 HTML에서 링크   → 없다.
  ④ RSS 피드 항목        → source.href는 **매체 홈페이지**뿐, 기사 URL이 아니다.
  ⑤ 구글 내부 RPC(batchexecute, Fbv4je) → **된다.** 신선할 때 8/8 해석 성공.

그런데도 ⑤를 안 쓴다. 이유 세 가지, 전부 실측이다:

  · **구글이 금방 막는다.** 10분에 약 30회 호출하자 차단이 시작돼 페이지에서
    서명(data-n-a-sg)조차 안 나왔다. 구글뉴스 URL 유입은 하루 80~220건이라
    이 물량을 못 버틴다.
  · **막히면 잃는 게 더 크다.** google_rss는 최근 90일 6,241건으로 최대 수집기다.
    본문 몇 건 더 받으려다 그 수집기가 쓰는 IP가 구글에 찍히면 손해가 훨씬 크다.
  · **풀어도 본문은 3/10만 나온다.** 표본 10건: 404 1 · 403 1 · 연결오류 1 ·
    73바이트 스텁 4(전부 같은 한국 CMS의 articleView.html) · 메뉴·날씨 잡동사니 2 ·
    깨끗한 본문 1. 해석은 2단계 중 1단계일 뿐이다.

다시 한다면 ⑤가 아니라 **매체별 본문 추출**부터다 — 위 73바이트 스텁 4건이
같은 CMS라, 그쪽을 뚫는 편이 구글과 싸우는 것보다 싸고 안 막힌다.
"""

import logging
import requests
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9,ko;q=0.8,ja;q=0.7",
}

MAX_BODY_CHARS = 2000
FETCH_TIMEOUT = 8

# 기사 본문 영역 CSS 셀렉터 (우선순위 순)
ARTICLE_SELECTORS = [
    "article",
    '[role="main"]',
    "main",
    ".article-body",
    ".article-content",
    ".post-content",
    ".entry-content",
    ".story-body",
    ".content-body",
    "#article-body",
    "#content",
]

# 제거 대상 태그
NOISE_TAGS = ["script", "style", "nav", "header", "footer",
              "aside", "iframe", "noscript", "figure", "figcaption"]


def fetch_body(url: str) -> str:
    """
    URL에서 기사 본문 텍스트 추출.
    실패하거나 Google News URL이면 빈 문자열 반환.
    """
    if not url or "news.google.com" in url:
        return ""

    try:
        resp = requests.get(url, headers=HEADERS, timeout=FETCH_TIMEOUT,
                            allow_redirects=True)
        if resp.status_code != 200:
            return ""

        soup = BeautifulSoup(resp.text, "html.parser")

        for tag in soup(NOISE_TAGS):
            tag.decompose()

        # 기사 영역 우선 추출
        for selector in ARTICLE_SELECTORS:
            el = soup.select_one(selector)
            if el:
                text = el.get_text(separator=" ", strip=True)
                if len(text) > 150:
                    return text[:MAX_BODY_CHARS]

        # fallback: body 전체
        body = soup.find("body")
        if body:
            return body.get_text(separator=" ", strip=True)[:MAX_BODY_CHARS]

        return ""

    except Exception as e:
        logger.debug("본문 수집 실패 (%s): %s", url[:70], e)
        return ""
