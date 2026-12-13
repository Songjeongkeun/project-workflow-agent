"""Figma 화면을 그림으로 받는다 (읽기 전용 토큰 FIGMA_TOKEN).

사람이 Figma에서 직접 화면을 고쳐도 Orbit 화면에 바로 보이도록, 그림은 파일의 마지막 수정 시각이
바뀔 때만 새로 받는다. 수정이 없으면 받아 둔 그림 주소를 다시 쓴다 (그림 주소는 오래되면 만료되어 날마다 한 번은 새로 받는다).
"""

import logging
from datetime import date
from functools import lru_cache

import httpx

import config

log = logging.getLogger(__name__)


def _headers() -> dict:
    return {"X-Figma-Token": config.FIGMA_TOKEN}


def file_stamp(file_key: str) -> str | None:
    """파일의 마지막 수정 표시 (수정 시각과 버전). 읽지 못하면 None (그러면 하루 단위로만 새로 받는다)."""
    try:
        r = httpx.get(f"https://api.figma.com/v1/files/{file_key}", params={"depth": 1}, headers=_headers(), timeout=20)
        r.raise_for_status()
        body = r.json()
        return f"{body.get('lastModified')}|{body.get('version')}"
    except Exception:
        log.warning("Figma 파일 수정 시각을 읽지 못했습니다: %s", file_key, exc_info=True)
        return None


def image_urls(file_key: str, node_ids: list[str], scale: float = 1) -> dict[str, str]:
    """{프레임 ID: PNG 주소}. 파일이 고쳐졌으면 새로 받고, 아니면 받아 둔 주소를 쓴다.
    scale: 1이면 화면 미리보기용, 2면 깃에 올리는 결과물용(선명하게)."""
    return _image_urls(file_key, tuple(sorted(node_ids)), file_stamp(file_key), date.today(), scale)


@lru_cache(maxsize=64)
def _image_urls(file_key: str, node_ids: tuple[str, ...], stamp: str | None, day: date, scale: float = 1) -> dict[str, str]:
    r = httpx.get(
        f"https://api.figma.com/v1/images/{file_key}",
        params={"ids": ",".join(node_ids), "format": "png", "scale": scale},
        headers=_headers(),
        timeout=60,
    )
    r.raise_for_status()
    return {k: v for k, v in r.json()["images"].items() if v}


def download(url: str) -> bytes:
    """image_urls가 준 PNG 주소에서 그림을 내려받는다."""
    r = httpx.get(url, timeout=60, follow_redirects=True)
    r.raise_for_status()
    return r.content
