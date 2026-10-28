from __future__ import annotations

import unittest
from decimal import Decimal

from src.repair import weighted_average


class WeightedAverageTests(unittest.TestCase):
    def test_decimal_values_remain_decimal(self) -> None:
        result = weighted_average([Decimal("1.1"), Decimal("2.3")], [1, 3])
        self.assertEqual(result, Decimal("2.0"))
        self.assertIsInstance(result, Decimal)

    def test_integral_values_return_float(self) -> None:
        result = weighted_average([2, 5, 8])
        self.assertEqual(result, 5.0)
        self.assertIsInstance(result, float)

    def test_length_mismatch_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            weighted_average([1, 2], [1])


if __name__ == "__main__":
    unittest.main()
