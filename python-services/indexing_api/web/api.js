// Клиент API: токен в localStorage, заголовок Authorization, сброс токена при 401.

const TOKEN_KEY = "onemcp_token";

export class ApiError extends Error {
  constructor(status, message) {
    super(message);
    this.status = status;
  }
}

export const getToken = () => localStorage.getItem(TOKEN_KEY) || "";
export const setToken = (token) => localStorage.setItem(TOKEN_KEY, token);
export const clearToken = () => localStorage.removeItem(TOKEN_KEY);

// Подписчик на 401 (устанавливается в app.js)
let onUnauthorized = () => {};
export const setUnauthorizedHandler = (fn) => { onUnauthorized = fn; };

function authHeaders() {
  const token = getToken();
  return token ? { Authorization: `Bearer ${token}` } : {};
}

// Текст ошибки из ответа FastAPI: detail — строка или список ошибок валидации
function errorText(status, data, fallbackText) {
  const detail = data && data.detail;
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) return detail.map((d) => d.msg || JSON.stringify(d)).join("; ");
  return fallbackText || `Ошибка ${status}`;
}

function handleStatus(status, data, text) {
  if (status === 401) {
    clearToken();
    onUnauthorized();
    throw new ApiError(401, "Токен не принят");
  }
  if (status < 200 || status >= 300) throw new ApiError(status, errorText(status, data, text));
}

export async function api(path, { method = "GET", form } = {}) {
  let response;
  try {
    response = await fetch(path, { method, headers: authHeaders(), body: form });
  } catch (e) {
    throw new ApiError(0, "Сервер недоступен");
  }
  const text = await response.text();
  let data = null;
  try { data = text ? JSON.parse(text) : null; } catch (e) { /* не JSON */ }
  handleStatus(response.status, data, text.slice(0, 200));
  return data;
}

// Загрузка файла через XMLHttpRequest: fetch не отдаёт прогресс отправки
export function upload(path, form, onProgress) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("POST", path);
    for (const [k, v] of Object.entries(authHeaders())) xhr.setRequestHeader(k, v);
    xhr.upload.onprogress = (e) => {
      if (e.lengthComputable && onProgress) onProgress(e.loaded, e.total);
    };
    xhr.onerror = () => reject(new ApiError(0, "Сервер недоступен"));
    xhr.onload = () => {
      let data = null;
      try { data = xhr.responseText ? JSON.parse(xhr.responseText) : null; } catch (e) { /* не JSON */ }
      try {
        handleStatus(xhr.status, data, xhr.responseText.slice(0, 200));
        resolve(data);
      } catch (e) {
        reject(e);
      }
    };
    xhr.send(form);
  });
}
