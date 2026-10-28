from __future__ import annotations

import unittest

from src.repair import render_document


class IncludeRendererTests(unittest.TestCase):
    def test_callback_applies_to_direct_include(self) -> None:
        sources = {"index": "start\n.. include:: child\n", "child": "body\n"}

        def annotate(name: str, text: str) -> str:
            return f"[{name}]\n{text}"

        self.assertEqual(
            render_document("index", sources, annotate),
            "[index]\nstart\n[child]\nbody\n",
        )

    def test_plain_document_is_processed_once(self) -> None:
        calls: list[str] = []
        result = render_document(
            "index",
            {"index": "body\n"},
            lambda name, text: calls.append(name) or text.upper(),
        )
        self.assertEqual(result, "BODY\n")
        self.assertEqual(calls, ["index"])

    def test_indented_include_indents_inserted_lines(self) -> None:
        sources = {
            "index": "items:\n  .. include:: child\n",
            "child": "- one\n- two\n",
        }
        self.assertEqual(
            render_document("index", sources, lambda _name, text: text),
            "items:\n  - one\n  - two\n",
        )


if __name__ == "__main__":
    unittest.main()
