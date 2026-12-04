"""Pierre-style financial intelligence engine.

Separates:
- Internal transfers / investments (RDB, caixinhas, credit card bill payments) — excluded from consumption
- Active finite credit card installments (Parcelamentos) — finite remaining balance, NEVER annualized x12
- True recurring subscriptions & fixed bills (Assinaturas) — strict cadence/service rules, no false positives
- One-off / punctual expenses (Gastos pontuais) — counted 1x in projection, NEVER linearly extrapolated
- Everyday variable spending — blended daily pace projection for realistic month-end forecasts
"""

from __future__ import annotations

import calendar
import re
from collections import defaultdict
from datetime import date, datetime, timedelta
from statistics import median
from typing import Any

from pluggy_client import is_internal_transfer_description, parse_installment_info

CATEGORY_LABELS_PT = {
    "Food": "Alimentação",
    "Transport": "Transporte",
    "Housing": "Moradia",
    "Health": "Saúde",
    "Entertainment": "Lazer",
    "Shopping": "Compras",
    "Education": "Educação",
    "Salary": "Salário",
    "Investments": "Investimentos",
    "Freelance": "Freelance",
    "Other": "Outro",
}

# Known Brazilian/global subscription & utility services
KNOWN_SUBSCRIPTION_PATTERNS: list[tuple[str, str]] = [
    (r"netflix", "Netflix"),
    (r"spotify", "Spotify"),
    (r"amazon\s*prime|prime\s*video|amzn\s*prime", "Amazon Prime"),
    (r"disney\s*\+|disneyplus|disney\s*plus", "Disney+"),
    (r"\bhbo\b|max\.com|warner\s*media", "Max / HBO"),
    (r"youtube\s*prem|google\s*\*?\s*youtube", "YouTube Premium"),
    (r"apple\.com/bill|icloud", "Apple / iCloud"),
    (r"google\s*one|google\s*storage", "Google One"),
    (r"openai|chatgpt", "ChatGPT"),
    (r"anthropic|claude\.ai", "Claude"),
    (r"\bgithub\b", "GitHub"),
    (r"globoplay", "Globoplay"),
    (r"meli\+|meli\s*mais", "Meli+"),
    (r"clube\s*ifood", "Clube iFood"),
    (r"smart\s*fit|smartfit", "Smart Fit"),
    (r"wellhub|gympass|totalpass", "Wellhub / TotalPass"),
    (r"\bacademia\b|crossfit", "Academia"),
    (r"\bvivo\b|\bclaro\b|\btim\s*s\.?a|oi\s*fibra|starlink|net\s*servicos|desktop\s*internet", "Internet / Telefonia"),
    (r"\benel\b|cemig|copel|\blight\b|eletropaulo|cpfl|sabesp|sanepar|comgas|cedae", "Energia / Água / Gás"),
    (r"unimed|amil|sulamerica|bradesco\s*saude|hapvida|notredame|porto\s*seguro", "Plano / Seguro"),
    (r"xbox\s*game\s*pass|playstation\s*plus|\bpsn\b|nintendo\s*online", "Assinatura Games"),
]

# Prefixes added by Brazilian banks (Nubank pipe format, acquirers, installment labels)
_BANK_PIPE_PREFIX_RE = re.compile(
    r"^(?:transfer[eê]ncia\s+(?:enviada|recebida)\s+pelo\s+pix\s*\|?\s*|"
    r"compra\s+no\s+(?:d[eé]bito|cr[eé]dito)\s*\|?\s*|"
    r"pagamento\s+de\s+boleto\s*\|?\s*|"
    r"parcelamento\s+de\s+compra\s*|"
    r"ted\s*[-:|]\s*|doc\s*[-:|]\s*|pix\s*[-:|]\s*)",
    re.IGNORECASE,
)
_ACQUIRER_PREFIX_RE = re.compile(
    r"^(?:mp\s*\*|ifd\s*\*|pag\s*\*|pg\s*\*|ebn\s*\*|dl\s*\*|ec\s*\*|infpay\s*\*|mercado\s*\*|sumup\s*\*|stone\s*\*)\s*",
    re.IGNORECASE,
)
_LEADING_CNPJ_OR_NUM_RE = re.compile(r"^(?:\d{2,3}[\s./-]?){2,4}\s+")
_INSTALLMENT_TEXT_RE = re.compile(r"\b(?:parcela\s*)?\d{1,2}\s*(?:/|de)\s*\d{1,2}\b", re.IGNORECASE)
_TRAILING_NOISE_RE = re.compile(r"\s*[-*#]+\s*\d+$|\s+\d{4,}$")

_PIX_OR_DEBIT_RE = re.compile(
    r"transfer[eê]ncia\s+(?:enviada|recebida)|pix\b|compra\s+no\s+d[eé]bito|ted\b|doc\b",
    re.IGNORECASE,
)
_PARCEL_KEYWORD_RE = re.compile(r"parcelamento|parcela\s*\d|\bparc\b", re.IGNORECASE)
_NON_SUB_MERCHANT_RE = re.compile(
    r"hamburgu|lanchon|pizzar|restauran|padaria|mercado|supermerc|a[cç]ougue|hortifruti|"
    r"farm[aá]cia|drogaria|posto\b|combust|bar\b|caf[eé]|sorvet|doceria|shopping|loja\b|store\b|helmets",
    re.IGNORECASE,
)


def normalize_merchant_name(description: str) -> str:
    """Clean raw Brazilian bank/card description into a readable merchant name for grouping."""
    raw = (description or "").strip()
    if not raw:
        return "Estabelecimento"

    low = raw.lower()
    for pattern, canonical in KNOWN_SUBSCRIPTION_PATTERNS:
        if re.search(pattern, low):
            return canonical

    if re.search(r"\bifood\b|^ifd\*", low):
        return "iFood"
    if re.search(r"\buber\b", low):
        return "Uber"
    if re.search(r"\b99app\b|\b99pop\b|\b99\s*tecnologia", low):
        return "99"
    if re.search(r"mercado\s*livre|mercadolivre|mercpago|mercadopago", low):
        return "Mercado Livre / Pago"
    if re.search(r"\bamazon\b|\bamzn\b", low):
        return "Amazon"
    if re.search(r"\bshopee\b", low):
        return "Shopee"
    if re.search(r"\brappi\b", low):
        return "Rappi"

    cleaned = _BANK_PIPE_PREFIX_RE.sub("", raw).strip()
    cleaned = cleaned.strip('"\' ')
    cleaned = _ACQUIRER_PREFIX_RE.sub("", cleaned).strip()
    cleaned = _LEADING_CNPJ_OR_NUM_RE.sub("", cleaned).strip()
    cleaned = _INSTALLMENT_TEXT_RE.sub("", cleaned).strip()
    cleaned = _TRAILING_NOISE_RE.sub("", cleaned).strip()
    cleaned = re.sub(r"\s+", " ", cleaned).strip('"\' -|')
    if not cleaned:
        cleaned = raw

    if cleaned.isupper() and len(cleaned) > 3:
        cleaned = cleaned.title()
    return cleaned[:48]


def _month_shift(ym: str, delta_months: int) -> str:
    y, m = map(int, ym.split("-"))
    total = y * 12 + (m - 1) + delta_months
    ny, nm = divmod(total, 12)
    return f"{ny:04d}-{nm + 1:02d}"


def _parse_date_safe(d_str: str | None) -> date | None:
    if not d_str:
        return None
    try:
        return datetime.strptime(str(d_str)[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def _is_internal_tx(tx: dict[str, Any]) -> bool:
    if tx.get("is_internal_transfer"):
        return True
    return is_internal_transfer_description(tx.get("description"), tx.get("pluggy_category"))


def compute_insights(
    *,
    transactions: list[dict[str, Any]],
    accounts: list[dict[str, Any]],
    budgets: dict[str, float],
    target_month: str | None = None,
    today: date | None = None,
) -> dict[str, Any]:
    """Compute realistic projections, active installments, subscriptions, one-offs, top merchants & suggestions."""
    ref_today = today or date.today()
    current_ym = ref_today.strftime("%Y-%m")
    ym = target_month if (target_month and re.match(r"^\d{4}-\d{2}$", target_month)) else current_ym

    year_i, month_i = map(int, ym.split("-"))
    days_in_month = calendar.monthrange(year_i, month_i)[1]
    month_end = date(year_i, month_i, days_in_month)
    is_current_month = ym == current_ym

    if is_current_month:
        days_elapsed = max(1, ref_today.day)
        days_remaining = max(0, days_in_month - ref_today.day)
        anchor_date = ref_today
    elif ym < current_ym:
        days_elapsed = days_in_month
        days_remaining = 0
        anchor_date = month_end
    else:
        days_elapsed = 1
        days_remaining = days_in_month
        anchor_date = date(year_i, month_i, 1)

    # Filter out internal transfers / investments (RDB, caixinhas, credit card bill payments)
    internal_excluded = 0
    real_txs: list[dict[str, Any]] = []
    for t in transactions:
        if _is_internal_tx(t):
            internal_excluded += 1
            continue
        dt = _parse_date_safe(t.get("date"))
        if not dt:
            continue
        real_txs.append({**t, "_date": dt, "_ym": dt.strftime("%Y-%m")})

    # --- 1. Detect Finite Credit Card Installments (Parcelamentos) FIRST ---
    installments_list, installment_tx_ids, installment_merchants = _detect_installments(
        real_txs, ym=ym, month_end=month_end
    )
    installments_monthly_total = round(sum(i["installment_amount"] for i in installments_list if i["in_selected_month"]), 2)
    installments_remaining_total = round(sum(i["remaining_total"] for i in installments_list), 2)

    # --- 2. Detect True Subscriptions & Fixed Bills (strictly excluding installments & one-offs) ---
    subscriptions = _detect_subscriptions(
        real_txs,
        anchor_date=anchor_date,
        installment_tx_ids=installment_tx_ids,
        installment_merchants=installment_merchants,
    )
    subscriptions_monthly_total = round(sum(s["amount"] for s in subscriptions), 2)
    subscription_merchants = {s["merchant"] for s in subscriptions}

    # --- 3. Split Target Month Transactions into Realized vs Scheduled Later ---
    month_txs = [t for t in real_txs if t["_ym"] == ym]
    if is_current_month:
        month_expenses_realized = [t for t in month_txs if t.get("type") == "expense" and t["_date"] <= ref_today]
        month_expenses_scheduled = [t for t in month_txs if t.get("type") == "expense" and t["_date"] > ref_today]
    else:
        month_expenses_realized = [t for t in month_txs if t.get("type") == "expense"]
        month_expenses_scheduled = []

    month_expenses_all = [t for t in month_txs if t.get("type") == "expense"]
    month_incomes = [t for t in month_txs if t.get("type") == "receita"]

    spent_so_far = round(sum(float(t.get("amount") or 0) for t in month_expenses_realized), 2)
    scheduled_later_amount = round(sum(float(t.get("amount") or 0) for t in month_expenses_scheduled), 2)
    income_so_far = round(sum(float(t.get("amount") or 0) for t in month_incomes), 2)
    balance_so_far = round(income_so_far - spent_so_far, 2)

    # --- 4. Historical Baseline (Previous 3 Months) ---
    baseline_months = [_month_shift(ym, -1), _month_shift(ym, -2), _month_shift(ym, -3)]
    exp_by_base_month: dict[str, float] = defaultdict(float)
    inc_by_base_month: dict[str, float] = defaultdict(float)
    cat_by_base_month: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    hist_variable_amounts: list[float] = []
    hist_variable_by_month: dict[str, float] = defaultdict(float)

    for t in real_txs:
        t_ym = t["_ym"]
        if t_ym not in baseline_months:
            continue
        amt = float(t.get("amount") or 0)
        if t.get("type") == "expense":
            exp_by_base_month[t_ym] += amt
            cat_by_base_month[t.get("category") or "Other"][t_ym] += amt
            m_name = normalize_merchant_name(str(t.get("description") or ""))
            is_fixed_or_inst = (
                t.get("id") in installment_tx_ids
                or m_name in installment_merchants
                or m_name in subscription_merchants
                or t.get("category") in ("Housing", "Education")
            )
            if not is_fixed_or_inst:
                hist_variable_amounts.append(amt)
                hist_variable_by_month[t_ym] += amt
        elif t.get("type") == "receita":
            inc_by_base_month[t_ym] += amt

    active_exp_months = [v for v in exp_by_base_month.values() if v > 0]
    avg_monthly_expense = round(sum(active_exp_months) / len(active_exp_months), 2) if active_exp_months else 0.0
    active_inc_months = [v for v in inc_by_base_month.values() if v > 0]
    avg_monthly_income = round(sum(active_inc_months) / len(active_inc_months), 2) if active_inc_months else 0.0

    # --- 5. Classify Target Month Realized Expenses: Fixed/Installments vs One-Offs vs Variable ---
    fixed_so_far = 0.0
    non_fixed_txs: list[dict[str, Any]] = []
    charged_sub_merchants_this_month: set[str] = set()

    for t in month_expenses_realized:
        amt = float(t.get("amount") or 0)
        m_name = normalize_merchant_name(str(t.get("description") or ""))
        if m_name in subscription_merchants:
            charged_sub_merchants_this_month.add(m_name)
        is_fixed = (
            t.get("id") in installment_tx_ids
            or m_name in installment_merchants
            or m_name in subscription_merchants
            or t.get("category") in ("Housing", "Education")
        )
        if is_fixed:
            fixed_so_far += amt
        else:
            non_fixed_txs.append(t)

    # Identify one-off / punctual expenses (gastos pontuais) so they are NEVER multiplied by days_remaining
    baseline_var_median = float(median(hist_variable_amounts)) if hist_variable_amounts else 0.0
    current_non_fixed_amts = [float(t.get("amount") or 0) for t in non_fixed_txs]
    ref_median = baseline_var_median if baseline_var_median > 0 else (
        float(median(current_non_fixed_amts)) if len(current_non_fixed_amts) >= 3 else 0.0
    )
    one_off_threshold = max(250.0, ref_median * 3.0) if ref_median > 0 else 300.0

    merchant_counts_in_month: dict[str, int] = defaultdict(int)
    for t in non_fixed_txs:
        merchant_counts_in_month[normalize_merchant_name(str(t.get("description") or ""))] += 1

    one_off_so_far = 0.0
    variable_so_far = 0.0
    one_off_items: list[dict[str, Any]] = []

    for t in non_fixed_txs:
        amt = float(t.get("amount") or 0)
        desc = str(t.get("description") or "")
        m_name = normalize_merchant_name(desc)
        cat = t.get("category") or "Other"

        is_isolated_pix = bool(re.search(r"\bpix\b|transfer[eê]ncia", desc, re.IGNORECASE)) and amt >= 150.0 and merchant_counts_in_month[m_name] == 1
        is_isolated_big_purchase = amt >= one_off_threshold and merchant_counts_in_month[m_name] == 1
        is_discretionary_one_off = cat in ("Health", "Shopping", "Other") and amt >= max(200.0, one_off_threshold * 0.8) and merchant_counts_in_month[m_name] == 1

        if is_isolated_big_purchase or is_isolated_pix or is_discretionary_one_off:
            one_off_so_far += amt
            one_off_items.append(
                {
                    "merchant": m_name,
                    "description": desc,
                    "category": cat,
                    "category_label": CATEGORY_LABELS_PT.get(cat, cat),
                    "amount": round(amt, 2),
                    "date": t["_date"].isoformat(),
                }
            )
        else:
            variable_so_far += amt

    fixed_so_far = round(fixed_so_far, 2)
    one_off_so_far = round(one_off_so_far, 2)
    variable_so_far = round(variable_so_far, 2)
    one_off_items.sort(key=lambda x: x["amount"], reverse=True)

    # Expected remaining fixed bills / subscriptions this month
    expected_remaining_subs = 0.0
    if is_current_month and days_remaining > 0:
        for s in subscriptions:
            if s["merchant"] in charged_sub_merchants_this_month:
                continue
            nxt = _parse_date_safe(s.get("next_expected_date"))
            if nxt and nxt.strftime("%Y-%m") == ym and nxt > ref_today:
                expected_remaining_subs += float(s["amount"])

    expected_remaining_fixed = round(scheduled_later_amount + expected_remaining_subs, 2)

    # Historical daily variable rate (excluding one-offs > one_off_threshold from baseline too)
    hist_var_days = 0
    hist_var_clean_total = 0.0
    for b_ym in baseline_months:
        if exp_by_base_month.get(b_ym, 0) <= 0:
            continue
        by, bm = map(int, b_ym.split("-"))
        hist_var_days += calendar.monthrange(by, bm)[1]
    for amt in hist_variable_amounts:
        if amt < one_off_threshold:
            hist_var_clean_total += amt
    hist_var_daily = round(hist_var_clean_total / hist_var_days, 2) if hist_var_days > 0 else 0.0

    current_var_daily = round(variable_so_far / days_elapsed, 2) if days_elapsed > 0 else 0.0
    if is_current_month and days_remaining > 0:
        if hist_var_daily > 0:
            # Smooth early-month volatility (day 1..10 blends with 3-month variable daily pace)
            blend_w = min(1.0, days_elapsed / 10.0)
            blended_var_daily = round(blend_w * current_var_daily + (1.0 - blend_w) * hist_var_daily, 2)
        else:
            blended_var_daily = current_var_daily
        projected_variable_remaining = round(blended_var_daily * days_remaining, 2)
        projected_expenses = round(spent_so_far + expected_remaining_fixed + projected_variable_remaining, 2)
    else:
        blended_var_daily = current_var_daily
        projected_variable_remaining = 0.0
        projected_expenses = round(spent_so_far + scheduled_later_amount, 2)

    expected_income = max(income_so_far, avg_monthly_income) if is_current_month else income_so_far
    projected_balance = round(expected_income - projected_expenses, 2)
    vs_avg_pct = (
        round(((projected_expenses - avg_monthly_expense) / avg_monthly_expense) * 100, 1)
        if avg_monthly_expense > 0
        else None
    )

    total_budget = round(sum(float(v) for v in budgets.values() if v and float(v) > 0), 2)
    spending_cap = total_budget if total_budget > 0 else expected_income
    remaining_budget_for_variable = max(0.0, spending_cap - spent_so_far - expected_remaining_fixed)
    safe_daily_spend = (
        round(remaining_budget_for_variable / days_remaining, 2)
        if (days_remaining > 0 and spending_cap > 0)
        else 0.0
    )

    savings_rate = round(((income_so_far - spent_so_far) / income_so_far) * 100, 1) if income_so_far > 0 else None

    projection = {
        "month": ym,
        "is_current_month": is_current_month,
        "days_elapsed": days_elapsed,
        "days_in_month": days_in_month,
        "days_remaining": days_remaining,
        "spent_so_far": spent_so_far,
        "income_so_far": income_so_far,
        "balance_so_far": balance_so_far,
        "daily_avg": blended_var_daily,
        "variable_daily_avg": current_var_daily,
        "historical_variable_daily_avg": hist_var_daily,
        "fixed_and_installments_so_far": fixed_so_far,
        "one_off_so_far": one_off_so_far,
        "variable_so_far": variable_so_far,
        "expected_remaining_fixed": expected_remaining_fixed,
        "projected_variable_remaining": projected_variable_remaining,
        "projected_expenses": projected_expenses,
        "expected_income": round(expected_income, 2),
        "projected_balance": projected_balance,
        "avg_monthly_expense": avg_monthly_expense,
        "vs_avg_pct": vs_avg_pct,
        "safe_daily_spend": safe_daily_spend,
        "savings_rate": savings_rate,
        "internal_transfers_excluded": internal_excluded,
    }

    # --- 6. Category Breakdown & Anomalies ---
    cur_by_cat: dict[str, float] = defaultdict(float)
    for t in month_expenses_all:
        cur_by_cat[t.get("category") or "Other"] += float(t.get("amount") or 0)

    anomalies: list[dict[str, Any]] = []
    num_base = max(1, len(active_exp_months))
    for cat, cur_amt in sorted(cur_by_cat.items(), key=lambda x: x[1], reverse=True):
        cur_amt = round(cur_amt, 2)
        base_vals = list(cat_by_base_month.get(cat, {}).values())
        avg_cat = round(sum(base_vals) / num_base, 2) if base_vals else 0.0
        if avg_cat > 0:
            diff_pct = round(((cur_amt - avg_cat) / avg_cat) * 100, 1)
            if diff_pct >= 20.0 and (cur_amt - avg_cat) >= 50.0:
                anomalies.append(
                    {
                        "category": cat,
                        "category_label": CATEGORY_LABELS_PT.get(cat, cat),
                        "current": cur_amt,
                        "average": avg_cat,
                        "diff_amount": round(cur_amt - avg_cat, 2),
                        "diff_pct": diff_pct,
                    }
                )

    # --- 7. Top Merchants (using cleaned names, excluding internal transfers) ---
    total_month_exp_all = round(sum(float(t.get("amount") or 0) for t in month_expenses_all), 2)
    merchant_stats: dict[str, dict[str, Any]] = {}
    for t in month_expenses_all:
        m_name = normalize_merchant_name(str(t.get("description") or ""))
        entry = merchant_stats.setdefault(
            m_name,
            {
                "merchant": m_name,
                "category": t.get("category") or "Other",
                "category_label": CATEGORY_LABELS_PT.get(t.get("category") or "Other", t.get("category") or "Outro"),
                "total": 0.0,
                "count": 0,
                "is_installment": t.get("id") in installment_tx_ids or m_name in installment_merchants,
            },
        )
        entry["total"] = round(entry["total"] + float(t.get("amount") or 0), 2)
        entry["count"] += 1

    top_merchants = sorted(merchant_stats.values(), key=lambda x: x["total"], reverse=True)[:8]
    for m in top_merchants:
        m["avg_ticket"] = round(m["total"] / max(1, m["count"]), 2)
        m["share_pct"] = round((m["total"] / total_month_exp_all) * 100, 1) if total_month_exp_all > 0 else 0.0

    # --- 8. Actionable Suggestions & Alerts ---
    suggestions = _build_suggestions(
        projection=projection,
        cur_by_cat=cur_by_cat,
        anomalies=anomalies,
        budgets=budgets,
        accounts=accounts,
        subscriptions=subscriptions,
        subscriptions_monthly_total=subscriptions_monthly_total,
        installments=installments_list,
        installments_monthly_total=installments_monthly_total,
        installments_remaining_total=installments_remaining_total,
        one_off_items=one_off_items,
        top_merchants=top_merchants,
        ref_today=ref_today,
    )

    # --- 9. Health Score ---
    health = _compute_health_score(
        projection=projection,
        cur_by_cat=cur_by_cat,
        budgets=budgets,
        accounts=accounts,
        has_data=bool(real_txs or accounts),
    )

    return {
        "projection": projection,
        "health": health,
        "suggestions": suggestions,
        "anomalies": anomalies,
        "one_off_expenses": {
            "items": one_off_items,
            "total": one_off_so_far,
            "count": len(one_off_items),
        },
        "installments": {
            "items": installments_list,
            "monthly_total": installments_monthly_total,
            "remaining_total": installments_remaining_total,
            "count": len(installments_list),
        },
        "subscriptions": {
            "items": subscriptions,
            "monthly_total": subscriptions_monthly_total,
            "yearly_total": round(subscriptions_monthly_total * 12, 2),
            "count": len(subscriptions),
        },
        "top_merchants": top_merchants,
    }


def _detect_installments(
    real_txs: list[dict[str, Any]],
    *,
    ym: str,
    month_end: date,
) -> tuple[list[dict[str, Any]], set[Any], set[str]]:
    """Detect finite credit card installment plans (Parcelamentos) and compute exact remaining parcels."""
    expenses = [t for t in real_txs if t.get("type") == "expense"]

    # Group by (normalized merchant, rounded amount bucket to separate distinct purchases at same store)
    groups: dict[tuple[str, int], list[dict[str, Any]]] = defaultdict(list)
    for t in expenses:
        m_name = normalize_merchant_name(str(t.get("description") or ""))
        amt = round(float(t.get("amount") or 0), 2)
        # Round to nearest R$ 2 bucket so minor 1-cent rounding differences across parcels stay grouped
        amt_bucket = int(round(amt / 2.0))
        groups[(m_name, amt_bucket)].append(t)

    plans: list[dict[str, Any]] = []
    installment_tx_ids: set[Any] = set()
    installment_merchants: set[str] = set()

    for (merchant, _), txs in groups.items():
        txs.sort(key=lambda x: x["_date"])

        explicit_total = 0
        has_parcel_keyword = False
        has_future_after_month = False

        for t in txs:
            desc = str(t.get("description") or "")
            t_inst = t.get("total_installments")
            if not t_inst:
                _, parsed_t = parse_installment_info(t, desc)
                t_inst = parsed_t
            if t_inst and int(t_inst) > 1:
                explicit_total = max(explicit_total, int(t_inst))
            if _PARCEL_KEYWORD_RE.search(desc):
                has_parcel_keyword = True
            if t["_date"] > month_end:
                has_future_after_month = True

        # Only treat as an installment plan if explicitly marked OR has future scheduled parcels
        if not (explicit_total > 1 or has_parcel_keyword or has_future_after_month):
            continue

        distinct_months = sorted({t["_ym"] for t in txs})
        # If there's only 1 transaction without explicit total > 1 and no future parcels, check if keyword alone
        if explicit_total <= 1 and len(distinct_months) < 2 and not has_parcel_keyword:
            continue

        # Deduplicate by month (keep latest entry per month)
        by_month: dict[str, dict[str, Any]] = {}
        for t in txs:
            by_month[t["_ym"]] = t
        ordered_months = sorted(by_month.keys())

        inferred_total = max(explicit_total, len(ordered_months))
        if inferred_total <= 1:
            continue

        # Determine how many installments are paid up to `ym` and how many remain AFTER `ym`
        tx_in_ym = by_month.get(ym)
        future_months = [m for m in ordered_months if m > ym]
        past_or_current_months = [m for m in ordered_months if m <= ym]

        current_num = None
        if tx_in_ym:
            c_num = tx_in_ym.get("installment_number")
            if not c_num:
                c_num, _ = parse_installment_info(tx_in_ym, str(tx_in_ym.get("description") or ""))
            if c_num and 1 <= int(c_num) <= inferred_total:
                current_num = int(c_num)

        if current_num is None:
            current_num = len(past_or_current_months) if past_or_current_months else 0

        if explicit_total > 1 and current_num > 0:
            remaining_after_month = max(0, inferred_total - current_num)
        else:
            remaining_after_month = len(future_months)

        # Skip plans that already finished completely before `ym`
        if not tx_in_ym and remaining_after_month == 0:
            continue

        amounts = [round(float(t.get("amount") or 0), 2) for t in txs]
        parcel_amt = round(float(tx_in_ym["amount"]) if tx_in_ym else float(median(amounts)), 2)

        # End month = last scheduled parcel month, or calculated from remaining installments
        if future_months and len(future_months) >= remaining_after_month:
            end_ym = future_months[-1]
        else:
            end_ym = _month_shift(ym, remaining_after_month)

        remaining_total = round(remaining_after_month * parcel_amt, 2)
        plan_total = round(inferred_total * parcel_amt, 2)

        for t in txs:
            if t.get("id") is not None:
                installment_tx_ids.add(t["id"])
        installment_merchants.add(merchant)

        ref_tx = tx_in_ym or txs[-1]
        cat = ref_tx.get("category") or "Shopping"
        plans.append(
            {
                "merchant": merchant,
                "category": cat,
                "category_label": CATEGORY_LABELS_PT.get(cat, cat),
                "installment_amount": parcel_amt,
                "current_installment": current_num,
                "total_installments": inferred_total,
                "remaining_installments": remaining_after_month,
                "remaining_total": remaining_total,
                "plan_total": plan_total,
                "end_month": end_ym,
                "in_selected_month": tx_in_ym is not None,
            }
        )

    plans.sort(key=lambda x: (x["remaining_total"], x["installment_amount"]), reverse=True)
    return plans, installment_tx_ids, installment_merchants


def _detect_subscriptions(
    real_txs: list[dict[str, Any]],
    *,
    anchor_date: date,
    installment_tx_ids: set[Any],
    installment_merchants: set[str],
) -> list[dict[str, Any]]:
    """Detect true ongoing subscriptions & fixed bills (excluding installments, Pix transfers, and one-offs)."""
    cutoff = anchor_date - timedelta(days=135)
    recency_cutoff = anchor_date - timedelta(days=65)
    known_canonicals = {canonical for _, canonical in KNOWN_SUBSCRIPTION_PATTERNS}

    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for t in real_txs:
        if t.get("type") != "expense":
            continue
        dt: date = t["_date"]
        if dt < cutoff or dt > anchor_date:
            continue
        if t.get("id") in installment_tx_ids:
            continue
        desc = str(t.get("description") or "")
        merchant = normalize_merchant_name(desc)
        if merchant in installment_merchants:
            continue

        is_known = merchant in known_canonicals
        # Block false positives: generic Pix/debit transfers, restaurants/hamburguerias/markets, retail stores
        if not is_known:
            if _PIX_OR_DEBIT_RE.search(desc):
                continue
            if _NON_SUB_MERCHANT_RE.search(desc) or _NON_SUB_MERCHANT_RE.search(merchant):
                continue
            if t.get("category") in ("Food", "Shopping"):
                continue

        grouped[merchant].append(t)

    detected: list[dict[str, Any]] = []
    for merchant, txs in grouped.items():
        txs.sort(key=lambda x: x["_date"])
        last_tx = txs[-1]
        last_dt: date = last_tx["_date"]

        # Ignore inactive / canceled services that haven't charged in the last 65 days
        if last_dt < recency_cutoff:
            continue

        months_seen = sorted({t["_ym"] for t in txs})
        amounts = [round(float(t.get("amount") or 0), 2) for t in txs]
        if not amounts:
            continue

        med_amt = round(float(median(amounts)), 2)
        is_known = merchant in known_canonicals

        consistent_recurring = False
        if len(months_seen) >= 3 and med_amt > 0:
            within_band = [a for a in amounts if abs(a - med_amt) / med_amt <= 0.10]
            avg_tx_per_month = len(txs) / len(months_seen)
            if len(within_band) >= 3 and avg_tx_per_month <= 1.3:
                consistent_recurring = True

        if not consistent_recurring and not (is_known and len(txs) / max(1, len(months_seen)) <= 2.0):
            continue

        # Advance next_expected_date until >= anchor_date (never show a past date as "next")
        next_dt = last_dt
        for _ in range(12):
            nxt_ym = _month_shift(next_dt.strftime("%Y-%m"), 1)
            ny, nm = map(int, nxt_ym.split("-"))
            next_dt = date(ny, nm, min(last_dt.day, calendar.monthrange(ny, nm)[1]))
            if next_dt >= anchor_date:
                break

        cat = last_tx.get("category") or "Other"
        amt_now = round(float(last_tx.get("amount") or med_amt), 2)
        detected.append(
            {
                "merchant": merchant,
                "category": cat,
                "category_label": CATEGORY_LABELS_PT.get(cat, cat),
                "amount": amt_now,
                "average_amount": med_amt,
                "months_detected": len(months_seen),
                "last_charge_date": last_dt.isoformat(),
                "next_expected_date": next_dt.isoformat(),
                "confidence": "high" if (consistent_recurring or is_known) else "medium",
            }
        )

    detected.sort(key=lambda x: x["amount"], reverse=True)
    return detected


def _build_suggestions(
    *,
    projection: dict[str, Any],
    cur_by_cat: dict[str, float],
    anomalies: list[dict[str, Any]],
    budgets: dict[str, float],
    accounts: list[dict[str, Any]],
    subscriptions: list[dict[str, Any]],
    subscriptions_monthly_total: float,
    installments: list[dict[str, Any]],
    installments_monthly_total: float,
    installments_remaining_total: float,
    one_off_items: list[dict[str, Any]],
    top_merchants: list[dict[str, Any]],
    ref_today: date,
) -> list[dict[str, Any]]:
    suggestions: list[dict[str, Any]] = []

    def add(severity: str, icon: str, title: str, detail: str, potential_savings: float | None = None) -> None:
        suggestions.append(
            {
                "severity": severity,
                "icon": icon,
                "title": title,
                "detail": detail,
                "potential_savings": round(potential_savings, 2) if potential_savings and potential_savings > 0 else None,
            }
        )

    # 1. Month-end deficit projection
    if projection["expected_income"] > 0 and projection["projected_balance"] < 0:
        deficit = abs(projection["projected_balance"])
        add(
            "danger",
            "🚨",
            "Projeção de fechamento acima da sua receita",
            f"Somando fixos/parcelas, gastos pontuais e o ritmo variável ({_brl(projection['daily_avg'])}/dia), a projeção é fechar em "
            f"{_brl(projection['projected_expenses'])} (déficit de {_brl(deficit)}). Tente manter os gastos variáveis em até {_brl(projection['safe_daily_spend'])}/dia.",
            potential_savings=deficit,
        )
    elif projection["vs_avg_pct"] is not None and projection["vs_avg_pct"] >= 15.0:
        extra = projection["projected_expenses"] - projection["avg_monthly_expense"]
        add(
            "warning",
            "📈",
            f"Projeção +{projection['vs_avg_pct']:.0f}% acima da sua média",
            f"A projeção realista de {_brl(projection['projected_expenses'])} supera sua média mensal de {_brl(projection['avg_monthly_expense'])} em {_brl(extra)}.",
            potential_savings=extra,
        )

    # 2. One-off expenses transparency note
    if one_off_items and projection["one_off_so_far"] >= 200.0:
        names = ", ".join(x["merchant"] for x in one_off_items[:3])
        add(
            "tip",
            "📌",
            f"{len(one_off_items)} gasto(s) pontual(is) isolado(s) na projeção ({_brl(projection['one_off_so_far'])})",
            f"Consideramos {names} apenas uma vez neste mês, sem multiplicar esse valor para os dias restantes.",
        )

    # 3. Active installments overview
    if installments and installments_remaining_total >= 100.0:
        add(
            "tip",
            "🧾",
            f"{len(installments)} parcelamento(s) ativo(s) — saldo restante de {_brl(installments_remaining_total)}",
            f"As parcelas comprometem {_brl(installments_monthly_total)} neste mês e terminam conforme o prazo de cada compra (não entram como assinatura anual).",
        )

    # 4. Budget alerts
    for cat, limit in budgets.items():
        if not limit or limit <= 0:
            continue
        spent = round(cur_by_cat.get(cat, 0.0), 2)
        pct = (spent / limit) * 100
        label = CATEGORY_LABELS_PT.get(cat, cat)
        if pct >= 100:
            add(
                "danger",
                "🛑",
                f"Orçamento estourado em {label}",
                f"Você já gastou {_brl(spent)} de {_brl(limit)} ({pct:.0f}%). Evite novos gastos nessa categoria até o fechamento do mês.",
                potential_savings=spent - limit,
            )
        elif pct >= 80:
            add(
                "warning",
                "⚠️",
                f"{label} perto do limite ({pct:.0f}%)",
                f"Restam apenas {_brl(limit - spent)} do seu orçamento de {_brl(limit)} para os próximos {projection['days_remaining']} dias.",
            )

    # 5. Category anomalies
    for anom in anomalies[:2]:
        add(
            "warning",
            "🔍",
            f"Alta fora do padrão em {anom['category_label']} (+{anom['diff_pct']:.0f}%)",
            f"Você gastou {_brl(anom['current'])} neste mês contra sua média de {_brl(anom['average'])}. "
            f"Voltar ao padrão economizaria {_brl(anom['diff_amount'])}/mês.",
            potential_savings=anom["diff_amount"],
        )

    # 6. Credit card utilization & due dates
    for acc in accounts:
        if acc.get("type") != "CREDIT":
            continue
        used = float(acc.get("balance") or 0)
        limit = float(acc.get("credit_limit") or 0)
        name = acc.get("name") or "Cartão de crédito"
        if limit > 0 and (used / limit) >= 0.70:
            pct = round((used / limit) * 100)
            add(
                "warning",
                "💳",
                f"Limite alto comprometido no {name} ({pct}%)",
                f"Fatura atual em {_brl(used)} de {_brl(limit)}. Manter o uso abaixo de 30–50% ajuda no controle de fluxo e score.",
            )
        due_dt = _parse_date_safe(acc.get("balance_due_date"))
        if due_dt and used > 0:
            days_to_due = (due_dt - ref_today).days
            if 0 <= days_to_due <= 5:
                due_txt = "hoje" if days_to_due == 0 else f"em {days_to_due} dia(s)"
                add(
                    "tip",
                    "📅",
                    f"Fatura do {name} vence {due_txt}",
                    f"Valor atual de {_brl(used)} com vencimento em {due_dt.strftime('%d/%m/%Y')}.",
                )

    # 7. True subscriptions review
    if subscriptions and subscriptions_monthly_total >= 80.0:
        yearly = subscriptions_monthly_total * 12
        add(
            "tip",
            "🔁",
            f"{len(subscriptions)} assinatura(s) fixa(s) somam {_brl(subscriptions_monthly_total)}/mês",
            f"Custo anual estimado de {_brl(yearly)}. Revise serviços pouco usados — cortar 20% liberaria {_brl(subscriptions_monthly_total * 0.2)}/mês.",
            potential_savings=subscriptions_monthly_total * 0.2,
        )

    # 8. Top merchant concentration (ignoring installment plans)
    non_inst_top = [m for m in top_merchants if not m.get("is_installment")]
    if non_inst_top and non_inst_top[0]["share_pct"] >= 18.0 and non_inst_top[0]["total"] >= 150.0:
        tm = non_inst_top[0]
        add(
            "tip",
            "🏪",
            f"{tm['merchant']} concentra {tm['share_pct']:.0f}% dos seus gastos",
            f"Foram {tm['count']} lançamento(s) somando {_brl(tm['total'])} (ticket médio de {_brl(tm['avg_ticket'])}). "
            f"Reduzir em 25% geraria {_brl(tm['total'] * 0.25)} de economia.",
            potential_savings=tm["total"] * 0.25,
        )

    # 9. Savings rate feedback
    sr = projection["savings_rate"]
    if sr is not None:
        if sr >= 20.0:
            add(
                "positive",
                "🌟",
                f"Excelente taxa de poupança ({sr:.0f}%)",
                f"Você está guardando {_brl(projection['balance_so_far'])} neste mês — acima da meta recomendada de 20%.",
            )
        elif sr >= 0 and projection["spent_so_far"] > 0:
            target_save = projection["income_so_far"] * 0.20
            gap = max(0.0, target_save - projection["balance_so_far"])
            add(
                "tip",
                "🎯",
                f"Taxa de poupança em {sr:.0f}% (meta sugerida: 20%)",
                f"Para atingir 20% de economia no mês, busque reduzir cerca de {_brl(gap)} em categorias variáveis.",
                potential_savings=gap,
            )

    if not suggestions:
        add(
            "positive",
            "✨",
            "Conecte seus bancos para gerar insights automáticos",
            "Assim que o Pluggy sincronizar suas contas e cartões, você verá projeção de fechamento, parcelamentos ativos, assinaturas e sugestões de economia aqui.",
        )

    return suggestions


def _compute_health_score(
    *,
    projection: dict[str, Any],
    cur_by_cat: dict[str, float],
    budgets: dict[str, float],
    accounts: list[dict[str, Any]],
    has_data: bool,
) -> dict[str, Any]:
    if not has_data:
        return {"score": None, "label": "Sem dados", "tone": "neutral"}

    score = 70
    sr = projection["savings_rate"]
    if sr is not None:
        if sr >= 25:
            score += 20
        elif sr >= 15:
            score += 12
        elif sr >= 5:
            score += 4
        elif sr < 0:
            score -= 22
        else:
            score -= 6

    if projection["expected_income"] > 0 and projection["projected_balance"] < 0:
        score -= 12

    for cat, limit in budgets.items():
        if limit and limit > 0:
            ratio = cur_by_cat.get(cat, 0.0) / limit
            if ratio > 1.0:
                score -= 8
            elif ratio <= 0.8:
                score += 2

    for acc in accounts:
        if acc.get("type") == "CREDIT":
            limit = float(acc.get("credit_limit") or 0)
            used = float(acc.get("balance") or 0)
            if limit > 0:
                util = used / limit
                if util > 0.8:
                    score -= 10
                elif util > 0.6:
                    score -= 5

    score = max(0, min(100, int(round(score))))
    if score >= 80:
        label, tone = "Excelente", "good"
    elif score >= 60:
        label, tone = "Saudável", "ok"
    elif score >= 40:
        label, tone = "Atenção", "warn"
    else:
        label, tone = "Crítico", "bad"

    return {"score": score, "label": label, "tone": tone}


def _brl(val: float) -> str:
    formatted = f"{float(val):,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return f"R$ {formatted}"
