"""Financial statements built from the double-entry ledger."""

from __future__ import annotations

from calendar import monthrange
from datetime import date, datetime, timedelta

from sqlalchemy import func, select

from app.extensions import db
from app.models import (
    Account,
    BankReconciliation,
    CustomerInvoice,
    FixedAsset,
    JournalEntry,
    JournalLine,
    Sale,
    SupplierBill,
)
from app.services.accounting import CASH_KEYS, ensure_chart, local_date
from app.services.timezones import local_range_bounds
from app.utils import utcnow


def _as_day(value, fallback: date | None = None) -> date:
    if value is None or value == "":
        return fallback or utcnow().date()
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return fallback or utcnow().date()


def month_bounds(company, day: date | None = None) -> tuple[date, date]:
    day = day or local_date(company)
    return day.replace(day=1), day.replace(day=monthrange(day.year, day.month)[1])


def fiscal_year_bounds(company, day: date | None = None) -> tuple[date, date]:
    day = day or local_date(company)
    month = int(company.module_config("accounting").get("fiscal_year_start_month", 1) or 1)
    month = min(12, max(1, month))
    start = date(day.year if day.month >= month else day.year - 1, month, 1)
    end = date(start.year + 1, start.month, 1) - timedelta(days=1)
    return start, end


def _raw_balances(company_id: int, *, start: date | None = None, end: date | None = None) -> dict[int, tuple[int, int]]:
    """(debit, credit) totals per account for posted entries in the range."""
    stmt = (
        select(
            JournalLine.account_id,
            func.coalesce(func.sum(JournalLine.debit_cents), 0),
            func.coalesce(func.sum(JournalLine.credit_cents), 0),
        )
        .join(JournalEntry, JournalEntry.id == JournalLine.entry_id)
        .where(JournalLine.company_id == company_id, JournalEntry.status == "posted")
    )
    if start is not None:
        stmt = stmt.where(JournalEntry.entry_date >= start)
    if end is not None:
        stmt = stmt.where(JournalEntry.entry_date <= end)
    stmt = stmt.group_by(JournalLine.account_id)
    return {
        int(account_id): (int(debit or 0), int(credit or 0))
        for account_id, debit, credit in db.session.execute(stmt).all()
    }


def balances(company, *, start: date | None = None, end: date | None = None) -> dict[int, tuple[int, int]]:
    """Public wrapper: ``{account_id: (debit_cents, credit_cents)}``."""
    return _raw_balances(company.id, start=start, end=end)


def _accounts(company_id: int) -> dict[int, Account]:
    return {row.id: row for row in Account.query.filter_by(company_id=company_id).all()}


def _natural(account: Account, debit: int, credit: int) -> int:
    return (debit - credit) if account.normal_side == "debit" else (credit - debit)


def account_balance(company, account: Account, *, end: date | None = None) -> int:
    balances = _raw_balances(company.id, end=end)
    debit, credit = balances.get(account.id, (0, 0))
    return _natural(account, debit, credit)


def system_balance(company, system_key: str, *, end: date | None = None) -> int:
    account = ensure_chart(company).get(system_key)
    if account is None:
        return 0
    return account_balance(company, account, end=end)


def trial_balance(company, as_of: date) -> dict:
    balances = _raw_balances(company.id, end=as_of)
    accounts = _accounts(company.id)
    rows = []
    debit_total = 0
    credit_total = 0
    for account_id, (debit, credit) in balances.items():
        account = accounts.get(account_id)
        if account is None:
            continue
        net = debit - credit
        if net == 0:
            continue
        debit_balance = net if net > 0 else 0
        credit_balance = -net if net < 0 else 0
        debit_total += debit_balance
        credit_total += credit_balance
        rows.append({
            "account_id": account_id,
            "code": account.code,
            "name": account.name,
            "type": account.type,
            "debit_cents": debit_balance,
            "credit_cents": credit_balance,
        })
    rows.sort(key=lambda row: row["code"])
    return {
        "as_of": as_of.isoformat(),
        "rows": rows,
        "totals": {"debit_cents": debit_total, "credit_cents": credit_total},
        "balanced": debit_total == credit_total,
    }


def profit_loss(company, start: date, end: date) -> dict:
    balances = _raw_balances(company.id, start=start, end=end)
    accounts = _accounts(company.id)
    income_rows = []
    expense_rows = []
    income_total = 0
    expense_total = 0
    for account_id, (debit, credit) in balances.items():
        account = accounts.get(account_id)
        if account is None:
            continue
        if account.type == "income":
            amount = credit - debit
            if amount:
                income_total += amount
                income_rows.append({"account_id": account_id, "code": account.code, "name": account.name, "amount_cents": amount})
        elif account.type == "expense":
            amount = debit - credit
            if amount:
                expense_total += amount
                expense_rows.append({"account_id": account_id, "code": account.code, "name": account.name, "amount_cents": amount})
    income_rows.sort(key=lambda row: row["code"])
    expense_rows.sort(key=lambda row: row["code"])
    return {
        "from": start.isoformat(),
        "to": end.isoformat(),
        "income": income_rows,
        "expenses": expense_rows,
        "income_total_cents": income_total,
        "expense_total_cents": expense_total,
        "net_profit_cents": income_total - expense_total,
    }


def balance_sheet(company, as_of: date) -> dict:
    balances = _raw_balances(company.id, end=as_of)
    accounts = _accounts(company.id)
    assets: list[dict] = []
    liabilities: list[dict] = []
    equity: list[dict] = []
    asset_total = liability_total = equity_total = 0
    earnings = 0
    for account_id, (debit, credit) in balances.items():
        account = accounts.get(account_id)
        if account is None:
            continue
        if account.type == "asset":
            amount = debit - credit
            if amount:
                asset_total += amount
                assets.append({"account_id": account_id, "code": account.code, "name": account.name, "amount_cents": amount})
        elif account.type == "liability":
            amount = credit - debit
            if amount:
                liability_total += amount
                liabilities.append({"account_id": account_id, "code": account.code, "name": account.name, "amount_cents": amount})
        elif account.type == "equity":
            amount = credit - debit
            if amount:
                equity_total += amount
                equity.append({"account_id": account_id, "code": account.code, "name": account.name, "amount_cents": amount})
        elif account.type == "income":
            earnings += credit - debit
        elif account.type == "expense":
            earnings -= debit - credit
    if earnings:
        equity.append({"account_id": None, "code": "", "name": "Current earnings", "amount_cents": earnings})
        equity_total += earnings
    assets.sort(key=lambda row: row["code"])
    liabilities.sort(key=lambda row: row["code"])
    equity.sort(key=lambda row: row["code"] or "9999")
    return {
        "as_of": as_of.isoformat(),
        "assets": assets,
        "liabilities": liabilities,
        "equity": equity,
        "asset_total_cents": asset_total,
        "liability_total_cents": liability_total,
        "equity_total_cents": equity_total,
        "balanced": asset_total == liability_total + equity_total,
        "difference_cents": asset_total - liability_total - equity_total,
    }


def general_ledger(company, account: Account, start: date, end: date) -> dict:
    opening_raw = _raw_balances(company.id, end=start - timedelta(days=1)).get(account.id, (0, 0))
    opening = _natural(account, *opening_raw)
    stmt = (
        select(JournalLine, JournalEntry)
        .join(JournalEntry, JournalEntry.id == JournalLine.entry_id)
        .where(
            JournalLine.company_id == company.id,
            JournalLine.account_id == account.id,
            JournalEntry.status == "posted",
            JournalEntry.entry_date >= start,
            JournalEntry.entry_date <= end,
        )
        .order_by(JournalEntry.entry_date.asc(), JournalEntry.id.asc(), JournalLine.id.asc())
    )
    running = opening
    rows = []
    debit_total = 0
    credit_total = 0
    for line, entry in db.session.execute(stmt).all():
        debit = int(line.debit_cents or 0)
        credit = int(line.credit_cents or 0)
        delta = (debit - credit) if account.normal_side == "debit" else (credit - debit)
        running += delta
        debit_total += debit
        credit_total += credit
        rows.append({
            "id": line.id,
            "date": entry.entry_date.isoformat() if entry.entry_date else None,
            "entry_id": entry.id,
            "number": entry.number,
            "source_type": entry.source_type,
            "reference": entry.reference or "",
            "memo": line.memo or entry.memo or "",
            "debit_cents": debit,
            "credit_cents": credit,
            "balance_cents": running,
        })
    return {
        "account": account.to_dict(),
        "from": start.isoformat(),
        "to": end.isoformat(),
        "opening_cents": opening,
        "closing_cents": running,
        "total_debit_cents": debit_total,
        "total_credit_cents": credit_total,
        "rows": rows,
    }


SOURCE_LABELS = {
    "sale": "Sales",
    "sale_void": "Voided sales",
    "refund": "Refunds",
    "expense": "Expenses",
    "expense_void": "Voided expenses",
    "supplier_bill": "Supplier bills",
    "supplier_bill_void": "Voided supplier bills",
    "supplier_payment": "Supplier payments",
    "supplier_payment_void": "Voided supplier payments",
    "customer_invoice": "Customer invoices",
    "customer_invoice_void": "Voided customer invoices",
    "customer_payment": "Customer receipts",
    "customer_payment_void": "Voided customer receipts",
    "stock_receipt": "Stock receipts",
    "stock_adjustment": "Stock adjustments",
    "stock_revaluation": "Stock revaluations",
    "layby_payment": "Lay-by payments",
    "layby_cancel": "Lay-by cancellations",
    "store_credit": "Store credit",
    "asset_purchase": "Asset purchases",
    "asset_disposal": "Asset disposals",
    "depreciation": "Depreciation",
    "transfer": "Transfers",
    "opening": "Opening balances",
    "manual": "Manual journals",
    "reversal": "Reversals",
}


def cash_flow(company, start: date, end: date) -> dict:
    accounts = [a for a in Account.query.filter_by(company_id=company.id).all() if a.is_cash or a.system_key in CASH_KEYS]
    account_ids = [a.id for a in accounts]
    opening_map = _raw_balances(company.id, end=start - timedelta(days=1)) if account_ids else {}
    period = _raw_balances(company.id, start=start, end=end) if account_ids else {}
    rows = []
    opening_total = inflow_total = outflow_total = 0
    for account in sorted(accounts, key=lambda row: row.code):
        opening = _raw_balances_signed(opening_map.get(account.id, (0, 0)))
        debit, credit = period.get(account.id, (0, 0))
        closing = opening + debit - credit
        opening_total += opening
        inflow_total += debit
        outflow_total += credit
        rows.append({
            "account_id": account.id,
            "code": account.code,
            "name": account.name,
            "opening_cents": opening,
            "in_cents": debit,
            "out_cents": credit,
            "closing_cents": closing,
        })
    # Breakdown of what moved cash by source document.
    breakdown_rows = []
    if account_ids:
        stmt = (
            select(
                JournalEntry.source_type,
                func.coalesce(func.sum(JournalLine.debit_cents), 0),
                func.coalesce(func.sum(JournalLine.credit_cents), 0),
            )
            .join(JournalLine, JournalLine.entry_id == JournalEntry.id)
            .where(
                JournalLine.company_id == company.id,
                JournalLine.account_id.in_(account_ids),
                JournalEntry.status == "posted",
                JournalEntry.entry_date >= start,
                JournalEntry.entry_date <= end,
            )
            .group_by(JournalEntry.source_type)
        )
        for source_type, debit, credit in db.session.execute(stmt).all():
            breakdown_rows.append({
                "source_type": source_type,
                "label": SOURCE_LABELS.get(source_type, source_type.replace("_", " ").title()),
                "in_cents": int(debit or 0),
                "out_cents": int(credit or 0),
                "net_cents": int(debit or 0) - int(credit or 0),
            })
        breakdown_rows.sort(key=lambda row: row["in_cents"] + row["out_cents"], reverse=True)
    return {
        "from": start.isoformat(),
        "to": end.isoformat(),
        "rows": rows,
        "breakdown": breakdown_rows,
        "opening_total_cents": opening_total,
        "inflow_total_cents": inflow_total,
        "outflow_total_cents": outflow_total,
        "closing_total_cents": opening_total + inflow_total - outflow_total,
    }


def _raw_balances_signed(pair: tuple[int, int]) -> int:
    return int(pair[0] or 0) - int(pair[1] or 0)


def tax_summary(company, start: date, end: date) -> dict:
    balances = _raw_balances(company.id, start=start, end=end)
    chart = ensure_chart(company)
    output_account = chart.get("tax_output")
    input_account = chart.get("tax_input")
    output_debit, output_credit = balances.get(output_account.id, (0, 0)) if output_account else (0, 0)
    input_debit, input_credit = balances.get(input_account.id, (0, 0)) if input_account else (0, 0)
    output_tax = output_credit - output_debit
    input_tax = input_debit - input_credit
    from app.services.timezones import local_range_bounds

    start_utc, end_utc = local_range_bounds(start, end, company)
    sales_tax = (
        db.session.execute(
            select(func.coalesce(func.sum(Sale.tax_cents), 0)).where(
                Sale.company_id == company.id,
                Sale.created_at >= start_utc,
                Sale.created_at <= end_utc,
                Sale.status.in_(["completed", "partially_refunded", "refunded"]),
            )
        ).scalar_one()
        or 0
    )
    return {
        "from": start.isoformat(),
        "to": end.isoformat(),
        "output_tax_cents": int(output_tax),
        "input_tax_cents": int(input_tax),
        "net_payable_cents": int(output_tax - input_tax),
        "sales_tax_recorded_cents": int(sales_tax),
    }


def overview(company, start: date, end: date) -> dict:
    chart = ensure_chart(company)
    today = local_date(company)
    accounts = Account.query.filter_by(company_id=company.id).all()
    by_id = {account.id: account for account in accounts}
    raw_all = _raw_balances(company.id, end=today)
    raw_period = _raw_balances(company.id, start=start, end=end)

    def balance_of(account_id: int | None) -> int:
        if account_id is None:
            return 0
        account = by_id.get(account_id)
        debit, credit = raw_all.get(account_id, (0, 0))
        if account is None:
            return debit - credit
        return (debit - credit) if account.normal_side == "debit" else (credit - debit)

    def is_capital(account: Account | None) -> bool:
        # Owner capital and any custom equity account; drawings, opening equity
        # and retained earnings are not fresh capital pooled into the business.
        return account is not None and account.type == "equity" and account.system_key not in {
            "opening_balance_equity", "owner_drawings", "retained_earnings",
        }

    cash_cents = 0
    for account in accounts:
        if account.is_cash or account.system_key in CASH_KEYS:
            debit, credit = raw_all.get(account.id, (0, 0))
            cash_cents += debit - credit
    revenue_cents = 0
    expenses_cents = 0
    capital_injected_cents = 0
    for account_id, (debit, credit) in raw_period.items():
        account = by_id.get(account_id)
        if account is None:
            continue
        if account.type == "income":
            revenue_cents += credit - debit
        elif account.type == "expense":
            expenses_cents += debit - credit
        elif is_capital(account):
            capital_injected_cents += credit - debit
    capital_balance_cents = sum(
        int(raw_all.get(account.id, (0, 0))[1] or 0) - int(raw_all.get(account.id, (0, 0))[0] or 0)
        for account in accounts
        if is_capital(account)
    )
    output = chart.get("tax_output")
    tax_in = chart.get("tax_input")
    tax_due = balance_of(output.id if output else None) - balance_of(tax_in.id if tax_in else None)
    recent = (
        JournalEntry.query.filter_by(company_id=company.id, status="posted")
        .order_by(JournalEntry.entry_date.desc(), JournalEntry.id.desc())
        .limit(8)
        .all()
    )
    return {
        "from": start.isoformat(),
        "to": end.isoformat(),
        "as_of": today.isoformat(),
        "cash_bank_cents": int(cash_cents),
        "receivables_cents": balance_of(chart["accounts_receivable"].id),
        "payables_cents": balance_of(chart["accounts_payable"].id),
        "inventory_cents": balance_of(chart["inventory"].id),
        "revenue_cents": revenue_cents,
        "expenses_cents": expenses_cents,
        "net_profit_cents": revenue_cents - expenses_cents,
        "capital_injected_cents": int(capital_injected_cents),
        "capital_balance_cents": int(capital_balance_cents),
        "tax_due_cents": int(tax_due),
        "open_bills": SupplierBill.query.filter(
            SupplierBill.company_id == company.id,
            SupplierBill.status.in_(["open", "partial"]),
        ).count(),
        "open_invoices": CustomerInvoice.query.filter(
            CustomerInvoice.company_id == company.id,
            CustomerInvoice.status.in_(["open", "partial"]),
        ).count(),
        "active_assets": FixedAsset.query.filter_by(company_id=company.id, status="active").count(),
        "entries_this_period": JournalEntry.query.filter(
            JournalEntry.company_id == company.id,
            JournalEntry.entry_date >= start,
            JournalEntry.entry_date <= end,
        ).count(),
        "recent_entries": [entry.to_dict() for entry in recent],
        "has_activity": bool(raw_all),
        "reconciliations": BankReconciliation.query.filter_by(company_id=company.id, status="in_progress").count(),
    }
