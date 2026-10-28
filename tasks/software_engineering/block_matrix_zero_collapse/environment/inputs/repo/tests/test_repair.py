from __future__ import annotations

import unittest

from src.repair import Cell, block_matmul


class BlockMatrixTests(unittest.TestCase):
    def test_zero_products_collapse_with_result_shape(self) -> None:
        left = ((Cell(2, 3, "A"), Cell.zero(2, 4)),)
        right = ((Cell.zero(3, 5),), (Cell(4, 5, "B"),))
        self.assertEqual(block_matmul(left, right), ((Cell.zero(2, 5),),))

    def test_nonzero_terms_keep_inner_order(self) -> None:
        left = ((Cell(1, 2, "A"), Cell(1, 3, "B")),)
        right = ((Cell(2, 4, "C"),), (Cell(3, 4, "D"),))
        self.assertEqual(
            block_matmul(left, right),
            ((Cell(1, 4, "A*C + B*D"),),),
        )

    def test_identity_products_are_simplified(self) -> None:
        left = ((Cell(2, 2, "I"), Cell(2, 2, "A")),)
        right = ((Cell(2, 2, "B"),), (Cell(2, 2, "I"),))
        self.assertEqual(block_matmul(left, right), ((Cell(2, 2, "B + A"),),))


if __name__ == "__main__":
    unittest.main()
