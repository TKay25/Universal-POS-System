"""Double-entry accounting: chart of accounts, ledger posting and auto-posting.

Every financial event the POS records (sales, refunds, stock movements, lay-bys,
store credit) is mirrored into balanced journal entries here. Manual journals,
expenses, supplier bills, customer invoices, banking and fixed assets post
through the same :func:`post_entry` gate so the books always stay balanced.
"""

from __future__ import annotations

import calendar
from datetime import date, datetime, timedelta

from sqlalchemy import func, select

from app.extensions import db
from app.models import (
    Account,
    BankReconciliation,
    Customer,
    CustomerInvoice,
    CustomerPayment,
    Expense,
    FixedAsset,
    JournalEntry,
    JournalLine,
    Layby,
    LaybyPayment,
    Refund,
    Sale,
    Supplier,
    SupplierBill,
    SupplierPayment,
)
from app.security import bad_request
from app.services.timezones import to_local
from app.utils import utcnow

# (code, name, type, system_key, is_cash)
DEFAULT_CHART: tuple[tuple[str, str, str, str, bool], ...] = (
    ("1000", "Cash on hand", "asset", "cash", True),
    ("1010", "Bank account", "asset", "bank", True),
    ("1100", "Accounts receivable", "asset", "accounts_receivable", False),
    ("1200", "Inventory", "asset", "inventory", False),
    ("1300", "Tax input (VAT on purchases)", "asset", "tax_input", False),
    ("1500", "Fixed assets", "asset", "fixed_assets", False),
    ("1510", "Accumulated depreciation", "asset", "accum_depreciation", False),
    ("2000", "Accounts payable", "liability", "accounts_payable", False),
    ("2100", "Tax payable (VAT on sales)", "liability", "tax_output", False),
    ("2200", "Customer store credit", "liability", "customer_store_credit", False),
    ("2300", "Lay-by deposits", "liability", "layby_deposits", False),
    ("2400", "Tips payable", "liability", "tips_payable", False),
    ("3000", "Opening balance equity", "equity", "opening_balance_equity", False),
    ("3100", "Owner capital", "equity", "owner_capital", False),
    ("3200", "Owner drawings", "equity", "owner_drawings", False),
    ("3900", "Retained earnings", "equity", "retained_earnings", False),
    ("4000", "Sales", "income", "sales", False),
    ("4100", "Sales returns & refunds", "income", "sales_returns", False),
    ("4200", "Discounts & loyalty", "income", "sales_discounts", False),
    ("4300", "Service charge", "income", "service_charge", False),
    ("4400", "Cash rounding", "income", "rounding", False),
    ("4900", "Other income", "income", "other_income", False),
    ("5000", "Cost of goods sold", "expense", "cost_of_goods_sold", False),
    ("5100", "Inventory adjustments & shrinkage", "expense", "inventory_adjustments", False),
    ("5200", "Loss on asset disposal", "expense", "asset_disposal_loss", False),
    ("6100", "Rent", "expense", "rent_expense", False),
    ("6200", "Utilities", "expense", "utilities_expense", False),
    ("6300", "Wages & salaries", "expense", "wages_expense", False),
    ("6400", "Transport & fuel", "expense", "transport_expense", False),
    ("6500", "Marketing", "expense", "marketing_expense", False),
    ("6600", "Bank charges", "expense", "bank_charges", False),
    ("6700", "Depreciation", "expense", "depreciation_expense", False),
    ("6900", "General expenses", "expense", "general_expenses", False),
)

CASH_KEYS = {"cash", "bank"}


# --------------------------------------------------------------------------- #
# Dates
# --------------------------------------------------------------------------- #
def local_date(company, when: datetime | None = None) -> date:
    local = to_local(when or utcnow(), company)
    return local.date() if local else (when or utcnow()).date()


def _parse_day(value) -> date | None:
    if not value:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        raise bad_request("That date is not valid.", {"date": "Use YYYY-MM-DD."})


def _add_months(start: date, months: int) -> date:
    index = start.month - 1 + months
    year = start.year + index // 12
    month = index % 12 + 1
    return date(year, month, min(start.day, calendar.monthrange(year, month)[1]))


def _months_elapsed(start: date, end: date) -> int:
    if end < start:
        return 0
    months = (end.year - start.year) * 12 + (end.month - start.month)
    if end.day < start.day:
        months -= 1
    return max(0, months)


# --------------------------------------------------------------------------- #
# Chart of accounts
# --------------------------------------------------------------------------- #
def ensure_chart(company) -> dict[str, Account]:
    """Create any missing default accounts; returns ``{system_key: Account}``."""
    rows = Account.query.filter_by(company_id=company.id).all()
    chart = {row.system_key: row for row in rows if row.system_key}
    if all(spec[3] in chart for spec in DEFAULT_CHART):
        return chart
    used_codes = {row.code for row in rows}
    for code, name, type_, key, is_cash in DEFAULT_CHART:
        if key in chart:
            continue
        final_code = code
        suffix = 1
        while final_code in used_codes:
            final_code = f"{code}-{suffix}"
            suffix += 1
        account = Account(
            company_id=company.id,
            code=final_code,
            name=name,
            type=type_,
            system_key=key,
            is_cash=is_cash,
        )
        db.session.add(account)
        used_codes.add(final_code)
        chart[key] = account
    db.session.flush()
    return chart


def account_for(company, system_key: str) -> Account:
    account = ensure_chart(company).get(system_key)
    if account is None:
        raise bad_request(f"The '{system_key}' account is missing from the chart of accounts.")
    return account


def next_number(company, key: str, prefix: str) -> str:
    """Monotonic document numbers like ``EXP-00001`` (cheap count-based scan)."""
    base = int((company.settings.get("accounting") or {}).get(f"next_{key}", 1) or 1)
    company.update_settings({"accounting": {f"next_{key}": base + 1}})
    return f"{prefix}-{base:05d}"


# --------------------------------------------------------------------------- #
# Posting gate
# --------------------------------------------------------------------------- #
def post_entry(
    company,
    *,
    entry_date,
    lines: list[dict],
    memo: str = "",
    source_type: str = "manual",
    source_id: int | None = None,
    reference: str = "",
    user=None,
    reversal_of_id: int | None = None,
    dedupe: bool = True,
) -> JournalEntry | None:
    """Write a balanced journal entry. Returns ``None`` when nothing to post."""
    if dedupe and source_id is not None:
        existing = JournalEntry.query.filter_by(
            company_id=company.id, source_type=source_type, source_id=source_id
        ).first()
        if existing is not None:
            return existing
    chart = ensure_chart(company)
    prepared: list[tuple[Account, int, int, str]] = []
    for raw in lines or []:
        account = raw.get("account")
        if account is None and raw.get("account_id") is not None:
            account = db.session.get(Account, int(raw["account_id"]))
        if account is None and raw.get("system_key"):
            account = chart.get(raw["system_key"])
        if account is None or int(account.company_id) != int(company.id):
            raise bad_request("Every journal line needs a valid account.", {"lines": "Unknown account."})
        debit = int(raw.get("debit_cents") or 0)
        credit = int(raw.get("credit_cents") or 0)
        if debit < 0 or credit < 0:
            raise bad_request("Amounts cannot be negative.", {"lines": "Negative amount."})
        if debit and credit:
            raise bad_request("A line is either a debit or a credit, not both.", {"lines": "Debit and credit on one line."})
        if not debit and not credit:
            continue
        prepared.append((account, debit, credit, (raw.get("memo") or "")[:200]))
    if not prepared:
        return None
    total_debit = sum(row[1] for row in prepared)
    total_credit = sum(row[2] for row in prepared)
    if total_debit != total_credit:
        diff = abs(total_debit - total_credit) / 100
        raise bad_request(
            f"Journal entry is out of balance by {diff:,.2f}.",
            {"lines": "Total debits must equal total credits."},
        )
    day = _parse_day(entry_date) or local_date(company)
    number = next_number(company, "entry", "JE")
    entry = JournalEntry(
        company_id=company.id,
        number=number,
        entry_date=day,
        memo=(memo or "")[:240],
        source_type=source_type,
        source_id=source_id,
        reference=(reference or "")[:80],
        reversal_of_id=reversal_of_id,
        created_by_id=user.id if user is not None and getattr(user, "id", None) else None,
    )
    for account, debit, credit, line_memo in prepared:
        entry.lines.append(
            JournalLine(
                company_id=company.id,
                account_id=account.id,
                debit_cents=debit,
                credit_cents=credit,
                memo=line_memo,
            )
        )
    db.session.add(entry)
    db.session.flush()
    return entry


def reverse_entry(
    company,
    entry: JournalEntry,
    *,
    day: date | None = None,
    source_type: str = "reversal",
    source_id: int | None = None,
    memo: str = "",
    reference: str = "",
    user=None,
) -> JournalEntry | None:
    """Post the mirror image of an entry. One reversal per (source_type, source_id)."""
    if entry is None:
        return None
    key_id = entry.id if source_id is None else source_id
    existing = JournalEntry.query.filter_by(
        company_id=company.id, source_type=source_type, source_id=key_id
    ).first()
    if existing is not None:
        return existing
    lines = [
        {
            "account_id": line.account_id,
            "debit_cents": line.credit_cents,
            "credit_cents": line.debit_cents,
            "memo": line.memo,
        }
        for line in entry.lines
    ]
    if not lines:
        return None
    return post_entry(
        company,
        entry_date=day or local_date(company),
        lines=lines,
        memo=memo or f"Reversal of {entry.number}",
        source_type=source_type,
        source_id=key_id,
        reference=reference or entry.reference or entry.number,
        user=user,
        reversal_of_id=entry.id,
        dedupe=False,
    )


# --------------------------------------------------------------------------- #
# Payment account mapping & allocation
# --------------------------------------------------------------------------- #
def payment_system_key(method_type: str | None) -> str:
    """Which ledger account a payment method lands in."""
    kind = (method_type or "").strip().lower()
    if kind == "cash":
        return "cash"
    if kind == "credit":
        return "customer_store_credit"
    return "bank"


def sale_applied_payments(sale) -> list[tuple[object, int]]:
    """Payments capped at the sale total so over-tendered change is excluded."""
    remaining = max(0, int(sale.total_cents or 0))
    rows: list[tuple[object, int]] = []
    for payment in sale.payments:
        amount = int(payment.amount_cents or 0)
        applied = min(amount, remaining)
        if applied > 0:
            rows.append((payment, applied))
            remaining -= applied
    if remaining > 0 and rows:
        payment, applied = rows[-1]
        rows[-1] = (payment, applied + remaining)
    return rows


def _payment_buckets(sale) -> dict[str, int]:
    buckets: dict[str, int] = {}
    for payment, value in sale_applied_payments(sale):
        key = payment_system_key(payment.method_type)
        buckets[key] = buckets.get(key, 0) + value
    return buckets


def refund_buckets(sale, amount_cents: int) -> dict[str, int]:
    """Spread an 'original method' refund across the accounts the sale paid into."""
    amount = max(0, int(amount_cents or 0))
    if amount <= 0:
        return {}
    buckets = _payment_buckets(sale) or {"cash": amount}
    total_paid = sum(buckets.values()) or amount
    entries = list(buckets.items())
    out: dict[str, int] = {}
    remaining = amount
    for index, (key, value) in enumerate(entries):
        share = remaining if index == len(entries) - 1 else int(round(amount * value / total_paid))
        share = max(0, min(share, remaining))
        if share:
            out[key] = out.get(key, 0) + share
        remaining -= share
    if remaining:
        out["cash"] = out.get("cash", 0) + remaining
    return out


# --------------------------------------------------------------------------- #
# POS events
# --------------------------------------------------------------------------- #
def post_sale(company, user, sale: Sale) -> JournalEntry | None:
    existing = JournalEntry.query.filter_by(
        company_id=company.id, source_type="sale", source_id=sale.id
    ).first()
    if existing is not None:
        return existing
    ensure_chart(company)
    lines: list[dict] = []
    applied = sale_applied_payments(sale)
    if sale.source == "layby":
        total_applied = sum(value for _, value in applied)
        if total_applied:
            lines.append({"system_key": "layby_deposits", "debit_cents": total_applied, "memo": "Lay-by deposits applied"})
    else:
        for key, value in _payment_buckets(sale).items():
            lines.append({"system_key": key, "debit_cents": value, "memo": "Payment received"})
    subtotal = int(sale.subtotal_cents or 0)
    tax = int(sale.tax_cents or 0)
    service = int(sale.service_charge_cents or 0)
    tip = int(sale.tip_cents or 0)
    rounding = int(sale.rounding_cents or 0)
    total = int(sale.total_cents or 0)
    redeem = max(0, subtotal + tax + service + tip - (total - rounding))
    if subtotal:
        lines.append({"system_key": "sales", "credit_cents": subtotal, "memo": "Sales"})
    if tax:
        lines.append({"system_key": "tax_output", "credit_cents": tax, "memo": "Tax on sales"})
    if service:
        lines.append({"system_key": "service_charge", "credit_cents": service, "memo": "Service charge"})
    if tip:
        lines.append({"system_key": "tips_payable", "credit_cents": tip, "memo": "Tips collected"})
    if rounding > 0:
        lines.append({"system_key": "rounding", "credit_cents": rounding, "memo": "Cash rounding"})
    elif rounding < 0:
        lines.append({"system_key": "rounding", "debit_cents": -rounding, "memo": "Cash rounding"})
    if redeem:
        lines.append({"system_key": "sales_discounts", "debit_cents": redeem, "memo": "Loyalty points redeemed"})
    cost = int(sale.cost_cents or 0)
    if cost > 0:
        lines.append({"system_key": "cost_of_goods_sold", "debit_cents": cost, "memo": "Cost of goods sold"})
        lines.append({"system_key": "inventory", "credit_cents": cost, "memo": "Stock sold"})
    if not lines:
        return None
    return post_entry(
        company,
        entry_date=local_date(company, sale.created_at),
        lines=lines,
        memo=f"Sale {sale.number}",
        source_type="sale",
        source_id=sale.id,
        reference=sale.number,
        user=user,
    )


def post_sale_void(company, user, sale: Sale) -> JournalEntry | None:
    entry = JournalEntry.query.filter_by(
        company_id=company.id, source_type="sale", source_id=sale.id
    ).first()
    if entry is None:
        return None
    return reverse_entry(
        company,
        entry,
        day=local_date(company),
        source_type="sale_void",
        source_id=sale.id,
        memo=f"Void sale {sale.number}",
        reference=sale.number,
        user=user,
    )


def post_refund(company, user, refund: Refund) -> JournalEntry | None:
    existing = JournalEntry.query.filter_by(
        company_id=company.id, source_type="refund", source_id=refund.id
    ).first()
    if existing is not None:
        return existing
    sale = refund.sale
    amount = int(refund.amount_cents or 0)
    if sale is None or amount <= 0:
        return None
    ensure_chart(company)
    tax_refund = 0
    restock_cost = 0
    for item in refund.items:
        sale_item = item.sale_item
        if sale_item is None:
            continue
        qty_total = float(sale_item.qty or 0) or 1.0
        share = float(item.qty or 0) / qty_total
        tax_refund += int(round(int(sale_item.tax_cents or 0) * share))
        product = sale_item.product
        if refund.restock and product is not None and product.track_stock:
            restock_cost += int(round(int(sale_item.cost_cents or 0) * float(item.qty or 0)))
    tax_refund = max(0, min(tax_refund, amount))
    net_refund = amount - tax_refund
    lines: list[dict] = []
    if net_refund:
        lines.append({"system_key": "sales_returns", "debit_cents": net_refund, "memo": "Refunded sales"})
    if tax_refund:
        lines.append({"system_key": "tax_output", "debit_cents": tax_refund, "memo": "Tax reversed on refund"})
    method = (refund.method or "original").lower()
    if method == "store_credit":
        lines.append({"system_key": "customer_store_credit", "credit_cents": amount, "memo": "Refund as store credit"})
    elif method == "cash":
        lines.append({"system_key": "cash", "credit_cents": amount, "memo": "Cash refund"})
    else:
        for key, share in refund_buckets(sale, amount).items():
            if share:
                lines.append({"system_key": key, "credit_cents": share, "memo": "Refund paid out"})
    if restock_cost > 0:
        lines.append({"system_key": "inventory", "debit_cents": restock_cost, "memo": "Returned to shelf"})
        lines.append({"system_key": "cost_of_goods_sold", "credit_cents": restock_cost, "memo": "Cost reversed on return"})
    return post_entry(
        company,
        entry_date=local_date(company, refund.created_at),
        lines=lines,
        memo=f"Refund {sale.number}",
        source_type="refund",
        source_id=refund.id,
        reference=sale.number,
        user=user,
    )


# --------------------------------------------------------------------------- #
# Stock adjustments & receipts
# --------------------------------------------------------------------------- #
def post_stock_movement(
    company,
    user,
    *,
    product,
    movement,
    delta: float,
    value_cents: int,
    funding_source: str | None = None,
    supplier: Supplier | None = None,
) -> JournalEntry | None:
    """Mirror a manual stock movement into Inventory (and cash/capital/AP)."""
    value = abs(int(round(value_cents or 0)))
    if value <= 0 or abs(float(delta or 0)) <= 0:
        return None
    ensure_chart(company)
    if delta > 0:
        source_type = "stock_receipt"
        lines = [{"system_key": "inventory", "debit_cents": value, "memo": f"Stock in: {product.name}"}]
        if supplier is not None:
            lines.append({"system_key": "accounts_payable", "credit_cents": value, "memo": f"Owed to {supplier.name}"})
        elif funding_source == "external":
            lines.append({"system_key": "owner_capital", "credit_cents": value, "memo": "Owner capital injected for stock"})
        else:
            lines.append({"system_key": "cash", "credit_cents": value, "memo": "Stock bought from cash"})
        memo = f"Stock received: {product.name} +{abs(float(delta)):g}"
    else:
        source_type = "stock_adjustment"
        lines = [
            {"system_key": "inventory_adjustments", "debit_cents": value, "memo": f"Stock out: {product.name}"},
            {"system_key": "inventory", "credit_cents": value, "memo": f"Stock out: {product.name}"},
        ]
        memo = f"Stock adjustment: {product.name} -{abs(float(delta)):g}"
    return post_entry(
        company,
        entry_date=local_date(company, movement.created_at if movement.created_at else None),
        lines=lines,
        memo=memo,
        source_type=source_type,
        source_id=movement.id,
        reference=movement.reference or product.sku or "",
        user=user,
    )


def post_stock_revaluation(
    company,
    user,
    *,
    product,
    delta_cents: int,
    memo: str = "",
    reference: str = "",
) -> JournalEntry | None:
    """Write the value of stock on hand up or down after a FIFO cost correction."""
    delta = int(delta_cents or 0)
    if delta == 0:
        return None
    ensure_chart(company)
    label = memo or f"Stock revalued: {product.name}"
    if delta > 0:
        lines = [
            {"system_key": "inventory", "debit_cents": delta, "memo": label},
            {"system_key": "inventory_adjustments", "credit_cents": delta, "memo": label},
        ]
    else:
        lines = [
            {"system_key": "inventory_adjustments", "debit_cents": -delta, "memo": label},
            {"system_key": "inventory", "credit_cents": -delta, "memo": label},
        ]
    return post_entry(
        company,
        entry_date=local_date(company),
        lines=lines,
        memo=label,
        source_type="stock_revaluation",
        reference=reference or product.sku or "",
        user=user,
        dedupe=False,
    )


# --------------------------------------------------------------------------- #
# Lay-bys & store credit
# --------------------------------------------------------------------------- #
def post_layby_payment(company, user, layby: Layby, payment: LaybyPayment) -> JournalEntry | None:
    amount = int(payment.amount_cents or 0)
    if amount <= 0:
        return None
    key = payment_system_key(payment.method_type)
    lines = [
        {"system_key": key, "debit_cents": amount, "memo": "Lay-by payment received"},
        {"system_key": "layby_deposits", "credit_cents": amount, "memo": f"Lay-by {layby.number}"},
    ]
    return post_entry(
        company,
        entry_date=local_date(company, payment.created_at or utcnow()),
        lines=lines,
        memo=f"Lay-by payment {layby.number}",
        source_type="layby_payment",
        source_id=payment.id,
        reference=layby.number,
        user=user,
    )


def post_layby_cancel(company, user, layby: Layby, *, refund_due_cents: int, forfeited_cents: int) -> JournalEntry | None:
    paid = int(layby.paid_cents or 0)
    if paid <= 0:
        return None
    refund_due_cents = max(0, int(refund_due_cents or 0))
    forfeited_cents = max(0, int(forfeited_cents or 0))
    lines = [{"system_key": "layby_deposits", "debit_cents": paid, "memo": f"Lay-by {layby.number} cancelled"}]
    if refund_due_cents:
        lines.append({"system_key": "customer_store_credit", "credit_cents": refund_due_cents, "memo": "Refund as store credit"})
    if forfeited_cents:
        lines.append({"system_key": "other_income", "credit_cents": forfeited_cents, "memo": "Cancellation fee"})
    remainder = paid - refund_due_cents - forfeited_cents
    if remainder > 0:
        lines.append({"system_key": "other_income", "credit_cents": remainder, "memo": "Cancellation remainder"})
    elif remainder < 0:
        lines.append({"system_key": "other_income", "debit_cents": -remainder, "memo": "Cancellation adjustment"})
    return post_entry(
        company,
        entry_date=local_date(company),
        lines=lines,
        memo=f"Lay-by cancelled {layby.number}",
        source_type="layby_cancel",
        source_id=layby.id,
        reference=layby.number,
        user=user,
    )


def post_store_credit_adjust(company, user, customer: Customer, delta_cents: int, note: str = "") -> JournalEntry | None:
    delta = int(delta_cents or 0)
    if delta == 0:
        return None
    label = f"Store credit {delta / 100:+.2f} · {customer.name}"
    if delta > 0:
        lines = [
            {"system_key": "sales_discounts", "debit_cents": delta, "memo": label},
            {"system_key": "customer_store_credit", "credit_cents": delta, "memo": label},
        ]
    else:
        lines = [
            {"system_key": "customer_store_credit", "debit_cents": -delta, "memo": label},
            {"system_key": "sales_discounts", "credit_cents": -delta, "memo": label},
        ]
    return post_entry(
        company,
        entry_date=local_date(company),
        lines=lines,
        memo=label + (f" · {note}" if note else ""),
        source_type="store_credit",
        user=user,
    )


# --------------------------------------------------------------------------- #
# Expenses
# --------------------------------------------------------------------------- #
def post_expense(company, user, expense: Expense) -> JournalEntry | None:
    amount = int(expense.amount_cents or 0)
    if amount <= 0:
        raise bad_request("Enter an expense amount greater than zero.", {"amount": "Amount is required."})
    tax = max(0, min(int(expense.tax_cents or 0), amount))
    net = amount - tax
    lines = [{"account_id": expense.account_id, "debit_cents": net, "memo": expense.note or "Expense"}]
    if tax:
        lines.append({"system_key": "tax_input", "debit_cents": tax, "memo": "Input tax"})
    if expense.paid:
        lines.append({"account_id": expense.payment_account_id, "credit_cents": amount, "memo": "Paid"})
    else:
        lines.append({"system_key": "accounts_payable", "credit_cents": amount,
                      "memo": f"Owed to {expense.supplier.name}" if expense.supplier else "Unpaid expense"})
    entry = post_entry(
        company,
        entry_date=expense.expense_date,
        lines=lines,
        memo=f"Expense {expense.number}" + (f" · {expense.note}" if expense.note else ""),
        source_type="expense",
        source_id=expense.id,
        reference=expense.number,
        user=user,
    )
    expense.journal_entry_id = entry.id if entry else None
    return entry


def void_expense(company, user, expense: Expense) -> JournalEntry | None:
    if expense.status != "posted":
        raise bad_request("That expense is already void.")
    entry = db.session.get(JournalEntry, expense.journal_entry_id) if expense.journal_entry_id else None
    reversal = reverse_entry(
        company, entry,
        day=local_date(company), source_type="expense_void", source_id=expense.id,
        memo=f"Void expense {expense.number}", reference=expense.number, user=user,
    )
    expense.status = "void"
    return reversal


# --------------------------------------------------------------------------- #
# Document status helpers (bills & invoices)
# --------------------------------------------------------------------------- #
def _settlement_status(doc) -> str:
    if doc.status == "void":
        return "void"
    paid = int(doc.paid_cents or 0)
    if paid <= 0:
        return "open"
    if paid >= int(doc.total_cents or 0):
        return "paid"
    return "partial"


# --------------------------------------------------------------------------- #
# Supplier bills & payments (AP)
# --------------------------------------------------------------------------- #
def post_supplier_bill(company, user, bill: SupplierBill) -> JournalEntry | None:
    total = int(bill.total_cents or 0)
    if total <= 0:
        raise bad_request("A bill needs a value greater than zero.", {"lines": "Add at least one line."})
    ensure_chart(company)
    lines = [
        {"account_id": line.account_id, "debit_cents": int(line.amount_cents or 0), "memo": line.description or "Supplier bill"}
        for line in bill.lines if int(line.amount_cents or 0) > 0
    ]
    if bill.tax_cents:
        lines.append({"system_key": "tax_input", "debit_cents": int(bill.tax_cents or 0), "memo": "Input tax"})
    lines.append({
        "system_key": "accounts_payable",
        "credit_cents": total,
        "memo": f"Owed to {bill.supplier.name}" if bill.supplier else "Supplier bill",
    })
    entry = post_entry(
        company,
        entry_date=bill.bill_date,
        lines=lines,
        memo=f"Supplier bill {bill.number}" + (f" · {bill.bill_number}" if bill.bill_number else ""),
        source_type="supplier_bill",
        source_id=bill.id,
        reference=bill.number,
        user=user,
    )
    bill.journal_entry_id = entry.id if entry else None
    return entry


def void_supplier_bill(company, user, bill: SupplierBill) -> JournalEntry | None:
    if bill.status == "void":
        raise bad_request("That bill is already void.")
    if int(bill.paid_cents or 0) > 0:
        raise bad_request("Void the payments on this bill before voiding the bill itself.")
    entry = db.session.get(JournalEntry, bill.journal_entry_id) if bill.journal_entry_id else None
    reversal = reverse_entry(
        company, entry,
        day=local_date(company), source_type="supplier_bill_void", source_id=bill.id,
        memo=f"Void supplier bill {bill.number}", reference=bill.number, user=user,
    )
    bill.status = "void"
    return reversal


def post_supplier_payment(company, user, payment: SupplierPayment) -> JournalEntry | None:
    amount = int(payment.amount_cents or 0)
    if amount <= 0:
        raise bad_request("Enter a payment amount greater than zero.", {"amount": "Amount is required."})
    lines = [
        {"system_key": "accounts_payable", "debit_cents": amount,
         "memo": f"Paid {payment.supplier.name}" if payment.supplier else "Supplier payment"},
        {"account_id": payment.account_id, "credit_cents": amount, "memo": "Paid out"},
    ]
    entry = post_entry(
        company,
        entry_date=payment.payment_date,
        lines=lines,
        memo=f"Supplier payment {payment.reference or payment.supplier.name if payment.supplier else ''}".strip(),
        source_type="supplier_payment",
        source_id=payment.id,
        reference=payment.reference or "",
        user=user,
    )
    payment.journal_entry_id = entry.id if entry else None
    if payment.bill is not None:
        payment.bill.paid_cents = int(payment.bill.paid_cents or 0) + amount
        payment.bill.status = _settlement_status(payment.bill)
    return entry


def void_supplier_payment(company, user, payment: SupplierPayment) -> JournalEntry | None:
    if payment.status == "void":
        raise bad_request("That payment is already void.")
    entry = db.session.get(JournalEntry, payment.journal_entry_id) if payment.journal_entry_id else None
    reversal = reverse_entry(
        company, entry,
        day=local_date(company), source_type="supplier_payment_void", source_id=payment.id,
        memo=f"Void supplier payment {payment.reference or ''}".strip(), user=user,
    )
    payment.status = "void"
    if payment.bill is not None:
        payment.bill.paid_cents = max(0, int(payment.bill.paid_cents or 0) - int(payment.amount_cents or 0))
        payment.bill.status = _settlement_status(payment.bill)
    return reversal


# --------------------------------------------------------------------------- #
# Customer invoices & receipts (AR)
# --------------------------------------------------------------------------- #
def post_customer_invoice(company, user, invoice: CustomerInvoice) -> JournalEntry | None:
    total = int(invoice.total_cents or 0)
    if total <= 0:
        raise bad_request("An invoice needs a value greater than zero.", {"lines": "Add at least one line."})
    ensure_chart(company)
    lines = [
        {"account_id": line.account_id, "credit_cents": int(line.amount_cents or 0), "memo": line.description or "Customer invoice"}
        for line in invoice.lines if int(line.amount_cents or 0) > 0
    ]
    if invoice.tax_cents:
        lines.append({"system_key": "tax_output", "credit_cents": int(invoice.tax_cents or 0), "memo": "Tax on sales"})
    lines.append({
        "system_key": "accounts_receivable",
        "debit_cents": total,
        "memo": f"Invoice to {invoice.customer.name}" if invoice.customer else "Customer invoice",
    })
    entry = post_entry(
        company,
        entry_date=invoice.invoice_date,
        lines=lines,
        memo=f"Customer invoice {invoice.number}",
        source_type="customer_invoice",
        source_id=invoice.id,
        reference=invoice.number,
        user=user,
    )
    invoice.journal_entry_id = entry.id if entry else None
    return entry


def void_customer_invoice(company, user, invoice: CustomerInvoice) -> JournalEntry | None:
    if invoice.status == "void":
        raise bad_request("That invoice is already void.")
    if int(invoice.paid_cents or 0) > 0:
        raise bad_request("Void the payments on this invoice before voiding the invoice itself.")
    entry = db.session.get(JournalEntry, invoice.journal_entry_id) if invoice.journal_entry_id else None
    reversal = reverse_entry(
        company, entry,
        day=local_date(company), source_type="customer_invoice_void", source_id=invoice.id,
        memo=f"Void customer invoice {invoice.number}", reference=invoice.number, user=user,
    )
    invoice.status = "void"
    return reversal


def post_customer_payment(company, user, payment: CustomerPayment) -> JournalEntry | None:
    amount = int(payment.amount_cents or 0)
    if amount <= 0:
        raise bad_request("Enter a payment amount greater than zero.", {"amount": "Amount is required."})
    lines = [
        {"account_id": payment.account_id, "debit_cents": amount, "memo": "Payment received"},
        {"system_key": "accounts_receivable", "credit_cents": amount,
         "memo": f"Received from {payment.customer.name}" if payment.customer else "Customer payment"},
    ]
    entry = post_entry(
        company,
        entry_date=payment.payment_date,
        lines=lines,
        memo=f"Customer payment {payment.reference or (payment.customer.name if payment.customer else '')}".strip(),
        source_type="customer_payment",
        source_id=payment.id,
        reference=payment.reference or "",
        user=user,
    )
    payment.journal_entry_id = entry.id if entry else None
    if payment.invoice is not None:
        payment.invoice.paid_cents = int(payment.invoice.paid_cents or 0) + amount
        payment.invoice.status = _settlement_status(payment.invoice)
    return entry


def void_customer_payment(company, user, payment: CustomerPayment) -> JournalEntry | None:
    if payment.status == "void":
        raise bad_request("That payment is already void.")
    entry = db.session.get(JournalEntry, payment.journal_entry_id) if payment.journal_entry_id else None
    reversal = reverse_entry(
        company, entry,
        day=local_date(company), source_type="customer_payment_void", source_id=payment.id,
        memo=f"Void customer payment {payment.reference or ''}".strip(), user=user,
    )
    payment.status = "void"
    if payment.invoice is not None:
        payment.invoice.paid_cents = max(0, int(payment.invoice.paid_cents or 0) - int(payment.amount_cents or 0))
        payment.invoice.status = _settlement_status(payment.invoice)
    return reversal


# --------------------------------------------------------------------------- #
# Banking
# --------------------------------------------------------------------------- #
def post_transfer(company, user, *, from_account: Account, to_account: Account, amount_cents: int,
                  day: date, reference: str = "", note: str = "") -> JournalEntry | None:
    amount = int(amount_cents or 0)
    if amount <= 0:
        raise bad_request("Enter an amount greater than zero.", {"amount": "Amount is required."})
    if from_account.id == to_account.id:
        raise bad_request("Choose two different accounts for a transfer.", {"to_account_id": "Same account."})
    lines = [
        {"account_id": to_account.id, "debit_cents": amount, "memo": note or "Transfer in"},
        {"account_id": from_account.id, "credit_cents": amount, "memo": note or "Transfer out"},
    ]
    return post_entry(
        company,
        entry_date=day,
        lines=lines,
        memo=f"Transfer: {from_account.name} → {to_account.name}" + (f" · {note}" if note else ""),
        source_type="transfer",
        reference=reference,
        user=user,
    )


def reconcile_account(company, user, *, account: Account, statement_date: date, statement_balance_cents: int,
                      cleared_line_ids: list[int], reconciliation_id: int | None = None,
                      note: str = "") -> BankReconciliation:
    """Save a bank reconciliation; completes itself when cleared == statement."""
    if not account.is_cash:
        raise bad_request("Only cash and bank accounts can be reconciled.", {"account_id": "Not a cash or bank account."})
    recon = None
    if reconciliation_id:
        recon = BankReconciliation.query.filter_by(id=reconciliation_id, company_id=company.id).first()
        if recon is None:
            raise bad_request("That reconciliation no longer exists.")
    if recon is None:
        recon = BankReconciliation(company_id=company.id, account_id=account.id)
        db.session.add(recon)
    recon.account_id = account.id
    recon.statement_date = statement_date
    recon.statement_balance_cents = int(statement_balance_cents or 0)
    recon.note = (note or "")[:240]
    recon.created_by_id = user.id if user is not None and getattr(user, "id", None) else recon.created_by_id
    db.session.flush()

    eligible = (
        JournalLine.query.join(JournalEntry, JournalEntry.id == JournalLine.entry_id)
        .filter(
            JournalLine.company_id == company.id,
            JournalLine.account_id == account.id,
            JournalEntry.status == "posted",
            JournalEntry.entry_date <= statement_date,
        )
        .order_by(JournalEntry.entry_date.asc(), JournalLine.id.asc())
        .all()
    )
    wanted = {int(value) for value in cleared_line_ids or []}
    for line in eligible:
        if line.reconciliation_id == recon.id:
            if line.id not in wanted:
                line.reconciliation_id = None
        elif line.reconciliation_id is None and line.id in wanted:
            line.reconciliation_id = recon.id

    cleared_balance = sum(
        (line.debit_cents or 0) - (line.credit_cents or 0)
        for line in eligible
        if line.reconciliation_id is not None
    )
    if cleared_balance == int(recon.statement_balance_cents or 0):
        recon.status = "completed"
        recon.completed_at = recon.completed_at or utcnow()
    else:
        recon.status = "in_progress"
        recon.completed_at = None
    db.session.flush()
    return recon


# --------------------------------------------------------------------------- #
# Opening balances
# --------------------------------------------------------------------------- #
def post_opening_balances(company, user, *, day: date, lines: list[dict], memo: str = "") -> JournalEntry | None:
    """Post starting balances; the difference plugs into Opening balance equity."""
    clean = [dict(line) for line in lines if int(line.get("debit_cents") or 0) or int(line.get("credit_cents") or 0)]
    debits = sum(int(line.get("debit_cents") or 0) for line in clean)
    credits = sum(int(line.get("credit_cents") or 0) for line in clean)
    if not clean:
        raise bad_request("Enter at least one opening balance.", {"lines": "Nothing to post."})
    difference = debits - credits
    if difference > 0:
        clean.append({"system_key": "opening_balance_equity", "credit_cents": difference, "memo": "Opening balance offset"})
    elif difference < 0:
        clean.append({"system_key": "opening_balance_equity", "debit_cents": -difference, "memo": "Opening balance offset"})
    return post_entry(
        company,
        entry_date=day,
        lines=clean,
        memo=memo or "Opening balances",
        source_type="opening",
        user=user,
    )


# --------------------------------------------------------------------------- #
# Fixed assets
# --------------------------------------------------------------------------- #
def post_fixed_asset_purchase(company, user, asset: FixedAsset) -> JournalEntry | None:
    cost = int(asset.cost_cents or 0)
    if cost <= 0:
        return None
    ensure_chart(company)
    credit_line = (
        {"account_id": asset.payment_account_id, "credit_cents": cost, "memo": "Paid for asset"}
        if asset.payment_account_id else
        {"system_key": "accounts_payable", "credit_cents": cost, "memo": "Asset bought on credit"}
    )
    entry = post_entry(
        company,
        entry_date=asset.purchase_date,
        lines=[
            {"account_id": asset.asset_account_id, "debit_cents": cost, "memo": f"Purchased {asset.name}"},
            credit_line,
        ],
        memo=f"Fixed asset: {asset.name}",
        source_type="asset_purchase",
        source_id=asset.id,
        reference=asset.name,
        user=user,
    )
    asset.journal_entry_id = entry.id if entry else None
    return entry


def depreciate_asset(company, user, asset: FixedAsset, through: date) -> list[JournalEntry]:
    """Post straight-line depreciation up to ``through`` as monthly entries."""
    if asset.status != "active":
        raise bad_request("Only active assets can be depreciated.")
    purchase = asset.purchase_date
    if through is None or through < purchase:
        raise bad_request("Choose a depreciation date on or after the purchase date.", {"through": "Too early."})
    life = max(1, int(asset.useful_life_months or 1))
    depreciable = max(0, int(asset.cost_cents or 0) - int(asset.salvage_cents or 0))
    done = min(life, _months_elapsed(purchase, asset.last_depreciated_on)) if asset.last_depreciated_on else 0
    target_total = min(life, _months_elapsed(purchase, through))
    entries: list[JournalEntry] = []
    accumulated = int(asset.accumulated_cents or 0)
    for month in range(done + 1, target_total + 1):
        target = int(round(depreciable * month / life))
        charge = max(0, target - accumulated)
        if charge <= 0:
            continue
        charge_day = min(through, _add_months(purchase, month) - timedelta(days=1))
        entry = post_entry(
            company,
            entry_date=charge_day,
            lines=[
                {"account_id": asset.expense_account_id, "debit_cents": charge, "memo": f"Depreciation: {asset.name}"},
                {"account_id": asset.accumulated_account_id, "credit_cents": charge, "memo": f"Depreciation: {asset.name}"},
            ],
            memo=f"Depreciation {month}/{life}: {asset.name}",
            source_type="depreciation",
            reference=asset.name,
            user=user,
        )
        if entry is not None:
            entries.append(entry)
        accumulated += charge
    asset.accumulated_cents = min(accumulated, depreciable)
    asset.last_depreciated_on = through
    db.session.flush()
    return entries


def dispose_asset(company, user, asset: FixedAsset, *, disposed_on: date, proceeds_cents: int,
                  deposit_account_id: int | None = None) -> JournalEntry | None:
    if asset.status != "active":
        raise bad_request("That asset has already been disposed of.")
    if disposed_on < asset.purchase_date:
        raise bad_request("The disposal date cannot be before the purchase date.", {"disposed_on": "Too early."})
    ensure_chart(company)
    cost = int(asset.cost_cents or 0)
    accumulated = int(asset.accumulated_cents or 0)
    book_value = max(0, cost - accumulated)
    proceeds = max(0, int(proceeds_cents or 0))
    lines = [{"account_id": asset.accumulated_account_id, "debit_cents": accumulated, "memo": "Accumulated depreciation cleared"}]
    if proceeds:
        if deposit_account_id:
            lines.append({"account_id": deposit_account_id, "debit_cents": proceeds, "memo": "Disposal proceeds"})
        else:
            lines.append({"system_key": "cash", "debit_cents": proceeds, "memo": "Disposal proceeds"})
    if cost > 0:
        lines.append({"account_id": asset.asset_account_id, "credit_cents": cost, "memo": f"Disposed {asset.name}"})
    if proceeds < book_value:
        lines.append({"system_key": "asset_disposal_loss", "debit_cents": book_value - proceeds, "memo": "Loss on disposal"})
    elif proceeds > book_value:
        lines.append({"system_key": "other_income", "credit_cents": proceeds - book_value, "memo": "Gain on disposal"})
    entry = post_entry(
        company,
        entry_date=disposed_on,
        lines=lines,
        memo=f"Disposed fixed asset: {asset.name}",
        source_type="asset_disposal",
        source_id=asset.id,
        reference=asset.name,
        user=user,
    )
    asset.status = "disposed"
    asset.disposed_on = disposed_on
    asset.disposal_proceeds_cents = proceeds
    return entry


# --------------------------------------------------------------------------- #
# Company setup / bootstrap
# --------------------------------------------------------------------------- #
def sync_company_books(company) -> dict:
    """Give a company its chart of accounts and grant admins new permissions."""
    from app.defaults import PERMISSION_KEYS
    from app.models import Role

    chart = ensure_chart(company)
    updated_roles = 0
    for role in Role.query.filter_by(company_id=company.id).all():
        perms = set(role.permissions or [])
        if role.name in {"Administrator", "Owner"}:
            wanted = PERMISSION_KEYS
        elif role.name == "Manager":
            wanted = {"accounting.view", "accounting.manage"}
        elif role.name == "Accountant":
            wanted = {"accounting.view"}
        else:
            continue
        if wanted - perms:
            role.permissions = sorted(perms | wanted)
            updated_roles += 1
    db.session.flush()
    return {"accounts": len(chart), "roles": updated_roles}


def backfill_history(company, user=None) -> dict:
    """Post journal entries for POS sales/refunds that pre-date accounting."""
    posted_sales = 0
    posted_refunds = 0
    sales = (
        Sale.query.filter(
            Sale.company_id == company.id,
            Sale.status.in_(["completed", "partially_refunded", "refunded"]),
            ~Sale.id.in_(select(JournalEntry.source_id).where(
                JournalEntry.company_id == company.id, JournalEntry.source_type == "sale",
                JournalEntry.source_id.is_not(None),
            )),
        )
        .order_by(Sale.created_at.asc())
        .all()
    )
    for sale in sales:
        if post_sale(company, user, sale) is not None:
            posted_sales += 1
    refunds = (
        Refund.query.filter(
            Refund.company_id == company.id,
            ~Refund.id.in_(select(JournalEntry.source_id).where(
                JournalEntry.company_id == company.id, JournalEntry.source_type == "refund",
                JournalEntry.source_id.is_not(None),
            )),
        )
        .order_by(Refund.created_at.asc())
        .all()
    )
    for refund in refunds:
        if post_refund(company, user, refund) is not None:
            posted_refunds += 1
    db.session.flush()
    return {"sales": posted_sales, "refunds": posted_refunds}
