# SPDX-License-Identifier: LGPL-2.1-or-later
# Copyright (c) 2020-2025 MariaDB Corporation Ab

"""
String utility functions for MariaDB Connector/Python
"""

from mariadb_shared.text_protocol import escape_string


class StringEscaper:
    """
    Utility class for escaping strings in SQL statements
    """
    
    @staticmethod
    def escape_string(string: str, no_backslash_escapes: bool = False) -> str:
        """
        Escape a string to be placed between single quotes in an SQL statement.
        The quote is doubled whatever the mode.
        
        Args:
            string: String to escape
            no_backslash_escapes: Whether NO_BACKSLASH_ESCAPES SQL mode is enabled
            
        Returns:
            str: Escaped string (without surrounding quotes)
        """
        return escape_string(string, no_backslash_escapes)
    
    @staticmethod
    def escape_string_with_quotes(string: str, no_backslash_escapes: bool = False) -> str:
        """
        Escape a string for use in SQL statements and wrap it in single quotes
        
        Args:
            string: String to escape
            no_backslash_escapes: Whether NO_BACKSLASH_ESCAPES SQL mode is enabled
            
        Returns:
            str: Escaped string wrapped in single quotes
        """
        escaped = StringEscaper.escape_string(string, no_backslash_escapes)
        return f"'{escaped}'"
