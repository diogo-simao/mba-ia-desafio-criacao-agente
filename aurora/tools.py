"""Tools dos especialistas.

Duas regras valem para todas:
- o apartamento vem da sessão (`_apartment`), e nenhuma tool o recebe como argumento;
- cobrança e acesso param em `_require_confirmation` até a rota de confirmações responder.
"""

import asyncio
from collections.abc import Callable

from google.adk.tools import ToolContext

from aurora.condominium import Condominium, InvalidInput, parse_date, parse_name
from aurora.regulations import Chapter

APARTMENT_KEY = "apartamento"
READ_CHAPTERS_KEY = "temp:chapters_read"
MAX_CHAPTERS_PER_MESSAGE = 3


def _apartment(tool_context: ToolContext) -> str:
    """Garantia 2: o apartamento é o que a API gravou ao criar a sessão."""
    return tool_context.state[APARTMENT_KEY]


def _operation(tool_context: ToolContext) -> str:
    """Identifica esta chamada de tool. É a mesma antes e depois da confirmação."""
    return f"{tool_context.session.id}:{tool_context.function_call_id}"


def _result(status: str, message: str, **extra) -> dict:
    return {"status": status, "mensagem": message, **extra}


def _require_confirmation(tool_context: ToolContext, question: str, details: dict) -> dict | None:
    """Garantia 1: devolve None só quando o morador aprovou pela rota de confirmações.

    `tool_confirmation` é preenchido pelo ADK a partir da resposta que a API envia
    ao Runner. Não é argumento da tool, então o modelo não tem como escrevê-lo.
    """
    confirmation = tool_context.tool_confirmation
    if confirmation is None:
        tool_context.request_confirmation(hint=question, payload=details)
        # Encerra o turno aqui. Sem isto, o ADK chama o modelo de novo com a ação pendente.
        tool_context.actions.skip_summarization = True
        return _result("aguardando_confirmacao", "Aguardando o morador confirmar no aplicativo.")
    if not confirmation.confirmed:
        return _result("negada", "O morador negou a confirmação. Nada foi feito.")
    return None


def reservation_tools(condominium: Condominium) -> list[Callable]:
    async def list_my_reservations(tool_context: ToolContext) -> dict:
        """Lista as reservas ativas do apartamento desta sessão."""
        reservations = await asyncio.to_thread(condominium.reservations, _apartment(tool_context))
        return _result("ok", f"{len(reservations)} reserva(s) ativa(s).", reservas=reservations)

    async def check_availability(area: str, date: str, tool_context: ToolContext) -> dict:
        """Diz se uma área comum está livre ou ocupada numa data.

        Args:
            area: id da área, por exemplo salao-de-festas.
            date: data no formato AAAA-MM-DD.
        """
        try:
            common_area, day = condominium.area(area), parse_date(date)
        except InvalidInput as error:
            return _result("dado_invalido", str(error))
        free = await asyncio.to_thread(condominium.is_free, common_area, day)
        status = "livre" if free else "ocupada"
        return _result(status, f"{common_area.name} em {day}: data {status}.")

    async def reserve_area(area: str, date: str, tool_context: ToolContext) -> dict:
        """Reserva uma área comum para o apartamento desta sessão.

        Chame direto quando o morador pedir a reserva. Se houver taxa, o próprio
        sistema pede a confirmação ao morador.

        Args:
            area: id da área, por exemplo salao-de-festas.
            date: data no formato AAAA-MM-DD.
        """
        try:
            common_area, day = condominium.area(area), parse_date(date)
        except InvalidInput as error:
            return _result("dado_invalido", str(error))

        taken = _result(
            "data_ocupada", f"{common_area.name} já está com a data {day} ocupada. Nada foi reservado."
        )
        if common_area.charges_fee:
            # Cortesia, para não pedir confirmação do que já se sabe ocupado.
            # Quem garante a exclusividade é a gravação, em Condominium.reserve.
            if tool_context.tool_confirmation is None and not await asyncio.to_thread(
                condominium.is_free, common_area, day
            ):
                return taken
            pending = _require_confirmation(
                tool_context,
                f"Reservar {common_area.name} em {day}, com taxa de R$ {common_area.fee:.2f}?",
                {"area": common_area.id, "data": day, "taxa": common_area.fee},
            )
            if pending:
                return pending

        code = await asyncio.to_thread(
            condominium.reserve, _apartment(tool_context), common_area, day, _operation(tool_context)
        )
        if code is None:
            return taken
        return _result(
            "reservada", f"{common_area.name} reservada para {day}. Código {code}.", codigo=code
        )

    async def cancel_my_reservation(area: str, date: str, tool_context: ToolContext) -> dict:
        """Cancela uma reserva do apartamento desta sessão. Não precisa de confirmação.

        Args:
            area: id da área, por exemplo quadra.
            date: data da reserva no formato AAAA-MM-DD.
        """
        try:
            common_area, day = condominium.area(area), parse_date(date)
        except InvalidInput as error:
            return _result("dado_invalido", str(error))
        code = await asyncio.to_thread(
            condominium.cancel, _apartment(tool_context), common_area, day
        )
        if code is None:
            return _result(
                "nao_encontrada", f"Este apartamento não tem reserva de {common_area.name} em {day}."
            )
        return _result("cancelada", f"Reserva {code} cancelada: {common_area.name} em {day}.")

    return [
        list_my_reservations,
        check_availability,
        reserve_area,
        cancel_my_reservation,
    ]


def visitor_tools(condominium: Condominium) -> list[Callable]:
    async def list_my_visitors(tool_context: ToolContext) -> dict:
        """Lista os visitantes autorizados pelo apartamento desta sessão."""
        visitors = await asyncio.to_thread(condominium.visitors, _apartment(tool_context))
        return _result("ok", f"{len(visitors)} autorização(ões).", visitantes=visitors)

    async def authorize_visitor(name: str, date: str, tool_context: ToolContext) -> dict:
        """Autoriza a entrada de um visitante para o apartamento desta sessão.

        Chame direto quando o morador pedir. O próprio sistema pede a confirmação.

        Args:
            name: nome do visitante.
            date: data da visita no formato AAAA-MM-DD.
        """
        try:
            visitor, day = parse_name(name), parse_date(date)
        except InvalidInput as error:
            return _result("dado_invalido", str(error))

        pending = _require_confirmation(
            tool_context,
            f"Autorizar a entrada de {visitor} em {day}?",
            {"nome": visitor, "data": day},
        )
        if pending:
            return pending

        is_new = await asyncio.to_thread(
            condominium.authorize_visitor, _apartment(tool_context), visitor, day
        )
        if not is_new:
            return _result("ja_autorizado", f"{visitor} já estava com entrada autorizada em {day}.")
        return _result("autorizado", f"Entrada de {visitor} autorizada em {day}.")

    return [list_my_visitors, authorize_visitor]


def regulations_tool(chapters: dict[int, Chapter]) -> Callable:
    def read_chapter(number: int, tool_context: ToolContext) -> dict:
        """Lê um capítulo do regulamento interno.

        Args:
            number: número do capítulo, conforme o índice.
        """
        chapter = chapters.get(number)
        if chapter is None:
            return _result("dado_invalido", f"O regulamento vai do capítulo 1 ao {len(chapters)}.")
        already_read = list(tool_context.state.get(READ_CHAPTERS_KEY, []))
        if number not in already_read:
            if len(already_read) >= MAX_CHAPTERS_PER_MESSAGE:
                return _result("limite", "Limite de capítulos por pergunta atingido.")
            tool_context.state[READ_CHAPTERS_KEY] = [*already_read, number]
        return _result("ok", chapter.title, texto=chapter.text)

    return read_chapter
