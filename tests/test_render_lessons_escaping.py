"""Round-trip Markdown escaping tests for render_lessons and recall fallback."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / ".agent" / "memory"))
sys.path.insert(0, str(ROOT / ".agent" / "tools"))

import recall  # noqa: E402
import render_lessons  # noqa: E402


class RenderLessonsEscapingTest(unittest.TestCase):
    def test_escapes_outside_code_spans_and_round_trips(self):
        with tempfile.TemporaryDirectory() as tmp:
            semantic = Path(tmp) / "semantic"
            semantic.mkdir()
            (semantic / "LESSONS.md").write_text(
                "# Lessons\n\n## Auto-promoted entries will be appended below\n",
                encoding="utf-8",
            )
            claim = "Use <SHA> and A & B outside code, keep `<x> & y` literal, and preserve &lt;tag&gt;."
            row = {
                "id": "lesson_escape_roundtrip",
                "claim": claim,
                "status": "accepted",
                "supersedes": None,
                "accepted_at": "2026-12-12T00:00:00+00:00",
            }
            (semantic / "lessons.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")

            first = render_lessons.render_lessons_as_text(str(semantic))
            self.assertIn("&lt;SHA&gt; and A &amp; B outside code", first)
            self.assertIn("`<x> & y`", first)
            self.assertIn("&amp;lt;tag&amp;gt;", first)

            # Rendering twice must not re-migrate any bullet into lessons.jsonl
            second = render_lessons.render_lessons_as_text(str(semantic))
            self.assertEqual(second, first)
            self.assertEqual(len(render_lessons.load_lessons(str(semantic))), 1)

            # Exact inverse
            self.assertEqual(render_lessons.md_unescape(render_lessons.md_escape(claim)), claim)

            # recall._load_markdown_fallback restores original unescaped claim
            orig_md = recall.LESSONS_MD
            try:
                recall.LESSONS_MD = str(semantic / "LESSONS.md")
                fallback_rows = recall._load_markdown_fallback()
            finally:
                recall.LESSONS_MD = orig_md
            self.assertEqual(len(fallback_rows), 1)
            self.assertEqual(fallback_rows[0]["claim"], claim)


if __name__ == "__main__":
    unittest.main()
