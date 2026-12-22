"""A mesma API, com o modelo simulado: uv run uvicorn tests.fake_server:app"""

from aurora.api import create_api
from tests.fake_model import FakeModel

app = create_api(FakeModel())
