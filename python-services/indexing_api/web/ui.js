// Вспомогательные функции интерфейса. Весь текст выводится через textContent / createTextNode.

export function h(tag, attrs = {}, ...children) {
  const el = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (value === null || value === undefined || value === false) continue;
    if (key === "class") el.className = value;
    else if (key === "text") el.textContent = value;
    else if (key.startsWith("on")) el.addEventListener(key.slice(2), value);
    else if (value === true) el.setAttribute(key, "");
    else el.setAttribute(key, String(value));
  }
  for (const child of children.flat()) {
    if (child === null || child === undefined || child === false) continue;
    el.append(child.nodeType ? child : document.createTextNode(String(child)));
  }
  return el;
}

export function clear(el) {
  while (el.firstChild) el.removeChild(el.firstChild);
}

export function fmtDate(value) {
  if (!value) return "—";
  const d = new Date(value);
  return Number.isNaN(d.getTime()) ? "—" : d.toLocaleString("ru-RU", { dateStyle: "short", timeStyle: "short" });
}

export function fmtNumber(value) {
  return value === null || value === undefined ? "—" : Number(value).toLocaleString("ru-RU");
}

export function fmtSize(bytes) {
  if (!bytes) return "—";
  if (bytes < 1024 * 1024) return `${Math.round(bytes / 1024)} КБ`;
  return `${(bytes / 1024 / 1024).toFixed(1)} МБ`;
}

export function badge(text, kind) {
  return h("span", { class: `badge ${kind}`, text });
}

// Статус задачи индексации -> бейдж; для активной задачи — индикатор прогресса
const JOB_LABELS = {
  pending: ["В очереди", "info"],
  processing: ["Индексация", "info"],
  completed: ["Готово", "ok"],
  failed: ["Ошибка", "err"],
  cancelled: ["Отменена", "neutral"],
};

export const isActiveJob = (job) => !!job && (job.status === "pending" || job.status === "processing");

export function jobStatus(job) {
  if (!job) return h("span", { class: "muted", text: "Не индексировалась" });
  const [label, kind] = JOB_LABELS[job.status] || [job.status, "neutral"];
  const line = h("div", { class: "status-line" }, badge(label, kind));
  if (isActiveJob(job)) {
    const percent = job.progress_percent || 0;
    line.append(
      h("progress", { max: 100, value: percent }),
      h("span", { class: "muted", text: job.total_documents ? `${percent}% (${job.documents_processed}/${job.total_documents})` : "подготовка" }),
    );
  }
  const wrap = h("div", {}, line);
  if (job.status === "failed" && job.error_message) wrap.append(h("div", { class: "job-error", text: job.error_message }));
  return wrap;
}

// Модальное окно: возвращает Promise<boolean>. body — узел или null.
export function modal({ title, body = null, okLabel = "ОК", danger = false, hideCancel = false }) {
  const dialog = document.getElementById("modal");
  const form = document.getElementById("modal-form");
  const ok = document.getElementById("modal-ok");
  const cancel = document.getElementById("modal-cancel");
  document.getElementById("modal-title").textContent = title;
  const bodyEl = document.getElementById("modal-body");
  clear(bodyEl);
  if (body) bodyEl.append(body);
  ok.textContent = okLabel;
  ok.className = danger ? "btn btn-danger" : "btn btn-primary";
  cancel.hidden = hideCancel;
  return new Promise((resolve) => {
    let result = false;
    const onSubmit = (e) => { e.preventDefault(); result = true; dialog.close(); };
    const onCancel = () => dialog.close();
    const onClose = () => {
      form.removeEventListener("submit", onSubmit);
      cancel.removeEventListener("click", onCancel);
      dialog.removeEventListener("close", onClose);
      resolve(result);
    };
    form.addEventListener("submit", onSubmit);
    cancel.addEventListener("click", onCancel);
    dialog.addEventListener("close", onClose);
    dialog.showModal();
  });
}

export const confirmModal = (title, text, okLabel, danger = true) =>
  modal({ title, body: h("p", { text }), okLabel, danger });

// Глобальные сообщения над содержимым
export function notify(kind, text) {
  const el = document.getElementById("notice");
  clear(el);
  el.className = `notice ${kind}`;
  el.append(
    h("div", { class: "grow", text }),
    h("button", { type: "button", class: "btn btn-sm", text: "Закрыть", onclick: () => { el.hidden = true; } }),
  );
  el.hidden = false;
}

export function clearNotice() {
  document.getElementById("notice").hidden = true;
}
