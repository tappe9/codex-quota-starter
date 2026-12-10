import unittest
from unittest.mock import patch
import tempfile
from pathlib import Path
from dataclasses import asdict
import quota_starter as q


class DetectionTests(unittest.TestCase):
    t = 1_800_000_000

    def w(self, duration=q.WEEK, used=0, elapsed=0):
        return q.Window(duration, used, self.t + elapsed + duration * 60)

    def test_moving_full_window(self):
        self.assertTrue(q.unstarted(self.w(), self.w(elapsed=300), self.t, self.t+300))

    def test_fixed_reset_even_at_zero(self):
        self.assertFalse(q.unstarted(self.w(), self.w(), self.t, self.t+300))

    def test_nonzero_usage(self):
        self.assertFalse(q.unstarted(self.w(), self.w(used=1, elapsed=300), self.t, self.t+300))

    def test_stale_or_short_sample(self):
        for elapsed in (10, 901, -300):
            self.assertFalse(q.unstarted(self.w(), self.w(elapsed=elapsed), self.t, self.t+elapsed))

    def test_reset_just_occurred_waits_one_sample(self):
        previous = q.Window(q.WEEK, 85, self.t+10)
        self.assertFalse(q.unstarted(previous, self.w(elapsed=300), self.t, self.t+300))

    def test_account_switch_and_optional_five_hour(self):
        old = {"identity": "A", "observed": self.t, "windows": {str(n): asdict(self.w(n)) for n in (q.WEEK,q.FIVE_HOUR)}}
        new = {n:self.w(n,elapsed=300) for n in (q.WEEK,q.FIVE_HOUR)}
        self.assertEqual(q.candidates(old,"B",self.t+300,new,{q.WEEK}),[])
        self.assertEqual(q.candidates(old,"A",self.t+300,new,{q.WEEK}),[q.WEEK])
        self.assertEqual(q.candidates(old,"A",self.t+300,new,{q.WEEK,q.FIVE_HOUR}),[q.FIVE_HOUR,q.WEEK])

    def test_parse_by_duration(self):
        snap={"primary":{"usedPercent":0,"resetsAt":self.w().reset,"windowDurationMins":q.WEEK},"secondary":{"usedPercent":0,"resetsAt":self.w(q.FIVE_HOUR).reset,"windowDurationMins":q.FIVE_HOUR}}
        self.assertEqual(q.windows(snap),{q.WEEK:self.w(),q.FIVE_HOUR:self.w(q.FIVE_HOUR)})
        snap["primary"]["resetsAt"]=None
        with self.assertRaises(q.UnsafeState): q.windows(snap)

    def test_backend_permission_required(self):
        current={q.WEEK:self.w(),q.FIVE_HOUR:self.w(q.FIVE_HOUR)}
        snap={"spendControlReached":False,"rateLimitReachedType":None}
        for permission in (None,False):
            self.assertFalse(q.included_usage_allowed({"ordinaryUsageAllowed":permission},snap,current,self.t))
        self.assertTrue(q.included_usage_allowed({"ordinaryUsageAllowed":True},snap,current,self.t))
        self.assertFalse(q.included_usage_allowed({"ordinaryUsageAllowed":True},{},current,self.t))
        current[q.FIVE_HOUR]=self.w(q.FIVE_HOUR,used=99)
        self.assertFalse(q.included_usage_allowed({"ordinaryUsageAllowed":True},snap,current,self.t))

    def test_auth_and_workspace_identity(self):
        account={"account":{"type":"chatgpt"},"userId":"user"}
        self.assertNotEqual(q.digest_identity(account,{"accountId":"A"}),q.digest_identity(account,{"accountId":"B"}))
        with self.assertRaises(q.UnsafeState): q.digest_identity({"account":{"type":"apiKey"}},{"accountId":"A"})
        with self.assertRaises(q.UnsafeState): q.digest_identity(account,{})

    def test_atomic_state(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/"state.json"
            q.save_state(path,{"x":1})
            q.save_state(path,{"x":2})
            self.assertEqual(path.read_text(),'{"x": 2}')


if __name__ == '__main__':
    unittest.main()
