// Точка входа: режим авторизации, вход по токену, маршрутизация, баннер переиндексации.
import { api, ApiError, getToken, setToken, clearToken, setUnauthorizedHandler } from "./api.js";
import { h, clear, badge, confirmModal, notify, clearNotice } from "./ui.js";
import { configurationsView } from "./configurations.js";
import { referencesView } from "./references.js";
import { connectView } from "./connect.js";

const ROUTES = { configurations: configurationsView, references: referencesView, connect: connectView };
const $ = (id) => document.getElementById(id);

let config = null;
let current = null;
let loginMessage = "";

function showLogin(message) {
  if (current) { current.stop(); current = null; }
  clear($("view"));
  $("topbar").hidden = true;
  $("banner").hidden = true;
  $("login").hidden = false;
  const err = $("login-error");
  err.hidden = !message;
  err.textContent = message || "";
  $("login-token").value = "";
  $("login-token").focus();
}

function showApp() {
  $("login").hidden = true;
  $("topbar").hidden = false;
  const token = config.auth_mode === "token";
  $("logout").hidden = !token;
  $("user-label").textContent = token ? "" : "без авторизации";
  route();
  refreshBanner();
}

function route() {
  if (current) { current.stop(); current = null; }
  const name = (location.hash.match(/^#\/(\w+)/) || [])[1];
  const key = ROUTES[name] ? name : "configurations";
  for (const a of document.querySelectorAll(".tabs a")) a.classList.toggle("active", a.dataset.route === key);
  clearNotice();
  const view = $("view");
  clear(view);
  current = ROUTES[key](view, { config, refreshBanner });
}

// Баннер «нужна переиндексация» по GET /api/status
async function refreshBanner() {
  const banner = $("banner");
  try {
    const status = await api("/api/status");
    if (!status.reindex_required) { banner.hidden = true; return; }
    clear(banner);
    const list = status.collections.map((c) => c.kind).join(", ");
    banner.append(
      badge("Нужна переиндексация", "warn"),
      h("div", { class: "grow", text: `Часть данных проиндексирована другой моделью эмбеддингов (текущая: ${status.embedding.model}). Поиск по ним отключён: ${list}.` }),
      h("button", { type: "button", class: "btn btn-sm btn-primary", text: "Переиндексировать", disabled: status.indexing_active, onclick: reindexAll }),
    );
    banner.hidden = false;
  } catch (e) {
    if (e.status !== 401) banner.hidden = true;
  }
}

async function reindexAll() {
  const ok = await confirmModal(
    "Переиндексировать всё?",
    "Коллекция конфигураций будет пересоздана и заново проиндексирована из сохранённых выгрузок. Конфигурации без сохранённой выгрузки и справочники придётся загрузить заново.",
    "Переиндексировать", false,
  );
  if (!ok) return;
  try {
    const r = await api("/api/reindex-all", { method: "POST" });
    const again = r.upload_again.configurations.map((c) => c.name);
    const refs = r.upload_again.references.map((x) => x.name);
    const parts = [`В переиндексации конфигураций: ${r.reindexing.length}.`];
    if (again.length) parts.push(`Загрузить заново: ${again.join(", ")}.`);
    if (refs.length) parts.push(`Справочники загрузить заново: ${refs.join(", ")}.`);
    notify("ok", parts.join(" "));
  } catch (e) {
    if (e.status !== 401) notify("err", `Переиндексация не запущена: ${e.message}`);
  }
  route();
  refreshBanner();
}

async function start() {
  setUnauthorizedHandler(() => {
    showLogin(loginMessage || "Токен не принят или устарел. Введите токен снова.");
    loginMessage = "";
  });
  try {
    const response = await fetch("/web-config");
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    config = await response.json();
  } catch (e) {
    $("view").append(h("div", { class: "card", text: `Не удалось получить настройки сервера: ${e.message}` }));
    return;
  }
  if (config.auth_mode === "token" && !getToken()) showLogin("");
  else showApp();
}

$("login-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const token = $("login-token").value.trim();
  if (!token) return;
  setToken(token);
  loginMessage = "Неверный токен.";
  try {
    await api("/api/status");
    loginMessage = "";
    showApp();
  } catch (err) {
    // 401 уже показал форму входа; остальное (503 «сервис запускается», сеть) показываем как есть
    if (!(err instanceof ApiError) || err.status !== 401) {
      loginMessage = "";
      clearToken();
      showLogin(`Не удалось проверить токен: ${err.message}`);
    }
  }
});

$("logout").addEventListener("click", () => {
  clearToken();
  showLogin("");
});

window.addEventListener("hashchange", () => { if (config && !$("topbar").hidden) route(); });

start();
