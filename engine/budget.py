"""Token budget. Tokens are reserved before a model call, not counted after it."""


def reserve(conn, run_id: str, tokens: int) -> int | None:
    """Reserve `tokens`, or return None if they might not fit."""
    row = conn.execute(
        """
        INSERT INTO core.model_calls (run_id, reserved_tokens)
        SELECT r.id, %(tokens)s FROM core.runs r
        WHERE r.id = %(run)s AND r.token_budget >= %(tokens)s + (
          SELECT coalesce(sum(coalesce(used_tokens, reserved_tokens)), 0)
          FROM core.model_calls WHERE run_id = %(run)s)
        RETURNING id
        """,
        {"run": run_id, "tokens": tokens},
    ).fetchone()
    return row["id"] if row else None


def used_today(conn) -> int:
    """Tokens all runs took from the real model in 24 hours. Nobody else can add any until this commits."""
    return conn.execute("SELECT core.tokens_today() AS tokens").fetchone()["tokens"]


def settle(conn, call_id: int, used_tokens: int) -> None:
    """Swap the reservation for the real count. Unsettled calls stay fully charged."""
    conn.execute(
        "UPDATE core.model_calls SET used_tokens = %s WHERE id = %s", (used_tokens, call_id)
    )
