"""Stop saves what was written at once, not when the garbage collector gets round to it."""

import anyio
import pytest

from sbpeye.api.chat import ClosingStreamingResponse


def _stream(closed, chunks=1000):
    try:
        for index in range(chunks):
            yield f"{index}\n"
    finally:
        closed.append(True)


def _serve(response, *, spec_version, stop_after):
    """Run a response whose reader leaves after `stop_after` chunks."""
    async def run():
        gone = anyio.Event()
        sent = []

        async def receive():
            await gone.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            sent.append(message)
            if len(sent) > stop_after:
                gone.set()
                if spec_version == "2.4":
                    raise OSError("the reader left")
                await anyio.sleep(5)  # A blocked socket: the generator is waiting, not running.

        scope = {"type": "http", "asgi": {"spec_version": spec_version}}
        with anyio.fail_after(3):
            await response(scope, receive, send)

    anyio.run(run)


@pytest.mark.parametrize("spec_version", ["2.3", "2.4"])
def test_a_reader_who_leaves_closes_the_generator_before_the_response_ends(spec_version):
    closed = []
    # Held here, so nothing but an explicit close can end it.
    generator = _stream(closed)
    try:
        _serve(ClosingStreamingResponse(generator), spec_version=spec_version, stop_after=3)
    except Exception as error:
        assert type(error).__name__ == "ClientDisconnect"
    assert closed == [True]


def test_a_stream_read_to_its_end_closes_once():
    closed = []
    _serve(ClosingStreamingResponse(_stream(closed, 3)), spec_version="2.4", stop_after=99)
    assert closed == [True]


def test_the_chat_stream_uses_it(client):
    seen = []
    original = ClosingStreamingResponse.__init__

    def spy(self, *args, **kwargs):
        seen.append(True)
        original(self, *args, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(ClosingStreamingResponse, "__init__", spy)
        http, _ = client
        assert http.post("/api/chat/stream", json={"message": "hello"}).status_code == 200
    assert seen
