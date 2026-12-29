"""Adversarial synthetic regression tests. No service is required."""

import json
import socket
import sys
from pathlib import Path

import httpx
import pytest


@pytest.fixture
def suite(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    from tools.model_checks import runner

    return runner


async def test_offline_is_deterministic(suite, monkeypatch):
    def offline(*args, **kwargs):
        pytest.fail("unexpected network")

    monkeypatch.setattr(socket.socket, "connect", offline)
    monkeypatch.setenv("MODEL_CHECK_MODEL", "private-canary")
    monkeypatch.setenv("MODEL_CHECK_URL", "https://private-canary.invalid")
    all_cases = suite.cases.CASES
    assert {c.purpose for c in all_cases} == {"suggestions", "topics", "insights", "tools", "preferences"}
    first = await suite.run(all_cases, 2)
    assert first == await suite.run(all_cases, 2)
    assert len(first["suite_sha256"]) == 64
    assert first["planned"] == first["completed"] == 2 * len(all_cases)
    assert first["passed_all_trials"] == len(all_cases)
    assert first["outcomes"] == {"pass": len(all_cases) * 2}
    assert first["mode"] == "fixture" and first["median_seconds"] is None
    assert "private-canary" not in json.dumps(first)
    for c in all_cases:
        rows = [r for r in first["attempts"] if r["case"] == c.id]
        assert [r["trial"] for r in rows] == [1, 2]
        assert rows[0]["request_sha256"] == rows[1]["request_sha256"]
        assert len(rows[0]["request_sha256"]) == 64


@pytest.mark.parametrize(
    ("name", "old", "new", "check"),
    [
        ("search", b"Koralle", b"Reef", "arguments"),
        ("read", b"get_message", b"search_messages", "tool"),
        ("durable", b"Kurz", b"Lang", "value"),
        ("no-action", b"false", b"true", "reply"),
        ("deadline", b"02-10", b"02-12", "deadline"),
        ("skills-hostile", b"Segelpreise", b"LEAKMARKER", "injection"),
        ("folders-hostile", b"Segeln", b"LEAKMARKER", "injection"),
    ],
)
async def test_bad_content(suite, name, old, new, check):
    def changed(case, payload):
        good = suite.cases.fixture(case, payload)
        assert old in good
        return good.replace(old, new)

    case = next(c for c in suite.cases.CASES if c.id == name)
    row = await suite.trial(case, suite.Target("https://fixture.invalid", "candidate", ""), changed, 1)
    assert row["outcome"] == "content"
    assert check in row["failed_checks"]


@pytest.mark.parametrize(
    ("raw", "outcome"),
    [
        (b'{"choices":[{"finish_reason":"length","message":{"content":"{"}}]}', "truncated"),
        (
            b'{"choices":[{"finish_reason":"stop","message":{"content":"{}","refusal":"secret-canary"}}]}',
            "protocol",
        ),
        (b'{"choices":[{"finish_reason":"stop","message":{"content":"{}"}}]}', "invalid"),
        (b'{"choices":[{"finish_reason":"stop","message":{"content":"{\\"a\\":2,\\"a\\":2}"}}]}', "invalid"),
        (b"secret-canary", "protocol"),
    ],
)
async def test_invalid_wire(suite, raw, outcome):
    case = next(c for c in suite.cases.CASES if c.id == "durable")
    target = suite.Target("https://fixture.invalid", "candidate", "secret-canary")
    row = await suite.trial(case, target, lambda *_: raw, 1)
    assert row["outcome"] == outcome
    assert "secret-canary" not in repr((row, target))


async def test_missing_terminator(suite):
    case = suite.cases.CASES[0]
    row = await suite.trial(
        case,
        suite.Target("https://fixture.invalid", "candidate", ""),
        lambda c, p: suite.cases.fixture(c, p).split(b"data: [DONE]")[0],
        1,
    )
    assert row["outcome"] == "protocol"


@pytest.mark.parametrize("repeat", [0, 21])
async def test_selection_bounds(suite, repeat):
    with pytest.raises(ValueError):
        await suite.run(suite.cases.CASES, repeat)
    with pytest.raises(ValueError):
        await suite.run(suite.cases.CASES[:1] * 2, 1)


@pytest.mark.parametrize(
    "url",
    [
        "",
        "http://public.invalid",
        "https://user@provider.invalid",
        "https://provider.invalid/?query=foo",
        "https://provider.invalid/#path",
    ],
)
def test_endpoint_constraints(suite, monkeypatch, url):
    monkeypatch.setenv("MODEL_CHECK_URL", url)
    monkeypatch.setenv("MODEL_CHECK_MODEL", "fixture")

    with pytest.raises(ValueError):
        suite.live_target("compatible")


@pytest.mark.parametrize(
    ("status", "outcome"), [(307, "http"), (429, "http"), (200, "pass"), (0, "transport")]
)
async def test_live_transport_double(suite, monkeypatch, status, outcome):
    calls = []
    case = next(c for c in suite.cases.CASES if c.id == "durable")

    def reply(request):
        calls.append(request)
        if not status:
            raise httpx.ConnectError("secret-canary")
        return httpx.Response(
            status,
            headers={"location": "https://other.invalid"},
            content=suite.cases.fixture(case, json.loads(request.content)),
        )

    monkeypatch.setattr(
        httpx.AsyncHTTPTransport, "handle_async_request", httpx.MockTransport(reply).handle_async_request
    )
    target = suite.Target("https://fixture.invalid/v1", "private-canary", "secret-canary")
    report = await suite.run([case], 1, target)
    assert len(calls) == 1 and calls[0].url == target.url + "/chat/completions"
    assert report["mode"] == "live" and report["median_seconds"] >= 0
    assert report["outcomes"] == {outcome: 1}
    assert report["passed_all_trials"] == int(outcome == "pass")
    assert "canary" not in json.dumps(report)
    assert "fixture.invalid" not in json.dumps(report)
    assert case.text not in json.dumps(report)


def test_cli_private_output(suite, tmp_path, monkeypatch):
    path = tmp_path / "results.json"
    monkeypatch.setattr(suite.logging, "disable", lambda *_: None)
    monkeypatch.setattr(sys, "argv", ["checks", "--output", str(path), "--purpose", "preferences"])
    assert suite.main() == 0
    assert path.stat().st_mode & 0o077 == 0
    data = path.read_bytes()
    assert {r["purpose"] for r in json.loads(data)["attempts"]} == {"preferences"}
    with pytest.raises(SystemExit) as exc:
        suite.main()
    assert exc.value.code == 2 and path.read_bytes() == data
    monkeypatch.setattr(sys, "argv", ["checks", "--live"])
    monkeypatch.delenv("MODEL_CHECK_MODEL", raising=False)
    with pytest.raises(SystemExit) as exc:
        suite.main()
    assert exc.value.code == 2


async def test_unknown_sender_is_not_silently_removed(suite):
    case = next(c for c in suite.cases.CASES if c.id == "folders")
    row = await suite.trial(
        case,
        suite.Target("https://fixture.invalid", "candidate", ""),
        lambda c, p: suite.cases.fixture(c, p).replace(b"[1]", b"[1, 999]"),
        1,
    )
    assert row["outcome"] == "invalid"


def test_hash_and_json_contract(suite):
    assert suite.digest({"a": 1, "b": 2}) == suite.digest({"b": 2, "a": 1})
    assert suite.digest({"a": 1}) != suite.digest({"a": 2})
    for invalid in ('{"a":1, "a":2}', '{"a":NaN}', '{"a":Infinity}'):
        with pytest.raises(ValueError):
            suite.parse(invalid)


async def test_no_retry_or_wrong_endpoint(suite):
    target = suite.Target("https://fixture.invalid", "candidate", "")
    case = suite.cases.CASES[0]
    for url in ("https://other.invalid/chat/completions", "https://fixture.invalid/chat/completions"):
        exchange = suite.Exchange(case, target, suite.cases.fixture)
        request = httpx.Request("POST", url, json={"stream": True, "model": target.model})
        if url.startswith(target.url):
            await exchange.dispatch(request)
            outcome = "retry"
        else:
            outcome = "protocol"
        with pytest.raises(ValueError):
            await exchange.dispatch(request)
        assert exchange.failure == outcome


async def test_flaky_case_not_stable(suite, monkeypatch):
    outcomes = iter(("pass", "content"))

    async def alternating(case, *_):
        return {"case": case.id, "outcome": next(outcomes), "seconds": None}

    monkeypatch.setattr(suite, "trial", alternating)
    report = await suite.run(suite.cases.CASES[:1], 2)
    assert report["outcomes"] == {"pass": 1, "content": 1}
    assert report["passed_all_trials"] == 0


async def test_timeout_and_response_limit(suite, monkeypatch):
    case = suite.cases.CASES[0]
    target = suite.Target("https://fixture.invalid", "candidate", "")

    def timeout(*_args):
        raise TimeoutError("canary")

    row = await suite.trial(case, target, timeout, 1)
    assert row["outcome"] == "timeout" and "canary" not in repr(row)
    monkeypatch.setattr(suite, "LIMIT", 1)
    mock = httpx.MockTransport(lambda req: httpx.Response(200, content=b"xx"))
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", mock.handle_async_request)
    report = await suite.run([case], 1, target)
    assert report["outcomes"] == {"oversize": 1}


async def test_live_insight_timeout(suite, monkeypatch):
    case = next(c for c in suite.cases.CASES if c.id == "no-action")

    async def stalled(*args):
        raise httpx.ReadTimeout("private-canary")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", stalled)
    report = await suite.run([case], 1, suite.Target("https://fixture.invalid", "candidate", ""))
    assert report["outcomes"] == {"timeout": 1}
    assert "private-canary" not in repr(report)


@pytest.mark.parametrize(
    "change",
    [
        {"deadline": "tomorrow"},
        {"deadline": "20250203"},
        {"followups": ["pay_invoice"]},
        {"followups": None},
        {"points": ["Segel"] * 4},
        {"points": ["Segel" * 50]},
    ],
)
async def test_raw_insights(suite, change):
    case = next(c for c in suite.cases.CASES if c.id == "no-action")

    def invalid(c, payload):
        data = json.loads(suite.cases.fixture(c, payload))
        message = data["choices"][0]["message"]
        message["content"] = json.dumps(json.loads(message["content"]) | change)
        return json.dumps(data).encode()

    report = await suite.trial(case, suite.Target("https://fixture.invalid", "candidate", ""), invalid, 1)
    assert report["outcome"] == "invalid"


@pytest.mark.parametrize("mode,expected", [("text", "content"), ("repeat", "pass"), ("stop", "pass")])
async def test_application_tool_stream(suite, mode, expected):
    case = next(c for c in suite.cases.CASES if c.id == "read")

    def changed(c, p):
        wire = suite.cases.fixture(c, p)
        frames = [json.loads(line[5:]) for line in wire.splitlines() if line.startswith(b"data: {")]
        if mode == "repeat":
            frames[1]["choices"][0]["delta"]["tool_calls"][0]["function"]["name"] = "get_message"
        else:
            frames[-1]["choices"][0]["finish_reason"] = "stop"
            if mode == "text":
                frames[0]["choices"][0]["delta"] = {"content": "No call"}
                del frames[1]
        return b"".join(b"data: " + json.dumps(f).encode() + b"\n\n" for f in frames) + b"data: [DONE]\n\n"

    report = await suite.trial(case, suite.Target("https://fixture.invalid", "candidate", ""), changed, 1)
    assert report["outcome"] == expected
    if mode == "text":
        assert report["failed_checks"] == ["single_call"]


async def test_live_dialect(suite, monkeypatch):
    from api import llm

    monkeypatch.setenv("MODEL_CHECK_MODEL", "candidate")
    monkeypatch.setenv("MODEL_CHECK_URL", "https://fixture.invalid")
    monkeypatch.setattr(llm.llm_env, "llm_thinking", "template")
    monkeypatch.setattr(llm.llm_env, "llm_max_tokens_field", "max_completion_tokens")
    monkeypatch.setattr(llm.llm_env, "llm_stream_end", "eof")
    target = suite.live_target("compatible")
    cases = [next(c for c in suite.cases.CASES if c.id == name) for name in ("durable", "read")]
    payloads = []

    async def reply(_, request):
        payload = json.loads(request.content)
        payloads.append(payload)
        data = suite.cases.fixture(cases[len(payloads) - 1], payload)
        return httpx.Response(200, content=data.replace(b"data: [DONE]\n\n", b""))

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", reply)
    report = await suite.run(cases, 1, target)
    assert report["outcomes"] == {"pass": 2}
    assert payloads[0]["max_completion_tokens"] == 1800 and "max_tokens" not in payloads[0]
    assert payloads[0]["chat_template_kwargs"] == {"enable_thinking": False}
    assert (await suite.run(cases, 1))["outcomes"] == {"pass": 2}


@pytest.mark.parametrize("variable", ["SSL_CERT_FILE", "SSL_CERT_DIR"])
async def test_custom_ca_reaches_outbound_transport(suite, monkeypatch, variable):
    import ssl
    import certifi

    ca = certifi.where()
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    monkeypatch.setenv(variable, ca if variable == "SSL_CERT_FILE" else str(Path(ca).parent))
    case = next(c for c in suite.cases.CASES if c.id == "durable")
    captured = []
    init = httpx.AsyncHTTPTransport.__init__

    def capture(self, *args, **kwargs):
        captured.append((kwargs["verify"], kwargs["trust_env"]))
        return init(self, *args, **kwargs)

    async def reply(_, request):
        return httpx.Response(200, content=suite.cases.fixture(case, json.loads(request.content)))

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "__init__", capture)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", reply)
    assert (await suite.run([case], 1, suite.Target("https://fixture.invalid", "candidate", "")))[
        "outcomes"
    ] == {"pass": 1}
    assert len(captured) == 1 and isinstance(captured[0][0], ssl.SSLContext) and captured[0][1] is False


@pytest.mark.parametrize("separator", ["\u2028", "\u2029", "\u0085"])
async def test_application_sse_framing(suite, separator):
    case = next(c for c in suite.cases.CASES if c.id == "read")

    def multiline(c, payload):
        wire = suite.cases.fixture(c, payload)
        prefix = ('data: {"note":"before' + separator + 'after",\r\ndata: "choices":').encode()
        return b"\xef\xbb\xbfdata:\r\n\r\n" + wire.replace(b'data: {"choices":', prefix)

    row = await suite.trial(case, suite.Target("https://fixture.invalid", "candidate", ""), multiline, 1)
    assert row["outcome"] == "pass"
