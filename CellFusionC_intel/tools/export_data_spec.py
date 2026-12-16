# -*- coding: utf-8 -*-
"""rival_intel 전체 명세를 마크다운 한 파일로 뽑는다. AI에게 그대로 물려줄 용도.

왜 따로 두나 — docs/DATA_DICTIONARY.md는 **사람이 읽는 안내서**라 핵심 6개
테이블만 상세하다. 사람은 모르면 물어보지만, AI는 컬럼 이름을 모르면
**그럴듯하게 지어낸다.** 그래서 이 파일은 38개 테이블의 컬럼을 전부 싣는다.

숫자와 컬럼은 **DB에서 직접 읽는다.** 손으로 적은 명세는 반드시 늦는다 —
실제로 이전 판 사전이 한 달 늦어서 테이블 3개와 이관 사실이 빠져 있었다.
해석(무엇을 뜻하나·어디서 틀리나)만 아래 NOTES에 사람이 적는다.

    python -X utf8 tools/export_data_spec.py [출력경로]
    기본 출력: <저장소 루트>/rival_intel_data_spec.md
"""
import io
import os
import sys
import datetime as dt

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from dotenv import load_dotenv
load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".env"))

from sqlalchemy import text                                    # noqa: E402
from storage.models import get_session                         # noqa: E402
from config.settings import DB_SCHEMA                          # noqa: E402

S = DB_SCHEMA

# ── 사람이 적는 부분 ──────────────────────────────────────────────────────
# (구분, 묶음, 갱신주기, 한 줄 설명, 주의사항)
# 구분: 원천 / 파생(계산) / 파생(LLM) / 설정 / 운영메타
NOTES = {
 "news_articles": ("원천", "뉴스·언론", "매일 09·17시 + 주간 풀스캔",
  "기사 원본과 분류 결과. 이 DB의 핵심 테이블.",
  "🔴 **집계 전 반드시 두 가지를 거르십시오** — `dup_of IS NULL`(중복 28%)과 "
  "`brand_focus IN ('primary','secondary')`(관련 없는 기사 26%). 자사 집계에서 빼려면 "
  "`NOT COALESCE(is_self,false)`. `embedding`은 중복 판정용 벡터라 분석 가치가 없고, "
  "`strategic_score`는 산식을 신뢰하지 않아 **폐기 예정**이니 쓰지 마십시오."),
 "collection_runs": ("운영메타", "뉴스·언론", "수집마다",
  "브랜드×국가 수집 시도 이력.", "파이프라인 자체 기록입니다. 분석에 쓸 일이 없습니다."),
 "dedup_candidates": ("파생(계산)", "뉴스·언론", "주간",
  "중복 판정 후보 쌍.", ""),

 "retail_rankings": ("원천", "유통·채널", "주 2회",
  "아마존 제품 랭킹(9개국).",
  "`is_monitored=false` 행은 **모니터링 대상 외** 브랜드입니다 — 순위 맥락을 보려고 "
  "일부러 같이 긁습니다. 집계 전에 거르십시오. `product_name`은 현지어 원문이라 "
  "한글 제품명과 직접 매칭되지 않습니다. 🔴 `TirTir`/`Tirtir` 대소문자 표기가 섞여 "
  "있으니 조인 전 `lower(brand)`로 맞추십시오."),
 "oliveyoung_rankings": ("원천", "유통·채널", "매일",
  "올리브영 카테고리별 랭킹.", "`is_ours=true`가 자사입니다."),
 "oliveyoung_reviews": ("원천", "유통·채널", "주 1회",
  "올리브영 리뷰 감성·키워드.", ""),
 "self_channel_products": ("원천", "유통·채널", "매일",
  "**자사(CellFusionC)** 올리브영 성과.", "경쟁사 집계에 섞지 마십시오."),
 "self_channel_meta": ("원천", "유통·채널", "매일", "자사 채널 메타.", ""),

 "google_trends": ("원천", "수요·관심도", "주 3회",
  "구글 트렌드 검색 관심도.",
  "`ratio`는 **상대값 0~100**입니다. 절대 검색량이 아니고, 조회 시점에 따라 값이 "
  "달라져 과거를 재현할 수 없습니다. 브랜드 간 비교에 그대로 쓰지 마십시오."),
 "search_trends": ("원천", "수요·관심도", "주 1회",
  "네이버 검색 트렌드.", "역시 상대값입니다."),
 "social_metrics": ("원천", "수요·관심도", "매일",
  "소셜 버즈 지표.", "`platform` 컬럼이 있지만 **현재 전량 youtube**입니다."),
 "youtube_lang": ("원천", "수요·관심도", "매일",
  "유튜브 언어권별 조회수·대표영상.", ""),

 "mfds_items": ("원천", "재무·공시·지식재산", "매일 07:00",
  "식약처 기능성화장품 보고품목. **이 DB에서 가장 이른 제품 신호**입니다 — "
  "제품명·SPF·PA가 문서로 확정된 것이고 보도자료보다 앞섭니다.",
  "🔴 **제품 수는 `COUNT(DISTINCT product_key)`로 세십시오.** 식약처는 색조를 "
  "하나하나 따로 신고해서 쿠션 한 제품이 37건으로 잡힙니다. "
  "`item_key`는 **API에 품목 고유 ID가 없어** 제품명+신고일+업체번호로 만든 해시입니다. "
  "`pa`는 '+' 개수를 숫자 문자열로 들고 있습니다(`4` → PA++++). "
  "제품명이 전부 공백 없는 한글 음차라(`AHC`→`에이에이치씨…`), 한글 별칭이 등록되지 "
  "않은 영문 브랜드는 **0건으로 남습니다** — 0건을 '신고 안 했다'로 읽지 마십시오."),
 "trademark_filings": ("원천", "재무·공시·지식재산", "월 1회(해외) · 주 1회(국내)",
  "상표 출원.",
  "🔴 **`mark_match=TRUE`는 확인이 아니라 추정입니다.** 일본 건은 출원인 칸이 거의 "
  "비어 와서 상표명으로 대신 판정합니다. 확인된 건과 섞어 세지 마십시오. "
  "🔴 이 API는 **미국·일본만** 제공합니다 — 유럽·중국·동남아는 0건이 아니라 "
  "**수집 경로가 없습니다.** 국내(KR)는 '무엇을 만들려는가', 해외는 '어디로 가려는가'라 "
  "성격이 다르니 해외만 보려면 `country <> 'KR'`로 거르십시오. "
  "날짜는 `COALESCE(app_date, reg_date)`를 쓰십시오 — 일본은 출원일이 자주 빕니다."),
 "trademark_goods": ("원천", "재무·공시·지식재산", "일간 백필",
  "국내 출원의 지정상품 원문.", "백필 진행 중이라 아직 불완전합니다."),
 "brand_applicants": ("설정", "재무·공시·지식재산", "수시",
  "브랜드 ↔ 출원인 법인명 매핑.", ""),
 "dart_filings": ("원천", "재무·공시·지식재산", "매일", "DART 공시 원문.", ""),
 "competitor_financials": ("원천", "재무·공시·지식재산", "월 2회", "DART 재무 수치.", ""),
 "consensus_financials": ("원천", "재무·공시·지식재산", "주간",
  "증권사 컨센서스.", "`is_estimate`로 확정 실적과 추정을 구분하십시오."),
 "export_stats": ("원천", "재무·공시·지식재산", "월 1회",
  "화장품 수출 통계.",
  "**통계 발표 자체가 2개월 지연**됩니다. 최신이 두 달 전인 것이 정상입니다."),
 "nice_financials": ("원천", "재무·공시·지식재산", "연 1회",
  "NICE BizLine 기업 재무(비상장 포함).",
  "**long 포맷**(metric별 1행)입니다. wide로 보려면 `metric`을 피벗하십시오. "
  "연 1회 갱신이라 오래된 것이 정상입니다. 브랜드 매칭은 `nice_company_brands`로 조인."),
 "nice_company_brands": ("설정", "재무·공시·지식재산", "수동", "기업 ↔ 브랜드 매핑.", ""),

 "brand_score_history": ("파생(계산)", "파생", "주간", "브랜드 종합 점수 스냅샷.", ""),
 "watch_items": ("파생(계산)", "파생", "매일",
  "적중표 — 브리핑이 짚은 것과 실제 결과 채점.", ""),
 "product_ingredients": ("파생(계산)", "파생", "수시", "제품 전성분 분석.", ""),
 "device_watch_log": ("파생(계산)", "파생", "수시", "디바이스 세그먼트 감시 로그.", ""),

 "brand_insights": ("파생(LLM)", "파생", "수시", "브랜드×기간 요약문 캐시.",
  "⚠️ LLM이 쓴 문장입니다. 같은 입력에 같은 출력이 나오지 않습니다. 사실로 쓰지 마십시오."),
 "brand_country_insights": ("파생(LLM)", "파생", "—", "브랜드×국가 요약문.",
  "⚠️ LLM 생성물. 현재 기능 미사용 상태입니다."),
 "briefings": ("파생(LLM)", "파생", "일·주간", "일간·주간 브리핑 본문.",
  "⚠️ LLM이 쓴 문장입니다."),
 "respond_feed": ("파생(LLM)", "파생", "수시", "대응 제안 피드.",
  "⚠️ LLM이 쓴 문장입니다."),

 "monitored_brands": ("설정", "설정·운영", "수시",
  "모니터링 대상 브랜드 기준표. **모든 조인의 기준**입니다.",
  "🔴 `ko_names`는 **Postgres 배열 `text[]`** 입니다 — 이 DB에서 배열 타입은 이 컬럼 "
  "하나뿐이고 일부 ETL 도구가 처리하지 못합니다. `unnest()`로 펴십시오. "
  "JSON 컬럼은 이 DB에 하나도 없습니다."),
 "value_mappings": ("설정", "설정·운영", "수시",
  "국가·권역·동의어 단일 출처.", "표를 복사하지 말고 여기서 조회하십시오."),
 "brand_candidates": ("운영메타", "설정·운영", "주간", "신흥 브랜드 후보(승인 대기).", ""),
 "job_runs": ("운영메타", "설정·운영", "잡마다", "스케줄러 실행 이력.", ""),
 "high_alert_log": ("운영메타", "설정·운영", "알림마다", "알림 발송 이력.", ""),
 "api_quota": ("운영메타", "설정·운영", "수시", "외부 API 사용량 카운터.", ""),
 "bot_conversations": ("운영메타", "설정·운영", "대화마다", "Slack 봇 대화 기록.",
  "🔴 **직원 개인 대화입니다.** 분석에 쓰지 말고 공유 범위를 넓히지 마십시오."),
 "bot_user_memory": ("운영메타", "설정·운영", "수시", "Slack 봇 사용자별 장기기억.",
  "🔴 **직원 개인정보입니다.**"),
}

# 컬럼 단위 해설 — 값만 봐서는 뜻을 알 수 없는 것만 적는다
COL = {
 ("news_articles", "brand_focus"): "관련성 판정. primary/secondary만 분석에 씁니다",
 ("news_articles", "dup_of"): "대표 기사의 id. NOT NULL이면 **중복이므로 제외**",
 ("news_articles", "is_duplicate"): "중복 플래그. 판정은 dup_of로 하십시오",
 ("news_articles", "is_self"): "자사(CellFusionC) 기사 여부",
 ("news_articles", "evidence_level"): "근거 강도. official=공시·보도자료 원문",
 ("news_articles", "activity_type"): "활동 유형(신제품_런칭·실적_공시·신시장_진출 등)",
 ("news_articles", "embedding"): "중복 판정용 벡터. 옮기지 마십시오",
 ("news_articles", "strategic_score"): "⚠️ 폐기 예정. 쓰지 마십시오",
 ("news_articles", "title_ko"): "한국어 번역 제목",
 ("news_articles", "collected_at"): "우리가 수집한 시각 — **증분 기준**",
 ("news_articles", "published_date"): "기사 발행일 — **분석 기준**",
 ("trademark_filings", "is_own"): "자사 출원인가(출원인 법인명으로 판정)",
 ("trademark_filings", "is_cosmetic"): "화장품류 출원인가",
 ("trademark_filings", "mark_match"): "🔴 출원인이 비어 상표명으로 **추정**한 건",
 ("trademark_filings", "app_date"): "출원일. 일본은 자주 빕니다",
 ("trademark_filings", "reg_date"): "등록일. app_date가 없을 때 대신 씁니다",
 ("mfds_items", "item_key"): "중복 방지 해시(제품명+신고일+업체번호). API에 ID가 없음",
 ("mfds_items", "product_key"): "색상·호수 꼬리를 뗀 **제품 단위 키**",
 ("mfds_items", "matched_on"): "제품명에서 실제로 걸린 브랜드 표기",
 ("mfds_items", "pa"): "'+' 개수를 숫자 문자열로(4 → PA++++)",
 ("mfds_items", "report_date"): "신고일 — **분석 기준**(과거 날짜가 나중에 들어옴)",
 ("retail_rankings", "is_monitored"): "모니터링 대상 브랜드인가. false는 맥락용",
 ("retail_rankings", "is_core"): "핵심 카테고리 여부",
 ("retail_rankings", "product_name"): "현지어 원문(영어·일본어)",
 ("monitored_brands", "name"): "**조인 키.** 다른 테이블의 brand와 맞춥니다",
 ("monitored_brands", "ko_names"): "🔴 Postgres 배열 text[]",
 ("monitored_brands", "tier"): "1=일별 수집, 2=주간",
 ("monitored_brands", "segment"): "skincare / device / global / both",
 ("nice_financials", "metric"): "지표명. long 포맷이라 metric별 1행",
 ("oliveyoung_rankings", "is_ours"): "자사 제품 여부",
 ("consensus_financials", "is_estimate"): "확정 실적 / 추정 구분",
}

HEAD = """# rival_intel 데이터 명세 (AI용 전체판)

> 이 파일 하나로 끝나게 썼습니다. 읽는 쪽이 사람이 아니라 모델이라고 보고,
> **38개 테이블의 컬럼을 전부** 실었습니다. 컬럼 이름을 모르면 지어내기 때문입니다.
>
> 숫자·컬럼은 아래 기준 시각에 **DB에서 직접 읽은 값**입니다.
> 해석(무엇을 뜻하나·어디서 틀리나)은 사람이 적었습니다.
> 재생성: `python -X utf8 tools/export_data_spec.py`

| | |
|---|---|
| 스키마 | `rival_intel` (PostgreSQL · AWS RDS, ap-northeast-2) |
| 기준 시각 | %(asof_kst)s KST (= %(asof)s UTC) |
| 규모 | 테이블 **%(ntab)d개** · %(size)s · 최대 `%(maxtab)s` %(maxrows)s행 |
| 시간대 | 모든 시간 컬럼 UTC 저장. 운영 기준은 KST(UTC+9). `NOW()`는 UTC |
| 접속 정보 | 문서에 적지 않습니다. 호스트·계정·비밀번호는 별도 전달 |

---

## 1. 이 데이터는 무엇을 보려고 모았나

테이블을 하나씩 읽으면 뭐가 뭔지 모릅니다. **전부 하나의 질문을 쪼갠 것**입니다 —
*경쟁 브랜드가 다음에 무엇을 할 것인가, 그 신호가 언제 처음 보이는가.*

경쟁사의 움직임은 거의 항상 같은 순서로 흔적을 남깁니다. 단계마다 다른 기관,
다른 문서에 찍히고, 그걸 각각 긁어 모은 게 이 스키마입니다.

| 단계 | 무슨 일이 일어나나 | 테이블 |
|---|---|---|
| ① 이름 선점 | 상표를 낸다. 아직 제품은 없다 | `trademark_filings` `trademark_goods` |
| ② 제품 확정 | 제품명·SPF·용량이 문서로 확정된다 | `mfds_items` |
| ③ 발표 | 보도자료가 나간다 | `news_articles` |
| ④ 판매 | 매대·랭킹에 잡힌다 | `retail_rankings` `oliveyoung_rankings` |
| ⑤ 성과 | 수요·실적에 나타난다 | `google_trends` `search_trends` `social_metrics` `youtube_lang` `oliveyoung_reviews` `dart_filings` `competitor_financials` `consensus_financials` `nice_financials` `export_stats` |

**①②는 ③보다 먼저 보입니다.** 보도자료가 나오기 전에 제품명과 규격을 알 수 있다는
뜻이고, 그게 이 DB의 쓸모입니다.

### 이 구조 때문에 생긴 설계 결정 셋

1. **판단 컬럼을 원천 옆에 같이 저장합니다.** `is_own` `is_cosmetic` `brand_focus`
   `is_monitored` `mark_match` 는 외부에서 받은 값이 아니라 **우리가 판정해 적은 값**입니다.
   원문은 그대로 두고 판단만 덧붙입니다.
2. **넓게 긁고 나중에 거릅니다.** 수집 단계에서 버리면 왜 버렸는지 알 수 없습니다.
   그래서 관련 없는 기사도 테이블에 **그대로 들어 있습니다.**
3. **0건과 "안 봤다"를 구분합니다.** 수집 경로가 없는 나라를 0건으로 적으면 거짓말이 됩니다.

---

## 2. 쿼리를 쓰기 전에 지켜야 할 규칙

모르고 집계하면 **틀린 줄도 모릅니다.** 아래는 선택이 아니라 규칙입니다.

%(rules)s

---

## 3. 테이블 한눈에

%(summary)s

---

## 4. 테이블별 전체 컬럼

"""

TAIL = """
---

## 5. 자주 쓰는 쿼리 모양

```sql
-- ① 기사 집계의 기본형 — 중복 제거 + 관련성 필터 + 자사 제외
SELECT brand, activity_type, COUNT(*)
FROM rival_intel.news_articles
WHERE dup_of IS NULL
  AND brand_focus IN ('primary','secondary')
  AND NOT COALESCE(is_self, false)
  AND published_date >= CURRENT_DATE - 30
GROUP BY 1, 2;

-- ② 해외 상표 = 진출 신호 (국내 제외, 확인과 추정을 나눠서 센다)
SELECT brand, country,
       COUNT(*)                               AS 전체,
       COUNT(*) FILTER (WHERE NOT mark_match) AS 확인,
       COUNT(*) FILTER (WHERE mark_match)     AS 추정
FROM rival_intel.trademark_filings
WHERE is_own AND is_cosmetic AND country <> 'KR'
  AND COALESCE(app_date, reg_date) IS NOT NULL
GROUP BY 1, 2;

-- ③ 식약처 제품 수 — 행이 아니라 '제품'을 센다
SELECT brand, COUNT(DISTINCT product_key) AS 제품, COUNT(*) AS 신고행
FROM rival_intel.mfds_items
WHERE report_date >= CURRENT_DATE - 60
GROUP BY 1 ORDER BY 2 DESC;

-- ④ 브랜드 기준표와 조인 (대소문자 흔들림 방어)
SELECT m.name, m.segment, COUNT(n.id)
FROM rival_intel.monitored_brands m
LEFT JOIN rival_intel.news_articles n
       ON lower(n.brand) = lower(m.name)
      AND n.dup_of IS NULL
      AND n.brand_focus IN ('primary','secondary')
WHERE m.is_active
GROUP BY 1, 2;
```

### 증분으로 긁을 때

🔴 **`fetched_at`과 "그 데이터의 날짜"는 다릅니다.** `mfds_items.report_date`,
`trademark_filings.app_date`, `export_stats.period`는 **과거 날짜가 나중에 들어옵니다.**
증분은 수집 시각으로 긁고, 분석은 업무 날짜 컬럼으로 하십시오.

⚠️ `news_articles`는 **분류 결과가 나중에 갱신됩니다.** `collected_at` 증분만으로는
이미 적재한 행의 `brand_focus`·`dup_of` 변경을 놓칩니다.
주 1회 최근 30일 구간을 재적재하면 안전합니다.

---

## 6. 알려진 문제

| 대상 | 상태 | 어떻게 봐야 하나 |
|---|---|---|
| `mfds_items` | 🔴 2026-12-16 수정 | 12-15까지는 **브랜드당 1건만** 남아 있었습니다(응답에 없는 필드를 키로 읽어 1,074건이 34행으로 덮어써짐). 12-16에 전량 재수집. **그 전에 복제했다면 다시 받으십시오.** |
| `trademark_goods` | ⚠️ 백필 진행 중 | 외부 API 일일 한도로 조금씩 전진합니다. 국내 지정상품은 아직 불완전합니다. |
| `trademark_filings` | ⚠️ 출원인 정리 미완 | 별칭 4건·개인 명의 2건 미정리. `is_own`이 일부 브랜드에서 실제보다 적게 나올 수 있습니다. |
| `retail_rankings` | ⚠️ 표기 흔들림 | `TirTir`/`Tirtir` 대소문자가 섞여 있습니다. `lower(brand)`로 맞추십시오. |
| 오래돼 보이지만 정상 | — | `nice_financials`(연 1회) · `export_stats`(월 1회 + 통계 발표가 2개월 지연) · `competitor_financials`(월 2회)는 **고장이 아닙니다.** |

---

## 7. 스키마 전반

| 항목 | 값 |
|---|---|
| 기본키 없는 테이블 | %(nopk)s |
| 배열 컬럼 | %(arrcols)s |
| JSON 컬럼 | %(jsoncols)s |
| 시간 컬럼 타입 | 전부 `timestamptz` / `date` |

**사람이 읽는 안내서**는 저장소의 `CellFusionC_intel/docs/DATA_DICTIONARY.md` 에 있습니다.
"""


def main(out_path: str) -> int:
    se = get_session()

    def q(sql, **p):
        return se.execute(text(sql), p).fetchall()

    asof = q("SELECT NOW()::timestamp(0)")[0][0]
    size = q("""SELECT pg_size_pretty(SUM(pg_total_relation_size(c.oid)))
                FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = :s""", s=S)[0][0]
    tabs = [r[0] for r in q("""SELECT table_name FROM information_schema.tables
            WHERE table_schema = :s AND table_type = 'BASE TABLE'
            ORDER BY table_name""", s=S)]

    rows, cols, last = {}, {}, {}
    for t in tabs:
        rows[t] = q("SELECT COUNT(*) FROM %s.%s" % (S, t))[0][0]
        cols[t] = q("""SELECT column_name, data_type, udt_name, is_nullable
                       FROM information_schema.columns
                       WHERE table_schema = :s AND table_name = :t
                       ORDER BY ordinal_position""", s=S, t=t)
        # 최신 데이터 날짜 — 업무 날짜 컬럼을 우선으로 본다
        for c in ("published_date", "report_date", "capture_date", "captured_date",
                  "app_date", "rcept_dt", "fetched_at", "collected_at",
                  "generated_at", "created_at", "run_at", "ran_at", "scored_at",
                  "updated_at", "sent_at", "first_seen", "loaded_at"):
            if any(x[0] == c for x in cols[t]) and rows[t]:
                try:
                    last[t] = (c, q("SELECT MAX(%s)::date FROM %s.%s" % (c, S, t))[0][0])
                except Exception:
                    pass
                break

    nopk = [r[0] for r in q("""
        SELECT t.table_name FROM information_schema.tables t
        LEFT JOIN information_schema.table_constraints c
          ON c.table_schema = t.table_schema AND c.table_name = t.table_name
         AND c.constraint_type = 'PRIMARY KEY'
        WHERE t.table_schema = :s AND t.table_type = 'BASE TABLE'
          AND c.constraint_name IS NULL ORDER BY 1""", s=S)]
    arr = ["`%s.%s`" % (r[0], r[1]) for r in q("""
        SELECT table_name, column_name FROM information_schema.columns
        WHERE table_schema = :s AND data_type = 'ARRAY' ORDER BY 1, 2""", s=S)]
    jsn = ["`%s.%s`" % (r[0], r[1]) for r in q("""
        SELECT table_name, column_name FROM information_schema.columns
        WHERE table_schema = :s AND data_type IN ('json', 'jsonb')
        ORDER BY 1, 2""", s=S)]

    # ── 2절 규칙: 실측으로 비율을 세서 적는다 ────────────────────────────
    na = rows.get("news_articles", 0)
    dup = q("SELECT COUNT(*) FROM %s.news_articles WHERE dup_of IS NOT NULL" % S)[0][0]
    off = q("""SELECT COUNT(*) FROM %s.news_articles
               WHERE COALESCE(brand_focus,'x') NOT IN ('primary','secondary')""" % S)[0][0]
    pct = lambda n: (100.0 * n / na) if na else 0
    rules = (
        "### 규칙 1 — `news_articles`는 중복을 빼고 세십시오\n\n"
        "같은 기사가 여러 매체에 재게재됩니다. `dup_of`가 대표 기사의 `id`를 가리킵니다.\n\n"
        "```sql\nWHERE dup_of IS NULL\n```\n\n"
        "안 빼면 **%s행(%.1f%%)이 과대계상**됩니다.\n\n"
        "### 규칙 2 — `brand_focus`로 거르십시오\n\n"
        "수집은 넓게 하고 판단은 나중에 하는 구조라, 관련 없는 기사도 테이블에 그대로 있습니다.\n\n"
        "```sql\nWHERE brand_focus IN ('primary','secondary')\n```\n\n"
        "안 거르면 **%s행(%.1f%%)이 섞입니다.** `incidental`은 이름만 스친 기사, "
        "`unrelated`는 동명이인·증시 스침입니다.\n\n"
        "### 규칙 3 — LLM이 쓴 문장을 사실로 쓰지 마십시오\n\n"
        "`brand_insights` `brand_country_insights` `briefings` `respond_feed` 는 "
        "모델이 생성한 **해석문**입니다. 같은 입력에 같은 출력이 나오지 않습니다.\n\n"
        "### 규칙 4 — 결측을 0으로 채우지 마십시오\n\n"
        "뉴스 RSS는 최근 30일 창만 제공하고, 그날의 랭킹은 그날만 존재합니다. "
        "지나간 구간은 **재수집이 불가능**합니다. 0으로 채우면 순위 급락·수요 증발로 오독됩니다.\n\n"
        "### 규칙 5 — 수집 당시 판정은 소급되지 않습니다\n\n"
        "`retail_rankings.is_monitored`, `trademark_filings.is_own`, "
        "`oliveyoung_rankings.brand` 는 수집 시점의 판정입니다. 나중에 브랜드를 "
        "등록해도 과거 행은 바뀌지 않습니다.\n\n"
        "### 규칙 6 — 브랜드 키는 완전 정합이 아닙니다\n\n"
        "`monitored_brands.name`(%d행)이 기준이지만 사실 테이블에 그 표에 없는 값이 "
        "남아 있습니다. 내부 조인하면 떨어집니다.\n\n%s"
        % (format(dup, ","), pct(dup), format(off, ","), pct(off),
           rows.get("monitored_brands", 0), _brand_gap(q)))

    # ── 3절 요약표 ──────────────────────────────────────────────────────
    groups, seen = [], set()
    for t in tabs:
        g = NOTES.get(t, ("", "미분류", "", "", ""))[1]
        if g not in seen:
            seen.add(g)
            groups.append(g)
    order = ["뉴스·언론", "유통·채널", "수요·관심도", "재무·공시·지식재산",
             "파생", "설정·운영"]
    groups = [g for g in order if g in seen] + [g for g in groups if g not in order]

    sm = []
    for g in groups:
        sm.append("### %s\n" % g)
        sm.append("| 테이블 | 행수 | 구분 | 갱신 | 최신 데이터 | 설명 |")
        sm.append("|---|---:|---|---|---|---|")
        for t in tabs:
            n = NOTES.get(t)
            if not n or n[1] != g:
                continue
            lc, lv = last.get(t, ("", None))
            sm.append("| `%s` | %s | %s | %s | %s | %s |"
                      % (t, format(rows[t], ","), n[0], n[2] or "—",
                         ("%s (`%s`)" % (lv, lc)) if lv else "—", n[3]))
        sm.append("")
    summary = "\n".join(sm)

    # ── 4절 테이블별 컬럼 ────────────────────────────────────────────────
    body = []
    for t in tabs:
        n = NOTES.get(t, ("미분류", "미분류", "", "", ""))
        body.append("### `%s`\n" % t)
        lc, lv = last.get(t, ("", None))
        # 설명에 이미 **…**가 들어 있어서 통째로 감싸면 굵게 표시가 깨진다.
        # 메타는 따로 한 줄로 빼고 설명은 그대로 둔다.
        body.append("%s\n" % (n[3] or "(설명 없음)"))
        body.append("`%s행` · 구분 **%s** · 갱신 %s%s\n"
                    % (format(rows[t], ","), n[0], n[2] or "—",
                       (" · 최신 %s (`%s`)" % (lv, lc)) if lv else ""))
        if n[4]:
            body.append("> %s\n" % n[4])
        body.append("| 컬럼 | 타입 | NULL | 설명 |")
        body.append("|---|---|---|---|")
        for cn, dtp, udt, nul in cols[t]:
            typ = "text[]" if dtp == "ARRAY" else dtp
            body.append("| `%s` | %s | %s | %s |"
                        % (cn, typ, "" if nul == "YES" else "NOT NULL",
                           COL.get((t, cn), "")))
        body.append("")
    se.close()

    maxtab = max(rows, key=lambda t: rows[t])
    md = (HEAD % {"asof": asof, "asof_kst": asof + dt.timedelta(hours=9),
                  "ntab": len(tabs), "size": size, "maxtab": maxtab,
                  "maxrows": format(rows[maxtab], ","),
                  "rules": rules, "summary": summary}
          + "\n".join(body)
          + TAIL % {"nopk": ", ".join(nopk) if nopk else "**없음**",
                    "arrcols": ", ".join(arr) if arr else "없음",
                    "jsoncols": ", ".join(jsn) if jsn else "**없음**"})

    io.open(out_path, "w", encoding="utf-8", newline="\n").write(md)
    print("wrote %s  (%s bytes, %d tables, %d lines)"
          % (out_path, format(len(md.encode("utf-8")), ","), len(tabs),
             md.count("\n")))
    return 0


def _brand_gap(q) -> str:
    """기준표에 없는 brand 값을 실제로 세서 표로 만든다."""
    out = ["| 테이블 | 기준표에 없는 값 | 행수 | 성격 |", "|---|---|---:|---|"]
    for t, c, why in [
        ("news_articles", "brand", "자사(`CellFusionC`)와 분류기 표기 흔들림"),
        ("retail_rankings", "brand", "**의도적** — 순위 맥락용 비모니터링 브랜드"),
        ("trademark_filings", "brand", "소수"),
        ("social_metrics", "brand", "소수"),
    ]:
        try:
            r = q("""SELECT COUNT(DISTINCT t.{c}), COUNT(*) FROM {s}.{t} t
                     LEFT JOIN {s}.monitored_brands m ON m.name = t.{c}
                     WHERE m.name IS NULL""".format(s=S, t=t, c=c))[0]
            if r[0]:
                out.append("| `%s` | %d종 | %s | %s |"
                           % (t, r[0], format(r[1], ","), why))
        except Exception:
            pass
    out.append("")
    out.append("또한 `retail_rankings`에 `TirTir`/`Tirtir` **대소문자 표기가 섞여** "
               "있습니다. 조인·집계 전 `lower(brand)`로 맞추십시오.")
    return "\n".join(out)


if __name__ == "__main__":
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    dest = sys.argv[1] if len(sys.argv) > 1 else os.path.join(
        root, "rival_intel_data_spec.md")
    sys.exit(main(dest))
