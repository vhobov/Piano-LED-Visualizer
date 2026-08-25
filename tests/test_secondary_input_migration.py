#!/usr/bin/env python3

import sys
sys.path.append('./')
sys.path.append('../')
import os
import tempfile
import unittest

from lib.usersettings import UserSettings
from lib.port_setup_manager import PortSetupManager
from lib.port_setup_migration import migrate_secondary_input_port


class TestSecondaryInputMigration(unittest.TestCase):
    def setUp(self):
        config_path = os.path.dirname(os.path.abspath(__file__)) + "/config-test/"
        self.settings_file = config_path + "settings-test-migration.xml"
        if os.path.exists(self.settings_file):
            os.remove(self.settings_file)
        self.usersettings = UserSettings(config=self.settings_file, default_config="config/default_settings.xml")

        fd, self.db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        os.remove(self.db_path)
        self.psm = PortSetupManager(db_path=self.db_path)

    def tearDown(self):
        if os.path.exists(self.settings_file):
            os.remove(self.settings_file)
        for suffix in ("", "-wal", "-shm"):
            path = self.db_path + suffix
            if os.path.exists(path):
                os.remove(path)

    def test_noop_when_secondary_input_port_is_default(self):
        migrate_secondary_input_port(self.usersettings, self.psm)

        self.assertEqual(self.usersettings.get_setting_value("secondary_input_port_migrated"), "1")
        self.assertEqual(self.psm.list_setups(), [])

    def test_noop_when_already_migrated(self):
        self.usersettings.change_setting_value("secondary_input_port", "Roland Digital Piano:Roland Digital Piano MIDI 1 20:0")
        self.usersettings.change_setting_value("secondary_input_port_migrated", "1")

        migrate_secondary_input_port(self.usersettings, self.psm)

        # Idempotent: doesn't retroactively create a Setup once already marked done
        self.assertEqual(self.psm.list_setups(), [])

    def test_creates_migrated_setup_when_no_setups_exist(self):
        self.usersettings.change_setting_value("input_port", "Lenovo Tab P11:Lenovo Tab P11 MIDI 1 24:0")
        self.usersettings.change_setting_value("secondary_input_port",
                                                "Roland Digital Piano:Roland Digital Piano MIDI 1 20:0")
        self.usersettings.change_setting_value("play_port", "Lenovo Tab P11:Lenovo Tab P11 MIDI 1 24:0")

        migrate_secondary_input_port(self.usersettings, self.psm)

        setups = self.psm.list_setups()
        self.assertEqual(len(setups), 1)
        setup = setups[0]
        self.assertEqual(setup["name"], "Migrated setup")
        self.assertTrue(setup["auto_connect"])
        self.assertNotIn("secondary_input_port", setup)

        conns = setup["extra_connections"]
        self.assertEqual(len(conns), 2)
        self.assertIn({"source_client": "Lenovo Tab P11", "source_port": "Lenovo Tab P11 MIDI 1",
                        "dest_client": "Roland Digital Piano", "dest_port": "Roland Digital Piano MIDI 1"}, conns)
        self.assertIn({"source_client": "Roland Digital Piano", "source_port": "Roland Digital Piano MIDI 1",
                        "dest_client": "Lenovo Tab P11", "dest_port": "Lenovo Tab P11 MIDI 1"}, conns)

        self.assertEqual(self.usersettings.get_setting_value("active_port_setup_id"), str(setup["id"]))
        self.assertEqual(self.usersettings.get_setting_value("secondary_input_port_migrated"), "1")

    def test_migrates_midi_through_style_secondary_without_special_casing(self):
        # The migrator does no "if Through in name" branching itself - it
        # writes descriptive names as always, and apply_custom_connections'
        # allow_names (lib/connectall.py) is what actually lets this resolve.
        self.usersettings.change_setting_value("input_port", "Roland Digital Piano:Roland Digital Piano MIDI 1 20:0")
        self.usersettings.change_setting_value("secondary_input_port", "Midi Through:Midi Through Port-0 14:0")
        self.usersettings.change_setting_value("play_port", "Roland Digital Piano:Roland Digital Piano MIDI 1 20:0")

        migrate_secondary_input_port(self.usersettings, self.psm)

        setups = self.psm.list_setups()
        self.assertEqual(len(setups), 1)
        conns = setups[0]["extra_connections"]
        self.assertIn({"source_client": "Roland Digital Piano", "source_port": "Roland Digital Piano MIDI 1",
                        "dest_client": "Midi Through", "dest_port": "Midi Through Port-0"}, conns)
        self.assertIn({"source_client": "Midi Through", "source_port": "Midi Through Port-0",
                        "dest_client": "Roland Digital Piano", "dest_port": "Roland Digital Piano MIDI 1"}, conns)

    def test_adds_bridge_to_each_existing_setup_with_own_legacy_secondary(self):
        setup_a = self.psm.create_setup("A", 1, "Roland Digital Piano:Roland Digital Piano MIDI 1 20:0",
                                         "Roland Digital Piano:Roland Digital Piano MIDI 1 20:0", False)
        with self.psm._connect() as conn:
            conn.execute("UPDATE port_setups SET secondary_input_port=? WHERE id=?",
                         ("Lenovo Tab P11:Lenovo Tab P11 MIDI 1 24:0", setup_a["id"]))
            conn.commit()
        setup_b = self.psm.create_setup("B", 2, "PC:PC MIDI 1 30:0", "PC:PC MIDI 1 30:0", False)

        self.usersettings.change_setting_value("secondary_input_port",
                                                "Lenovo Tab P11:Lenovo Tab P11 MIDI 1 24:0")

        migrate_secondary_input_port(self.usersettings, self.psm)

        migrated_a = self.psm.get_setup(setup_a["id"])
        self.assertTrue(migrated_a["auto_connect"])
        self.assertEqual(len(migrated_a["extra_connections"]), 2)

        # Setup B never had its own legacy secondary column set, so it's untouched
        migrated_b = self.psm.get_setup(setup_b["id"])
        self.assertFalse(migrated_b["auto_connect"])
        self.assertEqual(migrated_b["extra_connections"], [])

        # No auto-created "Migrated setup" fallback when Setups already exist
        self.assertEqual(len(self.psm.list_setups()), 2)

    def test_migrates_setup_own_secondary_even_when_global_value_is_default(self):
        """Regression test: the global usersettings.secondary_input_port only
        reflects whichever Setup was last applied. A different, currently
        inactive Setup can still carry its own non-default secondary_input_port
        in its own SQLite row - checking only the global value (and returning
        early when it's "default") used to silently drop that Setup's bridge
        with no log at all. See Docs/analysis/critique_implementation.md."""
        setup_a = self.psm.create_setup("A", 1, "Roland Digital Piano:Roland Digital Piano MIDI 1 20:0",
                                         "Roland Digital Piano:Roland Digital Piano MIDI 1 20:0", False)
        with self.psm._connect() as conn:
            conn.execute("UPDATE port_setups SET secondary_input_port=? WHERE id=?",
                         ("Lenovo Tab P11:Lenovo Tab P11 MIDI 1 24:0", setup_a["id"]))
            conn.commit()

        # Global value left at "default" - e.g. Setup B (with no legacy
        # secondary) was the one last applied, not Setup A.
        self.assertEqual(self.usersettings.get_setting_value("secondary_input_port"), "default")

        migrate_secondary_input_port(self.usersettings, self.psm)

        migrated_a = self.psm.get_setup(setup_a["id"])
        self.assertTrue(migrated_a["auto_connect"])
        self.assertEqual(len(migrated_a["extra_connections"]), 2)
        self.assertEqual(self.usersettings.get_setting_value("secondary_input_port_migrated"), "1")


if __name__ == '__main__':
    unittest.main()
