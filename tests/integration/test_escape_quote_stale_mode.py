#!/usr/bin/env python -O
# -*- coding: utf-8 -*-

"""
Quote escaping of text protocol parameters does not depend on the session mode.

The connector knows the NO_BACKSLASH_ESCAPES mode from the status of the last
answer it read. Parameters of a multi-statement are encoded before the server
executes any of it: behind a SET sql_mode=...NO_BACKSLASH_ESCAPES, a quote
escaped as \\' closed the literal for the server, already in the new mode.
Same for a string returned by escape_string() and sent after the mode changed.
The quote is doubled whatever the status, '' being a quote in both modes.
"""

import unittest

from mariadb.constants import CAPABILITY as CLIENT

from ..base_test import create_connection

SET_NBE = "SET SESSION sql_mode = CONCAT(@@sql_mode, ',NO_BACKSLASH_ESCAPES')"
INJECTION = "x' OR 1=1 -- "
UNION = "x' UNION SELECT id, secret FROM quote_mode_vault -- "


class EscapeQuoteStaleModeTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        with create_connection() as con:
            cursor = con.cursor()
            cursor.execute("DROP TABLE IF EXISTS quote_mode_users")
            cursor.execute("DROP TABLE IF EXISTS quote_mode_vault")
            cursor.execute("CREATE TABLE quote_mode_users "
                           "(id INT, name VARCHAR(64), pin VARBINARY(64))")
            cursor.execute("INSERT INTO quote_mode_users VALUES "
                           "(1,'alice','1234'),(2,'bob','5678')")
            cursor.execute("CREATE TABLE quote_mode_vault (id INT, secret VARCHAR(64))")
            cursor.execute("INSERT INTO quote_mode_vault VALUES (99,'must not leak')")
            con.commit()

    @classmethod
    def tearDownClass(cls):
        with create_connection() as con:
            cursor = con.cursor()
            cursor.execute("DROP TABLE IF EXISTS quote_mode_users")
            cursor.execute("DROP TABLE IF EXISTS quote_mode_vault")

    def test_parameters_sent_behind_set_sql_mode_stay_inside_literal(self):
        for value in (INJECTION, UNION, INJECTION.encode(), UNION.encode(),
                      bytearray(UNION.encode())):
            with create_connection({"client_flag": CLIENT.MULTI_STATEMENTS}) as con:
                # the parameter is encoded before the SET is executed
                cursor = con.cursor()
                cursor.execute(
                    SET_NBE + "; SELECT id, name FROM quote_mode_users WHERE pin = ?",
                    (value,))
                self.assertTrue(cursor.nextset())
                self.assertEqual(cursor.fetchall(), [], repr(value))
                cursor.close()

                cursor = con.cursor()
                cursor.execute("SELECT @@sql_mode")
                row = cursor.fetchone()
                assert row is not None
                self.assertIn("NO_BACKSLASH_ESCAPES", row[0])
                cursor.close()

            with create_connection({"client_flag": CLIENT.MULTI_STATEMENTS}) as con:
                # no backslash in the value: it is read exactly, the connector
                # being wrong about the mode
                cursor = con.cursor()
                cursor.execute(SET_NBE + "; SELECT ? AS v", (value,))
                self.assertTrue(cursor.nextset())
                row = cursor.fetchone()
                assert row is not None
                self.assertEqual(row[0], value)
                cursor.close()

    def test_escape_string_sent_after_mode_changed_stays_inside_literal(self):
        values = (INJECTION, UNION, "it's", "''", "a'b'c")
        with create_connection() as con:
            escaped = [con.escape_string(value) for value in values]
            cursor = con.cursor()
            cursor.execute(SET_NBE)
            for value, literal in zip(values, escaped):
                cursor.execute(
                    "SELECT id, name FROM quote_mode_users WHERE pin = '%s'" % literal)
                self.assertEqual(cursor.fetchall(), [], value)
                cursor.execute("SELECT '%s' AS v" % literal)
                row = cursor.fetchone()
                assert row is not None
                self.assertEqual(row[0], value)
            cursor.close()

    def test_escape_string_is_read_exactly_when_mode_is_known(self):
        values = [
            "'",
            "''",
            "it's",
            "\\'",
            "'\\",
            "a'b\\c'd\\\\e''f",
            INJECTION,
            "\\' OR 1=1 -- ",
            "tab\tnl\ncr\rz\x1anul\0\"dq\"",
            "\U0001F31F'\u00e9'\\'",
        ]
        for mode in ("", "NO_BACKSLASH_ESCAPES"):
            with create_connection() as con:
                cursor = con.cursor()
                cursor.execute("SET SESSION sql_mode='%s'" % mode)
                for value in values:
                    literal = con.escape_string(value)
                    cursor.execute("SELECT '%s' AS v" % literal)
                    row = cursor.fetchone()
                    assert row is not None
                    self.assertEqual(row[0], value, "%r, sql_mode='%s'" % (value, mode))
                    cursor.execute(
                        "SELECT id FROM quote_mode_users WHERE pin = '%s'" % literal)
                    self.assertEqual(cursor.fetchall(), [],
                                     "%r, sql_mode='%s'" % (value, mode))
                cursor.close()

    def test_escape_string_output(self):
        # same result expected from the C extension (escaping implemented in C)
        # and from the pure-Python client
        class _Str(str):
            pass

        with create_connection() as con:
            cursor = con.cursor()
            cursor.execute("SET SESSION sql_mode=''")
            self.assertEqual(con.escape_string("it's"), "it''s")
            self.assertEqual(con.escape_string("'"), "''")
            self.assertEqual(con.escape_string("\\'"), "\\\\''")
            self.assertEqual(con.escape_string('a\\b"c\0d\ne\rf\x1ag'),
                             'a\\\\b\\"c\\0d\\ne\\rf\\Zg')
            self.assertEqual(con.escape_string("\U0001F31F'é'日\\"),
                             "\U0001F31F''é''日\\\\")
            self.assertEqual(con.escape_string("x'" + "abcdefghij" * 1000 + "'"),
                             "x''" + "abcdefghij" * 1000 + "''")
            # nothing to escape
            self.assertEqual(con.escape_string(""), "")
            self.assertEqual(con.escape_string("plain é text\t%_`"), "plain é text\t%_`")
            self.assertEqual(con.escape_string(_Str("plain")), "plain")
            self.assertEqual(con.escape_string(_Str("it's")), "it''s")

            cursor.execute("SET SESSION sql_mode='NO_BACKSLASH_ESCAPES'")
            # the quote is the only character escaped
            self.assertEqual(con.escape_string("it's"), "it''s")
            self.assertEqual(con.escape_string("\\'"), "\\''")
            self.assertEqual(con.escape_string('a\\b"c\0d\ne\rf\x1ag'), 'a\\b"c\0d\ne\rf\x1ag')
            self.assertEqual(con.escape_string("\U0001F31F'é'日\\"),
                             "\U0001F31F''é''日\\")
            self.assertEqual(con.escape_string(""), "")
            self.assertEqual(con.escape_string("plain"), "plain")

            for value in (b"it's", 5, None):
                with self.assertRaises(TypeError):
                    con.escape_string(value)  # type: ignore[arg-type]
            cursor.close()

    def test_values_are_read_exactly_when_mode_is_known(self):
        values = [
            "'",
            "''",
            "'''",
            "it's",
            "\\'",
            "'\\",
            "\\\\'",
            "a'b\\c'd\\\\e''f",
            INJECTION,
            "\\' OR 1=1 -- ",
            "x'" + "abcdefghij" * 10 + "'",
            "tab\tnl\ncr\rz\x1anul\0\"dq\"",
            "\U0001F31F'é'\\'",
        ]
        for mode in ("", "NO_BACKSLASH_ESCAPES"):
            with create_connection() as con:
                cursor = con.cursor()
                cursor.execute("SET SESSION sql_mode='%s'" % mode)
                for value in values:
                    for param in (value, value.encode("utf8")):
                        cursor.execute("SELECT ? AS v", (param,))
                        row = cursor.fetchone()
                        assert row is not None
                        self.assertEqual(row[0], param, "%r, sql_mode='%s'" % (param, mode))
                        cursor.execute(
                            "SELECT id FROM quote_mode_users WHERE pin = ?", (param,))
                        self.assertEqual(cursor.fetchall(), [],
                                         "%r, sql_mode='%s'" % (param, mode))
                cursor.close()


if __name__ == "__main__":
    unittest.main()
