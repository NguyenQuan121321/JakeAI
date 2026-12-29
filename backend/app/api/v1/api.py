"""API v1 router aggregator."""

from fastapi import APIRouter

from app.api.v1.endpoints import (
    agent,
    analytics,
    byok,
    chat,
    conversations,
    finops,
    gateway,
    health,
    rag,
)

api_router = APIRouter()
api_router.include_router(health.router, prefix="", tags=["Health"])
api_router.include_router(chat.router, prefix="/chat", tags=["Chat"])
api_router.include_router(
    conversations.router, prefix="/conversations", tags=["Conversations"]
)
api_router.include_router(rag.router, prefix="/rag", tags=["RAG"])
api_router.include_router(byok.router, prefix="/byok", tags=["BYOK"])
api_router.include_router(gateway.router, prefix="/gateway", tags=["AI Gateway"])
api_router.include_router(analytics.router, prefix="/analytics", tags=["Analytics"])
api_router.include_router(finops.router, prefix="/finops", tags=["AI FinOps"])
api_router.include_router(agent.router, prefix="/agent", tags=["JakeAI-Agent Platform"])
