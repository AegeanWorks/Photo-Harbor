"""Static contract between the gallery script and its page (stdlib only).

A UI bug such as an API endpoint with no control that calls it is invisible to
string-presence tests: both the endpoint and the button may exist, but nothing
ties them together. This module parses the shipped ``app.js`` and ``index.html``
and checks that every user-triggered POST endpoint is reachable from a control
or the startup block, and that every control referenced by a wired handler
still exists in the page. No JavaScript runtime or third-party dependency is
needed, so the project keeps its stdlib-only promise.
"""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP_JS = ROOT / "photo_harbor" / "web" / "app.js"
INDEX_HTML = ROOT / "photo_harbor" / "web" / "index.html"

# Top-level function declarations, including `async function`.
FUNCTION = re.compile(r"^(?:async\s+)?function\s+([A-Za-z_$][\w$]*)\s*\(", re.M)
POST = re.compile(r"\bpost\(\s*[\"'](/api/[^\"'?`]+)[\"']")
LISTENER = re.compile(r"addEventListener\(\s*[\"'][^\"']+[\"']\s*,\s*([^)]*)\)", re.S)
CALL = re.compile(r"\b([A-Za-z_$][\w$]*)\s*\(")
IDENT = re.compile(r"\b[A-Za-z_$][\w$]*\b")
CONTROL = re.compile(r"\$\(\s*[\"']([^\"']+)[\"']\s*\)")


def _functions(script):
    """Return {name: (start, end)} for each top-level function."""
    found = list(FUNCTION.finditer(script))
    return {
        m.group(1): (m.start(), found[i + 1].start() if i + 1 < len(found) else len(script))
        for i, m in enumerate(found)
    }


def _enclosing(functions, position):
    owner, start = None, -1
    for name, (a, _b) in functions.items():
        if a <= position and a > start:
            owner, start = name, a
    return owner


def _wired_functions(script, functions):
    """Function names reachable from a listener or the startup block.

    Listener arguments may be a plain name (``click, save``) or an inline arrow
    that calls one (``click, () => bulkFavorite(true)``). The bottom of the
    script calls the wiring helpers and ``start()`` once; those are entry points
    too. One transitive level covers helpers such as ``bulkAlbum`` that are
    called by a listener's handler.
    """
    names = set(functions)
    wired = set()
    for m in LISTENER.finditer(script):
        # Bare names (`click, save`) and inline arrows (`click, () => save(1)`)
        # both name a handler; CALL alone would miss the first form.
        for name in IDENT.findall(m.group(1)):
            if name in names:
                wired.add(name)
    tail = script[max(0, len(script) - 1500):]
    for name in CALL.findall(tail):
        if name in names:
            wired.add(name)
    for _ in range(3):  # fixed point over the call graph
        for name in list(wired):
            a, b = functions[name]
            for called in CALL.findall(script[a:b]):
                if called in names:
                    wired.add(called)
    return wired


class UiContractTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.script = APP_JS.read_text(encoding="utf-8")
        cls.page = INDEX_HTML.read_text(encoding="utf-8")
        cls.functions = _functions(cls.script)
        cls.ids = set(re.findall(r'id="([^"]+)"', cls.page))
        cls.wired = _wired_functions(cls.script, cls.functions)

    def test_every_post_endpoint_is_reachable_from_a_control_or_startup(self):
        unwired = []
        for m in POST.finditer(self.script):
            endpoint = m.group(1)
            owner = _enclosing(self.functions, m.start())
            if owner not in self.wired:
                line = self.script.count("\n", 0, m.start()) + 1
                unwired.append(f"{endpoint} at app.js:{line} in {owner}")
        self.assertEqual(unwired, [],
                         "POST endpoints with no UI path:\n  " + "\n  ".join(unwired))

    def test_controls_referenced_by_wired_handlers_exist_in_the_page(self):
        missing = set()
        for name in self.wired:
            a, b = self.functions[name]
            for control in CONTROL.findall(self.script[a:b]):
                if control not in self.ids:
                    missing.add(f"{name} -> #{control}")
        self.assertEqual(sorted(missing), [],
                         "handlers reference controls absent from index.html:\n  "
                         + "\n  ".join(sorted(missing)))

    def test_the_cancel_endpoint_is_part_of_the_contract(self):
        # The regression that motivated this file: /api/similar/cancel existed
        # in app.py from e30d67e but no control called it for a whole release.
        self.assertIn("/api/similar/cancel", POST.findall(self.script))
        self.assertIn("similar-cancel", self.ids)
        self.assertIn("cancelSimilarBuild", self.wired)


if __name__ == "__main__":
    unittest.main()
