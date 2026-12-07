#!/usr/bin/env python -O
# -*- coding: utf-8 -*-

"""
escape_string(): the escaping behind connection.escape_string() in both
implementations.

It is the equivalent of libmariadb mysql_real_escape_string(), apart from the
quote, doubled whatever the mode: a backslash-escaped quote closes the literal
when the server is in NO_BACKSLASH_ESCAPES mode, and the string is sent by the
application later, possibly after the mode changed.
"""

import unittest

from mariadb_shared.text_protocol import escape_string


class EscapeStringTest(unittest.TestCase):

    def test_quote_is_doubled_whatever_the_mode(self):
        for nbe in (False, True):
            self.assertEqual(escape_string("it's", nbe), "it''s")
            self.assertEqual(escape_string("x' OR 1=1 -- ", nbe), "x'' OR 1=1 -- ")
            self.assertEqual(escape_string("''", nbe), "''''")
            self.assertEqual(escape_string("\U0001F31F'é'", nbe), "\U0001F31F''é''")

    def test_backslash_mode(self):
        # the characters mysql_real_escape_string() escapes
        self.assertEqual(escape_string("a\\b"), "a\\\\b")
        self.assertEqual(escape_string('a"b'), 'a\\"b')
        self.assertEqual(escape_string("a\0b"), "a\\0b")
        self.assertEqual(escape_string("a\nb"), "a\\nb")
        self.assertEqual(escape_string("a\rb"), "a\\rb")
        self.assertEqual(escape_string("a\x1ab"), "a\\Zb")
        self.assertEqual(escape_string("\\'"), "\\\\''")
        # anything else is left as is
        self.assertEqual(escape_string("a\tb%_`é"), "a\tb%_`é")

    def test_no_backslash_escapes_mode(self):
        # the quote is the only character escaped
        value = "\\ \" \0 \n \r \x1a '"
        self.assertEqual(escape_string(value, True), "\\ \" \0 \n \r \x1a ''")

    def test_nothing_to_escape(self):
        for nbe in (False, True):
            self.assertEqual(escape_string("", nbe), "")
            self.assertEqual(escape_string("plain text", nbe), "plain text")

    def test_parameter_must_be_a_string(self):
        for value in (b"it's", 5, None):
            with self.assertRaises(TypeError):
                escape_string(value)  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()
