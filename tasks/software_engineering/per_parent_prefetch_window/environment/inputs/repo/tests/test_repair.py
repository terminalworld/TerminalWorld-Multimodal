from __future__ import annotations

import unittest

from src.repair import Child, prefetch_window


class PrefetchWindowTests(unittest.TestCase):
    def test_limit_is_applied_per_parent(self) -> None:
        children = (
            Child(1, 9, 2, "a"),
            Child(2, 10, 1, "b"),
            Child(1, 8, 1, "c"),
            Child(2, 7, 2, "d"),
        )
        self.assertEqual(
            prefetch_window(children, (1, 2), 1),
            ((children[0],), (children[1],)),
        )

    def test_empty_parent_keeps_position(self) -> None:
        child = Child(1, 5, 1, "a")
        self.assertEqual(prefetch_window((child,), (3, 1), 2), ((), (child,)))


if __name__ == "__main__":
    unittest.main()
