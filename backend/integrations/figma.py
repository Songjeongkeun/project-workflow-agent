"""Figma 화면을 그림으로 받는다 (읽기 전용 토큰 FIGMA_TOKEN)."""

from datetime import date
from functools import lru_cache

import httpx

import config


def image_urls(file_key: str, node_ids: list[str]) -> dict[str, str]:
    """{프레임 ID: PNG 주소}. 같은 화면은 하루에 한 번만 Figma에 묻는다."""
    return _image_urls(file_key, tuple(sorted(node_ids)), date.today())


@lru_cache(maxsize=32)
def _image_urls(file_key: str, node_ids: tuple[str, ...], day: date) -> dict[str, str]:
    r = httpx.get(
        f"https://api.figma.com/v1/images/{file_key}",
        params={"ids": ",".join(node_ids), "format": "png", "scale": 1},
        headers={"X-Figma-Token": config.FIGMA_TOKEN},
        timeout=60,
    )
    r.raise_for_status()
    return {k: v for k, v in r.json()["images"].items() if v}
