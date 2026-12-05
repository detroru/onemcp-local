// Экран «Подключение»: адрес MCP и готовые конфиги клиентов.
// Форматы сверены с документацией клиентов (ссылки — в README и в отчёте этапа 5).
import { getToken } from "./api.js";
import { h, clear } from "./ui.js";

const SERVER_NAME = "onemcp";
const MCP_REMOTE_VERSION = "0.17.4";   // версия фиксируется: пакет запускается через npx
const TOKEN_PLACEHOLDER = "ВАШ_ТОКЕН";

// Публичный адрес: PUBLIC_MCP_URL с сервера, иначе адрес страницы с портом MCP
export function defaultMcpUrl(config) {
  if (config.mcp_url) return config.mcp_url;
  return `${location.protocol}//${location.hostname}:${config.mcp_port}/mcp`;
}

const json = (value) => JSON.stringify(value, null, 2);

export function buildSnippets(url, token, authEnabled) {
  const header = `Authorization: Bearer ${token}`;
  const bearer = `Bearer ${token}`;
  const snippets = {};

  snippets.claude = {
    title: "Claude Code",
    blocks: [
      {
        label: "Команда (хранится в ~/.claude.json, только для текущего проекта)",
        text: authEnabled
          ? `claude mcp add --transport http ${SERVER_NAME} ${url} \\\n  --header "${header}"`
          : `claude mcp add --transport http ${SERVER_NAME} ${url}`,
      },
      {
        label: "Либо файл .mcp.json в корне проекта (токен берётся из переменной окружения ONEMCP_TOKEN)",
        text: json({ mcpServers: { [SERVER_NAME]: {
          type: "http", url,
          ...(authEnabled ? { headers: { Authorization: "Bearer ${ONEMCP_TOKEN}" } } : {}),
        } } }),
      },
    ],
    note: "Флаг --scope user делает сервер доступным во всех проектах. Проверка: claude mcp list.",
  };

  snippets.cursor = {
    title: "Cursor",
    blocks: [{
      label: "Файл .cursor/mcp.json в проекте или ~/.cursor/mcp.json для всех проектов",
      text: json({ mcpServers: { [SERVER_NAME]: {
        url,
        ...(authEnabled ? { headers: { Authorization: bearer } } : {}),
      } } }),
    }],
    note: authEnabled
      ? "Чтобы не хранить токен в файле, укажите \"Bearer ${env:ONEMCP_TOKEN}\" и задайте переменную окружения."
      : null,
  };

  snippets.vscode = {
    title: "VS Code",
    blocks: [{
      label: "Файл .vscode/mcp.json в проекте (или команда «MCP: Open User Configuration»)",
      text: json(authEnabled
        ? {
            inputs: [{ type: "promptString", id: "onemcp-token", description: "Токен OneMCP", password: true }],
            servers: { [SERVER_NAME]: { type: "http", url, headers: { Authorization: "Bearer ${input:onemcp-token}" } } },
          }
        : { servers: { [SERVER_NAME]: { type: "http", url } } }),
    }],
    note: authEnabled ? "VS Code спросит токен при первом запуске сервера и сохранит его; в файле токена нет." : null,
  };

  const remoteArgs = ["-y", `mcp-remote@${MCP_REMOTE_VERSION}`, url];
  if (authEnabled) remoteArgs.push("--header", "Authorization:${AUTH_HEADER}");
  if (url.startsWith("http://")) remoteArgs.push("--allow-http");
  snippets.desktop = {
    title: "Claude Desktop",
    blocks: [{
      label: "Файл claude_desktop_config.json (через прокси mcp-remote; нужен Node.js)",
      text: json({ mcpServers: { [SERVER_NAME]: {
        command: "npx",
        args: remoteArgs,
        ...(authEnabled ? { env: { AUTH_HEADER: bearer } } : {}),
      } } }),
    }],
  };
  return snippets;
}

// Кнопка «Копировать». navigator.clipboard доступен только в защищённом контексте (https, localhost),
// а сервер в локальной сети открыт по http: тогда выделяем текст и копируем через execCommand.
function copyButton(getText, getPre) {
  const button = h("button", { type: "button", class: "btn btn-sm", text: "Копировать" });
  button.addEventListener("click", async () => {
    let ok = false;
    try {
      if (navigator.clipboard && window.isSecureContext) {
        await navigator.clipboard.writeText(getText());
        ok = true;
      }
    } catch (e) { /* пробуем запасной путь */ }
    if (!ok) {
      const pre = getPre();
      const range = document.createRange();
      range.selectNodeContents(pre);
      const selection = window.getSelection();
      selection.removeAllRanges();
      selection.addRange(range);
      try { ok = document.execCommand("copy"); } catch (e) { ok = false; }
    }
    button.textContent = ok ? "Скопировано" : "Выделено: нажмите Ctrl+C";
    setTimeout(() => { button.textContent = "Копировать"; }, 2000);
  });
  return button;
}

export function connectView(root, ctx) {
  const config = ctx.config;
  const authEnabled = config.auth_mode === "token";
  const urlInput = h("input", { type: "text", id: "mcp-url", value: defaultMcpUrl(config), spellcheck: "false" });
  const useToken = h("input", { type: "checkbox", id: "use-token" });
  const out = h("div");

  const redraw = () => {
    const url = urlInput.value.trim() || defaultMcpUrl(config);
    const token = authEnabled && useToken.checked ? getToken() : TOKEN_PLACEHOLDER;
    const s = buildSnippets(url, token, authEnabled);
    clear(out);
    for (const key of ["claude", "cursor", "vscode", "desktop"]) out.append(section(s[key], key));
  };

  function section(item, key) {
    const wrap = h("section", { class: "card" }, h("h2", { text: item.title }));
    if (key === "desktop") {
      wrap.append(
        h("div", { class: "tip warn" },
          h("p", { text: "Подключение через «Настройки → Коннекторы» в Claude Desktop не подойдёт: по документации Anthropic, оно обращается к серверу из облака Anthropic, поэтому сервер в локальной сети или на этом компьютере оттуда недоступен." }),
          h("p", { text: "Файл claude_desktop_config.json описывает локально запускаемые (stdio) серверы и не принимает адрес удалённого HTTP-сервера. Рабочий путь — сторонний прокси mcp-remote: он запускается локально и пересылает запросы на сервер, добавляя заголовок Authorization." }),
        ),
      );
    }
    for (const block of item.blocks) {
      const pre = h("pre", { class: "snippet" }, h("code", { text: block.text }));
      wrap.append(h("div", { class: "snippet-head" },
        h("span", { class: "muted", text: block.label }),
        copyButton(() => block.text, () => pre),
      ), pre);
    }
    if (item.note) wrap.append(h("p", { class: "muted", text: item.note }));
    if (key === "desktop") {
      wrap.append(h("p", { class: "muted", text: `Путь к файлу: macOS — ~/Library/Application Support/Claude/claude_desktop_config.json, Windows — %APPDATA%\\Claude\\claude_desktop_config.json. После правки перезапустите Claude Desktop. Пакет mcp-remote — сторонний (MIT), версия зафиксирована; перед использованием проверьте актуальную.` }));
    }
    return wrap;
  }

  urlInput.addEventListener("input", redraw);
  useToken.addEventListener("change", redraw);

  root.append(
    h("h1", { text: "Подключение" }),
    h("div", { class: "card" },
      h("label", { for: "mcp-url", text: "Адрес MCP-сервера" }), urlInput,
      h("p", { class: "muted", text: config.mcp_url
        ? "Адрес задан администратором (PUBLIC_MCP_URL)."
        : `PUBLIC_MCP_URL не задан: адрес собран из адреса этой страницы и порта MCP (${config.mcp_port}). Если сервер доступен по другому адресу, поправьте его.` }),
      authEnabled
        ? h("div", {},
            h("p", { text: `Сервер требует токен: в конфигах он указан как ${TOKEN_PLACEHOLDER}. Подставьте свой токен из ACCESS_TOKENS.` }),
            h("label", { class: "check", for: "use-token" }, useToken, "Подставить в конфиги мой токен, с которым я вошёл (осторожно при демонстрации экрана)"))
        : h("p", { class: "muted", text: "Сервер работает без авторизации (AUTH_MODE=none): токен не нужен." }),
    ),
    out,
  );
  redraw();
  return { stop() {} };
}
