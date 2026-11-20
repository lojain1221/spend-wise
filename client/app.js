"use strict";

const state = {
  token: sessionStorage.getItem("spendwise.token") || "",
  profile: null,
  categories: [],
  transactions: [],
  budgets: [],
  notifications: [],
  month: new Date().toISOString().slice(0, 7),
  session: 0,
  refresh: 0,
};
let socket = null;
let reconnectTimer = null;
let expiryTimer = null;
let budgetTimers = [];
let sessionRequests = new AbortController();
let pendingDelete = null;

function element(tag, className = "", text = "") {
  const node = document.createElement(tag);
  node.className = className;
  node.textContent = text;
  return node;
}

function parseAmountToCents(value) {
  const normalized = value.trim().replace(",", ".");
  if (!/^\d+(\.\d{1,2})?$/.test(normalized)) {
    throw new Error("Enter a positive EUR amount with at most two decimal places.");
  }
  const [whole, fraction = ""] = normalized.split(".");
  const cents = BigInt(whole) * 100n + BigInt(fraction.padEnd(2, "0"));
  if (cents <= 0n || cents > BigInt(Number.MAX_SAFE_INTEGER)) {
    throw new Error("The amount must be positive and fit the browser's exact integer range.");
  }
  return Number(cents);
}

function formatMoney(cents) {
  const value = BigInt(cents);
  const absolute = value < 0n ? -value : value;
  const euros = new Intl.NumberFormat("en-IE").format(absolute / 100n);
  return `${value < 0n ? "−" : ""}€${euros}.${String(absolute % 100n).padStart(2, "0")}`;
}

function inputAmount(cents) {
  const value = BigInt(cents);
  return `${value / 100n}.${String(value % 100n).padStart(2, "0")}`;
}

function displayDate(value, includeTime = false) {
  const options = {dateStyle: "medium", timeZone: "UTC"};
  if (includeTime) options.timeStyle = "short";
  return new Intl.DateTimeFormat("en-GB", options).format(new Date(value));
}

function showNotice(message, kind = "success") {
  const notice = document.getElementById("notice");
  notice.className = `notice ${kind}`;
  notice.setAttribute("role", kind === "error" ? "alert" : "status");
  document.getElementById("notice-text").textContent = message;
  notice.hidden = false;
}

function setFormBusy(form, busy) {
  const error = form.querySelector("[data-form-error]");
  if (busy && error) error.hidden = true;
  const button = form.querySelector('button[type="submit"]');
  if (!button.dataset.label) button.dataset.label = button.textContent;
  button.disabled = busy;
  button.textContent = busy ? "Saving…" : button.dataset.label;
}

function showFormError(form, message) {
  const error = form.querySelector("[data-form-error]");
  error.textContent = message;
  error.hidden = false;
}

async function apiRequest(path, {method = "GET", body, authenticated = true} = {}) {
  const token = state.token;
  let response;
  try {
    response = await fetch(path, {
      method,
      headers: {
        Accept: "application/json",
        ...(body === undefined ? {} : {"Content-Type": "application/json"}),
        ...(authenticated ? {Authorization: `Bearer ${token}`} : {}),
      },
      ...(body === undefined ? {} : {body: JSON.stringify(body)}),
      ...(authenticated ? {signal: sessionRequests.signal} : {}),
    });
  } catch (error) {
    if (error.name === "AbortError") throw error;
    throw new Error("Cannot reach SpendWise. Check that the services are running, then refresh.");
  }
  const data = response.status === 204 ? null : await response.json().catch(() => null);
  if (response.ok) return data;
  if (response.status === 401 && authenticated && token === state.token) {
    logout("Your session expired. Please log in again.");
  }
  let message = "The request could not be completed.";
  if (typeof data?.detail === "string") message = data.detail;
  if (Array.isArray(data?.detail)) {
    message = data.detail.map(error => {
      const field = error.loc.slice(1).join(" ").replaceAll("_", " ");
      return `${field || "Request"} — ${error.msg}`;
    }).join(" ");
  }
  if (data?.detail?.committed) {
    message = "The change was saved, but its event could not be published. Check the refreshed list before submitting again.";
  }
  throw Object.assign(new Error(message), {
    status: response.status, committed: Boolean(data?.detail?.committed),
  });
}

function setAuthMode(register) {
  document.getElementById("login-form").hidden = register;
  document.getElementById("register-form").hidden = !register;
  document.getElementById("login-tab").classList.toggle("active", !register);
  document.getElementById("register-tab").classList.toggle("active", register);
  document.getElementById("login-tab").setAttribute("aria-pressed", String(!register));
  document.getElementById("register-tab").setAttribute("aria-pressed", String(register));
  document.getElementById("auth-title").textContent = register ? "Make room for clarity." : "Welcome back.";
  document.getElementById("auth-subtitle").textContent = register
    ? "Create your account and start with the everyday."
    : "Log in to see how your month is shaping up.";
  document.getElementById("auth-message").hidden = true;
}

function logout(message = "") {
  state.session += 1;
  state.refresh += 1;
  state.token = "";
  sessionStorage.removeItem("spendwise.token");
  sessionRequests.abort();
  sessionRequests = new AbortController();
  clearTimeout(expiryTimer);
  clearTimeout(reconnectTimer);
  budgetTimers.forEach(clearTimeout);
  budgetTimers = [];
  if (socket) {
    socket.onclose = null;
    socket.close();
    socket = null;
  }
  state.profile = null;
  state.categories = [];
  state.transactions = [];
  state.budgets = [];
  state.notifications = [];
  state.month = new Date().toISOString().slice(0, 7);
  pendingDelete = null;
  document.querySelectorAll("dialog[open]").forEach(dialog => dialog.close());
  document.querySelectorAll("form").forEach(form => form.reset());
  document.getElementById("notice").hidden = true;
  document.getElementById("app-screen").hidden = true;
  document.getElementById("auth-screen").hidden = false;
  document.getElementById("profile-name").textContent = "";
  document.getElementById("profile-email").textContent = "";
  document.getElementById("profile-initial").textContent = "S";
  document.getElementById("greeting").textContent = "";
  document.getElementById("delete-description").textContent = "";
  document.getElementById("period").value = state.month;
  document.getElementById("loading-status").textContent = "";
  document.getElementById("refresh-button").disabled = false;
  renderData();
  setAuthMode(false);
  const authMessage = document.getElementById("auth-message");
  authMessage.textContent = message;
  authMessage.hidden = !message;
}

function scheduleExpiry() {
  clearTimeout(expiryTimer);
  try {
    const encoded = state.token.split(".")[1].replaceAll("-", "+").replaceAll("_", "/");
    const expiresAt = JSON.parse(atob(encoded)).exp * 1000;
    const remaining = expiresAt - Date.now();
    if (!Number.isFinite(remaining) || remaining <= 0) {
      logout("Your session expired. Please log in again.");
      return false;
    }
    expiryTimer = setTimeout(() => logout("Your session expired. Please log in again."), remaining);
    return true;
  } catch {
    logout("Your session could not be restored. Please log in again.");
    return false;
  }
}

async function startSession(token) {
  logout();
  state.token = token;
  sessionStorage.setItem("spendwise.token", token);
  if (!scheduleExpiry()) return;
  const session = state.session;
  const profile = await apiRequest("/users/me");
  if (session !== state.session) return;
  state.profile = profile;
  document.getElementById("profile-name").textContent = profile.display_name;
  document.getElementById("profile-email").textContent = profile.email;
  document.getElementById("profile-initial").textContent = profile.display_name.slice(0, 1).toUpperCase();
  document.getElementById("greeting").textContent = `Hello, ${profile.display_name}. Here's your month at a glance.`;
  document.getElementById("auth-screen").hidden = true;
  document.getElementById("app-screen").hidden = false;
  document.getElementById("login-form").reset();
  document.getElementById("register-form").reset();
  setView("dashboard");
  await refreshData();
  if (session === state.session) connectNotifications();
}

function mergeNotifications(incoming) {
  for (const notification of incoming) {
    const existing = state.notifications.find(
      item => item.id === notification.id || item.event_id === notification.event_id
    );
    const merged = {...notification, read_at: existing?.read_at || notification.read_at};
    state.notifications = state.notifications.filter(
      item => item.id !== merged.id && item.event_id !== merged.event_id
    );
    state.notifications.push(merged);
  }
  state.notifications.sort((first, second) => new Date(second.created_at) - new Date(first.created_at));
}

async function refreshData() {
  const session = state.session;
  const refresh = ++state.refresh;
  document.getElementById("loading-status").textContent = "Refreshing…";
  document.getElementById("refresh-button").disabled = true;
  try {
    const [categories, transactions, budgets, notifications] = await Promise.all([
      apiRequest("/categories"), apiRequest("/transactions"), apiRequest("/budgets"),
      apiRequest("/notifications"),
    ]);
    if (session !== state.session || !state.token) return false;
    // Ignore outdated refresh requests.
    if (refresh !== state.refresh) return true;
    for (const record of [...transactions, ...budgets]) {
      for (const field of ["amount_cents", "spent_cents", "limit_cents"]) {
        if (field in record && !Number.isSafeInteger(record[field])) {
          throw new Error("A saved amount exceeds this browser's exact integer range.");
        }
      }
    }
    state.categories = categories;
    state.transactions = transactions;
    state.budgets = budgets;
    mergeNotifications(notifications);
    renderData();
    return true;
  } catch (error) {
    if (error.name !== "AbortError" && session === state.session && state.token) {
      showNotice(error.message, "error");
    }
    return false;
  } finally {
    if (refresh === state.refresh) {
      document.getElementById("loading-status").textContent = "";
      document.getElementById("refresh-button").disabled = false;
    }
  }
}

function setView(view) {
  const titles = {dashboard: "Overview", transactions: "Transactions", budgets: "Budgets", notifications: "Notifications"};
  document.querySelectorAll(".view").forEach(section => { section.hidden = section.id !== `view-${view}`; });
  document.querySelectorAll(".nav-button").forEach(button => {
    button.classList.toggle("active", button.dataset.view === view);
    if (button.dataset.view === view) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  });
  document.getElementById("page-title").textContent = titles[view];
}

function categoryName(id) {
  return state.categories.find(category => category.id === id)?.name || "Category unavailable";
}

function renderTransactions(target, transactions, actions) {
  const rows = transactions.map(transaction => {
    const row = element("tr");
    const description = element("td");
    description.append(
      element("span", "transaction-description", transaction.note || categoryName(transaction.category_id)),
      element("span", "transaction-category", categoryName(transaction.category_id))
    );
    const kind = element("td");
    kind.append(element("span", `type-badge ${transaction.type}`, transaction.type === "income" ? "Income" : "Expense"));
    row.append(
      description, element("td", "", displayDate(transaction.occurred_at)), kind,
      element("td", `amount align-right ${transaction.type}`, `${transaction.type === "income" ? "+" : "−"}${formatMoney(transaction.amount_cents)}`)
    );
    if (actions) {
      const cell = element("td");
      const buttons = element("div", "row-actions");
      const edit = element("button", "", "Edit");
      edit.type = "button";
      edit.dataset.editId = transaction.id;
      edit.setAttribute("aria-label", `Edit ${transaction.note || categoryName(transaction.category_id)}`);
      const remove = element("button", "delete-action", "Delete");
      remove.type = "button";
      remove.dataset.deleteId = transaction.id;
      remove.setAttribute("aria-label", `Delete ${transaction.note || categoryName(transaction.category_id)}`);
      buttons.append(edit, remove);
      cell.append(buttons);
      row.append(cell);
    }
    return row;
  });
  if (!rows.length) {
    const row = element("tr");
    const cell = element("td", "empty-state", "No transactions in this month. Add one to start tracking.");
    cell.colSpan = actions ? 5 : 4;
    row.append(cell);
    rows.push(row);
  }
  target.replaceChildren(...rows);
}

function createBudgetCard(budget) {
  const spent = BigInt(budget.spent_cents);
  const limit = BigInt(budget.limit_cents);
  const percent = Number(spent * 10000n / limit) / 100;
  let status = "";
  if (spent >= limit) status = "over-limit";
  else if (spent * 100n >= limit * 80n) status = "near-limit";
  const card = element("article", `budget-card ${status}`);
  card.append(element("h3", "", categoryName(budget.category_id)));
  const amounts = element("div", "budget-spending");
  amounts.append(element("strong", "", formatMoney(spent)), element("span", "", `of ${formatMoney(limit)}`));
  const track = element("div", "progress-track");
  track.setAttribute("role", "progressbar");
  track.setAttribute("aria-label", `${categoryName(budget.category_id)} budget spending`);
  track.setAttribute("aria-valuemin", "0");
  track.setAttribute("aria-valuemax", "100");
  track.setAttribute("aria-valuenow", String(Math.min(percent, 100)));
  track.setAttribute("aria-valuetext", `${percent}% spent`);
  const fill = element("div", "progress-fill");
  fill.style.width = `${Math.min(percent, 100)}%`;
  track.append(fill);
  const bottom = element("div", "budget-bottom");
  bottom.append(
    element("span", "", `${formatMoney(limit - spent)} remaining`),
    element("span", "", `${percent.toLocaleString("en-IE", {maximumFractionDigits: 1})}%`)
  );
  card.append(amounts, track, bottom);
  return card;
}

function renderNotifications() {
  const unread = state.notifications.filter(notification => !notification.read_at).length;
  document.getElementById("nav-unread").textContent = String(unread);
  document.getElementById("unread-count").textContent = `${unread} unread`;
  const items = state.notifications.map(notification => {
    const item = element("article", `notification-item ${notification.read_at ? "" : "unread"} ${notification.kind === "budget_limit_reached" ? "limit" : ""}`);
    const content = element("div", "notification-content");
    content.append(element("p", "", notification.message));
    const time = element("time", "", `${displayDate(notification.created_at, true)} UTC`);
    time.dateTime = notification.created_at;
    content.append(time);
    item.append(element("span", "notification-symbol", "!"), content);
    if (notification.read_at) item.append(element("span", "notification-read", "Read"));
    else {
      const button = element("button", "text-button", "Mark as read");
      button.type = "button";
      button.dataset.readId = notification.id;
      item.append(button);
    }
    return item;
  });
  document.getElementById("notification-list").replaceChildren(
    ...(items.length ? items : [element("p", "empty-state", "You're all caught up. Budget alerts will appear here.")])
  );
}

function budgetsAreCurrent() {
  for (const budget of state.budgets) {
    let total = 0n;
    for (const transaction of state.transactions) {
      if (transaction.type === "expense" && transaction.category_id === budget.category_id &&
          transaction.occurred_at.slice(0, 7) === budget.month) {
        total += BigInt(transaction.amount_cents);
      }
    }
    if (total !== BigInt(budget.spent_cents)) return false;
  }
  return true;
}

function renderData() {
  const transactions = state.transactions.filter(transaction => transaction.occurred_at.slice(0, 7) === state.month);
  const income = transactions.filter(transaction => transaction.type === "income")
    .reduce((sum, transaction) => sum + BigInt(transaction.amount_cents), 0n);
  const expenses = transactions.filter(transaction => transaction.type === "expense")
    .reduce((sum, transaction) => sum + BigInt(transaction.amount_cents), 0n);
  document.getElementById("total-income").textContent = formatMoney(income);
  document.getElementById("total-expenses").textContent = formatMoney(expenses);
  document.getElementById("total-balance").textContent = formatMoney(income - expenses);
  renderTransactions(document.getElementById("recent-transactions"), transactions.slice(0, 5), false);
  renderTransactions(document.getElementById("transaction-list"), transactions, true);
  const budgets = state.budgets.filter(budget => budget.month === state.month);
  for (const target of ["dashboard-budgets", "budget-list"]) {
    document.getElementById(target).replaceChildren(
      ...(budgets.length ? budgets.map(createBudgetCard) : [
        element("p", "empty-state", "No budgets for this month. Create a budget for one of your categories."),
      ])
    );
  }
  document.querySelectorAll("[data-budget-status]").forEach(node => {
    if (!state.budgets.length) node.textContent = "";
    else if (budgetsAreCurrent()) node.textContent = "Budget totals are up to date.";
    else node.textContent = "Budget updates are pending. Refresh to check again.";
  });
  document.getElementById("category-list").replaceChildren(
    ...(state.categories.length ? state.categories.map(category => element("span", "category-chip", category.name)) : [
      element("p", "muted", "No categories yet. Create one before adding a transaction or budget."),
    ])
  );
  for (const id of ["transaction-category", "budget-category"]) {
    const select = document.getElementById(id);
    const value = select.value;
    select.replaceChildren(new Option("Select a category", ""), ...state.categories.map(category => new Option(category.name, category.id)));
    select.value = value;
  }
  renderNotifications();
}

function scheduleBudgetRefresh() {
  for (const timer of budgetTimers) clearTimeout(timer);
  budgetTimers = [];
  const session = state.session;
  for (const delay of [500, 1500, 3500, 7000]) {
    const timer = setTimeout(async () => {
      if (state.token && state.session === session && !budgetsAreCurrent()) {
        await refreshData();
      }
    }, delay);
    budgetTimers.push(timer);
  }
}

function connectNotifications() {
  clearTimeout(reconnectTimer);
  if (!state.token) return;
  if (socket) {
    socket.onclose = null;
    socket.close();
  }
  const session = state.session;
  const status = document.getElementById("connection-status");
  status.textContent = "Connecting alerts…";
  status.classList.remove("connected");
  const connection = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/ws/notifications`);
  socket = connection;
  connection.onopen = () => {
    if (state.session !== session) return connection.close();
    connection.send(JSON.stringify({token: state.token}));
  };
  connection.onmessage = event => {
    if (session !== state.session || !state.token) return;
    try {
      const data = JSON.parse(event.data);
      if (data.type === "authenticated") {
        status.textContent = "Live alerts connected";
        status.classList.add("connected");
        refreshData();
      } else if (data.type === "notification" && data.notification.user_id === state.profile?.id) {
        const duplicate = state.notifications.some(item => item.event_id === data.notification.event_id);
        mergeNotifications([data.notification]);
        renderNotifications();
        if (!duplicate) showNotice(data.notification.message, "warning");
        refreshData().then(() => scheduleBudgetRefresh());
      }
    } catch {
      showNotice("An alert could not be displayed. Refresh to retrieve stored notifications.", "warning");
    }
  };
  connection.onclose = event => {
    if (session !== state.session || !state.token || socket !== connection) return;
    status.classList.remove("connected");
    status.textContent = "Alerts reconnecting…";
    if (event.code === 1008) {
      logout("Your alert session expired. Please log in again.");
      return;
    }
    reconnectTimer = setTimeout(connectNotifications, 3000);
  };
  connection.onerror = () => {
    if (session === state.session) status.textContent = "Alerts reconnecting…";
  };
}

function openTransaction(id = "") {
  if (!state.categories.length) {
    setView("transactions");
    showNotice("Create a category before adding a transaction.", "warning");
    return;
  }
  const form = document.getElementById("transaction-form");
  form.reset();
  form.querySelector("[data-form-error]").hidden = true;
  const transaction = state.transactions.find(item => item.id === id);
  form.elements.id.value = id;
  form.elements.type.value = transaction?.type || "expense";
  form.elements.amount.value = transaction ? inputAmount(transaction.amount_cents) : "";
  form.elements.category_id.value = transaction?.category_id || "";
  form.elements.date.value = transaction?.occurred_at.slice(0, 10) || new Date().toISOString().slice(0, 10);
  form.elements.note.value = transaction?.note || "";
  document.getElementById("transaction-title").textContent = transaction ? "Edit transaction" : "Add transaction";
  document.getElementById("transaction-dialog").showModal();
}

async function saveTransaction(event) {
  event.preventDefault();
  const form = event.currentTarget;
  const session = state.session;
  setFormBusy(form, true);
  try {
    const original = state.transactions.find(transaction => transaction.id === form.elements.id.value);
    const date = form.elements.date.value;
    const occurredAt = original?.occurred_at.slice(0, 10) === date
      ? original.occurred_at : new Date(`${date}T00:00:00Z`).toISOString();
    const payload = {
      category_id: form.elements.category_id.value, type: form.elements.type.value,
      amount_cents: parseAmountToCents(form.elements.amount.value),
      occurred_at: occurredAt, note: form.elements.note.value.trim() || null,
    };
    await apiRequest(original ? `/transactions/${encodeURIComponent(original.id)}` : "/transactions", {
      method: original ? "PUT" : "POST", body: payload,
    });
    if (session !== state.session) return;
    state.month = occurredAt.slice(0, 7);
    document.getElementById("period").value = state.month;
    document.getElementById("transaction-dialog").close();
    const refreshed = await refreshData();
    scheduleBudgetRefresh();
    showNotice(refreshed ? "Transaction saved." : "Transaction saved. Some data could not be refreshed.", refreshed ? "success" : "warning");
  } catch (error) {
    if (session !== state.session || error.name === "AbortError") return;
    if (error.committed) {
      state.month = form.elements.date.value.slice(0, 7);
      document.getElementById("period").value = state.month;
      document.getElementById("transaction-dialog").close();
      await refreshData();
      scheduleBudgetRefresh();
    } else showFormError(form, error.message);
    showNotice(error.message, error.committed ? "warning" : "error");
  } finally {
    setFormBusy(form, false);
  }
}

async function deleteTransaction(event) {
  event.preventDefault();
  const form = event.currentTarget;
  const session = state.session;
  setFormBusy(form, true);
  try {
    await apiRequest(`/transactions/${encodeURIComponent(pendingDelete)}`, {method: "DELETE"});
    if (session !== state.session) return;
    document.getElementById("delete-dialog").close();
    const refreshed = await refreshData();
    scheduleBudgetRefresh();
    showNotice(refreshed ? "Transaction deleted." : "Transaction deleted. Some data could not be refreshed.", refreshed ? "success" : "warning");
  } catch (error) {
    if (session !== state.session || error.name === "AbortError") return;
    if (error.committed) {
      document.getElementById("delete-dialog").close();
      await refreshData();
      scheduleBudgetRefresh();
    } else showFormError(form, error.message);
    showNotice(error.message, error.committed ? "warning" : "error");
  } finally {
    setFormBusy(form, false);
  }
}

async function authenticate(event, register) {
  event.preventDefault();
  const form = event.currentTarget;
  const message = document.getElementById("auth-message");
  message.hidden = true;
  setFormBusy(form, true);
  let created = false;
  try {
    const credentials = {email: form.elements.email.value.trim(), password: form.elements.password.value};
    if (register) {
      await apiRequest("/auth/register", {
        method: "POST", authenticated: false,
        body: {...credentials, display_name: form.elements.display_name.value.trim()},
      });
      created = true;
    }
    const result = await apiRequest("/auth/login", {method: "POST", body: credentials, authenticated: false});
    await startSession(result.access_token);
  } catch (error) {
    message.textContent = created ? `Account created. Please log in. ${error.message}` : error.message;
    message.hidden = false;
  } finally {
    setFormBusy(form, false);
  }
}

document.getElementById("period").value = state.month;
document.getElementById("login-tab").addEventListener("click", () => setAuthMode(false));
document.getElementById("register-tab").addEventListener("click", () => setAuthMode(true));
document.getElementById("login-form").addEventListener("submit", event => authenticate(event, false));
document.getElementById("register-form").addEventListener("submit", event => authenticate(event, true));
document.getElementById("logout-button").addEventListener("click", () => logout());
document.getElementById("dismiss-notice").addEventListener("click", () => { document.getElementById("notice").hidden = true; });
document.getElementById("refresh-button").addEventListener("click", () => refreshData().then(scheduleBudgetRefresh));
document.getElementById("period").addEventListener("change", event => {
  if (event.target.validity.valid && event.target.value) {
    state.month = event.target.value;
    renderData();
  }
});
document.querySelectorAll("[data-view]").forEach(button => {
  button.addEventListener("click", () => setView(button.dataset.view));
});
document.querySelectorAll("[data-new-transaction]").forEach(button => {
  button.addEventListener("click", () => openTransaction());
});
document.querySelectorAll("[data-close-dialog]").forEach(button => {
  button.addEventListener("click", () => button.closest("dialog").close());
});
document.getElementById("transaction-form").addEventListener("submit", saveTransaction);
document.getElementById("delete-form").addEventListener("submit", deleteTransaction);
document.getElementById("delete-dialog").addEventListener("close", () => { pendingDelete = null; });
document.getElementById("transaction-list").addEventListener("click", event => {
  const edit = event.target.closest("[data-edit-id]");
  const remove = event.target.closest("[data-delete-id]");
  if (edit) openTransaction(edit.dataset.editId);
  if (remove) {
    pendingDelete = remove.dataset.deleteId;
    document.querySelector("#delete-form [data-form-error]").hidden = true;
    const transaction = state.transactions.find(item => item.id === pendingDelete);
    document.getElementById("delete-description").textContent = `${categoryName(transaction.category_id)} · ${formatMoney(transaction.amount_cents)} · ${displayDate(transaction.occurred_at)} UTC`;
    document.getElementById("delete-dialog").showModal();
  }
});
document.getElementById("new-budget-button").addEventListener("click", () => {
  if (!state.categories.length) {
    setView("transactions");
    showNotice("Create a category before creating a budget.", "warning");
    return;
  }
  const form = document.getElementById("budget-form");
  form.reset();
  form.querySelector("[data-form-error]").hidden = true;
  form.elements.month.value = state.month;
  document.getElementById("budget-dialog").showModal();
});
document.getElementById("category-form").addEventListener("submit", async event => {
  event.preventDefault();
  const form = event.currentTarget;
  const session = state.session;
  setFormBusy(form, true);
  try {
    await apiRequest("/categories", {method: "POST", body: {name: form.elements.name.value.trim()}});
    if (session !== state.session) return;
    form.reset();
    const refreshed = await refreshData();
    showNotice(refreshed ? "Category created." : "Category created. Some data could not be refreshed.", refreshed ? "success" : "warning");
  } catch (error) {
    if (session === state.session && error.name !== "AbortError") showNotice(error.message, "error");
  } finally {
    setFormBusy(form, false);
  }
});
document.getElementById("budget-form").addEventListener("submit", async event => {
  event.preventDefault();
  const form = event.currentTarget;
  const session = state.session;
  setFormBusy(form, true);
  try {
    const month = form.elements.month.value;
    await apiRequest("/budgets", {
      method: "POST", body: {category_id: form.elements.category_id.value, month, limit_cents: parseAmountToCents(form.elements.amount.value)},
    });
    if (session !== state.session) return;
    state.month = month;
    document.getElementById("period").value = month;
    document.getElementById("budget-dialog").close();
    const refreshed = await refreshData();
    showNotice(refreshed ? "Budget created." : "Budget created. Some data could not be refreshed.", refreshed ? "success" : "warning");
  } catch (error) {
    if (session === state.session && error.name !== "AbortError") {
      showFormError(form, error.message);
      showNotice(error.message, "error");
    }
  } finally {
    setFormBusy(form, false);
  }
});
document.getElementById("notification-list").addEventListener("click", async event => {
  const button = event.target.closest("[data-read-id]");
  if (!button) return;
  const session = state.session;
  button.disabled = true;
  try {
    const notification = await apiRequest(`/notifications/${encodeURIComponent(button.dataset.readId)}/read`, {method: "PATCH"});
    if (session !== state.session) return;
    mergeNotifications([notification]);
    renderNotifications();
  } catch (error) {
    if (session === state.session && error.name !== "AbortError") showNotice(error.message, "error");
    button.disabled = false;
  }
});

if (state.token) {
  startSession(state.token).catch(error => {
    if (state.token) logout(`Could not restore your session. ${error.message}`);
  });
}
