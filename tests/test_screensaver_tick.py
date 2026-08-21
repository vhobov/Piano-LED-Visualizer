#!/usr/bin/env python3

import sys
sys.path.append('./')
sys.path.append('../')
import time
import unittest
from unittest.mock import patch, MagicMock

from lib import functions as functions_module


class FakeMenu:
    """No-op stand-in for MenuLCD, so tests don't touch a real LCD driver."""

    def __init__(self):
        self.screensaver_settings = {
            "time": "1", "date": "1", "cpu_chart": "0", "cpu": "0",
            "ram": "0", "temp": "0", "network_usage": "0",
            "sd_card_space": "0", "local_ip": "0",
        }
        self.screen_off_delay = "0"
        self.screen_status = 1
        self.screensaver_is_running = False
        self.messages = []
        self.render_screensaver_calls = 0
        self.show_calls = 0

    def render_message(self, title, message, delay=500, level="info"):
        self.messages.append((title, message, level))

    def render_screensaver(self, *args, **kwargs):
        self.render_screensaver_calls += 1

    def show(self):
        self.show_calls += 1


class FakeMidiports:
    def __init__(self):
        self.midi_queue = []
        self.last_activity = 0
        self.inport = MagicMock()
        self.connectall = MagicMock()
        self.reconnect_ports = MagicMock()


class FakeStateManager:
    def __init__(self, idle=True, active_use=False):
        self._idle = idle
        self._active_use = active_use
        self.update_state_calls = 0

    def is_idle(self):
        return self._idle

    def is_active_use(self):
        return self._active_use

    def update_state(self, midiports, menu):
        self.update_state_calls += 1


class FakeSaving:
    def __init__(self):
        self.start_time = time.perf_counter()


class TestScreensaverTick(unittest.TestCase):
    def setUp(self):
        self.menu = FakeMenu()
        self.midiports = FakeMidiports()
        self.saving = FakeSaving()
        self.state_manager = FakeStateManager()

        self.gpio_patcher = patch.object(functions_module, "GPIO", MagicMock())
        self.mock_gpio = self.gpio_patcher.start()
        # Button not pressed unless a test says otherwise.
        self.mock_gpio.input.return_value = 1

    def tearDown(self):
        self.gpio_patcher.stop()

    def tick(self):
        return functions_module.screensaver_tick(
            self.menu, self.midiports, self.saving, ledstrip=None, ledsettings=None,
            state_manager=self.state_manager)

    def test_tick_creates_and_reuses_ticker_state(self):
        self.tick()
        ticker = self.menu._screensaver_ticker
        self.assertIsNotNone(ticker)
        self.assertEqual(self.menu.render_screensaver_calls, 1)

        # Second call before next_tick_time elapses: same ticker, no re-render.
        self.tick()
        self.assertIs(self.menu._screensaver_ticker, ticker)
        self.assertEqual(self.menu.render_screensaver_calls, 1)

    def test_active_use_via_state_manager_wakes_and_reconnects(self):
        self.tick()  # start a session
        self.state_manager._active_use = True

        result = self.tick()

        self.assertTrue(result)
        self.assertFalse(self.menu.screensaver_is_running)
        self.assertIsNone(self.menu._screensaver_ticker)
        self.midiports.connectall.assert_called_once()
        self.midiports.reconnect_ports.assert_not_called()
        self.assertNotEqual(self.midiports.last_activity, 0)
        self.assertEqual(self.menu.show_calls, 1)

    def test_midi_queue_activity_wakes_without_state_manager(self):
        # No state_manager - covers the lib/menulcd.py "System Info" call site.
        functions_module.screensaver_tick(
            self.menu, self.midiports, self.saving, ledstrip=None, ledsettings=None)
        self.midiports.midi_queue.append(object())

        result = functions_module.screensaver_tick(
            self.menu, self.midiports, self.saving, ledstrip=None, ledsettings=None)

        self.assertTrue(result)
        self.assertFalse(self.menu.screensaver_is_running)
        self.midiports.connectall.assert_called_once()

    def test_key2_press_wakes_but_does_not_touch_last_activity(self):
        self.tick()  # start a session

        def gpio_input(pin):
            return 0 if pin == 20 else 1
        self.mock_gpio.input.side_effect = gpio_input

        result = self.tick()

        self.assertTrue(result)
        self.assertFalse(self.menu.screensaver_is_running)
        self.midiports.connectall.assert_called_once()
        # KEY2 exit historically never touched last_activity - preserved behavior.
        self.assertEqual(self.midiports.last_activity, 0)

    def test_exit_check_happens_every_call_not_throttled(self):
        self.tick()
        self.assertEqual(self.menu.render_screensaver_calls, 1)
        self.assertEqual(self.mock_gpio.input.call_count, 1)

        # Called again immediately - render is throttled, but the exit
        # check (GPIO.input for KEY2) must still run every call.
        self.tick()
        self.assertEqual(self.menu.render_screensaver_calls, 1)
        self.assertEqual(self.mock_gpio.input.call_count, 2)

    def test_extra_connections_reapplied_via_connectall_on_wake(self):
        # The actual extra_connections propagation logic is already covered
        # by tests/test_midiports_apply_setup.py::test_connectall_reapplies_active_setup_extra_connections;
        # here we only need to confirm the wake path calls connectall()
        # (which re-asserts extra_connections) rather than the plain
        # reconnect_ports() (which does not).
        self.tick()
        self.state_manager._active_use = True

        self.tick()

        self.midiports.connectall.assert_called_once()
        self.midiports.reconnect_ports.assert_not_called()


if __name__ == '__main__':
    unittest.main()
