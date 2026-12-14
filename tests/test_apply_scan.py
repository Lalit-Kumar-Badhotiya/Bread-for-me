"""Queue scan-ahead: a browser session validates more candidates than the
small daily quota, so the chunk recycler doesn't reopen the browser after
every 8-10 mostly-rejected listings (2026-12-14: 120 relaunches/day)."""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from bot.sites.base import BaseSiteBot


class _Tracker:
    def __init__(self, n):
        self.rows = [{"id": i, "title": f"Job {i}", "company": "C",
                      "score": 80, "url": f"https://example.com/{i}"}
                     for i in range(n)]
        self.limits = []

    def queued(self, source=None, limit=None):
        self.limits.append(limit)
        return self.rows[:limit]

    def find_cross_site_dup(self, **kw):
        return None

    def start_application(self, job_id):
        return 1

    def finish_application(self, *a, **kw):
        pass

    def set_status(self, *a, **kw):
        pass

    def log_event(self, *a, **kw):
        pass

    def applied_today(self, source=None):
        return 0


class _Notify:
    def send(self, msg, toast=False):
        pass


def _bot(scan_buffer):
    bot = object.__new__(BaseSiteBot)
    bot.name = "indeed"
    bot.cfg = {"enabled": True, "daily_cap": 10}
    bot.settings = {
        "run": {},
        "pacing": {"min_action_delay_sec": 0, "max_action_delay_sec": 0},
        "limits": {"circuit_breaker_streak": 0,
                   "apply_scan_buffer": scan_buffer},
    }
    bot.tracker = _Tracker(40)
    bot.notify = _Notify()
    bot.quota_left = lambda: 10          # quota never fills in this test
    bot.in_business_hours = lambda: True
    bot.human_pause = lambda lo=None, hi=None: None
    bot._close_extra_tabs = lambda page: None
    bot.apply_job = lambda page, job: ("skipped", "experience", "")
    return bot


class ApplyScanBufferTests(unittest.TestCase):
    def test_buffer_widens_the_batch_beyond_quota(self):
        bot = _bot(scan_buffer=30)
        done = bot.apply(page=None)
        self.assertEqual(bot.tracker.limits, [30])
        self.assertEqual(done, 30)

    def test_zero_buffer_keeps_old_quota_batch(self):
        bot = _bot(scan_buffer=0)
        bot.apply(page=None)
        self.assertEqual(bot.tracker.limits, [10])


if __name__ == "__main__":
    unittest.main()
