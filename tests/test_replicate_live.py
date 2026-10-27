"""Opt-in live check of the Replicate provider: ONE FLUX schnell image (about $0.003).

Excluded by default (pyproject addopts). Run: uv run pytest -m live tests/test_replicate_live.py
Needs VS_REPLICATE_API_TOKEN (environment or .env).
"""

import pytest
from PIL import Image

from video_studio.config import Settings
from video_studio.providers.budget import CostBudget
from video_studio.providers.replicate import ReplicateClient, ReplicateImageProvider

pytestmark = pytest.mark.live


def test_live_one_flux_schnell_image(tmp_path):
    settings = Settings()
    if not settings.replicate_api_token:
        pytest.skip("VS_REPLICATE_API_TOKEN is not set")
    budget = CostBudget(0.01)
    with ReplicateClient(settings.replicate_api_token, timeout_s=120) as client:
        provider = ReplicateImageProvider(
            client, budget, settings.replicate_image_model, settings.replicate_image_price_usd
        )
        result = provider.fetch("a lighthouse on a cliff at dawn", 0, tmp_path, 1080, 1920)
    with Image.open(result.path) as im:
        width, height = im.size
    assert height > width and abs(height / width - 16 / 9) < 0.05
    assert budget.spent_usd == pytest.approx(settings.replicate_image_price_usd)
    print(f"replicate live image: {result.path.name} {width}x{height} cost ${budget.spent_usd:.4f}")
