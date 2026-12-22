"""An alert update must stay atomic with the trigger log and its duplicate guard."""
import sqlite3

import pytest

from modules.chart.backend.store import Store


def test_repeated_firings_rollback_and_restart(tmp_path):
    path = tmp_path / "chart.sqlite"
    store = Store(path)

    def record(n):
        with store.transaction():
            store.put_object("alert_fired_bar", {"id": "a", "bars": {"symbol": n}}, "w")
            store.add_fired("w", {"id": f"f{n}", "alertId": "a", "at": n}, "test")
            store.put_object("alert", {"id": "a", "value": {"fireCount": n}}, "w")

    try:
        record(1)
        record(2)
        store.db.execute("CREATE TRIGGER full BEFORE UPDATE ON objects WHEN NEW.kind='alert' "
                         "BEGIN SELECT RAISE(ABORT, 'disk full'); END")
        with pytest.raises(sqlite3.Error, match="disk full"):
            record(3)
        store.db.execute("DROP TRIGGER full")
    finally:
        store.close()

    store = Store(path)
    try:
        assert store.object("alert_fired_bar", "a")["bars"] == {"symbol": 2}
        assert store.object("alert", "a")["value"]["fireCount"] == 2
        assert {x["id"] for x in store.fired("w", "a", None, 10)} == {"f1", "f2"}
        record(3)
        assert store.object("alert", "a")["value"]["fireCount"] == 3
        store.put_object("alert", {"id": "a", "value": {"fireCount": 3}}, "other")
        assert store.objects("alert", "w") == []
        assert len(store.objects("alert", "other")) == 1
    finally:
        store.close()
