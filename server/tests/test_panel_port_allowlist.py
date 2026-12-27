import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app import audio_sources
from app.audio_sources import ScriptError


class PanelPortAllowlistTest(unittest.TestCase):
    def test_exact_panel_host_port_allowed(self):
        url = "http://154.217.245.200:5000/api?action=source_runtime_config"
        self.assertEqual(audio_sources.validate_public_url(url), url)

    def test_other_nonstandard_ports_still_refused(self):
        for url in (
            "http://154.217.245.200:5001/api",
            "http://8.8.8.8:5000/api",
            "https://8.8.8.8:8443/api",
        ):
            with self.assertRaises(ScriptError, msg=url):
                audio_sources.validate_public_url(url)

    def test_direct_script_link_still_https_standard_port(self):
        for url in (
            "http://154.217.245.200:5000/key/source/x.js",
            "https://154.217.245.200:5000/key/source/x.js",
        ):
            with self.assertRaises(ScriptError, msg=url):
                audio_sources.validate_direct_script_url(url)


if __name__ == "__main__":
    unittest.main()
