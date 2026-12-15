"""Accounting endpoints: chart of accounts, journals, expenses, bills, invoices,
banking, fixed assets and financial statements."""

from __future__ import annotations

from datetime import date, datetime

from flask import Blueprint, jsonify, request
from sqlalchemy import or_

from app.extensions import db
from app.models import (
    Account,
    BankReconciliation,
    Customer,
    CustomerInvoice,
    CustomerInvoiceLine,
    CustomerPayment,
    Expense,
    FixedAsset,
    JournalEntry,
    JournalLine,
    Supplier,
    SupplierBill,
    SupplierBillLine,
    SupplierPayment,
)
from app.blueprints.helpers import get_scoped
from app.security import (
    audit,
    bad_request,
    company_required,
    current_company,
    current_user,
    login_required,
    module_required,
    permission_required,
)
from app.services import accounting, accounting_reports
from app.utils import paginate, search_arg, to_cents, utcnow

bp = Blueprint("accounting", __name__, url_prefix="/api/accounting")

VIEW = permission_required("accounting.view")
MANAGE = permission_required("accounting.manage")


def _day(value, field: str = "date", default: date | None = None) -> date:
    if value in (None, ""):
        return default or accounting.local_date(current_company())
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        raise bad_request("That date is not valid.", {field: "Use YYYY-MM-DD."})


def _range() -> tuple[date, date]:
    today = accounting.local_date(current_company())
    start = _day(request.args.get("from"), "from", default=today.replace(day=1))
    end = _day(request.args.get("to"), "to", default=today)
    if end < start:
        raise bad_request("The end date cannot be before the start date.", {"to": "Before the start date."})
    return start, end


def _money(raw) -> int:
    return max(0, int(to_cents(raw)))


def _money_field(payload: dict, key: str, default: int = 0) -> int:
    cents_key = f"{key}_cents"
    if payload.get(cents_key) not in (None, ""):
        try:
            return max(0, int(payload.get(cents_key) or 0))
        except (TypeError, ValueError):
            raise bad_request("That amount is not valid.", {key: "Invalid amount."})
    if payload.get(key) in (None, ""):
        return default
    try:
        return max(0, int(to_cents(payload.get(key))))
    except Exception:  # noqa: BLE001
        raise bad_request("That amount is not valid.", {key: "Invalid amount."})


def _text(payload: dict, key: str, limit: int = 200) -> str:
    return str(payload.get(key) or "").strip()[:limit]


def _account(company, account_id, field: str = "account_id") -> Account:
    if not account_id:
        raise bad_request("Choose an account.", {field: "Account is required."})
    account = Account.query.filter_by(id=int(account_id), company_id=company.id).first()
    if account is None:
        raise bad_request("That account no longer exists.", {field: "Unknown account."})
    return account


def _cash_account(company, account_id, field: str = "account_id") -> Account:
    account = _account(company, account_id, field)
    if not account.is_cash:
        raise bad_request("Choose a cash or bank account.", {field: "Must be a cash or bank account."})
    return account


def _safe_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------------------- #
# Accounts (chart of accounts)
# --------------------------------------------------------------------------- #
@bp.get("/accounts")
@login_required
@company_required
@module_required("accounting")
@VIEW
def list_accounts():
    company = current_company()
    accounting.ensure_chart(company)
    raw = accounting_reports.balances(company)
    accounts = Account.query.filter_by(company_id=company.id).order_by(Account.code.asc()).all()
    rows = []
    for account in accounts:
        data = account.to_dict()
        debit, credit = raw.get(account.id, (0, 0))
        data["balance_cents"] = (debit - credit) if account.normal_side == "debit" else (credit - debit)
        rows.append(data)
    return jsonify({"items": rows})


@bp.post("/accounts")
@login_required
@company_required
@module_required("accounting")
@MANAGE
def create_account():
    company = current_company()
    accounting.ensure_chart(company)
    payload = request.get_json(silent=True) or {}
    code = _text(payload, "code", 20)
    name = _text(payload, "name", 120)
    type_ = _text(payload, "type", 20).lower()
    errors = {}
    if not code:
        errors["code"] = "Code is required."
    if not name:
        errors["name"] = "Name is required."
    if type_ not in ("asset", "liability", "equity", "income", "expense"):
        errors["type"] = "Choose a valid account type."
    if code and Account.query.filter_by(company_id=company.id, code=code).first() is not None:
        errors["code"] = "That code is already used."
    if errors:
        raise bad_request("Please review the highlighted fields.", errors)
    account = Account(
        company_id=company.id,
        code=code,
        name=name,
        type=type_,
        description=_text(payload, "description", 240),
        is_cash=bool(payload.get("is_cash")) and type_ == "asset",
    )
    db.session.add(account)
    db.session.commit()
    audit("account.created", entity="account", entity_id=account.id,
          summary=f"Added account {account.code} {account.name}", commit=True)
    return jsonify({"item": account.to_dict()}), 201


@bp.patch("/accounts/<int:account_id>")
@login_required
@company_required
@module_required("accounting")
@MANAGE
def update_account(account_id: int):
    company = current_company()
    account = get_scoped(Account, account_id, company.id)
    payload = request.get_json(silent=True) or {}
    if "name" in payload:
        name = _text(payload, "name", 120)
        if not name:
            raise bad_request("Enter an account name.", {"name": "Name is required."})
        account.name = name
    if "description" in payload:
        account.description = _text(payload, "description", 240)
    if "is_active" in payload:
        active = bool(payload.get("is_active"))
        if not active and account.system_key:
            raise bad_request("System accounts cannot be deactivated.", {"is_active": "System account."})
        account.is_active = active
    if "is_cash" in payload and not account.system_key:
        account.is_cash = bool(payload.get("is_cash")) and account.type == "asset"
    db.session.commit()
    audit("account.updated", entity="account", entity_id=account.id,
          summary=f"Updated account {account.code} {account.name}", commit=True)
    return jsonify({"item": account.to_dict()})


# --------------------------------------------------------------------------- #
# Overview & journal
# --------------------------------------------------------------------------- #
@bp.get("/overview")
@login_required
@company_required
@module_required("accounting")
@VIEW
def overview():
    company = current_company()
    start, end = _range()
    return jsonify(accounting_reports.overview(company, start, end))


@bp.get("/journal")
@login_required
@company_required
@module_required("accounting")
@VIEW
def list_journal():
    company = current_company()
    query = JournalEntry.query.filter_by(company_id=company.id)
    start = request.args.get("from")
    end = request.args.get("to")
    if start:
        query = query.filter(JournalEntry.entry_date >= _day(start, "from"))
    if end:
        query = query.filter(JournalEntry.entry_date <= _day(end, "to"))
    account_id = _safe_int(request.args.get("account_id"))
    if account_id:
        query = query.filter(JournalEntry.id.in_(
            db.session.query(JournalLine.entry_id).filter(
                JournalLine.company_id == company.id, JournalLine.account_id == account_id
            )
        ))
    source_type = (request.args.get("source_type") or "").strip()
    if source_type:
        query = query.filter(JournalEntry.source_type == source_type)
    term = search_arg()
    if term:
        like = f"%{term}%"
        query = query.filter(or_(
            JournalEntry.number.ilike(like),
            JournalEntry.memo.ilike(like),
            JournalEntry.reference.ilike(like),
        ))
    items, meta = paginate(query.order_by(JournalEntry.entry_date.desc(), JournalEntry.id.desc()), default_per_page=30)
    return jsonify({
        "items": [entry.to_dict() for entry in items],
        "meta": meta,
    })


@bp.get("/journal/<int:entry_id>")
@login_required
@company_required
@module_required("accounting")
@VIEW
def get_journal_entry(entry_id: int):
    company = current_company()
    entry = get_scoped(JournalEntry, entry_id, company.id)
    return jsonify({"item": entry.to_dict(detail=True)})


def _parse_journal_lines(company, raw_lines) -> list[dict]:
    if not isinstance(raw_lines, list):
        raise bad_request("Send the journal lines as a list.", {"lines": "Invalid lines."})
    lines = []
    for raw in raw_lines[:200]:
        if not isinstance(raw, dict):
            continue
        account = _account(company, raw.get("account_id"))
        debit = _money_field(raw, "debit")
        credit = _money_field(raw, "credit")
        if debit and credit:
            raise bad_request("A line is either a debit or a credit, not both.", {"lines": "Debit and credit on one line."})
        if not debit and not credit:
            continue
        lines.append({
            "account_id": account.id,
            "debit_cents": debit,
            "credit_cents": credit,
            "memo": _text(raw, "memo", 200),
        })
    if not lines:
        raise bad_request("Add at least one debit and one credit line.", {"lines": "No lines."})
    return lines


@bp.post("/journal")
@login_required
@company_required
@module_required("accounting")
@MANAGE
def create_journal():
    company = current_company()
    payload = request.get_json(silent=True) or {}
    day = _day(payload.get("date"), "date")
    lines = _parse_journal_lines(company, payload.get("lines"))
    entry = accounting.post_entry(
        company,
        entry_date=day,
        lines=lines,
        memo=_text(payload, "memo", 240) or "Manual journal",
        source_type="manual",
        reference=_text(payload, "reference", 80),
        user=current_user(),
    )
    if entry is None:
        raise bad_request("Add at least one debit and one credit line.", {"lines": "No lines."})
    db.session.commit()
    audit("journal.posted", entity="journal", entity_id=entry.id,
          summary=f"Posted journal {entry.number}", commit=True)
    return jsonify({"item": entry.to_dict(detail=True)}), 201


@bp.post("/journal/<int:entry_id>/reverse")
@login_required
@company_required
@module_required("accounting")
@MANAGE
def reverse_journal(entry_id: int):
    company = current_company()
    entry = get_scoped(JournalEntry, entry_id, company.id)
    if entry.reversal_of_id:
        raise bad_request("A reversal entry cannot be reversed.")
    if entry.reversed:
        raise bad_request("That entry has already been reversed.")
    payload = request.get_json(silent=True) or {}
    reversal = accounting.reverse_entry(
        company,
        entry,
        day=_day(payload.get("date"), "date"),
        source_type="reversal",
        source_id=entry.id,
        memo=f"Reversal of {entry.number}",
        user=current_user(),
    )
    db.session.commit()
    audit("journal.reversed", entity="journal", entity_id=entry.id,
          summary=f"Reversed journal {entry.number}", commit=True)
    return jsonify({"item": entry.to_dict(detail=True), "reversal": reversal.to_dict(detail=True) if reversal else None})


@bp.post("/opening-balances")
@login_required
@company_required
@module_required("accounting")
@MANAGE
def opening_balances():
    company = current_company()
    payload = request.get_json(silent=True) or {}
    lines = _parse_journal_lines(company, payload.get("lines"))
    entry = accounting.post_opening_balances(
        company,
        current_user(),
        day=_day(payload.get("date"), "date"),
        lines=lines,
        memo=_text(payload, "memo", 240) or "Opening balances",
    )
    db.session.commit()
    audit("opening_balances.posted", entity="journal", entity_id=entry.id if entry else "",
          summary="Posted opening balances", commit=True)
    return jsonify({"item": entry.to_dict(detail=True) if entry else None}), 201


@bp.post("/sync-history")
@login_required
@company_required
@module_required("accounting")
@MANAGE
def sync_history():
    company = current_company()
    result = accounting.backfill_history(company, current_user())
    db.session.commit()
    audit("accounting.synced", entity="accounting", summary="Synced past sales into the ledger", commit=True)
    return jsonify(result)


# --------------------------------------------------------------------------- #
# Expenses
# --------------------------------------------------------------------------- #
@bp.get("/expenses")
@login_required
@company_required
@module_required("accounting")
@VIEW
def list_expenses():
    company = current_company()
    query = Expense.query.filter_by(company_id=company.id)
    start = request.args.get("from")
    end = request.args.get("to")
    if start:
        query = query.filter(Expense.expense_date >= _day(start, "from"))
    if end:
        query = query.filter(Expense.expense_date <= _day(end, "to"))
    account_id = _safe_int(request.args.get("account_id"))
    if account_id:
        query = query.filter(Expense.account_id == account_id)
    term = search_arg()
    if term:
        like = f"%{term}%"
        query = query.filter(or_(
            Expense.number.ilike(like), Expense.note.ilike(like), Expense.reference.ilike(like)
        ))
    items, meta = paginate(query.order_by(Expense.expense_date.desc(), Expense.id.desc()), default_per_page=30)
    return jsonify({"items": [row.to_dict() for row in items], "meta": meta})


@bp.post("/expenses")
@login_required
@company_required
@module_required("accounting")
@MANAGE
def create_expense():
    company = current_company()
    payload = request.get_json(silent=True) or {}
    account = _account(company, payload.get("account_id"))
    if account.type != "expense":
        raise bad_request("Choose an expense account.", {"account_id": "Not an expense account."})
    amount = _money_field(payload, "amount")
    if amount <= 0:
        raise bad_request("Enter an expense amount greater than zero.", {"amount": "Amount is required."})
    tax = _money_field(payload, "tax")
    if tax > amount:
        raise bad_request("Tax cannot be more than the amount.", {"tax": "Too much tax."})
    paid = bool(payload.get("paid", True))
    payment_account = None
    if paid:
        payment_account = _cash_account(company, payload.get("payment_account_id"), "payment_account_id")
    supplier = None
    if payload.get("supplier_id"):
        supplier = Supplier.query.filter_by(id=int(payload["supplier_id"]), company_id=company.id).first()
        if supplier is None:
            raise bad_request("That supplier no longer exists.", {"supplier_id": "Unknown supplier."})
    expense = Expense(
        company_id=company.id,
        number=accounting.next_number(company, "expense", "EXP"),
        expense_date=_day(payload.get("date"), "date"),
        account_id=account.id,
        payment_account_id=payment_account.id if payment_account else None,
        supplier_id=supplier.id if supplier else None,
        amount_cents=amount,
        tax_cents=tax,
        paid=paid,
        reference=_text(payload, "reference", 80),
        note=_text(payload, "note", 240),
        status="posted",
        created_by_id=current_user().id,
    )
    db.session.add(expense)
    db.session.flush()
    accounting.post_expense(company, current_user(), expense)
    db.session.commit()
    audit("expense.recorded", entity="expense", entity_id=expense.id,
          summary=f"Expense {expense.number} {expense.account.name} {amount / 100:,.2f}", commit=True)
    return jsonify({"item": expense.to_dict()}), 201


@bp.post("/expenses/<int:expense_id>/void")
@login_required
@company_required
@module_required("accounting")
@MANAGE
def void_expense(expense_id: int):
    company = current_company()
    expense = get_scoped(Expense, expense_id, company.id)
    accounting.void_expense(company, current_user(), expense)
    db.session.commit()
    audit("expense.voided", entity="expense", entity_id=expense.id,
          summary=f"Voided expense {expense.number}", commit=True)
    return jsonify({"item": expense.to_dict()})


# --------------------------------------------------------------------------- #
# Supplier bills & payments (AP)
# --------------------------------------------------------------------------- #
@bp.get("/bills")
@login_required
@company_required
@module_required("accounting")
@VIEW
def list_bills():
    company = current_company()
    query = SupplierBill.query.filter_by(company_id=company.id)
    supplier_id = _safe_int(request.args.get("supplier_id"))
    if supplier_id:
        query = query.filter(SupplierBill.supplier_id == supplier_id)
    status = (request.args.get("status") or "").strip()
    if status:
        query = query.filter(SupplierBill.status == status)
    term = search_arg()
    if term:
        like = f"%{term}%"
        query = query.filter(or_(
            SupplierBill.number.ilike(like), SupplierBill.bill_number.ilike(like), SupplierBill.note.ilike(like)
        ))
    items, meta = paginate(query.order_by(SupplierBill.bill_date.desc(), SupplierBill.id.desc()), default_per_page=30)
    return jsonify({"items": [row.to_dict() for row in items], "meta": meta})


def _parse_document_lines(company, raw_lines, *, allowed_types: tuple[str, ...]) -> list[dict]:
    if not isinstance(raw_lines, list):
        raise bad_request("Add at least one line.", {"lines": "Invalid lines."})
    lines = []
    for raw in raw_lines[:100]:
        if not isinstance(raw, dict):
            continue
        amount = _money_field(raw, "amount")
        if amount <= 0:
            continue
        account = _account(company, raw.get("account_id"))
        if account.type not in allowed_types:
            raise bad_request("Choose the right kind of account for this line.", {"lines": f"{account.name} cannot be used."})
        lines.append({
            "account_id": account.id,
            "description": _text(raw, "description", 160),
            "amount_cents": amount,
        })
    if not lines:
        raise bad_request("Add at least one line with an amount.", {"lines": "No lines."})
    return lines


@bp.post("/bills")
@login_required
@company_required
@module_required("accounting")
@MANAGE
def create_bill():
    company = current_company()
    payload = request.get_json(silent=True) or {}
    supplier = None
    if payload.get("supplier_id"):
        supplier = Supplier.query.filter_by(id=int(payload["supplier_id"]), company_id=company.id).first()
        if supplier is None:
            raise bad_request("That supplier no longer exists.", {"supplier_id": "Unknown supplier."})
    lines = _parse_document_lines(company, payload.get("lines"), allowed_types=("asset", "expense"))
    subtotal = sum(line["amount_cents"] for line in lines)
    tax = _money_field(payload, "tax")
    total = subtotal + tax
    bill = SupplierBill(
        company_id=company.id,
        supplier_id=supplier.id if supplier else None,
        number=accounting.next_number(company, "bill", "BILL"),
        bill_number=_text(payload, "bill_number", 80),
        bill_date=_day(payload.get("date"), "date"),
        due_date=_day(payload.get("due_date"), "due_date") if payload.get("due_date") else None,
        subtotal_cents=subtotal,
        tax_cents=tax,
        total_cents=total,
        paid_cents=0,
        status="open",
        note=_text(payload, "note", 240),
        created_by_id=current_user().id,
    )
    for line in lines:
        bill.lines.append(SupplierBillLine(**line))
    db.session.add(bill)
    db.session.flush()
    accounting.post_supplier_bill(company, current_user(), bill)
    db.session.commit()
    audit("supplier_bill.created", entity="supplier_bill", entity_id=bill.id,
          summary=f"Supplier bill {bill.number} {total / 100:,.2f}", commit=True)
    return jsonify({"item": bill.to_dict(detail=True)}), 201


@bp.get("/bills/<int:bill_id>")
@login_required
@company_required
@module_required("accounting")
@VIEW
def get_bill(bill_id: int):
    company = current_company()
    bill = get_scoped(SupplierBill, bill_id, company.id)
    return jsonify({"item": bill.to_dict(detail=True)})


@bp.post("/bills/<int:bill_id>/void")
@login_required
@company_required
@module_required("accounting")
@MANAGE
def void_bill(bill_id: int):
    company = current_company()
    bill = get_scoped(SupplierBill, bill_id, company.id)
    accounting.void_supplier_bill(company, current_user(), bill)
    db.session.commit()
    audit("supplier_bill.voided", entity="supplier_bill", entity_id=bill.id,
          summary=f"Voided supplier bill {bill.number}", commit=True)
    return jsonify({"item": bill.to_dict(detail=True)})


@bp.get("/supplier-payments")
@login_required
@company_required
@module_required("accounting")
@VIEW
def list_supplier_payments():
    company = current_company()
    query = SupplierPayment.query.filter_by(company_id=company.id)
    supplier_id = _safe_int(request.args.get("supplier_id"))
    if supplier_id:
        query = query.filter(SupplierPayment.supplier_id == supplier_id)
    items, meta = paginate(query.order_by(SupplierPayment.payment_date.desc(), SupplierPayment.id.desc()), default_per_page=30)
    return jsonify({"items": [row.to_dict() for row in items], "meta": meta})


@bp.post("/bills/<int:bill_id>/payments")
@login_required
@company_required
@module_required("accounting")
@MANAGE
def pay_bill(bill_id: int):
    company = current_company()
    bill = get_scoped(SupplierBill, bill_id, company.id)
    if bill.status == "void":
        raise bad_request("Voided bills cannot be paid.")
    payload = request.get_json(silent=True) or {}
    amount = _money_field(payload, "amount")
    if amount <= 0:
        raise bad_request("Enter a payment amount greater than zero.", {"amount": "Amount is required."})
    if amount > bill.balance_cents:
        raise bad_request(
            f"Only {bill.balance_cents / 100:,.2f} is still owed on this bill.",
            {"amount": "More than the outstanding balance."},
        )
    account = _cash_account(company, payload.get("account_id"))
    payment = SupplierPayment(
        company_id=company.id,
        supplier_id=bill.supplier_id,
        bill_id=bill.id,
        payment_date=_day(payload.get("date"), "date"),
        amount_cents=amount,
        account_id=account.id,
        reference=_text(payload, "reference", 80),
        note=_text(payload, "note", 240),
        status="posted",
        created_by_id=current_user().id,
    )
    payment.bill = bill
    db.session.add(payment)
    db.session.flush()
    accounting.post_supplier_payment(company, current_user(), payment)
    db.session.commit()
    audit("supplier_payment.recorded", entity="supplier_payment", entity_id=payment.id,
          summary=f"Paid {amount / 100:,.2f} on bill {bill.number}", commit=True)
    return jsonify({"item": bill.to_dict(detail=True), "payment": payment.to_dict()}), 201


@bp.post("/supplier-payments/<int:payment_id>/void")
@login_required
@company_required
@module_required("accounting")
@MANAGE
def void_supplier_payment(payment_id: int):
    company = current_company()
    payment = get_scoped(SupplierPayment, payment_id, company.id)
    accounting.void_supplier_payment(company, current_user(), payment)
    db.session.commit()
    audit("supplier_payment.voided", entity="supplier_payment", entity_id=payment.id,
          summary="Voided supplier payment", commit=True)
    return jsonify({"item": payment.to_dict()})


# --------------------------------------------------------------------------- #
# Customer invoices & receipts (AR)
# --------------------------------------------------------------------------- #
@bp.get("/invoices")
@login_required
@company_required
@module_required("accounting")
@VIEW
def list_invoices():
    company = current_company()
    query = CustomerInvoice.query.filter_by(company_id=company.id)
    customer_id = _safe_int(request.args.get("customer_id"))
    if customer_id:
        query = query.filter(CustomerInvoice.customer_id == customer_id)
    status = (request.args.get("status") or "").strip()
    if status:
        query = query.filter(CustomerInvoice.status == status)
    term = search_arg()
    if term:
        like = f"%{term}%"
        query = query.filter(or_(CustomerInvoice.number.ilike(like), CustomerInvoice.note.ilike(like)))
    items, meta = paginate(query.order_by(CustomerInvoice.invoice_date.desc(), CustomerInvoice.id.desc()), default_per_page=30)
    return jsonify({"items": [row.to_dict() for row in items], "meta": meta})


@bp.post("/invoices")
@login_required
@company_required
@module_required("accounting")
@MANAGE
def create_invoice():
    company = current_company()
    payload = request.get_json(silent=True) or {}
    if not payload.get("customer_id"):
        raise bad_request("Choose a customer.", {"customer_id": "Customer is required."})
    customer = Customer.query.filter_by(id=int(payload["customer_id"]), company_id=company.id).first()
    if customer is None:
        raise bad_request("That customer no longer exists.", {"customer_id": "Unknown customer."})
    lines = _parse_document_lines(company, payload.get("lines"), allowed_types=("income",))
    subtotal = sum(line["amount_cents"] for line in lines)
    tax = _money_field(payload, "tax")
    total = subtotal + tax
    invoice = CustomerInvoice(
        company_id=company.id,
        customer_id=customer.id,
        number=accounting.next_number(company, "invoice", "INV"),
        invoice_date=_day(payload.get("date"), "date"),
        due_date=_day(payload.get("due_date"), "due_date") if payload.get("due_date") else None,
        subtotal_cents=subtotal,
        tax_cents=tax,
        total_cents=total,
        paid_cents=0,
        status="open",
        note=_text(payload, "note", 240),
        created_by_id=current_user().id,
    )
    for line in lines:
        invoice.lines.append(CustomerInvoiceLine(**line))
    db.session.add(invoice)
    db.session.flush()
    accounting.post_customer_invoice(company, current_user(), invoice)
    db.session.commit()
    audit("customer_invoice.created", entity="customer_invoice", entity_id=invoice.id,
          summary=f"Customer invoice {invoice.number} {total / 100:,.2f}", commit=True)
    return jsonify({"item": invoice.to_dict(detail=True)}), 201


@bp.get("/invoices/<int:invoice_id>")
@login_required
@company_required
@module_required("accounting")
@VIEW
def get_invoice(invoice_id: int):
    company = current_company()
    invoice = get_scoped(CustomerInvoice, invoice_id, company.id)
    return jsonify({"item": invoice.to_dict(detail=True)})


@bp.post("/invoices/<int:invoice_id>/void")
@login_required
@company_required
@module_required("accounting")
@MANAGE
def void_invoice(invoice_id: int):
    company = current_company()
    invoice = get_scoped(CustomerInvoice, invoice_id, company.id)
    accounting.void_customer_invoice(company, current_user(), invoice)
    db.session.commit()
    audit("customer_invoice.voided", entity="customer_invoice", entity_id=invoice.id,
          summary=f"Voided customer invoice {invoice.number}", commit=True)
    return jsonify({"item": invoice.to_dict(detail=True)})


@bp.get("/customer-payments")
@login_required
@company_required
@module_required("accounting")
@VIEW
def list_customer_payments():
    company = current_company()
    query = CustomerPayment.query.filter_by(company_id=company.id)
    customer_id = _safe_int(request.args.get("customer_id"))
    if customer_id:
        query = query.filter(CustomerPayment.customer_id == customer_id)
    items, meta = paginate(query.order_by(CustomerPayment.payment_date.desc(), CustomerPayment.id.desc()), default_per_page=30)
    return jsonify({"items": [row.to_dict() for row in items], "meta": meta})


@bp.post("/invoices/<int:invoice_id>/payments")
@login_required
@company_required
@module_required("accounting")
@MANAGE
def receive_invoice_payment(invoice_id: int):
    company = current_company()
    invoice = get_scoped(CustomerInvoice, invoice_id, company.id)
    if invoice.status == "void":
        raise bad_request("Voided invoices cannot take payments.")
    payload = request.get_json(silent=True) or {}
    amount = _money_field(payload, "amount")
    if amount <= 0:
        raise bad_request("Enter a payment amount greater than zero.", {"amount": "Amount is required."})
    if amount > invoice.balance_cents:
        raise bad_request(
            f"Only {invoice.balance_cents / 100:,.2f} is still outstanding on this invoice.",
            {"amount": "More than the outstanding balance."},
        )
    account = _cash_account(company, payload.get("account_id"))
    payment = CustomerPayment(
        company_id=company.id,
        customer_id=invoice.customer_id,
        invoice_id=invoice.id,
        payment_date=_day(payload.get("date"), "date"),
        amount_cents=amount,
        account_id=account.id,
        reference=_text(payload, "reference", 80),
        note=_text(payload, "note", 240),
        status="posted",
        created_by_id=current_user().id,
    )
    payment.invoice = invoice
    db.session.add(payment)
    db.session.flush()
    accounting.post_customer_payment(company, current_user(), payment)
    db.session.commit()
    audit("customer_payment.recorded", entity="customer_payment", entity_id=payment.id,
          summary=f"Received {amount / 100:,.2f} on invoice {invoice.number}", commit=True)
    return jsonify({"item": invoice.to_dict(detail=True), "payment": payment.to_dict()}), 201


@bp.post("/customer-payments/<int:payment_id>/void")
@login_required
@company_required
@module_required("accounting")
@MANAGE
def void_customer_payment(payment_id: int):
    company = current_company()
    payment = get_scoped(CustomerPayment, payment_id, company.id)
    accounting.void_customer_payment(company, current_user(), payment)
    db.session.commit()
    audit("customer_payment.voided", entity="customer_payment", entity_id=payment.id,
          summary="Voided customer payment", commit=True)
    return jsonify({"item": payment.to_dict()})


# --------------------------------------------------------------------------- #
# Banking: cash/bank accounts, transfers, reconciliations
# --------------------------------------------------------------------------- #
@bp.get("/bank")
@login_required
@company_required
@module_required("accounting")
@VIEW
def bank_accounts():
    company = current_company()
    accounting.ensure_chart(company)
    raw = accounting_reports.balances(company)
    rows = []
    accounts = Account.query.filter_by(company_id=company.id).order_by(Account.code.asc()).all()
    for account in accounts:
        if not (account.is_cash or account.system_key in accounting.CASH_KEYS):
            continue
        debit, credit = raw.get(account.id, (0, 0))
        last = (
            BankReconciliation.query.filter_by(company_id=company.id, account_id=account.id)
            .order_by(BankReconciliation.statement_date.desc(), BankReconciliation.id.desc())
            .first()
        )
        data = account.to_dict()
        data["balance_cents"] = int(debit - credit)
        data["last_reconciliation"] = last.to_dict() if last else None
        rows.append(data)
    return jsonify({"items": rows})


@bp.get("/bank/<int:account_id>/statement")
@login_required
@company_required
@module_required("accounting")
@VIEW
def bank_statement(account_id: int):
    company = current_company()
    account = get_scoped(Account, account_id, company.id)
    if not (account.is_cash or account.system_key in accounting.CASH_KEYS):
        raise bad_request("Only cash and bank accounts have statements.", {"account_id": "Not a cash account."})
    as_of = _day(request.args.get("date"), "date", default=accounting.local_date(company))
    stmt = (
        db.session.query(JournalLine, JournalEntry)
        .join(JournalEntry, JournalEntry.id == JournalLine.entry_id)
        .filter(
            JournalLine.company_id == company.id,
            JournalLine.account_id == account.id,
            JournalEntry.status == "posted",
            JournalEntry.entry_date <= as_of,
        )
        .order_by(JournalEntry.entry_date.asc(), JournalEntry.id.asc(), JournalLine.id.asc())
    )
    running = 0
    book = 0
    cleared_balance = 0
    rows = []
    for line, entry in stmt.all():
        debit = int(line.debit_cents or 0)
        credit = int(line.credit_cents or 0)
        running += debit - credit
        book = running
        cleared = line.reconciliation_id is not None
        if cleared:
            cleared_balance += debit - credit
        rows.append({
            "id": line.id,
            "entry_id": entry.id,
            "date": entry.entry_date.isoformat() if entry.entry_date else None,
            "number": entry.number,
            "source_type": entry.source_type,
            "reference": entry.reference or "",
            "memo": line.memo or entry.memo or "",
            "debit_cents": debit,
            "credit_cents": credit,
            "balance_cents": running,
            "cleared": cleared,
            "reconciliation_id": line.reconciliation_id,
        })
    reconciliations = (
        BankReconciliation.query.filter_by(company_id=company.id, account_id=account.id)
        .order_by(BankReconciliation.statement_date.desc(), BankReconciliation.id.desc())
        .limit(8)
        .all()
    )
    return jsonify({
        "account": account.to_dict(),
        "as_of": as_of.isoformat(),
        "book_balance_cents": int(book),
        "cleared_balance_cents": int(cleared_balance),
        "rows": rows,
        "reconciliations": [row.to_dict() for row in reconciliations],
    })


@bp.get("/bank/reconciliations")
@login_required
@company_required
@module_required("accounting")
@VIEW
def list_reconciliations():
    company = current_company()
    query = BankReconciliation.query.filter_by(company_id=company.id)
    account_id = _safe_int(request.args.get("account_id"))
    if account_id:
        query = query.filter(BankReconciliation.account_id == account_id)
    items, meta = paginate(query.order_by(BankReconciliation.statement_date.desc(), BankReconciliation.id.desc()), default_per_page=20)
    return jsonify({"items": [row.to_dict() for row in items], "meta": meta})


@bp.post("/bank/reconciliations")
@login_required
@company_required
@module_required("accounting")
@MANAGE
def save_reconciliation():
    company = current_company()
    payload = request.get_json(silent=True) or {}
    account = _cash_account(company, payload.get("account_id"))
    statement_date = _day(payload.get("statement_date"), "statement_date")
    statement_balance = _money_field(payload, "statement_balance")
    cleared_ids = payload.get("cleared_line_ids") or []
    if not isinstance(cleared_ids, list):
        raise bad_request("Send the cleared line ids as a list.", {"cleared_line_ids": "Invalid list."})
    recon = accounting.reconcile_account(
        company,
        current_user(),
        account=account,
        statement_date=statement_date,
        statement_balance_cents=statement_balance,
        cleared_line_ids=[int(value) for value in cleared_ids if _safe_int(value) is not None],
        reconciliation_id=_safe_int(payload.get("reconciliation_id")),
        note=_text(payload, "note", 240),
    )
    db.session.commit()
    audit("bank.reconciled", entity="bank_reconciliation", entity_id=recon.id,
          summary=f"Reconciled {account.name} to {statement_balance / 100:,.2f} ({recon.status})", commit=True)
    return jsonify({"item": recon.to_dict()}), 201


@bp.post("/bank/transfers")
@login_required
@company_required
@module_required("accounting")
@MANAGE
def bank_transfer():
    company = current_company()
    payload = request.get_json(silent=True) or {}
    from_account = _cash_account(company, payload.get("from_account_id"), "from_account_id")
    to_account = _cash_account(company, payload.get("to_account_id"), "to_account_id")
    amount = _money_field(payload, "amount")
    entry = accounting.post_transfer(
        company,
        current_user(),
        from_account=from_account,
        to_account=to_account,
        amount_cents=amount,
        day=_day(payload.get("date"), "date"),
        reference=_text(payload, "reference", 80),
        note=_text(payload, "note", 240),
    )
    db.session.commit()
    audit("bank.transfer", entity="journal", entity_id=entry.id if entry else "",
          summary=f"Transferred {amount / 100:,.2f} from {from_account.name} to {to_account.name}", commit=True)
    return jsonify({"item": entry.to_dict(detail=True) if entry else None}), 201


# --------------------------------------------------------------------------- #
# Fixed assets
# --------------------------------------------------------------------------- #
@bp.get("/assets")
@login_required
@company_required
@module_required("accounting")
@VIEW
def list_assets():
    company = current_company()
    rows = FixedAsset.query.filter_by(company_id=company.id).order_by(
        FixedAsset.status.asc(), FixedAsset.purchase_date.desc(), FixedAsset.id.desc()
    ).all()
    return jsonify({"items": [row.to_dict() for row in rows]})


@bp.post("/assets")
@login_required
@company_required
@module_required("accounting")
@MANAGE
def create_asset():
    company = current_company()
    chart = accounting.ensure_chart(company)
    payload = request.get_json(silent=True) or {}
    name = _text(payload, "name", 120)
    if not name:
        raise bad_request("Enter an asset name.", {"name": "Name is required."})
    cost = _money_field(payload, "cost")
    if cost <= 0:
        raise bad_request("Enter what the asset cost.", {"cost": "Cost is required."})
    salvage = _money_field(payload, "salvage")
    if salvage > cost:
        raise bad_request("Salvage value cannot be more than the cost.", {"salvage": "Too high."})
    life = _safe_int(payload.get("useful_life_months")) or 60
    if life < 1 or life > 600:
        raise bad_request("Useful life must be between 1 and 600 months.", {"useful_life_months": "Out of range."})
    payment_account = None
    if payload.get("payment_account_id"):
        payment_account = _account(company, payload.get("payment_account_id"), "payment_account_id")
    elif not payload.get("on_credit"):
        payment_account = _cash_account(company, chart["cash"].id, "payment_account_id")
    asset = FixedAsset(
        company_id=company.id,
        name=name,
        category=_text(payload, "category", 60),
        purchase_date=_day(payload.get("purchase_date"), "purchase_date"),
        cost_cents=cost,
        salvage_cents=salvage,
        useful_life_months=life,
        asset_account_id=chart["fixed_assets"].id,
        accumulated_account_id=chart["accum_depreciation"].id,
        expense_account_id=chart["depreciation_expense"].id,
        payment_account_id=payment_account.id if payment_account else None,
        accumulated_cents=0,
        status="active",
        note=_text(payload, "note", 240),
        created_by_id=current_user().id,
    )
    db.session.add(asset)
    db.session.flush()
    accounting.post_fixed_asset_purchase(company, current_user(), asset)
    db.session.commit()
    audit("asset.created", entity="fixed_asset", entity_id=asset.id,
          summary=f"Added fixed asset {asset.name} {cost / 100:,.2f}", commit=True)
    return jsonify({"item": asset.to_dict()}), 201


@bp.post("/assets/<int:asset_id>/depreciate")
@login_required
@company_required
@module_required("accounting")
@MANAGE
def depreciate(asset_id: int):
    company = current_company()
    asset = get_scoped(FixedAsset, asset_id, company.id)
    payload = request.get_json(silent=True) or {}
    through = _day(payload.get("through"), "through", default=accounting.local_date(company))
    entries = accounting.depreciate_asset(company, current_user(), asset, through)
    db.session.commit()
    total = sum(entry.total_debit_cents for entry in entries)
    audit("asset.depreciated", entity="fixed_asset", entity_id=asset.id,
          summary=f"Depreciated {asset.name} by {total / 100:,.2f}", commit=True)
    return jsonify({"item": asset.to_dict(), "entries": [entry.to_dict() for entry in entries]})


@bp.post("/assets/<int:asset_id>/dispose")
@login_required
@company_required
@module_required("accounting")
@MANAGE
def dispose(asset_id: int):
    company = current_company()
    asset = get_scoped(FixedAsset, asset_id, company.id)
    payload = request.get_json(silent=True) or {}
    deposit_account = None
    if payload.get("account_id"):
        deposit_account = _cash_account(company, payload.get("account_id"))
    entry = accounting.dispose_asset(
        company,
        current_user(),
        asset,
        disposed_on=_day(payload.get("date"), "date"),
        proceeds_cents=_money_field(payload, "proceeds"),
        deposit_account_id=deposit_account.id if deposit_account else None,
    )
    db.session.commit()
    audit("asset.disposed", entity="fixed_asset", entity_id=asset.id,
          summary=f"Disposed fixed asset {asset.name}", commit=True)
    return jsonify({"item": asset.to_dict(), "entry": entry.to_dict(detail=True) if entry else None})


# --------------------------------------------------------------------------- #
# Financial statements
# --------------------------------------------------------------------------- #
@bp.get("/reports/profit-loss")
@login_required
@company_required
@module_required("accounting")
@VIEW
def report_profit_loss():
    company = current_company()
    start, end = _range()
    return jsonify(accounting_reports.profit_loss(company, start, end))


@bp.get("/reports/balance-sheet")
@login_required
@company_required
@module_required("accounting")
@VIEW
def report_balance_sheet():
    company = current_company()
    as_of = _day(request.args.get("as_of") or request.args.get("date"), "as_of", default=accounting.local_date(company))
    return jsonify(accounting_reports.balance_sheet(company, as_of))


@bp.get("/reports/trial-balance")
@login_required
@company_required
@module_required("accounting")
@VIEW
def report_trial_balance():
    company = current_company()
    as_of = _day(request.args.get("as_of") or request.args.get("date"), "as_of", default=accounting.local_date(company))
    return jsonify(accounting_reports.trial_balance(company, as_of))


@bp.get("/reports/general-ledger")
@login_required
@company_required
@module_required("accounting")
@VIEW
def report_general_ledger():
    company = current_company()
    account_id = _safe_int(request.args.get("account_id"))
    if not account_id:
        raise bad_request("Choose an account to view its ledger.", {"account_id": "Account is required."})
    account = get_scoped(Account, account_id, company.id)
    start, end = _range()
    return jsonify(accounting_reports.general_ledger(company, account, start, end))


@bp.get("/reports/cash-flow")
@login_required
@company_required
@module_required("accounting")
@VIEW
def report_cash_flow():
    company = current_company()
    start, end = _range()
    return jsonify(accounting_reports.cash_flow(company, start, end))


@bp.get("/reports/tax")
@login_required
@company_required
@module_required("accounting")
@VIEW
def report_tax():
    company = current_company()
    start, end = _range()
    return jsonify(accounting_reports.tax_summary(company, start, end))
