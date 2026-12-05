from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from typing import List, Literal, Optional, Union
import os
import logging

import embedding_profiles

def _log_level() -> str:
    """Уровень логов из LOG_LEVEL (по умолчанию INFO); неверное значение — отказ старта."""
    value = os.getenv("LOG_LEVEL", "INFO").strip().upper() or "INFO"
    if value not in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"):
        raise SystemExit(f"LOG_LEVEL={value}: допустимо DEBUG, INFO, WARNING, ERROR, CRITICAL")
    return value


LOG_LEVEL = _log_level()

# Логи приложения; логи самого uvicorn — через UVICORN_LOG_LEVEL (см. docker-compose.yml)
logging.basicConfig(level=LOG_LEVEL)
logger = logging.getLogger(__name__)

app = FastAPI(
    title="OneMCP Embedding Service",
    description="Local embedding service using Sentence Transformers",
    version="0.1.0"
)

# CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Модель и параметры. EMBEDDING_MODEL — имя в .env; MODEL_NAME оставлено для совместимости
MODEL_NAME = os.getenv("EMBEDDING_MODEL") or os.getenv("MODEL_NAME") or "intfloat/multilingual-e5-small"
DEVICE = os.getenv("DEVICE", "cpu")
MAX_BATCH_SIZE = int(os.getenv("MAX_BATCH_SIZE", "100"))
EMBEDDING_DIM = int(os.getenv("EMBEDDING_DIM")) if os.getenv("EMBEDDING_DIM") else None

model = None
profile: embedding_profiles.ModelProfile = embedding_profiles.UNKNOWN
dimension: Optional[int] = None


def configure_model(loaded_model, model_name: str, requested_dim: Optional[int]):
    """Профиль, размер вектора и проверка prompt'ов модели. ValueError — ошибка конфигурации (старт не удаётся)."""
    model_profile = embedding_profiles.resolve_profile(model_name)
    native_dim = loaded_model.get_embedding_dimension()
    target_dim = embedding_profiles.resolve_dimension(model_profile, native_dim, requested_dim, model_name)
    # Prompt'ы берём из config_sentence_transformers.json модели; если их там нет — это ошибка профиля,
    # а не повод молча искать без префикса
    for prompt in (model_profile.query_prompt, model_profile.document_prompt):
        if prompt is not None and prompt not in (loaded_model.prompts or {}):
            raise ValueError(
                f"У модели {model_name} нет prompt «{prompt}» (есть: {sorted(loaded_model.prompts or {})}). "
                "Проверьте профиль в embedding_profiles.py."
            )
    return model_profile, native_dim, target_dim


@app.on_event("startup")
async def load_model():
    """Load the embedding model on startup"""
    global model, profile, dimension
    from sentence_transformers import SentenceTransformer

    try:
        logger.info(f"Loading model: {MODEL_NAME} on device: {DEVICE}")
        loaded = SentenceTransformer(MODEL_NAME, device=DEVICE)
        profile, native_dim, dimension = configure_model(loaded, MODEL_NAME, EMBEDDING_DIM)
        # Урезание по MRL: encode() сам обрежет вектор до truncate_dim
        if dimension != native_dim:
            loaded.truncate_dim = dimension
        model = loaded
        logger.info(
            f"Model loaded successfully. Dimension: {dimension} (native {native_dim}), "
            f"max_seq_length: {model.max_seq_length}, prefix profile: {profile.profile_id}"
        )
    except Exception as e:
        logger.error(f"Failed to load model: {e}")
        raise


class EmbeddingRequest(BaseModel):
    input: Union[str, List[str]]
    model: str = Field(default=MODEL_NAME)
    # Тип текста: префикс запроса/документа сервис ставит сам по профилю модели.
    # По умолчанию document — для обратной совместимости со старыми клиентами
    input_type: Literal["query", "document"] = "document"


class EmbeddingData(BaseModel):
    object: str = "embedding"
    embedding: List[float]
    index: int


class Usage(BaseModel):
    prompt_tokens: int
    total_tokens: int


class EmbeddingResponse(BaseModel):
    object: str = "list"
    data: List[EmbeddingData]
    model: str
    usage: Usage


@app.post("/v1/embeddings", response_model=EmbeddingResponse)
async def create_embeddings(request: EmbeddingRequest) -> EmbeddingResponse:
    """
    Create embeddings compatible with OpenAI API format
    """
    if model is None:
        raise HTTPException(status_code=503, detail="Model not loaded")

    # Convert input to list
    texts = [request.input] if isinstance(request.input, str) else request.input

    # Check batch size
    if len(texts) > MAX_BATCH_SIZE:
        raise HTTPException(
            status_code=400,
            detail=f"Batch size exceeds maximum allowed ({MAX_BATCH_SIZE})"
        )

    try:
        # Префикс по профилю модели: текстовый (e5) либо prompt_name из конфигурации модели (USER2)
        prompt_name = profile.prompt_for(request.input_type)
        if prompt_name is None:
            texts = [profile.text_for(t, request.input_type) for t in texts]

        embeddings = model.encode(
            texts,
            prompt_name=prompt_name,
            convert_to_numpy=True,
            normalize_embeddings=True,
            show_progress_bar=False,
            batch_size=32
        )

        # Calculate approximate token usage
        total_tokens = sum(len(t.split()) for t in texts)

        return EmbeddingResponse(
            object="list",
            data=[
                EmbeddingData(
                    object="embedding",
                    embedding=emb.tolist(),
                    index=i
                )
                for i, emb in enumerate(embeddings)
            ],
            model=request.model,
            usage=Usage(
                prompt_tokens=total_tokens,
                total_tokens=total_tokens
            )
        )

    except Exception as e:
        logger.error(f"Error generating embeddings: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/health")
async def health_check():
    """Health check endpoint"""
    return {
        "status": "ok" if model is not None else "model_not_loaded",
        "model": MODEL_NAME,
        "device": DEVICE,
        "dimension": dimension if model else None,
        "max_seq_length": model.max_seq_length if model else None,
        "prefix_profile": profile.profile_id if model else None,
        "mrl_dims": list(profile.mrl_dims) if model and profile.mrl_dims else None,
    }


@app.get("/")
async def root():
    """Root endpoint"""
    return {
        "service": "OneMCP Embedding Service",
        "model": MODEL_NAME,
        "status": "running"
    }
