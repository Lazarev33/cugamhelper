"""Протокол Document Center: JSON-параметры и последовательность бинарных буферов."""

import asyncio
from contextlib import suppress
from io import UnsupportedOperation
import json
import os
from select import poll, POLLHUP, POLLERR
import struct
import sys
from threading import Event, Thread

from document_spec import MAX_FRAME, MAX_RESPONSE, SOCKET


FAILURE = "Document Center недоступен или превысил срок обработки."


def pack(request, files):
    header = json.dumps(request, ensure_ascii=True, separators=(",", ":")).encode()
    if not 0 < len(header) <= 8192 or len(files) > 12 or any(not f for f in files):
        raise ValueError(FAILURE)
    return [b"C" + struct.pack(">II", 4 + len(header) + 4 * len(files) + sum(map(len, files)), len(header)),
            header, *(part for file in files for part in (struct.pack(">I", len(file)), file))]


def unpack(incoming):
    raw = incoming.read(9)
    if len(raw) != 9 or raw[:1] != b"C":
        raise ValueError(FAILURE)
    length, size = struct.unpack(">II", raw[1:])
    if not 4 < length <= MAX_FRAME or not 0 < size <= min(8192, length - 4):
        raise ValueError(FAILURE)
    header = incoming.read(size)
    if len(header) != size:
        raise ValueError(FAILURE)
    left = length - size - 4
    files = []
    while left:
        if left < 5 or len(files) >= 12:
            raise ValueError(FAILURE)
        prefix = incoming.read(4)
        if len(prefix) != 4:
            raise ValueError(FAILURE)
        size = struct.unpack(">I", prefix)[0]
        if not 0 < size <= left - 4:
            raise ValueError(FAILURE)
        value = incoming.read(size)
        if len(value) != size:
            raise ValueError(FAILURE)
        files.append(value)
        left -= 4+size
    return json.loads(header), files


def serve(incoming, outgoing):
    from document_engine import execute
    from private_process import disable_core_dumps

    disable_core_dumps()
    finished = Event()
    try:
        fd = incoming.fileno()
    except (AttributeError, UnsupportedOperation):
        fd = None
    if fd is not None:
        def watch():
            disconnected = poll()
            disconnected.register(fd, POLLHUP | POLLERR)
            while not finished.is_set():
                if disconnected.poll(200):
                    # PID1 освобождает отдельную cgroup вместе с детьми конвертера.
                    os._exit(0)
        Thread(target=watch, daemon=True).start()
    try:
        result = json.dumps(execute(*unpack(incoming)), ensure_ascii=False, separators=(",", ":")).encode()
        if not 0 < len(result) <= MAX_RESPONSE:
            raise ValueError(FAILURE)
    except (ValueError, KeyError, TypeError, OSError, RecursionError, MemoryError):
        result = json.dumps({"error": FAILURE}).encode()
    finally:
        finished.set()
    outgoing.write(struct.pack(">I", len(result)))
    outgoing.write(result)
    outgoing.flush()


async def exchange(request, files=(), timeout=12):
    async def send():
        blocks = pack(request, files)
        if sum(map(len, blocks)) - 5 > MAX_FRAME:
            raise ValueError(FAILURE)
        reader, writer = await asyncio.open_unix_connection(SOCKET)
        try:
            for block in blocks:
                writer.write(block)
                await writer.drain()
            size = struct.unpack(">I", await reader.readexactly(4))[0]
            if not 0 < size <= MAX_RESPONSE:
                raise ValueError(FAILURE)
            answer = json.loads(await reader.readexactly(size))
            if not isinstance(answer, dict):
                raise ValueError(FAILURE)
            return answer
        finally:
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()
    try:
        return await asyncio.wait_for(send(), timeout)
    except (OSError, asyncio.IncompleteReadError, asyncio.TimeoutError, UnicodeError, RecursionError):
        raise ValueError(FAILURE) from None


if __name__ == "__main__":
    serve(sys.stdin.buffer, sys.stdout.buffer)
