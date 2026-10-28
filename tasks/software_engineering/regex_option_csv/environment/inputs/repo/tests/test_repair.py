from __future__ import annotations

import unittest

from src.repair import split_regex_csv


class RegexCsvTests(unittest.TestCase):
    def test_plain_patterns_are_trimmed(self) -> None:
        self.assertEqual(split_regex_csv("foo, bar.*,baz"), ("foo", "bar.*", "baz"))

    def test_quantifier_comma_is_not_a_separator(self) -> None:
        self.assertEqual(split_regex_csv(r"item{1,3},tail+"), (r"item{1,3}", "tail+"))

    def test_character_class_comma_is_not_a_separator(self) -> None:
        self.assertEqual(split_regex_csv(r"[a,b]+,tail"), (r"[a,b]+", "tail"))

    def test_empty_entry_is_invalid(self) -> None:
        with self.assertRaises(ValueError):
            split_regex_csv("foo,,bar")


if __name__ == "__main__":
    unittest.main()
