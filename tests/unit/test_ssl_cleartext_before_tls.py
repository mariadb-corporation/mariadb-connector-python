#!/usr/bin/env python -O
# -*- coding: utf-8 -*-

"""
Nothing received in clear text may be read once TLS is established.

The server sends its initial handshake packet in clear and then waits for the
client: with TLS requested, the next bytes it sends are the TLS handshake. Bytes
that arrive behind the initial handshake packet were therefore never protected
by TLS, yet they sit in the client's receive buffer, which survives the upgrade.
Parsing them afterwards would hand unauthenticated packets to the code that runs
on the secured connection (authentication result, authentication switch).

The client must abort the connection instead, before it even asks for TLS.
"""

import socket
import unittest

import pytest

import mariadb
from tests.base_test import is_native
from tests.unit._fakeserver import (
    CLIENT_SSL, COM_QUIT, FakeServer, fake_conf, handshake_greeting, ok, pkt, recv_one_packet,
)

# The guard lives in the pure-Python clients; the C extension delegates the
# whole handshake to libmariadb.
py_only = pytest.mark.skipif(not is_native(),
                             reason="pure-Python clear-text-before-TLS guard")


# Size of the clients' receive buffer before it has to grow.
_RECV_BUFFER_SIZE = 16384


class _PipelinedGreeting:
    """Sends the initial handshake packet and an OK packet in one write, then
    records what the client answers.

    With fill_buffer, the handshake packet is padded so that it fills the
    client's receive buffer exactly: the OK packet then cannot be pulled into
    that buffer along with it."""

    def __init__(self, fill_buffer: bool = False) -> None:
        self.fill_buffer = fill_buffer
        self.received: list[bytes] = []

    def __call__(self, conn: socket.socket) -> None:
        greeting = handshake_greeting(extra_caps=CLIENT_SSL)
        if self.fill_buffer:
            greeting = pkt(0, greeting[4:].ljust(_RECV_BUFFER_SIZE - 4, b"\x00"))
        conn.sendall(greeting + ok(start_seq=2))
        while True:
            _seq, payload = recv_one_packet(conn)
            if payload is None:
                return
            self.received.append(payload)
            # The pipelined OK already answered the handshake response; any
            # later command (only reached without TLS) gets an OK of its own.
            if len(self.received) > 1:
                if payload[:1] == bytes([COM_QUIT]):
                    return
                conn.sendall(ok(start_seq=1))


@py_only
class CleartextBeforeTlsTest(unittest.TestCase):
    def test_sync_rejects_data_behind_initial_handshake(self):
        handler = _PipelinedGreeting()
        with FakeServer(handler) as s:
            with self.assertRaises(mariadb.OperationalError) as ctx:
                mariadb.connect(**fake_conf(s.port, ssl=True))
        self.assertIn("before the TLS handshake", str(ctx.exception))
        # refused before asking for TLS: not even the SSLRequest was sent
        self.assertEqual(handler.received, [])

    def test_sync_without_tls_is_unaffected(self):
        # no upgrade, no trust boundary to cross: the guard must not fire on a
        # plain connection
        with FakeServer(_PipelinedGreeting()) as s:
            mariadb.connect(**fake_conf(s.port, ssl=False)).close()


@py_only
class CleartextBeforeTlsAsyncTest(unittest.IsolatedAsyncioTestCase):
    async def test_async_rejects_data_behind_initial_handshake(self):
        handler = _PipelinedGreeting()
        with FakeServer(handler) as s:
            with self.assertRaises(mariadb.OperationalError) as ctx:
                await mariadb.asyncConnect(**fake_conf(s.port, ssl=True))
        self.assertIn("before the TLS handshake", str(ctx.exception))
        self.assertEqual(handler.received, [])

    async def test_async_rejects_data_left_in_the_stream_reader(self):
        # The handshake packet fills the receive buffer, so the OK packet stays
        # in the asyncio stream reader, where the client cannot see it: a full
        # buffer must be refused as well.
        handler = _PipelinedGreeting(fill_buffer=True)
        with FakeServer(handler) as s:
            with self.assertRaises(mariadb.OperationalError) as ctx:
                await mariadb.asyncConnect(**fake_conf(s.port, ssl=True))
        self.assertIn("before the TLS handshake", str(ctx.exception))
        self.assertEqual(handler.received, [])


if __name__ == "__main__":
    unittest.main()
