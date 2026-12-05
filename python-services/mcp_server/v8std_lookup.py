"""Сводный wrapper для использования v8std в check_1c_code.

Совмещает два источника:
1. Локальные правила (`retrieval-rules.yml`) — детерминированный матчинг по коду
   и диагностическим кодам линтера. Работает без сети.
2. Семантический поиск через `indexing_api` (Qdrant + модель эмбеддингов) — находит
   релевантные стандарты по тексту кода.

Используется в MCPTools.check_1c_code как третья параллельная ветка.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence

import httpx

from mcp_server.tools import IndexUnavailableError, raise_for_status
from v8std_docs.retrieval_rules import RetrievalRules, RuleMatch

logger = logging.getLogger(__name__)

# Для top-N семантических результатов в сниппет идет суть стандарта (content_chunk),
# для остальных — краткое описание
FULL_SNIPPET_TOP = 3
FULL_SNIPPET_LIMIT = 4000
SHORT_SNIPPET_LIMIT = 300
# Порог релевантности семантики; переопределяется env V8STD_MIN_SCORE
DEFAULT_MIN_SCORE = 0.65


@dataclass
class V8StdLookupItem:
    page_id: str
    title: str
    url: str
    snippet: Optional[str] = None
    match_reason: Optional[str] = None


@dataclass
class V8StdLookupResult:
    available: bool = True
    items: List[V8StdLookupItem] = field(default_factory=list)
    diagnostic_links: List[V8StdLookupItem] = field(default_factory=list)
    skipped_reason: Optional[str] = None
    # Справочник стандартов не загружен или требует переиндексации: семантического поиска нет, остальной
    # анализ идёт как обычно. Готовый текст для пользователя (с адресом страницы «Справочники»).
    reference_notice: Optional[str] = None


# Базовый каталог известных идентификаторов: если в правилах указан target_id,
# но его не оказалось в Qdrant — формируем минимальную карточку из id.
# URL-эвристика основана на структуре v8std.ru: стандарты живут в /std/<N>/.
def _fallback_card_for_id(target_id: str) -> Optional[V8StdLookupItem]:
    tid = (target_id or "").strip()
    if not tid:
        return None

    if tid.lower().startswith("std"):
        num = tid[3:].strip()
        return V8StdLookupItem(
            page_id=tid,
            title=f"Стандарт {tid}",
            # https://v8std.ru/std/437/  для std437 — реальная схема URL v8std.ru
            url=f"https://v8std.ru/std/{num}/" if num.isdigit() else f"https://v8std.ru/{tid}/",
            match_reason="rule",
        )

    if ":" in tid:
        # Диагностический код (bslls:*, acc:*, v8cs:*) — оставляем минимальную карточку
        # без URL, т.к. отдельной страницы у диагностик нет (только в составе стандартов).
        return V8StdLookupItem(
            page_id=tid,
            title=f"Диагностика {tid}",
            url="",
            match_reason="rule",
        )
    return None


class V8StdLookup:
    """Доступ к семантическому поиску и правилам v8std."""

    def __init__(
        self,
        indexing_api_url: str,
        http_client: httpx.AsyncClient,
        rules: Optional[RetrievalRules] = None,
        snippet_search_timeout: float = 8.0,
        diagnostic_search_timeout: float = 5.0,
        min_score: Optional[float] = None,
    ):
        self.indexing_api_url = indexing_api_url.rstrip("/")
        self.http_client = http_client
        self.rules = rules
        self.snippet_search_timeout = snippet_search_timeout
        self.diagnostic_search_timeout = diagnostic_search_timeout
        self.min_score = self._resolve_min_score(min_score)

    @staticmethod
    def _resolve_min_score(explicit: Optional[float]) -> float:
        if explicit is not None:
            return explicit
        raw = os.getenv("V8STD_MIN_SCORE")
        if raw:
            try:
                return float(raw)
            except ValueError:
                logger.warning(f"V8STD_MIN_SCORE='{raw}' is not a number, using {DEFAULT_MIN_SCORE}")
        return DEFAULT_MIN_SCORE

    def _semantic_items_from_response(self, data: Dict) -> List[V8StdLookupItem]:
        items: List[V8StdLookupItem] = []
        for r in data.get("results", []):
            try:
                score = float(r.get("score") or 0.0)
            except (TypeError, ValueError):
                continue
            if score < self.min_score:
                continue
            description = r.get("description") or ""
            content_chunk = r.get("content_chunk") or ""
            if len(items) < FULL_SNIPPET_TOP:
                snippet = (content_chunk or description)[:FULL_SNIPPET_LIMIT] or None
            else:
                snippet = (description or content_chunk)[:SHORT_SNIPPET_LIMIT] or None
            items.append(V8StdLookupItem(
                page_id=r.get("page_id") or "", title=r.get("title") or "",
                url=r.get("url") or "", snippet=snippet,
                match_reason=f"semantic:{score:.2f}",
            ))
        return items

    async def explain_snippet(
        self,
        code: str,
        top_k: int = 8,
    ) -> V8StdLookupResult:
        """Возвращает применимые стандарты для фрагмента кода.

        Объединяет два источника:
        - rule-based matches (по нормализованному тексту и регэкспам вызовов)
        - семантический top-K через indexing_api /v8std/search
        """
        if not code or not code.strip():
            return V8StdLookupResult(available=True, items=[], skipped_reason="empty code")

        rule_items = self._collect_rule_matches(code)
        semantic_items: List[V8StdLookupItem] = []
        skipped_reason: Optional[str] = None
        reference_notice: Optional[str] = None

        try:
            response = await self.http_client.post(
                f"{self.indexing_api_url}/v8std/search",
                json={"query": code[:1000], "top_k": top_k},
                timeout=self.snippet_search_timeout,
            )
            raise_for_status(response)
            data = response.json()
            semantic_items = self._semantic_items_from_response(data)
        except IndexUnavailableError as e:
            # Не сбой: справочника нет или он собран другой моделью. Сообщаем это явно, а не прячем в лог
            reference_notice = str(e)
            logger.info("v8std: семантический поиск недоступен: %s", e)
        except httpx.TimeoutException:
            skipped_reason = "indexing_api timeout"
            logger.warning("v8std semantic search timed out")
        except Exception as e:
            skipped_reason = f"indexing_api error: {type(e).__name__}"
            logger.warning(f"v8std semantic search failed: {e}")

        merged = self._merge_items(rule_items, semantic_items, max_items=top_k)
        return V8StdLookupResult(
            available=True,
            items=merged,
            skipped_reason=skipped_reason if not merged and skipped_reason else None,
            reference_notice=reference_notice,
        )

    async def explain_diagnostics(
        self,
        codes: Sequence[str],
    ) -> List[V8StdLookupItem]:
        """Возвращает страницы стандартов для конкретных кодов диагностик линтера."""
        unique = [c for c in {(c or "").strip() for c in codes} if c]
        if not unique:
            return []

        items: List[V8StdLookupItem] = []
        # 1) Сначала локальные правила: они дают каноничный mapping diagnostic → std-id
        if self.rules:
            for code in unique:
                rule_targets = self._rules_for_diagnostic(code)
                for tid in rule_targets:
                    card = _fallback_card_for_id(tid)
                    if card:
                        card.match_reason = f"diagnostic:{code}"
                        items.append(card)

        # 2) Затем — Qdrant /v8std/diagnostics для страниц, где код упомянут в related
        try:
            response = await self.http_client.post(
                f"{self.indexing_api_url}/v8std/diagnostics",
                json={"codes": unique, "limit_per_code": 3},
                timeout=self.diagnostic_search_timeout,
            )
            raise_for_status(response)
            data = response.json()
            for r in data.get("results", []):
                items.append(
                    V8StdLookupItem(
                        page_id=r.get("page_id") or "",
                        title=r.get("title") or "",
                        url=r.get("url") or "",
                        snippet=(r.get("description") or "")[:300] or None,
                        match_reason=f"diagnostic:{r.get('matched_code') or ''}",
                    )
                )
        except IndexUnavailableError as e:
            # тот же справочник, что и в explain_snippet: пользователю текст уже передан оттуда
            logger.info("v8std: поиск по диагностикам недоступен: %s", e)
        except Exception as e:
            logger.warning(f"v8std diagnostics lookup failed: {e}")

        # Дедупликация по page_id (первое вхождение имеет приоритет — это правило)
        seen: set = set()
        result: List[V8StdLookupItem] = []
        for it in items:
            key = it.page_id
            if not key or key in seen:
                continue
            seen.add(key)
            result.append(it)
        return result

    # ---- helpers ----

    def _collect_rule_matches(self, code: str) -> List[V8StdLookupItem]:
        """Локальный матчинг: alias-текст + регэкспы вызовов.

        Возвращает только страницы-стандарты (std*), диагностические коды
        попадают в `diagnostic_links` через explain_diagnostics.
        """
        if not self.rules:
            return []

        items: List[V8StdLookupItem] = []
        rule_matches: List[RuleMatch] = []
        try:
            rule_matches.extend(self.rules.match_text(code))
            rule_matches.extend(self.rules.match_snippet_calls(code))
        except Exception as e:
            logger.warning(f"v8std rules matching failed: {e}")
            return []

        seen_targets: set = set()
        for rm in rule_matches:
            for tid in rm.rule.target_ids:
                if tid in seen_targets:
                    continue
                # Только стандарты (не диагностические коды вида bslls:*)
                if ":" in tid:
                    continue
                seen_targets.add(tid)
                card = _fallback_card_for_id(tid)
                if card:
                    card.match_reason = f"rule:{rm.rule.id}/{rm.alias}"
                    items.append(card)
        return items

    def _rules_for_diagnostic(self, code: str) -> List[str]:
        """Достаёт `target_ids` (только стандарты вида std*) для правила,
        содержащего этот диагностический код. Сами коды диагностик отбрасываются —
        они и так известны (пришли от линтера), задача — связать со стандартами."""
        if not self.rules:
            return []
        targets: List[str] = []
        for rule in self.rules.rules:
            if code in rule.diagnostics:
                for tid in rule.target_ids:
                    # Только страницы-стандарты, не диагностические коды
                    if not tid or ":" in tid:
                        continue
                    if tid not in targets:
                        targets.append(tid)
        return targets

    @staticmethod
    def _merge_items(
        rule_items: List[V8StdLookupItem],
        semantic_items: List[V8StdLookupItem],
        max_items: int,
    ) -> List[V8StdLookupItem]:
        """Объединяет два списка: rule_items первыми, потом semantic_items."""
        seen: set = set()
        result: List[V8StdLookupItem] = []
        for item in [*rule_items, *semantic_items]:
            if not item.page_id or item.page_id in seen:
                continue
            seen.add(item.page_id)
            result.append(item)
            if len(result) >= max_items:
                break
        return result
