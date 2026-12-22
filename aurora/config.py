"""Caminhos e variáveis de ambiente."""

import os
from pathlib import Path

from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT_DIR / "dados"

load_dotenv(ROOT_DIR / ".env")

# Variável vazia conta como ausente: o .env.example traz só os nomes.
STATE_DIR = Path(os.getenv("STATE_DIR") or ROOT_DIR / "var")
DEFAULT_MODEL = "gemini-3.5-flash-lite"
MAIN_MODEL = os.getenv("MAIN_MODEL") or DEFAULT_MODEL
SPECIALIST_MODEL = os.getenv("SPECIALIST_MODEL") or DEFAULT_MODEL


def condominium_db() -> Path:
    return STATE_DIR / "condominio.db"


def sessions_db() -> Path:
    return STATE_DIR / "sessoes.db"
