from collections.abc import Awaitable, Callable
from uuid import UUID

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.conversation_file import ConversationFile
from app.models.llm_config import LLMConfig
from app.protocol.commands import (
    ChatRequest,
    CommandReceipt,
    CreateTurn,
    EditChat,
    ModelSelection,
    NewChat,
    RegenerateChat,
    SendChat,
)
from app.protocol.lifecycle import InvalidTransition
from app.protocol.snapshots import Budget
from app.repositories.conversation import ConversationRepository, MessageRepository
from app.repositories.runtime import RuntimeRepository
from app.services.file_service import FileService
from app.services.generation.title import ConversationTitleGenerator
from app.services.llm.reasoning import resolve_reasoning

Authorize = Callable[[AsyncSession, UUID, CreateTurn], Awaitable[None]]


class AcceptedModel(ModelSelection):
    resolved_reasoning: dict


async def _prepare_chat(
    session: AsyncSession, principal_id: UUID, question: NewChat | SendChat | EditChat | RegenerateChat
) -> tuple[UUID, UUID, ModelSelection, int | None]:
    conversations = ConversationRepository(session)
    messages = MessageRepository(session)
    conversation = None
    config_id = question.llm_config_id
    if not isinstance(question, NewChat):
        conversation = await conversations.get_active(
            user_id=principal_id, conversation_id=question.conversation_id, for_update=True
        )
        if conversation is None:
            raise LookupError("conversation_not_found")
        if conversation.chat_mode != "chat":
            raise InvalidTransition("unsupported_chat_mode")
        config_id = config_id or conversation.llm_config_id
    config = await session.scalar(
        select(LLMConfig).where(
            LLMConfig.user_id == principal_id,
            LLMConfig.archived_at.is_(None),
            LLMConfig.is_enabled.is_(True),
            LLMConfig.id == config_id
            if config_id
            else LLMConfig.is_default.is_(True),
        )
    )
    if config is None:
        raise LookupError("llm_config_not_found")
    if not config.models or (question.model and question.model not in config.models):
        raise ValueError("model_unavailable")
    model = question.model or config.models[0]
    selection = AcceptedModel(
        llm_config_id=config.id, model=model, reasoning=question.reasoning, thinking_budget=question.thinking_budget,
        resolved_reasoning=resolve_reasoning(
            config.provider, model, config.provider_options or {}, question.reasoning, question.thinking_budget,
        ),
    )
    parent = None
    source_id = None
    selected = True
    if isinstance(question, NewChat):
        conversation = await conversations.create(
            user_id=principal_id, title=ConversationTitleGenerator().fallback_title(question.content),
            llm_config_id=config.id, chat_mode=question.chat_mode, metadata=question.metadata,
        )
    else:
        assert conversation is not None
        selected = question.expected_path_revision == conversation.path_revision
        anchor_id = question.parent_message_id if isinstance(question, SendChat) else question.source_message_id
        anchor = None
        if anchor_id is not None:
            anchor = await messages.get_by_id_for_update(conversation_id=conversation.id, message_id=anchor_id)
            if anchor is None:
                raise LookupError("message_not_found")
            if anchor.status == "streaming":
                raise InvalidTransition("open_message")
        if isinstance(question, SendChat):
            if anchor is not None and anchor.role != "assistant":
                raise InvalidTransition("invalid_parent")
            parent = anchor
        elif isinstance(question, EditChat):
            if anchor is None or anchor.role != "user":
                raise InvalidTransition("invalid_source")
            source_id = anchor.id
            if anchor.parent_message_id:
                parent = await messages.get_by_id_for_update(
                    conversation_id=conversation.id, message_id=anchor.parent_message_id
                )
                if parent is None:
                    raise LookupError("message_not_found")
        else:
            if anchor is None or anchor.role != "assistant" or not anchor.parent_message_id:
                raise InvalidTransition("invalid_source")
            parent = await messages.get_by_id_for_update(
                conversation_id=conversation.id, message_id=anchor.parent_message_id
            )
            if parent is None or parent.role != "user" or parent.status != "completed":
                raise InvalidTransition("invalid_parent")
            return conversation.id, parent.id, selection, question.expected_path_revision
    parts = []
    if question.file_ids:
        rows = await session.scalars(
            select(ConversationFile)
            .where(
                ConversationFile.id.in_(question.file_ids),
                ConversationFile.user_id == principal_id,
                ConversationFile.conversation_id.is_(None),
                ConversationFile.bind_status == "pending",
                ConversationFile.deleted_at.is_(None),
                or_(ConversationFile.expires_at.is_(None), ConversationFile.expires_at > func.now()),
            )
            .order_by(ConversationFile.id)
            .with_for_update()
        )
        files = {row.id: row for row in rows}
        if len(files) != len(question.file_ids):
            raise LookupError("file_not_found")
        for attachment in files.values():
            attachment.conversation_id = conversation.id
            attachment.bind_status = "bound"
            attachment.expires_at = None
        parts = FileService.build_content_parts(
            content=question.content, files=[files[key] for key in question.file_ids]
        )
    message = await messages.create_user_message(
        conversation_id=conversation.id, content=question.content, content_parts=parts,
        parent_message=parent, source_message_id=source_id, select_child=selected,
        revision_type="edit" if source_id else "normal",
    )
    if selected:
        await messages.set_conversation_active_leaf(conversation=conversation, message=message)
    return conversation.id, message.id, selection, conversation.path_revision if selected else None


async def accept_turn(
    sessions: async_sessionmaker[AsyncSession],
    principal_id: UUID,
    command: CreateTurn,
    *,
    authorize: Authorize,
    agent_revision: str,
    budget: Budget,
) -> CommandReceipt:
    async with sessions.begin() as session:
        await authorize(session, principal_id, command)
        repository = RuntimeRepository(session, principal_id)
        receipt = await repository.lock_command(command)
        if receipt is not None:
            return receipt

        conversation_id = input_message_id = None
        selection = None
        path_revision = None
        if isinstance(command.data, ChatRequest):
            conversation_id, input_message_id, selection, path_revision = await _prepare_chat(
                session, principal_id, command.data.input
            )
        return await repository.create_turn(
            command,
            agent_revision=agent_revision,
            budget=budget,
            conversation_id=conversation_id,
            input_message_id=input_message_id,
            model_selection=selection,
            path_revision=path_revision,
        )