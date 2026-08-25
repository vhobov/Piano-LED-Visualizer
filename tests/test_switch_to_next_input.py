#!/usr/bin/env python3

import sys
sys.path.append('./')
sys.path.append('../')
import os
import unittest
from unittest.mock import patch, MagicMock

from lib.usersettings import UserSettings
from lib import midiports as midiports_module


class FakeMenu:
    """No-op stand-in for MenuLCD, so tests don't touch a real LCD driver."""

    def __init__(self):
        self.messages = []

    def render_message(self, title, message, delay=500, level="info"):
        self.messages.append((title, message, level))

    def show(self):
        pass


class TestSwitchToNextInput(unittest.TestCase):
    def setUp(self):
        midiports_module._cached_input_names = None
        midiports_module._cached_output_names = None

        config_path = os.path.dirname(os.path.abspath(__file__)) + "/config-test/"
        self.settings_file = config_path + "settings-test-switch-input.xml"
        if os.path.exists(self.settings_file):
            os.remove(self.settings_file)

        self.patchers = [
            patch.object(midiports_module.mido, 'open_input'),
            patch.object(midiports_module.mido, 'open_output'),
            patch.object(midiports_module.mido, 'get_input_names', return_value=[]),
            patch.object(midiports_module.mido, 'get_output_names', return_value=[]),
        ]
        (self.mock_open_input, self.mock_open_output, _, _) = [p.start() for p in self.patchers]
        self.mock_open_input.return_value = MagicMock()
        self.mock_open_output.return_value = MagicMock()

        self.usersettings = UserSettings(config=self.settings_file, default_config="config/default_settings.xml")
        self.midiports = midiports_module.MidiPorts(self.usersettings)
        self.menu = FakeMenu()
        self.midiports.menu = self.menu

    def tearDown(self):
        for p in self.patchers:
            p.stop()
        if os.path.exists(self.settings_file):
            os.remove(self.settings_file)

    def test_skips_through_rpi_rtmidi_usbusb_candidates(self):
        midiports_module.mido.get_input_names.return_value = [
            "Midi Through:Midi Through Port-0 14:0",
            "RPi rpi-nc-headers:RPi rpi-nc-headers MIDI 1 16:0",
            "RtMidiIn Client:RtMidi input 130:0",
            "MIDI USB-USB:MIDI USB-USB Puerto 1 20:0",
            "Roland Digital Piano:Roland Digital Piano MIDI 1 24:0",
        ]
        self.usersettings.change_setting_value("input_port", "default")

        result = self.midiports.switch_to_next_input()

        self.assertEqual(result, "Roland Digital Piano:Roland Digital Piano MIDI 1 24:0")
        self.mock_open_input.assert_called_with(result, callback=self.midiports.msg_callback)

    def test_wraps_around_to_next_candidate(self):
        midiports_module.mido.get_input_names.return_value = [
            "Roland Digital Piano:Roland Digital Piano MIDI 1 24:0",
            "Lenovo Tab P11:Lenovo Tab P11 MIDI 1 28:0",
        ]
        self.usersettings.change_setting_value("input_port", "Roland Digital Piano:Roland Digital Piano MIDI 1 24:0")

        result = self.midiports.switch_to_next_input()

        self.assertEqual(result, "Lenovo Tab P11:Lenovo Tab P11 MIDI 1 28:0")

        # Wraps back around to the first candidate
        result2 = self.midiports.switch_to_next_input()
        self.assertEqual(result2, "Roland Digital Piano:Roland Digital Piano MIDI 1 24:0")

    def test_returns_none_and_leaves_inport_untouched_when_no_candidates(self):
        midiports_module.mido.get_input_names.return_value = [
            "Midi Through:Midi Through Port-0 14:0",
        ]
        original_inport = self.midiports.inport

        result = self.midiports.switch_to_next_input()

        self.assertIsNone(result)
        self.assertIs(self.midiports.inport, original_inport)
        self.mock_open_input.assert_not_called()
        # Shows an explicit LCD error, not silence
        self.assertEqual(len(self.menu.messages), 1)
        self.assertEqual(self.menu.messages[0][2], "error")

    def test_shows_lcd_feedback_via_change_port_notify(self):
        midiports_module.mido.get_input_names.return_value = [
            "Roland Digital Piano:Roland Digital Piano MIDI 1 24:0",
        ]
        self.usersettings.change_setting_value("input_port", "default")

        self.midiports.switch_to_next_input()

        self.assertEqual(len(self.menu.messages), 1)
        self.assertEqual(self.menu.messages[0][2], "success")

    def test_does_not_write_secondary_input_port(self):
        midiports_module.mido.get_input_names.return_value = [
            "Roland Digital Piano:Roland Digital Piano MIDI 1 24:0",
            "Lenovo Tab P11:Lenovo Tab P11 MIDI 1 28:0",
        ]
        self.usersettings.change_setting_value("input_port", "Roland Digital Piano:Roland Digital Piano MIDI 1 24:0")
        before = self.usersettings.get_setting_value("secondary_input_port")

        self.midiports.switch_to_next_input()

        self.assertEqual(self.usersettings.get_setting_value("secondary_input_port"), before)

    def test_refreshes_port_cache_before_building_candidates(self):
        # Fix #2 from critique v2: a device plugged in just before pressing
        # the button must be visible immediately, not only after the next
        # 15-second auto_reconnect_loop poll.
        midiports_module._cached_input_names = ["Stale Device:Stale Device MIDI 1 10:0"]
        midiports_module.mido.get_input_names.return_value = [
            "Fresh Device:Fresh Device MIDI 1 26:0",
        ]
        self.usersettings.change_setting_value("input_port", "default")

        result = self.midiports.switch_to_next_input()

        self.assertEqual(result, "Fresh Device:Fresh Device MIDI 1 26:0")


if __name__ == '__main__':
    unittest.main()
