import unittest

from modules.ms_http_login import pw_cookies_from_jar


class _Cookie:
    def __init__(self, name, value, domain, path="/"):
        self.name = name
        self.value = value
        self.domain = domain
        self.path = path


class HttpLoginCookieTests(unittest.TestCase):
    def test_host_prefixed_cookie_is_written_with_url(self):
        cookies = pw_cookies_from_jar([
            _Cookie("__Host-MSAAUTH", "token", ".login.live.com"),
        ])
        self.assertEqual(cookies, [{
            "name": "__Host-MSAAUTH", "value": "token",
            "url": "https://login.live.com/", "secure": True,
        }])

    def test_regular_cookie_keeps_domain_and_path(self):
        cookies = pw_cookies_from_jar([
            _Cookie("MSPAuth", "token", ".signup.azure.com", "/api"),
        ])
        self.assertEqual(cookies, [{
            "name": "MSPAuth", "value": "token",
            "domain": ".signup.azure.com", "path": "/api", "secure": True,
        }])


if __name__ == "__main__":
    unittest.main()
