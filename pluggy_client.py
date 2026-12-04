"""Async Pluggy Open Finance API client and transaction normalizer."""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import time
from datetime import datetime
from typing import Any

import httpx


class PluggyAPIError(Exception):
    """Raised when the Pluggy API returns an error or credentials are missing."""

    def __init__(self, status_code: int, message: str, details: Any = None):
        super().__init__(message)
        self.status_code = status_code
        self.message = message
        self.details = details


class PluggyClient:
    """Thin, production-ready async wrapper around Pluggy REST API (api.pluggy.ai)."""

    TOKEN_TTL_SECONDS = 100 * 60  # Pluggy API keys expire in 2h; refresh after 100m

    def __init__(
        self,
        client_id: str | None = None,
        client_secret: str | None = None,
        api_url: str | None = None,
        webhook_secret: str | None = None,
        webhook_url: str | None = None,
        oauth_redirect_uri: str | None = None,
        sandbox: bool | None = None,
    ):
        self.client_id = (client_id if client_id is not None else os.getenv("PLUGGY_CLIENT_ID", "")).strip()
        self.client_secret = (
            client_secret if client_secret is not None else os.getenv("PLUGGY_CLIENT_SECRET", "")
        ).strip()
        self.api_url = (api_url or os.getenv("PLUGGY_API_URL", "https://api.pluggy.ai")).rstrip("/")
        self.webhook_secret = (
            webhook_secret if webhook_secret is not None else os.getenv("PLUGGY_WEBHOOK_SECRET", "")
        ).strip()
        self.webhook_url = (
            webhook_url if webhook_url is not None else os.getenv("PLUGGY_WEBHOOK_URL", "")
        ).strip()
        self.oauth_redirect_uri = (
            oauth_redirect_uri
            if oauth_redirect_uri is not None
            else os.getenv("PLUGGY_OAUTH_REDIRECT_URI", "")
        ).strip()
        if sandbox is None:
            self.sandbox = os.getenv("PLUGGY_SANDBOX", "false").strip().lower() in ("1", "true", "yes", "on")
        else:
            self.sandbox = sandbox

        self._api_key: str | None = None
        self._api_key_expires_at: float = 0.0

    @property
    def is_configured(self) -> bool:
        return bool(self.client_id and self.client_secret)

    def _ensure_configured(self) -> None:
        if not self.is_configured:
            raise PluggyAPIError(
                503,
                "Credenciais do Pluggy não configuradas. Defina PLUGGY_CLIENT_ID e PLUGGY_CLIENT_SECRET no arquivo .env.",
            )

    async def _get_api_key(self, force_refresh: bool = False) -> str:
        self._ensure_configured()
        now = time.monotonic()
        if not force_refresh and self._api_key and now < self._api_key_expires_at:
            return self._api_key

        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(
                f"{self.api_url}/auth",
                json={"clientId": self.client_id, "clientSecret": self.client_secret},
                headers={"Content-Type": "application/json", "Accept": "application/json"},
            )
        if resp.status_code >= 400:
            raise PluggyAPIError(
                resp.status_code,
                f"Falha ao autenticar na API do Pluggy ({resp.status_code}). Verifique CLIENT_ID e CLIENT_SECRET.",
                _safe_json(resp),
            )
        data = resp.json()
        api_key = data.get("apiKey")
        if not api_key:
            raise PluggyAPIError(502, "Resposta inesperada da Pluggy ao gerar apiKey.", data)
        self._api_key = api_key
        self._api_key_expires_at = now + self.TOKEN_TTL_SECONDS
        return api_key

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        _retry_auth: bool = True,
    ) -> Any:
        api_key = await self._get_api_key()
        url = path if path.startswith("http") else f"{self.api_url}{path}"
        headers = {
            "X-API-KEY": api_key,
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.request(method, url, params=params, json=json_body, headers=headers)

        if resp.status_code == 401 and _retry_auth:
            await self._get_api_key(force_refresh=True)
            return await self._request(method, path, params=params, json_body=json_body, _retry_auth=False)

        if resp.status_code >= 400:
            body = _safe_json(resp)
            msg = body.get("message") if isinstance(body, dict) else str(body)
            raise PluggyAPIError(resp.status_code, msg or f"Erro Pluggy HTTP {resp.status_code}", body)

        if resp.status_code == 204 or not resp.content:
            return None
        return resp.json()

    async def create_connect_token(
        self,
        *,
        item_id: str | None = None,
        client_user_id: str | None = None,
        webhook_url: str | None = None,
        oauth_redirect_uri: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        options: dict[str, Any] = {}

        if client_user_id:
            options["clientUserId"] = client_user_id
        effective_webhook = (webhook_url or self.webhook_url or "").strip()
        if effective_webhook:
            options["webhookUrl"] = effective_webhook
        effective_oauth = (oauth_redirect_uri or self.oauth_redirect_uri or "").strip()
        if effective_oauth:
            options["oauthRedirectUri"] = effective_oauth

        if item_id:
            payload["itemId"] = item_id
        if options:
            payload["options"] = options

        return await self._request("POST", "/connect_token", json_body=payload)

    async def get_item(self, item_id: str) -> dict[str, Any]:
        return await self._request("GET", f"/items/{item_id}")

    async def update_item(self, item_id: str) -> dict[str, Any]:
        return await self._request("PATCH", f"/items/{item_id}", json_body={})

    async def delete_item(self, item_id: str) -> None:
        await self._request("DELETE", f"/items/{item_id}")

    async def get_accounts(self, item_id: str) -> list[dict[str, Any]]:
        data = await self._request("GET", "/accounts", params={"itemId": item_id})
        if isinstance(data, dict):
            return data.get("results", []) or []
        return []

    async def get_bills(self, account_id: str) -> list[dict[str, Any]]:
        try:
            data = await self._request("GET", "/bills", params={"accountId": account_id, "pageSize": 12})
            if isinstance(data, dict):
                return data.get("results", []) or []
            return []
        except PluggyAPIError as exc:
            # Some sandbox/bank connectors don't expose bills for every credit account
            if exc.status_code in (400, 404):
                return []
            raise

    async def get_transactions(
        self,
        account_id: str,
        *,
        date_from: str | None = None,
        date_to: str | None = None,
        ids: list[str] | None = None,
        max_pages: int = 20,
    ) -> list[dict[str, Any]]:
        """Fetch transactions using Pluggy's cursor-paginated GET /v2/transactions."""
        params: dict[str, Any] = {"accountId": account_id}
        if date_from:
            params["dateFrom"] = date_from
        if date_to:
            params["dateTo"] = date_to
        if ids:
            params["ids"] = ",".join(ids)

        results: list[dict[str, Any]] = []
        next_cursor: str | None = None

        try:
            for page_idx in range(max_pages):
                if page_idx == 0:
                    data = await self._request("GET", "/v2/transactions", params=params)
                else:
                    assert next_cursor is not None
                    if next_cursor.startswith("http"):
                        path = next_cursor
                    elif next_cursor.startswith("/"):
                        path = next_cursor
                    elif next_cursor.startswith("?"):
                        path = f"/v2/transactions{next_cursor}"
                    else:
                        path = f"/v2/transactions?{next_cursor}"
                    data = await self._request("GET", path)

                if not isinstance(data, dict):
                    break
                page_results = data.get("results") or []
                results.extend(page_results)
                next_cursor = data.get("next")
                if not next_cursor:
                    break
            return results
        except PluggyAPIError as exc:
            # Fallback to legacy /transactions only if /v2/transactions returns 404
            if exc.status_code != 404:
                raise
            return await self._get_transactions_legacy(
                account_id, date_from=date_from, date_to=date_to, max_pages=max_pages
            )

    async def _get_transactions_legacy(
        self,
        account_id: str,
        *,
        date_from: str | None = None,
        date_to: str | None = None,
        max_pages: int = 10,
    ) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        for page in range(1, max_pages + 1):
            params: dict[str, Any] = {"accountId": account_id, "page": page, "pageSize": 500}
            if date_from:
                params["from"] = date_from
            if date_to:
                params["to"] = date_to
            data = await self._request("GET", "/transactions", params=params)
            if not isinstance(data, dict):
                break
            results.extend(data.get("results") or [])
            total_pages = int(data.get("totalPages") or 1)
            if page >= total_pages:
                break
        return results

    def verify_webhook_signature(self, raw_body: bytes, signature_header: str | None) -> bool:
        """Verify X-Pluggy-Signature HMAC-SHA256 when PLUGGY_WEBHOOK_SECRET is configured."""
        if not self.webhook_secret:
            return True
        if not signature_header:
            return False
        provided = signature_header.strip()
        if provided.startswith("sha256="):
            provided = provided[7:]
        expected = hmac.new(self.webhook_secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected.lower(), provided.lower())


def _safe_json(resp: httpx.Response) -> Any:
    try:
        return resp.json()
    except Exception:
        return resp.text


# ---------- Category & Transaction Normalization ----------

_EXPENSE_CATEGORY_PATTERNS: list[tuple[str, str]] = [
    (
        "Food",
        r"food|restauran|grocer|supermerc|mercado|aliment|ifood|rappi|padaria|caf[eé]|bar|lanch|pizza|burger|delivery|eating|dining|bakery",
    ),
    (
        "Transport",
        r"transport|uber|99app|99pop|taxi|combust|gasolin|posto|estacion|ped[aá]gio|metr[oô]|onibus|ônibus|passagem|voo|a[eé]re|fuel|automotive|parking|transit|mobility",
    ),
    (
        "Housing",
        r"hous|morad|aluguel|condom|energ|luz|[aá]gua|saneament|g[aá]s|internet|telecom|telefoni|celul|vivo|claro|tim\b|oi\b|iptu|utilit|rent|home",
    ),
    (
        "Health",
        r"health|sa[uú]de|farm[aá]c|drogari|m[eé]dic|hospit|cl[ií]nic|dentist|odont|laborat|exame|plano de sa[uú]de|academia|gym|wellhub|gympass|pharma|medical",
    ),
    (
        "Entertainment",
        r"entertain|lazer|cinema|teatro|show|ingress|netflix|spotify|disney|hbo|max\b|prime video|youtube|steam|playstation|xbox|nintendo|jogo|game|viagem|hotel|airbnb|travel|leisure|streaming",
    ),
    (
        "Shopping",
        r"shop|compr|loja|vestu[aá]r|roupa|cal[cç]ad|eletr[oô]nic|amazon|mercado livre|mercadolivre|shopee|magalu|magazine|shein|aliexpress|beleza|cosm[eé]t|clothing|electronics|retail|department",
    ),
    (
        "Education",
        r"educa|escola|faculd|univers|curso|livro|livraria|udemy|alura|coursera|mensalidade|school|college|book|tuition",
    ),
]

_INCOME_CATEGORY_PATTERNS: list[tuple[str, str]] = [
    ("Salary", r"sal[aá]r|pagament|folha|remunera|holerite|payroll|wage|income"),
    ("Investments", r"invest|dividen|rendiment|juros|jcp|resgate|cdb|tesouro|fii|a[cç][oõ]es|b3|corretora|yield|interest"),
    ("Freelance", r"freelanc|servi[cç]o|honor[aá]r|consultor|nota fiscal|pj\b|cliente"),
]


def map_pluggy_category(tx_type: str, pluggy_category: str | None, description: str) -> str:
    """Map Pluggy's category and/or merchant description into the app's categories."""
    haystack = f"{pluggy_category or ''} {description or ''}".lower()
    patterns = _INCOME_CATEGORY_PATTERNS if tx_type == "receita" else _EXPENSE_CATEGORY_PATTERNS
    for target, pattern in patterns:
        if re.search(pattern, haystack):
            return target
    return "Other"


def parse_pluggy_date(raw_date: str | None) -> str:
    """Normalize Pluggy ISO date/datetime to YYYY-MM-DD."""
    if not raw_date:
        return datetime.now().strftime("%Y-%m-%d")
    match = re.match(r"^(\d{4}-\d{2}-\d{2})", str(raw_date).strip())
    if match:
        return match.group(1)
    try:
        dt = datetime.fromisoformat(str(raw_date).replace("Z", "+00:00"))
        return dt.strftime("%Y-%m-%d")
    except ValueError:
        return datetime.now().strftime("%Y-%m-%d")


_INTERNAL_TRANSFER_RE = re.compile(
    r"aplica[cç][aã]o\s*rdb|resgate\s*rdb|guardar\s+dinheiro|dinheiro\s+guardado|caixinha|cofrinho|"
    r"pagamento\s+(?:de\s+|da\s+)?fatura|pagamento\s+recebido|fatura\s+paga|"
    r"transfer[eê]ncia\s+entre\s+contas|mesma\s+titularidade|"
    r"aplica[cç][aã]o\s+autom[aá]tica|resgate\s+autom[aá]tico",
    re.IGNORECASE,
)

_INSTALLMENT_FRAC_RE = re.compile(r"(?:parcela\s*)?(\d{1,2})\s*(?:/|de)\s*(\d{1,2})\b", re.IGNORECASE)


def is_internal_transfer_description(description: str | None, pluggy_category: str | None = None) -> bool:
    """Detect internal movements (RDB/caixinhas, credit card bill payments, self-transfers)."""
    hay = f"{description or ''} {pluggy_category or ''}".strip()
    if not hay:
        return False
    if _INTERNAL_TRANSFER_RE.search(hay):
        return True
    low_cat = (pluggy_category or "").strip().lower()
    if low_cat in ("credit card payment", "same person transfer", "investments", "investment"):
        # Investments like RDB/CDB deposits are asset allocation, not consumption expense
        if re.search(r"rdb|cdb|tesouro|caixinha|resgate|aplica|fatura", (description or "").lower()):
            return True
    return False


def parse_installment_info(tx: dict[str, Any], description: str) -> tuple[int | None, int | None]:
    """Extract (installment_number, total_installments) from Pluggy creditCardMetadata or description."""
    meta = tx.get("creditCardMetadata")
    if isinstance(meta, dict):
        inst_num = meta.get("installmentNumber")
        total_inst = meta.get("totalInstallments")
        try:
            n_val = int(inst_num) if inst_num is not None else None
            t_val = int(total_inst) if total_inst is not None else None
            if t_val and t_val > 1:
                return n_val, t_val
        except (TypeError, ValueError):
            pass

    m = _INSTALLMENT_FRAC_RE.search(description or "")
    if m:
        n_val, t_val = int(m.group(1)), int(m.group(2))
        if 1 <= n_val <= t_val <= 48 and t_val > 1:
            return n_val, t_val
    return None, None


def normalize_pluggy_transaction(tx: dict[str, Any], account_type: str = "BANK") -> dict[str, Any] | None:
    """Convert a Pluggy transaction dict into our local transaction schema."""
    pluggy_tx_id = tx.get("id")
    if not pluggy_tx_id:
        return None

    try:
        raw_amount = float(tx.get("amount", 0))
    except (TypeError, ValueError):
        return None

    amount = round(abs(raw_amount), 2)
    if amount <= 0:
        return None

    p_type = str(tx.get("type") or "").upper()
    if p_type == "DEBIT":
        tx_type = "expense"
    elif p_type == "CREDIT":
        tx_type = "receita"
    else:
        # Fallback by sign convention when Pluggy omits type
        if account_type.upper() == "CREDIT":
            tx_type = "expense" if raw_amount > 0 else "receita"
        else:
            tx_type = "receita" if raw_amount >= 0 else "expense"

    description = str(tx.get("description") or tx.get("descriptionRaw") or "Transação bancária").strip()
    if len(description) > 500:
        description = description[:500]

    pluggy_category = tx.get("category")
    category = map_pluggy_category(tx_type, pluggy_category, description)
    date_str = parse_pluggy_date(tx.get("date"))
    status = str(tx.get("status") or "POSTED").upper()

    payment_data = tx.get("paymentData")
    payment_method = None
    if isinstance(payment_data, dict):
        payment_method = payment_data.get("paymentMethod")

    inst_num, total_inst = parse_installment_info(tx, description)
    is_internal = is_internal_transfer_description(description, pluggy_category)

    return {
        "pluggy_transaction_id": str(pluggy_tx_id),
        "type": tx_type,
        "category": category,
        "description": description,
        "amount": amount,
        "date": date_str,
        "status": status,
        "pluggy_category": str(pluggy_category) if pluggy_category else None,
        "payment_method": str(payment_method) if payment_method else None,
        "installment_number": inst_num,
        "total_installments": total_inst,
        "is_internal_transfer": 1 if is_internal else 0,
    }
