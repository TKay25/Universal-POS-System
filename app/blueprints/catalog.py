"""Products, categories, stock and customers."""

from __future__ import annotations

import csv
import io
import re
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from flask import Blueprint, jsonify, request

from app.blueprints.helpers import get_scoped
from app.extensions import db
from app.models import (
    Category,
    CustomField,
    Customer,
    Department,
    Product,
    Sale,
    SaleItem,
    StockLayer,
    StockMovement,
    Supplier,
    TaxRate,
)
from app.security import (
    audit,
    bad_request,
    company_required,
    current_company,
    current_user,
    login_required,
    module_required,
    not_found,
    permission_required,
)
from app.services import changelog
from app.services.timezones import to_local
from app.utils import csv_response, format_money, paginate, parse_date, search_arg, to_cents, utcnow, validate

bp = Blueprint("catalog", __name__, url_prefix="/api")


# --------------------------------------------------------------------------- #
# Audit snapshots
# --------------------------------------------------------------------------- #
def _money_display(company):
    currency = (company.settings or {}).get("currency") or {}
    symbol = str(currency.get("symbol") or "")
    decimals = int(currency.get("decimals") or 2)

    def show(value) -> str:
        return format_money(int(value or 0), symbol, decimals)

    return show


def _name_of(model, value, *, blank: str = "None") -> str:
    """Resolve a foreign key to the name shown in the change list."""
    if not value:
        return blank
    row = db.session.get(model, value)
    return row.name if row is not None else f"#{value}"


def _product_snapshot(product, company) -> dict:
    """Every editable product field, labelled the way the product form reads."""
    money = _money_display(company)
    return {
        "name": changelog.snapshot_field("Name", product.name or ""),
        "sku": changelog.snapshot_field("SKU", product.sku or ""),
        "barcode": changelog.snapshot_field("Barcode", product.barcode or ""),
        "description": changelog.snapshot_field("Description", product.description or ""),
        "category_id": changelog.snapshot_field(
            "Category", product.category_id, _name_of(Category, product.category_id, blank="Uncategorised"),
        ),
        "department_id": changelog.snapshot_field(
            "Department", product.department_id, _name_of(Department, product.department_id, blank="No department"),
        ),
        "tax_rate_id": changelog.snapshot_field(
            "Tax rate", product.tax_rate_id, _name_of(TaxRate, product.tax_rate_id, blank="No tax"),
        ),
        "price_cents": changelog.snapshot_field("Selling price", int(product.price_cents or 0), money(product.price_cents)),
        "cost_cents": changelog.snapshot_field("Buying price", int(product.cost_cents or 0), money(product.cost_cents)),
        "unit": changelog.snapshot_field("Unit", product.unit or ""),
        "track_stock": changelog.snapshot_field("Track stock", bool(product.track_stock)),
        "stock_qty": changelog.snapshot_field("On hand", round(float(product.stock_qty or 0), 3)),
        "low_stock_threshold": changelog.snapshot_field("Low stock at", int(product.low_stock_threshold or 0)),
        "color": changelog.snapshot_field("Tile colour", product.color or ""),
        "icon": changelog.snapshot_field("Tile icon", product.icon or ""),
        "emoji": changelog.snapshot_field("Emoji", product.emoji or ""),
        "image": changelog.snapshot_field("Image", product.image or ""),
        "is_active": changelog.snapshot_field("Active", bool(product.is_active)),
        "is_featured": changelog.snapshot_field("Featured on the till", bool(product.is_featured)),
        "custom_fields": changelog.snapshot_field("Custom fields", product.custom_fields or {}),
    }


def _category_snapshot(category) -> dict:
    return {
        "name": changelog.snapshot_field("Name", category.name or ""),
        "color": changelog.snapshot_field("Colour", category.color or ""),
        "icon": changelog.snapshot_field("Icon", category.icon or ""),
        "sort_order": changelog.snapshot_field("Sort order", int(category.sort_order or 0)),
        "is_active": changelog.snapshot_field("Active", bool(category.is_active)),
        "department_id": changelog.snapshot_field(
            "Department", category.department_id, _name_of(Department, category.department_id, blank="No department"),
        ),
    }


def _department_snapshot(department) -> dict:
    return {
        "name": changelog.snapshot_field("Name", department.name or ""),
        "description": changelog.snapshot_field("Description", department.description or ""),
        "color": changelog.snapshot_field("Colour", department.color or ""),
        "icon": changelog.snapshot_field("Icon", department.icon or ""),
        "sort_order": changelog.snapshot_field("Sort order", int(department.sort_order or 0)),
        "is_active": changelog.snapshot_field("Active", bool(department.is_active)),
    }


def _customer_snapshot(customer, company) -> dict:
    money = _money_display(company)
    return {
        "name": changelog.snapshot_field("Name", customer.name or ""),
        "email": changelog.snapshot_field("Email", customer.email or ""),
        "phone": changelog.snapshot_field("Phone", customer.phone or ""),
        "address": changelog.snapshot_field("Address", customer.address or ""),
        "tax_number": changelog.snapshot_field("Tax number", customer.tax_number or ""),
        "notes": changelog.snapshot_field("Notes", customer.notes or ""),
        "credit_limit_cents": changelog.snapshot_field(
            "Credit limit", int(customer.credit_limit_cents or 0), money(customer.credit_limit_cents),
        ),
        "is_active": changelog.snapshot_field("Active", bool(customer.is_active)),
        "custom_fields": changelog.snapshot_field("Custom fields", customer.custom_fields or {}),
    }


def _audit_changes(action: str, *, entity: str, entity_id, before: dict, after: dict,
                   prefix: str, extra_meta: dict | None = None) -> list[dict]:
    """Write one audit row whose summary and meta spell out every changed field."""
    changes = changelog.diff(before, after)
    meta = dict(extra_meta or {})
    if changes:
        meta["changes"] = changes
    audit(action, entity=entity, entity_id=entity_id,
          summary=changelog.summarize(changes, prefix=prefix), meta=meta, commit=True)
    return changes


def _custom_field_map(company, entity: str) -> dict[str, CustomField]:
    rows = CustomField.query.filter_by(company_id=company.id, entity=entity).all()
    return {row.key: row for row in rows}


def _validate_custom_values(company, entity: str, values) -> dict:
    if not isinstance(values, dict):
        return {}
    definitions = _custom_field_map(company, entity)
    clean: dict = {}
    errors: dict[str, str] = {}
    for key, definition in definitions.items():
        raw = values.get(key)
        if raw in (None, ""):
            if definition.required:
                errors[f"custom_fields.{key}"] = f"{definition.label} is required."
            continue
        if definition.type == "number":
            try:
                clean[key] = float(raw)
            except (TypeError, ValueError):
                errors[f"custom_fields.{key}"] = f"{definition.label} must be a number."
        elif definition.type == "bool":
            clean[key] = bool(raw)
        elif definition.type == "select":
            if str(raw) not in (definition.options or []):
                errors[f"custom_fields.{key}"] = f"{definition.label} has an invalid option."
            else:
                clean[key] = str(raw)
        else:
            clean[key] = str(raw)[:500]
    if errors:
        raise bad_request("Please review the highlighted fields.", errors)
    return clean


# --------------------------------------------------------------------------- #
# Categories
# --------------------------------------------------------------------------- #
@bp.get("/categories")
@login_required
@company_required
def list_categories():
    company = current_company()
    rows = Category.query.filter_by(company_id=company.id).order_by(Category.sort_order, Category.name).all()
    departments = Department.query.filter_by(company_id=company.id).order_by(Department.sort_order).all()
    return jsonify({"items": [c.to_dict() for c in rows], "departments": [d.to_dict() for d in departments]})


@bp.post("/categories")
@login_required
@company_required
@permission_required("products.manage")
def create_category():
    company = current_company()
    payload = validate(
        request.get_json(silent=True) or {},
        {
            "name": {"type": "str", "required": True, "max_len": 80, "label": "Category name"},
            "color": {"type": "str", "default": "#5b5bd6", "max_len": 20},
            "icon": {"type": "str", "default": "tag", "max_len": 40},
            "sort_order": {"type": "int", "default": 100, "min": 0, "max": 9999},
            "department_id": {"type": "int", "default": None},
        },
    )
    if payload.get("department_id"):
        get_scoped(Department, payload["department_id"], company.id)
    category = Category(company_id=company.id, **payload)
    db.session.add(category)
    db.session.commit()
    audit("category.created", entity="category", entity_id=category.id,
          summary=f"Created category {category.name}", commit=True)
    return jsonify({"item": category.to_dict()}), 201


@bp.patch("/categories/<int:category_id>")
@login_required
@company_required
@permission_required("products.manage")
def update_category(category_id: int):
    company = current_company()
    category = get_scoped(Category, category_id, company.id)
    before = _category_snapshot(category)
    old_icon, old_color = category.icon, category.color
    payload = validate(
        request.get_json(silent=True) or {},
        {
            "name": {"type": "str", "max_len": 80},
            "color": {"type": "str", "max_len": 20},
            "icon": {"type": "str", "max_len": 40},
            "sort_order": {"type": "int", "min": 0, "max": 9999},
            "is_active": {"type": "bool"},
            "department_id": {"type": "int", "default": None, "allow_blank": True},
        },
    )
    if payload.get("department_id"):
        get_scoped(Department, payload["department_id"], company.id)
    if "department_id" in payload and payload["department_id"] is None:
        category.department_id = None
        payload.pop("department_id")
    for key, value in payload.items():
        setattr(category, key, value)
    db.session.commit()
    # Products that still wear the category's previous look follow the new one;
    # products with their own tile keep it.
    if (category.icon, category.color) != (old_icon, old_color) and old_icon and old_color:
        Product.query.filter_by(
            company_id=company.id, category_id=category.id, icon=old_icon, color=old_color,
        ).update({"icon": category.icon, "color": category.color}, synchronize_session=False)
        db.session.commit()
    _audit_changes(
        "category.updated", entity="category", entity_id=category.id,
        before=before, after=_category_snapshot(category),
        prefix=f"Updated category {category.name}",
    )
    return jsonify({"item": category.to_dict()})


@bp.delete("/categories/<int:category_id>")
@login_required
@company_required
@permission_required("products.manage")
def delete_category(category_id: int):
    company = current_company()
    category = get_scoped(Category, category_id, company.id)
    Product.query.filter_by(company_id=company.id, category_id=category.id).update({"category_id": None})
    db.session.delete(category)
    db.session.commit()
    audit("category.deleted", entity="category", entity_id=category_id,
          summary=f"Deleted category {category.name}", commit=True)
    return jsonify({"ok": True})


# --------------------------------------------------------------------------- #
# Departments
# --------------------------------------------------------------------------- #
@bp.get("/departments")
@login_required
@company_required
def list_departments():
    company = current_company()
    rows = Department.query.filter_by(company_id=company.id).order_by(Department.sort_order, Department.name).all()
    return jsonify({"items": [row.to_dict() for row in rows]})


@bp.post("/departments")
@login_required
@company_required
@permission_required("products.manage")
def create_department():
    company = current_company()
    if not company.module_enabled("departments"):
        raise bad_request("Enable the Departments module in settings first.")
    payload = validate(
        request.get_json(silent=True) or {},
        {
            "name": {"type": "str", "required": True, "max_len": 90, "label": "Department name"},
            "description": {"type": "str", "default": "", "max_len": 240},
            "color": {"type": "str", "default": "#5b5bd6", "max_len": 20},
            "icon": {"type": "str", "default": "layers", "max_len": 40},
            "sort_order": {"type": "int", "default": 100, "min": 0, "max": 9999},
            "is_active": {"type": "bool", "default": True},
        },
    )
    if Department.query.filter_by(company_id=company.id, name=payload["name"]).first():
        raise bad_request("A department with that name already exists.", {"name": "Name already used."})
    department = Department(company_id=company.id, **payload)
    db.session.add(department)
    db.session.commit()
    audit("department.created", entity="department", entity_id=department.id,
          summary=f"Created department {department.name}", commit=True)
    return jsonify({"item": department.to_dict()}), 201


@bp.patch("/departments/<int:department_id>")
@login_required
@company_required
@permission_required("products.manage")
def update_department(department_id: int):
    company = current_company()
    department = get_scoped(Department, department_id, company.id)
    before = _department_snapshot(department)
    payload = validate(
        request.get_json(silent=True) or {},
        {
            "name": {"type": "str", "max_len": 90},
            "description": {"type": "str", "max_len": 240},
            "color": {"type": "str", "max_len": 20},
            "icon": {"type": "str", "max_len": 40},
            "sort_order": {"type": "int", "min": 0, "max": 9999},
            "is_active": {"type": "bool"},
        },
    )
    for key, value in payload.items():
        setattr(department, key, value)
    db.session.commit()
    _audit_changes(
        "department.updated", entity="department", entity_id=department.id,
        before=before, after=_department_snapshot(department),
        prefix=f"Updated department {department.name}",
    )
    return jsonify({"item": department.to_dict()})


@bp.delete("/departments/<int:department_id>")
@login_required
@company_required
@permission_required("products.manage")
def delete_department(department_id: int):
    company = current_company()
    department = get_scoped(Department, department_id, company.id)
    Category.query.filter_by(company_id=company.id, department_id=department.id).update({"department_id": None})
    Product.query.filter_by(company_id=company.id, department_id=department.id).update({"department_id": None})
    name = department.name
    db.session.delete(department)
    db.session.commit()
    audit("department.deleted", entity="department", entity_id=department_id,
          summary=f"Deleted department {name}", commit=True)
    return jsonify({"ok": True})


# --------------------------------------------------------------------------- #
# Products
# --------------------------------------------------------------------------- #
def _fifo_layer_costs(company_id: int) -> dict[int, dict]:
    """FIFO cost detail for stock on hand: quantity, value, average and dearest layer cost."""
    rows = db.session.execute(
        db.select(
            StockLayer.product_id,
            db.func.coalesce(db.func.sum(StockLayer.qty_remaining), 0),
            db.func.coalesce(db.func.sum(StockLayer.qty_remaining * StockLayer.unit_cost_cents), 0),
            db.func.coalesce(db.func.max(StockLayer.unit_cost_cents), 0),
        )
        .where(StockLayer.company_id == company_id, StockLayer.qty_remaining > 0)
        .group_by(StockLayer.product_id)
    ).all()
    layers: dict[int, dict] = {}
    for product_id, qty, value, top_cost in rows:
        qty = float(qty or 0)
        if qty <= 0:
            continue
        layers[product_id] = {
            "qty": qty,
            "value_cents": int(round(float(value or 0))),
            "avg_cost_cents": float(value or 0) / qty,
            "top_cost_cents": int(top_cost or 0),
        }
    return layers


def _below_cost_basis(product_id: int, cost: int, price: int, layers: dict[int, dict]) -> str:
    """Why a product is priced below cost, or "" when it is not.

    Every cost basis the system uses is checked: the product's buying-price
    field and the FIFO stock layers. Any remaining layer dearer than the
    selling price counts, because FIFO sells those units at that cost.
    """
    if int(cost or 0) > int(price or 0):
        return "buying price"
    layer = layers.get(product_id)
    if layer and layer["top_cost_cents"] > int(price or 0):
        return "FIFO stock cost"
    return ""


def _catalog_summary(company, query) -> dict:
    """Workspace-wide stock totals for the filtered catalogue.

    Computed over every matching product rather than the page in hand, so a
    catalogue larger than one page still shows the real stock-at-cost and
    retail value. "Stock at cost" uses the FIFO layer value (falling back to
    quantity x buying price), the same definition as the Stock value column
    and the inventory reports.
    """
    rows = query.with_entities(
        Product.id,
        Product.track_stock,
        Product.stock_qty,
        Product.cost_cents,
        Product.price_cents,
        Product.low_stock_threshold,
    ).all()
    from app.services import fifo

    values = fifo.value_map(company.id)
    layers = _fifo_layer_costs(company.id)
    tracked = stock_cost = retail = low = out = below_cost = 0
    for product_id, track, qty, cost, price, threshold in rows:
        cost = int(cost or 0)
        price = int(price or 0)
        if _below_cost_basis(product_id, cost, price, layers):
            below_cost += 1
        if not track:
            continue
        tracked += 1
        qty = float(qty or 0)
        cost_value = values.get(product_id)
        if cost_value is None:
            cost_value = int(round(qty * int(cost or 0)))
        stock_cost += cost_value
        retail += int(round(max(0.0, qty) * int(price or 0)))
        if qty <= int(threshold or 0):
            low += 1
        if qty <= 0:
            out += 1
    margin = retail - stock_cost
    return {
        "products": len(rows),
        "tracked": tracked,
        "stock_cost_cents": stock_cost,
        "retail_cents": retail,
        "margin_cents": margin,
        # Potential margin as a return on what the stock cost (not on expected sales).
        "margin_percent": round(margin / stock_cost * 100, 1) if stock_cost else 0,
        "low_stock": low,
        "out_of_stock": out,
        "below_cost": below_cost,
    }


@bp.get("/products")
@login_required
@company_required
def list_products():
    company = current_company()
    query = Product.query.filter_by(company_id=company.id)
    term = search_arg()
    if term:
        like = f"%{term}%"
        query = query.filter(
            db.or_(Product.name.ilike(like), Product.sku.ilike(like), Product.barcode.ilike(like))
        )
    category_id = request.args.get("category_id", type=int)
    if category_id:
        query = query.filter(Product.category_id == category_id)
    department_id = request.args.get("department_id", type=int)
    if department_id:
        query = query.filter(
            db.or_(
                Product.department_id == department_id,
                Product.category_id.in_(
                    db.select(Category.id).where(Category.department_id == department_id)
                ),
            )
        )
    if request.args.get("low_stock") == "1":
        query = query.filter(Product.track_stock.is_(True), Product.stock_qty <= Product.low_stock_threshold)
    if request.args.get("below_cost") == "1":
        # Buying price (or FIFO stock cost) above the selling price: these lose money.
        layers = _fifo_layer_costs(company.id)
        below_ids = [
            row[0]
            for row in query.with_entities(Product.id, Product.cost_cents, Product.price_cents).all()
            if _below_cost_basis(row[0], int(row[1] or 0), int(row[2] or 0), layers)
        ]
        query = query.filter(Product.id.in_(below_ids))
    if request.args.get("active") != "all":
        query = query.filter(Product.is_active.is_(True))

    summary = _catalog_summary(company, query)
    items, meta = paginate(query.order_by(Product.name), default_per_page=50)
    from app.services import fifo

    values = fifo.value_map(company.id, [p.id for p in items])
    layers = _fifo_layer_costs(company.id)
    payload = []
    for product in items:
        data = product.to_dict()
        # FIFO value first; fall back to the buying price until layers exist.
        data["stock_value_cents"] = values.get(
            product.id,
            int(round(float(product.stock_qty or 0) * int(product.cost_cents or 0))),
        )
        basis = _below_cost_basis(product.id, product.cost_cents, product.price_cents, layers)
        layer = layers.get(product.id)
        data["below_cost"] = bool(basis)
        data["below_cost_basis"] = basis
        data["fifo_unit_cost_cents"] = int(round(layer["avg_cost_cents"])) if layer else None
        payload.append(data)
    return jsonify(
        {
            "items": payload,
            "meta": meta,
            "summary": summary,
            "custom_fields": [f.to_dict() for f in _custom_field_map(company, "product").values()],
        }
    )


@bp.get("/products/lookup")
@login_required
@company_required
def lookup_product():
    company = current_company()
    code = (request.args.get("code") or "").strip()
    if not code:
        raise bad_request("Provide a barcode or SKU to look up.")
    product = Product.query.filter(
        Product.company_id == company.id,
        db.or_(Product.barcode == code, Product.sku == code),
    ).first()
    if product is None:
        not_found("No product matches that code.")
    return jsonify({"item": product.to_dict()})


def _product_payload(company, *, partial: bool):
    rules = {
        "name": {"type": "str", "max_len": 160, "label": "Product name"},
        "sku": {"type": "str", "default": "", "max_len": 60},
        "barcode": {"type": "str", "default": "", "max_len": 60},
        "description": {"type": "str", "default": "", "max_len": 2000},
        "category_id": {"type": "int", "default": None},
        "department_id": {"type": "int", "default": None},
        "tax_rate_id": {"type": "int", "default": None},
        "price": {"type": "money", "required": not partial, "label": "Price"},
        "cost": {"type": "money", "default": 0},
        "unit": {"type": "str", "default": "unit", "max_len": 20},
        "track_stock": {"type": "bool", "default": True},
        "stock_qty": {"type": "float", "default": 0, "min": 0, "label": "Stock"},
        "low_stock_threshold": {"type": "int", "default": 5, "min": 0, "max": 100000},
        "color": {"type": "str", "default": "#5b5bd6", "max_len": 20},
        "icon": {"type": "str", "default": "box", "max_len": 40},
        "emoji": {"type": "str", "default": "", "max_len": 8},
        "image": {"type": "str", "default": "", "max_len": 255},
        "is_active": {"type": "bool", "default": True},
        "is_featured": {"type": "bool", "default": False},
        "custom_fields": {"type": "json", "default": {}},
    }
    body = request.get_json(silent=True) or {}
    if partial:
        rules["name"]["required"] = False
        # A PATCH only touches what the client sent. Applying rule defaults to
        # absent fields would silently wipe stock, cost, prices and colours.
        rules = {key: value for key, value in rules.items() if key in body}
    payload = validate(body, rules)
    for nullable in ("category_id", "department_id", "tax_rate_id"):
        if partial and nullable in body and body.get(nullable) in (None, ""):
            payload[nullable] = None

    if "category_id" in payload and payload["category_id"]:
        category = get_scoped(Category, payload["category_id"], company.id)
        if not payload.get("department_id"):
            payload["department_id"] = category.department_id
        # The category owns the tile look so product forms stay short: a product
        # that does not override its icon/colour wears the category's.
        if "icon" not in body and category.icon:
            payload["icon"] = category.icon
        if "color" not in body and category.color:
            payload["color"] = category.color
    if "department_id" in payload and payload["department_id"]:
        get_scoped(Department, payload["department_id"], company.id)
    if "price" in payload:
        payload["price_cents"] = payload.pop("price")
    if "cost" in payload:
        payload["cost_cents"] = payload.pop("cost")
    if "custom_fields" in payload:
        payload["custom_fields"] = _validate_custom_values(company, "product", payload["custom_fields"])
    return payload


def _funding_payload() -> dict:
    """Read the optional ``funding_source`` / ``funding_note`` pair from the body."""
    from app.services import funding as funding_service

    body = request.get_json(silent=True) or {}
    source = funding_service.normalize(body.get("funding_source"))
    note = str(body.get("funding_note") or "").strip()[:160]
    return {"source": source, "note": note}


def _ensure_unique_codes(company, *, sku: str = "", barcode: str = "", exclude_id: int | None = None):
    """Block duplicate SKUs/barcodes so stock never splits across two records."""
    sku = (sku or "").strip()
    barcode = (barcode or "").strip()
    if sku:
        clash = Product.query.filter(
            Product.company_id == company.id, db.func.lower(Product.sku) == sku.lower()
        ).first()
        if clash is not None and clash.id != exclude_id:
            raise bad_request(
                f"SKU '{sku}' already belongs to {clash.name}. Receive stock against it instead.",
                {"sku": f"Already used by {clash.name}."},
            )
    if barcode:
        clash = Product.query.filter(
            Product.company_id == company.id, Product.barcode == barcode
        ).first()
        if clash is not None and clash.id != exclude_id:
            raise bad_request(
                f"Barcode '{barcode}' already belongs to {clash.name}. Receive stock against it instead.",
                {"barcode": f"Already used by {clash.name}."},
            )


@bp.post("/products")
@login_required
@company_required
@permission_required("products.manage")
def create_product():
    company = current_company()
    payload = _product_payload(company, partial=False)
    funding = _funding_payload()
    _ensure_unique_codes(company, sku=payload.get("sku", ""), barcode=payload.get("barcode", ""))
    product = Product(company_id=company.id)
    for key, value in payload.items():
        setattr(product, key, value)
    db.session.add(product)
    db.session.flush()
    movement = None
    if product.stock_qty:
        from app.services import fifo

        fifo.open_layer(
            product, product.stock_qty, int(product.cost_cents or 0),
            source="opening", reference="initial stock",
        )
        movement = StockMovement(
            company_id=company.id,
            product_id=product.id,
            user_id=current_user().id,
            qty_delta=product.stock_qty,
            balance_after=product.stock_qty,
            reason="opening",
            reference="initial stock",
        )
        db.session.add(movement)
        db.session.flush()
        from app.services import funding as funding_service

        funding_service.record(
            company,
            product=product,
            source=funding["source"],
            amount_cents=int(round(float(product.stock_qty) * int(product.cost_cents or 0))),
            note=funding["note"] or "Opening stock",
            movement=movement,
            user=current_user(),
        )
        from app.services import accounting

        accounting.post_stock_movement(
            company, current_user(), product=product, movement=movement,
            delta=float(product.stock_qty),
            value_cents=int(round(float(product.stock_qty) * int(product.cost_cents or 0))),
            funding_source=funding["source"],
        )
    db.session.commit()
    audit("product.created", entity="product", entity_id=product.id,
          summary=f"Added {product.name}", commit=True)
    return jsonify({"item": product.to_dict()}), 201


@bp.get("/products/<int:product_id>")
@login_required
@company_required
def get_product(product_id: int):
    company = current_company()
    product = get_scoped(Product, product_id, company.id)
    movements = (
        StockMovement.query.filter_by(company_id=company.id, product_id=product.id)
        .order_by(StockMovement.created_at.desc())
        .limit(50)
        .all()
    )
    from app.services import fifo

    data = product.to_dict()
    value = fifo.value_map(company.id, [product.id]).get(product.id)
    data["stock_value_cents"] = value if value is not None else int(
        round(float(product.stock_qty or 0) * int(product.cost_cents or 0))
    )
    return jsonify({"item": data, "movements": [m.to_dict() for m in movements]})


# --------------------------------------------------------------------------- #
# FIFO cost layers (buying prices)
# --------------------------------------------------------------------------- #
def _layer_snapshots(layers, company) -> dict:
    """Before/after snapshots of one product's cost layers, labelled per attribute."""
    money = _money_display(company)
    snap: dict = {}
    for layer in layers:
        when = to_local(layer.received_at, company)
        day = when.strftime("%d %b %Y") if when else "—"
        left = float(layer.qty_remaining or 0)
        snap[f"layer_{layer.id}_cost"] = changelog.snapshot_field(
            f"FIFO buying price ({day} · {left:g} left)",
            int(layer.unit_cost_cents or 0),
            money(layer.unit_cost_cents),
        )
        snap[f"layer_{layer.id}_date"] = changelog.snapshot_field(
            f"FIFO received date (layer #{layer.id})",
            when.date().isoformat() if when else "",
            day,
        )
        snap[f"layer_{layer.id}_reference"] = changelog.snapshot_field(
            f"FIFO reference (layer #{layer.id})", layer.reference or "",
        )
    return snap


def _layer_price_cents(raw) -> int:
    if raw in (None, ""):
        raise bad_request("Enter a buying price for every layer.", {"buying_price": "Buying price is required."})
    try:
        amount = Decimal(str(raw).replace(",", "").strip())
    except (InvalidOperation, AttributeError, ValueError):
        raise bad_request("Buying price must be a valid amount.", {"buying_price": "Not a valid amount."})
    if not amount.is_finite():
        raise bad_request("Buying price must be a valid amount.", {"buying_price": "Not a valid amount."})
    if amount < 0:
        raise bad_request("Buying price cannot be negative.", {"buying_price": "Cannot be negative."})
    return int((amount * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _layer_received_at(raw, layer, company) -> datetime:
    """Move a layer to a new local date, keeping the time of day it arrived."""
    try:
        day = date.fromisoformat(str(raw or "")[:10])
    except ValueError:
        raise bad_request("That received date is not valid.", {"received_at": "Use YYYY-MM-DD."})
    local = to_local(layer.received_at, company)
    if local is None:
        return datetime.combine(day, datetime.min.time())
    return datetime.combine(day, local.timetz()).astimezone(timezone.utc).replace(tzinfo=None)


def _product_layers_payload(company, product) -> dict:
    layers = (
        StockLayer.query.filter_by(company_id=company.id, product_id=product.id)
        .order_by(StockLayer.received_at.asc(), StockLayer.id.asc())
        .all()
    )
    items = []
    qty = 0.0
    value = 0.0
    open_layers = 0
    for layer in layers:
        left = float(layer.qty_remaining or 0)
        editable = left > 0.0005
        if editable:
            open_layers += 1
            qty += left
            value += left * int(layer.unit_cost_cents or 0)
        data = layer.to_dict()
        data["editable"] = editable
        items.append(data)
    return {
        "product": {
            "id": product.id,
            "name": product.name,
            "stock_qty": round(float(product.stock_qty or 0), 3),
            "cost_cents": int(product.cost_cents or 0),
            "price_cents": int(product.price_cents or 0),
            "track_stock": bool(product.track_stock),
        },
        "items": items,
        "summary": {
            "layers": len(layers),
            "open_layers": open_layers,
            "qty_remaining": round(qty, 3),
            "stock_value_cents": int(round(value)),
            "avg_cost_cents": int(round(value / qty)) if qty > 0 else None,
        },
    }


@bp.get("/products/<int:product_id>/layers")
@login_required
@company_required
def list_product_layers(product_id: int):
    company = current_company()
    product = get_scoped(Product, product_id, company.id)
    return jsonify(_product_layers_payload(company, product))


@bp.patch("/products/<int:product_id>/layers")
@login_required
@company_required
@permission_required("products.manage", "inventory.manage")
def update_product_layers(product_id: int):
    """Edit the buying price (and date/reference) of a product's FIFO layers."""
    company = current_company()
    product = get_scoped(Product, product_id, company.id)
    body = request.get_json(silent=True) or {}
    entries = body.get("layers")
    if not isinstance(entries, list) or not entries:
        raise bad_request("Send at least one cost layer to update.", {"layers": "No layers to update."})
    layers = StockLayer.query.filter_by(company_id=company.id, product_id=product.id).all()
    by_id = {layer.id: layer for layer in layers}
    before = _layer_snapshots(layers, company)
    updates: list[tuple[StockLayer, dict]] = []
    for raw in entries:
        if not isinstance(raw, dict):
            raise bad_request("Each cost layer update must be an object.", {"layers": "Invalid layer."})
        try:
            layer_id = int(raw.get("id"))
        except (TypeError, ValueError):
            raise bad_request("Each cost layer needs an id.", {"layers": "Missing layer id."})
        layer = by_id.get(layer_id)
        if layer is None:
            raise bad_request("That cost layer no longer exists. Reload and try again.", {"layers": "Unknown layer."})
        if float(layer.qty_remaining or 0) <= 0.0005:
            raise bad_request(
                "Fully sold layers cannot be re-priced — their cost is already in past sales.",
                {"layers": f"Layer #{layer.id} is used up."},
            )
        update: dict = {}
        if "buying_price" in raw:
            update["unit_cost_cents"] = _layer_price_cents(raw.get("buying_price"))
        if "received_at" in raw:
            update["received_at"] = _layer_received_at(raw.get("received_at"), layer, company)
        if "reference" in raw:
            update["reference"] = str(raw.get("reference") or "").strip()[:80]
        if update:
            updates.append((layer, update))

    old_value = new_value = 0.0
    for layer, update in updates:
        left = float(layer.qty_remaining or 0)
        old_value += left * int(layer.unit_cost_cents or 0)
        new_value += left * int(update.get("unit_cost_cents", layer.unit_cost_cents) or 0)
        for key, value in update.items():
            setattr(layer, key, value)
    db.session.flush()
    delta = int(round(new_value - old_value))
    if delta:
        from app.services import accounting

        accounting.post_stock_revaluation(
            company, current_user(), product=product, delta_cents=delta,
            memo=f"FIFO buying price corrected: {product.name}",
            reference=product.sku or "",
        )
    db.session.commit()
    after = _layer_snapshots(layers, company)
    if before != after:
        _audit_changes(
            "product.fifo_updated", entity="product", entity_id=product.id,
            before=before, after=after, prefix=f"Updated FIFO buying prices for {product.name}",
        )
    return jsonify(_product_layers_payload(company, product))


@bp.patch("/products/<int:product_id>")
@login_required
@company_required
@permission_required("products.manage")
def update_product(product_id: int):
    company = current_company()
    product = get_scoped(Product, product_id, company.id)
    before = _product_snapshot(product, company)
    payload = _product_payload(company, partial=True)
    _ensure_unique_codes(
        company,
        sku=payload.get("sku", product.sku or ""),
        barcode=payload.get("barcode", product.barcode or ""),
        exclude_id=product.id,
    )
    manual_stock = "stock_qty" in payload
    new_qty = payload.pop("stock_qty") if manual_stock else None
    old_qty = float(product.stock_qty or 0)
    delta = round(float(new_qty) - old_qty, 3) if manual_stock else 0.0
    movement = None
    consumed_cost = 0
    funding = None
    for key, value in payload.items():
        setattr(product, key, value)
    if delta:
        if product.track_stock:
            from app.services import fifo

            # Pin what is on hand into cost layers before changing the balance:
            # a product with no layers yet gets its opening layer at the old
            # quantity, then the delta becomes its own layer (or is consumed
            # oldest-first when stock is written down).
            fifo.ensure_layers(product)
            if delta > 0:
                fifo.receive(product, delta, int(product.cost_cents or 0),
                             source="correction", reference="edit form")
            else:
                consumed_cost = fifo.consume(product, abs(delta))
        product.stock_qty = round(float(new_qty), 3)
        movement = StockMovement(
            company_id=company.id,
            product_id=product.id,
            user_id=current_user().id,
            qty_delta=delta,
            balance_after=product.stock_qty,
            reason="correction",
            reference="edit form",
        )
        db.session.add(movement)
    if movement is not None and movement.qty_delta > 0 and product.track_stock:
        funding = _funding_payload()
        from app.services import funding as funding_service

        db.session.flush()
        funding_service.record(
            company,
            product=product,
            source=funding["source"],
            amount_cents=int(round(movement.qty_delta * int(product.cost_cents or 0))),
            note=funding["note"] or "Stock added from the product form",
            movement=movement,
            user=current_user(),
        )
    if movement is not None:
        from app.services import accounting

        if delta > 0:
            stock_value = int(round(delta * int(product.cost_cents or 0)))
        elif product.track_stock:
            stock_value = int(consumed_cost or 0)
        else:
            stock_value = int(round(abs(delta) * int(product.cost_cents or 0)))
        accounting.post_stock_movement(
            company, current_user(), product=product, movement=movement, delta=delta,
            value_cents=stock_value, funding_source=(funding or {}).get("source"),
        )
    db.session.commit()
    _audit_changes(
        "product.updated", entity="product", entity_id=product.id,
        before=before, after=_product_snapshot(product, company),
        prefix=f"Updated {product.name}",
    )
    return jsonify({"item": product.to_dict()})


@bp.delete("/products/<int:product_id>")
@login_required
@company_required
@permission_required("products.manage")
def delete_product(product_id: int):
    company = current_company()
    product = get_scoped(Product, product_id, company.id)
    sold = db.session.query(SaleItem.id).filter(SaleItem.product_id == product.id).first()
    if sold is not None:
        product.is_active = False
        db.session.commit()
        audit("product.archived", entity="product", entity_id=product.id,
              summary=f"Archived {product.name} (has sales history)", commit=True)
        return jsonify({"ok": True, "archived": True})
    db.session.delete(product)
    db.session.commit()
    audit("product.deleted", entity="product", entity_id=product_id,
          summary=f"Deleted {product.name}", commit=True)
    return jsonify({"ok": True})


@bp.post("/products/<int:product_id>/stock")
@login_required
@company_required
@permission_required("inventory.manage")
def adjust_stock(product_id: int):
    company = current_company()
    product = get_scoped(Product, product_id, company.id)
    payload = validate(
        request.get_json(silent=True) or {},
        {
            "mode": {"type": "str", "default": "delta", "choices": ["delta", "set"]},
            "qty": {"type": "float", "required": True, "label": "Quantity"},
            "reason": {"type": "str", "default": "adjustment",
                       "choices": ["adjustment", "receive", "wastage", "count", "return", "correction", "transfer"]},
            "reference": {"type": "str", "default": "", "max_len": 80},
            "note": {"type": "str", "default": "", "max_len": 240},
            "supplier_id": {"type": "int", "default": None},
            "buying_price": {"type": "money", "default": None},
            "selling_price": {"type": "money", "default": None},
        },
    )
    cfg = company.module_config("inventory")
    if cfg.get("receive_reason_required", True) and payload["reason"] in {"receive", "wastage"} and not payload["note"]:
        raise bad_request("Add a short note for this movement.", {"note": "A note is required."})
    funding = _funding_payload()
    supplier = None
    if payload["supplier_id"]:
        supplier = get_scoped(Supplier, payload["supplier_id"], company.id)
    before_snapshot = _product_snapshot(product, company)

    before = float(product.stock_qty or 0)
    if payload["mode"] == "set":
        after = float(payload["qty"])
        delta = after - before
    else:
        delta = float(payload["qty"])
        after = before + delta
    if after < 0:
        raise bad_request("Stock cannot go below zero. Receive more stock instead.", {"qty": "Would be negative."})

    # Every addition needs a buying price so FIFO can value it correctly.
    buying_price = payload.get("buying_price")
    if delta > 0 and buying_price is None and product.track_stock:
        raise bad_request(
            "Tell us the buying price for this stock — FIFO costing needs it.",
            {"buying_price": "Buying price is required when adding stock."},
        )

    consumed_cost = 0
    if product.track_stock:
        from app.services import fifo

        if delta > 0:
            fifo.receive(
                product, delta, int(buying_price),
                source=payload["reason"], reference=payload["reference"],
            )
        elif delta < 0:
            consumed_cost = fifo.consume(product, abs(delta))

    product.stock_qty = round(after, 3)
    if payload.get("buying_price") is not None:
        product.cost_cents = int(payload["buying_price"])
    if payload.get("selling_price") is not None:
        product.price_cents = int(payload["selling_price"])
    movement = StockMovement(
        company_id=company.id,
        product_id=product.id,
        supplier_id=supplier.id if supplier else None,
        user_id=current_user().id,
        qty_delta=round(delta, 3),
        balance_after=product.stock_qty,
        reason=payload["reason"],
        reference=payload["reference"],
        note=payload["note"],
    )
    db.session.add(movement)
    db.session.flush()
    funding_entry = None
    if delta > 0:
        from app.services import funding as funding_service

        unit_cost = int(buying_price) if buying_price is not None else int(product.cost_cents or 0)
        funding_entry = funding_service.record(
            company,
            product=product,
            source=funding["source"],
            amount_cents=int(round(delta * unit_cost)),
            note=funding["note"],
            movement=movement,
            user=current_user(),
        )
    from app.services import accounting

    if delta > 0:
        stock_unit_cost = int(buying_price) if buying_price is not None else int(product.cost_cents or 0)
        stock_value = int(round(delta * stock_unit_cost))
    elif product.track_stock:
        stock_value = int(consumed_cost or 0)
    else:
        stock_value = int(round(abs(delta) * int(product.cost_cents or 0)))
    accounting.post_stock_movement(
        company, current_user(), product=product, movement=movement, delta=delta,
        value_cents=stock_value, funding_source=funding["source"], supplier=supplier,
    )
    db.session.commit()
    _audit_changes(
        "stock.adjusted", entity="product", entity_id=product.id,
        before=before_snapshot, after=_product_snapshot(product, company),
        prefix=f"{product.name}: {delta:+g} ({payload['reason']})",
        extra_meta={"delta": delta, "balance": product.stock_qty},
    )
    movement_data = movement.to_dict()
    movement_data["funding"] = funding_entry.to_dict() if funding_entry is not None else None
    return jsonify({"item": product.to_dict(), "movement": movement_data})


@bp.get("/stock-movements")
@login_required
@company_required
@permission_required("inventory.manage")
def stock_movements():
    company = current_company()
    query = StockMovement.query.filter_by(company_id=company.id)
    product_id = request.args.get("product_id", type=int)
    if product_id:
        query = query.filter(StockMovement.product_id == product_id)
    term = search_arg()
    if term:
        like = f"%{term}%"
        query = query.join(Product, Product.id == StockMovement.product_id).filter(
            db.or_(
                Product.name.ilike(like),
                Product.sku.ilike(like),
                StockMovement.reference.ilike(like),
                StockMovement.reason.ilike(like),
            )
        )
    start_day = parse_date(request.args.get("from"))
    end_day = parse_date(request.args.get("to"))
    if start_day or end_day:
        from app.services.timezones import local_range_bounds

        start_utc, end_utc = local_range_bounds(start_day or end_day, end_day or start_day, company)
        query = query.filter(StockMovement.created_at >= start_utc, StockMovement.created_at <= end_utc)
    items, meta = paginate(query.order_by(StockMovement.created_at.desc()), default_per_page=50)
    from app.services import funding as funding_service
    from app.models import StockFunding  # noqa: F401 - ensures the table is registered

    by_movement = funding_service.for_movements(company.id, [m.id for m in items])
    rows = []
    for movement in items:
        data = movement.to_dict()
        data["funding"] = by_movement.get(movement.id)
        rows.append(data)
    return jsonify({"items": rows, "meta": meta})


@bp.get("/products-export.csv")
@login_required
@company_required
@permission_required("products.manage")
def export_products():
    company = current_company()
    rows = Product.query.filter_by(company_id=company.id).order_by(Product.name).all()
    return csv_response(
        f"products-{utcnow().date()}.csv",
        ["Name", "SKU", "Barcode", "Category", "Price", "Cost", "Stock", "Unit", "Active"],
        [
            [
                p.name, p.sku, p.barcode, p.category.name if p.category else "",
                f"{(p.price_cents or 0) / 100:.2f}", f"{(p.cost_cents or 0) / 100:.2f}",
                f"{p.stock_qty:g}", p.unit, "yes" if p.is_active else "no",
            ]
            for p in rows
        ],
    )


@bp.get("/products/<int:product_id>/label")
@login_required
@company_required
@permission_required("products.manage")
def product_label(product_id: int):
    """Printable shelf/product label with a Code 128 barcode."""
    from app.services.barcode import barcode_for
    from app.services.receipt import money as money_fmt

    company = current_company()
    product = get_scoped(Product, product_id, company.id)
    config = company.module_config("barcode")
    width = int(config.get("label_width_mm", 50) or 50)
    height = int(config.get("label_height_mm", 25) or 25)
    show_price = bool(config.get("show_price_on_label", True))
    code = product.barcode or product.sku or f"P{product.id}"
    svg = barcode_for(code, height=30, module=1.15)
    settings = company.settings
    from flask import Response as FlaskResponse

    html = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>{product.name} label</title>
<style>
  @page {{ size: {width}mm {height}mm; margin: 0; }}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; font-family: "Segoe UI", Arial, sans-serif; }}
  .label {{ width: {width}mm; height: {height}mm; padding: 2mm 2.5mm; display: flex; flex-direction: column;
            justify-content: space-between; overflow: hidden; }}
  .name {{ font-size: 9.5px; font-weight: 700; line-height: 1.15; max-height: 2.4em; overflow: hidden; }}
  .sku {{ font-size: 6.5px; color: #444; letter-spacing: .04em; }}
  .code {{ text-align: center; margin-top: 1mm; }}
  .code svg {{ max-width: 100%; height: auto; }}
  .foot {{ display: flex; justify-content: space-between; align-items: baseline; font-size: 10px; }}
  .price {{ font-weight: 800; }}
  @media print {{ body {{ margin: 0; }} }}
</style></head>
<body><div class="label">
  <div><div class="name">{product.name}</div><div class="sku">{product.sku or ""}</div></div>
  <div class="code">{svg}</div>
  <div class="foot"><span class="sku">{code}</span>{f'<span class="price">{money_fmt(product.price_cents, settings)}</span>' if show_price else ''}</div>
</div></body></html>"""
    response = FlaskResponse(html, mimetype="text/html")
    response.headers["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'"
    return response


# --------------------------------------------------------------------------- #
# Bulk stock tools (Excel-compatible CSV)
# --------------------------------------------------------------------------- #
TEMPLATE_NEW_HEADERS = [
    "SKU", "Barcode", "Name", "Department", "Category", "Unit",
    "Buying Price", "Selling Price", "OpeningStock", "LowStockAt", "TaxRate", "Active",
]
TEMPLATE_COUNT_HEADERS = ["SKU", "Name", "Department", "Category", "SystemQty", "CountedQty"]


def _normalise_row(row: dict) -> dict:
    clean = {}
    for key, value in (row or {}).items():
        if key is None:
            continue
        spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", str(key).strip())
        normalised = "".join(ch if ch.isalnum() else "_" for ch in spaced.lower()).strip("_")
        clean[normalised] = ("" if value is None else str(value).strip())
    return clean


def _read_csv_rows():
    """Accept a multipart upload or a JSON body with a ``csv`` string."""
    raw = None
    upload = request.files.get("file")
    if upload is not None:
        raw = upload.read()
    else:
        payload = request.get_json(silent=True) or {}
        raw = payload.get("csv") or payload.get("content") or ""
        if isinstance(raw, str):
            raw = raw.encode("utf-8")
    if not raw:
        raise bad_request("Attach a CSV file or paste its contents.")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("latin-1", errors="replace")
    sample = text[:2048]
    delimiter = ","
    try:
        delimiter = csv.Sniffer().sniff(sample, delimiters=",;\t").delimiter
    except csv.Error:
        delimiter = ";" if sample.count(";") > sample.count(",") else ","
    reader = csv.DictReader(io.StringIO(text), delimiter=delimiter)
    return [_normalise_row(row) for row in reader]


def _lookup_department(company, name: str, create: bool):
    name = (name or "").strip()
    if not name:
        return None
    found = Department.query.filter(
        Department.company_id == company.id, db.func.lower(Department.name) == name.lower()
    ).first()
    if found or not create:
        return found
    department = Department(company_id=company.id, name=name)
    db.session.add(department)
    db.session.flush()
    return department


def _lookup_category(company, name: str, department, create: bool):
    name = (name or "").strip()
    if not name:
        return None
    found = Category.query.filter(
        Category.company_id == company.id, db.func.lower(Category.name) == name.lower()
    ).first()
    if found:
        if department is not None and found.department_id is None:
            found.department_id = department.id
        return found
    if not create:
        return None
    category = Category(company_id=company.id, name=name, department_id=department.id if department else None)
    db.session.add(category)
    db.session.flush()
    return category


def _lookup_tax(company, raw: str):
    raw = (raw or "").strip()
    if not raw:
        return None
    rows = TaxRate.query.filter_by(company_id=company.id, is_active=True).all()
    for row in rows:
        if row.name.lower() == raw.lower():
            return row
    try:
        rate = float(raw.replace("%", "").strip())
    except ValueError:
        return None
    for row in rows:
        if abs(float(row.rate or 0) - rate) < 1e-6:
            return row
    return None


@bp.get("/inventory/funding")
@login_required
@company_required
@permission_required("inventory.manage")
def inventory_funding():
    """How the stock on the shelves was paid for: trading profit vs outside money."""
    from app.services import funding as funding_service

    return jsonify(funding_service.summary(current_company()))


@bp.get("/inventory/template.csv")
@login_required
@company_required
@permission_required("inventory.manage")
def inventory_template():
    company = current_company()
    mode = request.args.get("mode", "new")
    if mode == "count":
        products = (
            Product.query.filter_by(company_id=company.id, is_active=True)
            .order_by(Product.name)
            .all()
        )
        rows = [
            [
                product.sku,
                product.name,
                product.department.name if product.department else (product.category.department.name if product.category and product.category.department else ""),
                product.category.name if product.category else "",
                f"{product.stock_qty:g}",
                "",
            ]
            for product in products
        ]
        return csv_response(f"stock-count-{utcnow().date()}.csv", TEMPLATE_COUNT_HEADERS, rows)

    sample = [
        ["SKU-9001", "200009001", "Cordless Drill 18V", "Hardware", "Power Tools", "unit", "65.00", "110.00", "12", "3", "15", "yes"],
        ["SKU-9002", "200009002", 'Smart TV 55"', "Electronics & Appliances", "TVs", "unit", "320.00", "499.00", "6", "2", "15", "yes"],
        ["SKU-9003", "200009003", "Ceramic Dinner Set", "Kitchenware", "Cookware", "set", "18.00", "35.00", "20", "5", "", "yes"],
    ]
    return csv_response(f"stock-import-template-{utcnow().date()}.csv", TEMPLATE_NEW_HEADERS, sample)


@bp.post("/inventory/import")
@login_required
@company_required
@module_required("bulk_stock")
@permission_required("inventory.manage")
def inventory_import():
    company = current_company()
    rows = _read_csv_rows()
    if not rows:
        raise bad_request("The file has no data rows.")
    cfg = company.module_config("bulk_stock")
    create_missing = bool(cfg.get("create_missing_categories", True))
    user = current_user()

    summary = {"created": 0, "updated": 0, "stock_adjusted": 0, "errors": [], "total": len(rows)}
    import_changes: list[dict] = []
    for index, row in enumerate(rows, start=2):
        sku = row.get("sku", "")
        barcode = row.get("barcode", "")
        name = row.get("name", "")
        if not name and not sku:
            summary["errors"].append({"row": index, "message": "Row has neither a name nor a SKU."})
            continue

        product = None
        if sku:
            product = Product.query.filter_by(company_id=company.id, sku=sku).first()
        if product is None and barcode:
            product = Product.query.filter_by(company_id=company.id, barcode=barcode).first()

        department = _lookup_department(company, row.get("department", ""), create_missing)
        category = _lookup_category(company, row.get("category", ""), department, create_missing)
        tax = _lookup_tax(company, row.get("tax_rate", row.get("tax", "")))

        price_raw = row.get("selling_price", row.get("price", ""))
        cost_raw = row.get("buying_price", row.get("cost", ""))
        stock_raw = row.get("opening_stock", row.get("stock", row.get("quantity", row.get("qty", ""))))
        threshold_raw = row.get("low_stock_at", row.get("min_stock", row.get("reorder_level", "")))
        active_raw = row.get("active", "")

        opening_stock = None
        if stock_raw not in ("", None):
            try:
                opening_stock = float(stock_raw)
            except ValueError:
                summary["errors"].append({"row": index, "message": f"Opening stock '{stock_raw}' is not a number."})
                continue
            if opening_stock < 0:
                summary["errors"].append({"row": index, "message": "Opening stock cannot be negative."})
                continue

        if product is None:
            if not name:
                summary["errors"].append({"row": index, "message": "New products need a name."})
                continue
            if price_raw == "":
                summary["errors"].append({"row": index, "message": "New products need a price."})
                continue
            product = Product(
                company_id=company.id,
                name=name,
                sku=sku,
                barcode=barcode,
                unit=row.get("unit", "") or "unit",
                price_cents=to_cents(price_raw),
                cost_cents=to_cents(cost_raw) if cost_raw else 0,
                department_id=department.id if department else None,
                category_id=category.id if category else None,
                tax_rate_id=tax.id if tax else None,
                stock_qty=opening_stock or 0.0,
                low_stock_threshold=int(float(threshold_raw)) if threshold_raw else 5,
                is_active=(active_raw.lower() not in {"no", "false", "0", "inactive"}) if active_raw else True,
            )
            db.session.add(product)
            db.session.flush()
            summary["created"] += 1
            if opening_stock:
                from app.services import fifo

                fifo.open_layer(
                    product, opening_stock, int(product.cost_cents or 0),
                    source="opening", reference="bulk import",
                )
                db.session.add(
                    StockMovement(
                        company_id=company.id,
                        product_id=product.id,
                        user_id=user.id,
                        qty_delta=opening_stock,
                        balance_after=product.stock_qty,
                        reason="opening",
                        reference="bulk import",
                    )
                )
                summary["stock_adjusted"] += 1
        else:
            summary["updated"] += 1
            row_before = _product_snapshot(product, company)
            if name:
                product.name = name
            if barcode:
                product.barcode = barcode
            if sku:
                product.sku = sku
            if price_raw != "":
                product.price_cents = to_cents(price_raw)
            if cost_raw != "":
                product.cost_cents = to_cents(cost_raw)
            if row.get("unit"):
                product.unit = row["unit"]
            if department is not None:
                product.department_id = department.id
            if category is not None:
                product.category_id = category.id
            if tax is not None:
                product.tax_rate_id = tax.id
            if threshold_raw:
                product.low_stock_threshold = int(float(threshold_raw))
            if active_raw:
                product.is_active = active_raw.lower() not in {"no", "false", "0", "inactive"}
            if opening_stock is not None:
                delta = round(opening_stock - float(product.stock_qty or 0), 3)
                if delta:
                    from app.services import fifo

                    if delta > 0:
                        fifo.receive(
                            product, delta, int(product.cost_cents or 0),
                            source="import", reference="bulk import",
                        )
                    else:
                        fifo.consume(product, abs(delta))
                    product.stock_qty = opening_stock
                    db.session.add(
                        StockMovement(
                            company_id=company.id,
                            product_id=product.id,
                            user_id=user.id,
                            qty_delta=delta,
                            balance_after=product.stock_qty,
                            reason="import",
                            reference="bulk import",
                        )
                    )
                    summary["stock_adjusted"] += 1
            for change in changelog.diff(row_before, _product_snapshot(product, company)):
                import_changes.append({**change, "label": f"{product.name} · {change['label']}"})

    db.session.commit()
    import_meta = {k: summary[k] for k in ("created", "updated", "stock_adjusted")}
    if import_changes:
        import_meta["changes"] = import_changes
    audit("inventory.imported", entity="inventory", entity_id="bulk",
          summary=changelog.summarize(
              import_changes,
              prefix=f"Bulk upload: {summary['created']} new, {summary['updated']} updated",
          ),
          meta=import_meta, commit=True)
    return jsonify(summary)


@bp.post("/inventory/count")
@login_required
@company_required
@module_required("bulk_stock")
@permission_required("inventory.manage")
def inventory_count():
    """Audit counted stock against the system and optionally apply variances."""
    company = current_company()
    rows = _read_csv_rows()
    if not rows:
        raise bad_request("The count sheet has no data rows.")
    apply_changes = str(request.args.get("apply", "1")).lower() not in {"0", "false", "no"}
    note = (request.get_json(silent=True) or {}).get("note", "") if request.is_json else ""
    user = current_user()
    if apply_changes and company.module_config("bulk_stock").get("count_requires_reason") and not note.strip():
        raise bad_request(
            "Add a short note explaining this stock count.",
            {"note": "A note is required for stock counts."},
        )

    variances = []
    errors = []
    applied = 0
    count_changes: list[dict] = []
    for index, row in enumerate(rows, start=2):
        sku = row.get("sku", "")
        barcode = row.get("barcode", "")
        counted_raw = row.get("counted_qty", row.get("counted", row.get("actual", "")))
        if counted_raw in ("", None):
            continue
        product = None
        if sku:
            product = Product.query.filter_by(company_id=company.id, sku=sku).first()
        if product is None and barcode:
            product = Product.query.filter_by(company_id=company.id, barcode=barcode).first()
        if product is None and row.get("name"):
            product = Product.query.filter_by(company_id=company.id, name=row["name"]).first()
        if product is None:
            errors.append({"row": index, "message": "No product matches that SKU/barcode."})
            continue
        try:
            counted = float(counted_raw)
        except ValueError:
            errors.append({"row": index, "message": f"Counted quantity '{counted_raw}' is not a number."})
            continue
        if counted < 0:
            errors.append({"row": index, "message": "Counted quantity cannot be negative."})
            continue
        system_qty = float(product.stock_qty or 0)
        variance = round(counted - system_qty, 3)
        if variance == 0:
            continue
        variances.append(
            {
                "product_id": product.id,
                "sku": product.sku,
                "name": product.name,
                "system_qty": system_qty,
                "counted_qty": counted,
                "variance": variance,
                "value_cents": int(round(variance * (product.cost_cents or 0))),
            }
        )
        if apply_changes:
            from app.services import fifo

            if variance > 0:
                fifo.receive(
                    product, variance, int(product.cost_cents or 0),
                    source="count", reference="stock count",
                )
            else:
                fifo.consume(product, abs(variance))
            product.stock_qty = counted
            db.session.add(
                StockMovement(
                    company_id=company.id,
                    product_id=product.id,
                    user_id=user.id,
                    qty_delta=variance,
                    balance_after=product.stock_qty,
                    reason="count",
                    reference="stock count",
                    note=(note or "Physical count")[:240],
                )
            )
            count_changes.append({
                "field": "stock_qty",
                "label": f"{product.name} · On hand",
                "before": f"{system_qty:g}",
                "after": f"{counted:g}",
                "before_raw": system_qty,
                "after_raw": counted,
            })
            applied += 1

    if apply_changes:
        db.session.commit()
        count_meta = {"variances": len(variances)}
        if count_changes:
            count_meta["changes"] = count_changes
        audit("inventory.count_applied", entity="inventory", entity_id="count",
              summary=changelog.summarize(
                  count_changes, prefix=f"Stock count applied to {applied} products",
              ),
              meta=count_meta, commit=True)

    return jsonify(
        {
            "applied": applied,
            "variances": variances,
            "errors": errors,
            "mode": "applied" if apply_changes else "preview",
            "total_variance_value_cents": sum(row["value_cents"] for row in variances),
        }
    )


# --------------------------------------------------------------------------- #
# Customers
# --------------------------------------------------------------------------- #
@bp.get("/customers")
@login_required
@company_required
def list_customers():
    company = current_company()
    query = Customer.query.filter_by(company_id=company.id)
    term = search_arg()
    if term:
        like = f"%{term}%"
        query = query.filter(
            db.or_(Customer.name.ilike(like), Customer.email.ilike(like), Customer.phone.ilike(like))
        )
    items, meta = paginate(query.order_by(Customer.name), default_per_page=50)
    return jsonify(
        {
            "items": [c.to_dict() for c in items],
            "meta": meta,
            "custom_fields": [f.to_dict() for f in _custom_field_map(company, "customer").values()],
        }
    )


@bp.get("/customers/lookup")
@login_required
@company_required
def lookup_customer():
    company = current_company()
    term = (request.args.get("q") or "").strip()
    if not term:
        return jsonify({"items": []})
    like = f"%{term}%"
    rows = (
        Customer.query.filter(
            Customer.company_id == company.id,
            db.or_(Customer.name.ilike(like), Customer.phone.ilike(like), Customer.email.ilike(like)),
        )
        .order_by(Customer.name)
        .limit(12)
        .all()
    )
    return jsonify({"items": [c.to_dict() for c in rows]})


@bp.post("/customers")
@login_required
@company_required
# Sellers can add a customer from the till without seeing the Customers tab.
@permission_required("customers.manage", "pos.sell")
def create_customer():
    company = current_company()
    cfg = company.module_config("customers")
    payload = validate(
        request.get_json(silent=True) or {},
        {
            "name": {"type": "str", "required": True, "max_len": 120, "label": "Customer name"},
            "email": {"type": "str", "default": "", "max_len": 180},
            "phone": {"type": "str", "default": "", "max_len": 40},
            "address": {"type": "str", "default": "", "max_len": 240},
            "tax_number": {"type": "str", "default": "", "max_len": 60},
            "notes": {"type": "str", "default": "", "max_len": 2000},
            "custom_fields": {"type": "json", "default": {}},
        },
    )
    if cfg.get("require_phone") and not payload["phone"]:
        raise bad_request("A phone number is required for new customers.", {"phone": "Phone is required."})
    payload["custom_fields"] = _validate_custom_values(company, "customer", payload["custom_fields"])
    customer = Customer(
        company_id=company.id,
        credit_limit_cents=int(cfg.get("default_credit_limit", 0) or 0),
        **payload,
    )
    db.session.add(customer)
    db.session.commit()
    audit("customer.created", entity="customer", entity_id=customer.id,
          summary=f"Added customer {customer.name}", commit=True)
    return jsonify({"item": customer.to_dict()}), 201


@bp.get("/customers/<int:customer_id>")
@login_required
@company_required
def get_customer(customer_id: int):
    company = current_company()
    customer = get_scoped(Customer, customer_id, company.id)
    sales = (
        Sale.query.filter_by(company_id=company.id, customer_id=customer.id)
        .order_by(Sale.created_at.desc())
        .limit(25)
        .all()
    )
    return jsonify(
        {
            "item": customer.to_dict(),
            "sales": [s.to_dict() for s in sales],
            "custom_fields": [f.to_dict() for f in _custom_field_map(company, "customer").values()],
        }
    )


@bp.patch("/customers/<int:customer_id>")
@login_required
@company_required
@permission_required("customers.manage")
def update_customer(customer_id: int):
    company = current_company()
    customer = get_scoped(Customer, customer_id, company.id)
    before = _customer_snapshot(customer, company)
    payload = validate(
        request.get_json(silent=True) or {},
        {
            "name": {"type": "str", "max_len": 120},
            "email": {"type": "str", "max_len": 180},
            "phone": {"type": "str", "max_len": 40},
            "address": {"type": "str", "max_len": 240},
            "tax_number": {"type": "str", "max_len": 60},
            "notes": {"type": "str", "max_len": 2000},
            "is_active": {"type": "bool"},
            "credit_limit": {"type": "money"},
            "custom_fields": {"type": "json"},
        },
    )
    if "credit_limit" in payload:
        customer.credit_limit_cents = payload.pop("credit_limit")
    if "custom_fields" in payload:
        customer.custom_fields = _validate_custom_values(company, "customer", payload.pop("custom_fields"))
    for key, value in payload.items():
        setattr(customer, key, value)
    db.session.commit()
    _audit_changes(
        "customer.updated", entity="customer", entity_id=customer.id,
        before=before, after=_customer_snapshot(customer, company),
        prefix=f"Updated customer {customer.name}",
    )
    return jsonify({"item": customer.to_dict()})


@bp.delete("/customers/<int:customer_id>")
@login_required
@company_required
@permission_required("customers.manage")
def delete_customer(customer_id: int):
    company = current_company()
    customer = get_scoped(Customer, customer_id, company.id)
    Sale.query.filter_by(company_id=company.id, customer_id=customer.id).update({"customer_id": None})
    db.session.delete(customer)
    db.session.commit()
    audit("customer.deleted", entity="customer", entity_id=customer_id,
          summary=f"Removed customer {customer.name}", commit=True)
    return jsonify({"ok": True})


@bp.post("/customers/<int:customer_id>/balance")
@login_required
@company_required
@permission_required("customers.manage")
def adjust_customer_balance(customer_id: int):
    company = current_company()
    customer = get_scoped(Customer, customer_id, company.id)
    payload = validate(
        request.get_json(silent=True) or {},
        {
            "kind": {"type": "str", "required": True, "choices": ["credit", "loyalty"], "label": "Balance type"},
            "amount": {"type": "float", "required": True, "label": "Amount"},
            "note": {"type": "str", "default": "", "max_len": 200},
        },
    )
    if payload["kind"] == "credit":
        if not company.module_config("customers").get("allow_credit", True):
            raise bad_request(
                "Store credit accounts are turned off for this company.",
                {"kind": "Store credit is disabled in the Customers module."},
            )
        delta = int(round(payload["amount"] * 100))
        if (customer.credit_balance_cents or 0) + delta < 0:
            raise bad_request("That would take the store credit below zero.", {"amount": "Too much."})
        customer.credit_balance_cents = (customer.credit_balance_cents or 0) + delta
        from app.services import accounting

        accounting.post_store_credit_adjust(company, current_user(), customer, delta, payload["note"])
        summary = f"Store credit {delta / 100:+.2f} for {customer.name}"
    else:
        delta = int(round(payload["amount"]))
        if (customer.loyalty_points or 0) + delta < 0:
            raise bad_request("That would take the points balance below zero.", {"amount": "Too much."})
        customer.loyalty_points = (customer.loyalty_points or 0) + delta
        summary = f"Loyalty {delta:+d} points for {customer.name}"
    db.session.commit()
    audit("customer.balance_adjusted", entity="customer", entity_id=customer.id,
          summary=summary, meta={"note": payload["note"]}, commit=True)
    return jsonify({"item": customer.to_dict()})
