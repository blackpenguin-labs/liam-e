"""The API compresses larger text answers and leaves streams alone."""

from api.main import create_app
from fastapi.testclient import TestClient
from starlette.responses import JSONResponse, StreamingResponse

LARGE = "mail " * 2000


def client() -> TestClient:
    app = create_app()

    async def large() -> JSONResponse:
        return JSONResponse({"text": LARGE})

    async def small() -> JSONResponse:
        return JSONResponse({"text": "ok"})

    def stream(media_type: str):
        async def endpoint() -> StreamingResponse:
            return StreamingResponse(iter([LARGE, LARGE]), media_type=media_type)

        return endpoint

    app.add_api_route("/api/test-large", large)
    app.add_api_route("/api/test-small", small)
    app.add_api_route("/api/test-events", stream("text/event-stream"))
    app.add_api_route("/api/test-audio", stream("application/octet-stream"))
    return TestClient(app)


def encoding(path: str, accept: str = "gzip") -> str | None:
    return client().get(path, headers={"Accept-Encoding": accept}).headers.get("content-encoding")


def test_large_json_is_compressed_when_accepted() -> None:
    response = client().get("/api/test-large", headers={"Accept-Encoding": "gzip"})
    assert response.headers["content-encoding"] == "gzip"
    assert response.json() == {"text": LARGE}


def test_plain_without_accept_encoding_and_for_small_answers() -> None:
    assert encoding("/api/test-large", "identity") is None
    assert encoding("/api/test-small") is None


def test_streams_are_not_compressed() -> None:
    assert encoding("/api/test-events") is None
    assert encoding("/api/test-audio") is None
