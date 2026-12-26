"""Virtual-time scheduling tests. No clocks are slept and all HTTP is synthetic."""
import unittest

from .fakes import World


class Schedule(unittest.TestCase):
    def setUp(self):
        self.w = World()
        self.addCleanup(self.w.close)
        self.w.telegram.fail["getUpdates"] = self.long_poll

    def long_poll(self, body):
        self.w.clock.sleep(body["timeout"])
        return {"ok": True, "result": []}

    def test_thirty_second_schedule_can_poll_at_forty_seconds(self):
        due = self.w.bot.step(float("-inf"), 30, self.w.clock, self.w.clock.sleep)
        self.assertEqual((due, self.w.clock.now), (30, 20))
        # Requests arrive after the initial snapshot, before the next service poll.
        self.w.seerr.add(1)
        self.w.spokarr.add("a1")
        due = self.w.bot.step(due, 30, self.w.clock, self.w.clock.sleep)
        self.assertEqual(self.w.clock.now, 40)
        self.assertEqual(self.w.telegram.sent, [])
        self.w.bot.step(due, 30, self.w.clock, self.w.clock.sleep)
        self.assertEqual(len(self.w.telegram.sent), 2)

    def test_serial_seerr_details_and_issues_delay_spokarr_and_next_poll(self):
        self.w.seerr.add(1)
        self.w.spokarr.add("a1")
        seen = []
        handler = self.w.seerr_http.opener.handler

        def slow_seerr(method, path, query, body):
            if path == "/api/v1/movie/501":
                self.w.clock.sleep(15)
            if path == "/api/v1/issue":
                self.w.clock.sleep(10)
            return handler(method, path, query, body)

        self.w.seerr_http.opener.handler = slow_seerr
        self.w.telegram.fail["sendMessage"] = lambda body: seen.append(self.w.clock.now)
        due = self.w.bot.step(float("-inf"), 30, self.w.clock, self.w.clock.sleep)
        self.assertEqual(seen, [15, 25])
        self.assertEqual(due, 55)  # Interval starts after all service work completes.

    def test_a_slow_decision_blocks_service_polling_in_the_same_worker(self):
        self.w.seerr.add(1)
        self.w.bot.poll()
        decide = self.w.services["seerr"].decide

        def slow_decision(*args):
            self.w.clock.sleep(180)
            return decide(*args)

        self.w.services["seerr"].decide = slow_decision
        self.w.telegram.fail.pop("getUpdates")
        before = self.w.spokarr_http.opener.count("GET", "/api/requests")
        self.w.tap()
        self.assertEqual(self.w.clock.now, 180)
        self.assertEqual(self.w.spokarr_http.opener.count("GET", "/api/requests"), before)
