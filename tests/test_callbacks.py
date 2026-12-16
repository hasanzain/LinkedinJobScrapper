import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from kerjaradar.callbacks import CallbackNotAllowed, CallbackSender, validate_callback_url

from tests.helpers import ScriptedCollector, ServicesFixture, job, wait_for


class Receiver(BaseHTTPRequestHandler):
    statuses: list = []
    received: list = []

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        Receiver.received.append((self.path, json.loads(body)))
        status = Receiver.statuses.pop(0) if Receiver.statuses else 200
        self.send_response(status)
        if status in (301, 302):
            self.send_header("Location", "http://evil.test/steal")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *_):
        pass


class CallbackTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Receiver)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.url = f"http://127.0.0.1:{cls.server.server_port}/webhook-waiting/123"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        Receiver.statuses = []
        Receiver.received = []
        self.records = []
        self.sender = CallbackSender(
            {"127.0.0.1"},
            lambda run_id: {"id": run_id},
            lambda *args: self.records.append(args),
            retry_delays=(0, 0, 0),
            sleep=lambda _: None,
        )

    def test_delivered(self):
        self.assertTrue(self.sender.send("r1", self.url))
        self.assertEqual(Receiver.received, [("/webhook-waiting/123", {"id": "r1"})])
        self.assertEqual(self.records, [("r1", "delivered", 1, None)])

    def test_retries_then_succeeds(self):
        Receiver.statuses = [500, 404]
        self.assertTrue(self.sender.send("r2", self.url))
        self.assertEqual(len(Receiver.received), 3)
        self.assertEqual(self.records, [("r2", "delivered", 3, None)])

    def test_gives_up_after_three_retries(self):
        Receiver.statuses = [500, 500, 500, 500]
        self.assertFalse(self.sender.send("r3", self.url))
        self.assertEqual(self.records, [("r3", "failed", 4, "HTTP 500")])

    def test_redirects_are_not_followed(self):
        Receiver.statuses = [302, 302, 302, 302]
        self.assertFalse(self.sender.send("r4", self.url))
        self.assertEqual(len(Receiver.received), 4)
        self.assertEqual(self.records[-1][1], "failed")

    def test_unreachable_host_fails(self):
        sender = CallbackSender({"127.0.0.1"}, lambda run_id: {}, lambda *a: self.records.append(a),
                                retry_delays=(), timeout=1)
        self.assertFalse(sender.send("r5", "http://127.0.0.1:1/x"))
        self.assertEqual(self.records[0][:3], ("r5", "failed", 1))

    def test_allowlist(self):
        self.assertEqual(validate_callback_url("http://n8n.lan:5678/x", {"n8n.lan"}), "http://n8n.lan:5678/x")
        for url, hosts in (
            ("http://evil.test/x", {"n8n.lan"}),
            ("http://n8n.lan/x", set()),
            ("ftp://n8n.lan/x", {"n8n.lan"}),
            ("http://user:pw@n8n.lan/x", {"n8n.lan"}),
            ("http://n8n.lan.evil.test/x", {"n8n.lan"}),
        ):
            with self.subTest(url=url), self.assertRaises(CallbackNotAllowed):
                validate_callback_url(url, hosts)
        self.assertFalse(self.sender.send("r6", "http://evil.test/x"))
        self.assertEqual(self.records[-1][1], "rejected")

    def test_run_finish_posts_summary(self):
        fx = ServicesFixture(ScriptedCollector({"backend": [job("1")]}))
        try:
            fx.services.store.create_search({"name": "Backend", "keywords": "backend"})
            run = fx.services.runner.start(callback_url=self.url)
            self.assertTrue(wait_for(lambda: Receiver.received))
            path, body = Receiver.received[0]
            self.assertEqual(body["id"], run["id"])
            self.assertEqual(body["event"], "run.finished")
            self.assertEqual(body["status"], "completed")
            self.assertEqual(body["jobs_url"], f"/api/jobs?run_id={run['id']}&only_new=true")
            self.assertEqual(body["items"][0]["search_name"], "Backend")
            self.assertTrue(wait_for(lambda: fx.services.store.get_run(run["id"])["callback"]["status"] == "delivered"))
        finally:
            fx.close()


if __name__ == "__main__":
    unittest.main()
