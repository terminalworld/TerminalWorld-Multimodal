from __future__ import annotations

import unittest

from src.repair import BadSignature, SessionSigner


class SessionSignerTests(unittest.TestCase):
    def test_primary_round_trip(self) -> None:
        signer = SessionSigner("current", ("previous",))
        self.assertEqual(signer.loads(signer.dumps("account=7")), "account=7")

    def test_previous_key_remains_valid(self) -> None:
        old_token = SessionSigner("previous").dumps("account=7")
        signer = SessionSigner("current", ("previous",))
        self.assertEqual(signer.loads(old_token), "account=7")

    def test_tampering_is_rejected(self) -> None:
        signer = SessionSigner("current")
        with self.assertRaises(BadSignature):
            signer.loads(signer.dumps("safe").replace("safe", "admin"))

    def test_mapping_round_trip_restores_declared_integer_key(self) -> None:
        signer = SessionSigner("current", ("previous",))
        token = signer.dumps_mapping({1: "one", "name": "Ada"})
        self.assertEqual(
            signer.loads_mapping(token, {1: None, "name": None}),
            {1: "one", "name": "Ada"},
        )


if __name__ == "__main__":
    unittest.main()
