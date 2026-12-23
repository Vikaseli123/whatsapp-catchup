import os
import psycopg


def get_db_connection():
    db_url = (os.environ.get("DATABASE_URL") or "").strip()
    if not db_url:
        raise RuntimeError("DATABASE_URL environment variable is not set.")
    if db_url.startswith("postgres://"):
        db_url = db_url.replace("postgres://", "postgresql://", 1)
    return psycopg.connect(db_url)


def normalize_urgency(raw_urgency: str | None) -> str:
    val = (raw_urgency or "GENERAL").strip().upper()
    allowed = {"LOW", "MEDIUM", "HIGH", "GENERAL"}
    return val if val in allowed else "GENERAL"


def normalize_mention_scope(raw_scope: str | None) -> str:
    val = (raw_scope or "NONE").strip().upper()
    allowed = {"DIRECT", "ALL", "EVERYONE", "NONE"}
    return val if val in allowed else "NONE"


def extract_items_dynamically(llm_output: dict | list | None) -> list[dict]:
    """
    Adapts to whatever section keys or lists the LLM returns on a given run,
    preserving the exact section heading as llm_section_label without hard-coding names.
    """
    normalized: list[dict] = []
    if not llm_output:
        return normalized

    if isinstance(llm_output, list):
        for entry in llm_output:
            if isinstance(entry, dict):
                normalized.append({
                    "llm_section_label": str(entry.get("section") or entry.get("category") or "General").strip() or "General",
                    "sender_name": entry.get("sender") or entry.get("sender_name"),
                    "title": str(entry.get("title") or entry.get("heading") or entry.get("text") or "Extracted point").strip(),
                    "detail_text": str(entry.get("detail") or entry.get("detail_text") or entry.get("text") or entry.get("title") or "").strip(),
                    "urgency_level": entry.get("urgency") or entry.get("urgency_level") or "GENERAL",
                    "mention_scope": entry.get("mention_scope") or entry.get("scope") or "NONE",
                })
            elif isinstance(entry, str) and entry.strip():
                normalized.append({
                    "llm_section_label": "General",
                    "sender_name": None,
                    "title": entry.strip()[:200],
                    "detail_text": entry.strip(),
                    "urgency_level": "GENERAL",
                    "mention_scope": "NONE",
                })
        return normalized

    if isinstance(llm_output, dict):
        for section_key, content in llm_output.items():
            if section_key in {"summary", "briefing_summary", "stats", "metadata"}:
                continue
            label = str(section_key).replace("_", " ").strip() or "General"
            if isinstance(content, list):
                for entry in content:
                    if isinstance(entry, dict):
                        source = entry.get("source") if isinstance(entry.get("source"), dict) else {}
                        sender_name = (
                            source.get("sender")
                            or entry.get("sender")
                            or entry.get("sender_name")
                            or entry.get("from")
                        )
                        normalized.append({
                            "llm_section_label": label,
                            "sender_name": sender_name,
                            "title": str(entry.get("title") or entry.get("task") or entry.get("decision") or entry.get("what") or entry.get("heading") or entry.get("text") or label).strip(),
                            "detail_text": str(entry.get("detail") or entry.get("summary") or entry.get("detail_text") or entry.get("text") or entry.get("task") or entry.get("decision") or entry.get("what") or entry.get("title") or label).strip(),
                            "urgency_level": entry.get("urgency") or entry.get("urgency_level") or "GENERAL",
                            "mention_scope": entry.get("mention_scope") or entry.get("scope") or "NONE",
                        })
                    elif isinstance(entry, str) and entry.strip():
                        normalized.append({
                            "llm_section_label": label,
                            "sender_name": None,
                            "title": entry.strip()[:200],
                            "detail_text": entry.strip(),
                            "urgency_level": "GENERAL",
                            "mention_scope": "NONE",
                        })
            elif isinstance(content, str) and content.strip():
                normalized.append({
                    "llm_section_label": label,
                    "sender_name": None,
                    "title": label[:200],
                    "detail_text": content.strip(),
                    "urgency_level": "GENERAL",
                    "mention_scope": "NONE",
                })

    return normalized


def record_user_session(
    user_id: int,
    chat_label: str,
    model_used: str,
    is_group_chat: bool,
    message_count: int,
    summary_text: str,
    llm_output: dict | list | None = None,
    participants: list[dict] | None = None,
) -> int:
    """
    Automatically records a logged-in user's chat analysis session, participants,
    dynamic categories, and extracted items in PostgreSQL without storing raw exports.
    """
    clean_label = (chat_label or "Uploaded Chat").strip()
    clean_model = (model_used or "default").strip()
    clean_summary = (summary_text or "").strip()
    safe_count = max(0, int(message_count or 0))
    items = extract_items_dynamically(llm_output)

    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO chat_sessions (
                    user_id, chat_label, model_used, is_group_chat, message_count, summary_text
                )
                VALUES (%s, %s, %s, %s, %s, %s)
                RETURNING session_id
                """,
                (
                    int(user_id),
                    clean_label,
                    clean_model,
                    bool(is_group_chat),
                    safe_count,
                    clean_summary,
                ),
            )
            session_id = cur.fetchone()[0]

            if participants:
                for p in participants:
                    name = (p.get("member_name") or "").strip()
                    if not name:
                        continue
                    cur.execute(
                        """
                        INSERT INTO session_participants (session_id, member_name, is_current_user)
                        VALUES (%s, %s, %s)
                        ON CONFLICT (session_id, member_name) DO UPDATE
                            SET is_current_user = EXCLUDED.is_current_user
                        """,
                        (session_id, name, bool(p.get("is_current_user", False))),
                    )

            for item in items:
                section_label = (item.get("llm_section_label") or "General").strip() or "General"
                sender_name = (item.get("sender_name") or "").strip() or None
                title = (item.get("title") or section_label).strip()[:200]
                detail_text = (item.get("detail_text") or title).strip()
                urgency = normalize_urgency(item.get("urgency_level"))
                scope = normalize_mention_scope(item.get("mention_scope"))

                cur.execute(
                    """
                    WITH upserted_category AS (
                        INSERT INTO categories (category_name, description)
                        VALUES (%s, %s)
                        ON CONFLICT (category_name) DO UPDATE
                            SET category_name = EXCLUDED.category_name
                        RETURNING category_id
                    )
                    INSERT INTO extracted_items (
                        session_id,
                        category_id,
                        llm_section_label,
                        sender_name,
                        title,
                        detail_text,
                        urgency_level,
                        mention_scope
                    )
                    SELECT
                        %s,
                        category_id,
                        %s,
                        %s,
                        %s,
                        %s,
                        %s,
                        %s
                    FROM upserted_category
                    """,
                    (
                        section_label,
                        "Dynamic category synced from session analysis",
                        session_id,
                        section_label,
                        sender_name,
                        title,
                        detail_text,
                        urgency,
                        scope,
                    ),
                )

        conn.commit()
    return session_id


def set_item_resolved(item_id: int, session_id: int, is_resolved: bool) -> bool:
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE extracted_items
                SET is_resolved = %s
                WHERE item_id = %s AND session_id = %s
                """,
                (bool(is_resolved), int(item_id), int(session_id)),
            )
            updated = cur.rowcount > 0
        conn.commit()
    return updated