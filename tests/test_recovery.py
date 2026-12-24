"""Crash recovery, driven by the simulated device."""

import random
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))

import powerfail  # noqa: E402

from keel.device import PowerFailure, SimulatedDevice  # noqa: E402
from keel.engine import Database  # noqa: E402


class TestPowerFailure(unittest.TestCase):
    def test_a_sample_of_crash_points_all_recover(self):
        """Thirty seeds, each crashing at a different point in the workload."""
        extra = 0
        replayed = 0
        for seed in range(1, 31):
            result = powerfail.trial(seed)
            self.assertTrue(result["ok"], f"seed {seed}: {result['note']}")
            if result["note"] == "extra":
                extra += 1
            replayed += result["pages_recovered"]
        self.assertGreater(replayed, 0, "no trial ever replayed the log")
        self.assertGreater(extra, 0, "no trial crashed between fsync and the return of commit")

    def test_the_device_really_loses_writes(self):
        """Guard against the harness quietly becoming a no-op."""
        totals = {"dropped": 0, "torn": 0}
        for seed in range(1, 21):
            result = powerfail.trial(seed)
            totals["dropped"] += result["dropped"]
            totals["torn"] += result["torn"]
        self.assertGreater(totals["dropped"], 0, "no write was ever dropped")
        self.assertGreater(totals["torn"], 0, "no write was ever torn")

    def test_an_unfinished_transaction_leaves_nothing_behind(self):
        device = SimulatedDevice()
        db = Database("x.db", opener=device)
        db.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v INTEGER)")
        db.execute("INSERT INTO t (id,v) VALUES (1,1)")
        db.pager.checkpoint()

        device.fail_after_writes = device.events + 2
        try:
            db.execute("BEGIN")
            for i in range(2, 200):
                db.execute(f"INSERT INTO t (id,v) VALUES ({i},{i})")
            db.execute("COMMIT")
        except PowerFailure:
            pass
        device.power_fail(random.Random(0))

        recovered = Database("x.db", opener=device.reboot())
        self.assertEqual(recovered.execute("SELECT COUNT(*) FROM t").rows[0][0], 1)
        self.assertEqual(recovered.integrity_check(), [])

    def test_a_committed_transaction_survives(self):
        device = SimulatedDevice()
        db = Database("y.db", opener=device)
        db.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)")
        db.execute("INSERT INTO t (id,v) VALUES (1,'kept'),(2,'kept')")
        # No checkpoint and no close: the log is the only durable record.
        device.power_fail(random.Random(0))

        recovered = Database("y.db", opener=device.reboot())
        self.assertEqual(recovered.pager.recovered_pages > 0, True,
                         "recovery did not replay anything")
        self.assertEqual(recovered.execute("SELECT COUNT(*) FROM t").rows[0][0], 2)
        self.assertEqual(recovered.integrity_check(), [])


if __name__ == "__main__":
    unittest.main()
