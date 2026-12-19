import base64
import os
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import httpx

from . import database as db

# Approximate per-1M-token blended pricing (USD) for observability cost estimation
MODEL_PRICING_PER_1M = {
    "openai/gpt-oss-120b": (0.15, 0.60),
    "llama-3.3-70b-versatile": (0.59, 0.79),
    "llama-3.1-8b-instant": (0.05, 0.08),
}


def init_telemetry_table() -> None:
    with db.get_conn() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS llm_traces (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                lead_id INTEGER,
                operation TEXT NOT NULL,
                model TEXT NOT NULL,
                latency_ms INTEGER DEFAULT 0,
                prompt_tokens INTEGER DEFAULT 0,
                completion_tokens INTEGER DEFAULT 0,
                total_tokens INTEGER DEFAULT 0,
                estimated_cost_usd REAL DEFAULT 0.0,
                quality_score REAL,
                status TEXT DEFAULT 'ok',
                detail TEXT DEFAULT '',
                created_at TEXT NOT NULL
            )
            """
        )


def estimate_cost(model: str, prompt_tokens: int, completion_tokens: int) -> float:
    in_rate, out_rate = MODEL_PRICING_PER_1M.get(model, (0.20, 0.60))
    return round((prompt_tokens / 1_000_000) * in_rate + (completion_tokens / 1_000_000) * out_rate, 6)


async def _export_to_langfuse(trace: Dict[str, Any]) -> None:
    pub = os.getenv("LANGFUSE_PUBLIC_KEY", "").strip()
    sec = os.getenv("LANGFUSE_SECRET_KEY", "").strip()
    host = os.getenv("LANGFUSE_HOST", "https://cloud.langfuse.com").rstrip("/")
    if not pub or not sec:
        return
    token = base64.b64encode(f"{pub}:{sec}".encode("utf-8")).decode("ascii")
    payload = {
        "batch": [
            {
                "id": str(uuid.uuid4()),
                "type": "trace-create",
                "timestamp": trace["created_at"],
                "body": {
                    "id": str(uuid.uuid4()),
                    "name": trace["operation"],
                    "metadata": {
                        "model": trace["model"],
                        "latency_ms": trace["latency_ms"],
                        "total_tokens": trace["total_tokens"],
                        "estimated_cost_usd": trace["estimated_cost_usd"],
                        "quality_score": trace["quality_score"],
                        "lead_id": trace["lead_id"],
                    },
                },
            }
        ]
    }
    try:
        async with httpx.AsyncClient(timeout=4.0) as client:
            await client.post(
                f"{host}/api/public/ingestion",
                headers={"Authorization": f"Basic {token}", "Content-Type": "application/json"},
                json=payload,
            )
    except Exception:
        pass


def record_llm_trace(
    operation: str,
    model: str,
    latency_ms: int,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    quality_score: Optional[float] = None,
    status: str = "ok",
    lead_id: Optional[int] = None,
    detail: str = "",
) -> Dict[str, Any]:
    init_telemetry_table()
    total_tokens = int(prompt_tokens) + int(completion_tokens)
    cost = estimate_cost(model, prompt_tokens, completion_tokens)
    now = datetime.now(timezone.utc).isoformat()
    with db.get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO llm_traces (
                lead_id, operation, model, latency_ms, prompt_tokens, completion_tokens,
                total_tokens, estimated_cost_usd, quality_score, status, detail, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                lead_id, operation, model, int(latency_ms), int(prompt_tokens), int(completion_tokens),
                total_tokens, cost, quality_score, status, detail[:220], now,
            ),
        )
        tid = cur.lastrowid
        row = conn.execute("SELECT * FROM llm_traces WHERE id = ?", (tid,)).fetchone()
    return dict(row)


def get_telemetry_summary(limit: int = 30) -> Dict[str, Any]:
    init_telemetry_table()
    with db.get_conn() as conn:
        agg = conn.execute(
            """
            SELECT
                COUNT(*) AS total_calls,
                COALESCE(AVG(latency_ms), 0) AS avg_latency_ms,
                COALESCE(SUM(total_tokens), 0) AS total_tokens,
                COALESCE(SUM(estimated_cost_usd), 0.0) AS total_cost_usd,
                COALESCE(AVG(CASE WHEN quality_score IS NOT NULL THEN quality_score END), 0) AS avg_quality_score,
                SUM(CASE WHEN status != 'ok' THEN 1 ELSE 0 END) AS error_calls
            FROM llm_traces
            """
        ).fetchone()
        rows = conn.execute("SELECT * FROM llm_traces ORDER BY id DESC LIMIT ?", (limit,)).fetchall()

    total_calls = int(agg["total_calls"] or 0)
    error_calls = int(agg["error_calls"] or 0)
    return {
        "total_calls": total_calls,
        "avg_latency_ms": round(float(agg["avg_latency_ms"] or 0), 1),
        "total_tokens": int(agg["total_tokens"] or 0),
        "total_cost_usd": round(float(agg["total_cost_usd"] or 0.0), 6),
        "avg_quality_score": round(float(agg["avg_quality_score"] or 0.0), 2),
        "error_rate_pct": round((error_calls / total_calls) * 100, 1) if total_calls else 0.0,
        "langfuse_enabled": bool(os.getenv("LANGFUSE_PUBLIC_KEY", "").strip() and os.getenv("LANGFUSE_SECRET_KEY", "").strip()),
        "recent_traces": [dict(r) for r in rows],
    }
