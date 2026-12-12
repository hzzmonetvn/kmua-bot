from pydantic_ai import RunContext
from pydantic_ai.tools import ToolDefinition

from kmua import database
from kmua.config import app_config
from kmua.logger import logger
from kmua.plugins.agent import datatype
from kmua.services import image_gen


async def prepare_manyacg_tools(
    ctx: RunContext[datatype.ContextDeps], tool_def: ToolDefinition
) -> ToolDefinition | None:
    """Show manyacg-backed tools only when the API key is configured."""
    if app_config.manyacg_api_key:
        return tool_def
    return None


async def prepare_sticker_tools(
    ctx: RunContext[datatype.ContextDeps], tool_def: ToolDefinition
) -> ToolDefinition | None:
    """Show the sticker tool only in group chats with a usable sticker memory."""
    if not app_config.agent_sticker_memory:
        return None
    if ctx.deps.chat_id is None or ctx.deps.chat_id >= -100:
        return None
    try:
        from .. import sticker_memory, sticker_vec

        if sticker_memory.embedder is None:
            return None
        target = app_config.agent_sticker_warmup_count
        if target is not None and target > 0:
            count = await sticker_vec.count(ctx.deps.chat_id)
            if count < target:
                return None
        if not (
            await database.get_chat_config(ctx.deps.chat_id)
        ).sticker_memory_enabled:
            return None
    except Exception as e:
        logger.warning(f"Sticker availability check failed: {e}")
        return None
    return tool_def


async def prepare_image_tools(
    ctx: RunContext[datatype.ContextDeps], tool_def: ToolDefinition
) -> ToolDefinition | None:
    """Show image tools only to approved users when an image service is configured."""
    from .image import can_use_image_tools

    if can_use_image_tools(ctx.deps) and (
        image_gen.image_gen_client is not None or image_gen.image_edit_client is not None
    ):
        return tool_def
    return None


async def prepare_owner_control_tools(
    ctx: RunContext[datatype.ContextDeps], tool_def: ToolDefinition
) -> ToolDefinition | None:
    from .control import _verified_owner

    return tool_def if _verified_owner(ctx) else None


async def prepare_github_tools(
    ctx: RunContext[datatype.ContextDeps], tool_def: ToolDefinition
) -> ToolDefinition | None:
    """Show GitHub tools ONLY to the bot owner, and only when a token is set."""
    if not app_config.agent_github_token:
        return None
    if await prepare_owner_control_tools(ctx, tool_def) is None:
        return None
    return tool_def


async def prepare_nine_router_tools(
    ctx: RunContext[datatype.ContextDeps], tool_def: ToolDefinition
) -> ToolDefinition | None:
    """Show 9router gateway tools ONLY to the bot owner (app_config.owners)."""
    if not app_config.agent_9router_api_url:
        return None
    if await prepare_owner_control_tools(ctx, tool_def) is None:
        return None
    return tool_def


async def prepare_sandbox_tools(
    ctx: RunContext[datatype.ContextDeps], tool_def: ToolDefinition
) -> ToolDefinition | None:
    """Show remote sandbox tools ONLY to the bot owner, and only when configured."""
    if not app_config.agent_sandbox_host:
        return None
    if await prepare_owner_control_tools(ctx, tool_def) is None:
        return None
    return tool_def


async def prepare_vm_file_reader(
    ctx: RunContext[datatype.ContextDeps], tool_def: ToolDefinition
) -> ToolDefinition | None:
    from .control import _verified_owner
    from .file_reader import _document_source
    from .sandbox_session import hypervm_file_reader_enabled

    if _document_source(ctx) is None:
        return None
    enabled = app_config.agent_sandbox_host if _verified_owner(ctx) else hypervm_file_reader_enabled()
    return tool_def if enabled else None


async def prepare_group_moderation_tools(
    ctx: RunContext[datatype.ContextDeps], tool_def: ToolDefinition
) -> ToolDefinition | None:
    """Show moderation tools only in groups where AI group management is on."""
    if ctx.deps.chat_id is None or ctx.deps.chat_id >= 0:
        return None
    if ctx.deps.is_guest_mode:
        return None
    try:
        chat_config = await database.get_chat_config(ctx.deps.chat_id)
    except Exception as logger_exc:  # pragma: no cover - defensive
        logger.warning(f"Group moderation gate failed: {logger_exc}")
        return None
    return tool_def if chat_config.agent_group_manage_enabled else None
