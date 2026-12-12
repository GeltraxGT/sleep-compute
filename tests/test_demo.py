import pathlib
import re
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
WEB = ROOT / "web"
DEMO_FILES = [WEB / "index.html", WEB / "sleep.js", WEB / "style.css", ROOT / "index.html"]


def read(path):
    return path.read_text(encoding="utf-8")


class DemoFilesTest(unittest.TestCase):
    def test_demo_files_exist(self):
        for path in DEMO_FILES:
            self.assertTrue(path.is_file(), f"missing demo file: {path}")
            self.assertGreater(path.stat().st_size, 0, f"empty demo file: {path}")

    def test_no_external_urls(self):
        external = re.compile(
            r"https?://|//cdn\.|src\s*=\s*[\"']//|href\s*=\s*[\"']//|@import|url\(\s*[\"']?https?",
            re.IGNORECASE,
        )
        for path in DEMO_FILES:
            self.assertIsNone(
                external.search(read(path)),
                f"external resource reference in {path}",
            )

    def test_simulation_label_present(self):
        html = read(WEB / "index.html")
        self.assertIn("In-browser simulation", html)
        self.assertIn("not a real device fleet", html)
        self.assertIn("unverified", html)  # redundancy=1 honesty note

    def test_key_element_ids_present(self):
        html = read(WEB / "index.html")
        for element_id in [
            "loading",
            "play-pause",
            "step",
            "reset",
            "churn",
            "redundancy",
            "device-grid",
            "counters",
            "count-completed",
            "count-cost",
            "count-cloud-only",
            "count-wasted",
            "count-migrations",
            "event-log",
            "sim-status",
            "tick-display",
        ]:
            self.assertIn(f'id="{element_id}"', html, f"missing id: {element_id}")

    def test_root_index_redirects_to_web(self):
        root = read(ROOT / "index.html")
        self.assertIn("web/", root)
        self.assertRegex(root, r"refresh|location\.replace")

    def test_accessibility_and_loading_hooks(self):
        html = read(WEB / "index.html")
        js = read(WEB / "sleep.js")
        css = read(WEB / "style.css")
        self.assertIn('aria-live="polite"', html)
        self.assertIn("prefers-reduced-motion", css)
        self.assertIn("prefers-reduced-motion", js)
        self.assertIn("data:image/svg+xml", html)  # inline SVG favicon
        # Status in words, not colour alone.
        self.assertIn("Asleep — computing", js)
        self.assertIn("Awake — not computing", js)

    def test_contract_rules_mirrored(self):
        js = read(WEB / "sleep.js")
        for token in [
            "CHECKPOINT_INTERVAL = 10",
            "ESCALATE_BEFORE = 5",
            "migrated",
            "escalated to the cloud",
            "wasted",
            "makeRng(42)",  # deterministic seeded RNG
        ]:
            self.assertIn(token, js, f"missing simulation rule token: {token}")


if __name__ == "__main__":
    unittest.main()
