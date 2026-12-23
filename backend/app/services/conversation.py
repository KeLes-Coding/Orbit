from app.services.conversations.branch import ConversationBranchService
from app.services.conversations.crud import ConversationCrudService


class ConversationService(ConversationCrudService, ConversationBranchService):
    pass


__all__ = ["ConversationService"]
