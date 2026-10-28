from __future__ import annotations

import unittest

from src.repair import collect_marks


class MarkResolutionTests(unittest.TestCase):
    def test_inherits_base_marks_after_local_marks(self) -> None:
        class Base:
            __marks__ = ("database", "slow")

        class Child(Base):
            __marks__ = ("api",)

        self.assertEqual(collect_marks(Child), ("api", "database", "slow"))

    def test_repeated_mark_is_not_emitted_twice(self) -> None:
        class Base:
            __marks__ = ("slow",)

        class Child(Base):
            __marks__ = ("slow", "api")

        self.assertEqual(collect_marks(Child), ("slow", "api"))


if __name__ == "__main__":
    unittest.main()
