from datetime import datetime, timedelta
from typing import Optional
from sqlalchemy import text
from sqlalchemy.orm import Session

from storage.models import NewsArticle, CollectionRun, DedupCandidate, get_session
from config.settings import DB_SCHEMA


def get_active_brand_names(session: Optional[Session] = None,
                           include_self: bool = False) -> list[str]:
    """활성 모니터 브랜드명(monitored_brands DB, 티어 무관). 실패·빈 결과 시 config fallback.

    신호계층(검색·수출·재무·상표)과 뉴스 수집이 같은 브랜드 소스를 쓰도록 공용화.
    → monitored_brands에 브랜드 1회 추가하면 전 파이프라인에 자동 반영.

    include_self: 자사(셀퓨전씨)를 함께 돌려준다. '우리 위치'를 경쟁사와 같은
      기준으로 재려면 같은 수집기를 자사에도 돌려야 한다. 기본은 False —
      경쟁사 집계에 자사가 섞이면 안 되는 곳(재무 등)이 있어서다.
    """
    from config.brands import ALL_BRANDS, SELF_BRANDS
    own = session is None
    if own:
        session = get_session()
    try:
        rows = session.execute(text(
            f"SELECT name FROM {DB_SCHEMA}.monitored_brands "
            f"WHERE is_active = TRUE ORDER BY tier, name"
        )).fetchall()
        names = [r[0] for r in rows] or list(ALL_BRANDS)
        if include_self:
            names = names + [b for b in SELF_BRANDS if b not in names]
        return names
    except Exception:
        base = list(ALL_BRANDS)
        return base + list(SELF_BRANDS) if include_self else base
    finally:
        if own:
            session.close()


def article_exists(session: Session, url_hash: str) -> bool:
    """단건 존재 확인. 여러 건이면 existing_url_hashes를 쓸 것.

    예전엔 엔티티를 통째로 로드했다(.query(NewsArticle)) — 존재 여부만 필요한데
    본문·임베딩까지 딸려 나왔다. id만 본다.
    """
    return session.query(NewsArticle.id).filter_by(url_hash=url_hash).first() is not None


def existing_url_hashes(session: Session, hashes: list) -> set:
    """이미 저장된 url_hash만 집합으로. 수집 중복 차단용.

    예전엔 기사마다 article_exists()를 불러 한 건당 쿼리가 하나씩 나갔다 —
    누적 69만 회·DB시간 690초로 전체 1위였다. 한 번에 묶어서 조회한다.
    IN 목록이 과하게 길어지지 않도록 1,000개씩 끊는다.
    """
    uniq = [h for h in dict.fromkeys(hashes) if h]
    if not uniq:
        return set()
    found = set()
    for i in range(0, len(uniq), 1000):
        chunk = uniq[i:i + 1000]
        found.update(
            r[0] for r in session.query(NewsArticle.url_hash)
                             .filter(NewsArticle.url_hash.in_(chunk)).all())
    return found


_NUL = chr(0)


def _strip_nul(article: NewsArticle) -> None:
    """문자열 컬럼에서 NUL(0x00) 제거.

    일부 사이트 본문을 긁으면 NUL이 섞여 들어온다. PostgreSQL text는 NUL을
    못 받아서 INSERT가 "A string literal cannot contain NUL (0x00) characters"로
    터진다. 실측 413건 — 주로 일본 매체(Anua/JP, Rejuran/JP).
    """
    for col in article.__table__.columns:
        v = getattr(article, col.name, None)
        if isinstance(v, str) and _NUL in v:
            setattr(article, col.name, v.replace(_NUL, ""))


def save_article(session: Session, article: NewsArticle) -> NewsArticle:
    _strip_nul(article)
    try:
        session.add(article)
        session.commit()
    except Exception:
        # 롤백하지 않으면 세션이 오염된 채로 남아, 같은 수집 실행의 **이후 저장이
        # 전부** "transaction has been rolled back"으로 실패한다. 한 건 실패가
        # 그 브랜드·국가의 남은 수집기(media_rss·jangup·reddit)까지 죽이던 원인.
        session.rollback()
        raise
    session.refresh(article)
    _titles_cache_add(article)
    return article


# 최근 제목 캐시 — 제목 유사도 중복판정용.
#
# run_pipeline이 (브랜드×국가)마다 이걸 부른다. 주간 풀스캔이면 31×27=837번,
# 매번 최근 3일치 제목 전부를 끌어온다. 누적 47,204회 · 820만 행이 빠져나갔고
# Supabase egress 2위였다. 수집은 로컬 단독 프로세스라 그동안 이 테이블에
# 쓰는 건 우리뿐이다 — 한 번 읽고, 저장할 때마다 캐시에 붙이면 정확도가 같다.
_TITLES_TTL = 900            # 15분. 수집 한 사이클보다 짧게 잡아 과도한 보존 방지.
_titles_cache: dict = {}     # {days: [ts, [(id, title), ...]]}


def _titles_cache_add(article: NewsArticle) -> None:
    """새로 저장한 기사를 살아 있는 캐시에 반영(재조회 없이 최신 상태 유지)."""
    if not getattr(article, "id", None) or not getattr(article, "title", None):
        return
    for entry in _titles_cache.values():
        entry[1].append((article.id, article.title))


def get_recent_titles(session: Session, days: int = 3) -> list[tuple[int, str]]:
    import time as _t
    hit = _titles_cache.get(days)
    if hit and _t.time() - hit[0] < _TITLES_TTL:
        return hit[1]
    cutoff = datetime.utcnow() - timedelta(days=days)
    rows = (
        session.query(NewsArticle.id, NewsArticle.title)
        .filter(NewsArticle.published_date >= cutoff)
        .all()
    )
    out = [(r.id, r.title) for r in rows]
    _titles_cache[days] = [_t.time(), out]
    return out


def save_dedup_candidate(session: Session, id1: int, id2: int, similarity: float):
    cand = DedupCandidate(article_id_1=id1, article_id_2=id2, similarity=similarity)
    session.add(cand)
    session.commit()


def save_collection_run(session: Session, run: CollectionRun) -> CollectionRun:
    session.add(run)
    session.commit()
    return run


# ── HIGH 속보 중복 발송 방지 ────────────────────────────────────────────────
#  같은 사건이 출처만 달리 여러 기사로 들어오면(번역 후 거의 동일) 속보가 여러 번
#  발송됨. 의미 병합(임베딩)은 밤에만 돌아 속보보다 늦음 → 발송 시점에 최근 발송
#  로그와 대조해 (브랜드·국가·활동유형 동일 + 제목/내용 유사)면 억제한다.
_ALERT_LOG_READY = False


def _ensure_high_alert_log(session: Session) -> None:
    global _ALERT_LOG_READY
    if _ALERT_LOG_READY:
        return
    session.execute(text(f"""
        CREATE TABLE IF NOT EXISTS {DB_SCHEMA}.high_alert_log (
            id BIGSERIAL PRIMARY KEY,
            brand VARCHAR(100),
            country VARCHAR(8),
            activity_type VARCHAR(40),
            sig TEXT,
            sent_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
        )
    """))
    session.execute(text(
        f"CREATE INDEX IF NOT EXISTS ix_high_alert_log_key "
        f"ON {DB_SCHEMA}.high_alert_log (brand, country, activity_type, sent_at DESC)"
    ))
    session.commit()
    _ALERT_LOG_READY = True


def _alert_sig(article) -> str:
    """중복 비교용 텍스트 — 번역본(details/title_ko) 우선."""
    return (getattr(article, "details", None)
            or getattr(article, "title_ko", None)
            or getattr(article, "title", None) or "").strip()


def _char_ngrams(s: str, n: int = 3) -> set:
    """공백·기호 제거 후 문자 n-gram 집합. 한국어 조사·어순 변화에 강건."""
    import re
    t = re.sub(r"[^가-힣A-Za-z0-9]", "", s or "")
    return {t[i:i + n] for i in range(len(t) - n + 1)} if len(t) >= n else ({t} if t else set())


def _same_event(a: str, b: str, seq_thr: float = 0.50, gram_thr: float = 0.20) -> bool:
    """같은 사건 판정 — 문자 유사도(번역 어투 유사) 또는 3-gram Jaccard(핵심 구절 겹침)."""
    from deduplication.url_hasher import title_similarity
    if title_similarity(a, b) >= seq_thr:
        return True
    ga, gb = _char_ngrams(a), _char_ngrams(b)
    if not (ga and gb):
        return False
    return len(ga & gb) / len(ga | gb) >= gram_thr


def high_alert_is_duplicate(session: Session, article, window_hours: int = 72) -> bool:
    """최근 window 내 같은 (브랜드·국가·활동유형)로 같은 사건 속보를 이미 보냈으면 True."""
    _ensure_high_alert_log(session)
    sig = _alert_sig(article)
    if not sig:
        return False
    cutoff = datetime.utcnow() - timedelta(hours=window_hours)
    rows = session.execute(text(f"""
        SELECT sig FROM {DB_SCHEMA}.high_alert_log
        WHERE brand = :b AND country = :c AND activity_type = :a AND sent_at >= :cut
        ORDER BY sent_at DESC LIMIT 40
    """), {"b": article.brand, "c": article.country,
           "a": article.activity_type, "cut": cutoff}).fetchall()
    return any(_same_event(sig, r[0] or "") for r in rows)


def already_alerted(session: Session, brand: str, country: str,
                    activity_type: str, text_sig: str,
                    window_hours: int = 24) -> bool:
    """이 사건이 최근 window 내에 **이미 속보로 나갔는지**.

    `high_alert_is_duplicate` 와 같은 판정인데, ORM 객체가 아니라 값으로 묻는다.
    오후 다이제스트가 쓴다 — 오전에 속보로 한 번 보낸 기사를 오후에 또 요약해
    보내고 있었다(같은 내용이 하루 두 번 갔다).
    """
    _ensure_high_alert_log(session)
    if not text_sig:
        return False
    cutoff = datetime.utcnow() - timedelta(hours=window_hours)
    rows = session.execute(text(f"""
        SELECT sig FROM {DB_SCHEMA}.high_alert_log
        WHERE brand = :b AND country = :c AND activity_type = :a AND sent_at >= :cut
        ORDER BY sent_at DESC LIMIT 40
    """), {"b": brand, "c": country, "a": activity_type, "cut": cutoff}).fetchall()
    return any(_same_event(text_sig, r[0] or "") for r in rows)


def record_high_alert(session: Session, article) -> None:
    """발송한 HIGH 속보를 로그에 기록(이후 중복 판단 기준)."""
    _ensure_high_alert_log(session)
    session.execute(text(f"""
        INSERT INTO {DB_SCHEMA}.high_alert_log (brand, country, activity_type, sig)
        VALUES (:b, :c, :a, :s)
    """), {"b": article.brand, "c": article.country,
           "a": article.activity_type, "s": _alert_sig(article)})
    session.commit()


def query_articles(
    session: Session,
    brand: Optional[str] = None,
    country: Optional[str] = None,
    activity_type: Optional[str] = None,
    importance: Optional[str] = None,
    days: Optional[int] = None,
    limit: int = 20,
) -> list[NewsArticle]:
    q = session.query(NewsArticle)
    if brand:
        q = q.filter(NewsArticle.brand.ilike(f"%{brand}%"))
    if country:
        q = q.filter(NewsArticle.country == country.upper())
    if activity_type:
        q = q.filter(NewsArticle.activity_type == activity_type)
    if importance:
        q = q.filter(NewsArticle.importance == importance)
    if days:
        cutoff = datetime.utcnow() - timedelta(days=days)
        q = q.filter(NewsArticle.published_date >= cutoff)
    return q.order_by(NewsArticle.published_date.desc()).limit(limit).all()


# ── 값 매핑(드리프트 승인→반영) ──────────────────────────────────────────────
# 파수꾼이 미매핑 국가코드·채널을 감지→제안(pending), 슬랙 `매핑 승인`으로 active,
# 대시보드가 런타임에 읽어 코드배포 없이 반영. kind='country'|'channel'.
_VALUE_MAP_READY = False


def _ensure_value_mappings(session: Session) -> None:
    global _VALUE_MAP_READY
    if _VALUE_MAP_READY:
        return
    session.execute(text(f"""
        CREATE TABLE IF NOT EXISTS {DB_SCHEMA}.value_mappings (
            id BIGSERIAL PRIMARY KEY,
            kind VARCHAR(20) NOT NULL,
            code VARCHAR(80) NOT NULL,
            value VARCHAR(120),
            suggested VARCHAR(120),
            status VARCHAR(12) DEFAULT 'pending',
            added_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
            UNIQUE (kind, code)
        )
    """))
    # 용어 사전 단일 출처(config/vocab.py)가 쓰는 두 칸.
    #   region    — 국가코드의 권역(EU·SEA…). 없어서 42종 277건이 브리핑 '기타'로 샜다.
    #   canonical — 같은 뜻의 대표코드(UK→GB). 같은 나라가 두 코드로 쪼개져 집계가 나뉘었다.
    # NULL 허용 ADD COLUMN이라 기존 행을 건드리지 않고 즉시 끝난다(테이블 재작성 없음).
    for col, ddl in (("region", "VARCHAR(12)"), ("canonical", "VARCHAR(12)")):
        session.execute(text(
            f"ALTER TABLE {DB_SCHEMA}.value_mappings ADD COLUMN IF NOT EXISTS {col} {ddl}"))
    session.commit()
    _VALUE_MAP_READY = True


def propose_mapping(session: Session, kind: str, code: str, suggested: str = "",
                    region: Optional[str] = None,
                    canonical: Optional[str] = None) -> None:
    """미매핑 값을 pending 제안으로 등록(이미 있으면 무시).

    국가(kind='country')는 한국어명만으로 부족하다 — 권역을 같이 제안해야
    브리핑에서 '기타'로 새지 않는다. 승인 시 region·canonical이 함께 반영된다.
    """
    _ensure_value_mappings(session)
    session.execute(text(f"""
        INSERT INTO {DB_SCHEMA}.value_mappings (kind, code, suggested, status, region, canonical)
        VALUES (:k, :c, :s, 'pending', :r, :n)
        ON CONFLICT (kind, code) DO NOTHING
    """), {"k": kind, "c": code, "s": suggested, "r": region, "n": canonical})
    session.commit()


def upsert_country_term(session: Session, code: str, ko: Optional[str] = None,
                        region: Optional[str] = None,
                        canonical: Optional[str] = None,
                        status: str = "active") -> None:
    """국가 용어를 정본(DB)에 직접 써넣는다 — 씨앗 보정·일괄 적재용.

    넘기지 않은 칸은 기존 값을 그대로 둔다(COALESCE). 슬랙 승인 경로와 같은
    테이블을 쓰므로 사전이 두 벌로 갈라지지 않는다.
    """
    _ensure_value_mappings(session)
    session.execute(text(f"""
        INSERT INTO {DB_SCHEMA}.value_mappings (kind, code, value, region, canonical, status)
        VALUES ('country', :c, :v, :r, :n, :st)
        ON CONFLICT (kind, code) DO UPDATE SET
            value     = COALESCE(EXCLUDED.value,     {DB_SCHEMA}.value_mappings.value),
            region    = COALESCE(EXCLUDED.region,    {DB_SCHEMA}.value_mappings.region),
            canonical = COALESCE(EXCLUDED.canonical, {DB_SCHEMA}.value_mappings.canonical),
            status    = EXCLUDED.status
    """), {"c": (code or "").strip().upper(), "v": ko, "r": region,
           "n": canonical, "st": status})
    session.commit()


def list_pending_mappings(session: Session, kind: Optional[str] = None) -> list[tuple]:
    """대기(pending) 제안 목록 → [(kind, code, suggested, region), ...].

    권역(region)도 같이 돌려준다 — 한국어명만 보고 승인하면 그 나라는
    주간 브리핑에서 계속 '기타'로 떨어지므로, 승인자가 함께 봐야 한다.
    """
    _ensure_value_mappings(session)
    q = (f"SELECT kind, code, COALESCE(suggested,''), COALESCE(region,'') "
         f"FROM {DB_SCHEMA}.value_mappings WHERE status='pending'")
    p: dict = {}
    if kind:
        q += " AND kind = :k"; p["k"] = kind
    q += " ORDER BY kind, code"
    return [(r[0], r[1], r[2], r[3]) for r in session.execute(text(q), p).fetchall()]


def approve_mapping(session: Session, code: str, value: Optional[str] = None,
                    kind: Optional[str] = None) -> int:
    """특정 code의 pending 제안을 active로(값=지정값 또는 제안값). 반환: 반영 건수."""
    _ensure_value_mappings(session)
    q = (f"UPDATE {DB_SCHEMA}.value_mappings "
         f"SET value = COALESCE(:v, NULLIF(suggested,''), value), status='active' "
         f"WHERE code = :c AND status='pending'")
    p: dict = {"v": value, "c": code}
    if kind:
        q += " AND kind = :k"; p["k"] = kind
    r = session.execute(text(q), p)
    session.commit()
    return r.rowcount or 0


def approve_all_pending(session: Session, kind: Optional[str] = None) -> int:
    """대기 제안 전부 active로(값=제안값 있는 것만). 반환: 반영 건수."""
    _ensure_value_mappings(session)
    q = (f"UPDATE {DB_SCHEMA}.value_mappings SET value = suggested, status='active' "
         f"WHERE status='pending' AND COALESCE(suggested,'') <> ''")
    p: dict = {}
    if kind:
        q += " AND kind = :k"; p["k"] = kind
    r = session.execute(text(q), p)
    session.commit()
    return r.rowcount or 0


def reject_mapping(session: Session, code: str, kind: Optional[str] = None) -> int:
    """제안 거절(status='rejected' — 다시 제안 안 함)."""
    _ensure_value_mappings(session)
    q = f"UPDATE {DB_SCHEMA}.value_mappings SET status='rejected' WHERE code = :c AND status='pending'"
    p: dict = {"c": code}
    if kind:
        q += " AND kind = :k"; p["k"] = kind
    r = session.execute(text(q), p)
    session.commit()
    return r.rowcount or 0


def get_active_mappings(session: Session, kind: str) -> dict:
    """반영된(active) 매핑 {code: value} — 대시보드 런타임 병합용."""
    _ensure_value_mappings(session)
    rows = session.execute(text(
        f"SELECT code, value FROM {DB_SCHEMA}.value_mappings "
        f"WHERE kind = :k AND status='active' AND value IS NOT NULL"), {"k": kind}).fetchall()
    return {r[0]: r[1] for r in rows}


def known_mapping_codes(session: Session, kind: str) -> set:
    """이미 제안됐거나(pending) 반영된(active) code 집합 — 파수꾼 재제안 방지용."""
    _ensure_value_mappings(session)
    rows = session.execute(text(
        f"SELECT code FROM {DB_SCHEMA}.value_mappings "
        f"WHERE kind = :k AND status IN ('pending','active')"), {"k": kind}).fetchall()
    return {r[0] for r in rows}


# ── 슬랙봇 개인화: 대화 영속 + 사용자 장기 기억 ──────────────────────────────
# 슬랙 user_id별로 (a) 대화를 DB에 남겨 재시작해도 맥락이 이어지고,
# (b) '지속될 사실'(담당 시장·관심 브랜드·선호 형식)을 기억해 답변을 개인화한다.
# 사용자는 `기억`으로 조회, `기억해 ~`로 추가, `잊어`로 삭제할 수 있다(제어권 보장).
_BOT_MEM_READY = False


def _ensure_bot_tables(session: Session) -> None:
    global _BOT_MEM_READY
    if _BOT_MEM_READY:
        return
    session.execute(text(f"""
        CREATE TABLE IF NOT EXISTS {DB_SCHEMA}.bot_conversations (
            id BIGSERIAL PRIMARY KEY,
            user_id VARCHAR(32) NOT NULL,
            role VARCHAR(12) NOT NULL,
            content TEXT,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
        )
    """))
    session.execute(text(
        f"CREATE INDEX IF NOT EXISTS ix_bot_conv_user "
        f"ON {DB_SCHEMA}.bot_conversations (user_id, created_at DESC)"))
    session.execute(text(f"""
        CREATE TABLE IF NOT EXISTS {DB_SCHEMA}.bot_user_memory (
            id BIGSERIAL PRIMARY KEY,
            user_id VARCHAR(32) NOT NULL,
            mem_key VARCHAR(80) NOT NULL,
            mem_value TEXT,
            source VARCHAR(12) DEFAULT 'auto',
            updated_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
            UNIQUE (user_id, mem_key)
        )
    """))
    session.commit()
    _BOT_MEM_READY = True


def save_bot_turn(session: Session, user_id: str, role: str, content: str) -> None:
    """대화 한 턴 저장(실패해도 대화엔 지장 없게 호출부에서 예외 흡수)."""
    _ensure_bot_tables(session)
    session.execute(text(f"""
        INSERT INTO {DB_SCHEMA}.bot_conversations (user_id, role, content)
        VALUES (:u, :r, :c)"""), {"u": user_id, "r": role, "c": (content or "")[:6000]})
    session.commit()


def load_bot_history(session: Session, user_id: str, turns: int = 10) -> list:
    """최근 대화를 OpenAI messages 형식으로(오래된 순). turns=주고받은 쌍 수."""
    _ensure_bot_tables(session)
    rows = session.execute(text(f"""
        SELECT role, content FROM {DB_SCHEMA}.bot_conversations
        WHERE user_id = :u ORDER BY created_at DESC, id DESC LIMIT :n
    """), {"u": user_id, "n": turns * 2}).fetchall()
    return [{"role": r[0], "content": r[1] or ""} for r in reversed(rows)]


def get_user_memory(session: Session, user_id: str) -> dict:
    """{키: 값} — 이 사용자에 대해 기억하는 지속 사실."""
    _ensure_bot_tables(session)
    rows = session.execute(text(f"""
        SELECT mem_key, mem_value FROM {DB_SCHEMA}.bot_user_memory
        WHERE user_id = :u ORDER BY updated_at DESC LIMIT 25
    """), {"u": user_id}).fetchall()
    return {r[0]: r[1] for r in rows}


def upsert_user_memory(session: Session, user_id: str, key: str,
                       value: str, source: str = "auto") -> None:
    _ensure_bot_tables(session)
    session.execute(text(f"""
        INSERT INTO {DB_SCHEMA}.bot_user_memory (user_id, mem_key, mem_value, source, updated_at)
        VALUES (:u, :k, :v, :s, NOW())
        ON CONFLICT (user_id, mem_key) DO UPDATE
        SET mem_value = EXCLUDED.mem_value, source = EXCLUDED.source, updated_at = NOW()
    """), {"u": user_id, "k": key[:80], "v": (value or "")[:500], "s": source})
    session.commit()


def delete_user_memory(session: Session, user_id: str, key: Optional[str] = None) -> int:
    """key 지정 시 그 항목만, 없으면 이 사용자 기억 전체 삭제. 반환: 삭제 건수."""
    _ensure_bot_tables(session)
    if key:
        r = session.execute(text(
            f"DELETE FROM {DB_SCHEMA}.bot_user_memory WHERE user_id=:u AND mem_key ILIKE :k"),
            {"u": user_id, "k": f"%{key}%"})
    else:
        r = session.execute(text(
            f"DELETE FROM {DB_SCHEMA}.bot_user_memory WHERE user_id=:u"), {"u": user_id})
    session.commit()
    return r.rowcount or 0


def purge_bot_conversations(session: Session, keep_days: int = 90) -> int:
    """오래된 대화 로그 정리(무한 증가 방지)."""
    try:
        r = session.execute(text(f"""
            DELETE FROM {DB_SCHEMA}.bot_conversations
            WHERE created_at < NOW() - (:d || ' days')::interval"""), {"d": keep_days})
        session.commit()
        return r.rowcount or 0
    except Exception:
        session.rollback()
        return 0


# ── 소셜 지표(유튜브·인스타·틱톡 공용) ──────────────────────────────────────
# 뉴스(공급)·검색(수요)·리테일(실판매)에 없는 '소셜 버즈' 축. 플랫폼 무관 스키마라
# 유튜브 조회수, IG 팔로워, 틱톡 조회수/GMV를 같은 테이블에 담는다.
_SOCIAL_READY = False


def _ensure_social_metrics(session: Session) -> None:
    global _SOCIAL_READY
    if _SOCIAL_READY:
        return
    session.execute(text(f"""
        CREATE TABLE IF NOT EXISTS {DB_SCHEMA}.social_metrics (
            id BIGSERIAL PRIMARY KEY,
            platform VARCHAR(16) NOT NULL,
            brand VARCHAR(100) NOT NULL,
            metric VARCHAR(32) NOT NULL,
            value DOUBLE PRECISION,
            meta TEXT,
            captured_date DATE NOT NULL DEFAULT CURRENT_DATE,
            UNIQUE (platform, brand, metric, captured_date)
        )
    """))
    session.execute(text(
        f"CREATE INDEX IF NOT EXISTS ix_social_metrics_key "
        f"ON {DB_SCHEMA}.social_metrics (platform, brand, captured_date DESC)"))
    session.commit()
    _SOCIAL_READY = True


def upsert_social_metric(session: Session, platform: str, brand: str, metric: str,
                         value: float, meta: Optional[str] = None) -> None:
    """당일 지표 upsert(같은 날 재수집 시 갱신)."""
    _ensure_social_metrics(session)
    session.execute(text(f"""
        INSERT INTO {DB_SCHEMA}.social_metrics (platform, brand, metric, value, meta)
        VALUES (:p, :b, :m, :v, :meta)
        ON CONFLICT (platform, brand, metric, captured_date)
        DO UPDATE SET value = EXCLUDED.value, meta = EXCLUDED.meta
    """), {"p": platform, "b": brand, "m": metric, "v": float(value or 0),
           "meta": (meta or "")[:300]})
    session.commit()


def get_social_buzz(session: Session, platform: str = "youtube", days: int = 21) -> dict:
    """브랜드별 최신 소셜 지표 + 직전 대비 변화.
    반환: {brand: {metric: {'latest':v, 'prev':v, 'delta_pct':float|None, 'meta':str}}}"""
    _ensure_social_metrics(session)
    try:
        rows = session.execute(text(f"""
            SELECT brand, metric, value, meta, captured_date
            FROM {DB_SCHEMA}.social_metrics
            WHERE platform = :p AND captured_date >= CURRENT_DATE - :d
            ORDER BY brand, metric, captured_date DESC
        """), {"p": platform, "d": days}).fetchall()
    except Exception:
        return {}
    out: dict = {}
    for brand, metric, value, meta, _cd in rows:
        slot = out.setdefault(brand, {}).setdefault(metric, {"latest": None, "prev": None,
                                                            "delta_pct": None, "meta": ""})
        if slot["latest"] is None:
            slot["latest"] = value
            slot["meta"] = meta or ""
        elif slot["prev"] is None:
            slot["prev"] = value
    for _b, mm in out.items():
        for _m, s in mm.items():
            if s["latest"] is not None and s["prev"]:
                s["delta_pct"] = (s["latest"] - s["prev"]) / s["prev"] * 100
    return out
