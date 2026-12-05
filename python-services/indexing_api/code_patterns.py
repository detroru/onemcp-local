"""Паттерны кода 1С: проверка формата файла пользователя `{metadata, patterns}`.

Формат (как у загрузчика закрытого OneMCP, но с понятными ошибками):

    {
      "metadata": {"total_patterns": 2, "generated_at": "2026-01-01T00:00:00", "generator": "...",
                   "source": "...", "description": "..."},
      "patterns": {
        "<task_type>": {
          "title": "...",                      # необязательно, по умолчанию task_type
          "when_to_use": "..." | ["...", ...],
          "skeleton": "...", "example": "...",
          "key_points": ["..."], "common_mistakes": ["..."],
          "related_patterns": ["..."],         # необязательно
          "api_calls": ["..."],                # необязательно
          "module_type": "ObjectModule", "module_path": "..."
        }
      }
    }

`task_type` — латиница, цифры, `_` и `-`: по такому имени паттерн запрашивает get_1c_code_pattern.
Поля `metadata` носят справочный характер: `total_patterns`, если указан, обязан совпадать с числом
паттернов; остальные при отсутствии получают нейтральные значения.
"""

import datetime as dt
import json
import re
from typing import Any, Dict, List, Tuple

MAX_CODE_PATTERNS_BYTES = 10 * 1024 * 1024
TASK_TYPE_RE = re.compile(r"^[A-Za-z0-9_-]+$")
MAX_TASK_TYPE_LEN = 255          # колонки task_type, title, module_type, module_path — VARCHAR(255)
STRING_FIELDS = ("skeleton", "example", "module_type", "module_path")
LIST_FIELDS = ("key_points", "common_mistakes")
OPTIONAL_LIST_FIELDS = ("related_patterns", "api_calls")


class CodePatternsFormatError(ValueError):
    """Файл не соответствует формату; message — готовый текст для пользователя (HTTP 400)."""


def _string_list(value: Any, where: str) -> List[str]:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise CodePatternsFormatError(f"{where}: ожидается список строк")
    return value


def parse_code_patterns(content: bytes) -> Tuple[Dict[str, Any], Dict[str, Dict[str, Any]]]:
    """Разбирает и проверяет файл. Возвращает (metadata, patterns) в нормализованном виде:
    у каждого паттерна заданы все известные поля, `when_to_use` — строка, лишние поля сохранены."""
    try:
        data = json.loads(content.decode("utf-8-sig"))
    except UnicodeDecodeError:
        raise CodePatternsFormatError("Файл не в кодировке UTF-8") from None
    except json.JSONDecodeError as e:
        raise CodePatternsFormatError(f"Некорректный JSON: {e}") from None

    if not isinstance(data, dict) or "metadata" not in data or "patterns" not in data:
        raise CodePatternsFormatError("Неверная структура: в корне JSON должны быть поля «metadata» и «patterns»")
    metadata, patterns = data["metadata"], data["patterns"]
    if not isinstance(metadata, dict):
        raise CodePatternsFormatError("«metadata» должно быть объектом")
    if not isinstance(patterns, dict) or not patterns:
        raise CodePatternsFormatError("«patterns» должно быть непустым объектом {task_type: паттерн}")

    total = metadata.get("total_patterns")
    if total is not None and total != len(patterns):
        raise CodePatternsFormatError(
            f"metadata.total_patterns ({total}) не совпадает с числом паттернов ({len(patterns)})")

    generated_at = metadata.get("generated_at")
    if generated_at is None:
        generated = dt.datetime.now()
    else:
        try:
            generated = dt.datetime.fromisoformat(str(generated_at).replace("Z", "+00:00"))
        except ValueError:
            raise CodePatternsFormatError(
                f"metadata.generated_at: «{generated_at}» — не дата в формате ISO 8601") from None
        if generated.tzinfo is not None:
            generated = generated.astimezone().replace(tzinfo=None)   # колонка TIMESTAMP без пояса
    normalized_meta = {
        "generated_at": generated,
        "generator": str(metadata.get("generator") or "user")[:255],
        "source": str(metadata.get("source") or ""),
        "description": str(metadata.get("description") or ""),
    }

    result: Dict[str, Dict[str, Any]] = {}
    for task_type, pattern in patterns.items():
        where = f"patterns.{task_type}"
        if not TASK_TYPE_RE.match(task_type) or len(task_type) > MAX_TASK_TYPE_LEN:
            raise CodePatternsFormatError(
                f"{where}: имя паттерна может содержать только латиницу, цифры, «_» и «-» "
                f"(до {MAX_TASK_TYPE_LEN} символов): по нему паттерн запрашивает get_1c_code_pattern")
        if not isinstance(pattern, dict):
            raise CodePatternsFormatError(f"{where}: ожидается объект")
        item: Dict[str, Any] = dict(pattern)   # лишние поля пользователя сохраняются: get_1c_code_pattern отдаёт паттерн целиком
        title = pattern.get("title", task_type)
        if not isinstance(title, str) or not title.strip():
            raise CodePatternsFormatError(f"{where}.title: ожидается непустая строка")
        item["title"] = title[:255]

        when = pattern.get("when_to_use")
        if isinstance(when, list):
            when = " ".join(_string_list(when, f"{where}.when_to_use"))
        if not isinstance(when, str) or not when.strip():
            raise CodePatternsFormatError(f"{where}.when_to_use: нужна непустая строка или список строк")
        item["when_to_use"] = when

        for name in STRING_FIELDS:
            value = pattern.get(name)
            if not isinstance(value, str) or not value.strip():
                raise CodePatternsFormatError(f"{where}.{name}: нужна непустая строка")
            if name in ("module_type", "module_path") and len(value) > 255:
                raise CodePatternsFormatError(f"{where}.{name}: длиннее 255 символов")
            item[name] = value
        for name in LIST_FIELDS:
            if name not in pattern:
                raise CodePatternsFormatError(f"{where}.{name}: поле обязательно (список строк)")
            item[name] = _string_list(pattern[name], f"{where}.{name}")
        for name in OPTIONAL_LIST_FIELDS:
            item[name] = _string_list(pattern.get(name, []), f"{where}.{name}")
        result[task_type] = item
    return normalized_meta, result
