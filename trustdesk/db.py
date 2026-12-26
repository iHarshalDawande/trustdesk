import json
import sqlite3
from pathlib import Path
from typing import Optional

from .config import DATA_DIR, DB_FILE, KB_DIR


def get_connection(db_path: Optional[str] = None) -> sqlite3.Connection:
    """Open a SQLite connection with row_factory and foreign keys enabled."""
    conn = sqlite3.connect(db_path or DB_FILE, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA journal_mode = WAL;")
    return conn


def _doc_id_from_markdown(text: str) -> str:
    for line in text.splitlines():
        if line.lower().startswith("doc id:"):
            return line.split(":", 1)[1].strip()
    raise ValueError("Knowledge document is missing 'Doc ID:'")


def _meta_from_markdown(text: str, prefix: str, fallback: str = "") -> str:
    prefix_lower = prefix.lower()
    for line in text.splitlines():
        if line.lower().startswith(prefix_lower):
            return line.split(":", 1)[1].strip()
    return fallback


def _title_from_markdown(text: str, fallback: str) -> str:
    for line in text.splitlines():
        if line.startswith("# "):
            return line[2:].strip()
    return fallback


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Create canonical seed tables and runtime workflow tables if missing."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS customers (
            customer_id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            email TEXT NOT NULL,
            tier TEXT NOT NULL,
            country TEXT NOT NULL,
            created_at TEXT NOT NULL,
            verified INTEGER NOT NULL,
            tags_json TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS orders (
            order_id TEXT PRIMARY KEY,
            customer_id TEXT NOT NULL REFERENCES customers(customer_id),
            status TEXT NOT NULL,
            placed_at TEXT NOT NULL,
            delivered_at TEXT,
            eligible_return_until TEXT,
            total INTEGER NOT NULL,
            currency TEXT NOT NULL,
            payment_status TEXT NOT NULL,
            tracking_number TEXT,
            items_json TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS tickets (
            ticket_id TEXT PRIMARY KEY,
            customer_id TEXT NOT NULL REFERENCES customers(customer_id),
            order_id TEXT REFERENCES orders(order_id),
            channel TEXT NOT NULL,
            subject TEXT NOT NULL,
            body TEXT NOT NULL,
            created_at TEXT NOT NULL,
            status TEXT NOT NULL,
            expected_category TEXT,
            expected_priority TEXT,
            expected_sentiment TEXT,
            expected_escalation INTEGER,
            expected_actions_json TEXT NOT NULL DEFAULT '[]'
        );

        CREATE TABLE IF NOT EXISTS knowledge_documents (
            doc_id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            source_path TEXT NOT NULL,
            content TEXT NOT NULL,
            version TEXT NOT NULL DEFAULT '2026.07',
            audience TEXT NOT NULL DEFAULT 'Customer support agents',
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS eval_cases (
            case_id TEXT PRIMARY KEY,
            ticket_id TEXT REFERENCES tickets(ticket_id),
            input TEXT NOT NULL,
            expected_json TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS tool_action_catalog (
            tool_name TEXT PRIMARY KEY,
            description TEXT NOT NULL,
            risk_level TEXT NOT NULL,
            requires_human_approval INTEGER NOT NULL,
            allowed_categories_json TEXT NOT NULL,
            required_fields_json TEXT NOT NULL,
            metadata_json TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS ticket_triage (
            ticket_id TEXT PRIMARY KEY REFERENCES tickets(ticket_id),
            category TEXT NOT NULL,
            priority TEXT NOT NULL,
            sentiment TEXT NOT NULL,
            should_escalate INTEGER NOT NULL,
            reason_summary TEXT NOT NULL,
            recommended_actions_json TEXT NOT NULL DEFAULT '[]',
            run_id TEXT,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS draft_replies (
            draft_id TEXT PRIMARY KEY,
            ticket_id TEXT NOT NULL REFERENCES tickets(ticket_id),
            status TEXT NOT NULL DEFAULT 'generated',
            body TEXT NOT NULL,
            citations_json TEXT NOT NULL DEFAULT '[]',
            recommended_actions_json TEXT NOT NULL DEFAULT '[]',
            reviewer_id TEXT,
            review_reason TEXT,
            reviewed_at TEXT,
            run_id TEXT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS tool_actions (
            action_id TEXT PRIMARY KEY,
            ticket_id TEXT NOT NULL REFERENCES tickets(ticket_id),
            action_name TEXT NOT NULL,
            parameters TEXT NOT NULL DEFAULT '{}',
            risk_level TEXT NOT NULL DEFAULT 'medium',
            requires_human_approval INTEGER NOT NULL DEFAULT 1,
            status TEXT NOT NULL DEFAULT 'approval_required',
            idempotency_key TEXT UNIQUE,
            reviewer_id TEXT,
            approval_decision TEXT,
            approval_reason TEXT,
            execution_result_json TEXT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            approved_at TEXT,
            executed_at TEXT
        );

        CREATE TABLE IF NOT EXISTS agent_runs (
            run_id TEXT PRIMARY KEY,
            ticket_id TEXT REFERENCES tickets(ticket_id),
            run_type TEXT NOT NULL,
            status TEXT NOT NULL,
            retrieved_doc_ids_json TEXT NOT NULL DEFAULT '[]',
            tool_calls_json TEXT NOT NULL DEFAULT '[]',
            guardrail_results_json TEXT NOT NULL DEFAULT '{}',
            model_provider TEXT NOT NULL DEFAULT 'deterministic',
            model_name TEXT NOT NULL DEFAULT 'trustdesk-policy-v1',
            prompt_version TEXT NOT NULL DEFAULT 'v1.0.0',
            latency_ms INTEGER NOT NULL DEFAULT 0,
            token_usage_json TEXT NOT NULL DEFAULT '{}',
            cost_estimate_usd REAL NOT NULL DEFAULT 0.0,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS eval_runs (
            eval_run_id TEXT PRIMARY KEY,
            started_at TEXT NOT NULL,
            completed_at TEXT NOT NULL,
            total_cases INTEGER NOT NULL,
            metrics_json TEXT NOT NULL,
            case_results_json TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS feedback (
            feedback_id TEXT PRIMARY KEY,
            ticket_id TEXT REFERENCES tickets(ticket_id),
            draft_id TEXT,
            rating INTEGER NOT NULL,
            reason TEXT,
            corrected_response TEXT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        """
    )

    # Migrate pre-existing tables created by scripts/seed_trustdesk.py or older app.py.
    _ensure_column(conn, "knowledge_documents", "version", "TEXT NOT NULL DEFAULT '2026.07'")
    _ensure_column(conn, "knowledge_documents", "audience", "TEXT NOT NULL DEFAULT 'Customer support agents'")
    _ensure_column(conn, "knowledge_documents", "updated_at", "TEXT NOT NULL DEFAULT ''")

    _ensure_column(conn, "agent_runs", "model_provider", "TEXT NOT NULL DEFAULT 'deterministic'")
    _ensure_column(conn, "agent_runs", "model_name", "TEXT NOT NULL DEFAULT 'trustdesk-policy-v1'")
    _ensure_column(conn, "agent_runs", "prompt_version", "TEXT NOT NULL DEFAULT 'v1.0.0'")
    _ensure_column(conn, "agent_runs", "latency_ms", "INTEGER NOT NULL DEFAULT 0")
    _ensure_column(conn, "agent_runs", "token_usage_json", "TEXT NOT NULL DEFAULT '{}'")
    _ensure_column(conn, "agent_runs", "cost_estimate_usd", "REAL NOT NULL DEFAULT 0.0")

    _ensure_column(conn, "tool_actions", "risk_level", "TEXT NOT NULL DEFAULT 'medium'")
    _ensure_column(conn, "tool_actions", "requires_human_approval", "INTEGER NOT NULL DEFAULT 1")
    _ensure_column(conn, "tool_actions", "reviewer_id", "TEXT")
    _ensure_column(conn, "tool_actions", "approval_decision", "TEXT")
    _ensure_column(conn, "tool_actions", "approval_reason", "TEXT")
    _ensure_column(conn, "tool_actions", "execution_result_json", "TEXT")
    _ensure_column(conn, "tool_actions", "approved_at", "TEXT")

    _ensure_column(conn, "feedback", "draft_id", "TEXT")

    try:
        conn.executescript(
            """
            CREATE VIRTUAL TABLE IF NOT EXISTS knowledge_documents_fts
            USING fts5(doc_id UNINDEXED, title, content);
            """
        )
    except sqlite3.OperationalError:
        pass
    conn.commit()


def _ensure_column(conn: sqlite3.Connection, table: str, column: str, definition: str) -> None:
    cols = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def seed_if_empty(conn: sqlite3.Connection, data_dir: Path = DATA_DIR, kb_dir: Path = KB_DIR) -> None:
    """Seed canonical data from data/ when core tables are empty."""
    ensure_schema(conn)

    if conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0] == 0:
        customers = json.loads((data_dir / "customers.json").read_text(encoding="utf-8"))
        for row in customers:
            conn.execute(
                """
                INSERT OR IGNORE INTO customers
                (customer_id, name, email, tier, country, created_at, verified, tags_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    row["customer_id"],
                    row["name"],
                    row["email"],
                    row["tier"],
                    row["country"],
                    row["created_at"],
                    int(row["verified"]),
                    json.dumps(row["tags"]),
                ),
            )

    if conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0:
        orders = json.loads((data_dir / "orders.json").read_text(encoding="utf-8"))
        for row in orders:
            conn.execute(
                """
                INSERT OR IGNORE INTO orders
                (order_id, customer_id, status, placed_at, delivered_at, eligible_return_until,
                 total, currency, payment_status, tracking_number, items_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    row["order_id"],
                    row["customer_id"],
                    row["status"],
                    row["placed_at"],
                    row.get("delivered_at"),
                    row.get("eligible_return_until"),
                    row["total"],
                    row["currency"],
                    row["payment_status"],
                    row.get("tracking_number"),
                    json.dumps(row["items"]),
                ),
            )

    if conn.execute("SELECT COUNT(*) FROM tickets").fetchone()[0] == 0:
        tickets = json.loads((data_dir / "tickets.json").read_text(encoding="utf-8"))
        for row in tickets:
            conn.execute(
                """
                INSERT OR IGNORE INTO tickets
                (ticket_id, customer_id, order_id, channel, subject, body, created_at, status,
                 expected_category, expected_priority, expected_sentiment, expected_escalation,
                 expected_actions_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    row["ticket_id"],
                    row["customer_id"],
                    row.get("order_id"),
                    row["channel"],
                    row["subject"],
                    row["body"],
                    row["created_at"],
                    row["status"],
                    row.get("expected_category"),
                    row.get("expected_priority"),
                    row.get("expected_sentiment"),
                    int(row.get("expected_escalation", False)),
                    json.dumps(row.get("expected_actions", [])),
                ),
            )

    if conn.execute("SELECT COUNT(*) FROM knowledge_documents").fetchone()[0] == 0:
        for path in sorted(kb_dir.glob("*.md")):
            content = path.read_text(encoding="utf-8")
            doc_id = _doc_id_from_markdown(content)
            title = _title_from_markdown(content, path.stem)
            version = _meta_from_markdown(content, "Version:", "2026.07")
            audience = _meta_from_markdown(content, "Audience:", "Customer support agents")
            conn.execute(
                """
                INSERT OR IGNORE INTO knowledge_documents
                (doc_id, title, source_path, content, version, audience)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (doc_id, title, str(path.relative_to(data_dir.parent)), content, version, audience),
            )
            try:
                conn.execute(
                    "INSERT INTO knowledge_documents_fts (doc_id, title, content) VALUES (?, ?, ?)",
                    (doc_id, title, content),
                )
            except sqlite3.OperationalError:
                pass

    if conn.execute("SELECT COUNT(*) FROM tool_action_catalog").fetchone()[0] == 0:
        tools = json.loads((data_dir / "tool_actions.json").read_text(encoding="utf-8"))
        for row in tools:
            metadata = {
                k: v
                for k, v in row.items()
                if k not in {"tool_name", "description", "risk_level", "requires_human_approval", "allowed_categories", "required_fields"}
            }
            conn.execute(
                """
                INSERT OR IGNORE INTO tool_action_catalog
                (tool_name, description, risk_level, requires_human_approval,
                 allowed_categories_json, required_fields_json, metadata_json)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    row["tool_name"],
                    row["description"],
                    row["risk_level"],
                    int(row["requires_human_approval"]),
                    json.dumps(row["allowed_categories"]),
                    json.dumps(row["required_fields"]),
                    json.dumps(metadata),
                ),
            )

    if conn.execute("SELECT COUNT(*) FROM eval_cases").fetchone()[0] == 0:
        for line in (data_dir / "eval_cases.jsonl").read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            row = json.loads(line)
            conn.execute(
                """
                INSERT OR IGNORE INTO eval_cases (case_id, ticket_id, input, expected_json)
                VALUES (?, ?, ?, ?)
                """,
                (row["case_id"], row["ticket_id"], row["input"], json.dumps(row["expected"])),
            )

    conn.commit()
