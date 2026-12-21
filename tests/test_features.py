"""Feature coverage: duplicates, branches, lay-by, bulk stock, insights and roles."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from app.services.timezones import local_day_bounds, local_today, to_local
from tests.conftest import csrf, login
from tests.test_api import bootstrap, checkout, create_product


def make_product(client, headers, **overrides) -> dict:
    payload = {
        "name": "Cordless Drill",
        "price": "120.00",
        "cost": "80.00",
        "sku": "DRL-001",
        "barcode": "200000001",
        "stock_qty": 5,
        "track_stock": True,
    }
    payload.update(overrides)
    response = client.post("/api/products", json=payload, headers=headers)
    assert response.status_code == 201, response.get_json()
    return response.get_json()["item"]


def test_partial_product_update_keeps_untouched_fields(client, owner):
    """A PATCH must only change what the client sent - never wipe stock or prices."""
    headers = owner["headers"]
    product = make_product(client, headers, stock_qty=7, cost="80.00")

    moved = client.patch(
        f"/api/products/{product['id']}",
        json={"low_stock_threshold": 9},
        headers=headers,
    )
    assert moved.status_code == 200, moved.get_json()
    item = moved.get_json()["item"]
    assert item["low_stock_threshold"] == 9
    assert item["stock_qty"] == 7
    assert item["cost_cents"] == 8000
    assert item["sku"] == "DRL-001"
    assert item["is_low_stock"] is True

    category = client.post(
        "/api/categories", json={"name": "Power Tools"}, headers=headers
    ).get_json()["item"]
    recategorised = client.patch(
        f"/api/products/{product['id']}",
        json={"category_id": category["id"]},
        headers=headers,
    )
    assert recategorised.status_code == 200, recategorised.get_json()
    item = recategorised.get_json()["item"]
    assert item["category_id"] == category["id"]
    assert item["stock_qty"] == 7
    assert item["price_cents"] == 12000

    cleared = client.patch(
        f"/api/products/{product['id']}",
        json={"category_id": None},
        headers=headers,
    )
    assert cleared.status_code == 200, cleared.get_json()
    assert cleared.get_json()["item"]["category_id"] is None
    assert cleared.get_json()["item"]["stock_qty"] == 7


def test_renaming_the_workspace_moves_the_sidebar_wordmark(client, owner, app):
    """The label above the nav is the workspace name until a custom wordmark is set."""
    headers = owner["headers"]
    renamed = client.patch(
        "/api/company/profile",
        json={"name": "SKS Hardware & Motor Spares", "contact_email": "", "timezone": "Africa/Harare"},
        headers=headers,
    )
    assert renamed.status_code == 200, renamed.get_json()
    branding = client.get("/api/company/settings", headers=headers).get_json()["settings"]["branding"]
    assert branding["logo_text"] == "SKS Hardware & Motor Spares"
    assert branding["logo_text_custom"] is False

    with app.app_context():
        from app.models import Company

        assert Company.query.filter_by(name="SKS Hardware & Motor Spares").first().wordmark == (
            "SKS Hardware & Motor Spares"
        )

    # A wordmark typed in Branding is the owner's choice and survives renames.
    saved = client.patch(
        "/api/company/settings",
        json={"branding": {"logo_text": "SKS", "logo_text_custom": True}},
        headers=headers,
    )
    assert saved.status_code == 200, saved.get_json()
    assert client.patch(
        "/api/company/profile",
        json={"name": "SKS Wholesale", "contact_email": "", "timezone": "Africa/Harare"},
        headers=headers,
    ).status_code == 200
    branding = client.get("/api/company/settings", headers=headers).get_json()["settings"]["branding"]
    assert branding["logo_text"] == "SKS"
    with app.app_context():
        from app.models import Company

        assert Company.query.filter_by(name="SKS Wholesale").first().wordmark == "SKS"


def test_stock_funding_records_profit_versus_external_money(client, owner):
    headers = owner["headers"]
    product = make_product(client, headers, stock_qty=0, cost="80.00")

    external = client.post(
        f"/api/products/{product['id']}/stock",
        json={
            "mode": "delta", "qty": 5, "reason": "receive",
            "note": "Opening delivery", "buying_price": "80.00",
            "funding_source": "external", "funding_note": "Owner injection",
        },
        headers=headers,
    )
    assert external.status_code == 200, external.get_json()
    assert external.get_json()["movement"]["funding"]["source"] == "external"

    profit = client.post(
        f"/api/products/{product['id']}/stock",
        json={
            "mode": "delta", "qty": 2, "reason": "receive",
            "note": "Restock from weekend sales", "buying_price": "80.00",
            "funding_source": "profit",
        },
        headers=headers,
    )
    assert profit.status_code == 200, profit.get_json()

    summary = client.get("/api/inventory/funding", headers=headers).get_json()
    assert summary["external"]["amount_cents"] == 40000
    assert summary["profit"]["amount_cents"] == 16000
    assert summary["total_cents"] == 56000
    assert summary["external"]["share_percent"] > summary["profit"]["share_percent"]

    movements = client.get("/api/stock-movements", headers=headers).get_json()["items"]
    funded = [row for row in movements if row.get("funding")]
    assert {row["funding"]["source"] for row in funded} == {"external", "profit"}
    assert any(row["funding"]["note"] == "Owner injection" for row in funded)

    rejected = client.post(
        f"/api/products/{product['id']}/stock",
        json={
            "mode": "delta", "qty": 1, "reason": "adjustment",
            "buying_price": "80.00", "funding_source": "lottery",
        },
        headers=headers,
    )
    assert rejected.status_code == 422
    assert "funding_source" in rejected.get_json()["error"]["fields"]


def test_opening_stock_records_its_funding(client, owner):
    headers = owner["headers"]
    created = client.post(
        "/api/products",
        json={
            "name": "Espresso Machine", "price": "900.00", "cost": "600.00",
            "stock_qty": 2, "track_stock": True,
            "funding_source": "external", "funding_note": "Bank loan",
        },
        headers=headers,
    )
    assert created.status_code == 201, created.get_json()

    summary = client.get("/api/inventory/funding", headers=headers).get_json()
    assert summary["external"]["amount_cents"] == 120000
    assert summary["profit"]["amount_cents"] == 0
    assert summary["recent"][0]["product"] == "Espresso Machine"
    assert summary["recent"][0]["note"] == "Bank loan"


def test_reports_and_sales_can_be_filtered_by_user(client, owner):
    headers = owner["headers"]
    product = make_product(client, headers, stock_qty=10)
    method = bootstrap(client)["payment_methods"][0]
    first = checkout(client, headers, product["id"], method["id"], 12000)
    assert first.status_code == 201, first.get_json()

    roles = client.get("/api/company/users", headers=headers).get_json()["roles"]
    by_name = {role["name"]: role["id"] for role in roles}
    created = client.post(
        "/api/company/users",
        json={
            "full_name": "Till Operator",
            "email": "till2@test.dev",
            "password": "Password!1",
            "role_id": by_name["Cashier"],
        },
        headers=headers,
    )
    assert created.status_code == 201, created.get_json()
    cashier_id = created.get_json()["item"]["id"]

    cashier_headers = login(client, "till2@test.dev", "Password!1")
    changed = client.post("/api/auth/password", json={"new_password": "TillPass!9"}, headers=cashier_headers)
    assert changed.status_code == 200, changed.get_json()
    second = checkout(client, cashier_headers, product["id"], method["id"], 24000, qty=2)
    assert second.status_code == 201, second.get_json()

    # The test client keeps one session cookie, so sign the owner back in.
    headers = login(client, owner["company"]["email"], owner["company"]["password"])

    team = client.get("/api/reports/team", headers=headers).get_json()["items"]
    assert {row["name"] for row in team} == {"Test Owner", "Till Operator"}

    everyone = client.get("/api/reports/overview", headers=headers).get_json()
    assert everyone["cards"]["transactions"] == 2
    assert len(everyone["team"]) == 2
    assert everyone["team"][0]["name"] == "Till Operator"  # biggest sale first

    only_cashier = client.get(
        f"/api/reports/overview?user_id={cashier_id}", headers=headers
    ).get_json()
    assert only_cashier["cards"]["transactions"] == 1
    assert only_cashier["cards"]["sales_cents"] == 24000
    assert [row["name"] for row in only_cashier["team"]] == ["Till Operator"]

    listed = client.get(f"/api/sales?user_id={cashier_id}", headers=headers).get_json()["items"]
    assert len(listed) == 1
    assert listed[0]["cashier"] == "Till Operator"

    report = client.get(
        f"/api/reports/cashiers?user_id={cashier_id}", headers=headers
    ).get_json()
    assert len(report["rows"]) == 1
    assert report["rows"][0][0] == "Till Operator"


def test_invited_users_get_a_temporary_password_and_must_change_it(client, owner):
    headers = owner["headers"]
    roles = client.get("/api/company/users", headers=headers).get_json()["roles"]
    by_name = {role["name"]: role["id"] for role in roles}

    created = client.post(
        "/api/company/users",
        json={"full_name": "New Hire", "email": "newhire@test.dev", "role_id": by_name["Cashier"]},
        headers=headers,
    )
    assert created.status_code == 201, created.get_json()
    body = created.get_json()
    temporary = body["temporary_password"]
    assert temporary.startswith("Up-") and len(temporary) > 9
    assert body["item"]["must_change_password"] is True

    # The same address cannot be invited twice, whatever the casing.
    duplicate = client.post(
        "/api/company/users",
        json={"full_name": "Duplicate", "email": "NewHire@Test.dev", "role_id": by_name["Cashier"]},
        headers=headers,
    )
    assert duplicate.status_code == 422, duplicate.get_json()
    assert duplicate.get_json()["error"]["fields"]["email"]

    hire = login(client, "newhire@test.dev", temporary)
    session = client.get("/api/auth/session", headers=hire).get_json()
    assert session["user"]["must_change_password"] is True

    # Until they choose their own, only the password routes stay open.
    blocked = client.get("/api/auth/preferences", headers=hire)
    assert blocked.status_code == 403, blocked.get_json()
    assert blocked.get_json()["error"]["code"] == "password_change_required"

    # The temporary password cannot simply be typed in again as the new one.
    reused = client.post("/api/auth/password", json={"new_password": temporary}, headers=hire)
    assert reused.status_code == 422, reused.get_json()
    assert reused.get_json()["error"]["fields"]["new_password"]

    # First change needs no current password; later changes do.
    changed = client.post("/api/auth/password", json={"new_password": "MyOwnPass!1"}, headers=hire)
    assert changed.status_code == 200, changed.get_json()
    assert changed.get_json()["item"]["must_change_password"] is False
    assert client.get("/api/auth/preferences", headers=hire).status_code == 200
    again = client.post("/api/auth/password", json={"new_password": "Another!22"}, headers=hire)
    assert again.status_code == 422, again.get_json()
    same = client.post(
        "/api/auth/password",
        json={"current_password": "MyOwnPass!1", "new_password": "MyOwnPass!1"},
        headers=hire,
    )
    assert same.status_code == 422, same.get_json()

    # The temporary password stops signing in; the chosen one works.
    stale = client.post(
        "/api/auth/login",
        json={"email": "newhire@test.dev", "password": temporary},
        headers={"X-CSRF-Token": csrf(client)},
    )
    assert stale.status_code == 401, stale.get_json()
    fresh = login(client, "newhire@test.dev", "MyOwnPass!1")
    assert client.get("/api/auth/session", headers=fresh).get_json()["user"]["must_change_password"] is False

    headers = login(client, owner["company"]["email"], owner["company"]["password"])
    reset = client.post(f"/api/company/users/{body['item']['id']}/reset-password", headers=headers)
    assert reset.status_code == 200, reset.get_json()
    assert reset.get_json()["temporary_password"] != temporary
    assert reset.get_json()["item"]["must_change_password"] is True


def test_idempotency_key_stops_double_posting(client, owner):
    """A retried offline write must return the first result, never apply twice."""
    headers = owner["headers"]
    product = make_product(client, headers, stock_qty=10)
    method = bootstrap(client)["payment_methods"][0]
    body = {
        "lines": [{"product_id": product["id"], "qty": 2}],
        "payments": [{"method_id": method["id"], "amount_cents": 24000, "tendered_cents": 24000}],
    }
    keyed = {**headers, "Idempotency-Key": "offline-sale-1"}

    first = client.post("/api/sales", json=body, headers=keyed)
    assert first.status_code == 201, first.get_json()
    second = client.post("/api/sales", json=body, headers=keyed)
    assert second.status_code == 201, second.get_json()
    assert first.get_json()["item"]["id"] == second.get_json()["item"]["id"]

    fresh = client.get(f"/api/products?q={product['sku']}", headers=headers).get_json()["items"][0]
    assert fresh["stock_qty"] == 8  # two sold, not four

    # A different key is a different sale.
    other = client.post("/api/sales", json=body, headers={**headers, "Idempotency-Key": "offline-sale-2"})
    assert other.status_code == 201, other.get_json()
    assert other.get_json()["item"]["id"] != first.get_json()["item"]["id"]


def test_barcode_studio_mints_codes_and_prints_labels(client, owner):
    from app.services.barcode import ean13_check_digit, is_ean13

    assert ean13_check_digit("400638133393") == "1"
    assert is_ean13("4006381333931")
    assert not is_ean13("4006381333932")

    headers = owner["headers"]
    blank = make_product(client, headers, name="Unlabelled mug", sku="MUG-1", barcode="")
    coded = make_product(client, headers, name="Coded drill", sku="DRL-2", barcode="4006381333931")

    summary = client.get("/api/barcodes/summary", headers=headers).get_json()
    assert summary["enabled"] is True
    assert summary["counts"]["missing"] >= 1

    made = client.post("/api/barcodes/generate", json={}, headers=headers)
    assert made.status_code == 200, made.get_json()
    generated = made.get_json()["items"]
    assert generated
    assert all(is_ean13(item["barcode"]) for item in generated)

    # A second run keeps existing codes instead of re-minting them.
    again = client.post("/api/barcodes/generate", json={}, headers=headers).get_json()
    assert again["generated"] == 0
    assert again["kept"] >= 1

    listed = client.get("/api/products?q=MUG-1", headers=headers).get_json()["items"]
    assert is_ean13(listed[0]["barcode"])

    labels = client.get(
        f"/api/barcodes/labels?ids={blank['id']},{coded['id']}&copies=2&layout=sheet",
        headers=headers,
    )
    assert labels.status_code == 200, labels.get_data(as_text=True)[:400]
    assert labels.mimetype == "text/html"
    page = labels.get_data(as_text=True)
    assert "Unlabelled mug" in page and "Coded drill" in page
    assert page.count('class="label"') == 4  # two products, two copies each
    assert "barcode--ean" in page

    roll = client.get(f"/api/barcodes/labels?ids={coded['id']}&layout=roll", headers=headers)
    assert roll.status_code == 200
    assert "class=\"roll\"" in roll.get_data(as_text=True)

    preview = client.post(
        "/api/barcodes/preview", json={"product_ids": [coded["id"]]}, headers=headers
    ).get_json()
    assert preview["items"][0]["svg"].startswith("<svg")
    assert "barcode--ean" in preview["items"][0]["svg"]

    # Turning the module off closes the studio, as the module gate promises.
    off = client.patch("/api/company/modules/barcode", json={"enabled": False}, headers=headers)
    assert off.status_code == 200, off.get_json()
    blocked = client.post("/api/barcodes/generate", json={}, headers=headers)
    assert blocked.status_code == 409, blocked.get_json()
    assert blocked.get_json()["error"]["code"] == "module_disabled"


def test_duplicate_sku_and_barcode_are_blocked(client, owner):
    headers = owner["headers"]
    make_product(client, headers)

    same_sku = client.post(
        "/api/products",
        json={"name": "Other drill", "price": "50.00", "sku": "drl-001"},
        headers=headers,
    )
    assert same_sku.status_code == 422
    assert "SKU" in same_sku.get_json()["error"]["message"]

    same_barcode = client.post(
        "/api/products",
        json={"name": "Other drill", "price": "50.00", "barcode": "200000001"},
        headers=headers,
    )
    assert same_barcode.status_code == 422
    assert "barcode" in same_barcode.get_json()["error"]["message"].lower()


def test_receive_stock_updates_prices_and_logs_movement(client, owner):
    headers = owner["headers"]
    product = make_product(client, headers, stock_qty=5)

    response = client.post(
        f"/api/products/{product['id']}/stock",
        json={
            "mode": "delta",
            "qty": 4,
            "reason": "receive",
            "note": "Invoice INV-77",
            "reference": "INV-77",
            "buying_price": "85.00",
            "selling_price": "129.99",
        },
        headers=headers,
    )
    assert response.status_code == 200, response.get_json()
    updated = response.get_json()["item"]
    assert updated["stock_qty"] == 9
    assert updated["cost_cents"] == 8500
    assert updated["price_cents"] == 12999
    assert response.get_json()["movement"]["note"] == "Invoice INV-77"

    movements = client.get(
        f"/api/stock-movements?product_id={product['id']}", headers=headers
    ).get_json()["items"]
    assert any(row["reason"] == "receive" and row["qty_delta"] == 4 for row in movements)


def test_admin_can_remove_staff_but_not_another_admin(client, owner):
    headers = owner["headers"]
    roles = client.get("/api/company/users", headers=headers).get_json()["roles"]
    by_name = {role["name"]: role["id"] for role in roles}

    cashier = client.post(
        "/api/company/users",
        json={
            "full_name": "Till Operator",
            "email": "till@test.dev",
            "password": "Password!1",
            "role_id": by_name["Cashier"],
        },
        headers=headers,
    )
    assert cashier.status_code == 201, cashier.get_json()

    peer = client.post(
        "/api/company/users",
        json={
            "full_name": "Second Admin",
            "email": "second@test.dev",
            "password": "Password!1",
            "role_id": by_name["Administrator"],
        },
        headers=headers,
    )
    assert peer.status_code == 201, peer.get_json()
    peer_id = peer.get_json()["item"]["id"]

    removed = client.delete(f"/api/company/users/{cashier.get_json()['item']['id']}", headers=headers)
    assert removed.status_code == 200

    blocked = client.delete(f"/api/company/users/{peer_id}", headers=headers)
    assert blocked.status_code == 422
    assert "ordinary staff" in blocked.get_json()["error"]["message"]


def test_branches_feed_checkout_and_reports(client, owner):
    headers = owner["headers"]
    branch = client.post(
        "/api/company/locations",
        json={"name": "Borrowdale", "code": "BRW"},
        headers=headers,
    )
    assert branch.status_code == 201, branch.get_json()
    branch_id = branch.get_json()["item"]["id"]

    till = client.post(
        "/api/company/registers",
        json={"location_id": branch_id, "name": "Till 2", "code": "T2"},
        headers=headers,
    )
    assert till.status_code == 201, till.get_json()
    till_id = till.get_json()["item"]["id"]

    renamed = client.patch(
        f"/api/company/registers/{till_id}",
        json={"name": "Till 2 (Express)", "is_active": False},
        headers=headers,
    )
    assert renamed.status_code == 200, renamed.get_json()
    assert renamed.get_json()["item"]["name"] == "Till 2 (Express)"

    product = make_product(client, headers, stock_qty=10)
    method = bootstrap(client)["payment_methods"][0]
    sale = client.post(
        "/api/sales",
        json={
            "lines": [{"product_id": product["id"], "qty": 1}],
            "payments": [{"method_id": method["id"], "amount_cents": 12000, "tendered_cents": 12000}],
            "location_id": branch_id,
            "register_id": till_id,
        },
        headers=headers,
    )
    assert sale.status_code == 201, sale.get_json()

    filtered = client.get(
        f"/api/reports/overview?location_id={branch_id}", headers=headers
    ).get_json()
    assert filtered["cards"]["transactions"] == 1
    assert filtered["branches"][0]["name"] == "Borrowdale"

    report = client.get("/api/reports/branches", headers=headers)
    assert report.status_code == 200
    assert "Borrowdale" in json.dumps(report.get_json())

    shift_report = client.get("/api/reports/shifts", headers=headers)
    assert shift_report.status_code == 200, shift_report.get_json()

    branch_sale_number = sale.get_json()["item"]["number"]
    default_sale = checkout(client, headers, product["id"], method["id"], 12000)
    assert default_sale.status_code == 201, default_sale.get_json()
    default_sale_number = default_sale.get_json()["item"]["number"]

    csv = client.get(
        "/api/reports/sales.csv",
        query_string={"location_id": branch_id,
                      "from": (date.today() - timedelta(days=1)).isoformat(),
                      "to": (date.today() + timedelta(days=1)).isoformat()},
        headers=headers,
    )
    assert csv.status_code == 200
    body = csv.data.decode("utf-8")
    assert branch_sale_number in body
    assert default_sale_number not in body

    comparison = client.get(
        "/api/reports/comparison",
        query_string={"location_id": branch_id,
                      "from": date.today().isoformat(),
                      "to": date.today().isoformat()},
        headers=headers,
    )
    assert comparison.status_code == 200, comparison.get_json()
    payload = comparison.get_json()
    assert payload["unit"] == "day"
    assert payload["current"]["transactions"] == 1
    assert payload["previous"]["label"] == "Yesterday"
    assert payload["best"] is None

    week_comparison = client.get(
        "/api/reports/comparison",
        query_string={"location_id": branch_id,
                      "from": (date.today() - timedelta(days=6)).isoformat(),
                      "to": date.today().isoformat()},
        headers=headers,
    ).get_json()
    assert week_comparison["unit"] == "week"

    blocked = client.post(
        "/api/products",
        json={"name": "Read-only product", "price": "10.00"},
        headers={**headers, "X-Branch-Scope": "all"},
    )
    assert blocked.status_code == 409
    assert blocked.get_json()["error"]["code"] == "branch_required"


def test_layby_reserves_stock_and_settles_into_a_sale(client, owner):
    headers = owner["headers"]
    product = make_product(client, headers, stock_qty=2)
    customer = client.post(
        "/api/customers", json={"name": "Tendai Moyo", "phone": "0772000111"}, headers=headers
    ).get_json()["item"]
    method = bootstrap(client)["payment_methods"][0]

    created = client.post(
        "/api/laybys",
        json={
            "customer_id": customer["id"],
            "lines": [{"product_id": product["id"], "qty": 1}],
            "deposit_amount": "30.00",
            "payment_method_id": method["id"],
        },
        headers=headers,
    )
    assert created.status_code == 201, created.get_json()
    layby = created.get_json()["item"]
    assert layby["status"] == "active"
    assert layby["balance_cents"] == 9000

    after_reserve = client.get(f"/api/products/{product['id']}", headers=headers).get_json()["item"]
    assert after_reserve["stock_qty"] == 1

    settled = client.post(
        f"/api/laybys/{layby['id']}/payments",
        json={"amount": "90.00", "payment_method_id": method["id"]},
        headers=headers,
    )
    assert settled.status_code == 200, settled.get_json()
    assert settled.get_json()["item"]["status"] == "completed"

    sale_lookup = client.get(
        f"/api/sales?q={customer['name']}", headers=headers
    ).get_json()["items"]
    assert any(row["source"] == "layby" for row in sale_lookup)


def test_layby_cancellation_returns_stock(client, owner):
    headers = owner["headers"]
    product = make_product(client, headers, stock_qty=3)
    customer = client.post("/api/customers", json={"name": "Rudo Ncube"}, headers=headers).get_json()["item"]

    layby = client.post(
        "/api/laybys",
        json={
            "customer_id": customer["id"],
            "lines": [{"product_id": product["id"], "qty": 2}],
            "deposit_amount": "50.00",
        },
        headers=headers,
    ).get_json()["item"]
    assert client.get(f"/api/products/{product['id']}", headers=headers).get_json()["item"]["stock_qty"] == 1

    cancelled = client.post(f"/api/laybys/{layby['id']}/cancel", json={"reason": "Customer changed mind"}, headers=headers)
    assert cancelled.status_code == 200, cancelled.get_json()
    assert cancelled.get_json()["restocked"] is True
    assert client.get(f"/api/products/{product['id']}", headers=headers).get_json()["item"]["stock_qty"] == 3


def test_bulk_import_accepts_template_headers_and_count_applies_variances(client, owner):
    headers = owner["headers"]
    csv_text = (
        "SKU,Barcode,Name,Department,Category,Unit,Buying Price,Selling Price,"
        "OpeningStock,LowStockAt,TaxRate,Active\n"
        'SKU-9001,200009001,Cordless Drill 18V,Hardware,Power Tools,unit,65.00,110.00,12,3,15,yes\n'
    )
    imported = client.post("/api/inventory/import", json={"csv": csv_text}, headers=headers)
    assert imported.status_code == 200, imported.get_json()
    assert imported.get_json()["created"] == 1

    products = client.get("/api/products?q=Cordless", headers=headers).get_json()["items"]
    drill = products[0]
    assert drill["cost_cents"] == 6500
    assert drill["price_cents"] == 11000
    assert drill["stock_qty"] == 12
    assert drill["low_stock_threshold"] == 3
    assert drill["department"] == "Hardware"

    count_csv = "SKU,Name,SystemQty,CountedQty\nSKU-9001,Cordless Drill 18V,12,10\n"
    preview = client.post("/api/inventory/count?apply=0", json={"csv": count_csv}, headers=headers)
    assert preview.status_code == 200, preview.get_json()
    assert preview.get_json()["mode"] == "preview"
    assert preview.get_json()["variances"][0]["variance"] == -2
    assert client.get(f"/api/products/{drill['id']}", headers=headers).get_json()["item"]["stock_qty"] == 12

    applied = client.post("/api/inventory/count?apply=1", json={"csv": count_csv}, headers=headers)
    assert applied.status_code == 200
    assert applied.get_json()["applied"] == 1
    assert client.get(f"/api/products/{drill['id']}", headers=headers).get_json()["item"]["stock_qty"] == 10


def test_layby_cannot_reserve_more_than_stock(client, owner):
    headers = owner["headers"]
    product = make_product(client, headers, stock_qty=3)
    customer = client.post("/api/customers", json={"name": "Layby Limit"}, headers=headers).get_json()["item"]

    response = client.post(
        "/api/laybys",
        json={
            "customer_id": customer["id"],
            "lines": [
                {"product_id": product["id"], "qty": 2},
                {"product_id": product["id"], "qty": 2},
            ],
            "deposit_amount": "10.00",
        },
        headers=headers,
    )
    assert response.status_code == 422
    assert "available to reserve" in response.get_json()["error"]["message"].lower()
    assert client.get(f"/api/products/{product['id']}", headers=headers).get_json()["item"]["stock_qty"] == 3


def test_bulk_import_and_count_reject_negative_quantities(client, owner):
    headers = owner["headers"]
    imported = client.post(
        "/api/inventory/import",
        json={"csv": "SKU,Name,OpeningStock\nNEG-1,Negative Stock Item,-5\n"},
        headers=headers,
    )
    assert imported.status_code == 200, imported.get_json()
    summary = imported.get_json()
    assert summary["created"] == 0
    assert "negative" in summary["errors"][0]["message"].lower()
    assert client.get("/api/products?q=Negative Stock Item", headers=headers).get_json()["items"] == []

    product = make_product(client, headers, stock_qty=4)
    counted = client.post(
        "/api/inventory/count?apply=1",
        json={"csv": f"SKU,Name,CountedQty\n{product['sku']},{product['name']},-2\n"},
        headers=headers,
    )
    assert counted.status_code == 200, counted.get_json()
    body = counted.get_json()
    assert body["applied"] == 0
    assert "negative" in body["errors"][0]["message"].lower()
    assert client.get(f"/api/products/{product['id']}", headers=headers).get_json()["item"]["stock_qty"] == 4


def test_catalog_summary_covers_every_product_not_just_one_page(client, owner, app):
    """Stock KPIs must not be skewed by the 200-row page cap."""
    headers = owner["headers"]
    with app.app_context():
        from app.extensions import db
        from app.models import Product

        company_id = owner["company"]["id"]
        db.session.add(Product(
            company_id=company_id, name="AAA Vault", sku="VAULT-1", barcode="400000001",
            price_cents=5000, cost_cents=3000, stock_qty=10, low_stock_threshold=2, track_stock=True,
        ))
        for index in range(210):
            db.session.add(Product(
                company_id=company_id, name=f"Filler {index:03d}", sku=f"F-{index:03d}",
                barcode=f"41{index:07d}", price_cents=200, cost_cents=100, stock_qty=1,
                low_stock_threshold=0, track_stock=True,
            ))
        db.session.commit()

    payload = client.get("/api/products", query_string={"per_page": 50, "active": 1}, headers=headers).get_json()
    assert payload["meta"]["total"] == 211
    assert len(payload["items"]) == 50  # the page is still limited...

    summary = payload["summary"]  # ...but the totals describe the whole catalogue
    assert summary["products"] == 211
    assert summary["tracked"] == 211
    assert summary["stock_cost_cents"] == 10 * 3000 + 210 * 100 == 51000
    assert summary["retail_cents"] == 10 * 5000 + 210 * 200 == 92000
    assert summary["margin_cents"] == 41000
    assert summary["margin_percent"] == 80.4  # 41,000 over the 51,000 stock value
    assert summary["low_stock"] == 0
    assert summary["out_of_stock"] == 0


def test_stock_margin_is_potential_margin_over_stock_value(client, owner):
    """Margin on the shelves is profit over what the stock cost, not over expected sales."""
    headers = owner["headers"]
    make_product(client, headers, name="Margin Mug", sku="MRG-1", barcode="400000009",
                 stock_qty=10, price="15.00", cost="10.00")

    summary = client.get("/api/products", headers=headers).get_json()["summary"]
    assert summary["stock_cost_cents"] == 10000
    assert summary["retail_cents"] == 15000
    assert summary["margin_cents"] == 5000
    # 5,000 / 10,000 = 50% (on cost), not 5,000 / 15,000 = 33.3% (on expected sales).
    assert summary["margin_percent"] == 50.0

    valuation = client.get("/api/reports/low_stock", headers=headers).get_json()["summary"]
    assert valuation["margin_percent"] == 50.0

    mobile = client.get("/api/reports/mobile", headers=headers).get_json()
    assert mobile["stock_value"]["margin_percent"] == 50.0


def test_products_below_cost_are_counted_and_filterable(client, owner):
    """Buying above the selling price shows as a negative potential margin and can be filtered."""
    headers = owner["headers"]
    make_product(client, headers, name="Loss Leader", sku="LOSS-1", barcode="400000010",
                 stock_qty=5, price="8.00", cost="10.00")

    loss_summary = client.get("/api/products", query_string={"active": 1}, headers=headers).get_json()["summary"]
    assert loss_summary["below_cost"] == 1
    assert loss_summary["margin_cents"] == -1000  # 5 x (8.00 - 10.00)

    make_product(client, headers, name="Healthy Item", sku="OK-1", barcode="400000011",
                 stock_qty=5, price="12.00", cost="6.00")
    summary = client.get("/api/products", query_string={"active": 1}, headers=headers).get_json()["summary"]
    assert summary["below_cost"] == 1

    filtered = client.get(
        "/api/products", query_string={"active": 1, "below_cost": 1}, headers=headers
    ).get_json()
    assert [row["name"] for row in filtered["items"]] == ["Loss Leader"]
    assert filtered["summary"]["below_cost"] == 1


def test_below_cost_filter_sees_fifo_layer_cost_after_buying_price_edit(client, owner):
    """Stock received dearer than it sells stays flagged after the price field is edited."""
    headers = owner["headers"]
    product = make_product(client, headers, name="Layer Loss", sku="LAY-1", barcode="400000012",
                           stock_qty=5, price="8.00", cost="10.00")
    # Editing the buying-price field does not revalue stock already on the shelf.
    edited = client.patch(f"/api/products/{product['id']}", json={"cost": "6.00"}, headers=headers)
    assert edited.status_code == 200, edited.get_json()

    summary = client.get("/api/products", query_string={"active": 1}, headers=headers).get_json()["summary"]
    assert summary["below_cost"] == 1
    filtered = client.get(
        "/api/products", query_string={"active": 1, "below_cost": 1}, headers=headers
    ).get_json()
    assert [row["name"] for row in filtered["items"]] == ["Layer Loss"]
    assert filtered["items"][0]["below_cost"] is True
    assert filtered["items"][0]["below_cost_basis"] == "FIFO stock cost"


def test_below_cost_flags_any_remaining_fifo_layer_above_price(client, owner):
    """One dear layer flags the product even when the average FIFO cost and buying price are fine."""
    headers = owner["headers"]
    product = make_product(client, headers, name="Dual Layer", sku="DUAL-1", barcode="400000014",
                           stock_qty=5, price="10.00", cost="12.00")
    received = client.post(
        f"/api/products/{product['id']}/stock",
        json={"mode": "delta", "qty": 5, "reason": "adjustment", "buying_price": "4.00"},
        headers=headers,
    )
    assert received.status_code == 200, received.get_json()

    items = client.get("/api/products", query_string={"active": 1}, headers=headers).get_json()["items"]
    row = next(item for item in items if item["id"] == product["id"])
    # Buying price is now 4.00 and the FIFO average 8.00, but 5 units still sit at 12.00.
    assert row["cost_cents"] == 400
    assert row["fifo_unit_cost_cents"] == 800
    assert row["below_cost"] is True
    assert row["below_cost_basis"] == "FIFO stock cost"

    filtered = client.get(
        "/api/products", query_string={"active": 1, "below_cost": 1}, headers=headers
    ).get_json()
    assert [item["name"] for item in filtered["items"]] == ["Dual Layer"]


def test_fifo_backfill_covers_stock_missing_from_layers(client, owner, app):
    """Stock edited outside FIFO gets a cost layer at its buying price on backfill."""
    headers = owner["headers"]
    product = make_product(client, headers, name="Uncovered Stock", sku="UNC-1", barcode="400000013",
                           stock_qty=2, price="5.00", cost="3.00")
    with app.app_context():
        from app.extensions import db
        from app.models import Product, StockLayer
        from app.services import fifo

        # Simulate legacy drift: 10 units on hand but layers only cover 2.
        row = db.session.get(Product, product["id"])
        row.stock_qty = 10.0
        db.session.commit()

        assert fifo.backfill_company(owner["company"]["id"]) == 1
        layers = StockLayer.query.filter_by(product_id=product["id"]).all()
        assert round(sum(layer.qty_remaining for layer in layers), 3) == 10.0
        assert fifo.stock_value_cents(db.session.get(Product, product["id"])) == 10 * 300


def test_stock_at_cost_uses_fifo_value_not_latest_buying_price(client, owner):
    """Receiving cheaper stock must raise the shelf value, never lower it."""
    headers = owner["headers"]
    product = make_product(client, headers, price="5.00", cost="3.00", stock_qty=1)

    first = client.get("/api/products", query_string={"active": 1}, headers=headers).get_json()["summary"]
    assert first["stock_cost_cents"] == 300
    assert first["retail_cents"] == 500

    received = client.post(
        f"/api/products/{product['id']}/stock",
        json={"mode": "delta", "qty": 5, "reason": "adjustment", "buying_price": "2.00"},
        headers=headers,
    )
    assert received.status_code == 200, received.get_json()
    item = received.get_json()["item"]
    assert item["stock_qty"] == 6
    assert item["cost_cents"] == 200  # latest buying price is now the cheaper one
    detail = client.get(f"/api/products/{product['id']}", headers=headers).get_json()["item"]
    assert detail["stock_value_cents"] == 1 * 300 + 5 * 200

    summary = client.get("/api/products", query_string={"active": 1}, headers=headers).get_json()["summary"]
    assert summary["stock_cost_cents"] == 1300
    assert summary["retail_cents"] == 6 * 500


def test_manual_stock_edit_keeps_fifo_layers_in_step(client, owner, app):
    """Editing On hand in the product form must not leave stock value stale."""
    headers = owner["headers"]
    product = make_product(client, headers, price="5.00", cost="2.00", stock_qty=2)

    raised = client.patch(f"/api/products/{product['id']}", json={"stock_qty": 6}, headers=headers)
    assert raised.status_code == 200, raised.get_json()
    detail = client.get(f"/api/products/{product['id']}", headers=headers).get_json()["item"]
    assert detail["stock_value_cents"] == 6 * 200

    lowered = client.patch(f"/api/products/{product['id']}", json={"stock_qty": 1}, headers=headers)
    assert lowered.status_code == 200, lowered.get_json()
    detail = client.get(f"/api/products/{product['id']}", headers=headers).get_json()["item"]
    assert detail["stock_value_cents"] == 200

    summary = client.get("/api/products", query_string={"active": 1}, headers=headers).get_json()["summary"]
    assert summary["stock_cost_cents"] == 200

    # A legacy product with stock but no layers gets them when the form edits it.
    with app.app_context():
        from app.extensions import db
        from app.models import Product

        legacy = Product(
            company_id=owner["company"]["id"], name="Legacy Line", sku="LEG-1", barcode="400000999",
            price_cents=500, cost_cents=300, stock_qty=3, track_stock=True,
        )
        db.session.add(legacy)
        db.session.commit()
        legacy_id = legacy.id

    edited = client.patch(f"/api/products/{legacy_id}", json={"stock_qty": 5}, headers=headers)
    assert edited.status_code == 200, edited.get_json()
    detail = client.get(f"/api/products/{legacy_id}", headers=headers).get_json()["item"]
    assert detail["stock_value_cents"] == 5 * 300


def test_desktop_and_mobile_stock_figures_agree(client, owner, app):
    """The same workspace must show the same stock figures on every screen."""
    headers = owner["headers"]
    make_product(client, headers, name="Tracked Widget", sku="TRK-1", barcode="500000001",
                 price="5.00", cost="3.00", stock_qty=2)
    # Untracked products keep a stock_qty that is not a real shelf count.
    make_product(client, headers, name="Service Fee", sku="SVC-1", barcode="500000002",
                 price="20.00", cost="10.00", stock_qty=5, track_stock=False)
    with app.app_context():
        from app.extensions import db
        from app.models import Product

        for index in range(25):
            db.session.add(Product(
                company_id=owner["company"]["id"], name=f"Low {index:02d}", sku=f"LOW-{index:02d}",
                price_cents=500, cost_cents=300, stock_qty=1, low_stock_threshold=5, track_stock=True,
            ))
        db.session.commit()

    summary = client.get("/api/products", query_string={"active": 1}, headers=headers).get_json()["summary"]
    mobile = client.get("/api/reports/mobile", headers=headers).get_json()
    dashboard = client.get("/api/reports/dashboard", headers=headers).get_json()
    inventory = client.get("/api/reports/inventory", headers=headers).get_json()

    # Stock value: tracked products only, FIFO valued, identical on every screen.
    # 25 low-stock fillers (1 x $3) + the tracked widget (2 x $3) = $81.00.
    assert summary["tracked"] == mobile["stock_value"]["products"] == len(inventory["rows"]) == 26
    assert summary["stock_cost_cents"] == mobile["stock_value"]["cost_cents"] == 8100
    assert summary["retail_cents"] == mobile["stock_value"]["retail_cents"] == 13500
    assert inventory["summary"]["cost_cents"] == 8100

    # Low stock: the dashboard list is capped for payload size, the count is not.
    assert len(dashboard["low_stock"]) == 20
    assert dashboard["low_stock_count"] == 26
    assert summary["low_stock"] == mobile["stock"]["alerts"] == 26


def test_mobile_and_desktop_average_ticket_round_the_same(client, owner):
    headers = owner["headers"]
    first = make_product(client, headers, name="Odd One", sku="ODD-1", barcode="500000011",
                         price="5.01", cost="2.00", stock_qty=5)
    second = make_product(client, headers, name="Odd Two", sku="ODD-2", barcode="500000012",
                          price="5.02", cost="2.00", stock_qty=5)
    method = bootstrap(client)["payment_methods"][0]
    assert checkout(client, headers, first["id"], method["id"], 501).status_code == 201
    assert checkout(client, headers, second["id"], method["id"], 502).status_code == 201

    dashboard = client.get("/api/reports/dashboard", headers=headers).get_json()
    mobile = client.get("/api/reports/mobile", headers=headers).get_json()
    # 1003 / 2 = 501.5 -> both round to 502 instead of truncating to 501.
    assert dashboard["cards"]["average_ticket_cents"] == 502
    assert mobile["cards"]["average_ticket_cents"] == 502


def test_insights_slow_mover_value_uses_fifo_cost(client, owner):
    headers = owner["headers"]
    product = make_product(client, headers, name="Slow Mover", sku="SLOW-1", barcode="500000021",
                           price="5.00", cost="3.00", stock_qty=1)
    # Add 4 more at a cheaper price: FIFO value is 1x300 + 4x100.
    received = client.post(
        f"/api/products/{product['id']}/stock",
        json={"mode": "delta", "qty": 4, "reason": "adjustment", "buying_price": "1.00"},
        headers=headers,
    )
    assert received.status_code == 200, received.get_json()

    insights = client.get("/api/reports/insights", headers=headers).get_json()
    slow = next(row for row in insights["slow_movers"] if row["id"] == product["id"])
    assert slow["stock_value_cents"] == 1 * 300 + 4 * 100


def test_insights_returns_management_snapshot(client, owner):
    headers = owner["headers"]
    product = make_product(client, headers)
    method = bootstrap(client)["payment_methods"][0]
    checkout(client, headers, product["id"], method["id"], 12000)

    response = client.get("/api/reports/insights", headers=headers)
    assert response.status_code == 200, response.get_json()
    payload = response.get_json()
    for key in ("revenue", "profit_leaders", "slow_movers", "restock", "tips", "layby"):
        assert key in payload
    assert payload["revenue"]["last_30_cents"] == 12000
    assert payload["local_today"] == local_today(None).isoformat()
    assert payload["profit_leaders"][0]["profit_cents"] == 4000


def test_report_pdfs_are_valid_and_include_profit(client, owner):
    headers = owner["headers"]
    product = make_product(client, headers)
    method = bootstrap(client)["payment_methods"][0]
    checkout(client, headers, product["id"], method["id"], 12000)

    params = {"from": (date.today() - timedelta(days=1)).isoformat(),
              "to": (date.today() + timedelta(days=1)).isoformat()}

    summary = client.get("/api/reports/summary.pdf", query_string=params, headers=headers)
    assert summary.status_code == 200, summary.get_json()
    assert summary.mimetype == "application/pdf"
    assert summary.data.startswith(b"%PDF")
    assert len(summary.data) > 3000

    for key in ("sales", "products", "categories", "cashiers", "branches", "payments", "tax", "inventory",
                "low_stock"):
        response = client.get(f"/api/reports/{key}.pdf", query_string=params, headers=headers)
        assert response.status_code == 200, (key, response.get_json())
        assert response.data.startswith(b"%PDF"), key
        assert "attachment" in response.headers["Content-Disposition"]

    # Profit travels with the sales reports in CSV too.
    csv_text = client.get("/api/reports/products.csv", query_string=params, headers=headers).data.decode()
    assert "Profit" in csv_text and "Cost" in csv_text

    # The overview series exposes profit so charts can plot it.
    series = client.get("/api/reports/overview", query_string=params, headers=headers).get_json()["series"]
    assert all("profit_cents" in row and "cost_cents" in row for row in series)


def test_activity_log_pdfs_download_from_the_mobile_tab(client, owner):
    headers = owner["headers"]
    make_product(client, headers)  # leaves an audit entry behind

    params = {"from": (date.today() - timedelta(days=1)).isoformat(),
              "to": (date.today() + timedelta(days=1)).isoformat()}
    response = client.get("/api/activity/export.pdf", query_string=params, headers=headers)
    assert response.status_code == 200, response.get_json()
    assert response.mimetype == "application/pdf"
    assert response.data.startswith(b"%PDF")
    assert len(response.data) > 2000
    assert "attachment" in response.headers["Content-Disposition"]
    assert "activity-" in response.headers["Content-Disposition"]


def test_low_stock_report_and_mobile_snapshot(client, owner):
    headers = owner["headers"]
    product = make_product(client, headers, stock_qty=5, low_stock_threshold=5)
    make_product(client, headers, name="Plenty of nails", sku="NLS-001", barcode="200000002",
                 stock_qty=90, low_stock_threshold=5)

    report = client.get("/api/reports/low_stock", headers=headers)
    assert report.status_code == 200, report.get_json()
    payload = report.get_json()
    assert [column["key"] for column in payload["columns"]][-2:] == ["order_qty", "value"]
    assert [row[0] for row in payload["rows"]] == [product["name"]]
    assert payload["rows"][0][5] == 5  # brings the shelf back to twice its low point
    assert payload["rows"][0][6] == 5 * product["cost_cents"]

    # The stock tab also gets the shelf's worth: cost, expected sales and the margin.
    valuation = payload["summary"]
    inventory = client.get("/api/reports/inventory", headers=headers).get_json()
    assert valuation["products"] == len(inventory["rows"]) == 2
    assert valuation["cost_cents"] == sum(int(row[6]) for row in inventory["rows"])
    assert valuation["retail_cents"] == sum(int(round(row[2] * row[5])) for row in inventory["rows"])
    assert valuation["profit_cents"] == valuation["retail_cents"] - valuation["cost_cents"]
    assert valuation["cost_cents"] == 5 * product["cost_cents"] + 90 * 8000
    assert valuation["margin_percent"] == round(
        valuation["profit_cents"] / valuation["cost_cents"] * 100, 1
    ) == 50.0

    # The report is gated on the inventory module, like the rest of the stock family.
    keys = {entry["key"] for entry in client.get("/api/reports/catalog", headers=headers).get_json()["reports"]}
    assert "low_stock" in keys

    method = bootstrap(client)["payment_methods"][0]
    checkout(client, headers, product["id"], method["id"], product["price_cents"])

    snapshot = client.get("/api/reports/mobile", headers=headers)
    assert snapshot.status_code == 200, snapshot.get_json()
    data = snapshot.get_json()
    cards = data["cards"]
    assert cards["sales_cents"] == product["price_cents"]
    assert cards["profit_cents"] == product["price_cents"] - product["cost_cents"]
    assert cards["transactions"] == 1
    assert data["stock"]["alerts"] == 1
    assert data["stock"]["items"][0]["name"] == product["name"]
    assert data["local_today"] == local_today(None).isoformat()
    assert [row["date"] for row in data["series"]][-1] == local_today(None).isoformat()
    assert data["departments"], "summary needs a department breakdown"
    assert data["branches"], "summary needs a branch breakdown"
    live = client.get("/api/reports/inventory", headers=headers).get_json()["rows"]
    assert data["stock_value"]["products"] == len(live)
    assert data["stock_value"]["cost_cents"] == sum(int(row[6]) for row in live)
    assert data["stock_value"]["retail_cents"] == sum(int(round(row[2] * row[5])) for row in live)
    assert data["stock_value"]["profit_cents"] == (
        data["stock_value"]["retail_cents"] - data["stock_value"]["cost_cents"]
    )
    assert data["stock_value"]["margin_percent"] == 50.0
    download_keys = [item["key"] for item in data["downloads"]]
    assert download_keys[:2] == ["summary", "sales"]
    assert "low_stock" in download_keys

    # The period is the caller's, not "today": asking for a past window returns nothing.
    past = client.get(
        "/api/reports/mobile",
        query_string={"from": "2020-01-01", "to": "2020-01-02"},
        headers=headers,
    ).get_json()
    assert past["cards"]["transactions"] == 0
    assert past["cards"]["sales_cents"] == 0


def test_stock_movement_and_shift_search(client, owner):
    headers = owner["headers"]
    product = make_product(client, headers, name="Cordless Drill", sku="DRL-777")
    client.post(
        f"/api/products/{product['id']}/stock",
        json={"mode": "delta", "qty": 3, "reason": "receive", "reference": "DN-42",
              "note": "Delivery note DN-42", "buying_price": "82.00"},
        headers=headers,
    )

    by_name = client.get("/api/stock-movements", query_string={"q": "Drill"}, headers=headers).get_json()
    assert by_name["items"], by_name
    assert all("Drill" in item["product"] for item in by_name["items"])
    by_reference = client.get("/api/stock-movements", query_string={"q": "DN-42"}, headers=headers).get_json()
    assert by_reference["items"], by_reference
    assert client.get("/api/stock-movements", query_string={"q": "nothing-here"}, headers=headers).get_json()["items"] == []

    opened = client.post("/api/shifts/open", json={"opening_float": "10.00"}, headers=headers)
    assert opened.status_code == 201, opened.get_json()
    shift = client.get("/api/shifts", query_string={"q": "Test Owner"}, headers=headers).get_json()
    assert shift["items"], shift
    assert client.get("/api/shifts", query_string={"q": "no-such-cashier"}, headers=headers).get_json()["items"] == []


def test_fifo_costing_uses_the_oldest_buying_prices(client, owner):
    headers = owner["headers"]
    product = make_product(client, headers, name="FIFO Widget", sku="FIFO-1", barcode="900000001",
                           stock_qty=0, price="20.00", cost="0.00")

    # Two deliveries at different buying prices.
    for qty, price, note in ((10, "5.00", "First delivery"), (10, "7.00", "Second delivery")):
        received = client.post(
            f"/api/products/{product['id']}/stock",
            json={"mode": "delta", "qty": qty, "reason": "receive", "note": note, "buying_price": price},
            headers=headers,
        )
        assert received.status_code == 200, received.get_json()

    method = bootstrap(client)["payment_methods"][0]
    sale = checkout(client, headers, product["id"], method["id"], 24000, qty=12).get_json()["item"]

    # 10 units at 5.00 + 2 units at 7.00 = 64.00 of goods, sold for 240.00.
    assert sale["cost_cents"] == 6400
    assert sale["total_cents"] == 24000
    assert sale["total_cents"] - sale["cost_cents"] == 17600

    stock = client.get(f"/api/products/{product['id']}", headers=headers).get_json()["item"]
    assert stock["stock_qty"] == 8
    # The 8 left are the second layer, so FIFO value is 8 × 7.00.
    assert stock["stock_value_cents"] == 5600

    # Selling stock without a buying price is refused now that FIFO needs it.
    missing_price = client.post(
        f"/api/products/{product['id']}/stock",
        json={"mode": "delta", "qty": 2, "reason": "receive", "note": "No price"},
        headers=headers,
    )
    assert missing_price.status_code == 422
    assert "buying price" in missing_price.get_json()["error"]["message"].lower()


def test_fifo_buying_prices_are_editable_per_layer(client, owner):
    """Every FIFO layer's buying price can be corrected from Inventory."""
    headers = owner["headers"]
    product = make_product(client, headers, name="Masking Tape", sku="FIFO-EDIT",
                           barcode="900000011", stock_qty=0, price="10.00", cost="0.00")
    for qty, price, note in ((10, "5.00", "First delivery"), (10, "7.00", "Second delivery")):
        received = client.post(
            f"/api/products/{product['id']}/stock",
            json={"mode": "delta", "qty": qty, "reason": "receive", "note": note, "buying_price": price},
            headers=headers,
        )
        assert received.status_code == 200, received.get_json()

    listed = client.get(f"/api/products/{product['id']}/layers", headers=headers)
    assert listed.status_code == 200, listed.get_json()
    data = listed.get_json()
    assert len(data["items"]) == 2
    assert data["summary"]["qty_remaining"] == 20
    assert data["summary"]["stock_value_cents"] == 10 * 500 + 10 * 700
    assert data["summary"]["avg_cost_cents"] == 600
    oldest, newest = data["items"]

    # Correct both layers: the oldest was entered ten times too high, the
    # second delivery date and reference are fixed too.
    fixed = client.patch(
        f"/api/products/{product['id']}/layers",
        json={"layers": [
            {"id": oldest["id"], "buying_price": "0.50"},
            {"id": newest["id"], "buying_price": "6.50", "received_at": "2026-01-05", "reference": "Invoice 42"},
        ]},
        headers=headers,
    )
    assert fixed.status_code == 200, fixed.get_json()
    updated = fixed.get_json()
    by_id = {row["id"]: row for row in updated["items"]}
    assert by_id[oldest["id"]]["unit_cost_cents"] == 50
    assert by_id[newest["id"]]["unit_cost_cents"] == 650
    assert by_id[newest["id"]]["reference"] == "Invoice 42"
    assert by_id[newest["id"]]["received_at"].startswith("2026-01-05")
    assert updated["summary"]["stock_value_cents"] == 10 * 50 + 10 * 650

    # The product detail now values stock at the corrected prices.
    detail = client.get(f"/api/products/{product['id']}", headers=headers).get_json()["item"]
    assert detail["stock_value_cents"] == 10 * 50 + 10 * 650

    # The activity log spells out what each price changed from and to.
    feed = client.get("/api/activity", query_string={"entity": "product"}, headers=headers).get_json()
    entry = next(item for item in feed["items"] if item["action"] == "product.fifo_updated")
    changes = entry["meta"]["changes"]
    cost_change = next(change for change in changes
                       if change["label"].startswith("FIFO buying price") and change["before"] == "$5.00")
    assert cost_change["after"] == "$0.50"
    assert "FIFO buying price" in entry["summary"]


def test_fifo_layer_edit_refuses_used_up_layers_and_bad_prices(client, owner):
    headers = owner["headers"]
    product = make_product(client, headers, name="FIFO Guard", sku="FIFO-GRD",
                           barcode="900000012", stock_qty=0, price="20.00", cost="0.00")
    client.post(
        f"/api/products/{product['id']}/stock",
        json={"mode": "delta", "qty": 3, "reason": "receive", "note": "Only batch", "buying_price": "5.00"},
        headers=headers,
    )
    method = bootstrap(client)["payment_methods"][0]
    sold = checkout(client, headers, product["id"], method["id"], 6000, qty=3)
    assert sold.status_code == 201, sold.get_json()

    layers = client.get(f"/api/products/{product['id']}/layers", headers=headers).get_json()
    used = layers["items"][0]
    assert used["editable"] is False

    refused = client.patch(
        f"/api/products/{product['id']}/layers",
        json={"layers": [{"id": used["id"], "buying_price": "0.10"}]},
        headers=headers,
    )
    assert refused.status_code == 422
    assert "re-priced" in refused.get_json()["error"]["message"]

    # A fresh delivery is editable, but negative or nonsense prices are refused.
    restocked = client.post(
        f"/api/products/{product['id']}/stock",
        json={"mode": "delta", "qty": 2, "reason": "receive", "note": "Second batch", "buying_price": "6.00"},
        headers=headers,
    )
    assert restocked.status_code == 200, restocked.get_json()
    fresh = client.get(f"/api/products/{product['id']}/layers", headers=headers).get_json()["items"][-1]
    assert fresh["editable"] is True

    for bad in ("-1.00", "abc"):
        rejected = client.patch(
            f"/api/products/{product['id']}/layers",
            json={"layers": [{"id": fresh["id"], "buying_price": bad}]},
            headers=headers,
        )
        assert rejected.status_code == 422, rejected.get_json()
    unknown = client.patch(
        f"/api/products/{product['id']}/layers",
        json={"layers": [{"id": 999999, "buying_price": "1.00"}]},
        headers=headers,
    )
    assert unknown.status_code == 422


def test_layby_reduces_stock_and_prints_a_statement(client, owner):
    headers = owner["headers"]
    product = make_product(client, headers, name="Layby Sofa", sku="LAY-1", barcode="900000002", stock_qty=6)
    customer = client.post("/api/customers", json={"name": "Tendai Moyo", "phone": "0771234567"},
                           headers=headers).get_json()["item"]
    method = bootstrap(client)["payment_methods"][0]

    created = client.post("/api/laybys", json={
        "customer_id": customer["id"],
        "lines": [{"product_id": product["id"], "qty": 2}],
        "deposit_amount": "50.00",
        "payment_method_id": method["id"],
        "due_date": (date.today() + timedelta(days=30)).isoformat(),
    }, headers=headers)
    assert created.status_code == 201, created.get_json()
    layby = created.get_json()["item"]

    # Reserved goods leave the shelf immediately, exactly like a sale.
    assert client.get(f"/api/products/{product['id']}", headers=headers).get_json()["item"]["stock_qty"] == 4

    statement = client.get(f"/api/laybys/{layby['id']}/statement", headers=headers)
    assert statement.status_code == 200
    assert b"Lay-by" in statement.data

    pdf = client.get(f"/api/laybys/{layby['id']}/statement.pdf", headers=headers)
    assert pdf.status_code == 200, pdf.get_json()
    assert pdf.mimetype == "application/pdf"
    assert pdf.data.startswith(b"%PDF")
    assert "attachment" in pdf.headers["Content-Disposition"]

    cancelled = client.post(f"/api/laybys/{layby['id']}/cancel",
                            json={"reason": "Changed mind", "restock": True}, headers=headers)
    assert cancelled.status_code == 200, cancelled.get_json()
    assert client.get(f"/api/products/{product['id']}", headers=headers).get_json()["item"]["stock_qty"] == 6


def test_layby_completion_uses_fifo_cost_and_keeps_stock(client, owner):
    headers = owner["headers"]
    product = make_product(client, headers, name="Layby TV", sku="LAY-2", barcode="900000003",
                           stock_qty=4, price="100.00", cost="40.00")
    # A second, dearer delivery so FIFO has two layers to draw from.
    client.post(f"/api/products/{product['id']}/stock",
                json={"mode": "delta", "qty": 4, "reason": "receive", "note": "Second batch",
                      "buying_price": "60.00"},
                headers=headers)
    customer = client.post("/api/customers", json={"name": "Rudo Ncube"}, headers=headers).get_json()["item"]
    method = bootstrap(client)["payment_methods"][0]

    layby = client.post("/api/laybys", json={
        "customer_id": customer["id"],
        "lines": [{"product_id": product["id"], "qty": 2}],
        "deposit_amount": "50.00",
        "payment_method_id": method["id"],
        "due_date": (date.today() + timedelta(days=30)).isoformat(),
    }, headers=headers).get_json()["item"]
    assert client.get(f"/api/products/{product['id']}", headers=headers).get_json()["item"]["stock_qty"] == 6

    balance = layby["balance_cents"]
    paid = client.post(f"/api/laybys/{layby['id']}/payments",
                       json={"amount": f"{balance / 100:.2f}", "payment_method_id": method["id"]},
                       headers=headers)
    assert paid.status_code == 200, paid.get_json()

    # Paying the balance settles the lay-by automatically.
    settled = client.get(f"/api/laybys/{layby['id']}", headers=headers).get_json()["item"]
    assert settled["status"] == "completed"
    sale = client.get(f"/api/sales/{settled['sale_id']}", headers=headers).get_json()["item"]
    # Two units come from the oldest layer (4 units bought at 40.00 each).
    assert sale["cost_cents"] == 2 * 4000
    # Completing the lay-by must not take the goods out of stock a second time.
    assert client.get(f"/api/products/{product['id']}", headers=headers).get_json()["item"]["stock_qty"] == 6


def test_activity_log_lists_workspace_actions(client, owner):
    headers = owner["headers"]
    product = make_product(client, headers)
    method = bootstrap(client)["payment_methods"][0]
    checkout(client, headers, product["id"], method["id"], product["price_cents"])

    feed = client.get("/api/activity", headers=headers)
    assert feed.status_code == 200, feed.get_json()
    payload = feed.get_json()
    actions = {item["action"] for item in payload["items"]}
    assert "sale.completed" in actions
    assert any(item["action"] == "product.created" for item in payload["items"])
    assert payload["meta"]["total"] >= 2
    assert all(item["actor"] for item in payload["items"])

    filtered = client.get("/api/activity", query_string={"area": "sale"}, headers=headers).get_json()
    assert {item["action"] for item in filtered["items"]} == {"sale.completed"}

    facets = client.get("/api/activity/facets", headers=headers)
    assert facets.status_code == 200, facets.get_json()
    assert "sale" in {area["key"] for area in facets.get_json()["areas"]}


def test_product_update_records_the_before_and_after_values(client, owner):
    """The audit entry must say what each field was, not just that it changed."""
    headers = owner["headers"]
    product = make_product(client, headers, name="Masking Tape", price="3.20", cost="2.00", stock_qty=100)
    category = client.post("/api/categories", json={"name": "Stationery"}, headers=headers).get_json()["item"]

    updated = client.patch(
        f"/api/products/{product['id']}",
        json={"name": "Masking Tape 4.8x15m", "price": "4.00", "stock_qty": 90, "category_id": category["id"]},
        headers=headers,
    )
    assert updated.status_code == 200, updated.get_json()

    feed = client.get("/api/activity", query_string={"entity": "product"}, headers=headers).get_json()
    entry = next(item for item in feed["items"] if item["action"] == "product.updated")
    changes = {change["field"]: change for change in entry["meta"]["changes"]}

    assert changes["price_cents"]["before"] == "$3.20"
    assert changes["price_cents"]["after"] == "$4.00"
    assert changes["price_cents"]["before_raw"] == 320
    assert changes["price_cents"]["after_raw"] == 400
    assert changes["name"] == {
        "field": "name", "label": "Name",
        "before": "Masking Tape", "after": "Masking Tape 4.8x15m",
        "before_raw": "Masking Tape", "after_raw": "Masking Tape 4.8x15m",
    }
    assert changes["stock_qty"]["before"] == "100"
    assert changes["stock_qty"]["after"] == "90"
    assert changes["category_id"]["before"] == "Uncategorised"
    assert changes["category_id"]["after"] == "Stationery"
    # Untouched fields never appear in the diff.
    assert "cost_cents" not in changes
    assert "barcode" not in changes
    # The summary on the row itself carries the same "from → to" facts.
    assert "Selling price $3.20 → $4.00" in entry["summary"]
    assert "On hand 100 → 90" in entry["summary"]


def test_stock_adjustment_records_price_changes(client, owner):
    """Receiving stock can reprice a product; the log must show both values."""
    headers = owner["headers"]
    product = make_product(client, headers, price="120.00", cost="80.00", stock_qty=5)

    moved = client.post(
        f"/api/products/{product['id']}/stock",
        json={"mode": "delta", "qty": 4, "reason": "receive", "note": "New shipment",
              "buying_price": "85.00", "selling_price": "129.99"},
        headers=headers,
    )
    assert moved.status_code == 200, moved.get_json()

    feed = client.get("/api/activity", query_string={"entity": "product"}, headers=headers).get_json()
    entry = next(item for item in feed["items"] if item["action"] == "stock.adjusted")
    changes = {change["field"]: change for change in entry["meta"]["changes"]}
    assert changes["price_cents"]["before"] == "$120.00"
    assert changes["price_cents"]["after"] == "$129.99"
    assert changes["cost_cents"]["before"] == "$80.00"
    assert changes["cost_cents"]["after"] == "$85.00"
    assert changes["stock_qty"]["before"] == "5"
    assert changes["stock_qty"]["after"] == "9"
    assert entry["meta"]["delta"] == 4
    assert "Selling price $120.00 → $129.99" in entry["summary"]


def test_category_update_is_logged_with_changes(client, owner):
    """Editing a category used to leave no audit trail at all."""
    headers = owner["headers"]
    category = client.post(
        "/api/categories", json={"name": "Bakery", "color": "#f59e0b"}, headers=headers,
    ).get_json()["item"]

    response = client.patch(
        f"/api/categories/{category['id']}",
        json={"name": "Fresh Bakery", "color": "#ef4444"},
        headers=headers,
    )
    assert response.status_code == 200, response.get_json()

    feed = client.get("/api/activity", query_string={"entity": "category"}, headers=headers).get_json()
    entry = next(item for item in feed["items"] if item["action"] == "category.updated")
    changes = {change["field"]: change for change in entry["meta"]["changes"]}
    assert changes["name"]["before"] == "Bakery"
    assert changes["name"]["after"] == "Fresh Bakery"
    assert changes["color"]["before"] == "#f59e0b"
    assert changes["color"]["after"] == "#ef4444"
    assert "Name Bakery → Fresh Bakery" in entry["summary"]
    assert "Colour #f59e0b → #ef4444" in entry["summary"]


def test_long_change_lists_are_trimmed_without_cutting_a_value():
    from app.services import changelog

    changes = [
        {"field": f"f{i}", "label": f"Field {i}", "before": "a" * 20, "after": "b" * 20}
        for i in range(30)
    ]
    summary = changelog.summarize(changes, prefix="Updated Drill")
    assert summary.startswith("Updated Drill — Field 0 ")
    assert summary.endswith(" more)")
    assert len(summary) <= 240
    # The cut lands between entries: every part shown is a complete pair.
    body, _, tail = summary.partition(" (+")
    entries = body.split(" — ", 1)[1].split(", ")
    assert entries, "at least one change survives the trim"
    for entry in entries:
        left, arrow, right = entry.partition(" → ")
        assert arrow and right == "b" * 20, entry
        assert left.startswith("Field ") and left.endswith(" " + "a" * 20), entry
    assert tail == f"{30 - len(entries)} more)"


def test_category_sets_the_product_tile_and_products_can_override(client, owner):
    """Categories own the tile look; products inherit it unless they say otherwise."""
    headers = owner["headers"]
    created = client.post(
        "/api/categories",
        json={"name": "Bakery", "color": "#f59e0b", "icon": "bread"},
        headers=headers,
    )
    assert created.status_code == 201, created.get_json()
    category = created.get_json()["item"]
    assert category["icon"] == "bread"

    inherited = make_product(client, headers, name="Sourdough", sku="SD-1", barcode="290000001", category_id=category["id"])
    assert inherited["icon"] == "bread"
    assert inherited["color"] == "#f59e0b"

    overridden = make_product(
        client, headers, name="Croissant", sku="CR-1", barcode="290000002",
        category_id=category["id"], icon="cake", color="#ef4444",
    )
    assert overridden["icon"] == "cake"
    assert overridden["color"] == "#ef4444"

    # Re-filing a plain product into a category adopts that category's tile.
    loose = make_product(client, headers, name="Plain Bun", sku="PB-1", barcode="290000003")
    assert loose["icon"] == "box"
    moved = client.patch(
        f"/api/products/{loose['id']}",
        json={"category_id": category["id"]},
        headers=headers,
    )
    assert moved.status_code == 200, moved.get_json()
    assert moved.get_json()["item"]["icon"] == "bread"
    assert moved.get_json()["item"]["color"] == "#f59e0b"

    # Renaming a category keeps its icon, and a later product picks the new one up.
    renamed = client.patch(
        f"/api/categories/{category['id']}",
        json={"icon": "cake"},
        headers=headers,
    )
    assert renamed.status_code == 200, renamed.get_json()
    assert renamed.get_json()["item"]["icon"] == "cake"
    newer = make_product(client, headers, name="Éclair", sku="EC-1", barcode="290000004", category_id=category["id"])
    assert newer["icon"] == "cake"

    # Changing a category's tile re-skins inherited products but not custom ones.
    restyled = client.patch(
        f"/api/categories/{category['id']}",
        json={"icon": "kettle", "color": "#0ea5e9"},
        headers=headers,
    )
    assert restyled.status_code == 200, restyled.get_json()
    inheriting = client.get(f"/api/products/{inherited['id']}", headers=headers).get_json()["item"]
    assert (inheriting["icon"], inheriting["color"]) == ("kettle", "#0ea5e9")
    custom = client.get(f"/api/products/{overridden['id']}", headers=headers).get_json()["item"]
    assert (custom["icon"], custom["color"]) == ("cake", "#ef4444")


def test_summary_pdf_breaks_down_by_branch_and_department(client, owner):
    headers = owner["headers"]
    product = make_product(client, headers)
    method = bootstrap(client)["payment_methods"][0]
    checkout(client, headers, product["id"], method["id"], product["price_cents"])

    params = {"from": (date.today() - timedelta(days=1)).isoformat(),
              "to": (date.today() + timedelta(days=1)).isoformat()}
    response = client.get("/api/reports/summary.pdf", query_string=params, headers=headers)
    assert response.status_code == 200, response.get_json()
    assert response.data.startswith(b"%PDF")

    try:
        import pymupdf
    except ImportError:  # pragma: no cover - optional dependency
        return
    with pymupdf.open(stream=response.data, filetype="pdf") as doc:
        text = "\n".join(page.get_text() for page in doc)
    assert "Sales by branch" in text
    assert "Sales by department" in text
    assert "Top 3 products" in text
    assert "Watchlist" in text
    assert "How this period compares" in text
    # A summary aggregates: no day-on-day ledger table in here.
    assert "SHARE" in text.upper()
    assert "DATE" not in text.upper()


def test_receipt_lookup_and_void_restock(client, owner):
    headers = owner["headers"]
    product = make_product(client, headers, stock_qty=4)
    method = bootstrap(client)["payment_methods"][0]
    sale = checkout(client, headers, product["id"], method["id"], 12000).get_json()["item"]

    lookup = client.post("/api/sales/lookup-receipt", json={"number": sale["number"]}, headers=headers)
    assert lookup.status_code == 200, lookup.get_json()
    assert lookup.get_json()["item"]["id"] == sale["id"]

    voided = client.post(f"/api/sales/{sale['id']}/void", json={"reason": "Scanned twice"}, headers=headers)
    assert voided.status_code == 200, voided.get_json()
    assert client.get(f"/api/products/{product['id']}", headers=headers).get_json()["item"]["stock_qty"] == 4


def test_timezone_helpers_use_harare(app):
    with app.app_context():
        start, end = local_day_bounds(None)
        assert (end - start) > timedelta(hours=23)
        assert to_local(start, None).hour == 0
        assert to_local(end, None).date() == to_local(start, None).date()
        # 12:00 UTC is 14:00 in Harare (CAT, UTC+2).
        assert to_local(datetime(2024, 1, 15, 12, 0), None).hour == 14
        assert to_local(datetime(2024, 1, 15, 22, 30), None).date() == datetime(2024, 1, 16).date()


def test_cashier_role_keeps_only_till_sales_laybys_drawer_and_activity(client, owner):
    """Cashiers see Dashboard, Point of sale, Sales, Lay-bys, Cash drawer, Activity log."""
    headers = owner["headers"]
    roles = client.get("/api/company/roles", headers=headers).get_json()["items"]
    cashier_role = next(role for role in roles if role["name"] == "Cashier")
    assert set(cashier_role["permissions"]) == {"pos.sell", "shifts.manage", "audit.view"}

    created = client.post(
        "/api/company/users",
        json={
            "full_name": "Till Tabs",
            "email": "till-tabs@test.dev",
            "password": "Password!1",
            "role_id": cashier_role["id"],
        },
        headers=headers,
    )
    assert created.status_code == 201, created.get_json()

    # Set up the sale as the owner, then switch the client session to the cashier.
    product = make_product(client, headers, name="Till Bread", sku="TILL-1", barcode="900000031")
    method = bootstrap(client)["payment_methods"][0]

    cashier = login(client, "till-tabs@test.dev", "Password!1")
    changed = client.post("/api/auth/password", json={"new_password": "TillTabs!9"}, headers=cashier)
    assert changed.status_code == 200, changed.get_json()

    session = client.get("/api/auth/session", headers=cashier).get_json()
    perms = set(session["user"]["permissions"])
    assert {"pos.sell", "shifts.manage", "audit.view"} <= perms
    for closed in ("products.manage", "inventory.manage", "customers.manage", "reports.view",
                   "accounting.view", "settings.manage", "users.manage"):
        assert closed not in perms

    # The tabs cashiers keep all answer: till, sales, lay-bys, cash drawer, activity log.
    sold = checkout(client, cashier, product["id"], method["id"], 12000)
    assert sold.status_code == 201, sold.get_json()
    assert client.get("/api/sales", headers=cashier).status_code == 200
    assert client.get("/api/shifts", headers=cashier).status_code == 200
    assert client.get("/api/activity", headers=cashier).status_code == 200

    # Every other tab stays shut; the till can still add a customer without Customers access.
    assert client.get("/api/reports/overview", headers=cashier).status_code == 403
    assert client.get("/api/company/settings", headers=cashier).status_code == 403
    assert client.post("/api/products", json={"name": "Nope", "price": "1.00"}, headers=cashier).status_code == 403
    added = client.post("/api/customers", json={"name": "Till Customer", "phone": "0771000111"}, headers=cashier)
    assert added.status_code == 201, added.get_json()


def test_cashier_role_sync_strips_extra_tabs_on_existing_workspaces(client, owner, app):
    """Boot sync brings an existing Cashier role back to the restricted tab set."""
    from app.extensions import db
    from app.models import Company, Role
    from app.services.provisioning import sync_cashier_role

    company_id = owner["company"]["id"]
    with app.app_context():
        role = Role.query.filter_by(company_id=company_id, name="Cashier").first()
        role.permissions = ["pos.sell", "customers.manage", "shifts.manage", "reports.view", "sales.refund"]
        db.session.commit()
        company = db.session.get(Company, company_id)
        assert sync_cashier_role(company) is True
        db.session.commit()
        assert set(role.permissions) == {"pos.sell", "shifts.manage", "audit.view", "sales.refund"}
        assert sync_cashier_role(company) is False
