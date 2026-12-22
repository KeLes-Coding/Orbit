import asyncio
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException, UploadFile
from fastapi.routing import APIRoute
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1 import conversations as conversations_api
from app.api.v1 import files as files_api
from app.models.user import User
from app.services.conversation import ConversationService


def test_generation_routes_are_removed():
    routes = [route for route in conversations_api.router.routes if isinstance(route, APIRoute)]
    assert routes
    for route in routes:
        assert "stream" not in route.path and "cancel" not in route.path
        if "POST" in route.methods:
            assert not route.path.endswith(("/messages", "/regenerate", "/edit"))
    assert not hasattr(ConversationService, "start_stream_user_message")


def test_upload_to_conversation_checks_conversation_ownership_before_binding(monkeypatch):
    conversation_id = uuid4()
    user = User(id=uuid4(), email="user@example.com", password_hash="hash")
    check = AsyncMock(side_effect=HTTPException(status_code=404, detail="会话不存在"))
    upload = AsyncMock()
    monkeypatch.setattr(files_api.ConversationService, "get_conversation", check)
    monkeypatch.setattr(files_api.FileService, "upload_to_conversation", upload)
    with pytest.raises(HTTPException) as error:
        asyncio.run(
            files_api.upload_conversation_file(
                conversation_id=conversation_id,
                file=UploadFile(filename="x.txt", file=BytesIO(b"x")),
                current_user=user,
                session=AsyncMock(spec=AsyncSession),
            )
        )
    assert error.value.status_code == 404
    check.assert_awaited_once_with(user_id=user.id, conversation_id=conversation_id)
    upload.assert_not_awaited()


def test_fork_rejects_unsealed_output_before_creating_a_copy():
    service = ConversationService(AsyncMock(spec=AsyncSession))
    message = SimpleNamespace(id=uuid4(), status="streaming")
    service.conversations.get_active = AsyncMock(return_value=SimpleNamespace())
    service.messages.list_visible_path = AsyncMock(return_value=[message])
    service.conversations.create = AsyncMock()
    with pytest.raises(HTTPException) as error:
        asyncio.run(
            service.fork_conversation(
                user_id=uuid4(), conversation_id=uuid4(), message_id=message.id,
                payload=SimpleNamespace(title=None),
            )
        )
    assert error.value.status_code == 409 and error.value.detail == "fork_path_unsealed"
    service.conversations.create.assert_not_awaited()
    assert message.status == "streaming"