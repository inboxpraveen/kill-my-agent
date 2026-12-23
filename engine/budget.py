"""Token budget. Tokens are reserved before a model call, not counted after it."""


def reserve(conn, run_id: str, tokens: int, *, free: bool) -> int | None:
    """Reserve `tokens`, or return None if they might not fit. Free ones don't count towards the daily cap."""
    row = conn.execute(
        """
        INSERT INTO core.model_calls (run_id, reserved_tokens, free)
        SELECT r.id, %(tokens)s, %(free)s FROM core.runs r
        WHERE r.id = %(run)s AND r.token_budget >= %(tokens)s + (
          SELECT coalesce(sum(coalesce(used_tokens, reserved_tokens)), 0)
          FROM core.model_calls WHERE run_id = %(run)s)
        RETURNING id
        """,
        {"run": run_id, "tokens": tokens, "free": free},
    ).fetchone()
    return row["id"] if row else None


def tries(conn, run_id: str) -> tuple[int, int]:
    """How many model calls the run has made, and how many of them are known to have failed."""
    row = conn.execute(
        """
        SELECT (SELECT count(*) FROM core.model_calls WHERE run_id = %(run)s) AS calls,
               (SELECT count(*) FROM core.events WHERE run_id = %(run)s AND kind = 'model_failed') AS failed
        """,
        {"run": run_id},
    ).fetchone()
    return row["calls"], row["failed"]


def used_today(conn) -> int:
    """Tokens all runs took from the real model in 24 hours. Nobody else can add any until this commits."""
    return conn.execute("SELECT core.tokens_today() AS tokens").fetchone()["tokens"]


def settle(conn, call_id: int, used_tokens: int) -> None:
    """Swap the reservation for the real count. Unsettled calls stay fully charged."""
    conn.execute(
        "UPDATE core.model_calls SET used_tokens = %s WHERE id = %s", (used_tokens, call_id)
    )
