import json
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

import wc_core as core


HEADER = b"timestamp,chinese_count,text\n"


def row(count):
    return f"{date.today()} 12:00:00,{count},\n".encode()


class HourlyPersistenceTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.csv = self.root / "input.csv"
        self.csv.write_bytes(HEADER)
        self.history = self.root / "history.json"
        config = self.root / "config.json"
        config.write_text(json.dumps({"json_path": str(self.history), "csv_path": str(self.csv)}))
        self.enterContext(patch.object(core, "config_path", return_value=config))
        self.processor = core.DataProcessor(self.csv, self.history, "mac")

    def append(self, count):
        with self.csv.open("ab") as output:
            output.write(row(count))

    def test_migration_adds_optional_buckets_to_all_devices(self):
        for schema in (1, 2, 3):
            raw = {"schema": schema, "devices": {"other": {"total": 8}}, "total": 8}
            state = core._migrate(raw, "mac")
            self.assertEqual((state["schema"], state["total"], state["hourly"]), (3, 8, {}))
            for node in state["devices"].values():
                self.assertEqual(node["today_hourly"], {})

    def test_hourly_increment_and_historical_entries(self):
        today = date.today()
        past = today - timedelta(days=2)
        self.csv.write_bytes(HEADER + row(3) + row(4) +
                             f"{today} 00:30:00,6,\n{today} 01:00:00,0,\n"
                             f"{past} 23:59:00,8,\n".encode())
        for _ in range(2):
            agg = self.processor.process_data()
            self.assertEqual(agg["hourly"], {str(today): {"00": 6, "12": 7}, str(past): {"23": 8}})
            self.assertEqual(agg["daily"], {str(today): 13, str(past): 8})
            self.assertEqual(agg["total"], 21)

    def test_midnight_flush_and_late_record(self):
        past = str(date.today() - timedelta(days=1))
        state = self.processor.read_state()
        state["today"] = past
        state["devices"]["mac"].update(today_count=4, today_hourly={"09": 4})
        state["devices"]["other"] = {"today_count": 3, "today_hourly": {"09": 2, "10": 1}}
        state["devices"]["idle"] = {"today_count": 0, "today_hourly": {"01": 8}}
        self.assertEqual(core._aggregate(state)["hourly"], {})
        self.history.write_text(json.dumps(state))
        self.csv.write_bytes(HEADER + f"{past} 10:15:00,2,\n".encode())
        for _ in range(2):
            agg = self.processor.process_data()
            self.assertEqual(agg["hourly"], {past: {"09": 6, "10": 3}})
            self.assertEqual(agg["daily"], {past: 9})
            self.assertEqual(agg["total"], 9)
        for node in self.processor.read_state()["devices"].values():
            self.assertEqual((node["today_count"], node["today_hourly"]), (0, {}))

    def test_devices_combine_without_mutating_history(self):
        state = self.processor.read_state()
        today = state["today"]
        core._add_to_historical(state, today, 1, "12")
        state["devices"]["mac"].update(today_count=3, today_hourly={"12": 3})
        state["devices"]["other"] = {"today_count": 7, "today_hourly": {"12": 2, "09": 5}}
        for _ in range(2):
            agg = core._aggregate(state)
            self.assertEqual(agg["hourly"], {today: {"12": 6, "09": 5}})
            self.assertEqual(agg["total"], 11)
        self.assertEqual(state["hourly"], {today: {"12": 1}})

    def test_clear_retains_today_hours(self):
        self.append(6)
        self.processor.process_data()
        self.assertTrue(self.processor.clear_csv())
        node = self.processor.read_state()["devices"]["mac"]
        self.assertEqual((node["today_count"], node["today_hourly"]), (6, {"12": 6}))
        self.append(2)
        self.assertEqual(self.processor.process_data()["hourly"], {str(date.today()): {"12": 8}})

    def _simulate_upgrade(self):
        before = self.processor.process_data()
        state = self.processor.read_state()
        state.pop("hourly")
        del state["devices"]["mac"]["today_hourly"]
        self.history.write_text(json.dumps(state))
        return before

    def test_prefix_backfill_is_idempotent_and_excludes_suffix(self):
        today = date.today()
        past = today - timedelta(days=1)
        self.csv.write_bytes(HEADER + f"{past} 21:00:00,8,\n".encode() +
                             row(5) + f"{today} 02:00:00,3,\n".encode())
        before = self._simulate_upgrade()
        self.append(2)
        for _ in range(2):
            agg = self.processor.process_data()
            self.assertEqual(agg["hourly"], {str(today): {"12": 7, "02": 3}})
            self.assertEqual(agg["total"], before["total"] + 2)
            self.assertEqual(agg["daily"], {str(past): 8, str(today): 10})

    def test_backfill_persists_once_and_empty_prefix_is_cached(self):
        self.append(7)
        before = self._simulate_upgrade()
        self.assertEqual(self.processor.process_data(), before)
        with patch.object(core, "_prefix_hours") as scan, patch.object(self.processor, "_write_state") as save:
            self.assertEqual(self.processor.process_data(), before)
            scan.assert_not_called()
            save.assert_not_called()
        past = date.today() - timedelta(days=2)
        self.processor.clear_csv()
        with self.csv.open("ab") as output:
            output.write(f"{past} 08:00:00,4,\n".encode())
        self._simulate_upgrade()
        with patch.object(core, "_prefix_hours", wraps=core._prefix_hours) as scan, \
                patch.object(self.processor, "_write_state") as save:
            for _ in range(3):
                self.assertNotIn(str(date.today()), self.processor.process_data()["hourly"])
            scan.assert_called_once()
            save.assert_not_called()
