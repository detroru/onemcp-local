"""Профили моделей эмбеддингов: префиксы запроса/документа и допустимые размеры вектора.

Профили собраны в одном месте. Модуль не импортирует torch и sentence-transformers,
поэтому его можно проверять без них.

Версия профиля (`version`) хранится в метаданных коллекций Qdrant. Любое изменение
префиксов, из-за которого старые векторы перестают соответствовать новым запросам,
требует повышения версии: тогда коллекции помечаются как требующие переиндексации.
"""

import logging
from dataclasses import dataclass
from typing import Optional, Tuple

logger = logging.getLogger(__name__)

QUERY = "query"
DOCUMENT = "document"
INPUT_TYPES = (QUERY, DOCUMENT)


@dataclass(frozen=True)
class ModelProfile:
    name: str
    version: int
    # Префиксы, которые сервис дописывает к тексту сам (e5)
    query_prefix: str = ""
    document_prefix: str = ""
    # Имена prompt'ов из config_sentence_transformers.json модели (USER2); None — не используются
    query_prompt: Optional[str] = None
    document_prompt: Optional[str] = None
    # Размеры вектора, на которых модель обучена (MRL); None — урезание не поддерживается
    mrl_dims: Optional[Tuple[int, ...]] = None
    # Размер вектора по умолчанию; None — полный размер модели
    default_dim: Optional[int] = None

    @property
    def profile_id(self) -> str:
        """Идентификатор для метаданных коллекций: «e5@1»."""
        return f"{self.name}@{self.version}"

    def text_for(self, text: str, input_type: str) -> str:
        """Текст с префиксом (для моделей, у которых префикс — часть текста)."""
        prefix = self.query_prefix if input_type == QUERY else self.document_prefix
        return f"{prefix}{text}"

    def prompt_for(self, input_type: str) -> Optional[str]:
        return self.query_prompt if input_type == QUERY else self.document_prompt


E5 = ModelProfile(name="e5", version=1, query_prefix="query: ", document_prefix="passage: ")

# Размеры MRL из карточек моделей на Hugging Face
USER2_SMALL = ModelProfile(
    name="user2", version=1, query_prompt="search_query", document_prompt="search_document",
    mrl_dims=(32, 64, 128, 256, 384),
)
USER2_BASE = ModelProfile(
    name="user2", version=1, query_prompt="search_query", document_prompt="search_document",
    mrl_dims=(32, 64, 128, 256, 384, 512, 768), default_dim=384,
)
# Дообучена на USER2-base; MRL: 768/512/384/256/128/64/32
USER2_1C_CODE = ModelProfile(
    name="user2", version=1, query_prompt="search_query", document_prompt="search_document",
    mrl_dims=(32, 64, 128, 256, 384, 512, 768), default_dim=384,
)
UNKNOWN = ModelProfile(name="none", version=1)

_KNOWN = {
    "intfloat/multilingual-e5-base": E5,
    "intfloat/multilingual-e5-small": E5,
    "intfloat/multilingual-e5-large": E5,
    "deepvk/user2-small": USER2_SMALL,
    "deepvk/user2-base": USER2_BASE,
    "pruhanlp/user2-1c-code": USER2_1C_CODE,
}


def resolve_profile(model_name: str) -> ModelProfile:
    """Профиль по имени модели. Неизвестная модель — без префиксов, с предупреждением."""
    profile = _KNOWN.get(model_name.strip().lower())
    if profile is None:
        logger.warning(
            "Модель %s не описана в профилях: префиксы запроса и документа не добавляются, "
            "урезание вектора (EMBEDDING_DIM) недоступно. Добавьте профиль в embedding_profiles.py.",
            model_name,
        )
        return UNKNOWN
    return profile


def resolve_dimension(profile: ModelProfile, native_dim: int, requested: Optional[int], model_name: str) -> int:
    """Итоговый размер вектора: EMBEDDING_DIM, иначе значение по умолчанию профиля, иначе полный размер.

    Ошибка (ValueError), если запрошенный размер модель не поддерживает.
    """
    if requested is None:
        default = profile.default_dim
        if default is not None and default <= native_dim:
            return default
        return native_dim
    if requested == native_dim:
        return requested
    if requested > native_dim:
        raise ValueError(
            f"EMBEDDING_DIM={requested} больше размера вектора модели {model_name} ({native_dim})"
        )
    if profile.mrl_dims is None:
        raise ValueError(
            f"EMBEDDING_DIM={requested}: модель {model_name} не поддерживает урезание вектора "
            f"(полный размер {native_dim}). Уберите EMBEDDING_DIM или выберите модель с MRL."
        )
    if requested not in profile.mrl_dims:
        raise ValueError(
            f"EMBEDDING_DIM={requested}: модель {model_name} обучена на размерах "
            f"{', '.join(map(str, profile.mrl_dims))}"
        )
    return requested
