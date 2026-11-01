"""The command-line client (src/ws_demo.py): its pure parts; a live run is in docs/REALTIME.md."""

import unittest

import ws_demo


class WsDemoTests(unittest.TestCase):
    def test_the_socket_url_follows_the_api_scheme(self):
        self.assertEqual(ws_demo.socket_url("http://127.0.0.1:8000"), "ws://127.0.0.1:8000/api/v1/ws")
        self.assertEqual(ws_demo.socket_url("https://claims.example.org/"), "wss://claims.example.org/api/v1/ws")
        with self.assertRaises(SystemExit):
            ws_demo.socket_url("ftp://example.org")

    def test_topics_and_printed_lines(self):
        self.assertEqual(ws_demo.parse_topics(" queue, claim:CG-1 ,,audit"), ["queue", "claim:CG-1", "audit"])
        self.assertEqual(ws_demo.line({"op": "pong"}), '# {"op":"pong"}')
        self.assertEqual(ws_demo.line({"seq": 3, "type": "x", "ts": "t", "data": {}}),
                         '{"seq":3,"type":"x","ts":"t","data":{}}')

    def test_the_last_seq_follows_printed_events(self):
        demo = ws_demo.Demo("http://127.0.0.1:8000", "a@b.org", [], None, False)
        demo.show({"seq": None, "type": "system.heartbeat", "data": {"live": True}})
        self.assertIsNone(demo.last_seq)
        demo.show({"seq": 42, "type": "x", "data": {}})
        self.assertEqual(demo.last_seq, 42)

    def test_a_missing_email_is_refused(self):
        with self.assertRaises(SystemExit):
            ws_demo.main([])
