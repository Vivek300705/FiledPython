import json
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

import filed_dev
from filed_dev import BatchError, Filed, FiledError

calls, answers = [], []


class Handler(BaseHTTPRequestHandler):
    def _any(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        calls.append((self.command, self.path, json.loads(body) if body else None, dict(self.headers)))
        answer = answers.pop(0)
        if answer == "lost":
            return self.connection.close()
        status, body, *headers = answer
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        for name, value in (headers[0] if headers else {}).items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    do_GET = do_POST = _any

    def log_message(self, *args):
        pass


def ok(data, **meta):
    return 200, {"data": data, "meta": meta}


def failed(status, code="x", headers=None, **more):
    return status, {"error": {"code": code, "message": "No", **more}}, headers or {}


class Test(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.filed = Filed("fd_test_x", f"http://127.0.0.1:{cls.server.server_port}/api/v1", timeout=5)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        calls.clear()
        answers.clear()
        patch = mock.patch.object(filed_dev.time, "sleep")
        self.sleep = patch.start()
        self.addCleanup(patch.stop)

    def paths(self):
        return [path for _, path, _, _ in calls]

    def test_a_search_and_its_filters(self):
        answers.append(ok([{"id": "ent_1"}], total=1, limit=10, offset=0, coverage="indexed"))
        page = self.filed.search("A & B", state="FL", exact=True, record_class=["license", "filing_event"], officer=None)
        self.assertEqual(page, [{"id": "ent_1"}])
        self.assertTrue(page.complete)
        self.assertEqual(self.paths(), ["/api/v1/search?name=A+%26+B&state=FL&exact=true&record_class=license%2Cfiling_event"])
        self.assertEqual(calls[0][3]["Authorization"], "Bearer fd_test_x")

    def test_an_empty_page_says_whether_filed_looked_everywhere(self):
        answers.extend([ok([], coverage="partial"), ok([], partial=True, statesFailed=["FL"]), ok([], partial=False)])
        self.assertFalse(self.filed.search("a", state="WY").complete)
        page = self.filed.search("a")
        self.assertFalse(page.complete)
        self.assertEqual(page.meta["statesFailed"], ["FL"])
        self.assertTrue(self.filed.search("a").complete)

    def test_mistakes_are_found_before_they_cost_credits(self):
        for call in (self.filed.search, self.filed.sec, self.filed.lobbying, self.filed.contracts, lambda: self.filed.entity(".."), lambda: self.filed.batch([{"name": "a"}, {"state": "FL"}])):
            with self.assertRaises(ValueError):
                call()
        self.assertEqual(calls, [])

    def test_an_entity(self):
        answers.extend([(200, {"data": {"id": "NY:1"}}), (200, {"data": {}})])
        self.assertEqual(self.filed.entity("NY:1", include=["federal", "sam"]), {"id": "NY:1"})
        self.filed.entity("a/b")
        self.assertEqual(self.paths(), ["/api/v1/entity/NY:1?include=federal%2Csam", "/api/v1/entity/a%2Fb"])

    def test_pages_of_every_kind_stop(self):
        answers.extend([ok([1, 2], limit=2, offset=0, total=9), ok([3], limit=2, offset=2, total=9)])
        self.assertEqual([list(p) for p in self.filed.pages(self.filed.search, "a", state="FL", limit=2)], [[1, 2], [3]])
        answers.extend([ok([1], hasMore=True, offset=0, limit=1), ok([2], hasMore=False, offset=1, limit=1)])
        self.assertEqual([list(p) for p in self.filed.pages(self.filed.sec, "a", limit=1)], [[1], [2]])
        answers.extend([ok([1], hasNext=True, page=1), ok([2], hasNext=False, page=2)])
        self.assertEqual([list(p) for p in self.filed.pages(self.filed.contracts, "a")], [[1], [2]])
        self.assertEqual(self.paths(), ["/api/v1/search?name=a&state=FL&limit=2", "/api/v1/search?name=a&state=FL&limit=2&offset=2", "/api/v1/sec/search?q=a&limit=1", "/api/v1/sec/search?q=a&limit=1&offset=1", "/api/v1/contracts/search?recipient=a", "/api/v1/contracts/search?recipient=a&page=2"])

    def test_a_batch_is_sent_in_groups_of_25_and_keeps_paid_answers(self):
        queries = [{"name": str(i), "include": ["federal"]} for i in range(60)]
        answers.extend((200, {"results": [{"n": n}] * n}) for n in (25, 25, 10))
        self.assertEqual(len(self.filed.batch(iter(queries))), 60)
        self.assertEqual([len(body["queries"]) for _, _, body, _ in calls], [25, 25, 10])
        self.assertEqual(calls[0][2]["queries"][0], {"name": "0", "include": "federal"})
        self.assertEqual(queries[0]["include"], ["federal"])
        answers.extend([(200, {"results": [1] * 25}), failed(403, "tier_insufficient")])
        with self.assertRaises(BatchError) as caught:
            self.filed.batch(queries)
        self.assertEqual((len(caught.exception.results), caught.exception.status), (25, 403))

    def test_free_failures_are_tried_again_but_a_lost_answer_is_not(self):
        answers.extend([failed(502), failed(503, headers={"Retry-After": "7"}), ok([])])
        self.filed.search("a")
        self.assertEqual(len(calls), 3)
        self.assertEqual(self.sleep.call_args[0][0], 7)
        for answer, status in (("lost", None), (failed(504, "timeout", {"Retry-After": "5"}), 504), (failed(400), 400)):
            calls.clear()
            answers.append(answer)
            with self.assertRaises(FiledError) as caught:
                self.filed.search("a")
            self.assertEqual((caught.exception.status, len(calls)), (status, 1))

    def test_a_rate_limit_is_waited_out_in_seconds_or_milliseconds(self):
        for scale in (1, 1000):
            answers.extend([failed(429, headers={"X-RateLimit-Reset": str(int((time.time() + 20) * scale))}), ok([])])
            self.filed.search("a")
            self.assertAlmostEqual(self.sleep.call_args[0][0], 20, delta=2)

    def test_used_up_credits_are_not_waited_for(self):
        answers.append(failed(429, "rate_limit_exceeded", {"X-RateLimit-Reset": "1"}, reset="2027-02-01T00:00:00Z"))
        with self.assertRaises(FiledError) as caught:
            self.filed.search("a")
        self.assertEqual(caught.exception.body["error"]["reset"], "2027-02-01T00:00:00Z")
        self.sleep.assert_not_called()

    def test_strange_answers_and_redirects_are_errors_without_the_key(self):
        for answer in ((200, b"<html>"), (302, b"", {"Location": "http://127.0.0.1:1/"})):
            calls.clear()
            answers.append(answer)
            with self.assertRaises(FiledError) as caught:
                self.filed.search("a")
            self.assertEqual(len(calls), 1)
            self.assertNotIn("fd_test_x", str(caught.exception))
        for key in ("", None, "fd_live_secret\n", "a b"):
            with self.assertRaises(ValueError) as caught:
                Filed(key)
            self.assertNotIn("secret", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
