"""Public activation routes must survive the combined site deployment layout."""
from pathlib import Path
import tempfile
import unittest
from scripts.check_site_links import check


class SiteLinksTest(unittest.TestCase):
    def test_localized_reference_links_assets_and_anchors(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "zh-CN").mkdir()
            (root / "reference").mkdir()
            (root / "image.svg").write_text('<svg/>')
            (root / "index.html").write_text('<a href="/OptPilot/zh-CN/">中文</a>')
            page = root / "zh-CN/index.html"
            page.write_text('<a href="https://minds-thu.github.io/OptPilot/reference/#install">Guide</a><img src="../image.svg">')
            (root / "reference/index.html").write_text('<h1 id="install">Install</h1>')
            self.assertEqual(check(root), [])
            page.write_text('<a href="/OptPilot/reference/#missing">Bad anchor</a><img src="../missing.png">')
            errors = check(root)
            self.assertEqual(len(errors), 2)
            self.assertTrue(any('missing anchor' in error for error in errors))

    def test_empty_site_is_not_a_passing_check(self):
        with tempfile.TemporaryDirectory() as temp:
            self.assertEqual(check(temp), ["No built HTML pages found."])
