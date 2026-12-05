"""
Connector for 1C.ai (Напарник) API.
Implements conversation-based AI code analysis via code.1c.ai service.
Adapted from 1c-checker project.
"""

import json
import logging
from typing import Optional

import httpx

logger = logging.getLogger(__name__)

RETRYABLE_STATUS_CODES = {429, 502, 503}
MAX_RETRIES = 3


class OneCAiError(Exception):
    """Base exception for 1C.ai connector errors."""


class OneCAiAuthError(OneCAiError):
    """Authentication failed (invalid or expired token)."""


class OneCAiConnectionError(OneCAiError):
    """Network or server connectivity issue."""


class OneCAiResponseError(OneCAiError):
    """Unexpected response from 1C.ai API."""


class OneCAiConnector:
    """
    Async connector to code.1c.ai API.
    Uses conversation-based protocol with SSE streaming responses.
    """

    def __init__(
        self,
        token: str,
        base_url: str = "https://code.1c.ai",
        timeout: int = 120,
    ):
        self.base_url = base_url
        self.headers = {
            "Authorization": token,  # Raw token, NOT "Bearer ..."
            "Content-Type": "application/json",
        }
        self.timeout = timeout

    async def analyze_code(self, prompt: str) -> str:
        """
        One-shot analysis: create conversation, send prompt, return full response.

        Args:
            prompt: Full prompt text for AI analysis

        Returns:
            Full response text from the AI

        Raises:
            OneCAiAuthError: If authentication fails (401/403)
            OneCAiConnectionError: If the server is unreachable
            OneCAiResponseError: If the API returns an unexpected response
        """
        async with httpx.AsyncClient(
            timeout=self.timeout, headers=self.headers
        ) as client:
            conv_id = await self._create_conversation(client)
            result = await self._send_message(client, conv_id, prompt)
            await self._close_conversation(client, conv_id)
            return result

    async def _create_conversation(self, client: httpx.AsyncClient) -> str:
        """Create a new conversation and return its UUID."""
        for attempt in range(1, MAX_RETRIES + 1):
            try:
                resp = await client.post(
                    f"{self.base_url}/chat_api/v1/conversations/",
                    json={"skill_name": "custom", "is_chat": True},
                )
            except httpx.RequestError as e:
                if attempt >= MAX_RETRIES:
                    raise OneCAiConnectionError(f"Network error creating conversation: {e}") from e
                logger.warning("1C.ai create_conversation network error, retry %d/%d: %s", attempt, MAX_RETRIES, e)
                continue

            if resp.status_code in (401, 403):
                raise OneCAiAuthError(f"Authentication failed: HTTP {resp.status_code}")

            if resp.status_code in RETRYABLE_STATUS_CODES and attempt < MAX_RETRIES:
                logger.warning(
                    "1C.ai create_conversation HTTP %s, retry %d/%d",
                    resp.status_code, attempt, MAX_RETRIES,
                )
                continue

            if resp.status_code != 200:
                raise OneCAiResponseError(
                    f"Failed to create conversation: HTTP {resp.status_code}"
                )

            conv_id = resp.json()["uuid"]
            logger.info("Created 1C.ai conversation: %s", conv_id)
            return conv_id

        raise OneCAiResponseError("Failed to create conversation after retries")

    async def _send_message(
        self, client: httpx.AsyncClient, conv_id: str, prompt: str
    ) -> str:
        """Send prompt and collect SSE-streamed response."""
        message_body = {
            "role": "user",
            "content": {
                "content": {
                    "instruction": prompt,
                }
            },
            "parent_uuid": None,
        }

        url = f"{self.base_url}/chat_api/v1/conversations/{conv_id}/messages"

        for attempt in range(1, MAX_RETRIES + 1):
            full_text = ""
            try:
                async with client.stream("POST", url, json=message_body) as response:
                    if response.status_code in RETRYABLE_STATUS_CODES and attempt < MAX_RETRIES:
                        await response.aread()
                        logger.warning(
                            "1C.ai send_message HTTP %s, retry %d/%d",
                            response.status_code, attempt, MAX_RETRIES,
                        )
                        continue

                    if response.status_code in (401, 403):
                        raise OneCAiAuthError(f"Authentication failed: HTTP {response.status_code}")

                    if response.status_code != 200:
                        await response.aread()
                        raise OneCAiResponseError(
                            f"Message failed: HTTP {response.status_code}"
                        )

                    async for line in response.aiter_lines():
                        if not line.startswith("data: "):
                            continue
                        try:
                            data = json.loads(line[6:])

                            # Extract incremental deltas
                            if (
                                data.get("content_delta")
                                and "content" in data["content_delta"]
                            ):
                                full_text += data["content_delta"]["content"]

                            # Or use final assembled object if more complete
                            elif data.get("content") and "content" in data["content"]:
                                final = data["content"]["content"]
                                if isinstance(final, str) and len(final) > len(full_text):
                                    full_text = final

                        except json.JSONDecodeError as e:
                            logger.debug("SSE JSON parse error (line skipped): %s", e)
                        except Exception as e:
                            logger.debug("SSE parsing skip: %s", e)

                break  # Success — exit retry loop

            except (OneCAiAuthError, OneCAiResponseError):
                raise
            except httpx.RequestError as e:
                if attempt >= MAX_RETRIES:
                    raise OneCAiConnectionError(f"Network error sending message: {e}") from e
                logger.warning("1C.ai send_message network error, retry %d/%d: %s", attempt, MAX_RETRIES, e)

        logger.info("1C.ai response received: %d chars", len(full_text))
        return full_text.strip()

    async def _close_conversation(self, client: httpx.AsyncClient, conv_id: str) -> None:
        """Clean up conversation on 1C.ai side (best-effort)."""
        try:
            await client.delete(
                f"{self.base_url}/chat_api/v1/conversations/{conv_id}/"
            )
            logger.debug("Closed 1C.ai conversation: %s", conv_id)
        except Exception as e:
            logger.debug("Failed to close 1C.ai conversation %s: %s", conv_id, e)
