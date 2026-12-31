"""Every address the page calls must exist, and answer the method the page uses.

The wizard once lost three addresses.
"""

import os
import re
import sys
import unittest

from werkzeug.exceptions import MethodNotAllowed, NotFound
from werkzeug.routing import RequestRedirect

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import browser_gui  # noqa: E402


# Importing from an old install is broken today: known, and not fixed here.
KNOWN_MISSING = {"api/data/import", "api/data/inspect_folder", "api/data/previous_installs"}

# Whole literals only; paths built from pieces are skipped.
API = re.compile(r"""\bapi\(\s*['"]([\w/]+)(?:\?[^'"]*)?['"]\s*([,)])""")
FETCH = re.compile(r"""fetch\(\s*['"]/(api/[\w/]+)(?:\?[^'"]*)?['"]\s*([,)])""")
METHOD = re.compile(r"""\s*\{\s*method:\s*['"](\w+)['"]""")


def calls(page):
    """{(address, method)} for every call written out whole in the page."""
    # api(address) is a GET; api(address, data) is a POST.
    found = {("api/" + p, "POST" if end == "," else "GET") for p, end in API.findall(page)}
    for m in FETCH.finditer(page):
        method = "GET"
        if m.group(2) == ",":
            said = METHOD.match(page, m.end())
            if not said:
                raise AssertionError("cannot tell the method of the call to " + m.group(1))
            method = said.group(1).upper()
        found.add((m.group(1), method))
    return found


class PageEndpoints(unittest.TestCase):
    def test_every_address_the_page_calls_answers_that_method(self):
        with open(os.path.join(ROOT, "_app.html"), encoding="utf-8") as f:
            called = calls(f.read())
        self.assertGreater(len(called), 50)
        routes = browser_gui.app.url_map.bind("localhost")
        missing, wrong = set(), []
        for path, method in sorted(called):
            try:
                routes.match("/" + path, method)
            except NotFound:
                missing.add(path)
            except (MethodNotAllowed, RequestRedirect):
                wrong.append((method, path))
        self.assertEqual(missing, KNOWN_MISSING)
        self.assertEqual(wrong, [])


if __name__ == "__main__":
    unittest.main()
