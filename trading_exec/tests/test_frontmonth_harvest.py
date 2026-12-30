import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

import pandas as pd

from trading_exec import frontmonth_harvest as fh


class FakeDhan:
    """Returns one bar per call, time keyed off from_date so successive calls don't collide."""

    def __init__(self):
        self.calls = []

    def intraday_minute_data(self, security_id, exchange_segment, instrument_type, from_date, to_date, interval):
        self.calls.append((security_id, from_date, to_date))
        day = date.fromisoformat(from_date)
        ts = int(pd.Timestamp(day).tz_localize("Asia/Kolkata").tz_convert("UTC").timestamp()) + 9 * 3600
        return {"status": "success", "remarks": "",
                "data": {"timestamp": [ts], "open": [1.0], "high": [1.0], "low": [1.0], "close": [1.0],
                         "volume": [10]}}


class HarvestOneTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.patch = mock.patch.object(fh, "data_dir", lambda *a: Path(self.tmp.name))
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.contract = {"security_id": "100", "segment": "MCX_COMM", "instrument": "FUTCOM",
                          "label": "CRUDEOIL-19Jan2027-FUT"}

    def test_first_run_writes_rows_with_contract_label(self):
        dhan = FakeDhan()
        with mock.patch.object(fh, "front_future", lambda name, as_of=None: self.contract):
            added, rolled_from, err = fh.harvest_one(dhan, "CRUDEOIL", today=date(2027, 1, 10))
        self.assertIsNone(err)
        self.assertGreater(added, 0)
        df = pd.read_csv(fh.out_path("CRUDEOIL"))
        self.assertEqual(set(df["contract"]), {"CRUDEOIL-19Jan2027-FUT"})
        self.assertEqual(set(df["security_id"].astype(str)), {"100"})

    def test_second_run_dedupes_and_detects_roll(self):
        dhan = FakeDhan()
        with mock.patch.object(fh, "front_future", lambda name, as_of=None: self.contract):
            fh.harvest_one(dhan, "CRUDEOIL", today=date(2027, 1, 10))
        before = len(pd.read_csv(fh.out_path("CRUDEOIL")))

        rolled = {"security_id": "200", "segment": "MCX_COMM", "instrument": "FUTCOM",
                  "label": "CRUDEOIL-19Feb2027-FUT"}
        with mock.patch.object(fh, "front_future", lambda name, as_of=None: rolled):
            added, rolled_from, err = fh.harvest_one(dhan, "CRUDEOIL", today=date(2027, 1, 20))
        self.assertIsNone(err)
        self.assertEqual(rolled_from, "CRUDEOIL-19Jan2027-FUT")
        after_df = pd.read_csv(fh.out_path("CRUDEOIL"))
        # old rows kept (not overwritten), new contract's rows appended, nothing duplicated
        self.assertGreater(len(after_df), before)
        self.assertIn("CRUDEOIL-19Jan2027-FUT", set(after_df["contract"]))
        self.assertIn("CRUDEOIL-19Feb2027-FUT", set(after_df["contract"]))
        self.assertEqual(len(after_df), len(after_df.drop_duplicates("time")))

    def test_dhan_failure_is_reported_not_raised(self):
        class FailingDhan:
            def intraday_minute_data(self, **k):
                return {"status": "failure", "remarks": {"error_code": "DH-901"}}
        with mock.patch.object(fh, "front_future", lambda name, as_of=None: self.contract):
            added, rolled_from, err = fh.harvest_one(FailingDhan(), "CRUDEOIL", today=date(2027, 1, 10))
        self.assertEqual(added, 0)
        self.assertIsNotNone(err)


class RunTests(unittest.TestCase):
    def test_run_notifies_only_on_error(self):
        sent = []
        with mock.patch.object(fh, "get_dhan_client", lambda: FakeDhan()), \
                mock.patch.object(fh, "harvest_one", lambda dhan, name, today=None: (1, None, None)):
            lines, had_error = fh.run(notify_fn=lambda *a, **k: sent.append(a))
        self.assertFalse(had_error)
        self.assertEqual(sent, [])

        with mock.patch.object(fh, "get_dhan_client", lambda: FakeDhan()), \
                mock.patch.object(fh, "harvest_one", lambda dhan, name, today=None: (0, None, "boom")):
            lines, had_error = fh.run(notify_fn=lambda *a, **k: sent.append(a))
        self.assertTrue(had_error)
        self.assertEqual(len(sent), 1)


if __name__ == "__main__":
    unittest.main()
