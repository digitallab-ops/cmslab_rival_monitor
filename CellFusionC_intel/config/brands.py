"""
모니터링 대상 브랜드 및 국가 설정
"""

# Tier 1: 매일 수집
# 티어는 monitored_brands 테이블에서 momentum 기반으로 자동 승급/강등됨.
# 아래 목록은 DB 미시드/장애 시 fallback 시드값.
TIER1_BRANDS = [
    "Anua",
    "Mediheal",
    "Dalba",
    "Beauty of Joseon",  # 조선미녀 — 글로벌 바이럴 급성장
    "Skin1004",          # 스킨1004 — 세포라 입점, 마다가스카르 센텔라
    "Dr.Jart+",          # 닥터자르트 — 에스티로더 인수, 미주 강세
    "Torriden",          # 토리든 — 일본·미국 인플루언서 성장
    "Medicube",          # 메디큐브(APR) — 미국 아마존 뷰티 상위·에이지알 디바이스
    "Biodance",          # 바이오던스 — 아마존 8개국 1위(콜라겐 마스크)
    "COSRX",             # 코스알엑스 — 아마존 4개국 상위, 스네일 뮤신
    "Dr.G",              # 닥터지 — 고운세상코스메틱, 더마. 올리브영 1위권
    "Manyo",             # 마녀공장 — 상장(KOSDAQ 439090)
]

# Tier 2: 주 1회 수집
TIER2_BRANDS = [
    "Make Prem",         # 메이크프렘 — 선케어(국내). 2026-09-30 등록
    "S.NATURE",          # 에스네이처 — 선케어·스킨케어(국내)
    "Lagom",             # 라곰 — 클렌징(국내)
    "Blanc Nature",      # 블랑네이처 — 스킨케어·클렌징(국내)
    "Objet",             # 오브제 — 선스틱(국내). 상장사 "오브젠"과 무관
    "Cos de Baha",       # 코스드바하 — 소규모, momentum 승급 시 T1
    "By Wishtrend",      # 바이위시트렌드 — 소규모, momentum 승급 시 T1
    "Roundlab",          # 라운드랩
    "Centellian24",      # 센텔리안24
    "VT Cosmetics",      # 브이티
    "Numbuzin",          # 넘버즈인
    "b.plain",           # 비플레인
    "Goodal",            # 구달
    "Abib",              # 아비브
    "Rejuran",           # 리쥬란
    "Mixsoon",           # 믹순
    "Aestura",           # 에스트라
    "Zeroid",            # 제로이드
    "Celimax",           # 셀리맥스

    # ── 타겟 브랜드 리스트(261023 Jamie) 반영 — 네이버/올영 지표 기준 ──
    "AHC",                # AHC
    "Innisfree",          # 이니스프리
    "Banila Co",          # 바닐라코
    "Wellage",            # 웰라쥬
    "Pation",             # 파티온
    "Sikmulnara",         # 식물나라
    "Isoi",               # 아이소이
    "Marcique",           # 마르시끄
    "Ilso",               # 일소
    "Isntree",            # 이즈앤트리
    "Eum",                # 이옴
    "Banobagi",           # 바노바기
    "Manyo Menokin",      # 메노킨
    "Haveblue",           # 헤브블루
    # ── 뷰티 디바이스(타사 디바이스 PRM 261103) — 자사 디바이스 사업 시작에 따라 ──
    #    TV홈쇼핑·라이브커머스가 주전장이라 지금은 뉴스·검색만 잡힌다.
    "Thome",              # 톰더글로우
    "Quadcera",           # 쿼드쎄라
    "GlowM",              # 글로우엠
    "EOA",                # EOA
    "LG Pra.L",           # LG프라엘
    "Mamicare",           # 마미케어
    "Viewandi",           # 뷰앤디
    # 추가 요청 261109 — 등록 전 실제 디바이스 라인업을 확인했다.
    "Scederm",            # 스케덤(클래시스 홈케어) — 고주파 '볼리움' 59.9만원
    "Make On",            # 메이크온(아모레퍼시픽 디바이스 브랜드) — 온페이스 LED마스크 등 3종
]

ALL_BRANDS = TIER1_BRANDS + TIER2_BRANDS


def canonical_brand(name: str) -> "str | None":
    """외부 사이트가 쓴 브랜드 표기를 우리 등록명으로 되돌린다.

    아마존은 같은 브랜드를 'TirTir'로, 우리는 'Tirtir'로 적는다. 대소문자·공백·
    점·하이픈만 다른 표기를 단순 문자열 비교로 넘기면 등록된 브랜드가 '미등록'으로
    기록된다(실제로 TirTir 199행이 그렇게 샜다). 못 찾으면 None.

    **한글 표기도 받는다** — 올리브영은 '아누아'·'메디큐브'처럼 한글로만 적는데
    예전엔 영문 키만 들고 있어서 등록 브랜드의 한글명 40개가 전부 None으로
    떨어졌다. 그 결과 올리브영 랭킹 96행(바이오던스 3위·루온셀 2위·메디큐브
    6위 등)이 '미등록'으로 새고 있었다.

    자사(셀퓨전씨)도 되돌려준다. 다만 경쟁사 집계에 섞으면 안 되므로
    모니터링 여부는 is_monitored_brand()로 따로 판정할 것.
    """
    k = _brand_key(name)
    return _BRAND_BY_KEY.get(k) if k else None


def _brand_key(name: str) -> str:
    return "".join(c for c in (name or "").lower() if c.isalnum())


_BRAND_BY_KEY = {_brand_key(b): b for b in ALL_BRANDS}

# 자사(씨엠에스랩 대표 브랜드) — 경쟁사 집계와 분리하는 기준선(baseline).
# 경쟁사 목록(ALL_BRANDS)엔 넣지 않고, 전용 수집 잡 + is_self 플래그로 분리한다.
SELF_BRANDS = ["CellFusionC"]


def is_monitored_brand(name: str) -> bool:
    """경쟁사 모니터링 대상인가. 자사는 제외한다(집계가 섞이면 안 된다)."""
    c = canonical_brand(name)
    return bool(c) and c not in SELF_BRANDS


def is_self_brand(name: str) -> bool:
    """자사(셀퓨전씨) 표기인가 — 한글·영문 모두."""
    return canonical_brand(name) in SELF_BRANDS

# Tier 1 국가: 매일 수집 (K-뷰티 핵심 시장)
# IN·PH 승격(2026-08): 영어권 대형 K-뷰티 시장인데 주간(1회)이라 수집량 과소 → 매일로.
TIER1_COUNTRIES = ["US", "PL", "JP", "TH", "SG", "CN", "KR", "GB", "CA", "AU",
                   "ID", "MY", "VN", "IN", "PH"]

# Tier 2 국가: 주 1회 수집 (확장 시장 + 가이드 신규 권역 — 비용 위해 주간 티어)
# 참고: 주간 풀스캔은 COUNTRIES 전체를 돌므로 이 목록은 문서/분류용(코드 게이팅은 TIER1만 사용).
TIER2_COUNTRIES = ["DE", "FR", "IT", "AE", "SA", "BR", "MX", "ZA",
                   "RU", "KZ", "UZ", "BY"]  # 러시아·CIS(러시아어권)

# 국가별 언어 코드 + Google News 파라미터 (신규 로케일은 실제 수집 검증 완료)
COUNTRIES = {
    "US": {"hl": "en", "gl": "US", "ceid": "US:en", "name": "미국"},
    "PL": {"hl": "pl", "gl": "PL", "ceid": "PL:pl", "name": "폴란드"},
    "JP": {"hl": "ja", "gl": "JP", "ceid": "JP:ja", "name": "일본"},
    "CN": {"hl": "zh-CN", "gl": "CN", "ceid": "CN:zh-Hans", "name": "중국"},
    "TH": {"hl": "th", "gl": "TH", "ceid": "TH:th", "name": "태국"},
    "SG": {"hl": "en", "gl": "SG", "ceid": "SG:en", "name": "싱가포르"},
    "GB": {"hl": "en", "gl": "GB", "ceid": "GB:en", "name": "영국"},
    "CA": {"hl": "en", "gl": "CA", "ceid": "CA:en", "name": "캐나다"},
    "AU": {"hl": "en", "gl": "AU", "ceid": "AU:en", "name": "호주"},
    "DE": {"hl": "de", "gl": "DE", "ceid": "DE:de", "name": "독일"},
    "FR": {"hl": "fr", "gl": "FR", "ceid": "FR:fr", "name": "프랑스"},
    "ID": {"hl": "id", "gl": "ID", "ceid": "ID:id", "name": "인도네시아"},
    "MY": {"hl": "ms", "gl": "MY", "ceid": "MY:ms", "name": "말레이시아"},
    "VN": {"hl": "vi", "gl": "VN", "ceid": "VN:vi", "name": "베트남"},
    "KR": {"hl": "ko", "gl": "KR", "ceid": "KR:ko", "name": "한국"},
    # ── 가이드 신규 권역 ──────────────────────────────────────
    "IT": {"hl": "it",     "gl": "IT", "ceid": "IT:it",     "name": "이탈리아"},
    "AE": {"hl": "en",     "gl": "AE", "ceid": "AE:en",     "name": "UAE"},
    "SA": {"hl": "ar",     "gl": "SA", "ceid": "SA:ar",     "name": "사우디"},
    "BR": {"hl": "pt-BR",  "gl": "BR", "ceid": "BR:pt-419", "name": "브라질"},
    "MX": {"hl": "es-419", "gl": "MX", "ceid": "MX:es-419", "name": "멕시코"},
    "IN": {"hl": "en",     "gl": "IN", "ceid": "IN:en",     "name": "인도"},
    "PH": {"hl": "en",     "gl": "PH", "ceid": "PH:en",     "name": "필리핀"},
    "ZA": {"hl": "en",     "gl": "ZA", "ceid": "ZA:en",     "name": "남아공"},
    # ── 러시아·CIS (러시아어권) ──────────────────────────────
    "RU": {"hl": "ru",     "gl": "RU", "ceid": "RU:ru",     "name": "러시아"},
    "KZ": {"hl": "ru",     "gl": "KZ", "ceid": "KZ:ru",     "name": "카자흐스탄"},
    "UZ": {"hl": "ru",     "gl": "UZ", "ceid": "UZ:ru",     "name": "우즈베키스탄"},
    "BY": {"hl": "ru",     "gl": "BY", "ceid": "BY:ru",     "name": "벨라루스"},
}

# 국가 → 권역. 표는 config/vocab.py 한 곳에 있다 — 여기 있던 25개짜리 사본은
# 데이터에 나온 67종 중 42종을 몰라서 277건(5.0%)을 브리핑 '기타'로 흘렸다.
# 새로 쓰는 코드는 vocab.country_region()을 부를 것(동의어·DB 정본까지 반영된다).
from config.vocab import COUNTRY_REGION as REGION_MAP  # noqa: E402  (하위호환용 별칭)

# 현지어 활동 키워드 (google_rss 주간 심층수집에서 브랜드명과 결합 → 현지 기사 recall↑)
LOCALE_KEYWORDS = {
    "BR": ["cosméticos coreanos", "marca coreana", "lançamento", "chega ao Brasil"],
    "MX": ["cosmética coreana", "lanzamiento", "llega a México", "distribuidor"],
    "PL": ["kosmetyki koreańskie", "koreańska marka", "debiut", "wchodzi do Polski"],
    "AE": ["Korean beauty", "K-beauty launch", "market entry"],
    "SA": ["مستحضرات التجميل الكورية", "علامة كورية", "إطلاق", "دخول السوق"],
    "ID": ["skincare Korea", "brand Korea", "resmi hadir", "masuk Indonesia"],
    "TH": ["เครื่องสำอางเกาหลี", "สกินแคร์เกาหลี", "เปิดตัว", "เข้าไทย"],
    "VN": ["mỹ phẩm Hàn Quốc", "thương hiệu Hàn Quốc", "ra mắt", "chính thức có mặt"],
    "IT": ["cosmetici coreani", "skincare coreana", "lancio", "arriva in Italia"],
    # ── 공백 보강(2026-08): 매일 Tier1인데 현지어 쿼리가 없던 비영어권 + 승격시장 ──
    "CN": ["韩国化妆品", "韩国护肤", "韩妆品牌", "上市", "进入中国市场"],
    "MY": ["kosmetik Korea", "jenama Korea", "penjagaan kulit Korea", "dilancarkan", "masuk Malaysia"],
    "DE": ["koreanische Kosmetik", "K-Beauty", "koreanische Marke", "Markteinführung", "kommt nach Deutschland"],
    "FR": ["cosmétiques coréens", "marque coréenne", "K-beauté", "lancement", "arrive en France"],
    "JP": ["韓国コスメ", "韓国スキンケア", "韓国ブランド", "新発売", "日本上陸"],
    # 영어권이지만 'K-beauty'·현지어 부스터로 recall↑ (인도=힌디 일부, 필리핀=따갈로그 일부)
    "IN": ["Korean beauty", "K-beauty", "Korean skincare", "कोरियाई ब्यूटी", "launches in India"],
    "PH": ["Korean beauty", "K-beauty", "Korean skincare", "kosmetiko Korea", "now in the Philippines"],
    # 러시아·CIS — 러시아어 공통(카자흐·우즈벡·벨라루스도 러시아어 매체 다수)
    "RU": ["корейская косметика", "корейский бренд", "запуск", "выходит на рынок", "уходовая косметика"],
    "KZ": ["корейская косметика", "корейский бренд", "Казахстан", "Golden Apple", "запуск"],
    "UZ": ["корейская косметика", "корейский бренд", "Узбекистан", "Uzum", "запуск"],
    "BY": ["корейская косметика", "корейский бренд", "Беларусь", "запуск", "открытие магазина"],
}

# 자사(셀퓨전씨) 카테고리 × 경쟁 활동 "대결 뷰" — 우리 카테고리 → 경쟁기사 매칭 키워드
# (제품명+details+제목에서 매칭. Cafe24 카탈로그 카테고리와 정렬. 선케어=우리 간판)
OUR_CATEGORIES = ["선케어", "크림", "앰플/세럼", "마스크팩", "클렌징", "토너", "비비/쿠션"]
CATEGORY_KEYWORDS = {
    "선케어":    ["선크림", "선스크린", "썬스크린", "선스틱", "자외선", "톤업", "sunscreen", "sun stick", "spf", "uv", "suncare"],
    "크림":      ["크림", "수분크림", "아이크림", "cream", "moisturizer"],
    "앰플/세럼":  ["앰플", "세럼", "부스터", "ampoule", "serum", "pdrn", "펩타이드", "peptide", "essence", "에센스"],
    "마스크팩":   ["마스크팩", "마스크", "시트마스크", "sheet mask", "mask pack", "패드", "pad"],
    "클렌징":    ["클렌징", "클렌저", "클렌징폼", "클렌징오일", "cleansing", "cleanser", "foam", "미셀라"],
    "토너":      ["토너", "toner", "토닝패드", "toner pad"],
    "비비/쿠션":  ["비비", "쿠션", "bb크림", "bb cream", "cushion", "선베이스"],
}

# 활동 유형 분류 기준
ACTIVITY_TYPES = [
    "신시장_진출",      # 신규 국가 공식 진출, 현지 미디어 최초 등장
    "유통_채널",        # Sephora, Amazon, 올리브영 글로벌 등 채널 입점
    "신제품_런칭",      # 신규 성분/포뮬라 제품 및 카테고리 확장
    "인플루언서_협업",  # KOL, 유튜버, TikTok 바이럴 캠페인
    "투자_BD",          # 투자 유치, 해외 법인 설립, 유통 파트너십, 채용
    "브랜드_마케팅",    # 포지셔닝 변경, 팝업/전시회, PR·광고, 콜라보, 브랜드 스토리
    "실적_공시",        # 매출·실적 공시, 수상·인증·랭킹, 규제·법적, 경영진 인사
    # 2026-11-11 추가 — 분류 프롬프트와 ACTIVITY_GROUPS에는 처음부터 있었는데
    # 이 목록에만 빠져 있었다(736건). 파수꾼이 어쩔 수 없이 제 목록을 따로
    # 들고 있었다 — 사전이 두 벌이 되는 전형적인 경로라 여기로 합친다.
    "가격_프로모션",    # 가격 인하·인상, 할인·세일·번들, 리테일러 프로모션
    "기타",
]

# 활동유형 4대분류 (전 탭 공통 — 브리핑·경쟁사·기록·슬랙 동일 적용).
# 9개 나열형은 위계가 없어 '기타'로 몰려 보임 → 4개 대분류로 묶어 스캔성 개선.
ACTIVITY_GROUPS = {
    "제품":     ["신제품_런칭"],
    "마케팅":   ["인플루언서_협업", "브랜드_마케팅", "가격_프로모션"],
    "채널":     ["유통_채널", "신시장_진출"],
    "투자·BD":  ["투자_BD"],
}
ACTIVITY_GROUP_ORDER = ["제품", "마케팅", "채널", "투자·BD", "기타"]
ACTIVITY_GROUP_OF = {t: g for g, ts in ACTIVITY_GROUPS.items() for t in ts}
# 실적_공시 = 분석·표시에서 제외(적재만). 그 외 미매핑 유형은 '기타'로.
STORE_ONLY_ACTS = {"실적_공시"}


def activity_group(activity_type: str) -> str:
    """활동유형(세부 9종) → 4대분류. 실적_공시는 STORE_ONLY(표시 제외 판정은 호출측),
    미매핑은 '기타'."""
    return ACTIVITY_GROUP_OF.get(activity_type, "기타")

# 브랜드별 검색 보조 키워드 (오탐 방지용)
BRAND_CONTEXT_KEYWORDS = {
    "Anua": ["beauty", "skincare", "K-beauty", "Korean"],
    "Mediheal": ["mask", "skincare", "Korean"],
    "Cos de Baha": ["skincare", "Korean", "beauty"],
    "Roundlab": ["skincare", "Korean", "beauty"],
    "Skin1004": ["skincare", "Madagascar", "beauty"],
    "Dr.Jart+": ["skincare", "beauty", "Korean"],
}

# 장업신문 등 한국어 미디어 검색용 브랜드 한국명
BRAND_KO_NAMES: dict[str, list[str]] = {
    "Anua":             ["아누아"],
    "Mediheal":         ["메디힐"],
    "Cos de Baha":      ["코스드바하"],
    "By Wishtrend":     ["바이위시트렌드"],
    "Dalba":            ["달바"],
    "Dr.Jart+":         ["닥터자르트"],
    "Skin1004":         ["스킨1004"],
    "Roundlab":         ["라운드랩"],
    "Centellian24":     ["센텔리안24"],
    "VT Cosmetics":     ["브이티", "VT코스메틱", "브이티코스메틱", "VT"],
    "Numbuzin":         ["넘버즈인"],
    "b.plain":          ["비플레인"],
    "Goodal":           ["구달"],
    "Torriden":         ["토리든"],
    # '에이지알'(AGE-R) 단독 표기가 빠져 있어 앱·디바이스 기사 9건이 통째로
    # 빠졌다(2026-11-13 실측). 국내 매체는 '에이피알 에이지알 앱…'처럼
    # 모회사+서브브랜드로만 쓰고 '메디큐브'를 안 적는 경우가 많다.
    "Medicube":         ["메디큐브", "메디큐브 에이지알", "메디큐브에이지알",
                         "에이지알", "AGE-R"],
    "Biodance":         ["바이오던스"],
    "COSRX":            ["코스알엑스"],
    "Dr.G":             ["닥터지"],
    "Manyo":            ["마녀공장"],
    "Make Prem":        ["메이크프렘"],
    "S.NATURE":         ["에스네이처"],
    "Lagom":            ["라곰"],
    "Blanc Nature":     ["블랑네이처"],
    "Objet":            ["오브제"],
    "Abib":             ["아비브"],
    "Rejuran":          ["리쥬란", "리쥬란코스메틱"],
    "Mixsoon":          ["믹순"],
    "Aestura":          ["에스트라"],
    "Zeroid":           ["제로이드"],
    "Beauty of Joseon": ["조선미녀"],
    "Celimax":          ["셀리맥스"],
    # 자사. '리페라'는 자사 뷰티기기 브랜드다(2026-08 론칭, 첫 제품 리페라 쿼드엑스).
    # 없을 때 제목에 '리페라'만 적힌 기사가 자사로 안 잡혀 본문에 한 번 나온
    # 경쟁사로 넘어갔다 — 12/16 신라면세점 기사 18건 중 2건(→Aestura·Dalba).
    "CellFusionC":      ["셀퓨전씨", "셀퓨전C", "셀퓨전시씨", "리페라"],

    # ── 타겟 리스트 + 뷰티 디바이스 (261103) ──
    "AHC":               ["AHC", "에이에이치씨"],
    "Innisfree":         ["이니스프리"],
    "Banila Co":         ["바닐라코"],
    "Wellage":           ["웰라쥬"],
    "Pation":            ["파티온"],
    "Sikmulnara":        ["식물나라"],
    "Isoi":              ["아이소이"],
    "Marcique":          ["마르시끄"],
    "Ilso":              ["일소"],
    "Isntree":           ["이즈앤트리"],
    "Eum":               ["이옴"],
    "Banobagi":          ["바노바기"],
    "Manyo Menokin":     ["메노킨"],
    "Haveblue":          ["헤브블루"],
    "Thome":             ["톰더글로우", "톰 더 글로우", "THOME", "톰"],
    "Quadcera":          ["쿼드쎄라", "쿼드세라"],
    "GlowM":             ["글로우엠", "글로우M"],
    "EOA":               ["EOA", "이오에이", "풀쎄라", "풀써마", "풀텐자"],
    "LG Pra.L":          ["LG프라엘", "프라엘", "LG Pra.L"],
    "Mamicare":          ["마미케어", "브이쎄라"],
    "Viewandi":          ["뷰앤디", "앤모드"],
    # 디바이스는 회사명이 아니라 소비자가 보는 브랜드명으로 건다.
    # 클래시스는 병원용 장비(슈링크·볼뉴머) 회사고, 가정용은 '스케덤'이 브랜드다.
    "Scederm":           ["스케덤", "볼리움", "클래시스", "Classys"],
    # 아모레퍼시픽을 브랜드로 걸면 안 된다 — 에스트라·이니스프리가 이미 등록돼 있어
    # 모회사 이름이 수식어로 쓰인 기사가 전부 오귀속된다(조선미녀/구다이글로벌 전례).
    "Make On":           ["메이크온", "makeon", "온페이스", "스킨라이트테라피"],
}


def _merge_db_ko_names() -> None:
    """monitored_brands의 브랜드명·ko_names를 이 모듈의 목록에 병합.

    슬랙 봇으로 승인한 브랜드는 DB(monitored_brands)에만 들어가고 이 파일은 그대로다.
    그 결과 Amuse(어뮤즈)·Tirtir(티르티르)가 한글명 없이 남아, 한글명으로 검색하는
    네이버·장업신문 수집기가 국내 기사를 아예 못 긁고 있었다(실측 2개 브랜드).
    화면 표기(_bko)도 영문으로 나온다.

    DB를 못 읽어도 위 하드코딩 목록으로 동작하므로 실패해도 무해하다.
    """
    try:
        from sqlalchemy import text as _text
        from storage.models import get_session as _gs
        from config.settings import DB_SCHEMA as _S
        se = _gs()
        try:
            rows = se.execute(_text(
                f"SELECT name, ko_names FROM {_S}.monitored_brands WHERE is_active")).fetchall()
        finally:
            se.close()
    except Exception:
        return
    for name, ko in rows:
        # 승인된 브랜드는 이 파일에 없어도 '모니터링 중'이다. 이름을 안 들여오면
        # 아마존·올리브영 수집기가 is_monitored=False로 적어 미등록처럼 보인다.
        if name and canonical_brand(name) is None:
            ALL_BRANDS.append(name)
            _BRAND_BY_KEY[_brand_key(name)] = name
        vals = [k.strip() for k in (ko or []) if k and k.strip()]
        if not vals:
            continue
        cur = BRAND_KO_NAMES.setdefault(name, [])
        for v in vals:
            if v not in cur:
                cur.append(v)


def _register_aliases() -> None:
    """한글 별칭과 자사명을 canonical_brand 키맵에 넣는다.

    영문만 들고 있으면 국내 채널(올리브영·네이버·장업신문)이 쓰는 한글 표기를
    하나도 못 되돌린다. 자사도 넣어야 우리 제품이 랭킹에서 식별된다.
    """
    for b in list(ALL_BRANDS) + list(SELF_BRANDS):
        k = _brand_key(b)
        if k:
            _BRAND_BY_KEY.setdefault(k, b)
        for ko in (BRAND_KO_NAMES.get(b) or []):
            kk = _brand_key(ko)
            if kk:
                _BRAND_BY_KEY.setdefault(kk, b)


_merge_db_ko_names()
_register_aliases()


# ── 기사 본문에 브랜드가 그대로 적혀 있는가 (기계적 대조) ────────────────────
#
# LLM에게 시키면 안 되는 일이다. "이 111건 중 메디큐브 기사를 골라라"를 물었더니
# 제목에 '메디큐브'가 박힌 110건 중 27건만 골라냈다(2026-11-13 실측). 배치를
# 쪼개도 52~86%로 흔들렸다. 모델이 판단을 틀린 게 아니라 긴 목록을 성실히
# 세지 않는다. 글자 대조는 코드가 100% 정확하고 공짜다.
# LLM은 '이름이 안 보이는 기사'를 판단할 때만 쓴다.

_MENTION_CACHE: dict[str, tuple] = {}

# 짧은 표기는 일반 단어에 박혀 오탐 난다('톰'→톰 크루즈, '일소'→야구 일소 판정,
# 'VT'→VT산업, 'Eum'→museum). 그렇다고 버리면 '달바'·'구달'처럼 한글명이
# 두 글자뿐인 주력 브랜드가 통째로 빠진다(실측 달바 재현율 36%).
# 그래서 **짧은 표기는 뷰티 맥락이 같이 있을 때만** 인정한다 —
# 구글뉴스 수집기가 이미 쓰는 방식이다(`"달바" (화장품 OR 뷰티 OR ...)`).
_MIN_KO_LEN = 3      # 이 이상이면 단독으로 인정
_MIN_LATIN_LEN = 4

# 뷰티 맥락어. 짧은 표기를 구제하는 용도라 넉넉히 둔다 —
# 최종 정밀도는 2차 분류(brand_focus=unrelated)가 책임진다.
BEAUTY_CONTEXT = (
    "뷰티", "화장품", "코스메틱", "스킨케어", "선케어", "더마", "메이크업",
    "세럼", "크림", "토너", "앰플", "마스크팩", "클렌징", "선크림", "에센스",
    "올리브영", "화해", "컬리뷰티", "무신사뷰티", "세포라", "뷰티디바이스",
    "뷰티 디바이스", "디바이스", "K뷰티", "K-뷰티", "피부",
    "beauty", "cosmetic", "skincare", "serum", "sunscreen", "k-beauty",
)


# 🔴 **길이만으로는 못 거르는 표기** — 글자 수는 충분한데 한국어 일반명사이거나
# 다른 브랜드 이름에 통째로 박혀 있는 것들. 여기 있는 표기는 **기계 대조를 건너뛰고
# 무조건 LLM 판단으로 보낸다**(1차 게이트는 재현율용이고, 정밀도는 LLM이 책임진다).
#
# 실측(2026-12-11) — '오브제'가 세 글자라 '변별력 있음'으로 자동 통과했다.
#   수집 444건 중 집계에 들어간 95건, 그중 진짜 브랜드 기사는 5건뿐이었다.
#   걸린 것들: 현대리바트 거실장(가구) · 메종&오브제(디자인 전시회) ·
#   오브제바이쿤달 / 명품오브제(다른 브랜드) · "대형 오브제가 어우러진"(조형물).
# 한글은 뒤 경계를 못 잡아서('오브제'가 '오브제바이쿤달'에 박힌다) 부분일치까지 난다.
_AMBIGUOUS_KO = {
    "오브제",        # 조형물(일반명사) + 오브제바이쿤달·명품오브제·메종&오브제
}


def _is_distinctive(tok: str) -> bool:
    """단독으로(맥락 없이) 자동 통과시켜도 될 만큼 변별력 있는 표기인가."""
    t = tok.replace(" ", "").replace(".", "")
    if not t:
        return False
    if t in _AMBIGUOUS_KO:
        return False
    has_hangul = any("가" <= ch <= "힣" for ch in t)
    return len(t) >= (_MIN_KO_LEN if has_hangul else _MIN_LATIN_LEN)


# 🔴 **다른 브랜드 이름 속에 통째로 박히는 한글 표기** — 아래 _tok_regex 주석대로
# 한글은 앞뒤 경계를 안 잡는다. 그래서 짧은 표기가 더 긴 브랜드명 안에 들어 있으면
# 그 브랜드 기사가 통째로 넘어온다.
#   실측: '리페라'(자사 디바이스)는 '페리페라' 안에 있다 —
#         id 7746 '[뷰티업계 이모저모] 페리페라, 가을 색조 신제품 5종 출시 外'가 걸렸다.
# _AMBIGUOUS_KO로 빼면 자사 기사를 아예 못 잡으니, **그 단어 안에 있을 때만** 막는다.
# (네이버 검색은 형태소 단위라 안 딸려온다 — 질의 '리페라' 30건 중 페리페라 0건, 실측.
#  오염은 우리 글자대조에서만 난다.)
#
# 값은 '이 단어 안에 들어 있으면 우리 브랜드가 아니다'라는 **실제 낱말**을 적는다.
# 정규식 조각을 직접 적지 않는 이유: '페리페라' 속 '리페라' 앞은 '페리'가 아니라
# '페' 한 글자다. 손으로 접두사를 적으면 이렇게 틀린다(처음에 실제로 틀렸다).
_KO_NOT_INSIDE = {
    "리페라": ("페리페라",),      # 페리페라(색조 브랜드) 안에 '리페라'가 박혀 있다
}


def _tok_regex(t: str) -> str:
    import re
    parts = [re.escape(p) for p in re.split(r"[\s._-]+", t) if p]
    if not parts:
        return ""
    body = r"[\s._-]*".join(parts)
    # 한글은 교착어라 조사가 바로 붙는다('메디큐브가','메디큐브는') — 뒤 경계 없음.
    if any("가" <= ch <= "힣" for ch in t):
        # 앞은 막을 수 있다. 뒤는 조사가 붙으니 못 막는다.
        guards = ""
        for whole in _KO_NOT_INSIDE.get(t.replace(" ", ""), ()):
            i = whole.find(t)
            if i > 0:                      # 그 낱말에서 표기 앞에 오는 글자들
                guards += rf"(?<!{re.escape(whole[:i])})"
        return guards + body
    return rf"(?<![0-9A-Za-z]){body}(?![0-9A-Za-z])"


def brand_mention_pattern(brand: str):
    """(변별력 있는 표기 패턴, 짧은 표기 패턴). 각각 없으면 None.

    짧은 표기 패턴에 걸린 기사는 뷰티 맥락어가 같이 있어야 인정한다.
    """
    import re
    if brand in _MENTION_CACHE:
        return _MENTION_CACHE[brand]

    strong, weak, seen = [], [], set()
    for t in [brand] + list(BRAND_KO_NAMES.get(brand) or []):
        t = (t or "").strip()
        key = t.replace(" ", "").replace(".", "").lower()
        if not t or key in seen:
            continue
        seen.add(key)
        # 🔴 모호한 표기는 **약한 패턴으로도 안 넣는다.** 뷰티 맥락을 붙여도 못 거른다 —
        # 오탐이 죄다 뷰티 기사 안에서 났다(딥티크 향수·뷰티 디바이스 론칭쇼).
        # 기계 대조에서 빼면 `mentions_brand`가 False → 1차 게이트가 LLM에게 묻는다.
        if key in {x.replace(" ", "").replace(".", "").lower() for x in _AMBIGUOUS_KO}:
            continue
        rx = _tok_regex(t)
        if not rx:
            continue
        (strong if _is_distinctive(t) else weak).append(rx)

    out = (re.compile("|".join(strong), re.IGNORECASE) if strong else None,
           re.compile("|".join(weak), re.IGNORECASE) if weak else None)
    _MENTION_CACHE[brand] = out
    return out


def has_beauty_context(text: str) -> bool:
    low = (text or "").lower()
    return any(k in low for k in BEAUTY_CONTEXT)


def mentions_brand(text: str, brand: str) -> bool:
    """기사 텍스트에 이 브랜드가 그대로 적혀 있는가.

    긴 표기는 단독으로 인정하고, 짧은 표기는 뷰티 맥락이 함께 있을 때만 인정한다.
    """
    if not text:
        return False
    strong, weak = brand_mention_pattern(brand)
    if strong and strong.search(text):
        return True
    if weak and weak.search(text) and has_beauty_context(text):
        return True
    return False
