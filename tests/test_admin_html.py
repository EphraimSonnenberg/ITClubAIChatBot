"""admin.html must never put Discord text, profile names or config values
into the page as HTML, and must send JSON with the right Content-Type."""

import re
import unittest

from helpers import ROOT

HTML = (ROOT / "admin.html").read_text(encoding="utf-8")
SCRIPT = HTML[HTML.index("<script>"):]
# drop // comments so the explanatory comment doesn't count
CODE = re.sub(r"//[^\n]*", "", SCRIPT)


class AdminHtml(unittest.TestCase):
    def test_no_raw_html_sinks(self):
        for sink in (r"\.innerHTML\s*[+]?=", r"\.outerHTML\s*=", r"insertAdjacentHTML",
                     r"document\.write"):
            self.assertIsNone(re.search(sink, CODE), sink)

    def test_no_inline_handlers_built_from_data(self):
        # e.g. onclick="removeProfile('${name}')" lets a mode name run script
        self.assertIsNone(re.search(r"on\w+=\\?['\"][^'\"]*\$\{", CODE))

    def test_esc_helper_escapes_everything(self):
        m = re.search(r"function esc\(s\) \{(.*?)\n\}", SCRIPT, re.S)
        self.assertIsNotNone(m)
        for ch in ("&amp;", "&lt;", "&gt;", "&quot;", "&#39;"):
            self.assertIn(ch, m.group(1))

    def test_every_fetch_sends_json_content_type(self):
        # only two raw fetch() calls: the api() wrapper and the login form,
        # and both set Content-Type: application/json for POSTs
        self.assertEqual(len(re.findall(r"\bfetch\(", CODE)), 2)
        self.assertEqual(len(re.findall(r"'Content-Type': 'application/json'", CODE)), 2)

    def test_login_screen_present(self):
        self.assertIn('id="login"', HTML)
        self.assertIn("/admin/login", CODE)
        self.assertIn("r.status === 401", CODE)


if __name__ == "__main__":
    unittest.main()
