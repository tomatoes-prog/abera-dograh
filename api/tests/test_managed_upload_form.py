"""The browser's signed POST form works against the quota proxy, once and bounded."""

from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI, Request, Response

from api.services.abera import storage_upload as service

KEY = "knowledge_base/1/owned/file.txt"


class FakeRedis:
    def __init__(self):
        self.values = {}

    async def set(self, name, value, ex=None, nx=False):
        self.values[name] = value

    async def getdel(self, name):
        return self.values.pop(name, None)


@pytest.fixture
def stored(monkeypatch):
    redis = FakeRedis()
    files = {}

    async def upload(path, key):
        with open(path, "rb") as source:
            files[key] = source.read()
        return True

    monkeypatch.setattr(service, "get_arq_redis", AsyncMock(return_value=redis))
    monkeypatch.setattr(
        service,
        "get_backend_endpoints",
        AsyncMock(return_value=("http://test", "ws://test")),
    )
    monkeypatch.setattr(service.storage_fs, "aupload_file", upload, raising=False)
    return files


@pytest.fixture
async def client():
    app = FastAPI()

    @app.post("/api/v1/s3/managed-upload/{token}")
    async def receive(token: str, request: Request):
        await service.receive_upload(token, request)
        return Response(status_code=204)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as http:
        yield http


async def _form(max_size=8):
    return await service.create_upload_form_grant(KEY, "text/plain", max_size, 900)


def _send(client, form, data, **overrides):
    return client.post(
        form["url"],
        data={**form["fields"], **overrides},
        files={"file": ("file.txt", data, "text/plain")},
    )


async def test_form_stores_the_file_once(client, stored):
    form = await _form()
    assert form["fields"]["policy"] and form["fields"]["key"] == KEY
    assert (await _send(client, form, b"12345678")).status_code == 204
    assert stored == {KEY: b"12345678"}
    assert (await _send(client, form, b"other")).status_code == 410
    assert stored == {KEY: b"12345678"}


@pytest.mark.parametrize(
    "data,overrides,status",
    [
        (b"123456789", {}, 413),
        (b"x" * 100_000, {}, 413),
        (b"", {}, 400),
        (b"1", {"key": "knowledge_base/2/other/file.txt"}, 400),
        (b"1", {"Content-Type": "text/html"}, 400),
        (b"1", {"policy": "forged"}, 400),
        (b"1", {"extra": "field"}, 400),
    ],
)
async def test_form_rejects_oversized_or_altered_uploads(
    client, stored, data, overrides, status
):
    response = await _send(client, await _form(), data, **overrides)
    assert response.status_code == status
    assert stored == {}


async def test_raw_body_is_not_accepted(client, stored):
    form = await _form()
    response = await client.post(
        form["url"], content=b"1", headers={"content-type": "text/plain"}
    )
    assert response.status_code == 400
    assert stored == {}
