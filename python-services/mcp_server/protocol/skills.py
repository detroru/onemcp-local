"""
Расширение MCP «Skills over MCP» (`io.modelcontextprotocol/skills`, SEP-2640): методы skills/list и
skills/get и чтение файлов навыка через resources/read.

Модели и проверки соответствия портированы из modelcontextprotocol/python-sdk, PR #3485
(src/mcp/shared/skills.py, src/mcp/server/skills.py; лицензия MIT). Когда пакет `mcp` выйдет с
`mcp.server.skills`, этот модуль заменяется им. Метод resources/directory/read не реализован и не
объявляется (настройки расширения — `{}`).

Файлы навыков берутся из skills_catalog (mcp_server/skills/<имя>/). Текст файла — шаблон; манифест
(digest, size, frontmatter) считается по ОТРЕНДЕРЕННЫМ байтам, теми же, что отдаёт resources/read.
"""

import hashlib
import logging
import re
from typing import Annotated, Any, Dict, List, Literal, Optional, Tuple
from urllib.parse import unquote, urlsplit

from mcp_types import CacheableResult, PaginatedRequestParams, PaginatedResult, RequestParams
from mcp_types.jsonrpc import INTERNAL_ERROR, INVALID_PARAMS
from mcp_types.version import MODERN_PROTOCOL_VERSIONS
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, ValidationError, model_validator
from pydantic.alias_generators import to_camel

from mcp.shared.exceptions import MCPError

from mcp_server import skills_catalog
from mcp_server.settings import get_public_web_url

logger = logging.getLogger(__name__)

EXTENSION_ID = "io.modelcontextprotocol/skills"
METHOD_LIST = "skills/list"
METHOD_GET = "skills/get"

SKILL_SCHEME = "skill"
SKILL_AUTHORITY = "onemcp"
SKILL_URI_PREFIX = f"{SKILL_SCHEME}://{SKILL_AUTHORITY}/"

_NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")


# ============================================================================
# Модели (порт PR #3485, mcp/shared/skills.py)
# ============================================================================

def _check_digest(value: str) -> str:
    if not _DIGEST_RE.fullmatch(value):
        raise ValueError(f"invalid SHA-256 digest {value!r}; expected 'sha256:' + 64 lowercase hex characters")
    return value


class _SkillModel(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


class SkillResource(_SkillModel):
    """Один файл манифеста навыка: {uri, digest, size}."""

    uri: str
    digest: Annotated[str, AfterValidator(_check_digest)]
    size: Annotated[int, Field(ge=0)]


Frontmatter = Dict[str, Any]
SkillResources = List[SkillResource] | Literal["dynamic"]


def skill_name_from_uri(uri: str) -> str:
    """Имя навыка из URI его SKILL.md (последний сегмент пути перед /SKILL.md; без пути — authority).
    ValueError — URI не абсолютный или не оканчивается на /SKILL.md."""
    parts = urlsplit(uri)
    if not parts.scheme or parts.query or parts.fragment:
        raise ValueError(f"skill URI {uri!r} is not a valid absolute resource URI")
    if not parts.path.endswith("/SKILL.md"):
        raise ValueError(f"skill URI {uri!r} must end in /SKILL.md")
    directory = parts.path[: -len("/SKILL.md")].strip("/")
    if directory:
        name = directory.rsplit("/", 1)[-1]
    else:
        name = parts.hostname or ""
    if not name:
        raise ValueError(f"skill URI {uri!r} has no skill name")
    return name


def _validate_resource_uri_in_skill(skill_uri: str, resource_uri: str) -> None:
    """ValueError, если resource_uri не указывает на файл внутри каталога навыка skill_uri."""
    skill_parts = urlsplit(skill_uri)
    resource_parts = urlsplit(resource_uri)
    if not resource_parts.scheme or resource_parts.query or resource_parts.fragment:
        raise ValueError(f"resource URI {resource_uri!r} is invalid")
    if resource_uri.endswith("/"):
        raise ValueError(f"resource URI {resource_uri!r} names a directory, not a file")
    if skill_parts.scheme != resource_parts.scheme or skill_parts.netloc != resource_parts.netloc:
        raise ValueError(f"resource URI {resource_uri!r} is outside the skill root {skill_uri!r}")
    root = skill_parts.path[: -len("/SKILL.md")]
    if resource_parts.path != skill_parts.path and not resource_parts.path.startswith(root + "/"):
        raise ValueError(f"resource URI {resource_uri!r} is outside the skill root {skill_uri!r}")
    if any(segment in (".", "..") for segment in resource_parts.path.split("/")):
        raise ValueError(f"resource URI {resource_uri!r} contains a traversal segment")


class Skill(_SkillModel):
    """Элемент skills/list и skills/get. Соответствие SEP-2640 проверяется при создании."""

    uri: str
    frontmatter: Frontmatter
    resources: SkillResources

    @model_validator(mode="after")
    def _check_conformance(self) -> "Skill":
        name = skill_name_from_uri(self.uri)
        frontmatter_name = self.frontmatter.get("name")
        if (
            not isinstance(frontmatter_name, str)
            or not _NAME_RE.fullmatch(frontmatter_name)
            or len(frontmatter_name) > 64
        ):
            raise ValueError(f"skill {self.uri!r} frontmatter name must be 1-64 lowercase, digits, or hyphens")
        if frontmatter_name != name:
            raise ValueError(
                f"skill {self.uri!r} frontmatter name {frontmatter_name!r} does not match URI name {name!r}"
            )
        description = self.frontmatter.get("description")
        if not isinstance(description, str) or not (1 <= len(description) <= 1024):
            raise ValueError(f"skill {self.uri!r} frontmatter description must contain 1 to 1024 characters")
        if self.resources == "dynamic":
            return self
        seen: set = set()
        for resource in self.resources:
            _validate_resource_uri_in_skill(self.uri, resource.uri)
            if resource.uri in seen:
                raise ValueError(f"skill {self.uri!r} lists resource {resource.uri!r} more than once")
            seen.add(resource.uri)
        if self.uri not in seen:
            raise ValueError(f"skill {self.uri!r} resources does not include its own SKILL.md")
        return self


class ListSkillsParams(PaginatedRequestParams):
    """Параметры skills/list."""


class ListSkillsResult(PaginatedResult, CacheableResult):
    """Результат skills/list; два навыка с одним uri недопустимы."""

    skills: List[Skill]

    @model_validator(mode="after")
    def _check_unique_uris(self) -> "ListSkillsResult":
        seen: set = set()
        for skill in self.skills:
            if skill.uri in seen:
                raise ValueError(f"skills/list result lists skill {skill.uri!r} more than once")
            seen.add(skill.uri)
        return self


class GetSkillParams(RequestParams):
    """Параметры skills/get."""

    uri: str


class GetSkillResult(CacheableResult):
    """Результат skills/get."""

    skill: Skill


# ============================================================================
# Протокол
# ============================================================================

def finalize_cacheable(result: CacheableResult, protocol_version: str) -> Any:
    """ttlMs/cacheScope (SEP-2549) допустимы только с версии 2026-07-28; для старых соединений
    расширенные методы никто не очищает, поэтому поля убираем здесь (как в PR #3485)."""
    if protocol_version in MODERN_PROTOCOL_VERSIONS:
        return result
    dumped = result.model_dump(by_alias=True, mode="json", exclude_none=True)
    dumped.pop("ttlMs", None)
    dumped.pop("cacheScope", None)
    return dumped


def skill_uri(skill_name: str, rel_path: str = skills_catalog.SKILL_FILE) -> str:
    return f"{SKILL_URI_PREFIX}{skill_name}/{rel_path}"


def _mime_type(rel_path: str) -> str:
    return "text/markdown" if rel_path.lower().endswith(".md") else "text/plain"


class SkillsProtocol:
    """skills/list, skills/get и чтение файлов навыков. Без состояния и без БД."""

    @staticmethod
    def _rendered(skill_name: str, rel_path: str) -> bytes:
        return skills_catalog.render_skill_file(skill_name, rel_path, get_public_web_url())

    def _build_skill(self, skill_name: str) -> Skill:
        skill_md = self._rendered(skill_name, skills_catalog.SKILL_FILE).decode("utf-8")
        frontmatter = skills_catalog.parse_frontmatter(skill_md)
        resources = []
        for rel in skills_catalog.list_skill_files(skill_name):
            data = self._rendered(skill_name, rel)
            resources.append(SkillResource(
                uri=skill_uri(skill_name, rel),
                digest="sha256:" + hashlib.sha256(data).hexdigest(),
                size=len(data)))
        return Skill(uri=skill_uri(skill_name), frontmatter=frontmatter, resources=resources)

    def list_skills(self, params: Optional[ListSkillsParams] = None) -> ListSkillsResult:
        """Все навыки одной страницей. Непустой cursor недопустим: мы его никогда не выдаём."""
        if params is not None and params.cursor:
            raise MCPError(code=INVALID_PARAMS, message="Invalid cursor")
        try:
            return ListSkillsResult(
                skills=[self._build_skill(name) for name in skills_catalog.list_skill_names()])
        except (ValidationError, ValueError, OSError):
            logger.exception("skills/list: каталог навыков не соответствует SEP-2640")
            raise MCPError(code=INTERNAL_ERROR, message="Handler returned an invalid result") from None

    def get_skill(self, params: GetSkillParams) -> GetSkillResult:
        """Манифест одного навыка по URI его SKILL.md."""
        try:
            name = skill_name_from_uri(params.uri)
        except ValueError as exc:
            raise MCPError(code=INVALID_PARAMS, message=str(exc)) from exc
        if params.uri != skill_uri(name):
            raise MCPError(code=INVALID_PARAMS, message=f"Unknown skill: {params.uri}")
        try:
            return GetSkillResult(skill=self._build_skill(name))
        except skills_catalog.SkillNotFound:
            raise MCPError(code=INVALID_PARAMS, message=f"Unknown skill: {params.uri}") from None
        except (ValidationError, ValueError, OSError):
            logger.exception("skills/get: навык %s не соответствует SEP-2640", name)
            raise MCPError(code=INTERNAL_ERROR, message="Handler returned an invalid result") from None

    @staticmethod
    def _split_uri(uri: str) -> Tuple[str, str]:
        """skill://onemcp/<навык>/<путь> -> (навык, путь). ValueError — URI не наш или путь небезопасен."""
        parts = urlsplit(uri)
        if parts.scheme != SKILL_SCHEME or parts.netloc != SKILL_AUTHORITY or parts.query or parts.fragment:
            raise ValueError(f"Unknown resource URI: {uri}")
        segments = unquote(parts.path).lstrip("/").split("/")
        if len(segments) < 2 or any(s in ("", ".", "..") or "\\" in s or "\x00" in s for s in segments):
            raise ValueError(f"Unknown resource URI: {uri}")
        return segments[0], "/".join(segments[1:])

    def read_file(self, uri: str) -> Tuple[str, str]:
        """Текст файла навыка и MIME-тип для resources/read. ValueError — URI неизвестен."""
        name, rel = self._split_uri(uri)
        try:
            data = self._rendered(name, rel)
        except skills_catalog.SkillNotFound:
            raise ValueError(f"Unknown resource URI: {uri}") from None
        return data.decode("utf-8"), _mime_type(rel)
