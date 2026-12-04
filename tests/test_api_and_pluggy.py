"""Automated tests for Finance API, Pluggy sync engine, accounts/cards, and webhooks."""

from __future__ import annotations

import hashlib
import hmac
import importlib
import json
import os
import sys
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db_path = str(tmp_path / "test_finance.db")
    monkeypatch.setenv("FINANCE_DB_PATH", db_path)
    monkeypatch.setenv("PLUGGY_CLIENT_ID", "")
    monkeypatch.setenv("PLUGGY_CLIENT_SECRET", "")
    monkeypatch.setenv("PLUGGY_WEBHOOK_SECRET", "")
    monkeypatch.setenv("APP_PASSWORD", "")
    monkeypatch.setenv("APP_PASSWORD_HASH", "")
    monkeypatch.setenv("APP_USERNAME", "admin")
    monkeypatch.setenv("APP_SECRET_KEY", "")

    import main as main_mod

    importlib.reload(main_mod)
    return TestClient(main_mod.app), main_mod


def test_static_unified_frontend_served(client):
    tc, _ = client
    r_html = tc.get("/")
    assert r_html.status_code == 200
    assert "PluggyConnect" in r_html.text or "pluggy-connect" in r_html.text

    r_css = tc.get("/style.css")
    assert r_css.status_code == 200
    assert "text/css" in r_css.headers["content-type"]

    r_js = tc.get("/app.js")
    assert r_js.status_code == 200
    assert "openPluggyConnect" in r_js.text


def test_transactions_budgets_recurring_crud(client):
    tc, _ = client

    # Create transaction
    r = tc.post(
        "/api/transactions",
        json={
            "type": "expense",
            "category": "Food",
            "description": "Almoço executivo",
            "amount": 42.5,
            "date": "2026-05-10",
        },
    )
    assert r.status_code == 200
    tx_id = r.json()["data"]["id"]

    # Filter & search
    r_list = tc.get("/api/transactions", params={"month": "2026-05", "q": "almoço"})
    assert r_list.status_code == 200
    assert len(r_list.json()["data"]) == 1

    # Edit
    r_upd = tc.put(f"/api/transactions/{tx_id}", json={"amount": 49.9, "category": "Entertainment"})
    assert r_upd.status_code == 200
    assert r_upd.json()["data"]["amount"] == 49.9
    assert r_upd.json()["data"]["category"] == "Entertainment"

    # Budgets
    assert tc.post("/api/budgets", json={"category": "Food", "amount": 800}).status_code == 200
    assert tc.get("/api/budgets").json()["data"] == {"Food": 800.0}
    assert tc.delete("/api/budgets/Food").status_code == 200
    assert tc.get("/api/budgets").json()["data"] == {}

    # Recurring + sync
    assert (
        tc.post(
            "/api/recurring",
            json={
                "id": "rec_1",
                "type": "receita",
                "category": "Salary",
                "description": "Salário mensal",
                "amount": 7500.0,
                "day": 5,
            },
        ).status_code
        == 200
    )
    sync_r = tc.post("/api/recurring/sync")
    assert sync_r.status_code == 200
    assert sync_r.json()["data"]["created"] == 1
    # Second sync in same month should be idempotent
    assert tc.post("/api/recurring/sync").json()["data"]["created"] == 0

    # Delete transaction
    assert tc.delete(f"/api/transactions/{tx_id}").status_code == 200


def test_pluggy_unconfigured_returns_503(client):
    tc, _ = client
    st = tc.get("/api/pluggy/status").json()["data"]
    assert st["configured"] is False

    res = tc.post("/api/pluggy/connect-token", json={})
    assert res.status_code == 503
    assert "PLUGGY_CLIENT_ID" in res.json()["detail"]


def test_pluggy_full_sync_accounts_cards_bills_dedup_and_category_lock(client, monkeypatch):
    tc, main_mod = client

    main_mod.pluggy.client_id = "test-id"
    main_mod.pluggy.client_secret = "test-secret"
    main_mod.pluggy.sandbox = True

    async def fake_connect_token(**kwargs) -> dict[str, Any]:
        return {"accessToken": "tok_demo_123"}

    async def fake_get_item(item_id: str) -> dict[str, Any]:
        return {
            "id": item_id,
            "status": "UPDATED",
            "executionStatus": "SUCCESS",
            "lastUpdatedAt": "2026-05-12T15:00:00.000Z",
            "connector": {
                "id": 201,
                "name": "Nubank",
                "imageUrl": "https://cdn.pluggy.ai/assets/connector-icons/201.svg",
                "primaryColor": "#820ad1",
            },
        }

    async def fake_get_accounts(item_id: str) -> list[dict[str, Any]]:
        return [
            {
                "id": "acc_bank_1",
                "type": "BANK",
                "subtype": "CHECKING_ACCOUNT",
                "name": "NuConta",
                "number": "0001-9",
                "balance": 5200.75,
                "currencyCode": "BRL",
            },
            {
                "id": "acc_cc_1",
                "type": "CREDIT",
                "subtype": "CREDIT_CARD",
                "name": "Mastercard Ultravioleta",
                "number": "xxxx4321",
                "balance": 1450.25,
                "currencyCode": "BRL",
                "creditData": {
                    "brand": "MASTERCARD",
                    "level": "BLACK",
                    "creditLimit": 10000.0,
                    "availableCreditLimit": 8549.75,
                    "balanceCloseDate": "2026-05-20",
                    "balanceDueDate": "2026-05-27",
                    "minimumPayment": 217.54,
                },
            },
        ]

    async def fake_get_bills(account_id: str) -> list[dict[str, Any]]:
        assert account_id == "acc_cc_1"
        return [
            {
                "id": "bill_may_2026",
                "dueDate": "2026-05-27T00:00:00.000Z",
                "billClosingDate": "2026-05-20T00:00:00.000Z",
                "totalAmount": 1450.25,
                "minimumPaymentAmount": 217.54,
                "totalAmountCurrencyCode": "BRL",
            }
        ]

    async def fake_get_transactions(account_id: str, **kwargs) -> list[dict[str, Any]]:
        if account_id == "acc_bank_1":
            return [
                {
                    "id": "ptx_salary_1",
                    "date": "2026-05-05T10:00:00.000Z",
                    "description": "PIX RECEBIDO SALARIO EMPRESA",
                    "amount": 8000.0,
                    "type": "CREDIT",
                    "category": "Salary",
                    "status": "POSTED",
                }
            ]
        return [
            {
                "id": "ptx_ifood_1",
                "date": "2026-05-11T19:30:00.000Z",
                "description": "IFD*RESTAURANTE BOM SABOR",
                "amount": -68.9,
                "type": "DEBIT",
                "category": "Food",
                "status": "POSTED",
            }
        ]

    async def fake_delete_item(item_id: str) -> None:
        return None

    monkeypatch.setattr(main_mod.pluggy, "create_connect_token", fake_connect_token)
    monkeypatch.setattr(main_mod.pluggy, "get_item", fake_get_item)
    monkeypatch.setattr(main_mod.pluggy, "get_accounts", fake_get_accounts)
    monkeypatch.setattr(main_mod.pluggy, "get_bills", fake_get_bills)
    monkeypatch.setattr(main_mod.pluggy, "get_transactions", fake_get_transactions)
    monkeypatch.setattr(main_mod.pluggy, "delete_item", fake_delete_item)

    # 1. Connect token
    tok_res = tc.post("/api/pluggy/connect-token", json={})
    assert tok_res.status_code == 200
    assert tok_res.json()["data"]["connectToken"] == "tok_demo_123"
    assert tok_res.json()["data"]["includeSandbox"] is True

    # 2. Register & sync item
    reg_res = tc.post("/api/pluggy/items", json={"item_id": "item_nu_1"})
    assert reg_res.status_code == 200
    reg_data = reg_res.json()["data"]
    assert reg_data["accounts_synced"] == 2
    assert reg_data["bills_synced"] == 1
    assert reg_data["transactions_inserted"] == 2

    # 3. Accounts & Credit Cards summary
    acc_res = tc.get("/api/accounts").json()["data"]
    assert len(acc_res["bank_accounts"]) == 1
    assert len(acc_res["credit_cards"]) == 1
    cc = acc_res["credit_cards"][0]
    assert cc["utilization_pct"] == 14.5
    assert len(cc["bills"]) == 1
    assert acc_res["summary"]["total_bank_balance"] == 5200.75
    assert acc_res["summary"]["total_credit_used"] == 1450.25
    assert acc_res["summary"]["net_worth"] == 3750.5

    # 4. Transactions mapped properly + category_locked preservation on re-sync
    txs = tc.get("/api/transactions").json()["data"]
    assert len(txs) == 2
    ifood_tx = next(t for t in txs if t["pluggy_transaction_id"] == "ptx_ifood_1")
    assert ifood_tx["type"] == "expense"
    assert ifood_tx["category"] == "Food"
    assert ifood_tx["connector_name"] == "Nubank"

    # Manually recategorize to Entertainment
    tc.put(f"/api/transactions/{ifood_tx['id']}", json={"category": "Entertainment"})

    # Re-sync: must NOT duplicate and must preserve Entertainment!
    resync = tc.post("/api/pluggy/items/item_nu_1/sync", json={"trigger_refresh": False}).json()["data"]
    assert resync["transactions_inserted"] == 0
    assert resync["transactions_updated"] == 2
    txs_after = tc.get("/api/transactions").json()["data"]
    assert len(txs_after) == 2
    ifood_after = next(t for t in txs_after if t["pluggy_transaction_id"] == "ptx_ifood_1")
    assert ifood_after["category"] == "Entertainment"

    # 5. Webhook signature validation & event processing
    main_mod.pluggy.webhook_secret = "super-secret-wh"
    err_payload = json.dumps(
        {"event": "item/error", "itemId": "item_nu_1", "error": {"message": "Credenciais expiradas"}}
    ).encode("utf-8")

    # Wrong signature -> 401
    bad_wh = tc.post(
        "/api/pluggy/webhook",
        content=err_payload,
        headers={"X-Pluggy-Signature": "deadbeef"},
    )
    assert bad_wh.status_code == 401

    # Valid signature -> updates item status to LOGIN_ERROR
    valid_sig = hmac.new(b"super-secret-wh", err_payload, hashlib.sha256).hexdigest()
    good_wh = tc.post(
        "/api/pluggy/webhook",
        content=err_payload,
        headers={"X-Pluggy-Signature": valid_sig},
    )
    assert good_wh.status_code == 200
    items = tc.get("/api/pluggy/items").json()["data"]
    assert items[0]["status"] == "LOGIN_ERROR"
    assert items[0]["error_message"] == "Credenciais expiradas"

    # Webhook transactions/deleted
    del_payload = json.dumps(
        {"event": "transactions/deleted", "itemId": "item_nu_1", "transactionIds": ["ptx_ifood_1"]}
    ).encode("utf-8")
    del_sig = hmac.new(b"super-secret-wh", del_payload, hashlib.sha256).hexdigest()
    assert tc.post("/api/pluggy/webhook", content=del_payload, headers={"X-Pluggy-Signature": del_sig}).status_code == 200
    assert len(tc.get("/api/transactions").json()["data"]) == 1

    # 6. Disconnect item cleans up accounts and linked transactions
    assert tc.delete("/api/pluggy/items/item_nu_1").status_code == 200
    assert tc.get("/api/pluggy/items").json()["data"] == []
    assert tc.get("/api/transactions").json()["data"] == []


def test_csv_bank_statement_import_and_json_roundtrip(client):
    tc, _ = client
    csv_body = (
        "Data,Valor,Identificador,Descrição\n"
        "10/05/2026,-85.50,id1,Supermercado Central\n"
        "05/05/2026,4500.00,id2,Salário Empresa LTDA\n"
    )
    r_imp = tc.post("/api/import-csv", content=csv_body.encode("utf-8"))
    assert r_imp.status_code == 200
    assert r_imp.json()["data"]["imported"] == 2

    txs = tc.get("/api/transactions").json()["data"]
    assert len(txs) == 2
    by_desc = {t["description"]: t for t in txs}
    assert by_desc["Supermercado Central"]["category"] == "Food"
    assert by_desc["Supermercado Central"]["type"] == "expense"
    assert by_desc["Salário Empresa LTDA"]["category"] == "Salary"
    assert by_desc["Salário Empresa LTDA"]["type"] == "receita"

    # JSON export & clear & re-import
    exported = tc.get("/api/export-json").json()
    assert len(exported["transactions"]) == 2
    assert tc.delete("/api/clear-all").status_code == 200
    assert tc.get("/api/transactions").json()["data"] == []
    assert tc.post("/api/import-json", json=exported).json()["data"]["imported_transactions"] == 2


@pytest.mark.anyio
async def test_pluggy_client_v2_cursor_pagination(monkeypatch):
    from pluggy_client import PluggyClient

    pc = PluggyClient(client_id="id", client_secret="sec")
    calls = []

    async def fake_request(method, path, *, params=None, json_body=None, _retry_auth=True):
        calls.append((method, path, params))
        if len(calls) == 1:
            return {
                "results": [{"id": "t1", "amount": -10, "date": "2026-05-01"}],
                "next": "?accountId=acc1&after=cursor_2",
            }
        return {
            "results": [{"id": "t2", "amount": -20, "date": "2026-05-02"}],
            "next": None,
        }

    monkeypatch.setattr(pc, "_request", fake_request)
    txs = await pc.get_transactions("acc1", date_from="2026-05-01")
    assert [t["id"] for t in txs] == ["t1", "t2"]
    assert calls[0][1] == "/v2/transactions"
    assert calls[1][1] == "/v2/transactions?accountId=acc1&after=cursor_2"


def test_pwa_manifest_sw_and_icons(client):
    tc, _ = client
    r_man = tc.get("/manifest.json")
    assert r_man.status_code == 200
    man = r_man.json()
    assert man["display"] == "standalone"
    assert len(man["icons"]) >= 2

    r_sw = tc.get("/sw.js")
    assert r_sw.status_code == 200
    assert "finance-shell" in r_sw.text

    assert tc.get("/icon.svg").status_code == 200
    r_192 = tc.get("/icon-192.png")
    r_512 = tc.get("/icon-512.png")
    assert r_192.status_code == 200 and r_192.content.startswith(b"\x89PNG\r\n\x1a\n")
    assert r_512.status_code == 200 and r_512.content.startswith(b"\x89PNG\r\n\x1a\n")


def test_pierre_insights_engine_and_bulk_merchant_recategorize(client):
    tc, main_mod = client

    # Seed 3 months of realistic banking data + 1 high-utilization credit card
    with main_mod.get_db() as conn:
        conn.execute(
            "INSERT INTO pluggy_items (id, connector_name, status) VALUES ('it1', 'Nubank', 'UPDATED')"
        )
        conn.execute(
            """
            INSERT INTO accounts (id, item_id, type, subtype, name, balance, credit_limit, available_credit_limit, balance_due_date)
            VALUES ('cc1', 'it1', 'CREDIT', 'CREDIT_CARD', 'Nubank Ultravioleta', 8200.0, 10000.0, 1800.0, '2026-05-20')
            """
        )
        sample_txs = [
            # Historical baseline (Feb, Mar, Apr 2026)
            ("expense", "Entertainment", "NETFLIX.COM", 55.90, "2026-02-10"),
            ("expense", "Entertainment", "NETFLIX.COM", 55.90, "2026-03-10"),
            ("expense", "Entertainment", "NETFLIX.COM", 55.90, "2026-04-10"),
            ("expense", "Food", "IFD*BURGER HOUSE", 120.0, "2026-03-12"),
            ("expense", "Food", "IFD*PIZZA EXPRESS", 130.0, "2026-04-14"),
            # Current target month (May 2026)
            ("receita", "Salary", "SALARIO EMPRESA", 6000.0, "2026-05-05"),
            ("expense", "Entertainment", "NETFLIX.COM", 55.90, "2026-05-10"),
            ("expense", "Entertainment", "SPOTIFY BRASIL", 34.90, "2026-05-08"),
            ("expense", "Food", "IFD*RESTAURANTE A", 280.0, "2026-05-06"),
            ("expense", "Food", "IFD*RESTAURANTE B", 320.0, "2026-05-11"),
            ("expense", "Shopping", "AMAZON BR", 900.0, "2026-05-09"),
        ]
        for idx, (t_type, cat, desc, amt, dt) in enumerate(sample_txs, start=1):
            conn.execute(
                """
                INSERT INTO transactions (type, category, description, amount, date, pluggy_transaction_id, account_id, source)
                VALUES (?, ?, ?, ?, ?, ?, 'cc1', 'pluggy')
                """,
                (t_type, cat, desc, amt, dt, f"ptx_ins_{idx}"),
            )
        conn.execute("INSERT INTO budgets (category, amount) VALUES ('Food', 500.0)")
        conn.commit()

    # Verify /api/insights
    res = tc.get("/api/insights", params={"month": "2026-05"})
    assert res.status_code == 200
    ins = res.json()["data"]

    assert ins["projection"]["month"] == "2026-05"
    assert ins["projection"]["spent_so_far"] == 1590.8
    assert ins["projection"]["income_so_far"] == 6000.0
    assert ins["health"]["score"] is not None

    # Subscriptions detected (Netflix & Spotify)
    sub_names = [s["merchant"] for s in ins["subscriptions"]["items"]]
    assert "Netflix" in sub_names
    assert "Spotify" in sub_names
    assert ins["subscriptions"]["monthly_total"] >= 90.0

    # Top merchants groups both IFD* entries into "iFood"
    merchants_by_name = {m["merchant"]: m for m in ins["top_merchants"]}
    assert "iFood" in merchants_by_name
    assert merchants_by_name["iFood"]["count"] == 2
    assert merchants_by_name["iFood"]["total"] == 600.0

    # Suggestions include budget overrun in Food (600/500) and high card limit (82%)
    titles = " | ".join(s["title"] for s in ins["suggestions"])
    assert "Alimentação" in titles
    assert "Limite alto" in titles

    # Bulk recategorize all iFood transactions to Entertainment
    txs = tc.get("/api/transactions").json()["data"]
    one_ifood = next(t for t in txs if "IFD*" in t["description"])
    upd = tc.put(
        f"/api/transactions/{one_ifood['id']}",
        json={"category": "Entertainment", "apply_to_merchant": True},
    )
    assert upd.status_code == 200

    txs_after = tc.get("/api/transactions").json()["data"]
    ifood_cats = {t["category"] for t in txs_after if "IFD*" in t["description"]}
    assert ifood_cats == {"Entertainment"}


def test_real_world_installments_one_offs_and_internal_transfers_regression():
    """Reproduces exact real-world Brazilian Nubank/Pluggy issues:
    - 3x and 8x installments must NOT be annualized x12 or listed as subscriptions
    - Aplicacao RDB / bill payments must be excluded from expenses & subscriptions
    - Hamburgueria / Pix transfers must NOT be flagged as subscriptions
    - Punctual/one-off expenses on day 3 must NOT be extrapolated linearly to the whole month
    """
    from datetime import date
    from insights_engine import compute_insights

    txs = [
        # 3x installment: Kioshi (Dec 2026, Jan 2027, Feb 2027)
        {"id": 1, "type": "expense", "category": "Shopping", "description": 'Parcelamento de Compra "Kioshi"', "amount": 68.91, "date": "2026-12-01"},
        {"id": 2, "type": "expense", "category": "Shopping", "description": 'Parcelamento de Compra "Kioshi"', "amount": 68.91, "date": "2027-01-01"},
        {"id": 3, "type": "expense", "category": "Shopping", "description": 'Parcelamento de Compra "Kioshi"', "amount": 68.91, "date": "2027-02-01"},
        # 8x installment: Infpay* Marcia Helena (Dec 2026 .. Jul 2027)
        {"id": 4, "type": "expense", "category": "Other", "description": "Infpay* Marcia Helena", "amount": 83.04, "date": "2026-12-02"},
        {"id": 5, "type": "expense", "category": "Other", "description": "Infpay* Marcia Helena", "amount": 83.04, "date": "2027-01-02"},
        {"id": 6, "type": "expense", "category": "Other", "description": "Infpay* Marcia Helena", "amount": 83.04, "date": "2027-02-02"},
        {"id": 7, "type": "expense", "category": "Other", "description": "Infpay* Marcia Helena", "amount": 83.04, "date": "2027-03-02"},
        # Internal transfers (Aplicacao RDB) -> MUST be excluded!
        {"id": 8, "type": "expense", "category": "Other", "description": "Aplicação RDB", "amount": 200.00, "date": "2026-11-15"},
        {"id": 9, "type": "expense", "category": "Other", "description": "Aplicação RDB", "amount": 200.00, "date": "2026-12-02"},
        # False-positive subscription traps (restaurants & Pix in 2 months)
        {"id": 10, "type": "expense", "category": "Food", "description": "Hamburgueria", "amount": 91.00, "date": "2026-10-23"},
        {"id": 11, "type": "expense", "category": "Food", "description": "Hamburgueria", "amount": 91.00, "date": "2026-11-23"},
        {"id": 12, "type": "expense", "category": "Food", "description": "Compra no débito|OS CHEFES HAMBURGUERIA", "amount": 63.00, "date": "2026-10-02"},
        {"id": 13, "type": "expense", "category": "Food", "description": "Compra no débito|OS CHEFES HAMBURGUERIA", "amount": 63.00, "date": "2026-11-02"},
        {"id": 14, "type": "expense", "category": "Health", "description": "Transferência enviada pelo Pix|34 621 434 PEDRO", "amount": 675.00, "date": "2026-11-10"},
        {"id": 15, "type": "expense", "category": "Health", "description": "Transferência enviada pelo Pix|34 621 434 PEDRO", "amount": 675.00, "date": "2026-12-02"},
        # One true subscription (Netflix)
        {"id": 16, "type": "expense", "category": "Entertainment", "description": "NETFLIX.COM", "amount": 55.90, "date": "2026-11-10"},
        {"id": 17, "type": "expense", "category": "Entertainment", "description": "NETFLIX.COM", "amount": 55.90, "date": "2026-12-01"},
        # Small daily variable spend in Dec 2026 (day 1..3)
        {"id": 18, "type": "expense", "category": "Food", "description": "Padaria Central", "amount": 30.00, "date": "2026-12-01"},
        {"id": 19, "type": "expense", "category": "Food", "description": "Supermercado Bairro", "amount": 60.00, "date": "2026-12-03"},
        # Prior month variable spend for realistic blending
        {"id": 20, "type": "expense", "category": "Food", "description": "Mercado Bairro", "amount": 900.00, "date": "2026-11-15"},
    ]

    ins = compute_insights(
        transactions=txs,
        accounts=[],
        budgets={},
        target_month="2026-12",
        today=date(2026, 12, 3),
    )

    # 1. Internal transfers (Aplicacao RDB x2) excluded
    assert ins["projection"]["internal_transfers_excluded"] == 2

    # 2. Installments detected separately with EXACT finite remaining totals (NOT x12!)
    inst_by_name = {i["merchant"]: i for i in ins["installments"]["items"]}
    assert "Kioshi" in inst_by_name
    assert inst_by_name["Kioshi"]["total_installments"] == 3
    assert inst_by_name["Kioshi"]["current_installment"] == 1
    assert inst_by_name["Kioshi"]["remaining_installments"] == 2
    assert inst_by_name["Kioshi"]["remaining_total"] == 137.82
    assert inst_by_name["Kioshi"]["end_month"] == "2027-02"

    assert "Marcia Helena" in inst_by_name
    assert inst_by_name["Marcia Helena"]["total_installments"] == 4
    assert inst_by_name["Marcia Helena"]["remaining_installments"] == 3

    # 3. Subscriptions contain ONLY Netflix — zero false positives!
    sub_names = [s["merchant"] for s in ins["subscriptions"]["items"]]
    assert sub_names == ["Netflix"]

    # 4. Punctual Pix (R$ 675 on day 2) is isolated as one-off and NOT extrapolated x10!
    assert ins["one_off_expenses"]["total"] == 675.0
    assert ins["projection"]["one_off_so_far"] == 675.0
    # Naive projection on day 3 would be (68.91+83.04+675+55.90+90)/3*31 = R$ 10.052!
    # Realistic projection must be well below R$ 3.000!
    assert ins["projection"]["projected_expenses"] < 2500.0


def test_auth_setup_login_protection_password_change_and_logout_all(client):
    tc, _ = client

    # Initially open when no password is configured
    st0 = tc.get("/api/auth/status").json()["data"]
    assert st0["auth_enabled"] is False
    assert tc.get("/api/transactions").status_code == 200

    # Setup owner account
    setup = tc.post("/api/auth/setup", json={"username": "kiterara", "password": "SuperSecret123"})
    assert setup.status_code == 200
    token1 = setup.json()["data"]["token"]
    assert token1

    # Second setup must be rejected with 409
    assert tc.post("/api/auth/setup", json={"username": "hacker", "password": "Password123"}).status_code == 409

    # Protected routes MUST return 401 without token
    assert tc.get("/api/transactions").status_code == 401
    assert tc.get("/api/accounts").status_code == 401
    assert tc.get("/api/insights").status_code == 401

    # Public routes & webhook remain reachable without Bearer token
    assert tc.get("/").status_code == 200
    assert tc.get("/api/health").json()["auth_enabled"] is True
    assert tc.post("/api/pluggy/webhook", json={"event": "item/updated"}).status_code == 200

    # Protected routes succeed with Bearer token
    h1 = {"Authorization": f"Bearer {token1}"}
    assert tc.get("/api/transactions", headers=h1).status_code == 200
    assert tc.get("/api/insights", headers=h1).status_code == 200

    # Wrong password -> 401; right password -> 200
    assert tc.post("/api/auth/login", json={"username": "kiterara", "password": "wrong"}).status_code == 401
    login_ok = tc.post("/api/auth/login", json={"username": "kiterara", "password": "SuperSecret123"})
    assert login_ok.status_code == 200

    # Change password rotates token_version -> old token invalidated immediately!
    cp = tc.post(
        "/api/auth/change-password",
        headers=h1,
        json={"current_password": "SuperSecret123", "new_password": "NewStrongPassword456"},
    )
    assert cp.status_code == 200
    token2 = cp.json()["data"]["token"]
    assert tc.get("/api/transactions", headers=h1).status_code == 401
    assert tc.get("/api/transactions", headers={"Authorization": f"Bearer {token2}"}).status_code == 200

    # Logout all devices invalidates token2
    assert tc.post("/api/auth/logout-all", headers={"Authorization": f"Bearer {token2}"}).status_code == 200
    assert tc.get("/api/transactions", headers={"Authorization": f"Bearer {token2}"}).status_code == 401


def test_auth_env_credentials_and_rate_limiting(tmp_path, monkeypatch):
    monkeypatch.setenv("FINANCE_DB_PATH", str(tmp_path / "env_auth.db"))
    monkeypatch.setenv("APP_USERNAME", "dono")
    monkeypatch.setenv("APP_PASSWORD", "MinhaSenhaForte!")
    monkeypatch.setenv("APP_SECRET_KEY", "test-signing-key-1234567890")

    import main as main_mod

    importlib.reload(main_mod)
    tc = TestClient(main_mod.app)

    assert tc.get("/api/transactions").status_code == 401

    # 10 failed login attempts trigger rate limit (429)
    for _ in range(10):
        r = tc.post("/api/auth/login", json={"username": "dono", "password": "bad"})
        assert r.status_code == 401
    r_blocked = tc.post("/api/auth/login", json={"username": "dono", "password": "MinhaSenhaForte!"})
    assert r_blocked.status_code == 429

    # Reset limiter and verify valid env login works
    main_mod.login_limiter.reset("testclient")
    ok = tc.post("/api/auth/login", json={"username": "dono", "password": "MinhaSenhaForte!"})
    assert ok.status_code == 200
    tok = ok.json()["data"]["token"]
    assert tc.get("/api/transactions", headers={"Authorization": f"Bearer {tok}"}).status_code == 200




