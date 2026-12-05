"""
Авторизация mcp_server и indexing_api (PLAN.md, п. 4.3).

Два режима, задаются переменной AUTH_MODE:
  none  — токен не нужен (всё на одной машине, порт на 127.0.0.1);
  token — нужен заголовок `Authorization: Bearer <токен>`; токены берутся из
          ACCESS_TOKENS=имя:токен,имя:токен. Имя попадает в лог запросов (stdout)
          и в поле «кто загрузил» (configurations.uploaded_by), больше нигде не хранится.

Токены хранятся в памяти только в виде SHA-256, сравнение — hmac.compare_digest
по всем записям без раннего выхода.
"""

import contextvars
import hashlib
import hmac
import ipaddress
import logging
import os
from dataclasses import dataclass, field
from typing import Dict, List, Mapping, Optional, Tuple

from starlette.responses import Response
from starlette.types import ASGIApp, Receive, Scope, Send

logger = logging.getLogger(__name__)

AUTH_MODE_NONE = "none"
AUTH_MODE_TOKEN = "token"

# Имя «вызывающего» при AUTH_MODE=none: в логе и в uploaded_by
LOCAL_CALLER = "local"

# Токены-примеры из README: с ними AUTH_MODE=token не стартует (их знает любой, кто читал документацию)
DOCS_EXAMPLE_TOKENS = ("ВАШ_ТОКЕН", "ВАШ_ТОКЕН_1", "ВАШ_ТОКЕН_2")

# Адреса «всех интерфейсов»: с ними AUTH_MODE=none недопустим
_WILDCARD_BIND_ADDRESSES = {"0.0.0.0", "::", "[::]"}


class AuthConfigError(RuntimeError):
    """Ошибка конфигурации авторизации — сервис не должен стартовать."""


def _hash_token(token: str) -> bytes:
    return hashlib.sha256(token.encode("utf-8")).digest()


@dataclass(frozen=True)
class AuthConfig:
    mode: str
    # имя -> SHA-256 токена
    token_hashes: Dict[str, bytes] = field(default_factory=dict)

    @property
    def enabled(self) -> bool:
        return self.mode == AUTH_MODE_TOKEN

    def authenticate(self, token: str) -> Optional[str]:
        """Имя владельца токена или None. Проверяются все записи — время не зависит от совпадения."""
        candidate = _hash_token(token)
        matched: Optional[str] = None
        for name, digest in self.token_hashes.items():
            if hmac.compare_digest(candidate, digest) and matched is None:
                matched = name
        return matched


def parse_access_tokens(raw: str) -> Dict[str, bytes]:
    """Разбор `имя:токен,имя:токен` в {имя: sha256(токен)}."""
    result: Dict[str, bytes] = {}
    seen_hashes = set()
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        name, sep, token = item.partition(":")
        name, token = name.strip(), token.strip()
        if not sep or not name or not token:
            raise AuthConfigError(
                "ACCESS_TOKENS: каждая запись должна иметь вид имя:токен "
                "(имя и токен не пустые, записи через запятую)"
            )
        if name in result:
            raise AuthConfigError(f"ACCESS_TOKENS: имя '{name}' повторяется")
        digest = _hash_token(token)
        if digest in seen_hashes:
            raise AuthConfigError(f"ACCESS_TOKENS: у имени '{name}' токен совпадает с токеном другой записи")
        seen_hashes.add(digest)
        result[name] = digest
    return result


def load_auth_config(env: Optional[Mapping[str, str]] = None) -> AuthConfig:
    """Читает AUTH_MODE / ACCESS_TOKENS / BIND_ADDRESS и проверяет их согласованность.

    Raises:
        AuthConfigError: неизвестный режим, token без токенов или 0.0.0.0 без авторизации.
    """
    env = os.environ if env is None else env
    mode = (env.get("AUTH_MODE") or AUTH_MODE_NONE).strip().lower()
    bind_address = (env.get("BIND_ADDRESS") or "127.0.0.1").strip()

    if mode not in (AUTH_MODE_NONE, AUTH_MODE_TOKEN):
        raise AuthConfigError(f"AUTH_MODE='{mode}' не поддерживается: допустимо none или token")

    if mode == AUTH_MODE_NONE:
        if bind_address in _WILDCARD_BIND_ADDRESSES or _is_unspecified(bind_address):
            raise AuthConfigError(
                f"Отказ запуска: BIND_ADDRESS={bind_address} открывает сервис в сеть, "
                "а AUTH_MODE=none отключает авторизацию. Задайте AUTH_MODE=token и ACCESS_TOKENS "
                "или BIND_ADDRESS=127.0.0.1."
            )
        return AuthConfig(mode=mode)

    tokens = parse_access_tokens(env.get("ACCESS_TOKENS") or "")
    if not tokens:
        raise AuthConfigError("AUTH_MODE=token требует непустой ACCESS_TOKENS=имя:токен,имя:токен")
    _reject_docs_example_tokens(tokens)
    return AuthConfig(mode=mode, token_hashes=tokens)


def _reject_docs_example_tokens(tokens: Mapping[str, bytes]) -> None:
    """Отказ, если токен совпадает с примером из README. В сообщении только имя, сам токен не выводится."""
    example_hashes = [_hash_token(example) for example in DOCS_EXAMPLE_TOKENS]
    for name, digest in tokens.items():
        if any(hmac.compare_digest(digest, example) for example in example_hashes):
            raise AuthConfigError(
                f"ACCESS_TOKENS: токен '{name}' взят из примера в README, "
                "сгенерируйте свой: openssl rand -hex 32"
            )


def _is_unspecified(address: str) -> bool:
    try:
        return ipaddress.ip_address(address.strip("[]")).is_unspecified
    except ValueError:
        return False


# ============================================================================
# IP клиента и имя токена
# ============================================================================

def _env_list(name: str, default: str) -> List[str]:
    return [item.strip() for item in os.getenv(name, default).split(",") if item.strip()]


# Прямые соединения с этих адресов считаются доверенным обратным прокси,
# и для них IP клиента берётся из X-Forwarded-For.
TRUSTED_PROXY_CIDRS = [
    ipaddress.ip_network(cidr, strict=False)
    for cidr in _env_list("TRUSTED_PROXY_CIDRS", "127.0.0.1/32,::1/128,172.16.0.0/12,10.0.0.0/8,192.168.0.0/16")
]

# Имя токена из ACCESS_TOKENS (LOCAL_CALLER без авторизации, "-" вне запроса) — для лога вызовов
caller_name: contextvars.ContextVar[str] = contextvars.ContextVar("onemcp_caller_name", default="-")


def resolve_client_ip(peer_ip: Optional[str], forwarded_for: Optional[str]) -> Optional[str]:
    """IP клиента с учётом цепочки прокси.

    X-Forwarded-For учитывается, только если прямой собеседник — доверенный прокси.
    Цепочка читается справа налево с пропуском адресов доверенных прокси: первый
    внешний адрес — это клиент, его записал ближайший прокси. Левее него элементы
    мог подделать сам клиент.
    """
    if not peer_ip:
        return None
    try:
        peer = ipaddress.ip_address(peer_ip)
    except ValueError:
        return peer_ip
    if not forwarded_for or not any(peer in net for net in TRUSTED_PROXY_CIDRS):
        return peer_ip
    candidates = []
    for part in forwarded_for.split(","):
        try:
            candidates.append(ipaddress.ip_address(part.strip()))
        except ValueError:
            continue
    for candidate in reversed(candidates):
        if not any(candidate in net for net in TRUSTED_PROXY_CIDRS):
            return str(candidate)
    # Вся цепочка внутри доверенных сетей (локальная разработка) — берём самый дальний адрес
    return str(candidates[0]) if candidates else peer_ip


class AccessControlMiddleware:
    """Авторизация по Bearer-токену и строка в лог на каждый запрос.

    AUTH_MODE=none пропускает всех под именем LOCAL_CALLER. AUTH_MODE=token без валидного
    токена отвечает простым 401 (без WWW-Authenticate с метаданными OAuth: клиент не должен
    идти в OAuth-авторизацию на несуществующем сервере).

    Имя вызывающего кладётся в `scope["state"]["caller"]` (в обработчике — `request.state.caller`)
    и в contextvar `caller_name`.

    Args:
        protected_prefixes: если задан, проверяются только пути с этими префиксами
            (indexing_api: `/api/`, чтобы /health и статика веб-интерфейса оставались открытыми);
            None — защищены все пути (mcp_server).
        label: метка в строках лога.
        log: логгер; по умолчанию логгер этого модуля.
    """

    def __init__(
        self,
        app: ASGIApp,
        auth_config: AuthConfig,
        protected_prefixes: Optional[Tuple[str, ...]] = None,
        label: str = "HTTP",
        log: Optional[logging.Logger] = None,
    ) -> None:
        self.app = app
        self.auth_config = auth_config
        self.protected_prefixes = protected_prefixes
        self.label = label
        self.log = log or logger

    def _is_protected(self, path: str) -> bool:
        if self.protected_prefixes is None:
            return True
        return path.startswith(self.protected_prefixes)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not self._is_protected(scope["path"]):
            await self.app(scope, receive, send)
            return

        peer = scope.get("client")
        peer_ip = peer[0] if peer else None
        headers = {key: value for key, value in scope.get("headers", [])}
        client_ip = resolve_client_ip(
            peer_ip,
            headers[b"x-forwarded-for"].decode("latin-1") if b"x-forwarded-for" in headers else None,
        )

        caller = LOCAL_CALLER
        if self.auth_config.enabled:
            name = None
            authorization = headers.get(b"authorization", b"").decode("latin-1")
            scheme, _, token = authorization.partition(" ")
            if scheme.lower() == "bearer" and token.strip():
                name = self.auth_config.authenticate(token.strip())
            if name is None:
                self.log.warning("%s 401: ip=%s %s %s", self.label, client_ip, scope["method"], scope["path"])
                response = Response("Unauthorized", status_code=401, headers={"WWW-Authenticate": "Bearer"})
                await response(scope, receive, send)
                return
            caller = name

        self.log.info("%s request: token=%s ip=%s %s %s", self.label, caller, client_ip, scope["method"], scope["path"])
        scope.setdefault("state", {})["caller"] = caller
        ctx_token = caller_name.set(caller)
        try:
            await self.app(scope, receive, send)
        finally:
            caller_name.reset(ctx_token)
