// Экран «Справочники»: справка платформы (.hbk) и стандарты v8std.
// БСП и паттерны кода в интерфейс не входят (PLAN.md, п. 12), хотя API их отдаёт.
import { api, upload } from "./api.js";
import { h, clear, fmtDate, fmtNumber, fmtSize, badge, jobStatus, isActiveJob, confirmModal, notify, clearNotice } from "./ui.js";

const SHOWN = ["platform_docs", "v8std_docs"];
const POLL_ACTIVE_MS = 1500;
const POLL_IDLE_MS = 5000;

export function referencesView(root, ctx) {
  let items = [];
  let embedding = null;
  let loaded = false;
  let stopped = false;
  let timer = null;
  const box = h("div", { class: "refs" });
  root.append(h("h1", { text: "Справочники" }),
    h("p", { class: "muted", text: "Общие справочники для всех разработчиков. Они нужны отдельным инструментам MCP; инструменты по конфигурации работают без них." }),
    box);

  // Поля формы живут вне render(): перерисовка при опросе не должна сбрасывать выбранный файл
  const hbkFile = h("input", { type: "file", accept: ".hbk" });
  const hbkVersion = h("input", { type: "text", placeholder: "например, 8.3.24 (необязательно)" });
  const hbkProgress = h("progress", { max: 100, value: 0, hidden: true });
  const hbkLabel = h("span", { class: "muted" });
  const hbkButton = h("button", { type: "button", class: "btn btn-primary", text: "Загрузить", onclick: uploadHbk });

  async function load() {
    try {
      const data = await api("/api/references");
      items = data.references.filter((r) => SHOWN.includes(r.kind));
      embedding = data.embedding;
      loaded = true;
      render();
    } catch (e) {
      if (e.status !== 401) notify("err", `Не удалось получить справочники: ${e.message}`);
    }
  }

  async function tick() {
    if (stopped) return;
    const active = items.filter((r) => r.current_job);
    let delay = POLL_IDLE_MS;
    try {
      if (active.length) {
        delay = POLL_ACTIVE_MS;
        let finished = false;
        for (const item of active) {
          const job = await api(`/api/jobs/${item.current_job.job_id}`);
          if (isActiveJob(job)) {
            item.current_job = { ...item.current_job, ...job, job_id: job.id };
          } else {
            finished = true;
          }
        }
        if (stopped) return;
        if (finished) { await load(); ctx.refreshBanner(); } else render();
      } else {
        await load();
      }
    } catch (e) {
      if (e.status === 401) return;
    }
    if (!stopped) timer = setTimeout(tick, delay);
  }

  function kick() {
    clearTimeout(timer);
    timer = setTimeout(tick, POLL_ACTIVE_MS);
  }

  function render() {
    clear(box);
    if (!loaded) return;
    for (const r of items) box.append(card(r));
  }

  function card(r) {
    const running = !!r.current_job;
    const status = r.loaded ? badge("Загружен", "ok") : badge("Не загружен", "neutral");
    const head = h("div", { class: "card-head" }, h("h2", { text: r.title }), h("div", { class: "status-line" }, status,
      r.reindex_required ? badge("Нужна переиндексация", "warn") : null));

    const props = h("dl", { class: "props" });
    const add = (k, v) => props.append(h("dt", { text: k }), h("dd", { text: v }));
    add("Документов", r.loaded ? fmtNumber(r.documents_count) : "—");
    add("Загружен", r.loaded ? fmtDate(r.loaded_at) : "—");
    add("Кто загрузил", r.loaded ? (r.uploaded_by || "—") : "—");
    if (r.loaded && r.label) add("Версия", r.label);
    if (r.loaded && r.source_name) add("Источник", r.source_name + (r.source_size_bytes ? ` (${fmtSize(r.source_size_bytes)})` : ""));
    add("Модель эмбеддингов", r.loaded ? (r.embedding_model || "—") : "—");

    const parts = [head, props];
    if (r.reindex_required) {
      parts.push(h("div", { class: "tip warn", text: r.reindex_reason || "Справочник собран другой моделью эмбеддингов." }));
    }

    if (running) {
      const job = r.current_job;
      const percent = job.progress_percent || 0;
      parts.push(h("div", { class: "status-line" },
        badge(job.cancel_requested ? "Отменяется" : "Загрузка", "info"),
        h("progress", { max: 100, value: percent }),
        h("span", { class: "muted", text: job.total_documents ? `${percent}% (${job.documents_processed}/${job.total_documents})` : "подготовка" }),
        h("button", { type: "button", class: "btn btn-sm", text: "Отмена", disabled: !!job.cancel_requested, onclick: () => cancel(job.job_id) }),
      ));
    } else if (r.last_job && (r.last_job.status === "failed" || r.last_job.status === "cancelled")) {
      parts.push(h("div", {}, h("span", { class: "muted", text: `Последняя загрузка (${fmtDate(r.last_job.completed_at || r.last_job.created_at)}): ` }),
        jobStatus(r.last_job)));
    }

    parts.push(controls(r, running));
    return h("section", { class: "card" }, parts);
  }

  function controls(r, running) {
    const del = h("button", { type: "button", class: "btn btn-danger", text: "Удалить", disabled: running || !r.loaded, onclick: () => remove(r) });
    if (r.kind === "platform_docs") {
      hbkButton.disabled = running;
      return h("div", {},
        h("label", { text: "Файл shcntx_ru.hbk из каталога платформы 1С" }), hbkFile,
        h("label", { text: "Версия платформы" }), hbkVersion,
        h("div", { class: "form-actions" }, hbkButton, del, hbkProgress, hbkLabel),
      );
    }
    return h("div", {},
      h("p", { class: "muted", text: "Файл не нужен: сервер сам скачает стандарты с v8std.ru (нужен доступ в интернет с сервера)." }),
      h("div", { class: "form-actions" },
        h("button", { type: "button", class: "btn btn-primary", text: r.loaded ? "Обновить" : "Загрузить", disabled: running, onclick: loadV8std }),
        del),
    );
  }

  async function uploadHbk() {
    const file = hbkFile.files[0];
    if (!file) { notify("err", "Выберите файл .hbk."); return; }
    clearNotice();
    const data = new FormData();
    data.append("file", file);
    if (hbkVersion.value.trim()) data.append("platform_version", hbkVersion.value.trim());
    hbkButton.disabled = true;
    hbkProgress.hidden = false;
    hbkProgress.value = 0;
    try {
      await upload("/api/references/platform_docs", data, (done, total) => {
        const percent = Math.round((done * 100) / total);
        hbkProgress.value = percent;
        hbkLabel.textContent = percent < 100 ? `Передача файла: ${percent}%` : "Файл передан, идёт приём…";
      });
      notify("ok", "Файл принят, индексация справки запущена.");
      hbkFile.value = "";
      await load();
      kick();
    } catch (err) {
      if (err.status === 401) return;
      notify("err", err.status === 409 ? `Загрузка отклонена: ${err.message}` : `Не удалось загрузить: ${err.message}`);
    } finally {
      hbkProgress.hidden = true;
      hbkLabel.textContent = "";
      hbkButton.disabled = false;
    }
  }

  async function loadV8std() {
    clearNotice();
    try {
      await api("/api/references/v8std_docs", { method: "POST" });
      notify("ok", "Загрузка стандартов запущена.");
      await load();
      kick();
    } catch (err) {
      if (err.status === 401) return;
      notify("err", err.status === 409 ? `Загрузка отклонена: ${err.message}` : `Не удалось запустить загрузку: ${err.message}`);
    }
  }

  async function cancel(jobId) {
    try {
      await api(`/api/jobs/${jobId}/cancel`, { method: "POST" });
      notify("info", "Отмена запрошена.");
      await load();
    } catch (err) {
      if (err.status !== 401) notify("err", `Не удалось отменить: ${err.message}`);
    }
  }

  async function remove(r) {
    if (!(await confirmModal("Удалить справочник?", `«${r.title}» будет удалён. Инструменты, которым он нужен, перестанут находить данные, пока справочник не загружен снова.`, "Удалить"))) return;
    try {
      await api(`/api/references/${r.kind}`, { method: "DELETE" });
      notify("ok", `Справочник «${r.title}» удалён.`);
      await load();
    } catch (err) {
      if (err.status !== 401) notify("err", `Не удалось удалить: ${err.message}`);
    }
  }

  load().then(() => { if (!stopped) timer = setTimeout(tick, POLL_IDLE_MS); });
  return { stop() { stopped = true; clearTimeout(timer); } };
}
