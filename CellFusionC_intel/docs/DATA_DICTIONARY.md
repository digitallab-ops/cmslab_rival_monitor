# rival_intel 데이터 사전

K-뷰티 경쟁사 모니터링 데이터베이스. **데이터를 꺼내 쓰시는 분을 위한 안내서**입니다.

- 기준일: **2026-12-16** (이전 판 2026-11-13에서 전면 갱신)
- 스키마: `rival_intel` (PostgreSQL / **AWS RDS** — 2026-11-28 Supabase에서 이관)
- 규모: 테이블 **38개 · 285 MB · 최대 테이블 24,922행**
- 모든 시간 컬럼은 `timestamptz`(UTC 저장). 운영 기준 시각은 **KST(UTC+9)** 입니다.
  DB 서버 `NOW()`는 UTC를 돌려주므로, 날짜로 자르실 때 9시간 차이를 보십시오.

> 이 문서의 모든 숫자는 2026-12-16 실측입니다. 행수는 매일 늘어납니다 —
> 비율과 "무엇을 뜻하는가"를 보시고, 절대값은 직접 세어 쓰십시오.

---

## 0. 이 데이터는 무엇을 보려고 모았나

테이블을 하나씩 읽으면 뭐가 뭔지 모릅니다. **전부 하나의 질문을 쪼갠 것**입니다 —
*경쟁 브랜드가 다음에 무엇을 할 것인가, 그 신호가 언제 처음 보이는가.*

경쟁사의 움직임은 **거의 항상 같은 순서로 흔적을 남깁니다.** 각 단계마다 다른
기관·다른 문서에 흔적이 찍히고, 그걸 각각 긁어 모은 게 이 스키마입니다.

| 단계 | 무슨 일이 일어나나 | 어디에 찍히나 | 테이블 |
|---|---|---|---|
| ① **이름 선점** | 상표를 낸다. 아직 제품은 없다 | 특허청·해외 상표청 | `trademark_filings` · `trademark_goods` |
| ② **제품 확정** | 제품명·SPF·용량이 문서로 확정된다 | 식약처 보고 | `mfds_items` |
| ③ **발표** | 보도자료가 나간다 | 언론 | `news_articles` |
| ④ **판매** | 매대·랭킹에 잡힌다 | 아마존·올리브영 | `retail_rankings` · `oliveyoung_rankings` |
| ⑤ **성과** | 수요와 실적에 나타난다 | 검색량·리뷰·공시·재무 | `google_trends` · `search_trends` · `social_metrics` · `youtube_lang` · `oliveyoung_reviews` · `dart_filings` · `competitor_financials` · `consensus_financials` · `nice_financials` · `export_stats` |

**이 순서가 이 DB의 쓸모입니다.** ①②는 ③보다 **먼저** 보입니다.
보도자료가 나오기 전에 제품명과 규격을 알 수 있다는 뜻입니다.

실제로 2026-12-16 기준, 식약처에 신고됐지만 **그 제품을 이름으로 언급한 기사가
아직 없는 제품이 101개**(25개 브랜드)였습니다. 브랜드 단위로 보면 26곳 전부
"최근 60일 신제품 기사 있음"이라 하나도 안 보입니다 — **제품 단위로 봐야 보입니다.**

### 이것 때문에 생긴 설계 결정 세 가지

브랜드를 가로질러 보려면 **같은 것을 같은 이름으로 불러야** 합니다. 그래서:

1. **판단 컬럼을 원천 옆에 같이 저장합니다.** `is_own`, `is_cosmetic`,
   `brand_focus`, `is_monitored`, `mark_match` 는 외부에서 받은 값이 아니라
   **우리가 판정해서 적은 값**입니다. 원문은 그대로 두고 판단만 덧붙입니다.
2. **넓게 긁고 나중에 거릅니다.** 수집 단계에서 버리면 왜 버렸는지 알 수 없습니다.
   그래서 관련 없는 기사도 테이블에 **그대로 들어 있습니다**(§1-②).
3. **0건과 "안 봤다"를 구분합니다.** 수집 경로가 없는 나라를 0건으로 적으면
   거짓말이 됩니다. 어느 범위를 실제로 봤는지는 각 테이블 설명에 적었습니다.

---

## 1. 읽기 전에 반드시 알아야 할 여섯 가지

이것들을 모르고 집계하면 **수치가 틀립니다.** 틀린 줄도 모릅니다.

### ① `news_articles`를 그대로 세면 28% 과대계상됩니다

기사 1건이 여러 매체에 그대로 재게재됩니다.

| 구분 | 행수 | 집계 시 |
|---|---|---|
| 대표 기사 | 17,840 | 사용 |
| `dup_of IS NOT NULL` | **7,082 (28.4%)** | **제외** |

`dup_of` 는 대표 기사의 `id` 를 가리킵니다. `is_duplicate` 도 있지만
**판정 기준은 `dup_of IS NULL`** 하나로 보십시오.

```sql
WHERE dup_of IS NULL
```

### ② `brand_focus` 로 걸러야 합니다

| `brand_focus` | 행수 | 뜻 | 분석 |
|---|---|---|---|
| `primary` | 13,421 | 그 브랜드가 기사의 주제 | **사용** |
| `secondary` | 4,937 | 비중 있게 등장 | **사용** |
| `incidental` | 3,469 | 이름만 스쳐 지나감 | 제외 |
| `unrelated` | 2,972 | 무관(동명이인·증시 스침) | 제외 |
| `NULL` | 123 | 미분류(구버전) | 제외 |

**사내 쿼리는 전부 `brand_focus IN ('primary','secondary')` 입니다.**
같은 기준을 쓰셔야 숫자가 맞습니다. 25.8%가 떨어집니다.

### ③ 원천 데이터와 LLM 생성물이 같은 DB에 있습니다

`brand_insights` · `brand_country_insights` · `briefings` · `respond_feed` 는
**LLM이 쓴 문장**입니다. 사실이 아니라 해석이고, 같은 입력에 같은 출력이 나오지
않습니다. 표의 "구분" 열에 `파생(LLM)` 으로 표시했습니다.
**사실 테이블로 쓰지 마십시오.**

### ④ 다시 수집할 수 없는 데이터가 있습니다

| 테이블 | 왜 | 지나가면 |
|---|---|---|
| `news_articles` | Google News RSS가 **최근 30일 창**만 제공 | 과거 기사 재수집 불가 |
| `retail_rankings` · `oliveyoung_rankings` | 그날의 순위는 그날만 존재 | 소급 불가 |
| `google_trends` · `search_trends` | 상대지표라 조회 시점에 따라 값이 달라짐 | 재현 불가 |

**결측 구간을 0으로 채우지 마십시오.** 순위 급락·수요 증발로 오독됩니다.

### ⑤ 수집 당시 값이라 소급되지 않는 컬럼이 있습니다

`retail_rankings.is_monitored`, `trademark_filings.is_own`,
`oliveyoung_rankings.brand` 는 **수집 시점의 판정**입니다. 나중에 브랜드를
새로 등록해도 과거 행은 안 바뀝니다. 과거 구간 집계가 현재 기준과 다를 수 있습니다.

### ⑥ 브랜드 키가 완전히 정합하지 않습니다

`monitored_brands.name` 이 기준표(67행)지만, 사실 테이블에 **그 표에 없는 값**이
남아 있습니다. 내부 조인하시면 아래가 떨어집니다.

**`news_articles`** — 11종

| 값 | 행수 | 분석대상 | 설명 |
|---|---|---|---|
| `CellFusionC` | 52 | 47 | **자사.** `is_self = true`. 경쟁사 집계에서 제외하십시오 |
| `Misha` · `Missha` · `misaha` · `Miseun` · `Miseenscene` | 8 | 7 | 분류기가 뽑은 **표기 흔들림**. 사실상 미샤 계열 |
| `구다이글로벌` · `리쥬란` · `티르티르` · `바닐라코` | 4 | 4 | **한글 표기**가 들어간 행. 영문 키와 안 붙음 |
| `Diptyque` | 1 | 1 | 모니터링 대상 아님 |

**`retail_rankings`** — 10종 (총 1,260행). `Purito` 283 · `Haruharu` 269 ·
`Laneige` 156 · `Skinfood` 155 등. 이들은 **의도적**입니다 —
순위 맥락을 보려고 비모니터링 브랜드까지 같이 긁습니다. `is_monitored = false` 로 구분하십시오.

🔴 **대소문자 불일치 1건이 남아 있습니다** — `retail_rankings` 에
`TirTir` 5행 / `Tirtir` 553행. 조인·집계 전에 `lower(brand)` 로 맞추십시오.
다른 테이블(`news_articles` 343 · `social_metrics` 567 · `mfds_items` 108 ·
`trademark_filings` 21)은 전부 `Tirtir` 로 통일돼 있습니다.

---

## 2. 테이블 분류

| 구분 | 뜻 | 꺼내 쓸 때 |
|---|---|---|
| **원천** | 외부에서 수집한 사실 | 마음껏 쓰십시오 |
| **파생(계산)** | 원천에서 코드가 계산 | 쓰셔도 되고 직접 재계산하셔도 됩니다 |
| **파생(LLM)** | LLM이 생성한 문장 | ⚠️ **사실로 쓰지 마십시오** |
| **운영메타** | 파이프라인 자체 기록 | ⚠️ 보통 불필요. 분석 가치 없음 |
| **설정** | 사람이 관리하는 기준표 | 조인용으로 필요 |

---

## 3. 전체 테이블 (38개)

갱신 주기는 KST. "최종"은 2026-12-16 기준 마지막 데이터 날짜입니다.

### 원천 — 뉴스·언론

| 테이블 | 행수 | 구분 | 증분 기준 | 갱신 | 최종 | 비고 |
|---|---|---|---|---|---|---|
| `news_articles` | 24,922 | 원천 | `collected_at` | 매일 09·17시 + 주간 풀스캔 | 12-16 | **핵심.** §1-①② 필터 필수 |
| `collection_runs` | 85,557 | 운영메타 | `run_at` | 수집마다 | 12-16 | 브랜드×국가 수집 이력. ⚠️ 적재 불필요 |
| `dedup_candidates` | 577 | 파생(계산) | `created_at` | 주간 | 12-13 | 중복 판정 후보 |

### 원천 — 유통·채널

| 테이블 | 행수 | 구분 | 증분 기준 | 갱신 | 최종 | 비고 |
|---|---|---|---|---|---|---|
| `retail_rankings` | 21,986 | 원천 | `capture_date` | 주 2회 | 12-16 | **아마존 9개국.** 비모니터링 브랜드 포함(§1-⑥) |
| `oliveyoung_rankings` | 16,053 | 원천 | `capture_date` | 매일 | 12-16 | 국내 올리브영. `is_ours` 20행이 자사 |
| `oliveyoung_reviews` | 213 | 원천 | `capture_date` | 주 1회 | 12-15 | 리뷰 감성·키워드 |
| `self_channel_products` | 59 | 원천 | `capture_date` | 매일 | 12-16 | **자사** 올영 성과 |
| `self_channel_meta` | 1 | 원천 | `capture_date` | 매일 | 12-16 | 자사 채널 메타 1행 |

### 원천 — 수요·관심도

| 테이블 | 행수 | 구분 | 증분 기준 | 갱신 | 최종 | 비고 |
|---|---|---|---|---|---|---|
| `google_trends` | 27,280 | 원천 | `fetched_at` (+`period`) | 주 3회 | 12-15 | `ratio` 는 **상대값 0~100**. 절대 검색량 아님 |
| `search_trends` | 2,124 | 원천 | `fetched_at` (+`period`) | 주 1회 | 12-13 | 네이버 검색 트렌드. 역시 상대값 |
| `social_metrics` | 20,972 | 원천 | `captured_date` | 매일 | 12-16 | **전량 YouTube**(platform 단일값) |
| `youtube_lang` | 5,027 | 원천 | `fetched_at` (+`captured_date`) | 매일 | 12-16 | 언어권별 조회수·대표영상 |

### 원천 — 재무·공시·지식재산

| 테이블 | 행수 | 구분 | 증분 기준 | 갱신 | 최종 | 비고 |
|---|---|---|---|---|---|---|
| `nice_financials` | 46,719 | 원천 | `loaded_at` (+`year`) | **연 1회** | 08-20 | NICE 재무. **long 포맷**. 오래된 게 정상 |
| `nice_company_brands` | 7,222 | 설정 | (없음) | 수동 | — | 기업↔브랜드 매핑 |
| `dart_filings` | 69 | 원천 | `fetched_at` (+`rcept_dt`) | **매일** | 12-15 | 🆕 DART 공시 원문 |
| `competitor_financials` | 182 | 원천 | `fetched_at` (+`bsns_year`) | 월 2회 | 12-03 | DART 재무 수치 |
| `consensus_financials` | 109 | 원천 | `fetched_at` | 주간 | 12-02 | 증권사 컨센서스. `is_estimate` 로 확정/추정 구분 |
| `export_stats` | 3,434 | 원천 | `fetched_at` (+`period`) | 월 1회 | 12-02 | 수출 통계. **발표 자체가 2개월 지연** |
| `trademark_filings` | 2,028 | 원천 | `fetched_at` (+`app_date`) | 월 1회(해외) · 주 1회(국내) | 12-10 | §4 상세 |
| `trademark_goods` | 29,836 | 원천 | `fetched_at` | 일간 백필 | 12-13 | 국내 출원의 **지정상품** 원문 |
| `brand_applicants` | 87 | 설정 | (없음) | 수시 | — | 브랜드↔출원인 법인명 |
| `mfds_items` | 1,074 | 원천 | `fetched_at` (+`report_date`) | **매일 07:00** | 12-15 | 🆕 §4 상세. **가장 이른 제품 신호** |

### 파생 — 계산 결과

| 테이블 | 행수 | 구분 | 증분 기준 | 갱신 | 최종 | 비고 |
|---|---|---|---|---|---|---|
| `brand_score_history` | 811 | 파생(계산) | `capture_date` | 주간 | 12-14 | 종합 점수 스냅샷 |
| `watch_items` | 137 | 파생(계산) | `scored_at` | 매일 | 12-15 | 적중표 — 브리핑이 짚은 것과 채점 |
| `product_ingredients` | 67 | 파생(계산) | `updated_at` | 수시 | 12-14 | 전성분 분석 |
| `device_watch_log` | 3 | 파생(계산) | `first_seen` | 수시 | — | 디바이스 세그먼트 로그 |

### 파생 — LLM 생성물 ⚠️ 사실 데이터 아님

| 테이블 | 행수 | 구분 | 증분 기준 | 최종 | 비고 |
|---|---|---|---|---|---|
| `brand_insights` | 6,022 | 파생(LLM) | `generated_at` | 12-16 | 브랜드×기간 요약문 **캐시** |
| `brand_country_insights` | 69 | 파생(LLM) | `generated_at` | — | 사실상 미사용 |
| `briefings` | 198 | 파생(LLM) | `generated_at` | 12-15 | 일간·주간 브리핑 본문 |
| `respond_feed` | 20 | 파생(LLM) | `created_at` | 12-15 | 대응 제안 |

### 설정 · 운영메타

| 테이블 | 행수 | 구분 | 비고 |
|---|---|---|---|
| `monitored_brands` | 67 | **설정** | **조인 기준표.** §4 상세 |
| `value_mappings` | 11 | 설정 | 국가·권역·동의어 단일 출처 |
| `brand_candidates` | 88 | 운영메타 | 신흥 브랜드 후보(승인 대기) |
| `job_runs` | 993 | 운영메타 | 스케줄러 실행 이력 |
| `high_alert_log` | 602 | 운영메타 | 알림 발송 이력 |
| `api_quota` | 2 | 운영메타 | 외부 API 사용량 카운터 |
| `bot_conversations` | 20 | 운영메타 | Slack 봇 대화 ⚠️ **개인정보** |
| `bot_user_memory` | 3 | 운영메타 | Slack 봇 장기기억 ⚠️ **개인정보** |

🔴 `bot_conversations` · `bot_user_memory` 는 **직원 개인 대화**입니다.
분석에 쓰지 마시고, 공유 범위를 넓히지 마십시오.

---

## 4. 핵심 테이블 상세

### `news_articles` — 기사 원본 (24,922행 / 171 MB)

기본키 `id`. 중복 방지 키 `url_hash`.

**판단 컬럼** (우리가 붙인 값 — 외부에서 받은 게 아닙니다)

| 컬럼 | 값 | 설명 |
|---|---|---|
| `brand_focus` | primary/secondary/incidental/unrelated | **필수 필터**(§1-②) |
| `importance` | low 9,922 · medium 7,946 · high 7,054 | 중요도 |
| `evidence_level` | editorial 16,437 · official 3,249 · rehash 622 · pr 568 · NULL 4,046 | 근거 강도. `official` = 공시·보도자료 원문 |
| `activity_type` | 기타 7,177 · 실적_공시 3,907 · **신제품_런칭 3,824** · 브랜드_마케팅 2,686 · 유통_채널 2,455 · 신시장_진출 2,001 · 가격_프로모션 1,197 · 인플루언서_협업 1,014 · 투자_BD 661 | 활동 유형 |
| `is_self` | true 52 | **자사(CellFusionC)** 기사 |
| `is_duplicate` / `dup_of` | — | §1-① |

**본문 계열 NULL 비율**

| 컬럼 | NULL | 컬럼 | NULL |
|---|---|---|---|
| `title` | 0.0% | `details` | 0.0% |
| `title_ko` | 1.8% | `article_body` | 16.6% |
| `article_body_ko` | 33.8% | `sentiment` | 22.7% |

**부분적으로만 채워집니다 — 필수 필드로 두지 마십시오**

| 컬럼 | NULL | 컬럼 | NULL |
|---|---|---|---|
| `note` | 99.9% | `price_info` | 92.1% |
| `city` | 90.4% | `key_ingredients` | 88.2% |
| `embedding` | 77.8% | `product_name` | 76.7% |
| `channel` | 71.9% | `source_country` | 5.0% |

**옮기지 않기를 권합니다**

- `embedding` — 중복 판정용 벡터. 분석 가치 없고 용량만 큽니다
- `strategic_score` — **폐기 예정.** 산식이 신뢰되지 않아 사내에서도 사용 중단

### `mfds_items` — 식약처 기능성화장품 보고품목 (1,074행) 🆕

**이 DB에서 가장 이른 제품 신호입니다.** 식약처에 품목을 보고하면
제품명·SPF·PA가 문서로 확정된 것이고, 보도자료보다 앞섭니다.

| 컬럼 | 설명 |
|---|---|
| `brand` | 귀속 브랜드. **회사 매칭 + 제품명에 한글 브랜드명이 둘 다 맞을 때만** 붙입니다 |
| `item_key` | 중복 방지 키. 🔴 **이 API에는 품목 고유 ID가 없어서** 제품명+신고일+업체번호의 해시로 만들었습니다 |
| `item_name` | 신고된 제품명 원문. **전부 공백 없는 한글 음차**입니다 ("AHC"→"에이에이치씨…") |
| `product_key` | 색상·호수 꼬리를 뗀 **제품 단위 키**. 식약처는 색조를 하나하나 따로 신고합니다 — 티르티르 쿠션 한 제품이 37건으로 잡힙니다 |
| `entp_name` / `manuf_name` | 신고 업체 / 제조사 |
| `report_date` | 신고일 |
| `report_flag` | 제조/수입 구분 (현재 전량 `제조`) |
| `spf` / `pa` | 자외선차단 규격. **`pa` 는 '+' 개수를 숫자 문자열로** 들고 있습니다 (`4` → `PA++++`) |
| `matched_on` | 제품명에서 실제로 걸린 브랜드 표기 |

**제품 수를 세실 때는 `COUNT(DISTINCT (brand, product_key))`** 를 쓰십시오.
행을 그대로 세면 색상 많은 브랜드가 항상 1등이 됩니다 (1,074행 → 제품 900개).

⚠️ **커버리지 한계** — 식약처 제품명이 전부 한글 음차라, 한글 별칭이 등록되지 않은
영문 브랜드는 **0건으로 남습니다.** 현재 34개 브랜드만 잡혀 있습니다. 0건을
"신고 안 했다"로 읽지 마십시오.

### `trademark_filings` — 상표 출원 (2,028행)

| country | is_own | is_cosmetic | mark_match | 행수 |
|---|---|---|---|---|
| KR | ✔ | ✔ | | 613 |
| KR | ✔ | | | 606 |
| US | | ✔ | | 368 |
| US | ✔ | ✔ | | **176** |
| JP | ✔ | ✔ | **✔** | **144** |
| JP | | ✔ | | 117 |
| JP | ✔ | ✔ | | 4 |

| 컬럼 | 설명 |
|---|---|
| `is_own` | **자사 출원인가.** 출원인 법인명이 그 브랜드 운영사와 맞는지로 판정 |
| `is_cosmetic` | 화장품류(3류 등) 출원인가 |
| `mark_match` | 🔴 **출원인 칸이 비어서 상표명으로 추정한 건.** 확인이 아니라 추정입니다 |

🔴 **일본 건은 출원인 칸이 거의 비어 옵니다** — 265건 중 **248건**(미국은 544건 중 3건).
그래서 출원인이 없을 때만 "상표명이 브랜드 이름으로 시작하는가"로 대신 봅니다.
**일본 자사 148건 중 144건이 이 추정**입니다. 확인된 건과 섞어 세지 마십시오.

🔴 **국가 범위** — 이 API는 **미국·일본만** 제공합니다.
유럽·중국·동남아는 0건이 아니라 **수집 경로가 없습니다.** 0건으로 적으면 거짓말이 됩니다.

**국내(KR)와 해외는 성격이 다릅니다.** 국내 출원은 "무엇을 만들려는가",
해외 출원은 "어디로 가려는가"입니다. 섞으면 '해외 진출 건수'가 부풀어 오릅니다.
해외만 보시려면 `country <> 'KR'` 로 거르십시오.

**날짜는 `COALESCE(app_date, reg_date)`** 를 쓰십시오. 일본 건은 출원일이 자주 비어
있어 `app_date` 만 보면 통째로 떨어집니다.

### `monitored_brands` — 브랜드 기준표 (67행)

`name`(PK) · `tier`(1=일별 수집, 2=주간) · `ko_names` · `is_active` ·
`momentum_score` · `segment`.

| segment | 활성 | 뜻 |
|---|---|---|
| `skincare` | 46 (+비활성 1) | 스킨케어 경쟁사 |
| `device` | 9 | 뷰티 디바이스 |
| `global` | 6 | 글로벌 대형 |
| `both` | 5 | 스킨케어+디바이스 |

🔴 `ko_names` 는 **Postgres 배열 `text[]`** 입니다. 이 DB에서 **배열 타입은 이 컬럼
하나뿐**이고, 일부 ETL 도구가 처리하지 못합니다. 필요하면 `unnest()` 로 펴십시오.
JSON 컬럼은 하나도 없습니다.

### `retail_rankings` — 해외 리테일 랭킹 (21,986행)

현재 **전량 아마존**입니다. 9개국: US 11,954 · DE 1,919 · AU 1,819 · ES 1,658 ·
AE 1,244 · IT 1,218 · FR 910 · GB 889 · JP 375.

| 컬럼 | 설명 |
|---|---|
| `is_monitored` | **false 1,260행은 모니터링 대상 외 브랜드**입니다. 순위 맥락 확보용으로 일부러 같이 긁습니다. 집계 시 거르십시오 |
| `is_core` | 핵심 카테고리 여부 (true 2,108행) |
| `product_name` | **현지어 원문**입니다(영어·일본어). 한글 제품명과 직접 매칭되지 않습니다 |

### `nice_financials` — 기업 재무 (46,719행)

`industry_code` · `industry_name` · `company` · `metric` · `year` · `amount` ·
`rank` · `is_cosmetic`.

**long 포맷**(metric별 1행)입니다. wide로 보시려면 `metric` 을 피벗하십시오.
연 1회 갱신이라 `loaded_at` 이 오래된 것은 **정상**입니다.
비상장 포함 7,222개사이며 브랜드 매칭은 `nice_company_brands` 로 조인합니다.

---

## 5. 증분 적재 기준

전체를 매번 읽지 마십시오 — `news_articles` 하나가 171 MB입니다.
**초기 1회는 덤프로 받으시길 권합니다.**

| 테이블 | 증분 기준 컬럼 |
|---|---|
| `news_articles` | `collected_at` |
| `retail_rankings` · `oliveyoung_rankings` · `oliveyoung_reviews` · `self_channel_*` · `brand_score_history` | `capture_date` |
| `social_metrics` | `captured_date` |
| `youtube_lang` · `google_trends` · `search_trends` · `export_stats` · `trademark_filings` · `trademark_goods` · `mfds_items` · `dart_filings` · `competitor_financials` · `consensus_financials` | `fetched_at` |
| `brand_insights` · `brand_country_insights` · `briefings` | `generated_at` |
| `nice_financials` | `loaded_at` |
| `collection_runs` | `run_at` |
| `job_runs` | `ran_at` |

🔴 **`fetched_at` 과 "그 데이터의 날짜"는 다릅니다.** `mfds_items.report_date`,
`trademark_filings.app_date`, `export_stats.period` 는 **과거 날짜가 나중에 들어옵니다.**
증분은 `fetched_at` 으로 긁고, 분석은 업무 날짜 컬럼으로 하십시오.

⚠️ **`news_articles` 는 분류 결과가 나중에 갱신됩니다.** `collected_at` 증분만으로는
이미 적재한 행의 `brand_focus`·`dup_of` 변경을 놓칩니다.
**주 1회 최근 30일 구간을 재적재**하시면 안전합니다.

---

## 6. 접속

| 항목 | 값 |
|---|---|
| 엔진 | PostgreSQL (**AWS RDS**, ap-northeast-2) |
| 데이터베이스 | `rival_intel` |
| 스키마 | `rival_intel` |
| 포트 | 5432 |
| SSL | 권장 |
| 호스트·계정·비밀번호 | **별도 전달** (문서·메일·Slack에 적지 않습니다) |

> 2026-11-28 Supabase에서 이관했습니다. 이전 판 문서에 있던
> **Supabase 풀러 주소·6543 포트 주의사항은 더 이상 해당 없습니다.**
> 사내 수집은 **로컬 스케줄러 단독**으로 돌고, 웹 서버는 조회 전용입니다.

---

## 7. 알려진 문제 (2026-12-16 기준)

### 🔴 `mfds_items` — 2026-12-16에 수집기 버그를 고쳤습니다

12-15까지 수집된 데이터는 **브랜드당 1건만 남아 있었습니다.** API 응답에 없는
필드(`COSMETIC_REPORT_SEQ`)를 키로 읽어 1,074건이 34행으로 덮어써졌습니다.
12-16에 자연키로 바꿔 **1,074행 전량 재수집**했습니다.
**12-16 이전에 이 테이블을 복제하셨다면 다시 받으십시오.**

### ⚠️ `trademark_goods` — 국내 백필 진행 중

외부 API 일일 한도 때문에 조금씩 전진합니다. 국내 상표 지정상품은
**아직 불완전**하다고 보십시오.

### ⚠️ `trademark_filings` — 출원인 정리 미완

별칭 4건·개인 명의 2건이 미정리 상태입니다. `is_own` 판정이 일부 브랜드에서
보수적으로(실제보다 적게) 나올 수 있습니다.

### ⚠️ `retail_rankings` — 브랜드 표기 대소문자 1건

`TirTir` 5행 (§1-⑥). `lower(brand)` 로 맞추십시오.

### 정상이지만 오래되어 보이는 것

**고장이 아닙니다.** 원래 주기가 깁니다.

| 테이블 | 최종 | 주기 |
|---|---|---|
| `nice_financials` | 08-20 | 연 1회 |
| `export_stats` | 12-02 | 월 1회 + 통계 발표 자체가 2개월 지연 |
| `consensus_financials` | 12-02 | 주간이지만 공시 없으면 갱신 없음 |
| `competitor_financials` | 12-03 | 월 2회 |
| `brand_country_insights` | — | 기능 미사용 |

---

## 8. 스키마 상태 점검 (2026-12-16 실측)

| 항목 | 결과 |
|---|---|
| 테이블 수 | 38 (11-13 대비 `mfds_items` · `dart_filings` 추가) |
| 기본키 없는 테이블 | **없음** |
| 시간 컬럼 타입 | 전부 `timestamptz` / `date` |
| 배열 컬럼 | `monitored_brands.ko_names` **1개뿐** |
| JSON 컬럼 | **없음** |
| `news_articles` URL 중복 | 0건 (`url_hash` 유니크) |
| 전체 크기 | 285 MB |

---

## 9. 자주 쓰는 쿼리 모양

꺼내 쓰실 때 이 세 줄만 기억하시면 큰 실수는 안 납니다.

```sql
-- ① 기사 집계의 기본형 — 중복 제거 + 관련성 필터 + 자사 제외
SELECT brand, activity_type, COUNT(*)
FROM rival_intel.news_articles
WHERE dup_of IS NULL
  AND brand_focus IN ('primary','secondary')
  AND NOT COALESCE(is_self, false)
  AND published_date >= CURRENT_DATE - 30
GROUP BY 1, 2;

-- ② 해외 상표 = 진출 신호 (국내 제외, 추정 건 구분)
SELECT brand, country,
       COUNT(*)                                    AS 전체,
       COUNT(*) FILTER (WHERE NOT mark_match)      AS 확인,
       COUNT(*) FILTER (WHERE mark_match)          AS 추정
FROM rival_intel.trademark_filings
WHERE is_own AND is_cosmetic AND country <> 'KR'
  AND COALESCE(app_date, reg_date) IS NOT NULL
GROUP BY 1, 2;

-- ③ 식약처 제품 수 — 행이 아니라 제품을 센다
SELECT brand, COUNT(DISTINCT product_key) AS 제품, COUNT(*) AS 신고행
FROM rival_intel.mfds_items
WHERE report_date >= CURRENT_DATE - 60
GROUP BY 1 ORDER BY 2 DESC;
```

---

**이 문서가 틀렸거나 비어 있으면 알려주십시오.** 숫자는 전부 실측이고,
틀린 채로 두면 그걸 믿고 만든 것까지 같이 틀립니다.
