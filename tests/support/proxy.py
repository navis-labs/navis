"""A TCP proxy that simulates network failures in front of Neon."""

import asyncio
from contextlib import suppress


class TcpProxy:
    def __init__(self, target_host: str, target_port: int) -> None:
        self._target = (target_host, target_port)
        self._server: asyncio.Server | None = None
        self._connections: set[asyncio.Task[None]] = set()
        self._requests = asyncio.Event()
        self._answers = asyncio.Event()
        self.resume()
        self.port = 0

    async def start(self) -> None:
        """Accept connections, on the same port every time."""
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", self.port)
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        """Refuse new connections and drop existing ones, like a crashed server."""
        server, self._server = self._server, None
        if server is not None:
            server.close()
        self.resume()
        for task in list(self._connections):
            task.cancel()
        await asyncio.gather(*self._connections, return_exceptions=True)
        if server is not None:
            await server.wait_closed()

    @property
    def open_connections(self) -> int:
        return len(self._connections)

    def stall(self) -> None:
        """Accept and keep connections but deliver nothing, like a hung server."""
        self._requests.clear()
        self._answers.clear()

    def withhold_answers(self) -> None:
        """Deliver what the client sends, but nothing that the server replies."""
        self._answers.clear()

    def resume(self) -> None:
        self._requests.set()
        self._answers.set()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        assert task is not None
        self._connections.add(task)
        task.add_done_callback(self._connections.discard)
        upstream: asyncio.StreamWriter | None = None
        pipes: list[asyncio.Task[None]] = []
        try:
            upstream_reader, upstream = await asyncio.open_connection(*self._target)
            pipes = [
                asyncio.create_task(self._pipe(reader, upstream, self._requests)),
                asyncio.create_task(self._pipe(upstream_reader, writer, self._answers)),
            ]
            await asyncio.wait(pipes, return_when=asyncio.FIRST_COMPLETED)
        except asyncio.CancelledError:
            pass  # stop() cancelled this connection on purpose
        finally:
            # Close both sides before waiting, because stop() may cancel the wait.
            sides = [side for side in (writer, upstream) if side is not None]
            for side in sides:
                side.close()
            for pipe in pipes:
                pipe.cancel()
            await asyncio.gather(
                *pipes, *(side.wait_closed() for side in sides), return_exceptions=True
            )

    async def _pipe(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, flowing: asyncio.Event
    ) -> None:
        with suppress(OSError):
            while data := await reader.read(65536):
                await flowing.wait()
                writer.write(data)
                await writer.drain()
