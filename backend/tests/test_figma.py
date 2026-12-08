"""Figma 그림: 사람이 Figma에서 고치면 새 그림을 받고, 고치지 않았으면 받아 둔 그림을 다시 쓴다."""

import httpx
import pytest

from integrations import figma


class FakeFigma:
    """api.figma.com 대신. 파일 수정 시각(last_modified)을 바꾸면 '사람이 고친 것'이다."""

    def __init__(self):
        self.last_modified = "2026-12-08T01:00:00Z"
        self.file_fails = False
        self.image_calls = 0

    def get(self, url, params=None, headers=None, timeout=None):
        request = httpx.Request("GET", url)
        if "/v1/files/" in url:
            if self.file_fails:
                return httpx.Response(500, request=request)
            return httpx.Response(200, json={"lastModified": self.last_modified, "version": "1"}, request=request)
        self.image_calls += 1
        images = {n: f"https://img/{n}/{self.image_calls}.png" for n in params["ids"].split(",")}
        return httpx.Response(200, json={"images": images}, request=request)


@pytest.fixture
def fake(monkeypatch):
    f = FakeFigma()
    monkeypatch.setattr(figma.httpx, "get", f.get)
    figma._image_urls.cache_clear()
    yield f
    figma._image_urls.cache_clear()


def test_new_picture_only_after_figma_is_edited(fake):
    first = figma.image_urls("KEY", ["1:2", "1:3"])
    assert first == {"1:2": "https://img/1:2/1.png", "1:3": "https://img/1:3/1.png"}

    # 고치지 않았으면 Figma에 그림을 다시 묻지 않는다
    assert figma.image_urls("KEY", ["1:3", "1:2"]) == first
    assert fake.image_calls == 1

    # 사람이 Figma에서 고치면 새 그림을 받는다
    fake.last_modified = "2026-12-08T02:30:00Z"
    assert figma.image_urls("KEY", ["1:2", "1:3"])["1:2"] == "https://img/1:2/2.png"
    assert fake.image_calls == 2


def test_falls_back_to_daily_cache_when_file_info_fails(fake):
    figma.image_urls("KEY", ["1:2"])
    fake.file_fails = True
    # 수정 시각을 못 읽으면 '오늘 받은 것'으로만 저장한다. 처음 한 번은 새로 받고, 그 뒤로는 그날 내내 그것을 쓴다
    figma.image_urls("KEY", ["1:2"])
    figma.image_urls("KEY", ["1:2"])
    assert fake.image_calls == 2
