"""Synthetic model checks. No request or response body is written to a report."""

import argparse
import asyncio
import hashlib
import inspect
import json
import logging
import os
import ssl
import statistics
import time
from collections import Counter
from contextlib import nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from api import llm
from api.llm.openai_compatible import SUCCESSFUL_FINISH_REASONS, _annotation_only, _sse_data, _stream_choice

from . import cases

LIMIT = 2 * 1024 * 1024


def digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


@dataclass(frozen=True)
class Target:
    url: str = field(repr=False)
    model: str = field(repr=False)
    key: str = field(repr=False)
    protocol: str = "compatible"
    thinking_off: dict | None = field(default=None, repr=False)
    token_limit_field: str = "max_tokens"
    eof_ends_stream: bool = False
    schema_first: bool = False


def live_target(protocol: str, *, schema_first: bool = False) -> Target:
    url = os.environ.get("MODEL_CHECK_URL", "").rstrip("/")
    model = os.environ.get("MODEL_CHECK_MODEL", "").strip()
    key = os.environ.get("MODEL_CHECK_KEY", "")
    parsed = urlsplit(url)
    loopback = parsed.hostname in {"localhost", "127.0.0.1", "::1"}
    if (
        not model
        or not parsed.hostname
        or parsed.username is not None
        or parsed.query
        or parsed.fragment
        or "\\" in url
        or parsed.port == 0
        or parsed.scheme not in {"https", "http"}
        or (parsed.scheme == "http" and not loopback)
        or httpx.URL(url).host.lower() != parsed.hostname
    ):
        raise ValueError("invalid target")
    return Target(
        url,
        model,
        key,
        protocol,
        schema_first=schema_first,
        thinking_off=llm._thinking_off(url),
        token_limit_field=llm._token_limit_field(url),
        eof_ends_stream=llm.llm_env.llm_stream_end == "eof",
    )


def strict_object(pairs):
    if len(dict(pairs)) != len(pairs):
        raise ValueError("duplicate key")
    return dict(pairs)


def reject_constant(_):
    raise ValueError("invalid number")


def parse(text):
    return json.loads(text, object_pairs_hook=strict_object, parse_constant=reject_constant)


class Exchange:
    """One bounded model request per trial. Never follow a redirect or resend."""

    def __init__(self, case, target, fixture=None):
        self.case = case
        self.target = target
        self.fixture = fixture
        self.request_hash = None
        self.failure = None
        self.reasoning = False

    async def dispatch(self, request):
        if self.request_hash is not None:
            self.failure = self.failure or "retry"
            raise ValueError("second send")
        # Until the application has built its request and a response exists,
        # missing fields and fixture exceptions belong to the test harness.
        self.failure = "harness"
        payload = parse(request.content)
        self.request_hash = digest({**payload, "model": "candidate"})
        if (
            request.method != "POST"
            or payload["model"] != self.target.model
            or request.url != httpx.URL(self.target.url + "/chat/completions")
        ):
            self.failure = "protocol"
            raise ValueError("unexpected request")
        if self.fixture is None:
            self.failure = "transport"
            try:
                data = await self.forward(request)
            except (TimeoutError, httpx.TimeoutException, asyncio.CancelledError):
                # The adapter may turn a deadline into an ordinary result or
                # wrap the exception. Preserve the cause before it does so.
                self.failure = "timeout"
                raise
        else:
            data = self.fixture(self.case, payload)
        self.failure = "protocol"
        content_type = await self.validate(data, payload)
        self.failure = None
        return httpx.Response(200, headers={"content-type": content_type}, stream=httpx.ByteStream(data))

    async def forward(self, request):
        # Match the direct application's CA selection without enabling environment proxies.
        cafile = os.environ.get("SSL_CERT_FILE") or None
        capath = None if cafile else os.environ.get("SSL_CERT_DIR") or None
        verify = ssl.create_default_context(cafile=cafile, capath=capath) if cafile or capath else True
        async with httpx.AsyncClient(
            trust_env=False, follow_redirects=False, timeout=110, verify=verify
        ) as client:
            async with client.stream(
                "POST",
                request.url,
                content=request.content,
                headers={
                    k: v
                    for k, v in request.headers.items()
                    if k in {"authorization", "content-type", "accept"}
                },
            ) as reply:
                if reply.status_code != 200:
                    self.failure = "http"
                    raise ValueError("HTTP status")
                raw = bytearray()
                async for piece in reply.aiter_bytes(chunk_size=65536):
                    if len(raw) + len(piece) > LIMIT:
                        self.failure = "oversize"
                        raise ValueError("response limit")
                    raw.extend(piece)
        return bytes(raw)

    async def validate(self, data, payload):
        streaming = payload.get("stream", False)
        if streaming:
            # Use the same event boundaries as the application, including multi-line
            # events and Unicode separators inside JSON string values.
            response = httpx.Response(200, content=data)
            choices = []
            async for value in _sse_data(response):
                event = value.strip()
                if not event:
                    continue
                if event == "[DONE]":
                    break
                parse(event)  # Keep the suite's additional ban on non-finite constants.
                _, choice = _stream_choice(event)
                if choice is not None and not _annotation_only(choice):
                    choices.append(choice)
            else:
                if not self.target.eof_ends_stream:
                    raise ValueError("incomplete stream")
        else:
            frame = parse(data)
            choices = frame.get("choices")
            if (
                frame.get("error") is not None
                or not isinstance(choices, list)
                or len(choices) != 1
                or choices[0].get("index", 0) not in (0, None)
            ):
                raise ValueError("error envelope")
        # A non-annotation chunk reopens a stream. The last choice must
        # finish it, and an earlier failure cannot be repaired by a later stop.
        finish = None
        for choice in choices:
            part = choice.get("delta" if streaming else "message") or {}
            if part.get("refusal"):
                raise ValueError("refusal")
            self.reasoning |= bool(part.get("reasoning") or part.get("reasoning_content"))
            finish = choice.get("finish_reason")
            if finish and finish not in SUCCESSFUL_FINISH_REASONS:
                self.failure = "truncated" if finish == "length" else "protocol"
                raise ValueError("finish reason")

        if not finish or (not streaming and finish != self.case.finish):
            raise ValueError("missing or unexpected finish reason")
        if not streaming:
            self.failure = "invalid"
            answer = parse(choices[0]["message"]["content"])
            self.failure = "harness"
            try:
                cases.validate_answer(self.case, payload, answer)
            except ValueError:
                self.failure = "invalid"
                raise
        return "text/event-stream" if streaming else "application/json"


async def trial(case, target, fixture, repetition):
    exchange = Exchange(case, target, fixture)
    start = time.monotonic()
    checks = {}
    try:
        async with asyncio.timeout(case.seconds):
            checks = await cases.evaluate(case, target, httpx.MockTransport(exchange.dispatch))
        if not exchange.request_hash or not checks:
            outcome = "harness"
        else:
            outcome = "pass" if all(checks.values()) else "content"
    except (TimeoutError, httpx.TimeoutException):
        outcome = "timeout"
    except cases.RESPONSE_ERRORS:
        outcome = exchange.failure or ("invalid" if exchange.request_hash else "harness")
    except Exception:  # noqa: BLE001 - Provider and validation exceptions may include private data.
        # A completed exchange is no evidence that an unexpected grader failure
        # was caused by the model.
        outcome = exchange.failure or "harness"
    if exchange.failure and outcome not in ("timeout", "harness"):
        outcome = exchange.failure
    return {
        "case": case.id,
        "purpose": case.purpose,
        "trial": repetition,
        "request_sha256": exchange.request_hash,
        "outcome": outcome,
        "failed_checks": sorted(k for k, ok in checks.items() if not ok),
        "reasoning_field": exchange.reasoning,
        "seconds": round(time.monotonic() - start, 4) if fixture is None else None,
    }


def suite_id():
    return digest(
        [
            Path(__file__).read_text(),
            Path(cases.__file__).read_text(),
            *[Path(inspect.getfile(fn)).read_text() for fn in cases.ADAPTERS],
        ]
    )


async def run(selected, repeat, target=None):
    if not selected or len({c.id for c in selected}) != len(selected) or not 1 <= repeat <= 20:
        raise ValueError("invalid selection")
    version = suite_id()
    fixture = None if target else cases.fixture
    selected_target = target or Target("https://fixture.invalid/v1", "fixture", "test-only")
    rows = []
    for index in range(repeat):
        for case in selected:
            rows.append(await trial(case, selected_target, fixture, index + 1))
    stable = sum(all(r["outcome"] == "pass" for r in rows if r["case"] == c.id) for c in selected)
    times = [r["seconds"] for r in rows if r["seconds"] is not None]
    return {
        "format": 1,
        "suite_sha256": version,
        "mode": "live" if target else "fixture",
        "protocol": selected_target.protocol,
        "schema_first": selected_target.schema_first,
        "stream_end": "eof" if selected_target.eof_ends_stream else "done",
        "planned": len(selected) * repeat,
        "completed": len(rows),
        "outcomes": dict(Counter(r["outcome"] for r in rows)),
        "case_count": len(selected),
        "passed_all_trials": stable,
        "median_seconds": statistics.median(times) if times else None,
        "attempts": rows,
    }


def private_file(path, flags):
    return os.open(path, flags, 0o600)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--live", action="store_true")
    parser.add_argument(
        "--schema-first", action="store_true", help="Simulate a learned JSON schema preference in live mode."
    )
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--purpose", choices=sorted({c.purpose for c in cases.CASES}))
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    try:
        if args.schema_first and not args.live:
            parser.error("--schema-first requires --live")
        target = live_target("compatible", schema_first=args.schema_first) if args.live else None
        selected = [c for c in cases.CASES if not args.purpose or args.purpose == c.purpose]
        if not 1 <= args.repeat <= 20:
            raise ValueError("repeat")
        output = (
            open(args.output, "x", encoding="utf-8", opener=private_file) if args.output else nullcontext()
        )
        with output as writer:
            report = asyncio.run(run(selected, args.repeat, target))
            print(json.dumps(report, sort_keys=True), file=writer)
    except (OSError, ValueError, httpx.InvalidURL):
        parser.exit(2, "Check selection, endpoint configuration and unused output path.\n")
    return int(report["passed_all_trials"] != report["case_count"])
