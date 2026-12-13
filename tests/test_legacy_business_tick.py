import os
import tempfile
import time
import unittest

from db import Database
from enhancements import tick_business


class LegacyBusinessTickTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(os.path.join(self.tmp.name, "test.db"))
        self.user = self.db.get_or_create_user(700003)
        self.now = int(time.time())
        with self.db.connect() as c:
            c.execute(
                "INSERT INTO businesses(user_id,type,level,stock,balance,last_tick) VALUES(?,?,?,?,?,?)",
                (self.user["id"], "airport", 1, 10, 0, self.now - 120),
            )
            self.stale = c.execute(
                "SELECT * FROM businesses WHERE user_id=?", (self.user["id"],)
            ).fetchone()

    def tearDown(self):
        self.tmp.cleanup()

    def test_stale_business_tick_cannot_credit_income_twice(self):
        with self.db.connect() as c:
            first = tick_business(self.db, c, self.stale)
        with self.db.connect() as c:
            second = tick_business(self.db, c, self.stale)
        self.assertEqual(first, 160000)
        self.assertEqual(second, 0)
        with self.db.connect() as c:
            row = c.execute(
                "SELECT stock,balance FROM businesses WHERE user_id=?", (self.user["id"],)
            ).fetchone()
        self.assertEqual(row["stock"], 8)
        self.assertEqual(row["balance"], 160000)


if __name__ == "__main__":
    unittest.main(verbosity=2)
