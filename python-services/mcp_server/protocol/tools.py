"""
MCP Tools Protocol

Implements tools/list and tools/call methods
"""

import json
import logging
from functools import lru_cache
from typing import Dict, Any, List, Optional
from pydantic import BaseModel, Field

from mcp_server.tools import IndexUnavailableError

logger = logging.getLogger(__name__)

# Constants
MAX_CONTENT_LENGTH = 500  # Maximum content length before truncation


# ============================================================================
# Request/Response Models
# ============================================================================

class ToolInputSchema(BaseModel):
    """JSON Schema for tool input parameters"""
    type: str = "object"
    properties: Dict[str, Any] = Field(default_factory=dict)
    required: Optional[List[str]] = Field(default_factory=list)
    additionalProperties: bool = False


class Tool(BaseModel):
    """MCP Tool definition"""
    name: str = Field(..., description="Unique tool identifier")
    description: str = Field(..., description="Tool description")
    inputSchema: ToolInputSchema = Field(..., description="JSON Schema for input")


class ToolsListParams(BaseModel):
    """tools/list request parameters"""
    cursor: Optional[str] = Field(None, description="Pagination cursor")


class ToolsListResult(BaseModel):
    """tools/list response result"""
    tools: List[Tool] = Field(..., description="Available tools")
    nextCursor: Optional[str] = Field(None, description="Next pagination cursor")


class ToolCallParams(BaseModel):
    """tools/call request parameters"""
    name: str = Field(..., description="Tool name to call")
    arguments: Dict[str, Any] = Field(default_factory=dict, description="Tool arguments")


class ToolContent(BaseModel):
    """Tool result content item"""
    type: str = Field(..., description="Content type (text, image, resource)")
    text: Optional[str] = Field(None, description="Text content")
    uri: Optional[str] = Field(None, description="Resource URI")
    mimeType: Optional[str] = Field(None, description="MIME type")


class ToolCallResult(BaseModel):
    """tools/call response result"""
    content: List[ToolContent] = Field(..., description="Result content")
    isError: bool = Field(False, description="Whether this is an error result")


# ============================================================================
# Tool Catalog and Argument Validation
# ============================================================================

@lru_cache(maxsize=1)
def _build_tools() -> tuple:
    """Immutable catalog of MCP tool definitions.

    Cached: the definitions are static, so the Tool models are built once
    per process and reused by tools/list and by the required-argument
    validator, keeping the advertised and the enforced contract identical.
    """
    return (
        Tool(
            name="search_metadata",
            description=(
                "Semantic search across 1C configuration metadata objects. "
                "Find catalogs, documents, registers, and other objects by natural language query."
            ),
            inputSchema=ToolInputSchema(
                type="object",
                properties={
                    "query": {
                        "type": "string",
                        "description": "Search query in natural language"
                    },
                    "config_name": {
                        "type": "string",
                        "description": "Optional: Filter by specific configuration name"
                    },
                    "top_k": {
                        "type": "integer",
                        "description": "Number of results to return (1-50)",
                        "minimum": 1,
                        "maximum": 50,
                        "default": 5
                    },
                    "filters": {
                        "type": "object",
                        "description": "Optional: Additional filters (object_type, subsystem)",
                        "properties": {
                            "object_type": {
                                "type": "string",
                                "description": "Filter by metadata object type"
                            },
                            "subsystem": {
                                "type": "string",
                                "description": "Filter by subsystem"
                            }
                        }
                    }
                },
                required=["query"],
                additionalProperties=False
            )
        ),
        Tool(
            name="list_configurations",
            description=(
                "Get list of all 1C configurations available for the team. "
                "Returns configuration names, versions, and metadata."
            ),
            inputSchema=ToolInputSchema(
                type="object",
                properties={},
                required=[],
                additionalProperties=False
            )
        ),
        Tool(
            name="get_dependencies",
            description=(
                "Get dependency graph for a metadata object. "
                "Shows incoming dependencies (what uses this object) and "
                "outgoing dependencies (what this object uses)."
            ),
            inputSchema=ToolInputSchema(
                type="object",
                properties={
                    "config_name": {
                        "type": "string",
                        "description": "Configuration name"
                    },
                    "object_full_name": {
                        "type": "string",
                        "description": "Full object name (e.g., 'Справочник.Номенклатура')"
                    },
                    "direction": {
                        "type": "string",
                        "description": "Dependency direction: incoming, outgoing, or both",
                        "enum": ["incoming", "outgoing", "both"],
                        "default": "both"
                    }
                },
                required=["config_name", "object_full_name"],
                additionalProperties=False
            )
        ),

        # ================================================================
        # NEW DETAILED METADATA TOOLS
        # ================================================================

        # Structure Tools
        Tool(
            name="list_attributes",
            description="Get list of attributes (реквизиты) for a metadata object",
            inputSchema=ToolInputSchema(
                type="object",
                properties={
                    "config_name": {"type": "string", "description": "Configuration name"},
                    "object_full_name": {"type": "string", "description": "Full object name (e.g., 'Справочник.Номенклатура')"}
                },
                required=["config_name", "object_full_name"]
            )
        ),
        Tool(
            name="list_tabular_sections",
            description="Get list of tabular sections (табличные части) for a metadata object",
            inputSchema=ToolInputSchema(
                type="object",
                properties={
                    "config_name": {"type": "string"},
                    "object_full_name": {"type": "string"}
                },
                required=["config_name", "object_full_name"]
            )
        ),
        Tool(
            name="object_structure",
            description="Get complete structure of a metadata object (attributes, tabular sections, forms, commands)",
            inputSchema=ToolInputSchema(
                type="object",
                properties={
                    "config_name": {"type": "string"},
                    "object_full_name": {"type": "string"}
                },
                required=["config_name", "object_full_name"]
            )
        ),

        # Type Tools
        Tool(
            name="get_attribute_type",
            description="Get type information for an attribute",
            inputSchema=ToolInputSchema(
                type="object",
                properties={
                    "config_name": {"type": "string"},
                    "object_full_name": {"type": "string"},
                    "attribute_name": {"type": "string", "description": "Attribute name"}
                },
                required=["config_name", "object_full_name", "attribute_name"]
            )
        ),
        Tool(
            name="find_attributes_by_type",
            description="Find all attributes with specified type (e.g., 'СправочникСсылка.Контрагенты')",
            inputSchema=ToolInputSchema(
                type="object",
                properties={
                    "config_name": {"type": "string"},
                    "type_pattern": {"type": "string", "description": "Type pattern to search"}
                },
                required=["config_name", "type_pattern"]
            )
        ),

        # Usage and Dependencies
        Tool(
            name="find_objects_using_object",
            description="Find all objects that use the specified object (in attribute types, resources, dimensions)",
            inputSchema=ToolInputSchema(
                type="object",
                properties={
                    "config_name": {"type": "string"},
                    "object_full_name": {"type": "string"}
                },
                required=["config_name", "object_full_name"]
            )
        ),

        # Forms and UI
        Tool(
            name="list_forms",
            description="Get list of forms for a metadata object",
            inputSchema=ToolInputSchema(
                type="object",
                properties={
                    "config_name": {"type": "string"},
                    "object_full_name": {"type": "string"}
                },
                required=["config_name", "object_full_name"]
            )
        ),

        # Commands
        Tool(
            name="list_commands",
            description="Get list of commands for a metadata object",
            inputSchema=ToolInputSchema(
                type="object",
                properties={
                    "config_name": {"type": "string"},
                    "object_full_name": {"type": "string"}
                },
                required=["config_name", "object_full_name"]
            )
        ),

        # Search Tools
        Tool(
            name="find_by_guid",
            description="Find metadata object or entity by GUID (UUID)",
            inputSchema=ToolInputSchema(
                type="object",
                properties={
                    "config_name": {"type": "string"},
                    "guid": {"type": "string", "description": "GUID to search"}
                },
                required=["config_name", "guid"]
            )
        ),
        Tool(
            name="list_objects_by_type",
            description="Get all objects of specific type (Справочник, Документ, РегистрСведений, etc.)",
            inputSchema=ToolInputSchema(
                type="object",
                properties={
                    "config_name": {"type": "string"},
                    "object_type": {"type": "string", "description": "Object type (Справочник, Документ, etc.)"}
                },
                required=["config_name", "object_type"]
            )
        ),

        # ================================================================
        # BSP DOCUMENTATION TOOLS
        # ================================================================

        Tool(
            name="search_bsp_methods",
            description=(
                "Search methods in BSP (Библиотека Стандартных Подсистем / Standard Subsystems Library). "
                "Find common methods, functions, and procedures used in 1C:Enterprise development. "
                "Supports filtering by version, module type, subsystem, and excluding deprecated methods. "
                "The reference is built from your own configuration export with the collect_bsp_and_patterns tool."
            ),
            inputSchema=ToolInputSchema(
                type="object",
                properties={
                    "query": {
                        "type": "string",
                        "description": (
                            "Search query: an exact method name ('СообщитьПользователю'), the name as words "
                            "('сообщить пользователю'), 'Module.Method' ('ОбщегоНазначения.СообщитьПользователю'), "
                            "or a description in natural language ('работа с файлами'). "
                            "Methods with the exact name come first."
                        )
                    },
                    "bsp_version": {
                        "type": "string",
                        "description": "Optional: Filter by BSP version (e.g., '3.1')"
                    },
                    "module_type": {
                        "type": "string",
                        "description": "Optional: Filter by module type (Клиент, Сервер, Общий, КлиентСервер, etc.)"
                    },
                    "subsystem": {
                        "type": "string",
                        "description": "Optional: Filter by BSP subsystem (РаботаСФайлами, Пользователи, Печать, etc.)"
                    },
                    "exclude_deprecated": {
                        "type": "boolean",
                        "description": "Exclude deprecated methods (default: true)",
                        "default": True
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Number of results to return (1-20)",
                        "minimum": 1,
                        "maximum": 20,
                        "default": 5
                    }
                },
                required=["query"],
                additionalProperties=False
            )
        ),

        # ================================================================
        # PLATFORM DOCUMENTATION TOOLS
        # ================================================================

        Tool(
            name="search_platform_docs",
            description=(
                "Semantic search across 1C:Enterprise platform documentation. "
                "Find information about platform objects, methods, properties, syntax, and features. "
                "Covers global context methods, system objects, data types, and platform API. "
                "Use this to search for platform-level functionality (not configuration metadata)."
            ),
            inputSchema=ToolInputSchema(
                type="object",
                properties={
                    "query": {
                        "type": "string",
                        "description": "Search query in natural language (e.g., 'работа со строками', 'HTTPСоединение методы', 'форматирование дат')"
                    },
                    "platform_version": {
                        "type": "string",
                        "description": "Optional: Filter by platform version (e.g., '8.3.24', '8.3.25')"
                    },
                    "category": {
                        "type": "string",
                        "description": "Optional: Filter by documentation category. Valid values depend on indexed documentation structure. Common categories: method, property, object, type, global_context_method"
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Number of results to return (1-50)",
                        "minimum": 1,
                        "maximum": 50,
                        "default": 10
                    }
                },
                required=["query"],
                additionalProperties=False
            )
        ),

        Tool(
            name="get_platform_method",
            description=(
                "Check if a specific platform method exists and get its detailed information. "
                "Returns method signature, parameters (name, type, description), return type, and usage examples. "
                "Use this to verify method existence and understand how to call it correctly."
            ),
            inputSchema=ToolInputSchema(
                type="object",
                properties={
                    "method_name": {
                        "type": "string",
                        "description": "Method name to check (e.g., 'Записать', 'ПолучитьДанные', 'HTTPGet', 'Формат')"
                    },
                    "object_name": {
                        "type": "string",
                        "description": "Optional: Object name if method belongs to a specific object (e.g., 'ДокументОбъект', 'HTTPСоединение')"
                    },
                    "platform_version": {
                        "type": "string",
                        "description": "Optional: Filter by platform version (e.g., '8.3.24')"
                    }
                },
                required=["method_name"],
                additionalProperties=False
            )
        ),

        # NEW: Type Methods Tool
        Tool(
            name="get_type_methods",
            description=(
                "Get all methods available for a specific data type in 1C:Enterprise platform. "
                "Returns list of methods that can be called on values of this type. "
                "Use for types like ТаблицаЗначений (ValueTable), Строка (String), Массив (Array), Дата (Date), etc."
            ),
            inputSchema=ToolInputSchema(
                type="object",
                properties={
                    "type_name": {
                        "type": "string",
                        "description": "Data type name (e.g., 'ТаблицаЗначений', 'Строка', 'Массив', 'Дата', 'Структура')"
                    },
                    "platform_version": {
                        "type": "string",
                        "description": "Optional: Filter by platform version (e.g., '8.3.24')"
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Optional: Maximum number of methods to return (1-500, default 50)",
                        "minimum": 1,
                        "maximum": 500,
                        "default": 50
                    }
                },
                required=["type_name"],
                additionalProperties=False
            )
        ),

        # NEW: Platform Enumeration Tool
        Tool(
            name="get_platform_enumeration",
            description=(
                "Get all possible values of a platform enumeration in 1C:Enterprise. "
                "Returns list of enumeration values with their descriptions. "
                "Use for enumerations like РежимЗаписиДокумента (DocumentWriteMode), ВидСравнения (ComparisonType), etc."
            ),
            inputSchema=ToolInputSchema(
                type="object",
                properties={
                    "enum_name": {
                        "type": "string",
                        "description": "Enumeration name (e.g., 'РежимЗаписиДокумента', 'ВидСравнения', 'ТипДанныхXML', 'СтатусСообщения')"
                    },
                    "platform_version": {
                        "type": "string",
                        "description": "Optional: Filter by platform version (e.g., '8.3.24')"
                    }
                },
                required=["enum_name"],
                additionalProperties=False
            )
        ),

        # NEW: Platform Constant Tool
        Tool(
            name="get_platform_constant",
            description=(
                "Get information about a platform constant from global context in 1C:Enterprise. "
                "Returns constant type, description, and usage examples. "
                "Use for constants like Символы.ПС (Chars.LF), КодВозвратаДиалога.Да (DialogReturnCode.Yes), Неопределено (Undefined)."
            ),
            inputSchema=ToolInputSchema(
                type="object",
                properties={
                    "constant_name": {
                        "type": "string",
                        "description": "Constant name (e.g., 'Символы.ПС', 'КодВозвратаДиалога.Да', 'Неопределено', 'Истина')"
                    },
                    "platform_version": {
                        "type": "string",
                        "description": "Optional: Filter by platform version (e.g., '8.3.24')"
                    }
                },
                required=["constant_name"],
                additionalProperties=False
            )
        ),

        # ================================================================
        # CODE PATTERNS TOOLS
        # ================================================================

        Tool(
            name="get_1c_code_pattern",
            description=(
                "Get 1C code pattern by task type, or get catalog of all available patterns. "
                "Patterns contain skeleton code, complete examples, key points, common mistakes, and related patterns. "
                "Use WITHOUT task_type parameter to see catalog of all available patterns. "
                "Use WITH task_type parameter to get full pattern with code examples. "
                "Examples of task types: document_posting, form_validation, query_builder, report_generation, etc. "
                "Patterns are built from your own configuration export with the collect_bsp_and_patterns tool."
            ),
            inputSchema=ToolInputSchema(
                type="object",
                properties={
                    "task_type": {
                        "type": "string",
                        "description": "Optional: Task type identifier (e.g., 'document_posting', 'form_validation'). Omit to get catalog of all patterns."
                    }
                },
                required=[],
                additionalProperties=False
            )
        ),

        Tool(
            name="search_1c_code_patterns",
            description=(
                "Semantic search for 1C code patterns by natural language description. "
                "Use this when you don't know exact task_type or want to find patterns by describing the task. "
                "Returns relevant patterns with code examples based on your query. "
                "Example queries: 'как проверить заполнение документа', 'создание записи регистра сведений', 'обработка события формы'. "
                "Patterns are built from your own configuration export with the collect_bsp_and_patterns tool."
            ),
            inputSchema=ToolInputSchema(
                type="object",
                properties={
                    "query": {
                        "type": "string",
                        "description": "Natural language description of the task (in Russian)"
                    },
                    "module_type": {
                        "type": "string",
                        "description": "Optional: Filter by module type (ObjectModule, FormModule, ManagerModule, CommonModule, CommandModule)"
                    },
                    "top_k": {
                        "type": "integer",
                        "description": "Number of patterns to return (1-10, default: 3)",
                        "minimum": 1,
                        "maximum": 10,
                        "default": 3
                    }
                },
                required=["query"],
                additionalProperties=False
            )
        ),

        Tool(
            name="collect_bsp_and_patterns",
            description=(
                "Instructions for building the BSP methods reference and the code patterns reference from the "
                "user's own 1C XML configuration export. The server cannot see the user's sources, so this tool "
                "returns a step-by-step instruction for you (the agent): download the collector script, run it on "
                "the user's machine, write generalized patterns from the extracted code samples, validate and upload. "
                "Use when the user asks to collect BSP methods and code patterns from their configuration, or when "
                "search_bsp_methods / get_1c_code_pattern report that the reference is not loaded. "
                "Uploading replaces the current reference entirely."
            ),
            inputSchema=ToolInputSchema(
                type="object",
                properties={},
                required=[],
                additionalProperties=False
            )
        ),

        # Code Quality Check Tool
        Tool(
            name="check_1c_code",
            description=(
                "Check 1C:Enterprise (BSL) code quality. Always runs BSL Language Server "
                "static analysis and v8std.ru standards lookup, plus AI analysis "
                "(via code.1c.ai Напарник) when a personal 1C.ai token is configured in the "
                "user profile at /dashboard/profile. If no token is set, AI analysis is skipped "
                "but static analysis still runs. "
                "Returns found issues, recommendations, and severity assessment."
            ),
            inputSchema=ToolInputSchema(
                type="object",
                properties={
                    "code": {
                        "type": "string",
                        "description": "1C (BSL) code to check"
                    },
                    "check_type": {
                        "type": "string",
                        "description": "Type of check: syntax, logic, performance, or all (default: all)",
                        "enum": ["syntax", "logic", "performance", "all"],
                        "default": "all"
                    }
                },
                required=["code"],
                additionalProperties=False
            )
        )
    )


@lru_cache(maxsize=1)
def _required_args_map() -> Dict[str, tuple]:
    """Map tool name -> tuple of required argument names.

    Derived from the same schemas returned by tools/list, so the contract
    advertised to clients and the one enforced at call time cannot drift.
    """
    return {
        tool.name: tuple(tool.inputSchema.required or ())
        for tool in _build_tools()
    }


def _find_missing_arguments(tool_name: str, arguments: Dict[str, Any]) -> List[str]:
    """Return required argument names that are absent or blank.

    An argument counts as missing when it is not present, is null, or is a
    string that is empty or whitespace-only -- production 1C clients send
    all three forms. Other falsy values (0, False, empty list) are NOT
    treated as missing: they are legitimate values for numeric and boolean
    parameters.
    """
    missing: List[str] = []
    for arg_name in _required_args_map().get(tool_name, ()):
        if arg_name not in arguments:
            missing.append(arg_name)
            continue
        value = arguments[arg_name]
        if value is None:
            missing.append(arg_name)
        elif isinstance(value, str) and not value.strip():
            missing.append(arg_name)
    return missing


# ============================================================================
# Tools Protocol Handler
# ============================================================================

class ToolsProtocol:
    """
    MCP Tools Protocol Handler

    Handles:
    - tools/list: Discover available tools
    - tools/call: Invoke a tool with parameters
    """

    def __init__(self, mcp_tools):
        """
        Initialize Tools Protocol

        Args:
            mcp_tools: MCPTools instance from the existing codebase
        """
        self.mcp_tools = mcp_tools

    async def handle_tools_list(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """
        Handle tools/list request

        Returns list of available tools with their schemas.

        Args:
            params: List parameters (cursor for pagination)

        Returns:
            Tools list result
        """
        logger.info("Listing MCP tools")

        tools = _build_tools()

        result = ToolsListResult(
            tools=list(tools),
            nextCursor=None  # No pagination for now
        )

        logger.info(f"Returned {len(tools)} tools")
        return result.model_dump()

    async def handle_tools_call(
        self,
        params: Dict[str, Any],
        team_id: str,
    ) -> Dict[str, Any]:
        """
        Handle tools/call request

        Invokes a tool with the given arguments.

        Args:
            params: Call parameters (name, arguments)
            team_id: ID рабочей области (WORKSPACE_ID)

        Returns:
            Tool call result
        """
        try:
            call_params = ToolCallParams(**params)
        except Exception as e:
            logger.error(f"Invalid tools/call params: {e}")
            return self._create_error_result(f"Invalid parameters: {e}")

        tool_name = call_params.name
        arguments = call_params.arguments

        logger.info(f"Calling tool '{tool_name}' with args: {arguments}")

        try:
            # Validate required arguments declared in the tool's inputSchema
            # before dispatching, so a missing parameter yields an actionable
            # message instead of an opaque TypeError from deep in the stack.
            missing = _find_missing_arguments(tool_name, arguments)
            if missing:
                logger.warning(
                    f"Tool '{tool_name}' called without required argument(s): "
                    f"{', '.join(missing)}"
                )
                return self._create_error_result(
                    f"Tool '{tool_name}' requires parameter(s): "
                    f"{', '.join(missing)}. "
                    f"Received: {', '.join(sorted(arguments.keys())) or '(none)'}."
                )

            # Route to appropriate tool handler
            if tool_name == "search_metadata":
                result = await self._call_search_metadata(team_id, arguments)
            elif tool_name == "list_configurations":
                result = await self._call_list_configurations(team_id)
            elif tool_name == "get_dependencies":
                result = await self._call_get_dependencies(team_id, arguments)

            # NEW DETAILED METADATA TOOLS
            elif tool_name == "list_attributes":
                result = await self._call_list_attributes(team_id, arguments)
            elif tool_name == "list_tabular_sections":
                result = await self._call_list_tabular_sections(team_id, arguments)
            elif tool_name == "object_structure":
                result = await self._call_object_structure(team_id, arguments)
            elif tool_name == "get_attribute_type":
                result = await self._call_get_attribute_type(team_id, arguments)
            elif tool_name == "find_attributes_by_type":
                result = await self._call_find_attributes_by_type(team_id, arguments)
            elif tool_name == "find_objects_using_object":
                result = await self._call_find_objects_using_object(team_id, arguments)
            elif tool_name == "list_forms":
                result = await self._call_list_forms(team_id, arguments)
            elif tool_name == "list_commands":
                result = await self._call_list_commands(team_id, arguments)
            elif tool_name == "find_by_guid":
                result = await self._call_find_by_guid(team_id, arguments)
            elif tool_name == "list_objects_by_type":
                result = await self._call_list_objects_by_type(team_id, arguments)

            # BSP TOOLS
            elif tool_name == "search_bsp_methods":
                result = await self._call_search_bsp_methods(arguments)

            # PLATFORM DOCS TOOLS
            elif tool_name == "search_platform_docs":
                result = await self._call_search_platform_docs(arguments)
            elif tool_name == "get_platform_method":
                result = await self._call_get_platform_method(arguments)

            # NEW: Platform Type, Enumeration, Constant Tools
            elif tool_name == "get_type_methods":
                result = await self._call_get_type_methods(arguments)
            elif tool_name == "get_platform_enumeration":
                result = await self._call_get_platform_enumeration(arguments)
            elif tool_name == "get_platform_constant":
                result = await self._call_get_platform_constant(arguments)

            # Code Patterns Tools
            elif tool_name == "get_1c_code_pattern":
                result = await self._call_get_1c_code_pattern(arguments)
            elif tool_name == "search_1c_code_patterns":
                result = await self._call_search_1c_code_patterns(arguments)

            elif tool_name == "collect_bsp_and_patterns":
                result = await self._call_collect_bsp_and_patterns()

            # Code Quality Check Tool
            elif tool_name == "check_1c_code":
                result = await self._call_check_1c_code(team_id, arguments)

            else:
                return self._create_error_result(f"Unknown tool: {tool_name}")

            return result

        except Exception as e:
            logger.exception(f"Error calling tool '{tool_name}': {e}")
            return self._create_error_result(str(e))

    # ========================================================================
    # Tool Implementations
    # ========================================================================

    async def _call_search_metadata(
        self,
        team_id: str,
        arguments: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Call search_metadata tool"""
        query = arguments.get("query")
        config_name = arguments.get("config_name")
        top_k = arguments.get("top_k", 5)
        filters = arguments.get("filters")

        # Call existing MCP tools method
        results = await self.mcp_tools.search_configuration_metadata(
            team_id=team_id,
            query=query,
            config_name=config_name,
            top_k=top_k,
            filters=filters
        )

        # Format results as MCP tool content
        results_text = json.dumps([r.model_dump() for r in results], indent=2, ensure_ascii=False)

        return ToolCallResult(
            content=[
                ToolContent(
                    type="text",
                    text=f"Found {len(results)} metadata objects:\n\n{results_text}"
                )
            ],
            isError=False
        ).model_dump()

    async def _call_list_configurations(
        self,
        team_id: str
    ) -> Dict[str, Any]:
        """Call list_configurations tool"""
        configs = await self.mcp_tools.list_team_configurations(team_id)

        # Format results
        configs_text = json.dumps([c.model_dump() for c in configs], indent=2, ensure_ascii=False)

        return ToolCallResult(
            content=[
                ToolContent(
                    type="text",
                    text=f"Found {len(configs)} configurations:\n\n{configs_text}"
                )
            ],
            isError=False
        ).model_dump()

    async def _call_get_dependencies(
        self,
        team_id: str,
        arguments: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Call get_dependencies tool"""
        config_name = arguments.get("config_name")
        object_full_name = arguments.get("object_full_name")
        direction = arguments.get("direction", "both")

        dependencies = await self.mcp_tools.get_object_dependencies(
            team_id=team_id,
            config_name=config_name,
            object_full_name=object_full_name,
            direction=direction
        )

        # Format results
        deps_text = json.dumps(dependencies.model_dump(), indent=2, ensure_ascii=False)

        return ToolCallResult(
            content=[
                ToolContent(
                    type="text",
                    text=f"Dependencies for {object_full_name}:\n\n{deps_text}"
                )
            ],
            isError=False
        ).model_dump()

    # ========================================================================
    # NEW DETAILED METADATA TOOL IMPLEMENTATIONS
    # ========================================================================

    async def _call_list_attributes(self, team_id: str, arguments: Dict[str, Any]):
        """List attributes for an object"""
        config_name = arguments.get("config_name")
        object_full_name = arguments.get("object_full_name")

        attributes = await self.mcp_tools.list_object_attributes(
            team_id=team_id,
            config_name=config_name,
            object_full_name=object_full_name
        )

        if not attributes:
            text = f"No attributes found for {object_full_name}"
        else:
            text = f"Attributes of {object_full_name}:\n\n"
            for attr in attributes:
                text += f"• **{attr['name']}**"
                if attr.get('synonym'):
                    text += f" ({attr['synonym']})"
                text += f"\n  Type: {attr.get('type', 'Unknown')}\n"
                if attr.get('comment'):
                    text += f"  Comment: {attr['comment']}\n"
                if attr.get('usage'):
                    text += f"  Usage: {attr['usage']}\n"
                if attr.get('indexing'):
                    text += f"  Indexing: {attr['indexing']}\n"
                if attr.get('full_text_search'):
                    text += f"  Full Text Search: {attr['full_text_search']}\n"
                if attr.get('check_filling'):
                    text += f"  Check Filling: {attr['check_filling']}\n"
                if attr.get('guid'):
                    text += f"  GUID: {attr['guid']}\n"
                text += "\n"

        return ToolCallResult(
            content=[ToolContent(type="text", text=text)],
            isError=False
        ).model_dump()

    async def _call_list_tabular_sections(self, team_id: str, arguments: Dict[str, Any]):
        """List tabular sections for an object"""
        config_name = arguments.get("config_name")
        object_full_name = arguments.get("object_full_name")

        tabular_sections = await self.mcp_tools.list_tabular_sections(
            team_id=team_id,
            config_name=config_name,
            object_full_name=object_full_name
        )

        if not tabular_sections:
            text = f"No tabular sections found for {object_full_name}"
        else:
            text = f"Tabular sections of {object_full_name}:\n\n"
            for ts in tabular_sections:
                text += f"### {ts['name']}"
                if ts.get('synonym'):
                    text += f" ({ts['synonym']})"
                text += "\n"
                if ts.get('comment'):
                    text += f"Comment: {ts['comment']}\n"
                if ts.get('usage'):
                    text += f"Usage: {ts['usage']}\n"

                if ts.get('attributes'):
                    text += "Attributes:\n"
                    for attr in ts['attributes']:
                        text += f"  • {attr['name']}"
                        if attr.get('synonym'):
                            text += f" ({attr['synonym']})"
                        text += f": {attr.get('type', 'Unknown')}\n"
                text += "\n"

        return ToolCallResult(
            content=[ToolContent(type="text", text=text)],
            isError=False
        ).model_dump()

    async def _call_object_structure(self, team_id: str, arguments: Dict[str, Any]):
        """Get complete structure of an object"""
        config_name = arguments.get("config_name")
        object_full_name = arguments.get("object_full_name")

        structure = await self.mcp_tools.get_object_structure(
            team_id=team_id,
            config_name=config_name,
            object_full_name=object_full_name
        )

        text = f"# Structure of {object_full_name}\n\n"

        if structure.get('attributes'):
            text += f"## Attributes ({len(structure['attributes'])})\n"
            for attr in structure['attributes']:
                text += f"• {attr['name']}"
                if attr.get('synonym'):
                    text += f" ({attr['synonym']})"
                text += f": {attr.get('type', 'Unknown')}\n"
                if attr.get('comment'):
                    text += f"  Comment: {attr['comment']}\n"
                if attr.get('usage'):
                    text += f"  Usage: {attr['usage']}\n"
            text += "\n"

        if structure.get('tabular_sections'):
            text += f"## Tabular Sections ({len(structure['tabular_sections'])})\n"
            for ts in structure['tabular_sections']:
                text += f"• {ts['name']} ({len(ts.get('attributes', []))} attributes)\n"
            text += "\n"

        if structure.get('forms'):
            text += f"## Forms ({len(structure['forms'])})\n"
            for form in structure['forms']:
                text += f"• {form['name']}\n"
            text += "\n"

        if structure.get('resources'):
            text += f"## Resources ({len(structure['resources'])})\n"
            for res in structure['resources']:
                text += f"• {res['name']}"
                if res.get('synonym'):
                    text += f" ({res['synonym']})"
                if res.get('type_description'):
                    text += f": {res['type_description']}"
                text += "\n"
            text += "\n"

        if structure.get('dimensions'):
            text += f"## Dimensions ({len(structure['dimensions'])})\n"
            for dim in structure['dimensions']:
                text += f"• {dim['name']}"
                if dim.get('synonym'):
                    text += f" ({dim['synonym']})"
                if dim.get('type_description'):
                    text += f": {dim['type_description']}"
                text += "\n"
            text += "\n"

        if structure.get('commands'):
            text += f"## Commands ({len(structure['commands'])})\n"
            for cmd in structure['commands']:
                text += f"• {cmd['name']}\n"

        return ToolCallResult(
            content=[ToolContent(type="text", text=text)],
            isError=False
        ).model_dump()

    async def _call_get_attribute_type(self, team_id: str, arguments: Dict[str, Any]):
        """Get attribute type information"""
        config_name = arguments.get("config_name")
        object_full_name = arguments.get("object_full_name")
        attribute_name = arguments.get("attribute_name")

        attr_info = await self.mcp_tools.get_attribute_type(
            team_id=team_id,
            config_name=config_name,
            object_full_name=object_full_name,
            attribute_name=attribute_name
        )

        text = f"Attribute: {object_full_name}.{attribute_name}\n\n"
        if attr_info.get('synonym'):
            text += f"Synonym: {attr_info['synonym']}\n"
        text += f"Type: {attr_info.get('type_description', 'Unknown')}\n"
        if attr_info.get('usage'):
            text += f"Usage: {attr_info['usage']}\n"
        if attr_info.get('indexing'):
            text += f"Indexing: {attr_info['indexing']}\n"
        if attr_info.get('full_text_search'):
            text += f"Full Text Search: {attr_info['full_text_search']}\n"
        if attr_info.get('check_filling'):
            text += f"Check Filling: {attr_info['check_filling']}\n"
        if attr_info.get('comment'):
            text += f"Comment: {attr_info['comment']}\n"
        if attr_info.get('guid'):
            text += f"GUID: {attr_info['guid']}\n"

        return ToolCallResult(
            content=[ToolContent(type="text", text=text)],
            isError=False
        ).model_dump()

    async def _call_find_attributes_by_type(self, team_id: str, arguments: Dict[str, Any]):
        """Find attributes by type"""
        config_name = arguments.get("config_name")
        type_pattern = arguments.get("type_pattern")

        results = await self.mcp_tools.find_attributes_by_type(
            team_id=team_id,
            config_name=config_name,
            type_pattern=type_pattern
        )

        if not results:
            text = f"No attributes found with type matching '{type_pattern}'"
        else:
            text = f"Attributes with type '{type_pattern}' ({len(results)} found):\n\n"
            for result in results[:20]:  # Limit to first 20
                text += f"• {result['object_full_name']}.{result['attribute_name']}\n"
            if len(results) > 20:
                text += f"\n... and {len(results) - 20} more"

        return ToolCallResult(
            content=[ToolContent(type="text", text=text)],
            isError=False
        ).model_dump()

    async def _call_find_objects_using_object(self, team_id: str, arguments: Dict[str, Any]):
        """Find objects that use the specified object"""
        config_name = arguments.get("config_name")
        object_full_name = arguments.get("object_full_name")

        results = await self.mcp_tools.find_objects_using_object(
            team_id=team_id,
            config_name=config_name,
            target_object=object_full_name
        )

        if not results:
            text = f"No objects found using '{object_full_name}'"
        else:
            text = f"Objects using '{object_full_name}' ({len(results)} found):\n\n"
            for result in results[:20]:
                text += f"• {result['object_full_name']}"
                if result.get('entity_name'):
                    text += f".{result['entity_name']}"
                if result.get('type_description'):
                    text += f": {result['type_description']}"
                elif result.get('description'):
                    text += f" - {result['description']}"
                text += "\n"
            if len(results) > 20:
                text += f"\n... and {len(results) - 20} more"

        return ToolCallResult(
            content=[ToolContent(type="text", text=text)],
            isError=False
        ).model_dump()

    async def _call_list_forms(self, team_id: str, arguments: Dict[str, Any]):
        """List forms for an object"""
        config_name = arguments.get("config_name")
        object_full_name = arguments.get("object_full_name")

        forms = await self.mcp_tools.list_forms(
            team_id=team_id,
            config_name=config_name,
            object_full_name=object_full_name
        )

        if not forms:
            text = f"No forms found for {object_full_name}"
        else:
            text = f"Forms of {object_full_name}:\n\n"
            for form in forms:
                text += f"• {form['name']}"
                if form.get('synonym'):
                    text += f" ({form['synonym']})"
                if form.get('form_type'):
                    text += f" - {form['form_type']}"
                text += "\n"
                if form.get('comment'):
                    text += f"  Comment: {form['comment']}\n"
                if form.get('guid'):
                    text += f"  GUID: {form['guid']}\n"

        return ToolCallResult(
            content=[ToolContent(type="text", text=text)],
            isError=False
        ).model_dump()

    async def _call_list_commands(self, team_id: str, arguments: Dict[str, Any]):
        """List commands for an object"""
        config_name = arguments.get("config_name")
        object_full_name = arguments.get("object_full_name")

        commands = await self.mcp_tools.list_commands(
            team_id=team_id,
            config_name=config_name,
            object_full_name=object_full_name
        )

        if not commands:
            text = f"No commands found for {object_full_name}"
        else:
            text = f"Commands of {object_full_name}:\n\n"
            for cmd in commands:
                text += f"• {cmd['name']}"
                if cmd.get('synonym'):
                    text += f" ({cmd['synonym']})"
                text += "\n"
                if cmd.get('comment'):
                    text += f"  Comment: {cmd['comment']}\n"
                if cmd.get('guid'):
                    text += f"  GUID: {cmd['guid']}\n"

        return ToolCallResult(
            content=[ToolContent(type="text", text=text)],
            isError=False
        ).model_dump()

    async def _call_find_by_guid(self, team_id: str, arguments: Dict[str, Any]):
        """Find object or entity by GUID"""
        config_name = arguments.get("config_name")
        guid = arguments.get("guid")

        result = await self.mcp_tools.find_by_guid(
            team_id=team_id,
            config_name=config_name,
            guid=guid
        )

        if not result.get('found'):
            text = f"No object found with GUID: {guid}"
        else:
            text = f"Found: {result.get('entity_type', 'Unknown')}\n"
            text += f"Object: {result.get('object_full_name', 'Unknown')}\n"
            if result.get('entity_name'):
                text += f"Name: {result['entity_name']}\n"
            if result.get('metadata'):
                text += f"\nMetadata:\n{result['metadata']}"

        return ToolCallResult(
            content=[ToolContent(type="text", text=text)],
            isError=False
        ).model_dump()

    async def _call_list_objects_by_type(self, team_id: str, arguments: Dict[str, Any]):
        """List all objects of specific type"""
        config_name = arguments.get("config_name")
        object_type = arguments.get("object_type")

        objects = await self.mcp_tools.list_objects_by_type(
            team_id=team_id,
            config_name=config_name,
            object_type=object_type
        )

        if not objects:
            text = f"No objects of type '{object_type}' found"
        else:
            text = f"Objects of type '{object_type}' ({len(objects)} found):\n\n"
            for obj in objects[:30]:  # Limit to first 30
                text += f"• {obj.get('full_name') or obj['object_name']}"
                if obj.get('synonym'):
                    text += f" - {obj['synonym']}"
                text += "\n"
                if obj.get('comment'):
                    text += f"  Comment: {obj['comment']}\n"
            if len(objects) > 30:
                text += f"\n... and {len(objects) - 30} more"

        return ToolCallResult(
            content=[ToolContent(type="text", text=text)],
            isError=False
        ).model_dump()

    async def _call_search_bsp_methods(
        self,
        arguments: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Call search_bsp_methods tool"""
        query = arguments.get("query")

        if not query:
            return self._create_error_result("query parameter is required")

        bsp_version = arguments.get("bsp_version")
        module_type = arguments.get("module_type")
        subsystem = arguments.get("subsystem")
        exclude_deprecated = arguments.get("exclude_deprecated", True)
        limit = arguments.get("limit", 5)

        try:
            # Call existing MCP tools method
            results = await self.mcp_tools.search_bsp_methods(
                query=query,
                bsp_version=bsp_version,
                module_type=module_type,
                subsystem=subsystem,
                exclude_deprecated=exclude_deprecated,
                limit=limit
            )

            if not results:
                text = "No BSP methods found matching your query."
            else:
                # Format results in a readable way for the LLM
                text = f"Found {len(results)} BSP method(s):\n\n"

                # Одноимённый метод в многих модулях: показать, что выдача неполная, и как сузить
                exact = [r for r in results if r.get('match_type') == 'exact_name']
                exact_total = exact[0].get('exact_name_total', len(exact)) if exact else 0
                if exact_total > len(exact):
                    text += (
                        f"Method '{exact[0].get('method_name')}' exists in {exact_total} modules, "
                        f"{len(exact)} shown. Narrow down with 'Module.Method' in query or module_type.\n\n"
                    )

                for i, result in enumerate(results, 1):
                    text += f"{i}. **{result.get('method_name', 'Unknown')}**\n"
                    if result.get('match_type') == 'exact_name':
                        text += "   Match: exact name\n"

                    # Module information
                    if result.get('module_name'):
                        text += f"   Module: {result['module_name']}\n"
                    if result.get('module_type'):
                        text += f"   Type: {result['module_type']}\n"
                    if result.get('subsystem'):
                        text += f"   Subsystem: {result['subsystem']}\n"

                    # Method details
                    if result.get('method_type'):
                        text += f"   Method Type: {result['method_type']}\n"
                    if result.get('is_deprecated'):
                        text += f"   ⚠️ Deprecated: {result['is_deprecated']}\n"
                    if result.get('is_export'):
                        text += f"   Export: {result['is_export']}\n"

                    # Signature (show first)
                    if result.get('signature'):
                        text += f"   Signature: {result['signature']}\n"

                    # Full Description (most important - contains detailed docs)
                    if result.get('full_description'):
                        text += f"   \n{result['full_description']}\n"

                    # Short Description (if full description not available)
                    elif result.get('description'):
                        text += f"   Description: {result['description']}\n"

                    # Parameters (only if not already in full_description)
                    if result.get('parameters') and not result.get('full_description'):
                        params = result['parameters']
                        if params:
                            text += f"   Parameters:\n"
                            for param in params:
                                param_text = f"      - {param.get('name', 'Unknown')}"
                                if param.get('type'):
                                    param_text += f" ({param['type']})"
                                if param.get('description'):
                                    param_text += f": {param['description']}"
                                text += param_text + "\n"

                    # Return value (only if not already in full_description)
                    if not result.get('full_description'):
                        if result.get('return_type'):
                            text += f"   Returns: {result['return_type']}\n"
                        if result.get('return_description'):
                            text += f"   Return Description: {result['return_description']}\n"

                    # Example usage
                    if result.get('example'):
                        text += f"   Example:\n{result['example']}\n"

                    # Score (relevance)
                    if result.get('score'):
                        text += f"   Relevance Score: {result['score']:.4f}\n"

                    text += "\n"

            return ToolCallResult(
                content=[ToolContent(type="text", text=text)],
                isError=False
            ).model_dump()

        except ValueError as e:
            # Validation errors
            logger.warning(f"Validation error in search_bsp_methods: {e}")
            return self._create_error_result(f"Invalid input: {str(e)}")
        except IndexUnavailableError as e:
            # справочник не загружен или собран другой моделью: готовый текст без префикса «Error»
            return self._reference_unavailable_result(e)
        except Exception as e:
            logger.exception(f"Error searching BSP methods: {e}")
            return self._create_error_result(f"Failed to search BSP methods: {str(e)}")

    async def _call_search_platform_docs(
        self,
        arguments: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Call search_platform_docs tool"""
        query = arguments.get("query")

        if not query:
            return self._create_error_result("query parameter is required")

        platform_version = arguments.get("platform_version")
        category = arguments.get("category")
        limit = arguments.get("limit", 10)

        try:
            # Call existing MCP tools method
            results = await self.mcp_tools.search_platform_docs(
                query=query,
                platform_version=platform_version,
                category=category,
                limit=limit
            )

            if not results:
                text = "No platform documentation found matching your query."
            else:
                # Format results in a readable way for the LLM
                text = f"Found {len(results)} platform documentation result(s):\n\n"

                for i, result in enumerate(results, 1):
                    text += f"{i}. **{result.title}**\n"

                    # Category and version info
                    if result.category:
                        text += f"   Category: {result.category}\n"
                    if result.platform_version:
                        text += f"   Platform Version: {result.platform_version}\n"

                    # Object and element type
                    if result.object_name:
                        text += f"   Object: {result.object_name}\n"
                    if result.element_type:
                        text += f"   Type: {result.element_type}\n"

                    # Content
                    if result.content:
                        # Truncate very long content
                        content = result.content
                        if len(content) > MAX_CONTENT_LENGTH:
                            content = content[:MAX_CONTENT_LENGTH] + "..."
                        text += f"   \n{content}\n"

                    # Relevance score
                    if result.score:
                        text += f"   Relevance Score: {result.score:.4f}\n"

                    text += "\n"

            return ToolCallResult(
                content=[ToolContent(type="text", text=text)],
                isError=False
            ).model_dump()

        except ValueError as e:
            logger.warning(f"Validation error in search_platform_docs: {e}")
            return self._create_error_result(f"Invalid input: {str(e)}")
        except IndexUnavailableError as e:
            # справочник не загружен или собран другой моделью: готовый текст без префикса «Error»
            return self._reference_unavailable_result(e)
        except Exception as e:
            if "RATE_LIMITED" in str(e):
                logger.warning("Platform docs search rate limited, returning graceful message")
                return ToolCallResult(
                    content=[ToolContent(type="text", text="Сервис документации платформы временно перегружен. Пожалуйста, повторите запрос через несколько секунд.")],
                    isError=False
                ).model_dump()
            logger.exception(f"Error searching platform docs: {e}")
            return self._create_error_result(f"Failed to search platform docs: {str(e)}")

    async def _call_get_platform_method(
        self,
        arguments: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Call get_platform_method tool"""
        method_name = arguments.get("method_name")

        if not method_name:
            return self._create_error_result("method_name parameter is required")

        object_name = arguments.get("object_name")
        platform_version = arguments.get("platform_version")

        try:
            # Call existing MCP tools method
            result = await self.mcp_tools.get_platform_method(
                method_name=method_name,
                object_name=object_name,
                platform_version=platform_version
            )

            if not result.found:
                text = f"❌ Method '{method_name}' not found in platform documentation."
                if object_name:
                    text = f"❌ Method '{method_name}' not found for object '{object_name}' in platform documentation."
            else:
                # Format method information
                text = f"✅ **Method Found: {result.method_name}**\n\n"

                # Object name
                if result.object_name:
                    text += f"**Object:** {result.object_name}\n"

                # English name
                if result.name_en:
                    text += f"**English Name:** {result.name_en}\n"

                # Platform version
                if result.platform_version:
                    text += f"**Platform Version:** {result.platform_version}\n"

                text += "\n"

                # Syntax
                if result.syntax:
                    text += f"**Syntax:**\n```\n{result.syntax}\n```\n\n"

                # Description
                if result.description:
                    text += f"**Description:**\n{result.description}\n\n"

                # Parameters
                if result.parameters:
                    text += "**Parameters:**\n"
                    for param in result.parameters:
                        param_text = f"- **{param.name}**"
                        if param.type:
                            param_text += f" ({param.type})"
                        if param.required:
                            param_text += " [Required]"
                        text += param_text + "\n"
                        if param.description:
                            text += f"  {param.description}\n"
                    text += "\n"

                # Return type
                if result.return_type:
                    text += f"**Returns:** {result.return_type}\n\n"

                # Examples
                if result.examples:
                    text += "**Examples:**\n"
                    for example in result.examples:
                        if example:
                            text += f"```\n{example}\n```\n"

            return ToolCallResult(
                content=[ToolContent(type="text", text=text)],
                isError=False
            ).model_dump()

        except ValueError as e:
            # Validation errors
            logger.warning(f"Validation error in get_platform_method: {e}")
            return self._create_error_result(f"Invalid input: {str(e)}")
        except IndexUnavailableError as e:
            # справочник не загружен или собран другой моделью: готовый текст без префикса «Error»
            return self._reference_unavailable_result(e)
        except Exception as e:
            logger.exception(f"Error getting platform method: {e}")
            return self._create_error_result(f"Failed to get platform method: {str(e)}")

    # ========================================================================
    # NEW: Platform Type, Enumeration, Constant Tool Implementations
    # ========================================================================

    async def _call_get_type_methods(
        self,
        arguments: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Call get_type_methods tool"""
        type_name = arguments.get("type_name")

        if not type_name:
            return self._create_error_result("type_name parameter is required")

        platform_version = arguments.get("platform_version")
        limit = arguments.get("limit", 50)

        try:
            result = await self.mcp_tools.get_type_methods(
                type_name=type_name,
                platform_version=platform_version,
                limit=limit
            )

            if not result.found:
                text = f"❌ Data type '{type_name}' not found in platform documentation."
            else:
                # Format type information
                text = f"# Type: {result.type_name}\n\n"

                # English name
                if result.name_en:
                    text += f"**English Name:** {result.name_en}\n"

                # Platform version
                if result.platform_version:
                    text += f"**Platform Version:** {result.platform_version}\n"

                # Description
                if result.description:
                    text += f"\n**Description:**\n{result.description}\n"

                # Methods
                if result.methods:
                    text += f"\n## Methods ({len(result.methods)})\n\n"
                    for method in result.methods[:30]:  # Limit output
                        if isinstance(method, str):
                            text += f"- `{method}()`\n"
                        elif isinstance(method, dict):
                            method_name = method.get('name', '')
                            text += f"- `{method_name}()`\n"
                    if len(result.methods) > 30:
                        text += f"\n... and {len(result.methods) - 30} more methods\n"

                # Properties
                if result.properties:
                    text += f"\n## Properties ({len(result.properties)})\n\n"
                    for prop in result.properties[:20]:
                        if isinstance(prop, dict):
                            prop_name = prop.get('name', '')
                            prop_type = prop.get('type', '')
                            prop_desc = prop.get('description', '')
                            text += f"- **{prop_name}**"
                            if prop_type:
                                text += f" ({prop_type})"
                            if prop_desc:
                                text += f": {prop_desc}"
                            text += "\n"
                        elif isinstance(prop, str):
                            text += f"- {prop}\n"
                    if len(result.properties) > 20:
                        text += f"\n... and {len(result.properties) - 20} more properties\n"

                # Examples
                if result.examples:
                    text += "\n## Examples\n"
                    for example in result.examples[:3]:
                        if example:
                            text += f"```\n{example}\n```\n"

            return ToolCallResult(
                content=[ToolContent(type="text", text=text)],
                isError=False
            ).model_dump()

        except ValueError as e:
            logger.warning(f"Validation error in get_type_methods: {e}")
            return self._create_error_result(f"Invalid input: {str(e)}")
        except IndexUnavailableError as e:
            # справочник не загружен или собран другой моделью: готовый текст без префикса «Error»
            return self._reference_unavailable_result(e)
        except Exception as e:
            logger.exception(f"Error getting type methods: {e}")
            return self._create_error_result(f"Failed to get type methods: {str(e)}")

    async def _call_get_platform_enumeration(
        self,
        arguments: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Call get_platform_enumeration tool"""
        enum_name = arguments.get("enum_name")

        if not enum_name:
            return self._create_error_result("enum_name parameter is required")

        platform_version = arguments.get("platform_version")

        try:
            result = await self.mcp_tools.get_platform_enumeration(
                enum_name=enum_name,
                platform_version=platform_version
            )

            if not result.found:
                text = f"❌ Enumeration '{enum_name}' not found in platform documentation."
            else:
                # Format enumeration information
                text = f"# Enumeration: {result.enum_name}\n\n"

                # English name
                if result.name_en:
                    text += f"**English Name:** {result.name_en}\n"

                # Platform version
                if result.platform_version:
                    text += f"**Platform Version:** {result.platform_version}\n"

                # Description
                if result.description:
                    text += f"\n**Description:**\n{result.description}\n"

                # Values
                if result.values:
                    text += f"\n## Values ({len(result.values)})\n\n"
                    for value in result.values:
                        text += f"- **{value.name}**"
                        if value.name_en:
                            text += f" ({value.name_en})"
                        if value.description:
                            text += f": {value.description}"
                        text += "\n"
                else:
                    text += "\n_No enumeration values found_\n"

            return ToolCallResult(
                content=[ToolContent(type="text", text=text)],
                isError=False
            ).model_dump()

        except ValueError as e:
            logger.warning(f"Validation error in get_platform_enumeration: {e}")
            return self._create_error_result(f"Invalid input: {str(e)}")
        except IndexUnavailableError as e:
            # справочник не загружен или собран другой моделью: готовый текст без префикса «Error»
            return self._reference_unavailable_result(e)
        except Exception as e:
            logger.exception(f"Error getting platform enumeration: {e}")
            return self._create_error_result(f"Failed to get platform enumeration: {str(e)}")

    async def _call_get_platform_constant(
        self,
        arguments: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Call get_platform_constant tool"""
        constant_name = arguments.get("constant_name")

        if not constant_name:
            return self._create_error_result("constant_name parameter is required")

        platform_version = arguments.get("platform_version")

        try:
            result = await self.mcp_tools.get_platform_constant(
                constant_name=constant_name,
                platform_version=platform_version
            )

            if not result.found:
                text = f"❌ Constant '{constant_name}' not found in platform documentation."
            else:
                # Format constant information
                text = f"# Constant: {result.constant_name}\n\n"

                # English name
                if result.name_en:
                    text += f"**English Name:** {result.name_en}\n"

                # Type
                if result.type:
                    text += f"**Type:** {result.type}\n"

                # Platform version
                if result.platform_version:
                    text += f"**Platform Version:** {result.platform_version}\n"

                # Description
                if result.description:
                    text += f"\n**Description:**\n{result.description}\n"

                # Examples
                if result.examples:
                    text += "\n## Examples\n"
                    for example in result.examples:
                        if example:
                            text += f"```\n{example}\n```\n"

            return ToolCallResult(
                content=[ToolContent(type="text", text=text)],
                isError=False
            ).model_dump()

        except ValueError as e:
            logger.warning(f"Validation error in get_platform_constant: {e}")
            return self._create_error_result(f"Invalid input: {str(e)}")
        except IndexUnavailableError as e:
            # справочник не загружен или собран другой моделью: готовый текст без префикса «Error»
            return self._reference_unavailable_result(e)
        except Exception as e:
            logger.exception(f"Error getting platform constant: {e}")
            return self._create_error_result(f"Failed to get platform constant: {str(e)}")

    async def _call_get_1c_code_pattern(
        self,
        arguments: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Call get_1c_code_pattern tool"""
        task_type = arguments.get("task_type")

        try:
            result = await self.mcp_tools.get_1c_code_pattern(task_type=task_type)

            # Catalog mode
            if result.get("mode") == "catalog":
                patterns = result.get("patterns", [])
                total = result.get("total", 0)

                text = f"# 📚 Catalog of 1C Code Patterns ({total} patterns)\n\n"

                if not patterns:
                    text += "No patterns available.\n"
                else:
                    # Group by module_type
                    from itertools import groupby
                    patterns_sorted = sorted(patterns, key=lambda x: x["module_type"])

                    for module_type, group in groupby(patterns_sorted, key=lambda x: x["module_type"]):
                        text += f"\n## {module_type}\n\n"
                        for pattern in group:
                            text += f"- **{pattern['task_type']}**: {pattern['title']}\n"
                            when_to_use = pattern['when_to_use']
                            if len(when_to_use) > 200:
                                when_to_use = when_to_use[:200] + "..."
                            text += f"  _{when_to_use}_\n\n"

                    text += f"\n---\n💡 **Tip:** Call get_1c_code_pattern with specific task_type to get full pattern with code examples.\n"

            # Direct access mode
            elif result.get("found") is False:
                text = f"❌ Pattern '{task_type}' not found.\n\n"
                text += "Call get_1c_code_pattern without parameters to see catalog of all available patterns."

            else:
                # Full pattern
                text = f"# {result.get('title', 'Code Pattern')}\n\n"
                text += f"**Task Type:** `{result.get('task_type')}`\n"
                text += f"**Module Type:** {result.get('module_type')}\n"
                text += f"**Module Path:** {result.get('module_path')}\n\n"

                # When to use
                text += f"## 📖 When to Use\n\n{result.get('when_to_use', '')}\n\n"

                # Skeleton
                text += f"## 📐 Code Skeleton\n\n```bsl\n{result.get('skeleton', '')}\n```\n\n"

                # Example
                text += f"## 💡 Complete Example\n\n```bsl\n{result.get('example', '')}\n```\n\n"

                # Key points
                key_points = result.get('key_points', [])
                if key_points:
                    text += f"## ✅ Key Points\n\n"
                    for point in key_points:
                        text += f"- {point}\n"
                    text += "\n"

                # Common mistakes
                common_mistakes = result.get('common_mistakes', [])
                if common_mistakes:
                    text += f"## ⚠️ Common Mistakes\n\n"
                    for mistake in common_mistakes:
                        text += f"- {mistake}\n"
                    text += "\n"

                # Related patterns
                related_patterns = result.get('related_patterns', [])
                if related_patterns:
                    text += f"## 🔗 Related Patterns\n\n"
                    for related in related_patterns:
                        text += f"- {related}\n"
                    text += "\n"

                # API calls
                api_calls = result.get('api_calls', [])
                if api_calls:
                    text += f"## 🔧 API Methods Used\n\n"
                    for api_call in api_calls:
                        text += f"- `{api_call}`\n"

            return ToolCallResult(
                content=[ToolContent(type="text", text=text)],
                isError=False
            ).model_dump()

        except IndexUnavailableError as e:
            # справочник не загружен или собран другой моделью: готовый текст без префикса «Error»
            return self._reference_unavailable_result(e)
        except Exception as e:
            logger.exception(f"Error getting 1C code pattern: {e}")
            return self._create_error_result(f"Failed to get code pattern: {str(e)}")

    async def _call_search_1c_code_patterns(
        self,
        arguments: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Call search_1c_code_patterns tool"""
        query = arguments.get("query")

        if not query:
            return self._create_error_result("query parameter is required")

        module_type = arguments.get("module_type")
        top_k = arguments.get("top_k", 3)

        try:
            results = await self.mcp_tools.search_1c_code_patterns(
                query=query,
                module_type=module_type,
                top_k=top_k
            )

            if not results:
                text = f"🔍 No patterns found for query: '{query}'\n\n"
                text += "Try rephrasing your query or call get_1c_code_pattern without parameters to see all available patterns."
            else:
                text = f"# 🔍 Found {len(results)} pattern(s) for: '{query}'\n\n"

                for idx, pattern in enumerate(results, 1):
                    score = pattern.get('score', 0)
                    text += f"## {idx}. {pattern.get('title', 'Unknown')} (relevance: {score:.2f})\n\n"
                    text += f"**Task Type:** `{pattern.get('task_type')}`\n"
                    text += f"**Module Type:** {pattern.get('module_type')}\n\n"

                    # When to use
                    text += f"### When to Use\n\n{pattern.get('when_to_use', '')}\n\n"

                    # Skeleton
                    text += f"### Code Skeleton\n\n```bsl\n{pattern.get('skeleton', '')}\n```\n\n"

                    # Example
                    example = pattern.get('example', '')
                    if len(example) > 1000:
                        example = example[:1000] + "\n\n... [Example truncated. Call get_1c_code_pattern with task_type for full code]"
                    text += f"### Example\n\n```bsl\n{example}\n```\n\n"

                    # Key points (first 3)
                    key_points = pattern.get('key_points', [])[:3]
                    if key_points:
                        text += f"### Key Points\n\n"
                        for point in key_points:
                            text += f"- {point}\n"
                        text += "\n"

                    text += "---\n\n"

            return ToolCallResult(
                content=[ToolContent(type="text", text=text)],
                isError=False
            ).model_dump()

        except ValueError as e:
            logger.warning(f"Validation error in search_1c_code_patterns: {e}")
            return self._create_error_result(f"Invalid input: {str(e)}")
        except IndexUnavailableError as e:
            # справочник не загружен или собран другой моделью: готовый текст без префикса «Error»
            return self._reference_unavailable_result(e)
        except Exception as e:
            logger.exception(f"Error searching 1C code patterns: {e}")
            return self._create_error_result(f"Failed to search code patterns: {str(e)}")

    async def _call_collect_bsp_and_patterns(self) -> Dict[str, Any]:
        """Call collect_bsp_and_patterns tool: instruction for the agent, no server-side data needed"""
        text = await self.mcp_tools.collect_bsp_and_patterns()
        return ToolCallResult(
            content=[ToolContent(type="text", text=text)],
            isError=False
        ).model_dump()

    async def _call_check_1c_code(
        self,
        team_id: str,
        arguments: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Call check_1c_code tool"""
        try:
            code = arguments.get("code")
            if not code:
                return self._create_error_result("Parameter 'code' is required")

            check_type = arguments.get("check_type", "all")

            if check_type not in ("syntax", "logic", "performance", "all"):
                return self._create_error_result(
                    f"Invalid check_type: {check_type}. Must be one of: syntax, logic, performance, all"
                )

            result = await self.mcp_tools.check_1c_code(
                team_id=team_id,
                code=code,
                check_type=check_type,
            )

            # Format result as readable text
            text = self._format_code_check_result(result)

            return ToolCallResult(
                content=[ToolContent(type="text", text=text)],
                isError=False
            ).model_dump()

        except ValueError as e:
            logger.warning(f"Validation error in check_1c_code: {e}")
            return self._create_error_result(f"Invalid input: {str(e)}")
        except Exception as e:
            logger.exception("Error in check_1c_code")
            return self._create_error_result(f"Failed to check code: {str(e)}")

    def _format_code_check_result(self, result: Dict[str, Any]) -> str:
        """Format code check result into readable text."""
        text = "# Результат проверки кода 1С\n\n"

        # AI Analysis section
        ai = result.get("ai_analysis", {})
        if ai.get("available"):
            text += "## AI-анализ (code.1c.ai)\n\n"
            if ai.get("summary"):
                text += f"**Резюме:** {ai['summary']}\n\n"
            if ai.get("issues"):
                text += "### Обнаруженные проблемы\n\n"
                for issue in ai["issues"]:
                    text += f"- {issue}\n"
                text += "\n"
            if ai.get("recommendations"):
                text += "### Рекомендации\n\n"
                for rec in ai["recommendations"]:
                    text += f"- {rec}\n"
                text += "\n"
            if ai.get("severity"):
                text += f"**Уровень серьёзности:** {ai['severity']}\n\n"
        else:
            ai_reason = result.get("ai_skipped_reason", "Неизвестная причина")
            text += f"## AI-анализ\n\n> Пропущен: {ai_reason}\n\n"

        # BSL Linter section
        diagnostics = result.get("linter_diagnostics", [])
        if result.get("linter_available") and diagnostics:
            text += "## Статический анализ (BSL Language Server)\n\n"
            errors = [d for d in diagnostics if d.get("severity") == "Error"]
            warnings = [d for d in diagnostics if d.get("severity") == "Warning"]
            info = [d for d in diagnostics if d.get("severity") not in ("Error", "Warning")]

            text += f"Найдено: {len(errors)} ошибок, {len(warnings)} предупреждений, {len(info)} информационных\n\n"

            for d in diagnostics:
                severity = d.get("severity", "Info")
                line = d.get("line", "?")
                message = d.get("message", "")
                code_str = d.get("code", "")
                code_suffix = f" ({code_str})" if code_str else ""
                text += f"- **[{severity}]** Строка {line}: {message}{code_suffix}\n"
            text += "\n"
        elif result.get("linter_available") and not diagnostics:
            text += "## Статический анализ (BSL Language Server)\n\n"
            text += "Проблем не обнаружено.\n\n"
        elif result.get("linter_skipped_reason"):
            text += f"## Статический анализ\n\n> Пропущен: {result['linter_skipped_reason']}\n\n"

        # v8std section
        v8std = result.get("v8std_result")
        if v8std:
            if v8std.get("available"):
                items = v8std.get("items") or []
                diag_links = v8std.get("diagnostic_links") or []
                notice = v8std.get("reference_notice")
                if notice:
                    # справочник стандартов не загружен / требует переиндексации: остальной анализ выполнен
                    text += (
                        "## Стандарты разработки (v8std.ru)\n\n"
                        f"> {notice}\n> Семантический поиск по стандартам не выполнялся: код проверен без него "
                        "(ссылки ниже, если они есть, — только по встроенным правилам).\n\n"
                    )
                    if items or diag_links:
                        for item in [*items, *diag_links]:
                            text += self._format_v8std_item(item)
                        text += "\n"
                elif items or diag_links:
                    text += "## Стандарты разработки (v8std.ru)\n\n"
                    for item in items:
                        text += self._format_v8std_item(item)
                    if diag_links:
                        text += "\n### Связанные с диагностиками линтера\n\n"
                        for item in diag_links:
                            text += self._format_v8std_item(item)
                    text += "\n"
                else:
                    text += "## Стандарты разработки (v8std.ru)\n\nПрименимых стандартов не найдено.\n\n"
            else:
                reason = v8std.get("skipped_reason") or "недоступен"
                text += f"## Стандарты разработки (v8std.ru)\n\n> Пропущено: {reason}\n\n"

        return text

    @staticmethod
    def _format_v8std_item(item: Dict[str, Any]) -> str:
        """Форматирует одну запись стандарта v8std в Markdown с человеко-читаемым reason."""
        title = item.get("title") or item.get("page_id") or ""
        url = item.get("url") or ""
        link = f"[{title}]({url})" if url else title
        human_reason = ToolsProtocol._humanize_match_reason(item.get("match_reason") or "")
        line = f"- {link}"
        if human_reason:
            line += f" — _{human_reason}_"
        line += "\n"
        snippet = item.get("snippet")
        if snippet:
            # Многострочный сниппет — построчно внутри цитаты
            quoted = snippet.replace("\r\n", "\n").replace("\n", "\n  > ")
            line += f"  > {quoted}\n"
        return line

    @staticmethod
    def _humanize_match_reason(reason: str) -> str:
        """Преобразует машинный reason ('rule:modal_windows/ОткрытьФормуМодально',
        'semantic:0.87', 'diagnostic:bslls:UsingModalWindows') в текст для пользователя."""
        if not reason:
            return ""
        if reason.startswith("rule:"):
            # rule:<rule_id>/<alias>
            tail = reason[len("rule:"):]
            alias = tail.split("/", 1)[1] if "/" in tail else tail
            return f"совпадение с шаблоном: `{alias}`"
        if reason.startswith("semantic:"):
            score = reason[len("semantic:"):]
            return f"семантический поиск (релевантность {score})"
        if reason.startswith("diagnostic:"):
            code = reason[len("diagnostic:"):]
            return f"диагностика линтера: `{code}`"
        return reason

    def _reference_unavailable_result(self, error: Exception) -> Dict[str, Any]:
        """Справочник не загружен или требует переиндексации: текст пользователю как есть, это не сбой сервера."""
        logger.info("Справочник недоступен: %s", error)
        return ToolCallResult(
            content=[ToolContent(type="text", text=str(error))],
            isError=True
        ).model_dump()

    def _create_error_result(self, error_message: str) -> Dict[str, Any]:
        """Create an error result"""
        return ToolCallResult(
            content=[
                ToolContent(
                    type="text",
                    text=f"Error: {error_message}"
                )
            ],
            isError=True
        ).model_dump()
