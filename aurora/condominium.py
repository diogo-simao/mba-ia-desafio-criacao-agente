"""Dados e regras do condomínio. Nada aqui conhece o modelo de linguagem.

O estado inicial vem de `dados/`, que nunca é alterado. As mudanças ficam num
banco SQLite, e são as restrições desse banco que garantem a exclusividade.
"""

import json
import re
import secrets
import sqlite3
import unicodedata
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS reservas (
    codigo       TEXT PRIMARY KEY,
    apartamento  TEXT NOT NULL,
    area         TEXT NOT NULL,
    data         TEXT NOT NULL,
    operacao     TEXT UNIQUE,
    cancelada_em TEXT
);

-- Garantia 5: o próprio banco recusa a segunda reserva ativa da mesma área e data.
CREATE UNIQUE INDEX IF NOT EXISTS uma_reserva_ativa_por_area_e_data
    ON reservas (area, data) WHERE cancelada_em IS NULL;

CREATE TABLE IF NOT EXISTS visitantes (
    id          INTEGER PRIMARY KEY,
    apartamento TEXT NOT NULL,
    nome        TEXT NOT NULL,
    nome_chave  TEXT NOT NULL,
    data        TEXT NOT NULL,
    UNIQUE (apartamento, nome_chave, data)
);
"""
SCHEMA_VERSION = 1


class InvalidInput(ValueError):
    """Entrada que não pode ser aceita. A mensagem é segura para o morador."""


@dataclass(frozen=True)
class Area:
    id: str
    name: str
    fee: float

    @property
    def charges_fee(self) -> bool:
        return self.fee > 0


def _slug(text: str) -> str:
    """Compara nomes sem diferenciar acento, maiúscula, espaço ou hífen."""
    unaccented = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", unaccented.lower()).strip("-")


def parse_date(value: str) -> str:
    value = value.strip()
    try:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            raise ValueError
        return date.fromisoformat(value).isoformat()
    except ValueError:
        raise InvalidInput("A data precisa existir e estar no formato AAAA-MM-DD.") from None


def parse_name(value: str) -> str:
    name = " ".join(value.split())
    if not name or len(name) > 120 or not any(char.isalpha() for char in name):
        raise InvalidInput("Informe o nome do visitante.")
    return name


class Condominium:
    def __init__(self, db_path: Path, data_dir: Path):
        self._db_path = db_path
        self._data_dir = data_dir
        self.areas = [Area(a["id"], a["nome"], a["taxa"]) for a in self._read("areas.json")]
        self.apartments = {a["numero"]: a["morador"] for a in self._read("apartamentos.json")}
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._prepare()

    # --- consultas -----------------------------------------------------------

    def area(self, value: str) -> Area:
        key = _slug(value)
        exact = [a for a in self.areas if key in (a.id, _slug(a.name))]
        partial = [a for a in self.areas if key and (key in a.id or a.id in key)]
        matches = exact or partial
        if len(matches) != 1:
            options = ", ".join(a.id for a in self.areas)
            raise InvalidInput(f"Área não encontrada. As áreas são: {options}.")
        return matches[0]

    def is_free(self, area: Area, date: str) -> bool:
        """Só livre ou ocupada. Quem reservou não sai daqui."""
        with self._connection() as connection:
            row = connection.execute(
                "SELECT 1 FROM reservas WHERE area = ? AND data = ? AND cancelada_em IS NULL",
                (area.id, date),
            ).fetchone()
        return row is None

    def reservations(self, apartment: str) -> list[dict]:
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT codigo, area, data FROM reservas"
                " WHERE apartamento = ? AND cancelada_em IS NULL ORDER BY data, area",
                (apartment,),
            ).fetchall()
        return [dict(row) for row in rows]

    def visitors(self, apartment: str) -> list[dict]:
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT nome, data FROM visitantes WHERE apartamento = ? ORDER BY data, nome",
                (apartment,),
            ).fetchall()
        return [dict(row) for row in rows]

    # --- gravações -----------------------------------------------------------

    def reserve(self, apartment: str, area: Area, date: str, operation: str) -> str | None:
        """Grava a reserva e devolve o código, ou None se a data já está ocupada.

        Não há conferência antes: o INSERT é a conferência. Se outra reserva ativa
        existir no instante da gravação, o índice único recusa a linha.
        `operation` identifica a chamada da tool. Repetir a mesma operação devolve
        o código já gravado, sem criar outra reserva.
        """
        with self._transaction() as connection:
            previous = connection.execute(
                "SELECT codigo FROM reservas WHERE operacao = ?", (operation,)
            ).fetchone()
            if previous:
                return previous["codigo"]
            code = self._unused_code(connection)
            inserted = connection.execute(
                "INSERT INTO reservas (codigo, apartamento, area, data, operacao)"
                " VALUES (?, ?, ?, ?, ?)"
                " ON CONFLICT (area, data) WHERE cancelada_em IS NULL DO NOTHING",
                (code, apartment, area.id, date, operation),
            ).rowcount
            return code if inserted else None

    def cancel(self, apartment: str, area: Area, date: str) -> str | None:
        """Cancela a reserva do próprio apartamento. A linha fica, para o código não voltar."""
        with self._transaction() as connection:
            row = connection.execute(
                "UPDATE reservas SET cancelada_em = datetime('now')"
                " WHERE apartamento = ? AND area = ? AND data = ? AND cancelada_em IS NULL"
                " RETURNING codigo",
                (apartment, area.id, date),
            ).fetchone()
            return row["codigo"] if row else None

    def authorize_visitor(self, apartment: str, name: str, date: str) -> bool:
        """Devolve False quando essa pessoa já estava autorizada para o dia."""
        with self._transaction() as connection:
            return bool(
                connection.execute(
                    "INSERT INTO visitantes (apartamento, nome, nome_chave, data)"
                    " VALUES (?, ?, ?, ?) ON CONFLICT DO NOTHING",
                    (apartment, name, name.casefold(), date),
                ).rowcount
            )

    def restore(self) -> None:
        """Volta reservas e visitantes ao conteúdo de `dados/`, numa transação só."""
        with self._transaction() as connection:
            self._load_initial_data(connection)

    # --- apoio ---------------------------------------------------------------

    def _read(self, filename: str) -> list[dict]:
        return json.loads((self._data_dir / filename).read_text(encoding="utf-8"))

    @staticmethod
    def _unused_code(connection: sqlite3.Connection) -> str:
        """Sorteia até achar um código que nunca existiu, nem em reserva cancelada."""
        while True:
            code = f"RSV-{secrets.token_hex(4).upper()}"
            if not connection.execute("SELECT 1 FROM reservas WHERE codigo = ?", (code,)).fetchone():
                return code

    def _prepare(self) -> None:
        with self._connection() as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.executescript(SCHEMA)
        with self._transaction() as connection:
            if connection.execute("PRAGMA user_version").fetchone()[0] < SCHEMA_VERSION:
                self._load_initial_data(connection)
                connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    def _load_initial_data(self, connection: sqlite3.Connection) -> None:
        connection.execute("DELETE FROM reservas")
        connection.execute("DELETE FROM visitantes")
        connection.executemany(
            "INSERT INTO reservas (codigo, apartamento, area, data)"
            " VALUES (:codigo, :apartamento, :area, :data)",
            self._read("reservas.json"),
        )
        connection.executemany(
            "INSERT INTO visitantes (apartamento, nome, nome_chave, data)"
            " VALUES (:apartamento, :nome, :nome_chave, :data)",
            [v | {"nome_chave": v["nome"].casefold()} for v in self._read("visitantes.json")],
        )

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self._db_path, timeout=30, isolation_level=None)
        connection.row_factory = sqlite3.Row
        try:
            yield connection
        finally:
            connection.close()

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        """BEGIN IMMEDIATE pega a trava de escrita já na abertura, e não no meio."""
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                yield connection
            except BaseException:
                connection.execute("ROLLBACK")
                raise
            connection.execute("COMMIT")
