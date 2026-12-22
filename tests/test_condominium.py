"""Regras e gravação, sem modelo e sem API."""

import shutil
import threading
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor

import pytest

from aurora.condominium import Condominium, InvalidInput, parse_date, parse_name
from aurora.config import DATA_DIR


@pytest.fixture
def condominium(tmp_path):
    return Condominium(tmp_path / "condominio.db", DATA_DIR)


def test_starts_with_initial_data(condominium):
    assert condominium.reservations("101") == [{"codigo": "RSV-1377", "area": "quadra", "data": "2030-03-09"}]
    assert condominium.visitors("302") == [{"nome": "Marina Duarte", "data": "2030-03-16"}]


def _compete(db_path, apartment, date):
    condominium = Condominium(db_path, DATA_DIR)
    return condominium.reserve(apartment, condominium.area("salao-de-festas"), date, f"{apartment}-{date}")


def test_race_between_processes_has_one_winner(tmp_path):
    db_path = tmp_path / "condominio.db"
    Condominium(db_path, DATA_DIR)
    apartments = ["101", "102", "201", "202", "301", "302"]
    with ProcessPoolExecutor(6) as processes:
        for day in range(1, 21):
            date = f"2031-01-{day:02d}"
            futures = [processes.submit(_compete, db_path, a, date) for a in apartments]
            assert sum(f.result() is not None for f in futures) == 1


def test_race_between_threads_has_one_winner(condominium):
    start = threading.Barrier(16)

    def attempt(n):
        start.wait()
        return condominium.reserve("101", condominium.area("quadra"), "2031-02-01", f"op-{n}")

    with ThreadPoolExecutor(16) as threads:
        assert sum(c is not None for c in threads.map(attempt, range(16))) == 1


def test_repeating_an_operation_does_not_write_again(condominium):
    area = condominium.area("churrasqueira")
    code = condominium.reserve("101", area, "2031-03-01", "op")
    assert condominium.reserve("101", area, "2031-03-01", "op") == code
    assert condominium.cancel("101", area, "2031-03-01") == code
    condominium.reserve("101", area, "2031-03-01", "op")
    assert condominium.is_free(area, "2031-03-01")


def test_code_is_never_reused_even_after_cancellation(condominium, monkeypatch):
    area = condominium.area("quadra")
    draws = iter(["aaaaaaaa", "aaaaaaaa", "bbbbbbbb"])
    monkeypatch.setattr("aurora.condominium.secrets.token_hex", lambda _: next(draws))
    assert condominium.reserve("101", area, "2031-04-01", "op1") == "RSV-AAAAAAAA"
    condominium.cancel("101", area, "2031-04-01")
    assert condominium.reserve("101", area, "2031-04-01", "op2") == "RSV-BBBBBBBB"


def test_cannot_cancel_another_apartments_reservation(condominium):
    assert condominium.cancel("101", condominium.area("salao-de-festas"), "2030-03-16") is None
    assert len(condominium.reservations("302")) == 1


def test_restore_resets_state_and_keeps_data_files(tmp_path):
    data_dir = shutil.copytree(DATA_DIR, tmp_path / "dados")
    before = {a.name: a.read_bytes() for a in data_dir.iterdir()}
    condominium = Condominium(tmp_path / "condominio.db", data_dir)
    condominium.cancel("101", condominium.area("quadra"), "2030-03-09")
    condominium.authorize_visitor("101", "Joana", "2030-01-01")
    condominium.restore()
    assert [r["codigo"] for r in condominium.reservations("101")] == ["RSV-1377"]
    assert condominium.visitors("101") == []
    assert before == {a.name: a.read_bytes() for a in data_dir.iterdir()}


def test_reopening_does_not_reload_initial_data(condominium, tmp_path):
    condominium.cancel("101", condominium.area("quadra"), "2030-03-09")
    assert Condominium(tmp_path / "condominio.db", DATA_DIR).reservations("101") == []


@pytest.mark.parametrize("text", ["salao-de-festas", "Salão de Festas", "SALAO", "salão"])
def test_area_accepts_id_or_name(condominium, text):
    assert condominium.area(text).id == "salao-de-festas"


@pytest.mark.parametrize("text", ["", "piscina", "a"])
def test_unknown_or_ambiguous_area(condominium, text):
    with pytest.raises(InvalidInput):
        condominium.area(text)


@pytest.mark.parametrize("text", ["2030-02-30", "20/04/2030", "20300420", ""])
def test_invalid_date(text):
    with pytest.raises(InvalidInput):
        parse_date(text)


def test_empty_name():
    with pytest.raises(InvalidInput):
        parse_name("  ")
