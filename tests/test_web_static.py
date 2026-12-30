"""Rules for the page that a browser would only show at run time: paths, texts, icons, no HTML strings."""

import json
import re
import unittest
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
WEB = PROJECT / "web"
MANAGER = WEB / "manager"
JS = MANAGER / "js"

# The one place that may turn the author's description into elements.
HTML_ALLOWED = {JS / "ui" / "richtext.js"}
HTML_SINKS = re.compile(r"\b(innerHTML|outerHTML|insertAdjacentHTML|document\.write|createContextualFragment|srcdoc)\b|\beval\(|new Function\(")
IMPORT = re.compile(r"""^import\s+(?:(?P<names>[^"';]+?)\s+from\s+)?"(?P<static>[^"]+)"|\bimport\(\s*"(?P<lazy>[^"]+)"\s*\)""", re.M)
EXPORT = re.compile(r"^export\s+(?:async\s+)?(?:function\*?|const|let|class)\s+([\w$]+)", re.M)
KEY = r'"([\w-]+(?:\.[\w-]+)*)"'
PARAM = re.compile(r"\{(\w+)")

# DESIGN.md 固定用詞: words of the program, not of the user, and names the owner has replaced.
BANNED = re.compile(r"預覽圖|sidecar|metadata|hash|雜湊|語法|佇列|取得資訊|補抓|本地保存", re.I)


def read(path):
    return path.read_text(encoding="utf-8")


def code(path):
    """Source without comments, so an example in a comment is no use of a key."""
    return re.sub(r"/\*.*?\*/|(?<![:\"'\w])//[^\n]*", "", read(path), flags=re.S)


SCRIPTS = sorted(JS.rglob("*.js"))
SOURCES = {path: code(path) for path in SCRIPTS}


class Code(unittest.TestCase):
    def test_no_html_from_strings(self):
        for path in sorted(WEB.rglob("*.js")):
            if path not in HTML_ALLOWED:
                self.assertIsNone(HTML_SINKS.search(read(path)), path)

    def test_imports_exist(self):
        for path, source in SOURCES.items():
            for match in IMPORT.finditer(source):
                name = match["static"] or match["lazy"]
                target = (path.parent / name).resolve()
                with self.subTest(file=path.name, target=name):
                    self.assertTrue(name.startswith("."), "no bare module names without a build step")
                    self.assertTrue(target.is_file(), "missing")
                    names = re.search(r"\{(.*?)\}", match["names"] or "", re.S)
                    wanted = {part.split(" as ")[0].strip() for part in names[1].split(",")} - {""} if names else set()
                    self.assertLessEqual(wanted, set(EXPORT.findall(SOURCES[target])), "not exported")

    def test_index(self):
        html = read(MANAGER / "index.html")
        self.assertNotRegex(html, r"<script(?![^>]*\bsrc=)|\son\w+=|<style", "the CSP blocks inline code")
        paths = re.findall(r'(?:src|href)="(?!data:)([^"]+)"', html)
        self.assertGreater(len(paths), 5)
        for path in paths:
            with self.subTest(path=path):
                prefix, _, name = path.partition("/v{{V}}/")
                self.assertEqual(prefix, "loras-plus/static")
                self.assertTrue((MANAGER / name).is_file(), "missing")
        self.assertEqual({p.name for p in (MANAGER / "css").glob("*.css")} - {Path(p).name for p in paths}, set())

    def test_index_preloads_the_modules_of_main(self):
        """Otherwise a phone waits for one round trip per level of imports."""
        needed, todo = set(), [JS / "main.js"]
        while todo:
            path = todo.pop()
            for name in re.findall(r'^import\s[^;]*?"([^"]+)"', SOURCES[path], re.M):
                target = (path.parent / name).resolve()
                if target not in needed:
                    needed.add(target)
                    todo.append(target)
        listed = re.findall(r'rel="modulepreload" href="loras-plus/static/v\{\{V\}\}/([^"]+)"', read(MANAGER / "index.html"))
        self.assertEqual(sorted(listed), sorted(path.relative_to(MANAGER).as_posix() for path in needed))

    def test_icons_exist(self):
        icons = set(re.findall(r'^  "?([\w-]+)"?:', read(JS / "icons.js"), re.M))
        for path, source in SOURCES.items():
            for name in re.findall(r'\b(?:icon|drawIcon)\(\s*"([\w-]+)"|\bicon: "([\w-]+)"', source):
                self.assertIn(name[0] or name[1], icons, path)

    def test_css_variables_exist(self):
        sheets = "\n".join(read(path) for path in (MANAGER / "css").glob("*.css"))
        known = set(re.findall(r"(--[\w-]+)\s*:", sheets)) | set(re.findall(r'"(--[\w-]+)"', "\n".join(SOURCES.values())))
        self.assertEqual(set(re.findall(r"var\((--[\w-]+)\)", sheets)) - known, set())


class Texts(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.files = {}
        for path in sorted((JS / "i18n").glob("*.js")):
            source = read(path)
            start = source.index("register(") + len("register(")
            # Strict JSON, so this test can read it.
            cls.files[path.name] = json.loads(source[start:source.rindex(")")], object_pairs_hook=cls.unique)
        cls.zh = {key: text for file in cls.files.values() for key, text in file["zh-TW"].items()}

    @staticmethod
    def unique(pairs):
        table = dict(pairs)
        if len(table) != len(pairs):
            keys = [key for key, _ in pairs]
            raise ValueError(f"twice in one table: {sorted({key for key in keys if keys.count(key) > 1})}")
        return table

    def test_both_languages(self):
        for name, file in self.files.items():
            self.assertEqual(set(file), {"zh-TW", "en"}, name)
            self.assertEqual(set(file["zh-TW"]) ^ set(file["en"]), set(), name)
            for key, text in file["zh-TW"].items():
                self.assertTrue(text and file["en"][key], key)
                self.assertEqual(set(PARAM.findall(text)), set(PARAM.findall(file["en"][key])), key)

    def test_no_key_in_two_files(self):
        keys = [key for file in self.files.values() for key in file["zh-TW"]]
        self.assertEqual({key for key in keys if keys.count(key) > 1}, set())

    def test_every_used_key_exists(self):
        for path, source in SOURCES.items():
            for key in re.findall(r"\bt\(\s*" + KEY, source):
                self.assertIn(key, self.zh, path)
            for pair in re.findall(r"\bt\([^()\"`]*\?\s*" + KEY + r"\s*:\s*" + KEY, source):
                self.assertLessEqual(set(pair), set(self.zh), path)

    def test_every_server_error_has_a_text(self):
        for path in sorted((PROJECT / "lmp").glob("*.py")):
            for name in re.findall(r'\b(?:LmpError|_error)\(\s*"(\w+)"', read(path)):
                self.assertIn(f"error.{name}", self.zh, path.name)

    def test_fixed_words(self):
        for key, text in self.zh.items():
            self.assertIsNone(BANNED.search(text), f"{key}: {text}")


if __name__ == "__main__":
    unittest.main()
