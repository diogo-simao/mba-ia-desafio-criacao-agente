"""Liga a API ao Runner do ADK: sessões, mensagens e confirmações."""

import asyncio
import logging
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

import httpx
from google.adk.agents import LlmAgent
from google.adk.agents.invocation_context import LlmCallsLimitExceededError
from google.adk.agents.run_config import RunConfig
from google.adk.apps import App
from google.adk.events import Event
from google.adk.runners import Runner
from google.adk.sessions import Session
from google.adk.sessions.sqlite_session_service import SqliteSessionService
from google.genai import errors, types

from aurora.tools import APARTMENT_KEY

logger = logging.getLogger(__name__)

APP_NAME = "residencial_aurora"
USER_ID = "morador"
CONFIRMATION_CALL = "adk_request_confirmation"
MAX_LLM_CALLS = 15
MODEL_FAILURES = (errors.APIError, httpx.HTTPError, LlmCallsLimitExceededError)


class SessionNotFound(Exception):
    pass


class ConfirmationNotPending(Exception):
    pass


class ModelUnavailable(Exception):
    pass


@dataclass
class PendingConfirmation:
    id: str
    acao: str
    detalhes: dict


@dataclass
class ChatResponse:
    resposta: str
    confirmacoes_pendentes: list[PendingConfirmation] = field(default_factory=list)


def pending_confirmations(events: list[Event]) -> list[PendingConfirmation]:
    """Confirmações que o sistema pediu e que ainda não foram executadas nem negadas.

    Sai dos eventos gravados, então vale depois de reiniciar a API. Uma confirmação só
    deixa de estar pendente quando a tool devolve o resultado depois da resposta do
    morador. Se a execução cair no meio do caminho, ela continua pendente e visível.
    """
    open_requests: dict[str, tuple[str, PendingConfirmation]] = {}
    answered: set[str] = set()
    for event in events:
        for call in event.get_function_calls():
            if call.name == CONFIRMATION_CALL:
                original = call.args["originalFunctionCall"]
                details = call.args["toolConfirmation"].get("payload") or {}
                open_requests[call.id] = (
                    original["id"],
                    PendingConfirmation(call.id, original["name"], details),
                )
        for result in event.get_function_responses():
            if event.author == "user":
                answered.add(result.id)
                continue
            for id_, (original_id, _) in list(open_requests.items()):
                if original_id == result.id and id_ in answered:
                    del open_requests[id_]
    return [pending for _, pending in open_requests.values()]


def _text(events: list[Event]) -> str:
    """Junta todo o texto do turno. O Gemini às vezes divide a resposta em partes."""
    chunks = [
        "".join(p.text for p in event.content.parts if p.text and not p.thought).strip()
        for event in events
        if event.author != "user" and not event.partial and event.content and event.content.parts
    ]
    return "\n\n".join(chunk for chunk in chunks if chunk)


def _last_tool_message(events: list[Event]) -> str:
    """Mensagem da última tool do turno, para quando o modelo não escreve nada."""
    for event in reversed(events):
        for result in event.get_function_responses():
            if message := (result.response or {}).get("mensagem"):
                return message
    return ""


class Chat:
    def __init__(self, main_agent: LlmAgent, sessions_db: Path):
        sessions_db.parent.mkdir(parents=True, exist_ok=True)
        self._sessions = SqliteSessionService(str(sessions_db))
        self._runner = Runner(
            app=App(name=APP_NAME, root_agent=main_agent), session_service=self._sessions
        )
        # Uma execução por vez em cada sessão. Sessões diferentes seguem em paralelo.
        self._locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

    async def create(self, apartment: str) -> str:
        """Único lugar do projeto que grava o apartamento da sessão."""
        session = await self._sessions.create_session(
            app_name=APP_NAME, user_id=USER_ID, state={APARTMENT_KEY: apartment}
        )
        return session.id

    async def events(self, session_id: str) -> list[Event]:
        return (await self._session(session_id)).events

    async def send(self, session_id: str, text: str) -> ChatResponse:
        await self._session(session_id)
        async with self._locks[session_id]:
            return await self._run(session_id, types.Part(text=text))

    async def confirm(self, session_id: str, id_: str, approved: bool) -> ChatResponse:
        await self._session(session_id)
        async with self._locks[session_id]:
            if not await self._is_pending(session_id, id_):
                raise ConfirmationNotPending
            # O `id` precisa ser o do pedido de confirmação, e não o da tool original.
            # É por ele que o Runner acha o agente que pediu e retoma a execução ali.
            response = await self._run(
                session_id,
                types.Part(
                    function_response=types.FunctionResponse(
                        id=id_, name=CONFIRMATION_CALL, response={"confirmed": approved}
                    )
                ),
            )
            if await self._is_pending(session_id, id_):
                raise RuntimeError(f"A confirmação {id_} foi aceita, mas a ação não executou.")
            return response

    async def close(self) -> None:
        await self._runner.close()

    async def _session(self, session_id: str) -> Session:
        session = await self._sessions.get_session(
            app_name=APP_NAME, user_id=USER_ID, session_id=session_id
        )
        if session is None:
            raise SessionNotFound
        return session

    async def _is_pending(self, session_id: str, id_: str) -> bool:
        return any(p.id == id_ for p in pending_confirmations(await self.events(session_id)))

    async def _run(self, session_id: str, part: types.Part) -> ChatResponse:
        turn: list[Event] = []
        try:
            async for event in self._runner.run_async(
                user_id=USER_ID,
                session_id=session_id,
                new_message=types.Content(role="user", parts=[part]),
                run_config=RunConfig(max_llm_calls=MAX_LLM_CALLS),
            ):
                turn.append(event)
        except MODEL_FAILURES as error:
            # Se uma tool já agiu neste turno, o morador precisa saber o que foi feito,
            # mesmo que o modelo tenha falhado na hora de escrever a resposta.
            logger.exception("Falha do modelo na sessão %s", session_id)
            if not _last_tool_message(turn):
                raise ModelUnavailable from error

        open_requests = pending_confirmations(await self.events(session_id))
        paused = any(event.long_running_tool_ids for event in turn)
        text = _text(turn) or ("" if paused else _last_tool_message(turn))
        if not text and not paused:
            text = "Não consegui responder agora. Pode repetir o pedido?"
        return ChatResponse(text, open_requests)
