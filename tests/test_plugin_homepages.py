import unittest
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit

from backend.api.router import get_plugins
from backend.plugins.base import BaseExtractor
from backend.plugins.manager import PluginManager


class PluginHomepageTests(unittest.TestCase):
    def test_plugin_listing_links_to_site_roots(self):
        manager = PluginManager()
        manager.load_plugins()
        with patch("backend.api.router.DownloadManager.get_instance", return_value=SimpleNamespace(plugin_manager=manager)):
            plugins = get_plugins()["plugins"]
        homepages = {plugin["name"]: plugin["homepage"] for plugin in plugins}
        self.assertEqual(len(homepages), len(plugins))
        self.assertNotIn("PlayerConfigExtractor", homepages)
        self.assertEqual(homepages["BoyfriendTVExtractor"], "https://www.boyfriend.tv/")
        self.assertEqual(homepages["HentaiReadExtractor"], "https://hentairead.moe/")
        self.assertEqual(homepages["NHentaiExtractor"], "https://nhentai.net/")
        self.assertEqual(homepages["PornHubExtractor"], "https://www.pornhub.com/")
        self.assertEqual(homepages["TwitterExtractor"], "https://x.com/")
        for plugin in plugins:
            with self.subTest(name=plugin["name"]):
                parts = urlsplit(plugin["homepage"])
                self.assertEqual((parts.scheme, parts.path, parts.query, parts.fragment), ("https", "/", "", ""))
                self.assertIn(parts.hostname.removeprefix("www."), [rule.split("/")[0] for rule in plugin["urls"]])

    def test_invalid_rules_do_not_produce_links(self):
        class SampleExtractor(BaseExtractor):
            pass

        for rule in ("", "javascript:alert(1)", "user@site.example", "site.example?other", "//evil.invalid"):
            SampleExtractor.URLS = [rule]
            self.assertIsNone(SampleExtractor.homepage())
