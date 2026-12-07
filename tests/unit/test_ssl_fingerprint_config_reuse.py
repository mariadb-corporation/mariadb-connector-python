#!/usr/bin/env python -O
# -*- coding: utf-8 -*-
# Duck-typed stand-ins replace the real objects here; pyright cannot see that they are compatible.
# pyright: reportArgumentType=false

"""
Preparing TLS for one connection attempt must not change the configuration.

A Configuration outlives the attempt it is used for: the next host of a host
list and reconnect() both connect again from the same object. With a server
>= 11.4.1, a password and no CA, the certificate is accepted at TLS level and
validated afterwards through the fingerprint proof of the final OK packet. That
decision belongs to the attempt: recording it by turning ssl_verify_cert off on
the shared configuration made every following attempt skip both the TLS-level
verification and the fingerprint validation.
"""

import ssl
import unittest
from typing import Any

from mariadb.impl.client.ssl.ssl_utility import SSLUtility
from mariadb.impl.configuration import Configuration


class _Ver:
    is_mariadb = True

    def version_greater_or_equal(self, *_a: Any) -> bool:
        return True


class _Ctx:
    version = _Ver()


class FingerprintConfigReuseTest(unittest.TestCase):

    def test_configuration_is_left_untouched(self):
        conf = Configuration(ssl=True, password="secret")
        SSLUtility.prepare_ssl_context(conf, _Ctx(), False)
        self.assertTrue(conf.ssl_verify_cert)

    def test_every_attempt_gets_fingerprint_validation(self):
        conf = Configuration(ssl=True, password="secret")
        for attempt in range(3):
            with self.subTest(attempt=attempt):
                ctx, validator = SSLUtility.prepare_ssl_context(conf, _Ctx(), False)
                # accepted at TLS level only because the validator checks it later
                self.assertEqual(ctx.verify_mode, ssl.CERT_NONE)
                self.assertIsNotNone(validator)

    def test_verification_disabled_by_the_user_stays_disabled(self):
        conf = Configuration(ssl=True, password="secret", ssl_verify_cert=False)
        ctx, validator = SSLUtility.prepare_ssl_context(conf, _Ctx(), False)
        self.assertEqual(ctx.verify_mode, ssl.CERT_NONE)
        self.assertIsNone(validator)
        self.assertFalse(conf.ssl_verify_cert)


if __name__ == "__main__":
    unittest.main()
