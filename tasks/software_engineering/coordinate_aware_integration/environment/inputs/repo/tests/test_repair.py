from __future__ import annotations

import unittest

from src.repair import Coordinate, LabeledGrid, integrate


class CoordinateIntegrationTests(unittest.TestCase):
    def test_coordinate_alias_selects_first_dimension(self) -> None:
        grid = LabeledGrid(
            dimensions=("sample", "channel"),
            values=((0.0, 1.0), (2.0, 3.0), (4.0, 5.0)),
            coordinates={"time": Coordinate("sample", (0.0, 1.0, 3.0))},
        )
        self.assertEqual(integrate(grid, "time"), (7.0, 10.0))

    def test_coordinate_name_must_exist(self) -> None:
        grid = LabeledGrid(("x", "y"), ((1.0,),), {})
        with self.assertRaises(KeyError):
            integrate(grid, "missing")

    def test_selection_is_applied_before_integration(self) -> None:
        grid = LabeledGrid(
            dimensions=("sample", "channel"),
            values=((0.0, 1.0), (2.0, 3.0), (4.0, 5.0)),
            coordinates={"time": Coordinate("sample", (0.0, 1.0, 3.0))},
        )
        self.assertEqual(integrate(grid, "time", slice(1, None)), (6.0, 8.0))


if __name__ == "__main__":
    unittest.main()
