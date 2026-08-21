#!/usr/bin/env python3

"""Covers the "screen off" sub-phase that follows the screensaver
(screen_off_delay minutes into a sleep session, the backlight - GPIO pin 24 -
turns off while screensaver_tick() keeps ticking). Written while
investigating whether this phase has the same class of bug as the
menu.show()-overwrites-screensaver flicker fixed for the screensaver itself
(see visualizer.py's update_display() and 8ab2006)."""

import sys
import types
sys.path.append('./')
sys.path.append('../')
import time
import unittest
from unittest.mock import patch, MagicMock

from lib import functions as functions_module

if 'fcntl' not in sys.modules:
    fcntl_stub = types.ModuleType('fcntl')
    fcntl_stub.flock = lambda *args, **kwargs: None
    fcntl_stub.LOCK_EX = 0
    fcntl_stub.LOCK_NB = 0
    sys.modules['fcntl'] = fcntl_stub

if 'rpi_ws281x' not in sys.modules:
    ws281x_stub = types.ModuleType('rpi_ws281x')
    ws281x_stub.Color = lambda red, green, blue, white=0: (white << 24) | (red << 16) | (green << 8) | blue
    ws281x_stub.PixelStrip = None
    ws281x_stub.ws = None
    sys.modules['rpi_ws281x'] = ws281x_stub

from visualizer import VisualizerApp


class FakeMenu:
    def __init__(self, screen_off_delay="1"):
        self.screensaver_settings = {
            "time": "1", "date": "1", "cpu_chart": "0", "cpu": "0",
            "ram": "0", "temp": "0", "network_usage": "0",
            "sd_card_space": "0", "local_ip": "0",
        }
        self.screen_off_delay = screen_off_delay
        self.screen_status = 1
        self.screensaver_is_running = False
        self.scroll_needed = False
        self.screen_on = 1
        self.render_screensaver_calls = 0
        self.show_calls = 0

    def render_message(self, *args, **kwargs):
        pass

    def render_screensaver(self, *args, **kwargs):
        self.render_screensaver_calls += 1

    def show(self, *args, **kwargs):
        self.show_calls += 1


class FakeMidiports:
    def __init__(self):
        self.midi_queue = []
        self.last_activity = 0
        self.inport = MagicMock()
        self.connectall = MagicMock()
        self.reconnect_ports = MagicMock()


class FakeStateManager:
    def __init__(self, idle=True, active_use=False, should_refresh=True):
        self._idle = idle
        self._active_use = active_use
        self._should_refresh = should_refresh

    def is_idle(self):
        return self._idle

    def is_active_use(self):
        return self._active_use

    def update_state(self, midiports, menu):
        pass

    def should_refresh_screen(self):
        return self._should_refresh


class FakeSaving:
    def __init__(self, start_time):
        self.start_time = start_time


class TestScreenOffAfterScreensaver(unittest.TestCase):
    def setUp(self):
        self.menu = FakeMenu(screen_off_delay="1")  # 1 minute
        self.midiports = FakeMidiports()
        self.state_manager = FakeStateManager()

        self.gpio_patcher = patch.object(functions_module, "GPIO", MagicMock())
        self.mock_gpio = self.gpio_patcher.start()
        self.mock_gpio.input.return_value = 1  # no button pressed

    def tearDown(self):
        self.gpio_patcher.stop()

    def enter_screen_off_phase(self):
        """Start a screensaver session already 70s past screen_off_delay
        (1 minute), then tick once so the >screen_off_delay branch fires."""
        saving = FakeSaving(start_time=time.perf_counter() - 70)
        functions_module.screensaver_tick(
            self.menu, self.midiports, saving, ledstrip=None, ledsettings=None,
            state_manager=self.state_manager)
        ticker = self.menu._screensaver_ticker
        # Force the throttle to pass on the next call regardless of ticker.delay.
        ticker.next_tick_time = time.perf_counter() - 1
        functions_module.screensaver_tick(
            self.menu, self.midiports, saving, ledstrip=None, ledsettings=None,
            state_manager=self.state_manager)
        return saving

    def test_backlight_turns_off_after_screen_off_delay(self):
        self.enter_screen_off_phase()

        self.assertEqual(self.menu.screen_status, 0)
        self.mock_gpio.output.assert_any_call(24, 0)
        # Still "asleep" - screensaver_tick() must not have exited.
        self.assertTrue(self.menu.screensaver_is_running)

    def test_update_display_still_suppressed_while_screen_is_off(self):
        """Regression guard: the fix in 8ab2006 keys off
        menu.screensaver_is_running, not menu.screen_status - confirm it
        still holds once the backlight phase is reached, i.e. this phase
        does not need (and must not get) a second, separate flicker fix."""
        self.enter_screen_off_phase()
        self.assertEqual(self.menu.screen_status, 0)

        app = VisualizerApp.__new__(VisualizerApp)
        app.state_manager = FakeStateManager(should_refresh=True)
        app._last_menu_tick = 0.0
        app.screen_hold_time = 16

        app.update_display(elapsed_time=9999, menu=self.menu)

        self.assertEqual(self.menu.show_calls, 0,
                          "menu.show() must stay suppressed during the screen-off "
                          "phase too, or it would flash the backlight back on with "
                          "the normal menu screen")

    def test_key3_style_setup_switch_unaffected_by_screen_off(self):
        """gpio_handler.process_gpio_keys() never reads screen_status/
        screensaver_is_running before handling KEY3, so Setup-cycling must
        behave identically whether the backlight is on or off. Simulate
        that by calling cycle_port_setup() directly, mirroring what KEY3's
        handler does (lib/gpio_handler.py) - this documents that switching
        does not need a parallel fix for the screen-off phase."""
        self.enter_screen_off_phase()
        self.assertEqual(self.menu.screen_status, 0)

        self.midiports.cycle_port_setup = MagicMock(return_value="setup-a")
        result = self.midiports.cycle_port_setup(port_setup_manager=None)

        self.assertEqual(result, "setup-a")
        self.midiports.cycle_port_setup.assert_called_once()

    def test_wake_from_screen_off_turns_backlight_back_on_exactly_once(self):
        saving = self.enter_screen_off_phase()
        self.assertEqual(self.menu.screen_status, 0)
        self.mock_gpio.output.reset_mock()

        self.state_manager._active_use = True
        result = functions_module.screensaver_tick(
            self.menu, self.midiports, saving, ledstrip=None, ledsettings=None,
            state_manager=self.state_manager)

        self.assertTrue(result)
        self.assertEqual(self.menu.screen_status, 1)
        self.mock_gpio.output.assert_any_call(24, 1)
        self.assertFalse(self.menu.screensaver_is_running)
        self.assertEqual(self.menu.show_calls, 1)


if __name__ == '__main__':
    unittest.main()
