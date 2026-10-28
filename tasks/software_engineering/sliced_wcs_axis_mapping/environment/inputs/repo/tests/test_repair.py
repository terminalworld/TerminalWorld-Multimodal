from __future__ import annotations

import unittest

from src.repair import Axis, slice_axes


class AxisSliceTests(unittest.TestCase):
    def test_positive_stride_updates_reference_and_scale(self) -> None:
        axis = Axis(reference_pixel=5.0, scale=0.25, length=12)
        self.assertEqual(
            slice_axes((axis,), (slice(1, 10, 3),)),
            (Axis(reference_pixel=4.0 / 3.0, scale=0.75, length=3),),
        )

    def test_integer_selection_drops_axis(self) -> None:
        axes = (Axis(2.0, 1.0, 5), Axis(3.0, 2.0, 7))
        self.assertEqual(slice_axes(axes, (-1, slice(None))), (axes[1],))

    def test_selection_count_must_match(self) -> None:
        with self.assertRaises(ValueError):
            slice_axes((Axis(0.0, 1.0, 2),), ())


if __name__ == "__main__":
    unittest.main()
