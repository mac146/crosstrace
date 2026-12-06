"""The hand-written HTTP/1.1 request parser refuses malformed framing with a clean 400 (code review 2.9d)."""
import asyncio
import socket

import pytest

from crosstrace.proxy import ProxyThread
from crosstrace.proxy.http1 import BadRequest, read_request


def parse(raw):
    async def go():
        reader = asyncio.StreamReader()
        reader.feed_data(raw)
        reader.feed_eof()
        return await read_request(reader)
    return asyncio.run(go())


@pytest.mark.parametrize("value", ["abc", "-1", "12 34", "1e3", "²"])
def test_a_content_length_that_is_not_a_number_is_a_bad_request(value):
    raw = f"POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\nContent-Length: {value}\r\n\r\n{{}}".encode()
    with pytest.raises(BadRequest, match="bad Content-Length"):
        parse(raw)


def test_a_bad_chunk_size_is_a_bad_request():
    raw = b"POST / HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n\r\nzz\r\n{}\r\n0\r\n\r\n"
    with pytest.raises(BadRequest, match="bad chunk size"):
        parse(raw)


def test_valid_bodies_still_parse():
    assert parse(b"POST / HTTP/1.1\r\nContent-Length:  2 \r\n\r\n{}").body == b"{}"
    assert parse(b"POST / HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n2\r\n{}\r\n0\r\n\r\n").body == b"{}"
    assert parse(b"GET / HTTP/1.1\r\n\r\n").body == b""


def test_the_proxy_answers_400_to_a_bad_content_length_instead_of_crashing_the_connection_task():
    with ProxyThread(mode="record", upstreams={"openai": "http://127.0.0.1:9"}) as p:
        port = int(p.base_url.rsplit(":", 1)[1].split("/")[0])
        with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
            s.sendall(b"POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\nContent-Length: abc\r\n\r\n{}")
            reply = b""
            while chunk := s.recv(4096):
                reply += chunk
    assert reply.startswith(b"HTTP/1.1 400") and b"bad Content-Length" in reply
