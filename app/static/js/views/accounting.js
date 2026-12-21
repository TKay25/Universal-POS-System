/* Accounting: double-entry books wired to the till. */

import { h, clear } from "../core/dom.js";
import { icon } from "../core/icons.js";
import { money, date, isoDay } from "../core/fmt.js";
import { get, post, patch } from "../core/http.js";
import { hasPerm, moduleConfig } from "../core/store.js";
import {
  pageHeader, sectionCard, button, iconButton, table, badge, alertBox, statCard, toast,
  modal, confirmDialog, field, textInput, moneyInput, select, switchControl, formGrid,
  pagination, skeletonCards,
} from "../core/ui.js";

const TABS = [
  { key: "overview", label: "Overview", icon: "chart" },
  { key: "expenses", label: "Expenses", icon: "receipt" },
  { key: "bills", label: "Supplier bills", icon: "truck" },
  { key: "invoices", label: "Customer invoices", icon: "note" },
  { key: "banking", label: "Banking", icon: "building" },
  { key: "assets", label: "Fixed assets", icon: "box" },
  { key: "journal", label: "Journal", icon: "list" },
  { key: "accounts", label: "Chart of accounts", icon: "layers" },
  { key: "reports", label: "Statements", icon: "trend" },
];

const REPORTS = [
  { key: "profit-loss", label: "Profit & loss" },
  { key: "balance-sheet", label: "Balance sheet" },
  { key: "trial-balance", label: "Trial balance" },
  { key: "general-ledger", label: "General ledger" },
  { key: "cash-flow", label: "Cash flow" },
  { key: "tax", label: "Tax / VAT" },
];

const SOURCE_LABELS = {
  sale: "Sale", sale_void: "Sale void", refund: "Refund",
  expense: "Expense", expense_void: "Expense void",
  supplier_bill: "Supplier bill", supplier_bill_void: "Bill void",
  supplier_payment: "Supplier payment", supplier_payment_void: "Payment void",
  customer_invoice: "Customer invoice", customer_invoice_void: "Invoice void",
  customer_payment: "Customer receipt", customer_payment_void: "Receipt void",
  stock_receipt: "Stock in", stock_adjustment: "Stock adjustment", stock_revaluation: "Stock revaluation",
  layby_payment: "Lay-by payment", layby_cancel: "Lay-by cancel",
  store_credit: "Store credit", asset_purchase: "Asset purchase",
  asset_disposal: "Asset disposal", depreciation: "Depreciation",
  transfer: "Transfer", opening: "Opening balance", manual: "Manual", reversal: "Reversal",
};

const TYPE_LABELS = { asset: "Asset", liability: "Liability", equity: "Equity", income: "Income", expense: "Expense" };
const TYPE_TONES = { asset: "info", liability: "warning", equity: "", income: "success", expense: "danger" };
const STATUS_TONES = { open: "warning", partial: "info", paid: "success", void: "danger", posted: "info" };
const ACCOUNT_TYPES = [
  { value: "asset", label: "Asset" },
  { value: "liability", label: "Liability" },
  { value: "equity", label: "Equity" },
  { value: "income", label: "Income" },
  { value: "expense", label: "Expense" },
];

function monthStart() {
  const now = new Date();
  return isoDay(new Date(now.getFullYear(), now.getMonth(), 1));
}

function yearStart() {
  const month = Math.min(12, Math.max(1, Number(moduleConfig("accounting").fiscal_year_start_month) || 1));
  const now = new Date();
  const year = now.getMonth() + 1 >= month ? now.getFullYear() : now.getFullYear() - 1;
  return isoDay(new Date(year, month - 1, 1));
}

function lastMonthRange() {
  const now = new Date();
  const first = new Date(now.getFullYear(), now.getMonth() - 1, 1);
  const last = new Date(now.getFullYear(), now.getMonth(), 0);
  return [isoDay(first), isoDay(last)];
}

function secLabel(text) {
  return h("div", {
    class: "tiny dim",
    style: { textTransform: "uppercase", letterSpacing: ".1em", fontWeight: "650" },
  }, text);
}

export default async function accountingView() {
  const el = h("div");
  const canManage = hasPerm("accounting.manage");
  const state = {
    tab: "overview",
    from: monthStart(),
    to: isoDay(),
    accounts: [],
    report: "profit-loss",
    ledgerAccountId: "",
    bankAccountId: null,
    bankDate: isoDay(),
    journalPage: 1,
  };

  const tabsHost = h("div", { class: "report-tabs mb-4" });
  const toolbar = h("div", { class: "report-toolbar" });
  const content = h("div");

  const fromInput = h("input", { class: "input input--sm", type: "date", value: state.from, style: { width: "150px" } });
  const toInput = h("input", { class: "input input--sm", type: "date", value: state.to, style: { width: "150px" } });
  const applyRange = () => {
    state.from = fromInput.value || state.from;
    state.to = toInput.value || state.to;
    renderPresets();
    load();
  };
  fromInput.addEventListener("change", applyRange);
  toInput.addEventListener("change", applyRange);

  const PRESETS = [
    ["This month", () => [monthStart(), isoDay()]],
    ["Last month", lastMonthRange],
    ["This year", () => [yearStart(), isoDay()]],
  ];
  const presetHost = h("div", { class: "chips" });
  function renderPresets() {
    clear(presetHost);
    for (const [label, range] of PRESETS) {
      const [from, to] = range();
      presetHost.appendChild(h("button", {
        class: `chip${state.from === from && state.to === to ? " is-active" : ""}`,
        type: "button",
        onClick: () => {
          [state.from, state.to] = range();
          fromInput.value = state.from;
          toInput.value = state.to;
          renderPresets();
          load();
        },
      }, label));
    }
  }
  renderPresets();

  toolbar.append(
    h("div", { class: "report-toolbar__group" }, presetHost),
    h("div", { class: "report-toolbar__group report-toolbar__group--end" },
      h("span", { class: "report-toolbar__label" }, "From"), fromInput,
      h("span", { class: "report-toolbar__label" }, "To"), toInput));

  el.appendChild(pageHeader({
    title: "Accounting",
    subtitle: "Double-entry books that stay in step with the till",
    actions: [
      canManage ? button("Sync past sales", {
        icon: "download",
        variant: "ghost",
        title: "Post journal entries for sales recorded before accounting was switched on",
        onClick: async () => {
          try {
            const result = await post("/accounting/sync-history", {});
            toast(`Synced ${result.sales} sale(s) and ${result.refunds} refund(s) into the ledger.`, "success");
            await load();
          } catch (error) {
            toast(error.message, "error");
          }
        },
      }) : null,
      button("Refresh", { icon: "refresh", variant: "ghost", onClick: () => load() }),
    ].filter(Boolean),
  }));
  el.appendChild(tabsHost);
  el.appendChild(toolbar);
  el.appendChild(content);

  function renderTabs() {
    clear(tabsHost);
    for (const tab of TABS) {
      tabsHost.appendChild(h("button", {
        class: `report-tab${state.tab === tab.key ? " is-active" : ""}`,
        type: "button",
        onClick: () => {
          state.tab = tab.key;
          state.bankAccountId = null;
          renderTabs();
          load();
        },
      }, icon(tab.icon), h("span", {}, tab.label)));
    }
  }

  async function loadAccounts(force = false) {
    if (state.accounts.length && !force) return;
    const data = await get("/accounting/accounts");
    state.accounts = data.items || [];
  }

  const accountsOfType = (...types) => state.accounts.filter((a) => a.is_active && types.includes(a.type));
  const cashAccounts = () => state.accounts.filter((a) => a.is_active && a.is_cash);
  const accountOptions = (list) => list.map((a) => ({ value: String(a.id), label: `${a.code} · ${a.name}` }));

  function saveButton(label, errorHost, handler, { variant = "primary", icon: iconName = "check" } = {}) {
    const btn = button(label, { variant, icon: iconName });
    btn.addEventListener("click", async () => {
      clear(errorHost);
      btn.setLoading(true);
      try {
        await handler();
      } catch (error) {
        const extra = Object.keys(error.fields || {}).length ? ` (${Object.values(error.fields).join(" ")})` : "";
        errorHost.appendChild(alertBox(error.message + extra, "danger"));
      } finally {
        btn.setLoading(false);
      }
    });
    return btn;
  }

  function statementTable(rows, totalCents, totalLabel) {
    return table({
      compact: true,
      rows,
      empty: { icon: "list", title: "Nothing in this period", text: "No postings yet." },
      columns: [
        { key: "code", label: "Code", render: (row) => h("span", { class: "mono small" }, row.code || "") },
        { key: "name", label: "Account" },
        { key: "amount_cents", label: "Amount", align: "right", render: (row) => h("span", { class: "num" }, money(row.amount_cents)) },
      ],
    });
  }

  /* ----------------------------------------------------------------------- */
  /* Load                                                                     */
  /* ----------------------------------------------------------------------- */
  async function load() {
    clear(content);
    content.appendChild(skeletonCards({ label: "Loading the books" }));
    toolbar.classList.toggle("hidden", !["overview", "expenses", "journal", "reports"].includes(state.tab));
    try {
      await loadAccounts(true);
      if (state.tab === "overview") await renderOverview();
      else if (state.tab === "expenses") await renderExpenses();
      else if (state.tab === "bills") await renderBills();
      else if (state.tab === "invoices") await renderInvoices();
      else if (state.tab === "banking") await renderBanking();
      else if (state.tab === "assets") await renderAssets();
      else if (state.tab === "journal") await renderJournal();
      else if (state.tab === "accounts") await renderAccounts();
      else if (state.tab === "reports") await renderReports();
    } catch (error) {
      clear(content);
      content.appendChild(alertBox(error.message, "danger"));
    }
  }

  /* ----------------------------------------------------------------------- */
  /* Overview                                                                 */
  /* ----------------------------------------------------------------------- */
  async function renderOverview() {
    const data = await get("/accounting/overview", { from: state.from, to: state.to });
    clear(content);
    content.appendChild(h("div", { class: "grid grid--kpi mb-4" }, [
      statCard({ label: "Cash & bank", value: money(data.cash_bank_cents), icon: "wallet", foot: "Right now" }),
      statCard({ label: "Revenue", value: money(data.revenue_cents), icon: "trend", foot: "This period" }),
      statCard({ label: "Expenses", value: money(data.expenses_cents), icon: "receipt", foot: "This period" }),
      statCard({
        label: "Net profit", value: money(data.net_profit_cents), icon: "coins",
        tone: data.net_profit_cents >= 0 ? "success" : "warning", foot: "Revenue less expenses",
      }),
      statCard({
        label: "Owed by customers", value: money(data.receivables_cents), icon: "users",
        foot: `${data.open_invoices} open invoice${data.open_invoices === 1 ? "" : "s"}`,
      }),
      statCard({
        label: "Owed to suppliers", value: money(data.payables_cents), icon: "truck",
        foot: `${data.open_bills} open bill${data.open_bills === 1 ? "" : "s"}`,
      }),
      statCard({
        label: "Capital injected", value: money(data.capital_injected_cents), icon: "arrowUp",
        tone: data.capital_injected_cents > 0 ? "info" : "",
        foot: `This period · ${money(data.capital_balance_cents)} total capital`,
      }),
      statCard({ label: "Inventory", value: money(data.inventory_cents), icon: "box", foot: "At cost" }),
      statCard({ label: "Tax due", value: money(data.tax_due_cents), icon: "percent", foot: "Output less input tax" }),
    ]));
    content.appendChild(sectionCard({
      title: "Recent journals",
      subtitle: data.entries_this_period
        ? `${data.entries_this_period} entr${data.entries_this_period === 1 ? "y" : "ies"} this period`
        : "Every sale, refund, expense and document lands here",
      body: table({
        rows: data.recent_entries,
        empty: { icon: "list", title: "No entries yet", text: "Ring up a sale or record an expense — the books fill in automatically." },
        columns: [
          { key: "date", label: "Date", render: (row) => date(row.date) },
          { key: "number", label: "Entry", render: (row) => h("span", { class: "mono small" }, row.number) },
          { key: "memo", label: "Memo", render: (row) => row.memo || "—" },
          { key: "source_type", label: "Source", render: (row) => badge(SOURCE_LABELS[row.source_type] || row.source_type, "info") },
          { key: "total_cents", label: "Amount", align: "right", render: (row) => h("span", { class: "num" }, money(row.total_cents)) },
        ],
      }),
    }));
    if (!data.has_activity && canManage) {
      content.appendChild(h("div", { class: "mt-3" }, alertBox(
        "Books are empty. Ring up a sale, record an expense, or set opening balances under Statements — or press Sync past sales to pull in sales recorded before accounting was switched on.",
        "info",
      )));
    }
  }

  /* ----------------------------------------------------------------------- */
  /* Expenses                                                                 */
  /* ----------------------------------------------------------------------- */
  async function renderExpenses() {
    const { items } = await get("/accounting/expenses", { from: state.from, to: state.to, per_page: 200 });
    clear(content);
    content.appendChild(sectionCard({
      title: "Expenses",
      subtitle: "Rent, utilities, wages and everything else the business spends",
      actions: canManage ? button("Record expense", { variant: "primary", icon: "plus", onClick: openExpenseForm }) : null,
      body: table({
        rows: items,
        empty: { icon: "receipt", title: "No expenses in this period", text: "Record a cost and it posts straight to the ledger." },
        columns: [
          { key: "date", label: "Date", render: (row) => date(row.date) },
          { key: "number", label: "Ref", render: (row) => h("span", { class: "mono small" }, row.number) },
          {
            key: "account", label: "Category",
            render: (row) => h("div", {},
              h("div", { class: "strong" }, row.account),
              row.note ? h("div", { class: "tiny dim" }, row.note) : null),
          },
          { key: "amount_cents", label: "Amount", align: "right", render: (row) => h("span", { class: "num strong" }, money(row.amount_cents)) },
          { key: "paid", label: "Paid", render: (row) => (row.paid ? badge("Paid", "success") : badge("Payable", "warning")) },
          { key: "status", label: "Status", render: (row) => badge(row.status === "void" ? "Void" : "Posted", STATUS_TONES[row.status] || "info") },
          {
            key: "actions", label: "", align: "right",
            render: (row) => (canManage && row.status === "posted"
              ? iconButton("x", { size: "sm", variant: "ghost", danger: true, title: "Void expense", onClick: () => voidExpense(row) })
              : null),
          },
        ],
      }),
    }));
  }

  function openExpenseForm() {
    const expenseOptions = accountOptions(accountsOfType("expense"));
    const cashOptions = accountOptions(cashAccounts());
    const defaultExpense = state.accounts.find((a) => a.system_key === "general_expenses");
    const expenseDate = textInput({ type: "date", value: isoDay() });
    const category = select({
      value: defaultExpense ? String(defaultExpense.id) : (expenseOptions[0]?.value || ""),
      options: expenseOptions,
    });
    const amount = moneyInput({ placeholder: "0.00" });
    const tax = moneyInput({ placeholder: "0.00" });
    const paid = switchControl({ checked: true, label: "Paid now" });
    const payment = select({ value: cashOptions[0]?.value || "", options: cashOptions });
    const reference = textInput({ placeholder: "Receipt no." });
    const note = textInput({ placeholder: "What was it for?" });
    const errorHost = h("div");
    const paymentField = field({ label: "Paid from", control: payment, hint: "Cash or bank account" });
    paid.input.addEventListener("change", () => paymentField.classList.toggle("hidden", !paid.input.checked));
    let instance;
    instance = modal({
      title: "Record expense",
      subtitle: "Posts to the ledger straight away",
      body: h("div", { class: "col gap-4" },
        errorHost,
        formGrid([
          field({ label: "Date", control: expenseDate, required: true }),
          field({ label: "Category", control: category, required: true }),
          field({ label: "Amount (incl. tax)", control: amount, required: true }),
          field({ label: "Tax included", control: tax, hint: "Input tax portion, if any" }),
          paymentField,
          field({ label: "Reference", control: reference }),
        ]),
        field({ label: "Note", control: note }),
        paid),
      footer: [button("Cancel", { onClick: () => instance.close() }),
        saveButton("Record expense", errorHost, async () => {
          await post("/accounting/expenses", {
            date: expenseDate.value,
            account_id: Number(category.value),
            amount: amount.value,
            tax: tax.value || "0",
            paid: paid.input.checked,
            payment_account_id: paid.input.checked ? Number(payment.value) : null,
            reference: reference.value.trim(),
            note: note.value.trim(),
          });
          instance.close();
          toast("Expense recorded.", "success");
          await load();
        })],
    });
  }

  async function voidExpense(row) {
    const ok = await confirmDialog({
      title: `Void ${row.number}?`,
      message: "A reversing journal is posted so the books stay balanced.",
      confirmLabel: "Void expense", danger: true,
    });
    if (!ok) return;
    try {
      await post(`/accounting/expenses/${row.id}/void`, {});
      toast("Expense voided.", "success");
      await load();
    } catch (error) {
      toast(error.message, "error");
    }
  }

  /* ----------------------------------------------------------------------- */
  /* Document line editor (bills & invoices)                                  */
  /* ----------------------------------------------------------------------- */
  function docLinesEditor(options, defaultAccountId) {
    const rowsHost = h("div", { class: "col gap-2" });
    const rows = [];
    function addRow() {
      const account = select({ value: defaultAccountId || options[0]?.value || "", options });
      const description = textInput({ placeholder: "Description" });
      const amount = moneyInput({ placeholder: "0.00" });
      const entry = { account, description, amount };
      const row = h("div", { class: "flex gap-2", style: { alignItems: "flex-end" } },
        h("div", { style: { flex: "1.4" } }, field({ label: "Account", control: account })),
        h("div", { style: { flex: "1.6" } }, field({ label: "Description", control: description })),
        h("div", { style: { width: "130px" } }, field({ label: "Amount", control: amount })),
        iconButton("trash", {
          size: "sm", variant: "ghost", danger: true, title: "Remove line",
          onClick: () => {
            if (rows.length <= 1) return;
            rows.splice(rows.indexOf(entry), 1);
            row.remove();
          },
        }));
      entry.row = row;
      rows.push(entry);
      rowsHost.appendChild(row);
    }
    addRow();
    const el = h("div", { class: "col gap-2" },
      secLabel("Lines"),
      rowsHost,
      button("Add line", { size: "sm", icon: "plus", variant: "ghost", onClick: addRow }));
    return {
      el,
      value: () => rows
        .filter((row) => Number(row.amount.value) > 0)
        .map((row) => ({
          account_id: Number(row.account.value),
          description: row.description.value.trim(),
          amount: row.amount.value,
        })),
    };
  }

  /* ----------------------------------------------------------------------- */
  /* Supplier bills                                                           */
  /* ----------------------------------------------------------------------- */
  async function renderBills() {
    const [{ items }, supplierData] = await Promise.all([
      get("/accounting/bills", { per_page: 200 }),
      get("/company/suppliers").then((res) => res.items || []).catch(() => []),
    ]);
    clear(content);
    content.appendChild(sectionCard({
      title: "Supplier bills",
      subtitle: "What the business owes suppliers for stock and services",
      actions: canManage ? button("New bill", { variant: "primary", icon: "plus", onClick: () => openBillForm(supplierData) }) : null,
      body: table({
        rows: items,
        empty: { icon: "truck", title: "No supplier bills yet", text: "Enter a bill and it posts to Accounts payable until you pay it." },
        columns: [
          { key: "date", label: "Date", render: (row) => date(row.date) },
          {
            key: "number", label: "Bill",
            render: (row) => h("div", {},
              h("div", { class: "mono small" }, row.number),
              row.bill_number ? h("div", { class: "tiny dim" }, row.bill_number) : null),
          },
          { key: "supplier", label: "Supplier", render: (row) => row.supplier || "—" },
          { key: "total_cents", label: "Total", align: "right", render: (row) => h("span", { class: "num" }, money(row.total_cents)) },
          { key: "balance_cents", label: "Owed", align: "right", render: (row) => h("span", { class: "num strong" }, money(row.balance_cents)) },
          { key: "status", label: "Status", render: (row) => badge(row.status, STATUS_TONES[row.status] || "info") },
          {
            key: "actions", label: "", align: "right",
            render: (row) => h("div", { class: "table-actions" },
              canManage && row.balance_cents > 0 && row.status !== "void"
                ? button("Pay", { size: "sm", variant: "primary", onClick: () => openDocPaymentModal({
                  title: `Pay bill ${row.number}`,
                  subtitle: `${row.supplier || "Supplier"} · ${money(row.balance_cents)} outstanding`,
                  endpoint: `/accounting/bills/${row.id}/payments`,
                  maxCents: row.balance_cents,
                  doneMessage: "Payment recorded.",
                }) }) : null,
              canManage && row.status === "open"
                ? iconButton("trash", { size: "sm", variant: "ghost", danger: true, title: "Void bill", onClick: () => voidDoc(`/accounting/bills/${row.id}/void`, `Void ${row.number}?`, "A reversing journal is posted.") })
                : null),
          },
        ],
      }),
    }));
  }

  function openBillForm(suppliers) {
    const supplierOptions = [{ value: "", label: "No supplier" }, ...suppliers.map((s) => ({ value: String(s.id), label: s.name }))];
    const supplier = select({ value: "", options: supplierOptions });
    const billDate = textInput({ type: "date", value: isoDay() });
    const dueDate = textInput({ type: "date" });
    const billNumber = textInput({ placeholder: "Their invoice no." });
    const tax = moneyInput({ placeholder: "0.00" });
    const note = textInput({ placeholder: "Note" });
    const errorHost = h("div");
    const assetExpense = accountsOfType("asset", "expense");
    const defaultAccount = (state.accounts.find((a) => a.system_key === "inventory") || assetExpense[0] || {}).id;
    const editor = docLinesEditor(accountOptions(assetExpense), defaultAccount ? String(defaultAccount) : "");
    let instance;
    instance = modal({
      title: "New supplier bill",
      subtitle: "Posts to Accounts payable until paid",
      size: "lg",
      body: h("div", { class: "col gap-4" },
        errorHost,
        formGrid([
          field({ label: "Supplier", control: supplier }),
          field({ label: "Bill date", control: billDate, required: true }),
          field({ label: "Due date", control: dueDate }),
          field({ label: "Their reference", control: billNumber }),
          field({ label: "Tax (input)", control: tax }),
          field({ label: "Note", control: note }),
        ]),
        editor.el),
      footer: [button("Cancel", { onClick: () => instance.close() }),
        saveButton("Post bill", errorHost, async () => {
          const lines = editor.value();
          if (!lines.length) throw new Error("Add at least one line with an amount.");
          await post("/accounting/bills", {
            supplier_id: supplier.value ? Number(supplier.value) : null,
            date: billDate.value,
            due_date: dueDate.value || null,
            bill_number: billNumber.value.trim(),
            tax: tax.value || "0",
            note: note.value.trim(),
            lines,
          });
          instance.close();
          toast("Bill posted.", "success");
          await load();
        })],
    });
  }

  function openDocPaymentModal({ title, subtitle, endpoint, maxCents, doneMessage }) {
    const cashOptions = accountOptions(cashAccounts());
    const payDate = textInput({ type: "date", value: isoDay() });
    const amount = moneyInput({ value: (maxCents / 100).toFixed(2) });
    const account = select({ value: cashOptions[0]?.value || "", options: cashOptions });
    const reference = textInput({ placeholder: "Reference" });
    const errorHost = h("div");
    let instance;
    instance = modal({
      title, subtitle,
      body: h("div", { class: "col gap-4" },
        errorHost,
        formGrid([
          field({ label: "Date", control: payDate, required: true }),
          field({ label: "Amount", control: amount, required: true }),
          field({ label: "Account", control: account, required: true }),
          field({ label: "Reference", control: reference }),
        ])),
      footer: [button("Cancel", { onClick: () => instance.close() }),
        saveButton("Save payment", errorHost, async () => {
          await post(endpoint, {
            date: payDate.value,
            amount: amount.value,
            account_id: Number(account.value),
            reference: reference.value.trim(),
          });
          instance.close();
          toast(doneMessage, "success");
          await load();
        })],
    });
  }

  async function voidDoc(endpoint, title, message) {
    const ok = await confirmDialog({ title, message, confirmLabel: "Void", danger: true });
    if (!ok) return;
    try {
      await post(endpoint, {});
      toast("Document voided.", "success");
      await load();
    } catch (error) {
      toast(error.message, "error");
    }
  }

  /* ----------------------------------------------------------------------- */
  /* Customer invoices                                                        */
  /* ----------------------------------------------------------------------- */
  async function renderInvoices() {
    const [{ items }, customerData] = await Promise.all([
      get("/accounting/invoices", { per_page: 200 }),
      get("/customers", { per_page: 200 }).then((res) => res.items || []).catch(() => []),
    ]);
    clear(content);
    content.appendChild(sectionCard({
      title: "Customer invoices",
      subtitle: "Money customers owe you — track it and record receipts",
      actions: canManage ? button("New invoice", { variant: "primary", icon: "plus", onClick: () => openInvoiceForm(customerData) }) : null,
      body: table({
        rows: items,
        empty: { icon: "note", title: "No customer invoices yet", text: "Invoice a customer on account and it posts to Accounts receivable." },
        columns: [
          { key: "date", label: "Date", render: (row) => date(row.date) },
          { key: "number", label: "Invoice", render: (row) => h("span", { class: "mono small" }, row.number) },
          { key: "customer", label: "Customer", render: (row) => row.customer || "—" },
          { key: "total_cents", label: "Total", align: "right", render: (row) => h("span", { class: "num" }, money(row.total_cents)) },
          { key: "balance_cents", label: "Outstanding", align: "right", render: (row) => h("span", { class: "num strong" }, money(row.balance_cents)) },
          { key: "status", label: "Status", render: (row) => badge(row.status, STATUS_TONES[row.status] || "info") },
          {
            key: "actions", label: "", align: "right",
            render: (row) => h("div", { class: "table-actions" },
              canManage && row.balance_cents > 0 && row.status !== "void"
                ? button("Receive", { size: "sm", variant: "primary", onClick: () => openDocPaymentModal({
                  title: `Receipt for ${row.number}`,
                  subtitle: `${row.customer || "Customer"} · ${money(row.balance_cents)} outstanding`,
                  endpoint: `/accounting/invoices/${row.id}/payments`,
                  maxCents: row.balance_cents,
                  doneMessage: "Payment recorded.",
                }) }) : null,
              canManage && row.status === "open"
                ? iconButton("trash", { size: "sm", variant: "ghost", danger: true, title: "Void invoice", onClick: () => voidDoc(`/accounting/invoices/${row.id}/void`, `Void ${row.number}?`, "A reversing journal is posted.") })
                : null),
          },
        ],
      }),
    }));
  }

  function openInvoiceForm(customers) {
    const customerOptions = customers.map((c) => ({ value: String(c.id), label: c.name }));
    if (!customerOptions.length) {
      toast("Add a customer first, then invoice them.", "warning");
      return;
    }
    const customer = select({ value: customerOptions[0]?.value || "", options: customerOptions });
    const invoiceDate = textInput({ type: "date", value: isoDay() });
    const dueDate = textInput({ type: "date" });
    const tax = moneyInput({ placeholder: "0.00" });
    const note = textInput({ placeholder: "Note" });
    const errorHost = h("div");
    const incomeAccounts = accountsOfType("income");
    const defaultAccount = (state.accounts.find((a) => a.system_key === "sales") || incomeAccounts[0] || {}).id;
    const editor = docLinesEditor(accountOptions(incomeAccounts), defaultAccount ? String(defaultAccount) : "");
    let instance;
    instance = modal({
      title: "New customer invoice",
      subtitle: "Posts to Accounts receivable until paid",
      size: "lg",
      body: h("div", { class: "col gap-4" },
        errorHost,
        formGrid([
          field({ label: "Customer", control: customer, required: true }),
          field({ label: "Invoice date", control: invoiceDate, required: true }),
          field({ label: "Due date", control: dueDate }),
          field({ label: "Tax (output)", control: tax }),
          field({ label: "Note", control: note }),
        ]),
        editor.el),
      footer: [button("Cancel", { onClick: () => instance.close() }),
        saveButton("Post invoice", errorHost, async () => {
          const lines = editor.value();
          if (!lines.length) throw new Error("Add at least one line with an amount.");
          await post("/accounting/invoices", {
            customer_id: Number(customer.value),
            date: invoiceDate.value,
            due_date: dueDate.value || null,
            tax: tax.value || "0",
            note: note.value.trim(),
            lines,
          });
          instance.close();
          toast("Invoice posted.", "success");
          await load();
        })],
    });
  }

  /* ----------------------------------------------------------------------- */
  /* Banking                                                                  */
  /* ----------------------------------------------------------------------- */
  async function renderBanking() {
    const { items } = await get("/accounting/bank");
    clear(content);
    content.appendChild(sectionCard({
      title: "Cash & bank",
      subtitle: "Every account money moves through",
      actions: canManage ? button("Transfer", { icon: "refresh", onClick: openTransferForm }) : null,
      body: table({
        rows: items,
        empty: { icon: "building", title: "No cash or bank accounts", text: "Add one in the chart of accounts." },
        columns: [
          {
            key: "name", label: "Account",
            render: (row) => h("div", {},
              h("div", { class: "strong" }, row.name),
              h("div", { class: "tiny dim mono" }, row.code)),
          },
          { key: "balance_cents", label: "Balance", align: "right", render: (row) => h("span", { class: "num strong" }, money(row.balance_cents)) },
          {
            key: "last", label: "Last reconciled",
            render: (row) => (row.last_reconciliation
              ? h("div", {},
                badge(row.last_reconciliation.status === "completed" ? "Reconciled" : "In progress",
                  row.last_reconciliation.status === "completed" ? "success" : "warning"),
                h("span", { class: "tiny dim" }, ` ${date(row.last_reconciliation.statement_date)}`))
              : h("span", { class: "dim" }, "Never")),
          },
          {
            key: "actions", label: "", align: "right",
            render: (row) => button(state.bankAccountId === row.id ? "Close statement" : "Statement & reconcile", {
              size: "sm", variant: "ghost",
              onClick: () => { state.bankAccountId = state.bankAccountId === row.id ? null : row.id; renderBanking(); },
            }),
          },
        ],
      }),
    }));
    if (state.bankAccountId) await renderBankStatementPanel(state.bankAccountId);
  }

  async function renderBankStatementPanel(accountId) {
    const data = await get(`/accounting/bank/${accountId}/statement`, { date: state.bankDate });
    const ticked = new Set();
    const dateInput = textInput({ type: "date", value: state.bankDate });
    dateInput.addEventListener("change", () => { state.bankDate = dateInput.value || isoDay(); renderBanking(); });
    const statementInput = moneyInput({ placeholder: "0.00" });
    const clearedTotal = h("span", { class: "num strong" }, money(data.cleared_balance_cents));
    const updateCleared = () => {
      let total = data.rows.filter((row) => row.cleared).reduce((sum, row) => sum + row.debit_cents - row.credit_cents, 0);
      for (const row of data.rows) {
        if (!row.cleared && ticked.has(row.id)) total += row.debit_cents - row.credit_cents;
      }
      clearedTotal.textContent = money(total);
    };
    const errorHost = h("div");
    const rows = data.rows.map((row) => {
      const box = h("input", {
        type: "checkbox",
        checked: row.cleared,
        disabled: row.cleared || !canManage,
        onChange: () => {
          if (box.checked) ticked.add(row.id); else ticked.delete(row.id);
          updateCleared();
        },
      });
      return { ...row, box };
    });
    const panel = h("div", { class: "mt-4" }, sectionCard({
      title: `Statement · ${data.account.name}`,
      subtitle: `Book balance ${money(data.book_balance_cents)} · tick the lines on the statement`,
      body: h("div", { class: "col gap-3" },
        errorHost,
        h("div", { class: "flex gap-3", style: { flexWrap: "wrap", alignItems: "flex-end" } },
          h("div", { style: { width: "160px" } }, field({ label: "Statement date", control: dateInput })),
          h("div", { style: { width: "160px" } }, field({ label: "Statement balance", control: statementInput })),
          h("div", { class: "small" }, "Cleared: ", clearedTotal)),
        table({
          compact: true,
          rows,
          empty: { icon: "building", title: "No movements yet", text: "Post sales, expenses or a transfer to see them here." },
          columns: [
            { key: "box", label: "", width: "34px", render: (row) => row.box },
            { key: "date", label: "Date", render: (row) => date(row.date) },
            { key: "number", label: "Entry", render: (row) => h("span", { class: "mono small" }, row.number) },
            { key: "memo", label: "Memo", render: (row) => h("div", {}, row.memo || "—", row.cleared ? h("span", { class: "tiny dim" }, " · cleared") : null) },
            { key: "debit_cents", label: "In", align: "right", render: (row) => (row.debit_cents ? h("span", { class: "num" }, money(row.debit_cents)) : "") },
            { key: "credit_cents", label: "Out", align: "right", render: (row) => (row.credit_cents ? h("span", { class: "num" }, money(row.credit_cents)) : "") },
            { key: "balance_cents", label: "Balance", align: "right", render: (row) => h("span", { class: "num" }, money(row.balance_cents)) },
          ],
        }),
        canManage ? h("div", { class: "flex justify-end" }, saveButton("Save reconciliation", errorHost, async () => {
          const cleared = [
            ...data.rows.filter((row) => row.cleared).map((row) => row.id),
            ...Array.from(ticked),
          ];
          const result = await post("/accounting/bank/reconciliations", {
            account_id: data.account.id,
            statement_date: state.bankDate,
            statement_balance: statementInput.value || "0",
            cleared_line_ids: Array.from(new Set(cleared)),
          });
          toast(result.item.status === "completed"
            ? "Reconciled — the books agree with the statement."
            : "Saved — still not matching the statement balance.", result.item.status === "completed" ? "success" : "warning");
          await renderBanking();
        })) : null,
      ),
    }));
    content.appendChild(panel);
  }

  function openTransferForm() {
    const cashOptions = accountOptions(cashAccounts());
    const fromAccount = select({ value: cashOptions[0]?.value || "", options: cashOptions });
    const toAccount = select({ value: cashOptions[1]?.value || cashOptions[0]?.value || "", options: cashOptions });
    const amount = moneyInput({ placeholder: "0.00" });
    const transferDate = textInput({ type: "date", value: isoDay() });
    const note = textInput({ placeholder: "e.g. Till float" });
    const errorHost = h("div");
    let instance;
    instance = modal({
      title: "Transfer between accounts",
      subtitle: "Move money without changing profit",
      body: h("div", { class: "col gap-4" },
        errorHost,
        formGrid([
          field({ label: "From", control: fromAccount, required: true }),
          field({ label: "To", control: toAccount, required: true }),
          field({ label: "Amount", control: amount, required: true }),
          field({ label: "Date", control: transferDate, required: true }),
        ]),
        field({ label: "Note", control: note })),
      footer: [button("Cancel", { onClick: () => instance.close() }),
        saveButton("Transfer", errorHost, async () => {
          await post("/accounting/bank/transfers", {
            from_account_id: Number(fromAccount.value),
            to_account_id: Number(toAccount.value),
            amount: amount.value,
            date: transferDate.value,
            note: note.value.trim(),
          });
          instance.close();
          toast("Transfer posted.", "success");
          await load();
        })],
    });
  }

  /* ----------------------------------------------------------------------- */
  /* Fixed assets                                                             */
  /* ----------------------------------------------------------------------- */
  async function renderAssets() {
    const { items } = await get("/accounting/assets");
    clear(content);
    content.appendChild(sectionCard({
      title: "Fixed assets",
      subtitle: "Equipment, vehicles and fittings that wear out over time",
      actions: canManage ? button("Add asset", { variant: "primary", icon: "plus", onClick: openAssetForm }) : null,
      body: table({
        rows: items,
        empty: { icon: "box", title: "No fixed assets yet", text: "Add equipment or vehicles and depreciate them monthly." },
        columns: [
          {
            key: "name", label: "Asset",
            render: (row) => h("div", {},
              h("div", { class: "strong" }, row.name),
              h("div", { class: "tiny dim" },
                [row.category, `Bought ${date(row.purchase_date)}`, `${row.useful_life_months} mo`].filter(Boolean).join(" · "))),
          },
          { key: "cost_cents", label: "Cost", align: "right", render: (row) => h("span", { class: "num" }, money(row.cost_cents)) },
          { key: "accumulated_cents", label: "Depreciated", align: "right", render: (row) => h("span", { class: "num" }, money(row.accumulated_cents)) },
          { key: "book_value_cents", label: "Book value", align: "right", render: (row) => h("span", { class: "num strong" }, money(row.book_value_cents)) },
          {
            key: "status", label: "Status",
            render: (row) => (row.status === "active"
              ? badge("Active", "success")
              : badge(`Disposed ${date(row.disposed_on)}`, "danger")),
          },
          {
            key: "actions", label: "", align: "right",
            render: (row) => (row.status === "active" && canManage
              ? h("div", { class: "table-actions" },
                button("Depreciate", { size: "sm", variant: "ghost", onClick: () => openDepreciateForm(row) }),
                button("Dispose", { size: "sm", variant: "ghost", danger: true, onClick: () => openDisposeForm(row) }))
              : null),
          },
        ],
      }),
    }));
  }

  function openAssetForm() {
    const cashOptions = accountOptions(cashAccounts());
    const name = textInput({ placeholder: "e.g. Delivery bike" });
    const category = textInput({ placeholder: "Vehicle, equipment…" });
    const purchaseDate = textInput({ type: "date", value: isoDay() });
    const cost = moneyInput({ placeholder: "0.00" });
    const salvage = moneyInput({ placeholder: "0.00" });
    const life = textInput({ type: "number", value: "60", min: "1", max: "600" });
    const payment = select({
      value: cashOptions[0]?.value || "",
      options: [...cashOptions, { value: "", label: "On credit (Accounts payable)" }],
    });
    const errorHost = h("div");
    let instance;
    instance = modal({
      title: "Add fixed asset",
      subtitle: "Posts the purchase and sets up monthly depreciation",
      body: h("div", { class: "col gap-4" },
        errorHost,
        formGrid([
          field({ label: "Name", control: name, required: true }),
          field({ label: "Category", control: category }),
          field({ label: "Purchase date", control: purchaseDate, required: true }),
          field({ label: "Cost", control: cost, required: true }),
          field({ label: "Salvage value", control: salvage, hint: "What it will be worth at the end" }),
          field({ label: "Useful life (months)", control: life, required: true }),
          field({ label: "Paid from", control: payment, hint: "Leave on credit to owe it via Accounts payable" }),
        ])),
      footer: [button("Cancel", { onClick: () => instance.close() }),
        saveButton("Add asset", errorHost, async () => {
          await post("/accounting/assets", {
            name: name.value.trim(),
            category: category.value.trim(),
            purchase_date: purchaseDate.value,
            cost: cost.value,
            salvage: salvage.value || "0",
            useful_life_months: Number(life.value) || 60,
            payment_account_id: payment.value ? Number(payment.value) : null,
            on_credit: !payment.value,
          });
          instance.close();
          toast("Asset added.", "success");
          await load();
        })],
    });
  }

  function openDepreciateForm(asset) {
    const through = textInput({ type: "date", value: isoDay() });
    const errorHost = h("div");
    let instance;
    instance = modal({
      title: `Depreciate ${asset.name}`,
      subtitle: `${money(asset.monthly_depreciation_cents)} per month · book value ${money(asset.book_value_cents)}`,
      body: h("div", { class: "col gap-4" },
        errorHost,
        field({ label: "Post depreciation through", control: through, hint: "Each full month since the last run is posted separately", required: true })),
      footer: [button("Cancel", { onClick: () => instance.close() }),
        saveButton("Post depreciation", errorHost, async () => {
          const result = await post(`/accounting/assets/${asset.id}/depreciate`, { through: through.value });
          instance.close();
          const posted = result.entries.reduce((sum, entry) => sum + entry.total_cents, 0);
          toast(posted ? `Posted ${money(posted)} of depreciation.` : "Nothing new to depreciate yet.", posted ? "success" : "warning");
          await load();
        })],
    });
  }

  function openDisposeForm(asset) {
    const disposeDate = textInput({ type: "date", value: isoDay() });
    const proceeds = moneyInput({ placeholder: "0.00" });
    const cashOptions = accountOptions(cashAccounts());
    const account = select({ value: cashOptions[0]?.value || "", options: cashOptions });
    const errorHost = h("div");
    let instance;
    instance = modal({
      title: `Dispose of ${asset.name}`,
      subtitle: `Book value ${money(asset.book_value_cents)} · any gain or loss posts automatically`,
      body: h("div", { class: "col gap-4" },
        errorHost,
        formGrid([
          field({ label: "Disposal date", control: disposeDate, required: true }),
          field({ label: "Proceeds", control: proceeds, hint: "Leave zero if scrapped" }),
          field({ label: "Received into", control: account }),
        ])),
      footer: [button("Cancel", { onClick: () => instance.close() }),
        saveButton("Dispose asset", errorHost, async () => {
          await post(`/accounting/assets/${asset.id}/dispose`, {
            date: disposeDate.value,
            proceeds: proceeds.value || "0",
            account_id: Number(account.value),
          });
          instance.close();
          toast("Asset disposed.", "success");
          await load();
        })],
    });
  }

  /* ----------------------------------------------------------------------- */
  /* Journal                                                                  */
  /* ----------------------------------------------------------------------- */
  async function renderJournal() {
    const data = await get("/accounting/journal", { from: state.from, to: state.to, per_page: 40, page: state.journalPage });
    clear(content);
    content.appendChild(sectionCard({
      title: "Journal",
      subtitle: "Every debit and credit, newest first",
      actions: canManage ? button("New journal", { variant: "primary", icon: "plus", onClick: openJournalForm }) : null,
      body: h("div", {},
        table({
          rows: data.items,
          empty: { icon: "list", title: "No journal entries in this period", text: "Widen the dates or post a manual journal." },
          columns: [
            { key: "date", label: "Date", render: (row) => date(row.date) },
            { key: "number", label: "Entry", render: (row) => h("span", { class: "mono small" }, row.number) },
            {
              key: "memo", label: "Memo",
              render: (row) => h("div", {},
                h("div", { class: "strong" }, row.memo || "—"),
                row.reference ? h("div", { class: "tiny dim" }, row.reference) : null),
            },
            {
              key: "source_type", label: "Source",
              render: (row) => h("div", { class: "flex gap-1" },
                badge(SOURCE_LABELS[row.source_type] || row.source_type, "info"),
                row.reversed ? badge("Reversed", "warning") : null),
            },
            { key: "total_cents", label: "Amount", align: "right", render: (row) => h("span", { class: "num" }, money(row.total_cents)) },
            {
              key: "actions", label: "", align: "right",
              render: (row) => h("div", { class: "table-actions" },
                iconButton("eye", { size: "sm", variant: "ghost", title: "View entry", onClick: () => viewJournalEntry(row.id) }),
                canManage && !row.reversed && row.source_type !== "reversal" && !row.source_type.endsWith("_void")
                  ? iconButton("rotate", { size: "sm", variant: "ghost", title: "Reverse entry", onClick: () => reverseJournal(row) })
                  : null),
            },
          ],
        }),
        pagination(data.meta, (page) => { state.journalPage = page; renderJournal(); })),
    }));
  }

  async function viewJournalEntry(entryId) {
    try {
      const { item } = await get(`/accounting/journal/${entryId}`);
      const instance = modal({
        title: item.number,
        subtitle: `${date(item.date)} · ${SOURCE_LABELS[item.source_type] || item.source_type}`,
        size: "lg",
        body: h("div", { class: "col gap-3" },
          h("div", { class: "strong" }, item.memo || "—"),
          table({
            compact: true,
            rows: item.lines,
            columns: [
              { key: "code", label: "Code", render: (row) => h("span", { class: "mono small" }, row.code) },
              { key: "account", label: "Account" },
              { key: "memo", label: "Memo", render: (row) => row.memo || "" },
              { key: "debit_cents", label: "Debit", align: "right", render: (row) => (row.debit_cents ? h("span", { class: "num" }, money(row.debit_cents)) : "") },
              { key: "credit_cents", label: "Credit", align: "right", render: (row) => (row.credit_cents ? h("span", { class: "num" }, money(row.credit_cents)) : "") },
            ],
          }),
          h("div", { class: "tiny dim" },
            [`Total ${money(item.total_cents)}`, item.reference ? `Ref ${item.reference}` : "", item.created_by ? `by ${item.created_by}` : ""]
              .filter(Boolean).join(" · "))),
        footer: [button("Close", { onClick: () => instance.close() })],
      });
    } catch (error) {
      toast(error.message, "error");
    }
  }

  async function reverseJournal(row) {
    const ok = await confirmDialog({
      title: `Reverse ${row.number}?`,
      message: "A mirror-image entry is posted. Nothing is deleted.",
      confirmLabel: "Reverse entry", danger: true,
    });
    if (!ok) return;
    try {
      await post(`/accounting/journal/${row.id}/reverse`, {});
      toast("Reversal posted.", "success");
      await load();
    } catch (error) {
      toast(error.message, "error");
    }
  }

  function openJournalForm() {
    const options = accountOptions(state.accounts.filter((a) => a.is_active));
    const entryDate = textInput({ type: "date", value: isoDay() });
    const memo = textInput({ placeholder: "What is this entry for?" });
    const reference = textInput({ placeholder: "Reference" });
    const rowsHost = h("div", { class: "col gap-2" });
    const rows = [];
    const totalsHost = h("div", { class: "tiny dim" });
    const readCents = (value) => Math.round((Number(String(value || "0").replace(/,/g, "")) || 0) * 100);
    function refreshTotals() {
      const debit = rows.reduce((sum, row) => sum + readCents(row.debit.value), 0);
      const credit = rows.reduce((sum, row) => sum + readCents(row.credit.value), 0);
      const diff = debit - credit;
      totalsHost.textContent = `Debits ${money(debit)} · Credits ${money(credit)} · ${
        diff === 0 ? "Balanced" : `Out by ${money(Math.abs(diff))}`}`;
    }
    function addRow() {
      const account = select({ value: options[0]?.value || "", options });
      const lineMemo = textInput({ placeholder: "Line note" });
      const debit = moneyInput({ placeholder: "0.00" });
      const credit = moneyInput({ placeholder: "0.00" });
      debit.addEventListener("input", refreshTotals);
      credit.addEventListener("input", refreshTotals);
      const entry = { account, lineMemo, debit, credit };
      const row = h("div", { class: "flex gap-2", style: { alignItems: "flex-end" } },
        h("div", { style: { flex: "1.5" } }, field({ label: "Account", control: account })),
        h("div", { style: { flex: "1.3" } }, field({ label: "Memo", control: lineMemo })),
        h("div", { style: { width: "115px" } }, field({ label: "Debit", control: debit })),
        h("div", { style: { width: "115px" } }, field({ label: "Credit", control: credit })),
        iconButton("trash", {
          size: "sm", variant: "ghost", danger: true, title: "Remove line",
          onClick: () => {
            if (rows.length <= 2) return;
            rows.splice(rows.indexOf(entry), 1);
            row.remove();
            refreshTotals();
          },
        }));
      entry.row = row;
      rows.push(entry);
      rowsHost.appendChild(row);
      refreshTotals();
    }
    addRow();
    addRow();
    const errorHost = h("div");
    let instance;
    instance = modal({
      title: "New journal entry",
      subtitle: "Debits must equal credits",
      size: "lg",
      body: h("div", { class: "col gap-4" },
        errorHost,
        formGrid([
          field({ label: "Date", control: entryDate, required: true }),
          field({ label: "Reference", control: reference }),
        ]),
        field({ label: "Memo", control: memo }),
        h("div", { class: "col gap-2" },
          secLabel("Lines"),
          rowsHost,
          h("div", { class: "flex justify-between", style: { alignItems: "center" } },
            button("Add line", { size: "sm", icon: "plus", variant: "ghost", onClick: () => addRow() }),
            totalsHost))),
      footer: [button("Cancel", { onClick: () => instance.close() }),
        saveButton("Post entry", errorHost, async () => {
          const lines = rows
            .map((row) => ({
              account_id: Number(row.account.value),
              memo: row.lineMemo.value.trim(),
              debit: row.debit.value || "0",
              credit: row.credit.value || "0",
            }))
            .filter((line) => readCents(line.debit) > 0 || readCents(line.credit) > 0);
          const debit = lines.reduce((sum, line) => sum + readCents(line.debit), 0);
          const credit = lines.reduce((sum, line) => sum + readCents(line.credit), 0);
          if (!lines.length) throw new Error("Add at least one debit and one credit line.");
          if (debit !== credit) throw new Error(`Debits and credits must match (out by ${money(Math.abs(debit - credit))}).`);
          await post("/accounting/journal", {
            date: entryDate.value,
            memo: memo.value.trim(),
            reference: reference.value.trim(),
            lines,
          });
          instance.close();
          toast("Journal posted.", "success");
          await load();
        })],
    });
  }

  /* ----------------------------------------------------------------------- */
  /* Chart of accounts                                                        */
  /* ----------------------------------------------------------------------- */
  async function renderAccounts() {
    clear(content);
    content.appendChild(sectionCard({
      title: "Chart of accounts",
      subtitle: "Every account the books are kept in",
      actions: canManage ? button("Add account", { variant: "primary", icon: "plus", onClick: () => openAccountForm(null) }) : null,
      body: table({
        rows: state.accounts,
        columns: [
          { key: "code", label: "Code", render: (row) => h("span", { class: "mono small" }, row.code) },
          {
            key: "name", label: "Name",
            render: (row) => h("div", {},
              h("div", { class: "strong" }, row.name),
              row.description ? h("div", { class: "tiny dim" }, row.description) : null),
          },
          { key: "type", label: "Type", render: (row) => badge(TYPE_LABELS[row.type] || row.type, TYPE_TONES[row.type] || "") },
          { key: "balance_cents", label: "Balance", align: "right", render: (row) => h("span", { class: "num" }, money(row.balance_cents)) },
          {
            key: "is_active", label: "Status",
            render: (row) => (!row.is_active
              ? badge("Inactive")
              : row.is_system ? badge(row.is_cash ? "System · cash" : "System", "info") : badge("Active", "success")),
          },
          {
            key: "actions", label: "", align: "right",
            render: (row) => (canManage
              ? iconButton("edit", { size: "sm", variant: "ghost", title: "Edit account", onClick: () => openAccountForm(row) })
              : null),
          },
        ],
      }),
    }));
  }

  function openAccountForm(account) {
    const editing = Boolean(account);
    const code = textInput({ value: account?.code || "", placeholder: "e.g. 6950" });
    const name = textInput({ value: account?.name || "", placeholder: "Account name" });
    const type = select({ value: account?.type || "expense", options: ACCOUNT_TYPES });
    const description = textInput({ value: account?.description || "", placeholder: "What is this account for?" });
    const isCash = switchControl({ checked: Boolean(account?.is_cash), label: "Cash or bank account (reconcilable)" });
    const isActive = switchControl({ checked: account ? account.is_active : true, label: "Active" });
    const errorHost = h("div");
    const controls = [
      !editing ? field({ label: "Code", control: code, required: true }) : null,
      field({ label: "Name", control: name, required: true }),
      !editing ? field({ label: "Type", control: type, required: true }) : null,
      field({ label: "Description", control: description }),
      !editing || !account?.is_system ? isCash : null,
      editing && !account?.is_system ? isActive : null,
    ].filter(Boolean);
    if (editing && account?.system_key) {
      type.disabled = true;
      code.disabled = true;
    }
    let instance;
    instance = modal({
      title: editing ? `Edit ${account.code} ${account.name}` : "Add account",
      subtitle: editing && account.system_key ? "System accounts can be renamed but not deactivated" : "Add a custom account to the books",
      body: h("div", { class: "col gap-4" }, errorHost, h("div", { class: "col gap-3" }, controls)),
      footer: [button("Cancel", { onClick: () => instance.close() }),
        saveButton(editing ? "Save account" : "Add account", errorHost, async () => {
          if (editing) {
            const payload = { name: name.value.trim(), description: description.value.trim() };
            if (!account.is_system) payload.is_active = isActive.input.checked;
            if (account.type === "asset" && !account.is_system) payload.is_cash = isCash.input.checked;
            await patch(`/accounting/accounts/${account.id}`, payload);
          } else {
            await post("/accounting/accounts", {
              code: code.value.trim(),
              name: name.value.trim(),
              type: type.value,
              description: description.value.trim(),
              is_cash: isCash.input.checked && type.value === "asset",
            });
          }
          instance.close();
          toast(editing ? "Account updated." : "Account added.", "success");
          await load();
        })],
    });
  }

  /* ----------------------------------------------------------------------- */
  /* Statements                                                               */
  /* ----------------------------------------------------------------------- */
  async function renderReports() {
    clear(content);
    if (!state.ledgerAccountId) {
      const preferred = state.accounts.find((a) => a.system_key === "sales") || state.accounts[0];
      state.ledgerAccountId = preferred ? String(preferred.id) : "";
    }
    const chips = h("div", { class: "chips mb-4" });
    for (const report of REPORTS) {
      chips.appendChild(h("button", {
        class: `chip${state.report === report.key ? " is-active" : ""}`,
        type: "button",
        onClick: () => { state.report = report.key; renderReports(); },
      }, report.label));
    }
    content.appendChild(chips);
    const host = h("div");
    content.appendChild(host);
    const period = { from: state.from, to: state.to };

    if (state.report === "profit-loss") {
      const data = await get("/accounting/reports/profit-loss", period);
      host.appendChild(sectionCard({
        title: "Profit & loss",
        subtitle: `${date(data.from)} → ${date(data.to)}`,
        body: h("div", { class: "col gap-4" },
          h("div", {}, secLabel("Income"), statementTable(data.income, data.income_total_cents, "Total income"),
            h("div", { class: "change-due mt-2" }, h("span", {}, "Total income"), h("span", { class: "num strong" }, money(data.income_total_cents)))),
          h("div", {}, secLabel("Expenses"), statementTable(data.expenses, data.expense_total_cents, "Total expenses"),
            h("div", { class: "change-due mt-2" }, h("span", {}, "Total expenses"), h("span", { class: "num strong" }, money(data.expense_total_cents)))),
          h("div", {
            class: "change-due",
            style: data.net_profit_cents < 0
              ? { background: "var(--danger-soft)", color: "var(--danger)" }
              : {},
          }, h("span", { class: "strong" }, "Net profit"), h("span", { class: "num strong" }, money(data.net_profit_cents)))),
      }));
    } else if (state.report === "balance-sheet") {
      const data = await get("/accounting/reports/balance-sheet", { as_of: state.to });
      host.appendChild(sectionCard({
        title: "Balance sheet",
        subtitle: `As of ${date(data.as_of)}`,
        actions: data.balanced ? badge("Balanced", "success") : badge(`Out by ${money(Math.abs(data.difference_cents))}`, "danger"),
        body: h("div", { class: "col gap-4" },
          h("div", {}, secLabel("Assets"), statementTable(data.assets),
            h("div", { class: "change-due mt-2" }, h("span", {}, "Total assets"), h("span", { class: "num strong" }, money(data.asset_total_cents)))),
          h("div", {}, secLabel("Liabilities"), statementTable(data.liabilities),
            h("div", { class: "change-due mt-2" }, h("span", {}, "Total liabilities"), h("span", { class: "num strong" }, money(data.liability_total_cents)))),
          h("div", {}, secLabel("Equity"), statementTable(data.equity),
            h("div", { class: "change-due mt-2" }, h("span", {}, "Total equity"), h("span", { class: "num strong" }, money(data.equity_total_cents)))),
          h("div", { class: "change-due" }, h("span", { class: "strong" }, "Liabilities + equity"), h("span", { class: "num strong" }, money(data.liability_total_cents + data.equity_total_cents)))),
      }));
    } else if (state.report === "trial-balance") {
      const data = await get("/accounting/reports/trial-balance", { as_of: state.to });
      host.appendChild(sectionCard({
        title: "Trial balance",
        subtitle: `As of ${date(data.as_of)}`,
        actions: data.balanced ? badge("Balanced", "success") : badge("Out of balance", "danger"),
        body: h("div", {},
          table({
            rows: data.rows,
            empty: { icon: "list", title: "Nothing to show", text: "No postings up to this date." },
            columns: [
              { key: "code", label: "Code", render: (row) => h("span", { class: "mono small" }, row.code) },
              { key: "name", label: "Account" },
              { key: "type", label: "Type", render: (row) => badge(TYPE_LABELS[row.type] || row.type, TYPE_TONES[row.type] || "") },
              { key: "debit_cents", label: "Debit", align: "right", render: (row) => (row.debit_cents ? h("span", { class: "num" }, money(row.debit_cents)) : "") },
              { key: "credit_cents", label: "Credit", align: "right", render: (row) => (row.credit_cents ? h("span", { class: "num" }, money(row.credit_cents)) : "") },
            ],
          }),
          h("div", { class: "change-due mt-3" },
            h("span", {}, `Total debit ${money(data.totals.debit_cents)} · credit ${money(data.totals.credit_cents)}`),
            h("span", { class: "num strong" }, data.balanced ? "Balanced" : "Check"))),
      }));
    } else if (state.report === "general-ledger") {
      const selectEl = select({
        value: state.ledgerAccountId,
        options: state.accounts.map((a) => ({ value: String(a.id), label: `${a.code} · ${a.name}` })),
        onChange: () => { state.ledgerAccountId = selectEl.value; renderReports(); },
      });
      host.appendChild(h("div", { class: "mb-3", style: { maxWidth: "360px" } },
        field({ label: "Account", control: selectEl })));
      if (state.ledgerAccountId) {
        const data = await get("/accounting/reports/general-ledger", {
          account_id: state.ledgerAccountId, ...period,
        });
        host.appendChild(sectionCard({
          title: `General ledger · ${data.account.name}`,
          subtitle: `${date(data.from)} → ${date(data.to)} · opening ${money(data.opening_cents)} · closing ${money(data.closing_cents)}`,
          body: table({
            compact: true,
            rows: data.rows,
            empty: { icon: "list", title: "No movements", text: "This account had no postings in the period." },
            columns: [
              { key: "date", label: "Date", render: (row) => date(row.date) },
              { key: "number", label: "Entry", render: (row) => h("span", { class: "mono small" }, row.number) },
              { key: "memo", label: "Memo", render: (row) => row.memo || "—" },
              { key: "debit_cents", label: "Debit", align: "right", render: (row) => (row.debit_cents ? h("span", { class: "num" }, money(row.debit_cents)) : "") },
              { key: "credit_cents", label: "Credit", align: "right", render: (row) => (row.credit_cents ? h("span", { class: "num" }, money(row.credit_cents)) : "") },
              { key: "balance_cents", label: "Balance", align: "right", render: (row) => h("span", { class: "num" }, money(row.balance_cents)) },
            ],
          }),
        }));
      }
    } else if (state.report === "cash-flow") {
      const data = await get("/accounting/reports/cash-flow", period);
      host.appendChild(sectionCard({
        title: "Cash flow",
        subtitle: `${date(data.from)} → ${date(data.to)} · opening ${money(data.opening_total_cents)} → closing ${money(data.closing_total_cents)}`,
        body: h("div", { class: "col gap-4" },
          table({
            compact: true,
            rows: data.rows,
            empty: { icon: "wallet", title: "No cash or bank accounts", text: "Add one in the chart of accounts." },
            columns: [
              { key: "name", label: "Account", render: (row) => h("span", { class: "strong" }, row.name) },
              { key: "opening_cents", label: "Opening", align: "right", render: (row) => h("span", { class: "num" }, money(row.opening_cents)) },
              { key: "in_cents", label: "In", align: "right", render: (row) => h("span", { class: "num" }, money(row.in_cents)) },
              { key: "out_cents", label: "Out", align: "right", render: (row) => h("span", { class: "num" }, money(row.out_cents)) },
              { key: "closing_cents", label: "Closing", align: "right", render: (row) => h("span", { class: "num strong" }, money(row.closing_cents)) },
            ],
          }),
          h("div", {}, secLabel("Where the money moved"),
            table({
              compact: true,
              rows: data.breakdown,
              empty: { icon: "list", title: "No cash movements in this period", text: "" },
              columns: [
                { key: "label", label: "Source" },
                { key: "in_cents", label: "In", align: "right", render: (row) => h("span", { class: "num" }, money(row.in_cents)) },
                { key: "out_cents", label: "Out", align: "right", render: (row) => h("span", { class: "num" }, money(row.out_cents)) },
                { key: "net_cents", label: "Net", align: "right", render: (row) => h("span", { class: "num strong" }, money(row.net_cents)) },
              ],
            }))),
      }));
    } else if (state.report === "tax") {
      const data = await get("/accounting/reports/tax", period);
      host.appendChild(sectionCard({
        title: "Tax / VAT summary",
        subtitle: `${date(data.from)} → ${date(data.to)}`,
        body: h("div", { class: "col gap-4" },
          h("div", { class: "grid grid--kpi" }, [
            statCard({ label: "Output tax (sales)", value: money(data.output_tax_cents), icon: "receipt", foot: "Charged to customers" }),
            statCard({ label: "Input tax (purchases)", value: money(data.input_tax_cents), icon: "truck", foot: "Paid on bills & expenses" }),
            statCard({
              label: data.net_payable_cents >= 0 ? "Tax payable" : "Tax refundable",
              value: money(Math.abs(data.net_payable_cents)), icon: "percent",
              tone: data.net_payable_cents >= 0 ? "warning" : "success", foot: "Output less input tax",
            }),
            statCard({ label: "Sales tax recorded", value: money(data.sales_tax_recorded_cents), icon: "chart", foot: "From the till, for checking" }),
          ]),
          h("div", { class: "tiny dim" }, "Figures come from the Tax payable and Tax input accounts, so they can be traced to the general ledger.")),
      }));
    }
  }

  renderTabs();
  await load();
  return { el, onActivate: () => {} };
}
