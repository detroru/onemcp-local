"""
WORKSPACE_ID — единственная «рабочая область» (PLAN.md, п. 4.1).

Все разработчики работают с общим набором конфигураций, поэтому `team_id` в БД и в Qdrant
не берётся из токена, а равен этой константе. Значение по умолчанию фиксировано и обязано
совпадать у mcp_server и indexing_api; переопределяется переменной WORKSPACE_ID.
"""

import os
import uuid

DEFAULT_WORKSPACE_ID = "00000000-0000-0000-0000-000000000001"

WORKSPACE_ID = os.getenv("WORKSPACE_ID", "").strip() or DEFAULT_WORKSPACE_ID
# team_id в БД — строка-uuid: ошибку в значении лучше увидеть при старте, а не в SQL
uuid.UUID(WORKSPACE_ID)
