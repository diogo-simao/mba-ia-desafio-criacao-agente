"""API do assistente. O contrato é o do enunciado do desafio."""

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from google.adk.models import BaseLlm
from pydantic import BaseModel, Field, StrictBool

from aurora import config
from aurora.agents import create_main_agent, gemini_model
from aurora.condominium import Condominium
from aurora.chat import (
    Chat,
    ChatResponse,
    ConfirmationNotPending,
    ModelUnavailable,
    SessionNotFound,
)
from aurora.regulations import load_chapters


class NewSession(BaseModel):
    apartamento: str


class Message(BaseModel):
    texto: str = Field(min_length=1)


class ConfirmationAnswer(BaseModel):
    id: str
    confirmado: StrictBool


def create_api(model: BaseLlm | None = None) -> FastAPI:
    """Monta a API. `model` troca o Gemini por outro modelo do ADK, como nos testes."""

    @asynccontextmanager
    async def lifespan(api: FastAPI) -> AsyncIterator[None]:
        if model is None and not os.getenv("GOOGLE_API_KEY"):
            raise RuntimeError("GOOGLE_API_KEY está vazia. Preencha a chave no arquivo .env.")
        api.state.condominium = Condominium(config.condominium_db(), config.DATA_DIR)
        api.state.chat = Chat(
            create_main_agent(
                api.state.condominium,
                load_chapters(config.DATA_DIR / "regulamento.md"),
                model or gemini_model(config.MAIN_MODEL),
                model or gemini_model(config.SPECIALIST_MODEL),
            ),
            config.sessions_db(),
        )
        yield
        await api.state.chat.close()

    api = FastAPI(title="Residencial Aurora", lifespan=lifespan)

    def error(exception_type: type[Exception], status: int, message: str) -> None:
        @api.exception_handler(exception_type)
        async def respond(_: Request, __: Exception) -> JSONResponse:
            return JSONResponse({"detail": message}, status_code=status)

    error(SessionNotFound, 404, "Sessão não encontrada.")
    error(ConfirmationNotPending, 409, "Não existe confirmação pendente com esse id nesta sessão.")
    error(ModelUnavailable, 503, "O modelo não respondeu. Tente de novo em instantes.")

    def existing_apartment(number: str) -> str:
        if number not in api.state.condominium.apartments:
            raise HTTPException(404, "Apartamento não encontrado.")
        return number

    # --- conversa ------------------------------------------------------------

    @api.post("/sessoes", status_code=201)
    async def create_session(body: NewSession) -> dict[str, str]:
        apartment = existing_apartment(body.apartamento)
        return {"session_id": await api.state.chat.create(apartment)}

    @api.post("/sessoes/{session_id}/mensagens")
    async def send_message(session_id: str, body: Message) -> ChatResponse:
        return await api.state.chat.send(session_id, body.texto)

    @api.post("/sessoes/{session_id}/confirmacoes")
    async def answer_confirmation(session_id: str, body: ConfirmationAnswer) -> ChatResponse:
        return await api.state.chat.confirm(session_id, body.id, body.confirmado)

    @api.get("/sessoes/{session_id}/eventos")
    async def list_events(session_id: str) -> list[dict[str, Any]]:
        events = await api.state.chat.events(session_id)
        return [event.model_dump(mode="json", exclude_none=True) for event in events]

    # --- verificação: direto no banco, sem passar pelo modelo ----------------

    @api.get("/apartamentos/{number}/reservas")
    def list_reservations(number: str) -> list[dict[str, str]]:
        return api.state.condominium.reservations(existing_apartment(number))

    @api.get("/apartamentos/{number}/visitantes")
    def list_visitors(number: str) -> list[dict[str, str]]:
        return api.state.condominium.visitors(existing_apartment(number))

    return api


app = create_api()
