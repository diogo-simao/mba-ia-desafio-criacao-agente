"""Divide o regulamento em capítulos, para ler só o que a pergunta pede."""

import re
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Chapter:
    number: int
    title: str
    text: str


def load_chapters(path: Path) -> dict[int, Chapter]:
    blocks = re.split(r"(?m)^## ", path.read_text(encoding="utf-8"))[1:]
    chapters = {}
    for number, block in enumerate(blocks, start=1):
        title, text = block.split("\n", 1)
        chapters[number] = Chapter(number, title.split(": ", 1)[-1].strip(), text.strip())
    return chapters
