"""The legacy one-shot web LINE route must remain disabled."""
import unittest
from unittest.mock import patch

import main


class TestWebOnce(unittest.TestCase):
    def test_legacy_send_route_is_disabled_without_mutation(self):
        main._line_indicator_test_sent = False
        with patch.object(main, "LINE_TOKEN", "fake-token"), \
             patch.object(main, "GROUP_ID", "fake-group"), \
             patch.object(main.requests, "post") as send:
            client = main.app.test_client()
            first = client.get("/audit/line-indicator-once-20261026-5e91b7")
            second = client.get("/audit/line-indicator-once-20261026-5e91b7")

        self.assertEqual(first.status_code, 410)
        self.assertEqual(first.json["error"], "LEGACY_LINE_PUSH_DISABLED")
        self.assertEqual(second.status_code, 410)
        self.assertEqual(second.json["error"], "LEGACY_LINE_PUSH_DISABLED")
        self.assertFalse(main._line_indicator_test_sent)
        send.assert_not_called()


if __name__ == "__main__":
    unittest.main()
