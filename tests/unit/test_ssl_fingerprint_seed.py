#!/usr/bin/env python -O
# -*- coding: utf-8 -*-

"""The self-signed certificate hash covers the first 20 bytes of the handshake seed.

The server computes SHA256(password hash + scramble + certificate fingerprint)
over a 20 bytes scramble. A handshake that carries a longer seed (the 32 bytes
nonce of parsec, MDEV-12320) must be validated with its first 20 bytes only.
"""

import hashlib
import unittest

from mariadb.impl.client.ssl.ssl_fingerprint_validator import SSLFingerprintValidator

_PLUGIN_HASH = bytes(range(20))
_FINGERPRINT = bytes(range(100, 132))
_SEED = bytes(range(200, 232))  # 32 bytes


def _server_info(scramble: bytes, fingerprint: bytes = _FINGERPRINT) -> bytes:
    return b"\x01" + hashlib.sha256(_PLUGIN_HASH + scramble + fingerprint).hexdigest().encode("ascii")


def _validator() -> SSLFingerprintValidator:
    validator = SSLFingerprintValidator()
    validator.fingerprint = _FINGERPRINT
    return validator


class TestFingerprintSeed(unittest.TestCase):

    def test_long_seed_is_hashed_on_20_bytes(self) -> None:
        self.assertTrue(_validator().validate_fingerprint(_PLUGIN_HASH, _SEED, _server_info(_SEED[:20])))

    def test_hash_of_the_whole_long_seed_is_rejected(self) -> None:
        self.assertFalse(_validator().validate_fingerprint(_PLUGIN_HASH, _SEED, _server_info(_SEED)))

    def test_20_bytes_seed_unchanged(self) -> None:
        self.assertTrue(_validator().validate_fingerprint(_PLUGIN_HASH, _SEED[:20], _server_info(_SEED[:20])))

    def test_other_certificate_is_rejected(self) -> None:
        info = _server_info(_SEED[:20], bytes(32))
        self.assertFalse(_validator().validate_fingerprint(_PLUGIN_HASH, _SEED, info))


if __name__ == "__main__":
    unittest.main()
