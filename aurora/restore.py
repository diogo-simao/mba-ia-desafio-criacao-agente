"""Volta o condomínio ao estado de `dados/` e apaga as sessões.

Uso: uv run python -m aurora.restore
"""

import sqlite3
from contextlib import closing

from aurora import config
from aurora.condominium import Condominium


def delete_sessions() -> None:
    """As sessões falam de reservas que deixam de existir, então saem junto."""
    if not config.sessions_db().exists():
        return
    with closing(sqlite3.connect(config.sessions_db(), timeout=30)) as connection, connection:
        tables = {t for (t,) in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for table in ("events", "sessions"):
            if table in tables:
                connection.execute(f"DELETE FROM {table}")


def main() -> None:
    Condominium(config.condominium_db(), config.DATA_DIR).restore()
    delete_sessions()
    print("Reservas e visitantes restaurados a partir de dados/. Sessões apagadas.")


if __name__ == "__main__":
    main()
