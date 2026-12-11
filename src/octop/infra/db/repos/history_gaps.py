"""Read execution intervals with an unambiguous position in the standard projection."""

from octop.infra.db.pool import DatabasePool


def completed_text_gaps(
    db: DatabasePool, user: int, agent: str, thread: str
) -> list[tuple[str, int]]:
    with db.connect() as conn:
        rows = conn.execute(
            "WITH gaps AS (SELECT r.run_id, r.created_at, "
            "(SELECT MAX(m.seq) FROM thread_messages m WHERE m.thread_id=r.thread_id "
            "AND m.created_at<r.created_at) AS preceding, "
            "(SELECT MIN(m.seq) FROM thread_messages m WHERE m.thread_id=r.thread_id "
            "AND m.created_at>r.updated_at) AS following "
            "FROM execution_runs r JOIN threads t ON t.thread_id=r.thread_id "
            "AND t.user_id=r.user_id AND t.agent_id=r.agent_id "
            "WHERE r.thread_id=? AND r.agent_id=? AND r.user_id=? AND r.operation='chat' "
            "AND r.state='completed' AND r.request_json LIKE ? AND r.updated_at>=r.created_at "
            "AND NOT EXISTS (SELECT 1 FROM thread_messages m WHERE m.thread_id=r.thread_id "
            "AND m.created_at BETWEEN r.created_at AND r.updated_at)) "
            "SELECT run_id, COALESCE(preceding,0) AS slot FROM gaps "
            "WHERE following IS NULL OR COALESCE(preceding,0)<following "
            "ORDER BY slot DESC, created_at DESC, run_id DESC",
            (thread, agent, user, '%"mode":"harness"%'),
        ).fetchall()
        return [(str(row[0]), int(row[1])) for row in rows]


def already_projected(db: DatabasePool, thread: str, ids: tuple[str, ...]) -> bool:
    placeholders = ",".join("?" for _ in ids)
    with db.connect() as conn:
        return (
            conn.execute(
                f"SELECT 1 FROM thread_messages WHERE thread_id=? AND message_id IN ({placeholders}) LIMIT 1",
                (thread, *ids),
            ).fetchone()
            is not None
        )
