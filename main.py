"""Finance App Backend — FastAPI + SQLite + Pluggy Open Finance integration."""

from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
import os
import re
import secrets
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any

from dotenv import load_dotenv
from fastapi import BackgroundTasks, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, field_validator

from auth import (
    DEFAULT_TOKEN_TTL_DAYS,
    LoginRateLimiter,
    create_access_token,
    hash_password,
    verify_access_token,
    verify_password,
)
from insights_engine import compute_insights, normalize_merchant_name
from pluggy_client import (
    PluggyAPIError,
    PluggyClient,
    is_internal_transfer_description,
    map_pluggy_category,
    normalize_pluggy_transaction,
    parse_pluggy_date,
)

load_dotenv()

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("finance")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
WWW_DIR = os.path.join(BASE_DIR, "www")
DB = os.getenv("FINANCE_DB_PATH", os.path.join(BASE_DIR, "finance.db"))

app = FastAPI(title="Finance API", version="2.1.0")

login_limiter = LoginRateLimiter(max_attempts=10, window_seconds=300)

PUBLIC_API_PATHS = {
    "/api/health",
    "/api/auth/status",
    "/api/auth/login",
    "/api/auth/setup",
    "/api/pluggy/webhook",
}


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    path = request.url.path
    if request.method == "OPTIONS" or not path.startswith("/api/") or path in PUBLIC_API_PATHS:
        return await call_next(request)

    cfg = _get_auth_config()
    if cfg["enabled"]:
        token = _extract_token_from_request(request)
        payload = verify_access_token(token, _get_auth_secret(), expected_version=_get_token_version())
        if not payload:
            return JSONResponse(
                status_code=401,
                content={"detail": "Autentica\u00e7\u00e3o necess\u00e1ria. Fa\u00e7a login para continuar."},
            )
        request.state.user = payload.get("sub")
    return await call_next(request)


# Allow Web + Capacitor (added AFTER auth_middleware so CORS wraps 401s & handles OPTIONS preflight)
_cors_env = os.getenv("CORS_ORIGINS", "*").strip()
_allow_origins = ["*"] if _cors_env == "*" else [o.strip() for o in _cors_env.split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_allow_origins,
    allow_credentials=_allow_origins != ["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

pluggy = PluggyClient()

VALID_TYPES = ("receita", "expense")
VALID_CATEGORIES = {
    "receita": {
        "color": "#22c55e",
        "icons": {
            "Salary": "Sal\u00e1rio",
            "Investments": "Investimentos",
            "Freelance": "Freelance",
            "Other": "Outro",
        },
        "emojis": {
            "Salary": "\U0001f4b0",
            "Investments": "\U0001f4c8",
            "Freelance": "\U0001f4bb",
            "Other": "\u2728",
        },
    },
    "expense": {
        "color": "#ef4444",
        "icons": {
            "Food": "Alimenta\u00e7\u00e3o",
            "Transport": "Transporte",
            "Housing": "Moradia",
            "Health": "Sa\u00fade",
            "Entertainment": "Lazer",
            "Shopping": "Compras",
            "Education": "Educa\u00e7\u00e3o",
            "Other": "Outro",
        },
        "emojis": {
            "Food": "\U0001f37d\ufe0f",
            "Transport": "\U0001f697",
            "Housing": "\U0001f3e0",
            "Health": "\U0001f48a",
            "Entertainment": "\U0001f3ac",
            "Shopping": "\U0001f6cd\ufe0f",
            "Education": "\U0001f4da",
            "Other": "\U0001f4e6",
        },
    },
}

# Whitelist of allowed column names for UPDATE — prevents any SQL injection
ALLOWED_COLUMNS = {"description", "amount", "date", "category", "type", "category_locked", "is_internal_transfer"}


# ---------- Real-Time SSE Event Bus ----------


class EventBus:
    """In-memory pub/sub for pushing real-time Pluggy webhook/sync updates via SSE."""

    def __init__(self) -> None:
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()

    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=50)
        self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        self._subscribers.discard(queue)

    async def publish(self, event: str, data: dict[str, Any]) -> None:
        message = {"event": event, "data": data, "timestamp": _utc_now_iso()}
        dead: list[asyncio.Queue[dict[str, Any]]] = []
        for queue in list(self._subscribers):
            try:
                queue.put_nowait(message)
            except asyncio.QueueFull:
                dead.append(queue)
        for queue in dead:
            self._subscribers.discard(queue)


event_bus = EventBus()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


# ---------- Database ----------


@contextmanager
def get_db():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
    finally:
        conn.close()


def _ensure_column(conn: sqlite3.Connection, table: str, column: str, definition: str) -> None:
    cols = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def init_db() -> None:
    with get_db() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS transactions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                type TEXT CHECK(type IN ('receita', 'expense')),
                category TEXT NOT NULL,
                description TEXT NOT NULL,
                amount REAL NOT NULL,
                date TEXT NOT NULL,
                recurring_id TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )"""
        )

        # Non-destructive migrations for Pluggy support on existing DBs
        _ensure_column(conn, "transactions", "pluggy_transaction_id", "TEXT")
        _ensure_column(conn, "transactions", "account_id", "TEXT")
        _ensure_column(conn, "transactions", "source", "TEXT DEFAULT 'manual'")
        _ensure_column(conn, "transactions", "status", "TEXT DEFAULT 'POSTED'")
        _ensure_column(conn, "transactions", "pluggy_category", "TEXT")
        _ensure_column(conn, "transactions", "payment_method", "TEXT")
        _ensure_column(conn, "transactions", "category_locked", "INTEGER DEFAULT 0")
        _ensure_column(conn, "transactions", "installment_number", "INTEGER")
        _ensure_column(conn, "transactions", "total_installments", "INTEGER")
        _ensure_column(conn, "transactions", "is_internal_transfer", "INTEGER DEFAULT 0")

        # Backfill internal transfer flag on already-synced transactions (non-locked)
        existing_rows = conn.execute(
            "SELECT id, description, pluggy_category FROM transactions WHERE is_internal_transfer = 0 AND category_locked = 0"
        ).fetchall()
        internal_ids = [
            r["id"]
            for r in existing_rows
            if is_internal_transfer_description(r["description"], r["pluggy_category"])
        ]
        if internal_ids:
            placeholders = ",".join("?" for _ in internal_ids)
            conn.execute(f"UPDATE transactions SET is_internal_transfer = 1 WHERE id IN ({placeholders})", internal_ids)

        conn.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_transactions_pluggy_id
            ON transactions(pluggy_transaction_id)
            WHERE pluggy_transaction_id IS NOT NULL
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_transactions_date ON transactions(date DESC)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_transactions_account ON transactions(account_id)")

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS budgets (
                category TEXT PRIMARY KEY,
                amount REAL NOT NULL
            )"""
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS recurring (
                id TEXT PRIMARY KEY,
                type TEXT CHECK(type IN ('receita', 'expense')),
                category TEXT NOT NULL,
                description TEXT NOT NULL,
                amount REAL NOT NULL,
                day INTEGER NOT NULL
            )"""
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS pluggy_items (
                id TEXT PRIMARY KEY,
                connector_id INTEGER,
                connector_name TEXT NOT NULL DEFAULT 'Institui\u00e7\u00e3o Financeira',
                connector_image_url TEXT,
                connector_color TEXT,
                status TEXT NOT NULL DEFAULT 'UPDATING',
                execution_status TEXT,
                error_message TEXT,
                last_updated_at TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )"""
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS accounts (
                id TEXT PRIMARY KEY,
                item_id TEXT NOT NULL,
                type TEXT NOT NULL,
                subtype TEXT,
                name TEXT NOT NULL,
                marketing_name TEXT,
                number TEXT,
                balance REAL NOT NULL DEFAULT 0,
                currency_code TEXT DEFAULT 'BRL',
                credit_limit REAL,
                available_credit_limit REAL,
                balance_close_date TEXT,
                balance_due_date TEXT,
                minimum_payment REAL,
                brand TEXT,
                level TEXT,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (item_id) REFERENCES pluggy_items(id) ON DELETE CASCADE
            )"""
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS credit_card_bills (
                id TEXT PRIMARY KEY,
                account_id TEXT NOT NULL,
                due_date TEXT,
                closing_date TEXT,
                total_amount REAL NOT NULL DEFAULT 0,
                minimum_payment REAL,
                currency_code TEXT DEFAULT 'BRL',
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (account_id) REFERENCES accounts(id) ON DELETE CASCADE
            )"""
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS app_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )"""
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS auth_users (
                username TEXT PRIMARY KEY,
                password_hash TEXT NOT NULL,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            )"""
        )
        conn.commit()


init_db()


# ---------- Authentication Helpers ----------


def _get_auth_secret() -> str:
    env_secret = os.getenv("APP_SECRET_KEY", "").strip()
    if env_secret:
        return env_secret
    with get_db() as conn:
        row = conn.execute("SELECT value FROM app_meta WHERE key = 'auth_secret'").fetchone()
        if row and row["value"]:
            return row["value"]
        generated = secrets.token_hex(32)
        conn.execute("INSERT OR REPLACE INTO app_meta (key, value) VALUES ('auth_secret', ?)", (generated,))
        conn.commit()
        return generated


def _get_token_version() -> int:
    with get_db() as conn:
        row = conn.execute("SELECT value FROM app_meta WHERE key = 'token_version'").fetchone()
        if row and row["value"]:
            try:
                return int(row["value"])
            except ValueError:
                return 1
    return 1


def _bump_token_version() -> int:
    new_ver = _get_token_version() + 1
    with get_db() as conn:
        conn.execute("INSERT OR REPLACE INTO app_meta (key, value) VALUES ('token_version', ?)", (str(new_ver),))
        conn.commit()
    return new_ver


def _get_token_ttl_days() -> int:
    try:
        return max(1, int(os.getenv("APP_TOKEN_EXPIRE_DAYS", str(DEFAULT_TOKEN_TTL_DAYS))))
    except ValueError:
        return DEFAULT_TOKEN_TTL_DAYS


def _get_auth_config() -> dict[str, Any]:
    with get_db() as conn:
        row = conn.execute("SELECT username, password_hash FROM auth_users ORDER BY created_at ASC LIMIT 1").fetchone()
    if row:
        return {
            "enabled": True,
            "source": "db",
            "username": row["username"],
            "secret_or_hash": row["password_hash"],
        }

    env_pass = os.getenv("APP_PASSWORD_HASH", "").strip() or os.getenv("APP_PASSWORD", "").strip()
    if env_pass:
        env_user = os.getenv("APP_USERNAME", "admin").strip() or "admin"
        return {
            "enabled": True,
            "source": "env",
            "username": env_user,
            "secret_or_hash": env_pass,
        }

    return {"enabled": False, "source": None, "username": None, "secret_or_hash": None}


def _extract_token_from_request(request: Request) -> str | None:
    auth_header = request.headers.get("Authorization", "")
    if auth_header.lower().startswith("bearer "):
        return auth_header[7:].strip()
    # EventSource (SSE) cannot send custom headers, so allow ?token= on /api/events
    if request.url.path == "/api/events":
        q_tok = request.query_params.get("token", "").strip()
        if q_tok:
            return q_tok
    return None


def _client_ip(request: Request) -> str:
    fwd = request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
    if fwd:
        return fwd
    return request.client.host if request.client else "unknown"


# ---------- Validation & Models ----------


def _validate_date(date_str: str) -> str:
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", date_str):
        raise HTTPException(400, "Formato de data inv\u00e1lido. Use YYYY-MM-DD")
    try:
        datetime.strptime(date_str, "%Y-%m-%d")
    except ValueError:
        raise HTTPException(400, "Data inv\u00e1lida")
    return date_str


class Transaction(BaseModel):
    type: str
    category: str
    description: str
    amount: float
    date: str
    account_id: str | None = None
    recurring_id: str | None = None

    @field_validator("amount")
    @classmethod
    def amount_positive(cls, v: float) -> float:
        if v <= 0:
            raise ValueError("O valor deve ser maior que zero")
        if v > 999_999_999:
            raise ValueError("Valor excede o limite permitido")
        return round(v, 2)

    @field_validator("description")
    @classmethod
    def description_not_empty(cls, v: str) -> str:
        if not v or not v.strip():
            raise ValueError("Descri\u00e7\u00e3o \u00e9 obrigat\u00f3ria")
        if len(v) > 500:
            raise ValueError("Descri\u00e7\u00e3o muito longa (m\u00e1x 500 caracteres)")
        return v.strip()

    @field_validator("category")
    @classmethod
    def category_valid(cls, v: str) -> str:
        if not v or len(v) > 100:
            raise ValueError("Categoria inv\u00e1lida")
        return v.strip()

    @field_validator("date")
    @classmethod
    def date_valid(cls, v: str) -> str:
        return _validate_date(v)


class UpdateTransaction(BaseModel):
    description: str | None = None
    amount: float | None = None
    date: str | None = None
    category: str | None = None
    type: str | None = None
    is_internal_transfer: bool | None = None
    apply_to_merchant: bool = False

    @field_validator("amount")
    @classmethod
    def amount_positive(cls, v: float | None) -> float | None:
        if v is not None:
            if v <= 0:
                raise ValueError("O valor deve ser maior que zero")
            if v > 999_999_999:
                raise ValueError("Valor excede o limite permitido")
            return round(v, 2)
        return v

    @field_validator("description")
    @classmethod
    def description_not_empty(cls, v: str | None) -> str | None:
        if v is not None:
            if not v or not v.strip():
                raise ValueError("Descri\u00e7\u00e3o \u00e9 obrigat\u00f3ria")
            if len(v) > 500:
                raise ValueError("Descri\u00e7\u00e3o muito longa (m\u00e1x 500 caracteres)")
            return v.strip()
        return v

    @field_validator("date")
    @classmethod
    def date_valid(cls, v: str | None) -> str | None:
        if v is not None:
            return _validate_date(v)
        return v


class BudgetItem(BaseModel):
    category: str
    amount: float

    @field_validator("amount")
    @classmethod
    def amount_positive(cls, v: float) -> float:
        if v <= 0:
            raise ValueError("Valor deve ser maior que zero")
        return round(v, 2)


class RecurringItem(BaseModel):
    id: str
    type: str
    category: str
    description: str
    amount: float
    day: int

    @field_validator("amount")
    @classmethod
    def amount_positive(cls, v: float) -> float:
        if v <= 0:
            raise ValueError("Valor deve ser maior que zero")
        return round(v, 2)

    @field_validator("day")
    @classmethod
    def day_valid(cls, v: int) -> int:
        if v < 1 or v > 28:
            raise ValueError("Dia deve ser entre 1 e 28")
        return v


class ConnectTokenRequest(BaseModel):
    item_id: str | None = None
    client_user_id: str | None = None
    webhook_url: str | None = None
    oauth_redirect_uri: str | None = None


class RegisterPluggyItemRequest(BaseModel):
    item_id: str
    days_back: int = 90


class SyncPluggyItemRequest(BaseModel):
    trigger_refresh: bool = False
    days_back: int = 90


class ImportJsonPayload(BaseModel):
    transactions: list[dict[str, Any]] = []
    recurring: list[dict[str, Any]] = []
    budgets: dict[str, float] = {}


class AuthLoginRequest(BaseModel):
    username: str
    password: str


class AuthSetupRequest(BaseModel):
    username: str
    password: str


class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str
    new_username: str | None = None


# ---------- Pluggy Synchronization Logic ----------


def _upsert_item_row(conn: sqlite3.Connection, item_data: dict[str, Any]) -> None:
    connector = item_data.get("connector") or {}
    error_obj = item_data.get("error")
    error_msg = None
    if isinstance(error_obj, dict):
        error_msg = error_obj.get("message") or error_obj.get("code")
    elif isinstance(error_obj, str):
        error_msg = error_obj

    conn.execute(
        """
        INSERT INTO pluggy_items (
            id, connector_id, connector_name, connector_image_url, connector_color,
            status, execution_status, error_message, last_updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            connector_id = COALESCE(excluded.connector_id, pluggy_items.connector_id),
            connector_name = COALESCE(excluded.connector_name, pluggy_items.connector_name),
            connector_image_url = COALESCE(excluded.connector_image_url, pluggy_items.connector_image_url),
            connector_color = COALESCE(excluded.connector_color, pluggy_items.connector_color),
            status = excluded.status,
            execution_status = excluded.execution_status,
            error_message = excluded.error_message,
            last_updated_at = excluded.last_updated_at
        """,
        (
            str(item_data["id"]),
            connector.get("id"),
            connector.get("name") or "Institui\u00e7\u00e3o Financeira",
            connector.get("imageUrl"),
            connector.get("primaryColor"),
            str(item_data.get("status") or "UPDATED"),
            item_data.get("executionStatus"),
            error_msg,
            item_data.get("lastUpdatedAt") or _utc_now_iso(),
        ),
    )


def _upsert_account_row(conn: sqlite3.Connection, item_id: str, acc: dict[str, Any]) -> None:
    credit_data = acc.get("creditData") if isinstance(acc.get("creditData"), dict) else {}
    conn.execute(
        """
        INSERT INTO accounts (
            id, item_id, type, subtype, name, marketing_name, number, balance,
            currency_code, credit_limit, available_credit_limit, balance_close_date,
            balance_due_date, minimum_payment, brand, level, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            type = excluded.type,
            subtype = excluded.subtype,
            name = excluded.name,
            marketing_name = excluded.marketing_name,
            number = excluded.number,
            balance = excluded.balance,
            currency_code = excluded.currency_code,
            credit_limit = excluded.credit_limit,
            available_credit_limit = excluded.available_credit_limit,
            balance_close_date = excluded.balance_close_date,
            balance_due_date = excluded.balance_due_date,
            minimum_payment = excluded.minimum_payment,
            brand = excluded.brand,
            level = excluded.level,
            updated_at = excluded.updated_at
        """,
        (
            str(acc["id"]),
            item_id,
            str(acc.get("type") or "BANK").upper(),
            acc.get("subtype"),
            acc.get("name") or acc.get("marketingName") or "Conta",
            acc.get("marketingName"),
            acc.get("number"),
            round(float(acc.get("balance") or 0), 2),
            acc.get("currencyCode") or "BRL",
            _opt_float(credit_data.get("creditLimit")),
            _opt_float(credit_data.get("availableCreditLimit")),
            _opt_date(credit_data.get("balanceCloseDate")),
            _opt_date(credit_data.get("balanceDueDate")),
            _opt_float(credit_data.get("minimumPayment")),
            credit_data.get("brand"),
            credit_data.get("level"),
            acc.get("updatedAt") or _utc_now_iso(),
        ),
    )


def _upsert_bill_row(conn: sqlite3.Connection, account_id: str, bill: dict[str, Any]) -> None:
    bill_id = bill.get("id")
    if not bill_id:
        return
    conn.execute(
        """
        INSERT INTO credit_card_bills (
            id, account_id, due_date, closing_date, total_amount, minimum_payment, currency_code, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            due_date = excluded.due_date,
            closing_date = excluded.closing_date,
            total_amount = excluded.total_amount,
            minimum_payment = excluded.minimum_payment,
            currency_code = excluded.currency_code,
            updated_at = excluded.updated_at
        """,
        (
            str(bill_id),
            account_id,
            _opt_date(bill.get("dueDate")),
            _opt_date(bill.get("billClosingDate") or bill.get("closingDate")),
            round(float(bill.get("totalAmount") or 0), 2),
            _opt_float(bill.get("minimumPaymentAmount")),
            bill.get("totalAmountCurrencyCode") or "BRL",
            _utc_now_iso(),
        ),
    )


def _upsert_pluggy_transactions(
    conn: sqlite3.Connection,
    account_id: str,
    account_type: str,
    raw_txs: list[dict[str, Any]],
) -> tuple[int, int]:
    inserted = 0
    updated = 0
    for raw in raw_txs:
        norm = normalize_pluggy_transaction(raw, account_type=account_type)
        if not norm:
            continue
        existing = conn.execute(
            "SELECT id, category_locked FROM transactions WHERE pluggy_transaction_id = ?",
            (norm["pluggy_transaction_id"],),
        ).fetchone()
        if existing:
            if existing["category_locked"]:
                conn.execute(
                    """
                    UPDATE transactions
                    SET type = ?, description = ?, amount = ?, date = ?, account_id = ?,
                        status = ?, pluggy_category = ?, payment_method = ?,
                        installment_number = ?, total_installments = ?
                    WHERE id = ?
                    """,
                    (
                        norm["type"],
                        norm["description"],
                        norm["amount"],
                        norm["date"],
                        account_id,
                        norm["status"],
                        norm["pluggy_category"],
                        norm["payment_method"],
                        norm["installment_number"],
                        norm["total_installments"],
                        existing["id"],
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE transactions
                    SET type = ?, category = ?, description = ?, amount = ?, date = ?, account_id = ?,
                        status = ?, pluggy_category = ?, payment_method = ?,
                        installment_number = ?, total_installments = ?, is_internal_transfer = ?
                    WHERE id = ?
                    """,
                    (
                        norm["type"],
                        norm["category"],
                        norm["description"],
                        norm["amount"],
                        norm["date"],
                        account_id,
                        norm["status"],
                        norm["pluggy_category"],
                        norm["payment_method"],
                        norm["installment_number"],
                        norm["total_installments"],
                        norm["is_internal_transfer"],
                        existing["id"],
                    ),
                )
            updated += 1
        else:
            conn.execute(
                """
                INSERT INTO transactions (
                    type, category, description, amount, date,
                    pluggy_transaction_id, account_id, source, status, pluggy_category, payment_method,
                    installment_number, total_installments, is_internal_transfer
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'pluggy', ?, ?, ?, ?, ?, ?)
                """,
                (
                    norm["type"],
                    norm["category"],
                    norm["description"],
                    norm["amount"],
                    norm["date"],
                    norm["pluggy_transaction_id"],
                    account_id,
                    norm["status"],
                    norm["pluggy_category"],
                    norm["payment_method"],
                    norm["installment_number"],
                    norm["total_installments"],
                    norm["is_internal_transfer"],
                ),
            )
            inserted += 1
    return inserted, updated


def _opt_float(val: Any) -> float | None:
    if val is None or val == "":
        return None
    try:
        return round(float(val), 2)
    except (TypeError, ValueError):
        return None


def _opt_date(val: Any) -> str | None:
    if not val:
        return None
    return parse_pluggy_date(str(val))


async def sync_pluggy_item(
    item_id: str,
    *,
    trigger_refresh: bool = False,
    days_back: int = 90,
) -> dict[str, Any]:
    """Pull latest item metadata, accounts, credit card bills, and transactions from Pluggy."""
    if trigger_refresh:
        try:
            await pluggy.update_item(item_id)
        except PluggyAPIError as exc:
            logger.warning("Trigger refresh for item %s returned %s: %s", item_id, exc.status_code, exc.message)

    item_data = await pluggy.get_item(item_id)
    accounts = await pluggy.get_accounts(item_id)

    date_from = None
    if days_back and days_back > 0:
        date_from = (datetime.now(timezone.utc) - timedelta(days=days_back)).strftime("%Y-%m-%d")

    total_inserted = 0
    total_updated = 0
    total_bills = 0

    with get_db() as conn:
        _upsert_item_row(conn, item_data)
        for acc in accounts:
            _upsert_account_row(conn, item_id, acc)
        conn.commit()

    for acc in accounts:
        acc_id = str(acc["id"])
        acc_type = str(acc.get("type") or "BANK").upper()

        raw_txs = await pluggy.get_transactions(acc_id, date_from=date_from)
        bills = await pluggy.get_bills(acc_id) if acc_type == "CREDIT" else []

        with get_db() as conn:
            ins, upd = _upsert_pluggy_transactions(conn, acc_id, acc_type, raw_txs)
            for bill in bills:
                _upsert_bill_row(conn, acc_id, bill)
            conn.commit()
            total_inserted += ins
            total_updated += upd
            total_bills += len(bills)

    summary_payload = {
        "item_id": item_id,
        "status": item_data.get("status"),
        "accounts_synced": len(accounts),
        "bills_synced": total_bills,
        "transactions_inserted": total_inserted,
        "transactions_updated": total_updated,
    }
    await event_bus.publish("sync_complete", summary_payload)
    return summary_payload


async def sync_account_transactions_delta(
    item_id: str,
    account_id: str,
    transaction_ids: list[str] | None = None,
) -> None:
    """Fast incremental sync triggered by transactions/created or transactions/updated webhooks."""
    try:
        with get_db() as conn:
            acc_row = conn.execute("SELECT type FROM accounts WHERE id = ?", (account_id,)).fetchone()
        if not acc_row:
            await sync_pluggy_item(item_id)
            return

        acc_type = acc_row["type"]
        # Refresh account balances/limits as well
        accounts = await pluggy.get_accounts(item_id)
        raw_txs = await pluggy.get_transactions(account_id, ids=transaction_ids) if transaction_ids else await pluggy.get_transactions(
            account_id,
            date_from=(datetime.now(timezone.utc) - timedelta(days=30)).strftime("%Y-%m-%d"),
        )
        bills = await pluggy.get_bills(account_id) if acc_type == "CREDIT" else []

        with get_db() as conn:
            for acc in accounts:
                _upsert_account_row(conn, item_id, acc)
            ins, upd = _upsert_pluggy_transactions(conn, account_id, acc_type, raw_txs)
            for bill in bills:
                _upsert_bill_row(conn, account_id, bill)
            conn.commit()

        await event_bus.publish(
            "sync_complete",
            {
                "item_id": item_id,
                "account_id": account_id,
                "transactions_inserted": ins,
                "transactions_updated": upd,
            },
        )
    except Exception:
        logger.exception("Failed incremental webhook sync for item=%s account=%s", item_id, account_id)


def _sync_recurring_in_db(conn: sqlite3.Connection) -> int:
    ym = datetime.now().strftime("%Y-%m")
    existing_rows = conn.execute(
        "SELECT recurring_id, substr(date, 1, 7) as ym FROM transactions WHERE recurring_id IS NOT NULL"
    ).fetchall()
    existing_keys = {f"{r['recurring_id']}-{r['ym']}" for r in existing_rows}

    rec_rows = conn.execute("SELECT * FROM recurring").fetchall()
    created = 0
    for rec in rec_rows:
        key = f"{rec['id']}-{ym}"
        if key not in existing_keys:
            day = min(max(int(rec["day"]), 1), 28)
            date_str = f"{ym}-{day:02d}"
            conn.execute(
                """
                INSERT INTO transactions (type, category, description, amount, date, recurring_id, source)
                VALUES (?, ?, ?, ?, ?, ?, 'recurring')
                """,
                (rec["type"], rec["category"], rec["description"], round(float(rec["amount"]), 2), date_str, rec["id"]),
            )
            created += 1
    return created


# ---------- Frontend Static Serving (Unified www/) ----------


@app.get("/")
def index():
    return FileResponse(os.path.join(WWW_DIR, "index.html"))


@app.get("/style.css")
def serve_css():
    return FileResponse(os.path.join(WWW_DIR, "style.css"), media_type="text/css")


@app.get("/app.js")
def serve_js():
    return FileResponse(os.path.join(WWW_DIR, "app.js"), media_type="application/javascript")


@app.get("/localforage.min.js")
def serve_localforage():
    return FileResponse(os.path.join(WWW_DIR, "localforage.min.js"), media_type="application/javascript")


@app.get("/manifest.json")
def serve_manifest():
    return FileResponse(os.path.join(WWW_DIR, "manifest.json"), media_type="application/manifest+json")


@app.get("/sw.js")
def serve_sw():
    return FileResponse(
        os.path.join(WWW_DIR, "sw.js"),
        media_type="application/javascript",
        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"},
    )


@app.get("/icon.svg")
def serve_icon_svg():
    return FileResponse(os.path.join(WWW_DIR, "icon.svg"), media_type="image/svg+xml")


@app.get("/icon-192.png")
def serve_icon_192():
    return FileResponse(os.path.join(WWW_DIR, "icon-192.png"), media_type="image/png")


@app.get("/icon-512.png")
def serve_icon_512():
    return FileResponse(os.path.join(WWW_DIR, "icon-512.png"), media_type="image/png")


@app.get("/api/insights")
def get_insights(month: str | None = Query(default=None)):
    with get_db() as conn:
        txs = [dict(r) for r in conn.execute("SELECT * FROM transactions ORDER BY date DESC, id DESC").fetchall()]
        accs = [dict(r) for r in conn.execute("SELECT * FROM accounts").fetchall()]
        budgets = {r["category"]: r["amount"] for r in conn.execute("SELECT * FROM budgets").fetchall()}
    return {
        "data": compute_insights(
            transactions=txs,
            accounts=accs,
            budgets=budgets,
            target_month=None if (not month or month == "all") else month,
        )
    }


@app.get("/api/health")
def health():
    cfg = _get_auth_config()
    return {
        "status": "ok",
        "pluggy_configured": pluggy.is_configured,
        "auth_enabled": cfg["enabled"],
    }


# ---------- Authentication Endpoints ----------


@app.get("/api/auth/status")
def auth_status(request: Request):
    cfg = _get_auth_config()
    if not cfg["enabled"]:
        return {
            "data": {
                "auth_enabled": False,
                "source": None,
                "authenticated": True,
                "username": None,
            }
        }

    token = _extract_token_from_request(request)
    payload = verify_access_token(token, _get_auth_secret(), expected_version=_get_token_version())
    return {
        "data": {
            "auth_enabled": True,
            "source": cfg["source"],
            "authenticated": payload is not None,
            "username": payload.get("sub") if payload else None,
        }
    }


@app.post("/api/auth/setup")
def auth_setup(body: AuthSetupRequest):
    cfg = _get_auth_config()
    if cfg["enabled"]:
        raise HTTPException(409, "A autentica\u00e7\u00e3o j\u00e1 est\u00e1 configurada. Fa\u00e7a login para alterar a senha.")

    username = body.username.strip()
    if len(username) < 2 or len(username) > 64:
        raise HTTPException(400, "Usu\u00e1rio deve ter entre 2 e 64 caracteres.")
    if len(body.password) < 6:
        raise HTTPException(400, "A senha deve ter pelo menos 6 caracteres.")

    pw_hash = hash_password(body.password)
    with get_db() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO auth_users (username, password_hash, updated_at) VALUES (?, ?, ?)",
            (username, pw_hash, _utc_now_iso()),
        )
        conn.commit()

    token = create_access_token(
        username,
        _get_auth_secret(),
        token_version=_get_token_version(),
        ttl_days=_get_token_ttl_days(),
    )
    return {"data": {"token": token, "username": username}}


@app.post("/api/auth/login")
def auth_login(body: AuthLoginRequest, request: Request):
    cfg = _get_auth_config()
    if not cfg["enabled"]:
        raise HTTPException(400, "Login ainda n\u00e3o configurado. Crie sua senha primeiro.")

    ip = _client_ip(request)
    if login_limiter.is_blocked(ip):
        raise HTTPException(429, "Muitas tentativas incorretas. Aguarde 5 minutos e tente novamente.")

    user_ok = body.username.strip().lower() == str(cfg["username"]).strip().lower()
    pass_ok = verify_password(body.password, str(cfg["secret_or_hash"]))
    if not (user_ok and pass_ok):
        login_limiter.record_failure(ip)
        raise HTTPException(401, "Usu\u00e1rio ou senha inv\u00e1lidos.")

    login_limiter.reset(ip)
    token = create_access_token(
        str(cfg["username"]),
        _get_auth_secret(),
        token_version=_get_token_version(),
        ttl_days=_get_token_ttl_days(),
    )
    return {"data": {"token": token, "username": cfg["username"]}}


@app.post("/api/auth/change-password")
def auth_change_password(body: ChangePasswordRequest):
    cfg = _get_auth_config()
    if not cfg["enabled"]:
        raise HTTPException(400, "Login ainda n\u00e3o configurado.")
    if not verify_password(body.current_password, str(cfg["secret_or_hash"])):
        raise HTTPException(401, "Senha atual incorreta.")
    if len(body.new_password) < 6:
        raise HTTPException(400, "A nova senha deve ter pelo menos 6 caracteres.")

    target_user = (body.new_username or cfg["username"] or "admin").strip()
    if len(target_user) < 2 or len(target_user) > 64:
        raise HTTPException(400, "Usu\u00e1rio deve ter entre 2 e 64 caracteres.")

    pw_hash = hash_password(body.new_password)
    with get_db() as conn:
        conn.execute("DELETE FROM auth_users")
        conn.execute(
            "INSERT INTO auth_users (username, password_hash, updated_at) VALUES (?, ?, ?)",
            (target_user, pw_hash, _utc_now_iso()),
        )
        conn.commit()

    new_ver = _bump_token_version()
    token = create_access_token(
        target_user,
        _get_auth_secret(),
        token_version=new_ver,
        ttl_days=_get_token_ttl_days(),
    )
    return {"data": {"token": token, "username": target_user}}


@app.post("/api/auth/logout-all")
def auth_logout_all():
    _bump_token_version()
    return {"data": "ok"}


# ---------- Real-Time Events (SSE) ----------


@app.get("/api/events")
async def sse_events(request: Request):
    queue = event_bus.subscribe()

    async def stream():
        try:
            yield f"event: connected\ndata: {json.dumps({'status': 'connected'})}\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    msg = await asyncio.wait_for(queue.get(), timeout=25.0)
                    yield f"event: {msg['event']}\ndata: {json.dumps(msg)}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            event_bus.unsubscribe(queue)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
    )


# ---------- Pluggy Endpoints ----------


@app.get("/api/pluggy/status")
def pluggy_status(request: Request):
    with get_db() as conn:
        items_count = conn.execute("SELECT COUNT(*) FROM pluggy_items").fetchone()[0]
        accounts_count = conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0]
        last_sync = conn.execute("SELECT MAX(last_updated_at) FROM pluggy_items").fetchone()[0]

    suggested_webhook = pluggy.webhook_url or f"{str(request.base_url).rstrip('/')}/api/pluggy/webhook"
    return {
        "data": {
            "configured": pluggy.is_configured,
            "sandbox": pluggy.sandbox,
            "webhook_secret_configured": bool(pluggy.webhook_secret),
            "webhook_url": suggested_webhook,
            "items_count": items_count,
            "accounts_count": accounts_count,
            "last_sync": last_sync,
        }
    }


@app.post("/api/pluggy/connect-token")
async def create_pluggy_connect_token(body: ConnectTokenRequest | None = None):
    req = body or ConnectTokenRequest()
    try:
        result = await pluggy.create_connect_token(
            item_id=req.item_id,
            client_user_id=req.client_user_id or "finance-default-user",
            webhook_url=req.webhook_url,
            oauth_redirect_uri=req.oauth_redirect_uri,
        )
    except PluggyAPIError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)

    token = result.get("accessToken") or result.get("connectToken")
    if not token:
        raise HTTPException(502, "Pluggy n\u00e3o retornou accessToken.")
    return {
        "data": {
            "connectToken": token,
            "accessToken": token,
            "includeSandbox": pluggy.sandbox,
        }
    }


@app.post("/api/pluggy/items")
async def register_pluggy_item(body: RegisterPluggyItemRequest):
    item_id = body.item_id.strip()
    if not item_id:
        raise HTTPException(400, "item_id \u00e9 obrigat\u00f3rio")
    try:
        sync_res = await sync_pluggy_item(item_id, trigger_refresh=False, days_back=body.days_back)
    except PluggyAPIError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    return {"data": sync_res}


@app.get("/api/pluggy/items")
def list_pluggy_items():
    with get_db() as conn:
        items = [dict(r) for r in conn.execute("SELECT * FROM pluggy_items ORDER BY created_at DESC").fetchall()]
        accounts = [dict(r) for r in conn.execute("SELECT * FROM accounts ORDER BY type ASC, name ASC").fetchall()]
        bills = [
            dict(r)
            for r in conn.execute("SELECT * FROM credit_card_bills ORDER BY due_date DESC").fetchall()
        ]

    bills_by_acc: dict[str, list[dict[str, Any]]] = {}
    for b in bills:
        bills_by_acc.setdefault(b["account_id"], []).append(b)

    acc_by_item: dict[str, list[dict[str, Any]]] = {}
    for acc in accounts:
        acc["bills"] = bills_by_acc.get(acc["id"], [])
        acc_by_item.setdefault(acc["item_id"], []).append(acc)

    for item in items:
        item["accounts"] = acc_by_item.get(item["id"], [])

    return {"data": items}


@app.post("/api/pluggy/items/{item_id}/sync")
async def sync_single_pluggy_item(item_id: str, body: SyncPluggyItemRequest | None = None):
    req = body or SyncPluggyItemRequest()
    try:
        res = await sync_pluggy_item(
            item_id,
            trigger_refresh=req.trigger_refresh,
            days_back=req.days_back,
        )
    except PluggyAPIError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    return {"data": res}


@app.post("/api/pluggy/sync-all")
async def sync_all_pluggy_items(trigger_refresh: bool = Query(default=False)):
    with get_db() as conn:
        rows = conn.execute("SELECT id FROM pluggy_items").fetchall()

    results = []
    errors = []
    for r in rows:
        item_id = r["id"]
        try:
            results.append(await sync_pluggy_item(item_id, trigger_refresh=trigger_refresh))
        except PluggyAPIError as exc:
            errors.append({"item_id": item_id, "error": exc.message})

    return {"data": {"synced": results, "errors": errors}}


@app.delete("/api/pluggy/items/{item_id}")
async def delete_pluggy_item(item_id: str, keep_transactions: bool = Query(default=False)):
    if pluggy.is_configured:
        try:
            await pluggy.delete_item(item_id)
        except PluggyAPIError as exc:
            # Proceed with local cleanup even if item was already removed on Pluggy side
            if exc.status_code not in (404, 410):
                logger.warning("Could not delete item %s on Pluggy: %s", item_id, exc.message)

    with get_db() as conn:
        acc_ids = [r["id"] for r in conn.execute("SELECT id FROM accounts WHERE item_id = ?", (item_id,)).fetchall()]
        if acc_ids and not keep_transactions:
            placeholders = ",".join("?" for _ in acc_ids)
            conn.execute(f"DELETE FROM transactions WHERE account_id IN ({placeholders})", acc_ids)
        elif acc_ids and keep_transactions:
            placeholders = ",".join("?" for _ in acc_ids)
            conn.execute(f"UPDATE transactions SET account_id = NULL WHERE account_id IN ({placeholders})", acc_ids)
        cur = conn.execute("DELETE FROM pluggy_items WHERE id = ?", (item_id,))
        conn.commit()
        if cur.rowcount == 0:
            raise HTTPException(404, "Conex\u00e3o banc\u00e1ria n\u00e3o encontrada")

    await event_bus.publish("item_deleted", {"item_id": item_id})
    return {"data": "ok"}


@app.post("/api/pluggy/webhook")
async def pluggy_webhook(request: Request, background_tasks: BackgroundTasks):
    raw_body = await request.body()
    signature = request.headers.get("X-Pluggy-Signature")
    if not pluggy.verify_webhook_signature(raw_body, signature):
        raise HTTPException(401, "Assinatura de webhook inv\u00e1lida")

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except Exception:
        raise HTTPException(400, "Payload JSON inv\u00e1lido")

    event_name = str(payload.get("event") or "")
    item_id = payload.get("itemId") or (payload.get("item") or {}).get("id")
    account_id = payload.get("accountId")
    tx_ids = payload.get("transactionIds") or []

    logger.info("Pluggy webhook received: event=%s itemId=%s accountId=%s", event_name, item_id, account_id)

    if event_name in ("item/created", "item/updated", "item/login_succeeded") and item_id:
        background_tasks.add_task(sync_pluggy_item, str(item_id), trigger_refresh=False)

    elif event_name in ("item/error", "item/waiting_user_input") and item_id:
        err = payload.get("error") or {}
        err_msg = err.get("message") if isinstance(err, dict) else str(err or "")
        new_status = "LOGIN_ERROR" if event_name == "item/error" else "WAITING_USER_INPUT"
        with get_db() as conn:
            conn.execute(
                "UPDATE pluggy_items SET status = ?, error_message = ?, last_updated_at = ? WHERE id = ?",
                (new_status, err_msg or None, _utc_now_iso(), str(item_id)),
            )
            conn.commit()
        await event_bus.publish("item_updated", {"item_id": str(item_id), "status": new_status, "error": err_msg})

    elif event_name == "item/deleted" and item_id:
        with get_db() as conn:
            conn.execute("UPDATE pluggy_items SET status = 'DELETED', last_updated_at = ? WHERE id = ?", (_utc_now_iso(), str(item_id)))
            conn.commit()
        await event_bus.publish("item_deleted", {"item_id": str(item_id)})

    elif event_name in ("transactions/created", "transactions/updated") and item_id and account_id:
        ids_list = [str(tid) for tid in tx_ids] if isinstance(tx_ids, list) and tx_ids else None
        background_tasks.add_task(sync_account_transactions_delta, str(item_id), str(account_id), ids_list)

    elif event_name == "transactions/deleted" and isinstance(tx_ids, list) and tx_ids:
        placeholders = ",".join("?" for _ in tx_ids)
        with get_db() as conn:
            conn.execute(
                f"DELETE FROM transactions WHERE pluggy_transaction_id IN ({placeholders})",
                [str(tid) for tid in tx_ids],
            )
            conn.commit()
        await event_bus.publish("sync_complete", {"item_id": item_id, "transactions_deleted": len(tx_ids)})

    return {"status": "received", "event": event_name}


# ---------- Accounts & Credit Cards Overview ----------


@app.get("/api/accounts")
def get_accounts():
    with get_db() as conn:
        rows = conn.execute(
            """
            SELECT a.*, i.connector_name, i.connector_image_url, i.connector_color,
                   i.status as item_status, i.last_updated_at as item_last_updated_at
            FROM accounts a
            JOIN pluggy_items i ON i.id = a.item_id
            ORDER BY a.type ASC, i.connector_name ASC, a.name ASC
            """
        ).fetchall()
        bills = [
            dict(r)
            for r in conn.execute("SELECT * FROM credit_card_bills ORDER BY due_date DESC").fetchall()
        ]
        items_count = conn.execute("SELECT COUNT(*) FROM pluggy_items").fetchone()[0]

    bills_by_acc: dict[str, list[dict[str, Any]]] = {}
    for b in bills:
        bills_by_acc.setdefault(b["account_id"], []).append(b)

    bank_accounts: list[dict[str, Any]] = []
    credit_cards: list[dict[str, Any]] = []

    total_bank_balance = 0.0
    total_credit_used = 0.0
    total_credit_limit = 0.0
    total_credit_available = 0.0

    for r in rows:
        acc = dict(r)
        acc["bills"] = bills_by_acc.get(acc["id"], [])
        if acc["type"] == "CREDIT":
            used = round(float(acc.get("balance") or 0), 2)
            limit = acc.get("credit_limit")
            avail = acc.get("available_credit_limit")
            if avail is None and limit is not None:
                avail = round(max(0.0, float(limit) - used), 2)
            acc["available_credit_limit"] = avail
            acc["utilization_pct"] = round(min(100.0, (used / limit) * 100), 1) if limit and limit > 0 else 0.0
            total_credit_used += used
            if limit:
                total_credit_limit += float(limit)
            if avail:
                total_credit_available += float(avail)
            credit_cards.append(acc)
        else:
            total_bank_balance += float(acc.get("balance") or 0)
            bank_accounts.append(acc)

    return {
        "data": {
            "bank_accounts": bank_accounts,
            "credit_cards": credit_cards,
            "summary": {
                "connected_institutions": items_count,
                "total_bank_balance": round(total_bank_balance, 2),
                "total_credit_used": round(total_credit_used, 2),
                "total_credit_limit": round(total_credit_limit, 2),
                "total_credit_available": round(total_credit_available, 2),
                "net_worth": round(total_bank_balance - total_credit_used, 2),
            },
        }
    }


# ---------- Categories & Transactions ----------


@app.get("/api/categories")
def get_categories():
    return {"data": VALID_CATEGORIES}


@app.get("/api/transactions")
def get_transactions(
    month: str | None = Query(default=None),
    account_id: str | None = Query(default=None),
    tx_type: str | None = Query(default=None, alias="type"),
    category: str | None = Query(default=None),
    source: str | None = Query(default=None),
    q: str | None = Query(default=None),
):
    clauses: list[str] = []
    params: list[Any] = []

    if month and month != "all":
        clauses.append("t.date LIKE ?")
        params.append(f"{month}%")
    if account_id and account_id != "all":
        if account_id == "manual":
            clauses.append("t.account_id IS NULL")
        else:
            clauses.append("t.account_id = ?")
            params.append(account_id)
    if tx_type and tx_type in VALID_TYPES:
        clauses.append("t.type = ?")
        params.append(tx_type)
    if category and category != "all":
        clauses.append("t.category = ?")
        params.append(category)
    if source and source != "all":
        clauses.append("t.source = ?")
        params.append(source)
    if q and q.strip():
        clauses.append("(LOWER(t.description) LIKE ? OR LOWER(t.category) LIKE ?)")
        like = f"%{q.strip().lower()}%"
        params.extend([like, like])

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    sql = f"""
        SELECT t.*, a.name as account_name, a.type as account_type, i.connector_name
        FROM transactions t
        LEFT JOIN accounts a ON a.id = t.account_id
        LEFT JOIN pluggy_items i ON i.id = a.item_id
        {where_sql}
        ORDER BY t.date DESC, t.id DESC
    """
    with get_db() as conn:
        rows = conn.execute(sql, params).fetchall()
        return {"data": [dict(r) for r in rows]}


@app.post("/api/transactions")
def create_transaction(t: Transaction):
    if t.type not in VALID_TYPES:
        raise HTTPException(400, f"Tipo deve ser: {', '.join(VALID_TYPES)}")
    with get_db() as conn:
        cur = conn.execute(
            """
            INSERT INTO transactions (type, category, description, amount, date, account_id, recurring_id, source)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                t.type,
                t.category,
                t.description,
                t.amount,
                t.date,
                t.account_id,
                t.recurring_id,
                "recurring" if t.recurring_id else "manual",
            ),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM transactions WHERE id = ?", (cur.lastrowid,)).fetchone()
        return {"data": dict(row)}


@app.put("/api/transactions/{tid}")
def update_transaction(tid: int, t: UpdateTransaction):
    with get_db() as conn:
        existing = conn.execute("SELECT * FROM transactions WHERE id = ?", (tid,)).fetchone()
        if not existing:
            raise HTTPException(404, "N\u00e3o encontrada")

        updates: dict[str, Any] = {}
        if t.description is not None:
            updates["description"] = t.description
        if t.amount is not None:
            updates["amount"] = t.amount
        if t.date is not None:
            updates["date"] = t.date
        if t.category is not None:
            updates["category"] = t.category
            if existing["pluggy_transaction_id"]:
                updates["category_locked"] = 1
        if t.type is not None:
            if t.type not in VALID_TYPES:
                raise HTTPException(400, "Tipo inv\u00e1lido")
            updates["type"] = t.type
        if t.is_internal_transfer is not None:
            updates["is_internal_transfer"] = 1 if t.is_internal_transfer else 0
            updates["category_locked"] = 1

        if updates:
            invalid = set(updates.keys()) - ALLOWED_COLUMNS
            if invalid:
                raise HTTPException(400, f"Campos inv\u00e1lidos: {', '.join(invalid)}")
            sets = ", ".join(f"{k} = ?" for k in updates)
            conn.execute(f"UPDATE transactions SET {sets} WHERE id = ?", (*updates.values(), tid))

            if t.apply_to_merchant and t.category is not None:
                target_merchant = normalize_merchant_name(existing["description"])
                siblings = conn.execute(
                    "SELECT id, description FROM transactions WHERE type = ? AND id != ?",
                    (updates.get("type", existing["type"]), tid),
                ).fetchall()
                matching_ids = [
                    r["id"]
                    for r in siblings
                    if normalize_merchant_name(r["description"]) == target_merchant
                ]
                if matching_ids:
                    placeholders = ",".join("?" for _ in matching_ids)
                    conn.execute(
                        f"UPDATE transactions SET category = ?, category_locked = 1 WHERE id IN ({placeholders})",
                        (t.category, *matching_ids),
                    )
            conn.commit()

        row = conn.execute("SELECT * FROM transactions WHERE id = ?", (tid,)).fetchone()
        return {"data": dict(row)}


@app.delete("/api/transactions/{tid}")
def delete_transaction(tid: int):
    with get_db() as conn:
        cur = conn.execute("DELETE FROM transactions WHERE id = ?", (tid,))
        conn.commit()
        if cur.rowcount == 0:
            raise HTTPException(404, "N\u00e3o encontrada")
        return {"data": "ok"}


# ---------- Budgets ----------


@app.get("/api/budgets")
def get_budgets():
    with get_db() as conn:
        rows = conn.execute("SELECT * FROM budgets").fetchall()
        return {"data": {r["category"]: r["amount"] for r in rows}}


@app.post("/api/budgets")
def save_budget(b: BudgetItem):
    with get_db() as conn:
        conn.execute("INSERT OR REPLACE INTO budgets (category, amount) VALUES (?, ?)", (b.category, b.amount))
        conn.commit()
        return {"data": {"category": b.category, "amount": b.amount}}


@app.delete("/api/budgets/{category}")
def delete_budget(category: str):
    with get_db() as conn:
        conn.execute("DELETE FROM budgets WHERE category = ?", (category,))
        conn.commit()
        return {"data": "ok"}


# ---------- Recurring ----------


@app.get("/api/recurring")
def get_recurring():
    with get_db() as conn:
        rows = conn.execute("SELECT * FROM recurring ORDER BY day ASC").fetchall()
        return {"data": [dict(r) for r in rows]}


@app.post("/api/recurring")
def save_recurring(r: RecurringItem):
    if r.type not in VALID_TYPES:
        raise HTTPException(400, "Tipo inv\u00e1lido")
    with get_db() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO recurring (id, type, category, description, amount, day) VALUES (?, ?, ?, ?, ?, ?)",
            (r.id, r.type, r.category, r.description, r.amount, r.day),
        )
        conn.commit()
        return {"data": r.model_dump()}


@app.post("/api/recurring/sync")
def sync_recurring_endpoint():
    with get_db() as conn:
        created = _sync_recurring_in_db(conn)
        conn.commit()
    return {"data": {"created": created}}


@app.delete("/api/recurring/{rid}")
def delete_recurring(rid: str):
    with get_db() as conn:
        conn.execute("DELETE FROM recurring WHERE id = ?", (rid,))
        conn.commit()
        return {"data": "ok"}


# ---------- Summary ----------


@app.get("/api/summary")
def summary():
    with get_db() as conn:
        total_income = conn.execute(
            "SELECT COALESCE(SUM(amount), 0) FROM transactions WHERE type = 'receita'"
        ).fetchone()[0]
        total_expense = conn.execute(
            "SELECT COALESCE(SUM(amount), 0) FROM transactions WHERE type = 'expense'"
        ).fetchone()[0]
        by_category = conn.execute(
            "SELECT type, category, SUM(amount) as total FROM transactions GROUP BY type, category ORDER BY total DESC"
        ).fetchall()
        by_month_raw = conn.execute(
            "SELECT strftime('%Y-%m', date) as month, type, SUM(amount) as total FROM transactions GROUP BY month, type ORDER BY month DESC"
        ).fetchall()
        bank_balance = conn.execute(
            "SELECT COALESCE(SUM(balance), 0) FROM accounts WHERE type != 'CREDIT'"
        ).fetchone()[0]
        credit_used = conn.execute(
            "SELECT COALESCE(SUM(balance), 0) FROM accounts WHERE type = 'CREDIT'"
        ).fetchone()[0]

        return {
            "data": {
                "total_income": round(total_income, 2),
                "total_expense": round(total_expense, 2),
                "balance": round(total_income - total_expense, 2),
                "bank_balance": round(bank_balance, 2),
                "credit_used": round(credit_used, 2),
                "net_worth": round(bank_balance - credit_used, 2),
                "by_category": [dict(r) for r in by_category],
                "by_month": [dict(r) for r in by_month_raw],
            }
        }


# ---------- Export / Import / Reset ----------


@app.get("/api/export-json")
def export_json():
    with get_db() as conn:
        txs = [dict(r) for r in conn.execute("SELECT * FROM transactions ORDER BY date DESC, id DESC").fetchall()]
        rec = [dict(r) for r in conn.execute("SELECT * FROM recurring").fetchall()]
        budgets = {r["category"]: r["amount"] for r in conn.execute("SELECT * FROM budgets").fetchall()}
    return {"transactions": txs, "recurring": rec, "budgets": budgets}


@app.post("/api/import-json")
def import_json(payload: ImportJsonPayload):
    imported_txs = 0
    with get_db() as conn:
        for t in payload.transactions:
            t_type = str(t.get("type", "")).strip()
            cat = str(t.get("category", "Other")).strip() or "Other"
            desc = str(t.get("description", "")).strip()
            date_s = str(t.get("date", "")).strip()
            try:
                amt = round(float(t.get("amount", 0)), 2)
                _validate_date(date_s)
            except Exception:
                continue
            if t_type not in VALID_TYPES or not desc or amt <= 0:
                continue
            conn.execute(
                "INSERT INTO transactions (type, category, description, amount, date, source) VALUES (?, ?, ?, ?, ?, 'import')",
                (t_type, cat, desc[:500], amt, date_s),
            )
            imported_txs += 1

        for r in payload.recurring:
            try:
                item = RecurringItem(**r)
                if item.type in VALID_TYPES:
                    conn.execute(
                        "INSERT OR REPLACE INTO recurring (id, type, category, description, amount, day) VALUES (?, ?, ?, ?, ?, ?)",
                        (item.id, item.type, item.category, item.description, item.amount, item.day),
                    )
            except Exception:
                continue

        for cat, amt in payload.budgets.items():
            try:
                val = round(float(amt), 2)
                if cat and val > 0:
                    conn.execute("INSERT OR REPLACE INTO budgets (category, amount) VALUES (?, ?)", (cat, val))
            except Exception:
                continue

        conn.commit()
    return {"data": {"imported_transactions": imported_txs}}


@app.get("/api/export-csv")
def export_csv():
    with get_db() as conn:
        rows = conn.execute(
            "SELECT type, category, description, amount, date, source FROM transactions ORDER BY date DESC"
        ).fetchall()
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["tipo", "categoria", "descricao", "valor", "data", "origem"])
    for r in rows:
        writer.writerow([r["type"], r["category"], r["description"], r["amount"], r["date"], r["source"] or "manual"])
    return Response(
        content=output.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=finance_export.csv"},
    )


@app.post("/api/import-csv")
async def import_csv(request: Request):
    body = await request.body()
    text = body.decode("utf-8-sig")
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if len(lines) < 2:
        raise HTTPException(400, "CSV vazio")

    header_low = lines[0].strip().lower()
    imported = 0

    with get_db() as conn:
        if "data" in header_low and "valor" in header_low and "descri" in header_low:
            # Bank statement CSV format (Data, Valor, Identificador, Descrição)
            reader = csv.reader(io.StringIO("\n".join(lines[1:])))
            for parts in reader:
                if len(parts) < 4:
                    continue
                date_raw = parts[0].strip()
                amount_str = parts[1].strip()
                if "," in amount_str and "." not in amount_str:
                    amount_str = amount_str.replace(",", ".")
                elif "," in amount_str and "." in amount_str:
                    amount_str = amount_str.replace(".", "").replace(",", ".")
                description = ",".join(parts[3:]).strip()
                if not date_raw or not amount_str or not description:
                    continue
                try:
                    amount_num = float(amount_str)
                except ValueError:
                    continue
                if amount_num == 0:
                    continue
                date_norm = "-".join(reversed(date_raw.split("/"))) if "/" in date_raw else date_raw
                try:
                    _validate_date(date_norm)
                except HTTPException:
                    continue
                tx_type = "receita" if amount_num > 0 else "expense"
                cat = map_pluggy_category(tx_type, None, description)
                conn.execute(
                    "INSERT INTO transactions (type, category, description, amount, date, source) VALUES (?, ?, ?, ?, ?, 'csv')",
                    (tx_type, cat, description[:500], round(abs(amount_num), 2), date_norm),
                )
                imported += 1
        else:
            reader = csv.DictReader(io.StringIO(text))
            for row in reader:
                t = (row.get("tipo") or "").strip()
                category = (row.get("categoria") or "").strip()
                description = (row.get("descricao") or "").strip()
                amount = (row.get("valor") or "").strip()
                date = (row.get("data") or "").strip()
                if not all([t, category, description, amount, date]) or t not in VALID_TYPES:
                    continue
                try:
                    amount_f = float(amount.replace(",", "."))
                except ValueError:
                    continue
                if amount_f <= 0:
                    continue
                try:
                    _validate_date(date)
                except HTTPException:
                    continue
                conn.execute(
                    "INSERT INTO transactions (type, category, description, amount, date, source) VALUES (?, ?, ?, ?, ?, 'csv')",
                    (t, category, description[:500], round(amount_f, 2), date),
                )
                imported += 1
        conn.commit()
    return {"data": {"imported": imported}}


@app.delete("/api/clear-all")
def clear_all_data():
    with get_db() as conn:
        conn.execute("DELETE FROM transactions")
        conn.execute("DELETE FROM budgets")
        conn.execute("DELETE FROM recurring")
        conn.execute("DELETE FROM credit_card_bills")
        conn.execute("DELETE FROM accounts")
        conn.execute("DELETE FROM pluggy_items")
        conn.commit()
    return {"data": "ok"}
