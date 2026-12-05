// Экран «Конфигурации»: список, загрузка выгрузки, отмена, переиндексация, удаление.
import { api, upload } from "./api.js";
import { h, clear, fmtDate, fmtNumber, jobStatus, isActiveJob, badge, modal, confirmModal, notify, clearNotice } from "./ui.js";

const POLL_ACTIVE_MS = 1500;
const POLL_IDLE_MS = 5000;

export function configurationsView(root, ctx) {
  let items = [];
  let loaded = false;
  let stopped = false;
  let timer = null;
  const tableBox = h("div", { class: "card table-wrap" });

  const fileInput = h("input", { type: "file", id: "cfg-file", accept: ".zip,.txt", required: true });
  const nameInput = h("input", { type: "text", id: "cfg-name", maxlength: 255, placeholder: "по имени файла" });
  const versionInput = h("input", { type: "text", id: "cfg-version", placeholder: "необязательно" });
  const extInput = h("input", { type: "checkbox", id: "cfg-ext" });
  const sendButton = h("button", { type: "submit", class: "btn btn-primary", text: "Загрузить" });
  const uploadProgress = h("progress", { max: 100, value: 0, hidden: true });
  const uploadLabel = h("span", { class: "muted" });

  const form = h("form", { class: "card", onsubmit: onUpload },
    h("div", { class: "card-head" }, h("h2", { text: "Загрузка выгрузки" })),
    h("p", { class: "muted", text: "Текстовый «Отчёт по конфигурации» (.txt) или ZIP с ним. Одновременно идёт одна индексация." }),
    h("label", { for: "cfg-file", text: "Файл" }), fileInput,
    h("div", { class: "form-row" },
      h("div", {}, h("label", { for: "cfg-name", text: "Имя конфигурации" }), nameInput),
      h("div", {}, h("label", { for: "cfg-version", text: "Версия" }), versionInput),
      h("label", { class: "check", for: "cfg-ext" }, extInput, "Расширение"),
    ),
    h("div", { class: "form-actions" }, sendButton, uploadProgress, uploadLabel),
  );

  root.append(h("h1", { text: "Конфигурации" }), form, tableBox);

  async function load() {
    try {
      items = (await api("/api/configurations")).configurations;
      loaded = true;
      render();
    } catch (e) {
      if (e.status !== 401) notify("err", `Не удалось получить список конфигураций: ${e.message}`);
    }
  }

  async function tick() {
    if (stopped) return;
    const active = items.filter((i) => isActiveJob(i.last_job));
    let delay = POLL_IDLE_MS;
    try {
      if (active.length) {
        delay = POLL_ACTIVE_MS;
        let finished = false;
        for (const item of active) {
          const job = await api(`/api/jobs/${item.last_job.id}`);
          item.last_job = { ...item.last_job, ...job };
          if (!isActiveJob(job)) finished = true;
        }
        if (stopped) return;
        render();
        if (finished) { await load(); ctx.refreshBanner(); }
      } else {
        await load();
      }
    } catch (e) {
      if (e.status === 401) return;
    }
    if (!stopped) timer = setTimeout(tick, delay);
  }

  function render() {
    clear(tableBox);
    if (!loaded) return;
    if (!items.length) {
      tableBox.append(h("div", { class: "empty", text: "Конфигураций пока нет. Загрузите выгрузку выше." }));
      return;
    }
    const busy = items.some((i) => isActiveJob(i.last_job));
    const rows = items.map((c) => {
      const active = isActiveJob(c.last_job);
      const title = h("div", {}, h("strong", { text: c.display_name || c.name }));
      if (c.display_name && c.display_name !== c.name) title.append(h("div", { class: "muted", text: c.name }));
      if (c.is_extension) title.append(badge("расширение", "neutral"));
      return h("tr", {},
        h("td", {}, title),
        h("td", { text: c.version || "—" }),
        h("td", { text: c.uploaded_by || "—" }),
        h("td", { text: fmtDate(c.created_at) }),
        h("td", {}, jobStatus(c.last_job)),
        h("td", { class: "num", text: fmtNumber(c.objects_count) }),
        h("td", { class: "actions" },
          active
            ? h("button", { type: "button", class: "btn btn-sm", text: "Отмена", onclick: () => onCancel(c) })
            : [
                h("button", { type: "button", class: "btn btn-sm", text: "Переиндексировать", disabled: busy, onclick: () => onReindex(c) }),
                h("button", { type: "button", class: "btn btn-sm btn-danger", text: "Удалить", onclick: () => onDelete(c) }),
              ],
        ),
      );
    });
    tableBox.append(h("table", {},
      h("thead", {}, h("tr", {},
        h("th", { text: "Имя" }), h("th", { text: "Версия" }), h("th", { text: "Загрузил" }),
        h("th", { text: "Загружена" }), h("th", { text: "Статус" }), h("th", { class: "num", text: "Объектов" }),
        h("th", {}),
      )),
      h("tbody", {}, rows),
    ));
  }

  async function onUpload(e) {
    e.preventDefault();
    const file = fileInput.files[0];
    if (!file) return;
    clearNotice();
    const data = new FormData();
    data.append("file", file);
    if (nameInput.value.trim()) data.append("name", nameInput.value.trim());
    if (versionInput.value.trim()) data.append("version", versionInput.value.trim());
    data.append("is_extension", extInput.checked ? "true" : "false");
    sendButton.disabled = true;
    uploadProgress.hidden = false;
    uploadProgress.value = 0;
    try {
      await upload("/api/configurations", data, (loadedBytes, total) => {
        const percent = Math.round((loadedBytes * 100) / total);
        uploadProgress.value = percent;
        uploadLabel.textContent = percent < 100 ? `Передача файла: ${percent}%` : "Файл передан, идёт приём…";
      });
      notify("ok", "Файл принят, индексация запущена.");
      form.reset();
      await load();
      clearTimeout(timer);
      timer = setTimeout(tick, POLL_ACTIVE_MS);
    } catch (err) {
      if (err.status === 401) return;
      notify("err", err.status === 409 ? `Загрузка отклонена: ${err.message}` : `Не удалось загрузить: ${err.message}`);
    } finally {
      sendButton.disabled = false;
      uploadProgress.hidden = true;
      uploadLabel.textContent = "";
    }
  }

  async function onCancel(c) {
    try {
      await api(`/api/jobs/${c.last_job.id}/cancel`, { method: "POST" });
      notify("info", "Отмена запрошена: индексация остановится после текущего пакета.");
      await load();
    } catch (err) {
      if (err.status !== 401) notify("err", `Не удалось отменить: ${err.message}`);
    }
  }

  async function onDelete(c) {
    const ok = await confirmModal(
      "Удалить конфигурацию?",
      `«${c.display_name || c.name}» будет удалена вместе с проиндексированными данными. Это нельзя отменить.`,
      "Удалить",
    );
    if (!ok) return;
    try {
      await api(`/api/configurations/${c.id}`, { method: "DELETE" });
      notify("ok", `Конфигурация «${c.display_name || c.name}» удалена.`);
      await load();
    } catch (err) {
      if (err.status !== 401) notify("err", `Не удалось удалить: ${err.message}`);
    }
  }

  async function onReindex(c) {
    const file = h("input", { type: "file", accept: ".zip,.txt" });
    const body = h("div", {},
      h("p", { text: `Конфигурация «${c.display_name || c.name}» будет проиндексирована заново.` }),
      h("label", { text: "Файл выгрузки (необязательно)" }), file,
      h("p", { class: "muted", text: "Если выгрузка сохранена на сервере (KEEP_UPLOADS=true), файл не нужен. Иначе приложите его." }),
    );
    if (!(await modal({ title: "Переиндексация", body, okLabel: "Запустить" }))) return;
    clearNotice();
    const data = new FormData();
    if (file.files[0]) data.append("file", file.files[0]);
    try {
      await upload(`/api/configurations/${c.id}/reindex`, data);
      notify("ok", "Переиндексация запущена.");
      await load();
      clearTimeout(timer);
      timer = setTimeout(tick, POLL_ACTIVE_MS);
    } catch (err) {
      if (err.status !== 401) notify("err", `Переиндексация не запущена: ${err.message}`);
    }
  }

  load().then(() => { if (!stopped) timer = setTimeout(tick, POLL_IDLE_MS); });
  return { stop() { stopped = true; clearTimeout(timer); } };
}
