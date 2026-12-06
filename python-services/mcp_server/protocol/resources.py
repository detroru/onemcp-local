"""
MCP Resources Protocol

Implements resources/list and resources/read methods
"""

import logging
from typing import Dict, Any, List, Optional
from pydantic import BaseModel, Field

from mcp_server.protocol.skills import SkillsProtocol

logger = logging.getLogger(__name__)


# ============================================================================
# Request/Response Models
# ============================================================================

class Resource(BaseModel):
    """MCP Resource definition"""
    uri: str = Field(..., description="Unique resource URI")
    name: str = Field(..., description="Human-readable resource name")
    description: Optional[str] = Field(None, description="Resource description")
    mimeType: Optional[str] = Field(None, description="MIME type of the resource")


class ResourcesListParams(BaseModel):
    """resources/list request parameters"""
    cursor: Optional[str] = Field(None, description="Pagination cursor")


class ResourcesListResult(BaseModel):
    """resources/list response result"""
    resources: List[Resource] = Field(..., description="Available resources")
    nextCursor: Optional[str] = Field(None, description="Next pagination cursor")


class ResourcesReadParams(BaseModel):
    """resources/read request parameters"""
    uri: str = Field(..., description="Resource URI to read")


class ResourceContent(BaseModel):
    """Resource content item"""
    uri: str = Field(..., description="Resource URI")
    mimeType: Optional[str] = Field(None, description="MIME type")
    text: Optional[str] = Field(None, description="Text content")


class ResourcesReadResult(BaseModel):
    """resources/read response result"""
    contents: List[ResourceContent] = Field(..., description="Resource contents")


# ============================================================================
# Resources Protocol Handler
# ============================================================================

class ResourcesProtocol:
    """
    MCP Resources Protocol Handler

    Handles:
    - resources/list: Discover available resources
    - resources/read: Read a resource by URI
    """

    def __init__(self, mcp_resources, skills_protocol: Optional[SkillsProtocol] = None):
        """
        Initialize Resources Protocol

        Args:
            mcp_resources: MCPResources instance from the existing codebase
            skills_protocol: файлы навыков (skill://); по умолчанию создаётся свой экземпляр
        """
        self.mcp_resources = mcp_resources
        self.skills_protocol = skills_protocol or SkillsProtocol()

    async def handle_resources_list(
        self,
        params: Dict[str, Any],
        team_id: str
    ) -> Dict[str, Any]:
        """
        Handle resources/list request

        Returns list of available resources.

        Args:
            params: List parameters (cursor for pagination)
            team_id: Team ID from authentication

        Returns:
            Resources list result
        """
        logger.info(f"Listing MCP resources for team {team_id}")

        # Static resources (documentation)
        resources = [
            Resource(
                uri="onemcp://platform-docs/8.3.24",
                name="1C Platform Documentation v8.3.24",
                description="Official 1C:Enterprise 8.3.24 platform documentation",
                mimeType="text/markdown"
            ),
            Resource(
                uri="onemcp://platform-docs/8.3.25",
                name="1C Platform Documentation v8.3.25",
                description="Official 1C:Enterprise 8.3.25 platform documentation",
                mimeType="text/markdown"
            ),
            Resource(
                uri="onemcp://bsp-docs/latest",
                name="BSP Documentation",
                description="Library of Standard Subsystems (BSP) documentation",
                mimeType="text/markdown"
            ),
        ]

        # Ресурсов конфигураций команды нет: метаданные конфигурации доступны модели через
        # инструменты (search_metadata, list_objects_by_type, object_structure, ...).
        # Целиком как вложение они не помещаются в контекст (БП — ~15 тыс. объектов).

        result = ResourcesListResult(
            resources=resources,
            nextCursor=None  # No pagination for now
        )

        logger.info(f"Returned {len(resources)} resources")
        return result.model_dump()

    async def handle_resources_read(
        self,
        params: Dict[str, Any],
        team_id: str
    ) -> Dict[str, Any]:
        """
        Handle resources/read request

        Reads a resource by URI.

        Args:
            params: Read parameters (uri)
            team_id: Team ID from authentication

        Returns:
            Resource read result
        """
        try:
            read_params = ResourcesReadParams(**params)
        except Exception as e:
            logger.error(f"Invalid resources/read params: {e}")
            raise ValueError(f"Invalid parameters: {e}")

        uri = read_params.uri
        logger.info(f"Reading resource: {uri}")

        try:
            # Route to appropriate resource handler
            if uri.startswith("onemcp://platform-docs/"):
                content = await self._read_platform_docs(uri)
            elif uri.startswith("onemcp://bsp-docs/"):
                content = await self._read_bsp_docs(uri)
            elif uri.startswith("skill://"):
                # Файлы навыков не входят в resources/list: их перечисляет skills/list
                text, mime_type = self.skills_protocol.read_file(uri)
                content = ResourceContent(uri=uri, mimeType=mime_type, text=text)
            else:
                raise ValueError(f"Unknown resource URI: {uri}")

            return ResourcesReadResult(
                contents=[content]
            ).model_dump()

        except Exception as e:
            logger.exception(f"Error reading resource '{uri}': {e}")
            raise

    # ========================================================================
    # Resource Implementations
    # ========================================================================

    async def _read_platform_docs(self, uri: str) -> ResourceContent:
        """Read platform documentation resource"""
        # Extract version from URI: onemcp://platform-docs/8.3.24
        parts = uri.replace("onemcp://platform-docs/", "").split("/")
        version = parts[0] if parts else None
        topic = "/".join(parts[1:]) if len(parts) > 1 else None

        if not version:
            raise ValueError("Platform version is required")

        # Call existing resources method
        resource = await self.mcp_resources.get_platform_docs(
            version=version,
            topic=topic
        )

        return ResourceContent(
            uri=uri,
            mimeType="text/markdown",
            text=resource.content
        )

    async def _read_bsp_docs(self, uri: str) -> ResourceContent:
        """Read BSP documentation resource"""
        # Extract version and subsystem from URI
        # Formats:
        # - onemcp://bsp-docs/latest
        # - onemcp://bsp-docs/3.1
        # - onemcp://bsp-docs/3.1/РаботаСФайлами
        parts = uri.replace("onemcp://bsp-docs/", "").split("/")

        bsp_version = None
        subsystem = None

        if parts:
            first_part = parts[0]
            # Check if first part is a version number (e.g., "3.1")
            if first_part and first_part != "latest" and "." in first_part:
                bsp_version = first_part
                # If there's a second part, it's the subsystem
                if len(parts) > 1:
                    subsystem = parts[1]
            elif first_part and first_part != "latest":
                # If no dot, assume it's a subsystem name
                subsystem = first_part

        # Call existing resources method
        resource = await self.mcp_resources.get_bsp_docs(
            subsystem=subsystem,
            bsp_version=bsp_version
        )

        return ResourceContent(
            uri=uri,
            mimeType="text/markdown",
            text=resource.content
        )
