#!/usr/bin/env python -O
# -*- coding: utf-8 -*-
# White-box unit test: it exercises a private helper of the implementation on purpose.
# pyright: reportPrivateUsage=false

"""
Unit tests for the authentication plugin data ("seed") of the initial handshake.

The seed is not always the 20 bytes scramble of mysql_native_password followed
by a 0x00: a server proposing another plugin in its handshake (MDEV-12320) sends
that plugin's data, i.e. a 32 bytes nonce without any terminator for parsec.
BaseClient._parse_handshake must then

  1. return the seed exactly as declared, whatever its last byte is, and
  2. start reading the plugin name right after it.

Reading such a seed as "declared length minus the terminator" left its last byte
in front of the plugin name, which failed to decode as UTF-8 for one connection
out of two.
"""

from __future__ import annotations

import struct
import unittest

from mariadb.impl.client.base_client import BaseClient
from mariadb.impl.client.context import Context
from mariadb.impl.client.exception_factory import ExceptionFactory

_CLIENT_PROTOCOL_41 = 0x00000200
_CLIENT_SECURE_CONNECTION = 0x00008000
_CLIENT_PLUGIN_AUTH = 0x00080000

_NATIVE = "mysql_native_password"
_SCRAMBLE = bytes(range(0x41, 0x41 + 20))   # 20 printable bytes, as native sends


class _HandshakeClient:
    """Minimal object exercising the real BaseClient._parse_handshake."""

    _parse_handshake = BaseClient._parse_handshake
    MARIADB_RPL_HACK_PREFIX = BaseClient.MARIADB_RPL_HACK_PREFIX

    def __init__(self) -> None:
        self.exception_factory = ExceptionFactory()


def _handshake(plugin_data: bytes, plugin: str, declared_length: int | None = None) -> memoryview:
    """Payload of an initial handshake packet carrying plugin_data as is.

    plugin_data is everything the server puts in the two authentication data
    fields, the terminator included when there is one; declared_length defaults
    to its length.
    """
    caps = _CLIENT_PROTOCOL_41 | _CLIENT_SECURE_CONNECTION | _CLIENT_PLUGIN_AUTH
    length = len(plugin_data) if declared_length is None else declared_length
    body = b"\x0a"                                    # protocol version 10
    body += b"13.3.0-MariaDB\x00"                     # server version
    body += struct.pack("<I", 4)                      # thread id
    body += plugin_data[:8]                           # plugin data, part 1
    body += b"\x00"                                   # filler
    body += struct.pack("<H", caps & 0xFFFF)          # capabilities (lower 16)
    body += b"\x2d"                                   # collation
    body += struct.pack("<H", 0x0002)                 # status
    body += struct.pack("<H", (caps >> 16) & 0xFFFF)  # capabilities (upper 16)
    body += bytes([length])                           # plugin data length
    body += b"\x00" * 6                               # reserved
    body += struct.pack("<I", 0)                      # MariaDB extended capabilities
    body += plugin_data[8:]                           # plugin data, part 2
    body += plugin.encode("ascii") + b"\x00"          # plugin name
    return memoryview(body)


def _parse(packet: memoryview) -> Context:
    # pyright: ignore below - _HandshakeClient is a duck-typed stand-in for BaseClient
    return _HandshakeClient()._parse_handshake(packet)  # pyright: ignore


class HandshakeSeedTest(unittest.TestCase):

    def test_native_scramble_loses_its_terminator(self) -> None:
        context = _parse(_handshake(_SCRAMBLE + b"\x00", _NATIVE))
        self.assertEqual(_SCRAMBLE, context.auth_data)
        self.assertEqual(_NATIVE, context.auth_plugin)

    def test_declared_length_below_21_with_terminator(self) -> None:
        for declared in (0, 8, 20):
            with self.subTest(declared=declared):
                context = _parse(_handshake(_SCRAMBLE + b"\x00", _NATIVE, declared))
                self.assertEqual(_SCRAMBLE, context.auth_data)
                self.assertEqual(_NATIVE, context.auth_plugin)

    def test_declared_length_20_without_terminator(self) -> None:
        # what MariaDB sends when the first plugin provides less than 20 bytes:
        # the data is padded to 20 and the plugin name follows directly
        context = _parse(_handshake(_SCRAMBLE, "some_plugin"))
        self.assertEqual(_SCRAMBLE, context.auth_data)
        self.assertEqual("some_plugin", context.auth_plugin)

    def test_32_bytes_nonce_without_terminator(self) -> None:
        # every value of the last byte: >= 0x80 is not valid UTF-8 on its own, and
        # 0x00 must not be taken for a terminator
        for last in range(256):
            with self.subTest(last=last):
                nonce = bytes(range(0xA0, 0xA0 + 31)) + bytes([last])
                context = _parse(_handshake(nonce, "parsec"))
                self.assertEqual(nonce, context.auth_data)
                self.assertEqual("parsec", context.auth_plugin)

    def test_32_bytes_nonce_of_zeros(self) -> None:
        nonce = bytes(32)
        context = _parse(_handshake(nonce, "parsec"))
        self.assertEqual(nonce, context.auth_data)
        self.assertEqual("parsec", context.auth_plugin)


if __name__ == "__main__":
    unittest.main()
