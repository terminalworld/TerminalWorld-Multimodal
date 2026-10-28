from __future__ import annotations

import unittest

from src.repair import restore_keys


class RestoreJsonKeysTests(unittest.TestCase):
    def test_top_level_numeric_key_follows_schema(self) -> None:
        self.assertEqual(restore_keys({"1": "one"}, {1: None}), {1: "one"})

    def test_nested_mapping_and_list_items_are_restored(self) -> None:
        payload = {"groups": [{"2": {"3": "value"}}]}
        schema = {"groups": [{2: {3: None}}]}
        self.assertEqual(
            restore_keys(payload, schema),
            {"groups": [{2: {3: "value"}}]},
        )

    def test_numeric_looking_string_stays_string_when_declared(self) -> None:
        self.assertEqual(restore_keys({"01": "code"}, {"01": None}), {"01": "code"})


if __name__ == "__main__":
    unittest.main()
