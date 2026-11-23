import unittest

import config
from modules.pipeline import DynamicProxyBridge
from utils.xray_proxy import parse_socks5_url


class ProxyPoolFormatAutoDetectionTests(unittest.TestCase):
    def test_standard_and_alias_schemes(self):
        raw = """
        HTTP://1.2.3.4:8080/
        socks5h://user:pass@5.6.7.8:1080
        socks4a://9.10.11.12:1080
        socks://13.14.15.16:1080
        """
        self.assertEqual(
            config.parse_proxy_list(raw),
            [
                "http://1.2.3.4:8080",
                "socks5://user:pass@5.6.7.8:1080",
                "socks4://9.10.11.12:1080",
                "socks5://13.14.15.16:1080",
            ],
        )

    def test_four_part_formats_and_special_passwords(self):
        raw = "\n".join([
            "1.2.3.4:8080:myuser:mypwd",
            "myuser:mypwd:5.6.7.8:1080",
            "socks5://9.10.11.12:1080:u:p:a:s:s",
            "13.14.15.16|3128|user|p@ss#1",
            "user:p@ss#2@17.18.19.20:8888",
        ])
        parsed = config.parse_proxy_list(raw)
        self.assertEqual(
            parsed,
            [
                "http://myuser:mypwd@1.2.3.4:8080",
                "http://myuser:mypwd@5.6.7.8:1080",
                "socks5://u:p%3Aa%3As%3As@9.10.11.12:1080",
                "http://user:p%40ss%231@13.14.15.16:3128",
                "http://user:p%40ss%232@17.18.19.20:8888",
            ],
        )

        # Verify downstream bridge & xray parser unquote special characters properly
        bridge = DynamicProxyBridge(parsed[3])
        self.assertEqual(bridge._user, "user")
        self.assertEqual(bridge._pwd, "p@ss#1")
        socks_info = parse_socks5_url(parsed[2])
        self.assertEqual(socks_info["user"], "u")
        self.assertEqual(socks_info["pass"], "p:a:s:s")

    def test_whitespace_colon_prefix_ipv6_comments_and_json(self):
        raw = """
        # 注释行
        1. 1.2.3.4 8080 user pass
        2) socks5 5.6.7.8 1080 u2 p2
        - socks5:9.10.11.12:1080:u3:p3 # 行尾注释
        [2001:db8::1]:8080
        """
        self.assertEqual(
            config.parse_proxy_list(raw),
            [
                "http://user:pass@1.2.3.4:8080",
                "socks5://u2:p2@5.6.7.8:1080",
                "socks5://u3:p3@9.10.11.12:1080",
                "http://[2001:db8::1]:8080",
            ],
        )

        json_raw = '[{"host": "1.2.3.4", "port": 1080, "username": "a", "password": "b", "type": "socks5"}, "5.6.7.8:8080"]'
        self.assertEqual(
            config.parse_proxy_list(json_raw),
            ["socks5://a:b@1.2.3.4:1080", "http://5.6.7.8:8080"],
        )

    def test_multiple_proxies_on_same_line_separated_by_spaces(self):
        self.assertEqual(
            config.parse_proxy_list("1.1.1.1:80 2.2.2.2:8080:u:p"),
            ["http://1.1.1.1:80", "http://u:p@2.2.2.2:8080"],
        )


if __name__ == "__main__":
    unittest.main()
