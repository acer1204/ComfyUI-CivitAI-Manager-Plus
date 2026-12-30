import json
import shutil
import subprocess
import time
import unittest
from pathlib import Path

import helpers  # noqa: F401  (puts the project on sys.path)
from lmp import lora_syntax
from lmp.lora_syntax import Entry

JS_TESTS = Path(__file__).parent / "js"
CASES = json.loads((JS_TESTS / "syntax_cases.json").read_text(encoding="utf-8"))


class Syntax(unittest.TestCase):
    def test_parse(self):
        for text, expected in CASES["parse"]:
            with self.subTest(text):
                self.assertEqual(lora_syntax.parse(text), [Entry(*fields) for fields in expected])

    def test_format(self):
        for entries, expected in CASES["format"]:
            with self.subTest(expected):
                self.assertEqual(lora_syntax.format([Entry(*fields) for fields in entries]), expected)

    def test_format_and_parse_agree(self):
        for text, _ in CASES["parse"]:
            entries = lora_syntax.parse(text)
            self.assertEqual(lora_syntax.parse(lora_syntax.format(entries)), entries)

    def test_resolve(self):
        for name, files, found, ambiguous in CASES["match"]:
            with self.subTest(name=name, files=files):
                self.assertEqual(lora_syntax.resolve(name, files), (found, ambiguous))

    def test_resolve_in_a_big_library(self):
        files = [f"folder {i % 40}/style number {i}.safetensors" for i in range(20000)]
        started = time.perf_counter()
        for i in range(0, 20000, 600):
            self.assertEqual(lora_syntax.resolve(f"Style number {i}", files)[0], files[i])
        self.assertLess(time.perf_counter() - started, 1)   # takes 0.1 s


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class JavaScript(unittest.TestCase):
    def test_node_suite(self):
        files = sorted(str(path) for path in JS_TESTS.glob("*.test.mjs"))
        self.assertTrue(files)
        done = subprocess.run(["node", "--test", *files], capture_output=True, encoding="utf-8", timeout=60)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)


if __name__ == "__main__":
    unittest.main()
