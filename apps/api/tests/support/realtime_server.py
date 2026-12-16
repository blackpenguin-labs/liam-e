"""A fake ``/v1/realtime?intent=transcription`` server in the shape of llama.cpp's ``llama-server``.

It runs on loopback in its own threads and recognizes nothing: each connection that receives audio
answers with the next text in ``turns``. Like the real server it holds the last word back and moves
it to the next item at a plain commit; only ``"final": true`` releases it, sends ``completed`` and
closes the connection.

``finals`` replaces the text of ``completed`` per turn; the held-back word then comes only there.
``handshake_seconds`` and ``fault`` may change while the server runs and count for later connections.
"""

import base64
import json
import logging
from socket import SHUT_RDWR
from threading import Event, Thread
import time
from urllib.parse import parse_qs, urlsplit

from websockets.exceptions import ConnectionClosed
from websockets.sync.server import serve

DELTA = "conversation.item.input_audio_transcription.delta"
COMPLETED = "conversation.item.input_audio_transcription.completed"
MARKER = "synthetic-server-detail"


class RealtimeServer:
    def __init__(
        self, turns: list[str] | None = None, *, fault: str | None = None, finals: list[str] | None = None,
    ) -> None:
        self.turns = list(turns or [])
        self.finals = finals
        self.handshake_seconds = 0.0
        self._stopped = Event()
        self.fault = fault
        self.queries: list[dict] = []
        self.headers: list[dict[str, str]] = []
        self.sessions: list[dict] = []
        # The audio of every connection that received some, and the commits it got.
        self.audio: list[bytes] = []
        self.commits: list[list[dict]] = []
        # Its own log would hide what the app logs about the same frames.
        quiet = logging.Logger("realtime-server", logging.CRITICAL + 1)
        self._server = serve(self._handle, "127.0.0.1", 0, logger=quiet)
        self.url = f"http://127.0.0.1:{self._server.socket.getsockname()[1]}/v1"

    def __enter__(self):
        Thread(target=self._server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *_):
        self._stopped.set()
        self._server.shutdown()

    def _handle(self, socket) -> None:
        try:
            self._session(socket)
        except ConnectionClosed:
            pass

    def _session(self, socket) -> None:
        def send(kind: str, **values) -> None:
            socket.send(json.dumps({"type": kind, "event_id": "event", **values}))

        self.queries.append(parse_qs(urlsplit(socket.request.path).query))
        self.headers.append(dict(socket.request.headers.raw_items()))
        if self.fault == "refused":
            send("error", error={"type": "invalid_request_error", "message": MARKER})
            return
        session = {"object": "realtime.transcription_session", "audio": {"input": {"format": {"type": "audio/pcm", "rate": 16000}}}}
        time.sleep(self.handshake_seconds)
        send("session.created", session=session)
        index, held = None, ""
        for raw in socket:
            event = json.loads(raw)
            if event["type"] == "session.update":
                self.sessions.append(event["session"])
                session["audio"]["input"]["format"]["rate"] = event["session"]["audio"]["input"]["format"]["rate"]
                send("session.updated", session=session)
            elif event["type"] == "input_audio_buffer.append":
                if index is None:
                    index = len(self.audio)
                    self.audio.append(b"")
                    self.commits.append([])
                    if self.fault == "error":
                        send("error", error={"type": "server_error", "message": MARKER})
                    elif self.fault == "dropped":
                        socket.socket.shutdown(SHUT_RDWR)  # no closing handshake
                        return
                    elif self.fault == "stops_reading":
                        self._stopped.wait(60)
                        socket.socket.shutdown(SHUT_RDWR)
                        return
                    elif self.fault == "not_json":
                        socket.send(MARKER + " {")
                    elif self.fault == "untyped":
                        socket.send(json.dumps({"delta": MARKER}))
                    elif self.fault == "bad_delta":
                        send(DELTA, item_id="item", delta=5)
                    elif self.fault == "early_completed":
                        send(COMPLETED, item_id="item", transcript=MARKER)
                    else:
                        words, _, held = self.turns[index].rpartition(" ")
                        send("input_audio_buffer.speech_started", item_id="item")
                        for word in words.split():
                            send(DELTA, item_id="item", delta=" " + word)
                self.audio[index] += base64.b64decode(event["audio"], validate=True)
            elif event["type"] == "input_audio_buffer.commit":
                if index is None:
                    send("error", error={"type": "invalid_request_error", "message": MARKER})
                    return
                self.commits[index].append(event)
                if event.get("final") is not True:
                    continue
                if self.fault == "silent_end":
                    continue
                if self.finals is None:
                    send(DELTA, item_id="item", delta=" " + held)
                final = " " + self.turns[index] if self.finals is None else self.finals[index]
                send(COMPLETED, item_id="item", transcript=final)
                return
