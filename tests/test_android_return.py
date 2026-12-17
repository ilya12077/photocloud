import time
import unittest
from types import SimpleNamespace
from urllib.parse import urlsplit, parse_qs

from fastapi import Request
from fastapi.responses import RedirectResponse
from test_offline import production_function


class AndroidOAuthTests(unittest.TestCase):
    def test_return_is_scoped_to_app_provider_and_state_cookie(self):
        config = SimpleNamespace(public_url="https://another.example")
        saved = {}
        scope = dict(S=config, time=time, Request=Request, _android_oauth=saved,
                     OAUTH_COOKIE="oauth", RedirectResponse=RedirectResponse, no_store=lambda r: r)
        remember = production_function("app/main.py", "_remember_android", globals_=scope)
        callback = production_function("app/main.py", "_android_return", globals_=scope)
        request = SimpleNamespace(headers={"user-agent": "Android; wv)"}, cookies={},
                                  query_params={"state": "test", "code": "a+b", "extra": "ignore"})
        remember(request, "google", "test")
        self.assertFalse(saved)
        config.public_url = "https://photocloud.bestserverever.ru"
        remember(request, "google", "test")
        self.assertIsNone(callback(request, "yandex"))
        url = urlsplit(callback(request, "google").headers["location"])
        self.assertEqual(url.path, "/android/return")
        self.assertFalse(url.query)
        self.assertEqual(parse_qs(url.fragment.split("?")[1]), {"state": ["test"], "code": ["a+b"]})
        request.cookies["oauth"] = "test"
        self.assertIsNone(callback(request, "google"))
        self.assertFalse(saved)
