#!/usr/bin/env python3

import sys
sys.path.append('./')
sys.path.append('../')
import os
import tempfile
import unittest
from lib.port_setup_manager import PortSetupManager, get_next_setup


class TestPortSetupManager(unittest.TestCase):
    def setUp(self):
        fd, self.db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        os.remove(self.db_path)  # let PortSetupManager create it fresh
        self.psm = PortSetupManager(db_path=self.db_path)

    def tearDown(self):
        for suffix in ("", "-wal", "-shm"):
            path = self.db_path + suffix
            if os.path.exists(path):
                os.remove(path)

    def test_connect_enables_wal_mode(self):
        # WAL avoids the fsync-heavy journal dance on every commit - important
        # for SD card longevity given how often setups get saved/applied.
        with self.psm._connect() as conn:
            mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        self.assertEqual(mode.lower(), "wal")

    def test_01_create_and_list_ordered_by_priority(self):
        self.psm.create_setup("Synthesia", 9, "Lenovo", "Lenovo", True)
        self.psm.create_setup("Piano only", 2, "Roland", "Roland", False)
        self.psm.create_setup("PC recording", 4, "PC", "PC", False)

        setups = self.psm.list_setups()
        self.assertEqual([s["priority"] for s in setups], [2, 4, 9])
        self.assertEqual([s["name"] for s in setups], ["Piano only", "PC recording", "Synthesia"])
        self.assertNotIn("secondary_input_port", setups[0])

    def test_02_get_setup(self):
        created = self.psm.create_setup("Synthesia", 1, "Lenovo", "Lenovo", True)
        fetched = self.psm.get_setup(created["id"])
        self.assertEqual(fetched["name"], "Synthesia")
        self.assertTrue(fetched["auto_connect"])
        self.assertNotIn("secondary_input_port", fetched)
        self.assertIsNone(self.psm.get_setup(9999))

    def test_03_duplicate_priority_rejected_on_create(self):
        self.psm.create_setup("Setup A", 5, "Roland", "Roland", False)
        with self.assertRaises(ValueError):
            self.psm.create_setup("Setup B", 5, "Lenovo", "Lenovo", False)

    def test_04_duplicate_priority_rejected_on_update(self):
        a = self.psm.create_setup("Setup A", 5, "Roland", "Roland", False)
        b = self.psm.create_setup("Setup B", 6, "Lenovo", "Lenovo", False)
        with self.assertRaises(ValueError):
            self.psm.update_setup(b["id"], "Setup B", 5, "Lenovo", "Lenovo", False)
        # Updating a setup to keep its own priority must not raise
        updated = self.psm.update_setup(a["id"], "Setup A renamed", 5, "Roland", "Roland", False)
        self.assertEqual(updated["name"], "Setup A renamed")

    def test_05_delete_setup(self):
        created = self.psm.create_setup("Setup A", 1, "Roland", "Roland", False)
        self.assertTrue(self.psm.delete_setup(created["id"]))
        self.assertIsNone(self.psm.get_setup(created["id"]))
        self.assertFalse(self.psm.delete_setup(created["id"]))

    def test_06_validation_errors(self):
        with self.assertRaises(ValueError):
            self.psm.create_setup("", 1, "Roland", "Roland", False)
        with self.assertRaises(ValueError):
            self.psm.create_setup("Setup", "not-an-int", "Roland", "Roland", False)
        with self.assertRaises(ValueError):
            self.psm.create_setup("Setup", 1, "", "Roland", False)
        with self.assertRaises(ValueError):
            self.psm.create_setup("Setup", 1, "Roland", "", False)

    def test_07_extra_connections_defaults_to_empty_list(self):
        created = self.psm.create_setup("Setup A", 1, "Roland", "Roland", False)
        self.assertEqual(created["extra_connections"], [])

    def test_08_extra_connections_roundtrip_on_create_and_update(self):
        conns = [{"source_client": "Lenovo Tab P11", "source_port": "Lenovo Tab P11 MIDI 1",
                  "dest_client": "Roland Digital Piano", "dest_port": "Roland Digital Piano MIDI 1"}]
        created = self.psm.create_setup("Setup A", 1, "Roland", "Roland", False,
                                         extra_connections=conns)
        self.assertEqual(created["extra_connections"], conns)
        self.assertEqual(self.psm.get_setup(created["id"])["extra_connections"], conns)

        updated = self.psm.update_setup(created["id"], "Setup A", 1, "Roland", "Roland", False,
                                         extra_connections=[])
        self.assertEqual(updated["extra_connections"], [])

    def test_09_migration_adds_extra_connections_column_to_existing_db(self):
        # Simulate a pre-existing DB created before extra_connections existed.
        import sqlite3
        conn = sqlite3.connect(self.db_path)
        conn.execute("DROP TABLE port_setups")
        conn.execute(
            """
            CREATE TABLE port_setups (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                priority INTEGER NOT NULL UNIQUE,
                name TEXT NOT NULL,
                input_port TEXT NOT NULL,
                secondary_input_port TEXT NOT NULL DEFAULT 'default',
                play_port TEXT NOT NULL,
                auto_connect INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        conn.execute(
            "INSERT INTO port_setups(priority, name, input_port, secondary_input_port, play_port, auto_connect) "
            "VALUES(1, 'Legacy', 'Roland', 'default', 'Roland', 0)"
        )
        conn.commit()
        conn.close()

        migrated = PortSetupManager(db_path=self.db_path)
        setups = migrated.list_setups()
        self.assertEqual(len(setups), 1)
        self.assertEqual(setups[0]["extra_connections"], [])

    def test_10_legacy_secondary_input_port_column_survives_but_is_hidden(self):
        # The deprecated column stays in the schema (no DROP COLUMN) so old
        # DB files keep working, but list_setups()/get_setup() never surface
        # it anymore - only the internal migration helper does.
        created = self.psm.create_setup("Setup A", 1, "Roland", "Roland", False)
        with self.psm._connect() as conn:
            conn.execute("UPDATE port_setups SET secondary_input_port=? WHERE id=?",
                         ("Lenovo", created["id"]))
            conn.commit()

        self.assertNotIn("secondary_input_port", self.psm.get_setup(created["id"]))
        legacy = self.psm._list_setups_with_legacy_secondary()
        self.assertEqual(legacy[0]["secondary_input_port"], "Lenovo")


class TestGetNextSetup(unittest.TestCase):
    def setUp(self):
        self.setups = [
            {"id": 2, "priority": 2},
            {"id": 4, "priority": 4},
            {"id": 9, "priority": 9},
        ]

    def test_empty_list_returns_none(self):
        self.assertIsNone(get_next_setup([], None))
        self.assertIsNone(get_next_setup([], 2))

    def test_none_current_returns_first(self):
        self.assertEqual(get_next_setup(self.setups, None)["id"], 2)

    def test_advances_to_next_by_priority(self):
        self.assertEqual(get_next_setup(self.setups, 2)["id"], 4)
        self.assertEqual(get_next_setup(self.setups, 4)["id"], 9)

    def test_wraps_around_from_last(self):
        self.assertEqual(get_next_setup(self.setups, 9)["id"], 2)

    def test_unknown_or_deleted_current_restarts_at_first(self):
        self.assertEqual(get_next_setup(self.setups, 999)["id"], 2)

    def test_single_element_list_cycles_to_itself(self):
        single = [{"id": 42, "priority": 1}]
        self.assertEqual(get_next_setup(single, None)["id"], 42)
        self.assertEqual(get_next_setup(single, 42)["id"], 42)


if __name__ == '__main__':
    unittest.main()
