"""Accounting module: chart of accounts, auto-posted ledger, documents and statements."""

from __future__ import annotations

from datetime import date

from tests.test_api import bootstrap, checkout
from tests.test_features import make_product

TODAY = date.today().isoformat()


def accounts(client, headers) -> dict:
    response = client.get("/api/accounting/accounts", headers=headers)
    assert response.status_code == 200, response.get_json()
    return {row["system_key"]: row for row in response.get_json()["items"] if row["system_key"]}


def trial(client, headers, as_of: str | None = None) -> dict:
    query = {"as_of": as_of} if as_of else None
    response = client.get("/api/accounting/reports/trial-balance", query_string=query, headers=headers)
    assert response.status_code == 200, response.get_json()
    return response.get_json()


def statement(client, headers, path: str, **query) -> dict:
    response = client.get(path, query_string=query or None, headers=headers)
    assert response.status_code == 200, response.get_json()
    return response.get_json()


def test_chart_of_accounts_is_seeded_and_module_gated(client, owner):
    headers = owner["headers"]
    perms = set(client.get("/api/auth/session").get_json()["user"]["permissions"])
    assert {"accounting.view", "accounting.manage"} <= perms

    chart = accounts(client, headers)
    for key in ("cash", "bank", "inventory", "accounts_payable", "accounts_receivable",
                "sales", "tax_output", "tax_input", "cost_of_goods_sold", "opening_balance_equity"):
        assert key in chart

    created = client.post(
        "/api/accounting/accounts",
        json={"code": "6950", "name": "Cleaning", "type": "expense"},
        headers=headers,
    )
    assert created.status_code == 201, created.get_json()
    duplicate = client.post(
        "/api/accounting/accounts",
        json={"code": "6950", "name": "Dup", "type": "expense"},
        headers=headers,
    )
    assert duplicate.status_code == 422

    blocked = client.patch(
        f"/api/accounting/accounts/{chart['cash']['id']}",
        json={"is_active": False},
        headers=headers,
    )
    assert blocked.status_code == 422

    disabled = client.patch("/api/company/modules/accounting", json={"enabled": False}, headers=headers)
    assert disabled.status_code == 200
    hidden = client.get("/api/accounting/accounts", headers=headers)
    assert hidden.status_code == 409
    assert hidden.get_json()["error"]["code"] == "module_disabled"


def test_sale_posts_balanced_journal_and_statements(client, owner):
    headers = owner["headers"]
    product = make_product(client, headers, name="Ledger Lamp", sku="ACC-1", barcode="910000001",
                           stock_qty=0, price="120.00", cost="80.00")
    received = client.post(
        f"/api/products/{product['id']}/stock",
        json={"mode": "delta", "qty": 5, "reason": "receive", "note": "Delivery",
              "buying_price": "80.00", "funding_source": "external"},
        headers=headers,
    )
    assert received.status_code == 200, received.get_json()

    method = bootstrap(client)["payment_methods"][0]  # Cash
    sold = checkout(client, headers, product["id"], method["id"], 12000)
    assert sold.status_code == 201, sold.get_json()

    listed = client.get("/api/accounting/journal", query_string={"source_type": "sale"}, headers=headers).get_json()
    assert listed["meta"]["total"] == 1
    entry = client.get(f"/api/accounting/journal/{listed['items'][0]['id']}", headers=headers).get_json()["item"]
    debits = sum(line["debit_cents"] for line in entry["lines"])
    credits = sum(line["credit_cents"] for line in entry["lines"])
    assert debits == credits == 12000 + 8000  # cash in + cost of goods sold
    assert any(line["account"] == "Cash on hand" and line["debit_cents"] == 12000 for line in entry["lines"])
    assert any(line["account"] == "Sales" and line["credit_cents"] == 12000 for line in entry["lines"])
    assert any(line["account"] == "Inventory" and line["credit_cents"] == 8000 for line in entry["lines"])

    assert trial(client, headers)["balanced"]
    sheet = statement(client, headers, "/api/accounting/reports/balance-sheet")
    assert sheet["balanced"] and sheet["difference_cents"] == 0
    pnl = statement(client, headers, "/api/accounting/reports/profit-loss")
    assert pnl["income_total_cents"] == 12000
    assert pnl["expense_total_cents"] == 8000
    assert pnl["net_profit_cents"] == 4000

    chart = accounts(client, headers)
    assert chart["cash"]["balance_cents"] == 12000
    assert chart["inventory"]["balance_cents"] == 32000  # 4 left × 80.00
    assert chart["owner_capital"]["balance_cents"] == 40000  # capital injected for the stock

    overview = statement(client, headers, "/api/accounting/overview")
    assert overview["revenue_cents"] == 12000
    assert overview["net_profit_cents"] == 4000
    assert overview["recent_entries"]


def test_refund_and_void_reverse_the_ledger(client, owner):
    headers = owner["headers"]
    product = make_product(client, headers, name="Return Widget", sku="ACC-2", barcode="910000002",
                           stock_qty=5, price="100.00", cost="60.00")
    method = bootstrap(client)["payment_methods"][0]
    sale = checkout(client, headers, product["id"], method["id"], 10000).get_json()["item"]

    refund = client.post(
        f"/api/sales/{sale['id']}/refund",
        json={"reason": "Damaged", "method": "cash", "restock": True},
        headers=headers,
    )
    assert refund.status_code == 200, refund.get_json()

    listed = client.get("/api/accounting/journal", query_string={"source_type": "refund"}, headers=headers).get_json()
    assert listed["meta"]["total"] == 1
    entry = client.get(f"/api/accounting/journal/{listed['items'][0]['id']}", headers=headers).get_json()["item"]
    assert any(line["account"] == "Sales returns & refunds" and line["debit_cents"] == 10000 for line in entry["lines"])
    assert any(line["account"] == "Cash on hand" and line["credit_cents"] == 10000 for line in entry["lines"])
    assert any(line["account"] == "Inventory" and line["debit_cents"] == 6000 for line in entry["lines"])
    pnl = statement(client, headers, "/api/accounting/reports/profit-loss")
    assert pnl["net_profit_cents"] == 0

    second = checkout(client, headers, product["id"], method["id"], 10000).get_json()["item"]
    voided = client.post(f"/api/sales/{second['id']}/void", json={"reason": "Duplicate"}, headers=headers)
    assert voided.status_code == 200, voided.get_json()
    assert client.get("/api/accounting/journal", query_string={"source_type": "sale_void"}, headers=headers).get_json()["meta"]["total"] == 1
    assert trial(client, headers)["balanced"]
    assert statement(client, headers, "/api/accounting/reports/balance-sheet")["balanced"]


def test_expenses_bills_and_invoices_post_and_settle(client, owner):
    headers = owner["headers"]
    chart = accounts(client, headers)
    today = TODAY

    expense = client.post(
        "/api/accounting/expenses",
        json={
            "date": today, "account_id": chart["rent_expense"]["id"],
            "amount": "115.00", "tax": "15.00", "paid": True,
            "payment_account_id": chart["bank"]["id"], "note": "Rent",
        },
        headers=headers,
    )
    assert expense.status_code == 201, expense.get_json()
    pnl = statement(client, headers, "/api/accounting/reports/profit-loss")
    assert pnl["expense_total_cents"] == 10000  # 115.00 less 15.00 input tax
    assert statement(client, headers, "/api/accounting/reports/tax")["input_tax_cents"] == 1500

    voided = client.post(f"/api/accounting/expenses/{expense.get_json()['item']['id']}/void", headers=headers)
    assert voided.status_code == 200, voided.get_json()
    assert statement(client, headers, "/api/accounting/reports/profit-loss")["expense_total_cents"] == 0

    supplier = client.post("/api/company/suppliers", json={"name": "Acme Supplies"}, headers=headers)
    assert supplier.status_code == 201, supplier.get_json()
    bill = client.post(
        "/api/accounting/bills",
        json={
            "supplier_id": supplier.get_json()["item"]["id"], "date": today, "bill_number": "ACME-9",
            "tax": "15.00",
            "lines": [{"account_id": chart["inventory"]["id"], "description": "Restock", "amount": "100.00"}],
        },
        headers=headers,
    )
    assert bill.status_code == 201, bill.get_json()
    bill_item = bill.get_json()["item"]
    assert bill_item["total_cents"] == 11500 and bill_item["status"] == "open"
    assert accounts(client, headers)["accounts_payable"]["balance_cents"] == 11500

    part = client.post(
        f"/api/accounting/bills/{bill_item['id']}/payments",
        json={"amount": "15.00", "account_id": chart["bank"]["id"]},
        headers=headers,
    )
    assert part.status_code == 201, part.get_json()
    assert part.get_json()["item"]["status"] == "partial"
    rest = client.post(
        f"/api/accounting/bills/{bill_item['id']}/payments",
        json={"amount": "100.00", "account_id": chart["bank"]["id"]},
        headers=headers,
    )
    assert rest.status_code == 201, rest.get_json()
    assert rest.get_json()["item"]["status"] == "paid"
    assert accounts(client, headers)["accounts_payable"]["balance_cents"] == 0
    blocked = client.post(f"/api/accounting/bills/{bill_item['id']}/void", headers=headers)
    assert blocked.status_code == 422

    customer = client.post("/api/customers", json={"name": "Wholesale buyer"}, headers=headers)
    assert customer.status_code == 201, customer.get_json()
    invoice = client.post(
        "/api/accounting/invoices",
        json={
            "customer_id": customer.get_json()["item"]["id"], "date": today, "tax": "31.00",
            "lines": [{"account_id": chart["sales"]["id"], "description": "Bulk order", "amount": "200.00"}],
        },
        headers=headers,
    )
    assert invoice.status_code == 201, invoice.get_json()
    invoice_item = invoice.get_json()["item"]
    assert invoice_item["total_cents"] == 23100
    assert accounts(client, headers)["accounts_receivable"]["balance_cents"] == 23100
    receipt = client.post(
        f"/api/accounting/invoices/{invoice_item['id']}/payments",
        json={"amount": "100.00", "account_id": chart["cash"]["id"]},
        headers=headers,
    )
    assert receipt.status_code == 201, receipt.get_json()
    assert receipt.get_json()["item"]["status"] == "partial"
    assert accounts(client, headers)["accounts_receivable"]["balance_cents"] == 13100
    assert trial(client, headers)["balanced"]
    assert statement(client, headers, "/api/accounting/reports/balance-sheet")["balanced"]


def test_manual_journal_validation_reversal_and_opening_balances(client, owner):
    headers = owner["headers"]
    chart = accounts(client, headers)

    unbalanced = client.post(
        "/api/accounting/journal",
        json={"date": TODAY, "memo": "Bad entry", "lines": [
            {"account_id": chart["cash"]["id"], "debit": "100.00"},
            {"account_id": chart["owner_capital"]["id"], "credit": "90.00"},
        ]},
        headers=headers,
    )
    assert unbalanced.status_code == 422

    posted = client.post(
        "/api/accounting/journal",
        json={"date": TODAY, "memo": "Owner top-up", "lines": [
            {"account_id": chart["cash"]["id"], "debit": "100.00"},
            {"account_id": chart["owner_capital"]["id"], "credit": "100.00"},
        ]},
        headers=headers,
    )
    assert posted.status_code == 201, posted.get_json()
    entry = posted.get_json()["item"]
    reversed_once = client.post(f"/api/accounting/journal/{entry['id']}/reverse", json={}, headers=headers)
    assert reversed_once.status_code == 200, reversed_once.get_json()
    again = client.post(f"/api/accounting/journal/{entry['id']}/reverse", headers=headers)
    assert again.status_code == 422
    assert accounts(client, headers)["cash"]["balance_cents"] == 0

    opening = client.post(
        "/api/accounting/opening-balances",
        json={"date": TODAY, "lines": [
            {"account_id": chart["cash"]["id"], "debit": "500.00"},
            {"account_id": chart["bank"]["id"], "debit": "1000.00"},
            {"account_id": chart["owner_capital"]["id"], "credit": "1200.00"},
        ]},
        headers=headers,
    )
    assert opening.status_code == 201, opening.get_json()
    sheet = statement(client, headers, "/api/accounting/reports/balance-sheet")
    assert sheet["balanced"]
    assert accounts(client, headers)["opening_balance_equity"]["balance_cents"] == 30000


def test_bank_transfer_and_reconciliation(client, owner):
    headers = owner["headers"]
    chart = accounts(client, headers)

    opening = client.post(
        "/api/accounting/opening-balances",
        json={"date": TODAY, "lines": [
            {"account_id": chart["bank"]["id"], "debit": "1000.00"},
            {"account_id": chart["owner_capital"]["id"], "credit": "1000.00"},
        ]},
        headers=headers,
    )
    assert opening.status_code == 201, opening.get_json()

    transfer = client.post(
        "/api/accounting/bank/transfers",
        json={
            "from_account_id": chart["bank"]["id"], "to_account_id": chart["cash"]["id"],
            "amount": "250.00", "date": TODAY, "note": "Till float",
        },
        headers=headers,
    )
    assert transfer.status_code == 201, transfer.get_json()

    bank_statement = statement(client, headers, f"/api/accounting/bank/{chart['bank']['id']}/statement")
    assert bank_statement["book_balance_cents"] == 75000
    line_ids = [row["id"] for row in bank_statement["rows"]]
    reconciled = client.post(
        "/api/accounting/bank/reconciliations",
        json={
            "account_id": chart["bank"]["id"], "statement_date": TODAY,
            "statement_balance": "750.00", "cleared_line_ids": line_ids,
        },
        headers=headers,
    )
    assert reconciled.status_code == 201, reconciled.get_json()
    assert reconciled.get_json()["item"]["status"] == "completed"

    mismatch = client.post(
        "/api/accounting/bank/reconciliations",
        json={
            "account_id": chart["bank"]["id"], "statement_date": TODAY,
            "statement_balance": "700.00", "cleared_line_ids": line_ids,
        },
        headers=headers,
    )
    assert mismatch.status_code == 201
    assert mismatch.get_json()["item"]["status"] == "in_progress"


def test_fixed_asset_purchase_depreciation_and_disposal(client, owner):
    headers = owner["headers"]
    chart = accounts(client, headers)
    opening = client.post(
        "/api/accounting/opening-balances",
        json={"date": "2025-01-02", "lines": [
            {"account_id": chart["bank"]["id"], "debit": "5000.00"},
            {"account_id": chart["owner_capital"]["id"], "credit": "5000.00"},
        ]},
        headers=headers,
    )
    assert opening.status_code == 201, opening.get_json()

    created = client.post(
        "/api/accounting/assets",
        json={
            "name": "Delivery bike", "purchase_date": "2025-01-15",
            "cost": "1200.00", "salvage": "0", "useful_life_months": 12,
            "payment_account_id": chart["bank"]["id"],
        },
        headers=headers,
    )
    assert created.status_code == 201, created.get_json()
    asset = created.get_json()["item"]
    assert accounts(client, headers)["fixed_assets"]["balance_cents"] == 120000

    depreciated = client.post(
        f"/api/accounting/assets/{asset['id']}/depreciate",
        json={"through": "2025-07-15"},
        headers=headers,
    )
    assert depreciated.status_code == 200, depreciated.get_json()
    asset = depreciated.get_json()["item"]
    assert asset["accumulated_cents"] == 60000  # 6 of 12 months
    assert asset["book_value_cents"] == 60000
    pnl = statement(client, headers, "/api/accounting/reports/profit-loss",
                    **{"from": "2025-01-01", "to": "2025-12-31"})
    assert any(row["name"] == "Depreciation" and row["amount_cents"] == 60000 for row in pnl["expenses"])

    disposed = client.post(
        f"/api/accounting/assets/{asset['id']}/dispose",
        json={"date": "2025-08-01", "proceeds": "500.00", "account_id": chart["bank"]["id"]},
        headers=headers,
    )
    assert disposed.status_code == 200, disposed.get_json()
    assert disposed.get_json()["item"]["status"] == "disposed"
    pnl = statement(client, headers, "/api/accounting/reports/profit-loss",
                    **{"from": "2025-01-01", "to": "2025-12-31"})
    assert any(row["name"] == "Loss on asset disposal" and row["amount_cents"] == 10000 for row in pnl["expenses"])
    assert trial(client, headers, "2025-12-31")["balanced"]
    assert statement(client, headers, "/api/accounting/reports/balance-sheet", as_of="2025-12-31")["balanced"]


def test_stock_receipts_and_adjustments_follow_funding(client, owner):
    headers = owner["headers"]
    chart = accounts(client, headers)
    product = make_product(client, headers, name="Stock Ledger", sku="ACC-3", barcode="910000003",
                           stock_qty=0, price="30.00", cost="10.00")

    # Paid from cash (profits funding) -> Cash credited.
    paid = client.post(
        f"/api/products/{product['id']}/stock",
        json={"mode": "delta", "qty": 10, "reason": "receive", "note": "Cash buy",
              "buying_price": "10.00", "funding_source": "profit"},
        headers=headers,
    )
    assert paid.status_code == 200, paid.get_json()
    assert accounts(client, headers)["cash"]["balance_cents"] == -10000

    # Capital injection -> Owner capital credited.
    injected = client.post(
        f"/api/products/{product['id']}/stock",
        json={"mode": "delta", "qty": 5, "reason": "receive", "note": "Owner buy",
              "buying_price": "12.00", "funding_source": "external"},
        headers=headers,
    )
    assert injected.status_code == 200, injected.get_json()
    assert accounts(client, headers)["owner_capital"]["balance_cents"] == 6000

    # Shrinkage writes inventory down at FIFO cost and hits the adjustment expense.
    loss = client.post(
        f"/api/products/{product['id']}/stock",
        json={"mode": "delta", "qty": -2, "reason": "wastage", "note": "Broken"},
        headers=headers,
    )
    assert loss.status_code == 200, loss.get_json()
    chart = accounts(client, headers)
    assert chart["inventory"]["balance_cents"] == 10000 + 6000 - 2000  # oldest layer at 10.00 × 2
    assert chart["inventory_adjustments"]["balance_cents"] == 2000
    assert trial(client, headers)["balanced"]

    # Capital pooled in during the period must show on the accounting overview
    # (profit-funded stock does not count as capital).
    overview = statement(client, headers, "/api/accounting/overview", **{"from": TODAY, "to": TODAY})
    assert overview["capital_injected_cents"] == 6000
    assert overview["capital_balance_cents"] == 6000
    earlier = statement(client, headers, "/api/accounting/overview",
                        **{"from": "2020-01-01", "to": "2020-01-31"})
    assert earlier["capital_injected_cents"] == 0
    assert earlier["capital_balance_cents"] == 6000  # balance still stands today


def test_fifo_layer_price_edit_revalues_stock_in_the_ledger(client, owner):
    """Correcting a FIFO buying price moves the Inventory account with it."""
    headers = owner["headers"]
    product = make_product(client, headers, name="Revalued Cable", sku="ACC-REV", barcode="910000099",
                           stock_qty=0, price="30.00", cost="10.00")
    received = client.post(
        f"/api/products/{product['id']}/stock",
        json={"mode": "delta", "qty": 10, "reason": "receive", "note": "Buy", "buying_price": "10.00",
              "funding_source": "profit"},
        headers=headers,
    )
    assert received.status_code == 200, received.get_json()
    assert accounts(client, headers)["inventory"]["balance_cents"] == 10000

    layers = client.get(f"/api/products/{product['id']}/layers", headers=headers).get_json()["items"]
    patched = client.patch(
        f"/api/products/{product['id']}/layers",
        json={"layers": [{"id": layers[0]["id"], "buying_price": "8.00"}]},
        headers=headers,
    )
    assert patched.status_code == 200, patched.get_json()
    chart = accounts(client, headers)
    assert chart["inventory"]["balance_cents"] == 8000
    assert chart["inventory_adjustments"]["balance_cents"] == 2000
    assert trial(client, headers)["balanced"]


def test_store_credit_refund_and_layby_deposits_hit_liabilities(client, owner):
    headers = owner["headers"]
    chart = accounts(client, headers)
    product = make_product(client, headers, name="Layby Lamp", sku="ACC-4", barcode="910000004",
                           stock_qty=5, price="100.00", cost="50.00")
    method = bootstrap(client)["payment_methods"][0]

    sale = checkout(client, headers, product["id"], method["id"], 10000).get_json()["item"]
    refund = client.post(
        f"/api/sales/{sale['id']}/refund",
        json={"reason": "Changed mind", "method": "store_credit", "restock": True},
        headers=headers,
    )
    assert refund.status_code == 200, refund.get_json()
    assert accounts(client, headers)["customer_store_credit"]["balance_cents"] == 10000
    assert trial(client, headers)["balanced"]

    customer = client.post("/api/customers", json={"name": "Layby buyer"}, headers=headers).get_json()["item"]
    layby = client.post(
        "/api/laybys",
        json={
            "customer_id": customer["id"],
            "lines": [{"product_id": product["id"], "qty": 1}],
            "deposit_amount": "25.00",
            "payment_method_id": method["id"],
        },
        headers=headers,
    )
    assert layby.status_code == 201, layby.get_json()
    layby_item = layby.get_json()["item"]
    assert accounts(client, headers)["layby_deposits"]["balance_cents"] == 2500

    paid = client.post(
        f"/api/laybys/{layby_item['id']}/payments",
        json={"amount": "75.00", "payment_method_id": method["id"]},
        headers=headers,
    )
    assert paid.status_code == 200, paid.get_json()
    chart = accounts(client, headers)
    assert chart["layby_deposits"]["balance_cents"] == 0  # settled into the sale
    assert trial(client, headers)["balanced"]
    pnl = statement(client, headers, "/api/accounting/reports/profit-loss")
    assert pnl["income_total_cents"] == 10000
    assert pnl["net_profit_cents"] == 5000


def test_store_credit_sales_refund_and_void_keep_ledger_in_step(client, owner):
    headers = owner["headers"]
    customer = client.post("/api/customers", json={"name": "Credit buyer"}, headers=headers).get_json()["item"]
    granted = client.post(
        f"/api/customers/{customer['id']}/balance",
        json={"kind": "credit", "amount": 100, "note": "Top-up"},
        headers=headers,
    )
    assert granted.status_code == 200, granted.get_json()
    assert accounts(client, headers)["customer_store_credit"]["balance_cents"] == 10000

    method = client.post(
        "/api/company/payment-methods",
        json={"name": "Store credit", "type": "credit"},
        headers=headers,
    )
    assert method.status_code == 201, method.get_json()
    credit_method = method.get_json()["item"]

    product = make_product(client, headers, name="Credit Lamp", sku="ACC-6", barcode="910000006",
                           stock_qty=5, price="40.00", cost="20.00")

    def credit_sale():
        response = client.post(
            "/api/sales",
            json={
                "customer_id": customer["id"],
                "lines": [{"product_id": product["id"], "qty": 1}],
                "payments": [{"method_id": credit_method["id"], "amount_cents": 4000}],
            },
            headers=headers,
        )
        assert response.status_code == 201, response.get_json()
        return response.get_json()["item"]

    def customer_credit():
        rows = client.get("/api/customers", headers=headers).get_json()["items"]
        return next(row for row in rows if row["id"] == customer["id"])["credit_balance_cents"]

    sale = credit_sale()
    assert customer_credit() == 6000
    assert accounts(client, headers)["customer_store_credit"]["balance_cents"] == 6000

    # An "original method" refund puts the credit back on the customer's balance.
    refund = client.post(
        f"/api/sales/{sale['id']}/refund",
        json={"reason": "Not needed", "method": "original", "restock": True},
        headers=headers,
    )
    assert refund.status_code == 200, refund.get_json()
    assert customer_credit() == 10000
    assert accounts(client, headers)["customer_store_credit"]["balance_cents"] == 10000

    second = credit_sale()
    assert customer_credit() == 6000
    voided = client.post(f"/api/sales/{second['id']}/void", json={"reason": "Mistake"}, headers=headers)
    assert voided.status_code == 200, voided.get_json()
    assert customer_credit() == 10000
    assert accounts(client, headers)["customer_store_credit"]["balance_cents"] == 10000
    assert trial(client, headers)["balanced"]
    assert statement(client, headers, "/api/accounting/reports/balance-sheet")["balanced"]


def test_sync_history_is_idempotent_and_general_ledger_reads(client, owner):
    headers = owner["headers"]
    product = make_product(client, headers, name="History Lamp", sku="ACC-5", barcode="910000005",
                           stock_qty=3, price="50.00", cost="20.00")
    method = bootstrap(client)["payment_methods"][0]
    assert checkout(client, headers, product["id"], method["id"], 5000).status_code == 201

    synced = client.post("/api/accounting/sync-history", headers=headers)
    assert synced.status_code == 200
    assert synced.get_json() == {"sales": 0, "refunds": 0}  # already posted in real time

    chart = accounts(client, headers)
    ledger = statement(client, headers, "/api/accounting/reports/general-ledger",
                       account_id=chart["sales"]["id"], **{"from": TODAY, "to": TODAY})
    assert ledger["closing_cents"] == 5000
    assert len(ledger["rows"]) == 1
    assert ledger["rows"][0]["debit_cents"] == 0 and ledger["rows"][0]["credit_cents"] == 5000

    cash_flow = statement(client, headers, "/api/accounting/reports/cash-flow",
                          **{"from": TODAY, "to": TODAY})
    assert cash_flow["inflow_total_cents"] >= 5000
    assert any(row["source_type"] == "sale" for row in cash_flow["breakdown"])
