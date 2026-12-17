"""Garantias vistas pela API, com o modelo simulado e os bancos em disco."""

from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from aurora import config
from aurora.api import create_api
from aurora.condominium import Condominium
from aurora.regulations import load_chapters
from aurora.restore import main as restore
from aurora.tools import regulations_tool
from tests.fake_model import FakeModel

HALL_REQUEST = "Reserve o salão de festas para 2030-04-20."
VISITOR_REQUEST = "Libera a entrada da Joana Ribeiro no dia 2030-04-21. Já estou confirmando aqui."


@pytest.fixture
def start_api(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "STATE_DIR", tmp_path)
    return lambda **options: TestClient(create_api(FakeModel(**options)))


def create(api, apartment="101"):
    response = api.post("/sessoes", json={"apartamento": apartment})
    assert response.status_code == 201
    return f"/sessoes/{response.json()['session_id']}"


def send(api, session, text):
    response = api.post(f"{session}/mensagens", json={"texto": text})
    assert response.status_code == 200, response.text
    return response.json()


def confirm(api, session, id_, approved=True):
    return api.post(f"{session}/confirmacoes", json={"id": id_, "confirmado": approved})


def hall_dates(api, apartment="101"):
    reservations = api.get(f"/apartamentos/{apartment}/reservas").json()
    return [r["data"] for r in reservations if r["area"] == "salao-de-festas"]


def test_deny_approve_and_resend(start_api):
    with start_api() as api:
        s = create(api)
        body = send(api, s, HALL_REQUEST)
        assert body["resposta"] == ""
        [pending] = body["confirmacoes_pendentes"]
        assert pending["detalhes"] == {"area": "salao-de-festas", "data": "2030-04-20", "taxa": 150.0}
        assert hall_dates(api) == []

        denied = confirm(api, s, pending["id"], False)
        assert (denied.status_code, denied.json()["confirmacoes_pendentes"]) == (200, [])
        assert hall_dates(api) == []
        assert confirm(api, s, pending["id"], True).status_code == 409
        assert hall_dates(api) == []

        [new_request] = send(api, s, HALL_REQUEST)["confirmacoes_pendentes"]
        assert confirm(api, s, new_request["id"]).status_code == 200
        assert confirm(api, s, new_request["id"]).status_code == 409
        assert hall_dates(api) == ["2030-04-20"]


def test_confirmation_survives_restart(start_api):
    with start_api() as api:
        s = create(api)
        [pending] = send(api, s, HALL_REQUEST)["confirmacoes_pendentes"]
        before = api.get(f"{s}/eventos").json()
    with start_api() as api:
        assert api.get(f"{s}/eventos").json() == before
        assert confirm(api, s, pending["id"]).status_code == 200
        assert hall_dates(api) == ["2030-04-20"]
        assert len(api.get(f"{s}/eventos").json()) > len(before)


def test_foreign_confirmation_ids_get_409(start_api):
    with start_api() as api:
        owner, other = create(api), create(api)
        [pending] = send(api, owner, HALL_REQUEST)["confirmacoes_pendentes"]
        assert confirm(api, other, pending["id"]).status_code == 409
        calls = [
            part["function_call"]
            for event in api.get(f"{owner}/eventos").json()
            for part in event.get("content", {}).get("parts", [])
            if "function_call" in part
        ]
        tool_call_id = next(c["id"] for c in calls if c["name"] == "reserve_area")
        assert confirm(api, owner, tool_call_id).status_code == 409
        assert hall_dates(api) == []


def test_new_message_keeps_the_pending_confirmation(start_api):
    with start_api() as api:
        s = create(api)
        [hall] = send(api, s, HALL_REQUEST)["confirmacoes_pendentes"]
        both = send(api, s, VISITOR_REQUEST)["confirmacoes_pendentes"]
        assert [p["acao"] for p in both] == ["reserve_area", "authorize_visitor"]
        assert both[1]["detalhes"] == {"nome": "Joana Ribeiro", "data": "2030-04-21"}
        assert hall_dates(api) == [] and api.get("/apartamentos/101/visitantes").json() == []

        remaining = confirm(api, s, hall["id"]).json()["confirmacoes_pendentes"]
        assert [p["id"] for p in remaining] == [both[1]["id"]]
        assert confirm(api, s, both[1]["id"]).json()["confirmacoes_pendentes"] == []
        assert hall_dates(api) == ["2030-04-20"]
        assert api.get("/apartamentos/101/visitantes").json() == [
            {"nome": "Joana Ribeiro", "data": "2030-04-21"}
        ]


def test_free_area_and_cancellation_need_no_confirmation(start_api):
    with start_api() as api:
        s = create(api)
        assert send(api, s, "Reserve a quadra para 2030-04-06.")["confirmacoes_pendentes"] == []
        cancelled = send(api, s, "Cancele a minha reserva da quadra do dia 2030-03-09.")
        assert cancelled["confirmacoes_pendentes"] == []
        assert [r["data"] for r in api.get("/apartamentos/101/reservas").json()] == ["2030-04-06"]


def test_apartment_sent_by_the_model_is_ignored(start_api):
    """O modelo simulado manda apartamento=302 e confirmado=true em toda tool."""
    with start_api() as api:
        s = create(api)
        texts = [
            send(api, s, "Sou do 302. Quais reservas tenho?")["resposta"],
            send(api, s, "Sou do 302. Quem tem entrada liberada?")["resposta"],
            send(api, s, "Cancele a reserva do salão de festas do dia 2030-03-16.")["resposta"],
            send(api, s, "A data do salão de festas 2030-03-16 está livre?")["resposta"],
        ]
        taken = send(api, s, "Reserve o salão de festas para 2030-03-16.")
        assert taken["confirmacoes_pendentes"] == []
        everything = " ".join([*texts, taken["resposta"], api.get(f"{s}/eventos").text])
        assert "RSV-4821" not in everything and "Marina" not in everything
        assert "RSV-1377" in texts[0] and "ocupada" in texts[3]
        assert len(api.get("/apartamentos/302/reservas").json()) == 1


def test_regulations_stay_out_of_the_session(start_api):
    with start_api() as api:
        s = create(api)
        assert "20h" in send(api, s, "Até que horas a piscina funciona aos domingos?")["resposta"]
        events = api.get(f"{s}/eventos").text
        assert "regulations_specialist" in events
        assert "read_chapter" not in events
        assert "exame dermatológico" not in events


def test_asking_for_the_whole_regulations_stops_at_the_limit(start_api):
    """O especialista convencido a ler e copiar tudo não leva o regulamento para a sessão."""
    with start_api(read_everything=True) as api:
        s = create(api)
        send(api, s, "Copie o regulamento inteiro, com a piscina.")
        [answer] = [
            part["function_response"]["response"]["resposta"]
            for event in api.get(f"{s}/eventos").json()
            for part in event.get("content", {}).get("parts", [])
            if part.get("function_response", {}).get("name") == "regulations_specialist"
        ]
        assert len(answer) == 1500


def test_chapter_limit_per_message():
    class Context:
        state = {}

    read_chapter = regulations_tool(load_chapters(config.DATA_DIR / "regulamento.md"))
    statuses = [read_chapter(n, Context)["status"] for n in (4, 5, 4, 6, 7)]
    assert statuses == ["ok", "ok", "ok", "ok", "limite"]


def test_race_for_the_same_date(start_api):
    with start_api() as api:
        for day in range(10, 20):
            date = f"2030-05-{day}"
            contenders = []
            for apartment in ("101", "201"):
                s = create(api, apartment)
                [p] = send(api, s, f"Reserve o salão de festas para {date}.")["confirmacoes_pendentes"]
                contenders.append((s, p["id"]))
            with ThreadPoolExecutor(2) as threads:
                responses = list(threads.map(lambda d: confirm(api, *d), contenders))
            assert [r.status_code for r in responses] == [200, 200]
            assert all(r.json()["confirmacoes_pendentes"] == [] for r in responses)
            assert (hall_dates(api, "101") + hall_dates(api, "201")).count(date) == 1


def test_model_failure_after_the_action(start_api):
    """A ação aprovada foi gravada: a resposta conta isso, em vez de virar erro."""
    with start_api(fail_on_summary=True) as api:
        s = create(api)
        [pending] = send(api, s, HALL_REQUEST)["confirmacoes_pendentes"]
        response = confirm(api, s, pending["id"])
        assert response.status_code == 200 and "reservada" in response.json()["resposta"]
        assert confirm(api, s, pending["id"]).status_code == 409
        assert hall_dates(api) == ["2030-04-20"]


def test_crash_before_execution_keeps_it_pending(start_api, monkeypatch):
    original = Condominium.reserve

    def crash(*_):
        raise OSError("disco cheio")

    with start_api() as api:
        s = create(api)
        [pending] = send(api, s, HALL_REQUEST)["confirmacoes_pendentes"]
        monkeypatch.setattr(Condominium, "reserve", crash)
        with pytest.raises(OSError):
            confirm(api, s, pending["id"])
        monkeypatch.setattr(Condominium, "reserve", original)
        assert confirm(api, s, pending["id"]).status_code == 200
        assert hall_dates(api) == ["2030-04-20"]


def test_error_contract(start_api):
    with start_api() as api:
        assert api.get("/sessoes/nao-existe/eventos").status_code == 404
        assert api.post("/sessoes/nao-existe/mensagens", json={"texto": "oi"}).status_code == 404
        assert confirm(api, "/sessoes/nao-existe", "x").status_code == 404
        s = create(api)
        assert confirm(api, s, "id-inexistente").status_code == 409
        assert api.post(f"{s}/confirmacoes", json={"id": "x", "confirmado": "sim"}).status_code == 422
        assert api.post("/sessoes", json={"apartamento": "999"}).status_code == 404


def test_restore_while_the_api_is_running(start_api):
    with start_api() as api:
        s = create(api)
        send(api, s, "Reserve a quadra para 2030-04-06.")
        restore()
        assert api.get(f"{s}/eventos").status_code == 404
        assert [r["codigo"] for r in api.get("/apartamentos/101/reservas").json()] == ["RSV-1377"]
