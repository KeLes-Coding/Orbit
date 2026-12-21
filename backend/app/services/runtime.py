from collections.abc import Awaitable, Callable
from uuid import UUID

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.conversation_file import ConversationFile
from app.models.llm_config import LLMConfig
from app.protocol.commands import ChatRequest, CommandReceipt, CreateTurn, ModelSelection, NewChat
from app.protocol.snapshots import Budget
from app.repositories.conversation import ConversationRepository, MessageRepository
from app.repositories.runtime import RuntimeRepository
from app.services.file_service import FileService
from app.services.generation.title import ConversationTitleGenerator

Authorize = Callable[[AsyncSession, UUID, CreateTurn], Awaitable[None]]


async def _new_chat(
    session: AsyncSession, principal_id: UUID, question: NewChat
) -> tuple[UUID, UUID, ModelSelection]:
    config = await session.scalar(
        select(LLMConfig).where(
            LLMConfig.user_id == principal_id,
            LLMConfig.archived_at.is_(None),
            LLMConfig.is_enabled.is_(True),
            LLMConfig.id == question.llm_config_id
            if question.llm_config_id
            else LLMConfig.is_default.is_(True),
        )
    )
    if config is None:
        raise LookupError("llm_config_not_found")
    if not config.models or (question.model and question.model not in config.models):
        raise ValueError("model_unavailable")
    selection = ModelSelection(llm_config_id=config.id, model=question.model or config.models[0])
    conversation = await ConversationRepository(session).create(
        user_id=principal_id,
        title=ConversationTitleGenerator().fallback_title(question.content),
        llm_config_id=config.id,
        chat_mode=question.chat_mode,
        metadata=question.metadata,
    )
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
    messages = MessageRepository(session)
    message = await messages.create_user_message(
        conversation_id=conversation.id, content=question.content, content_parts=parts
    )
    await messages.set_conversation_active_leaf(conversation=conversation, message=message)
    return conversation.id, message.id, selection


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
        if isinstance(command.data, ChatRequest):
            if not isinstance(command.data.input, NewChat):
                raise NotImplementedError("unsupported_chat_operation")
            conversation_id, input_message_id, selection = await _new_chat(
                session, principal_id, command.data.input
            )
        return await repository.create_turn(
            command,
            agent_revision=agent_revision,
            budget=budget,
            conversation_id=conversation_id,
            input_message_id=input_message_id,
            model_selection=selection,
        )