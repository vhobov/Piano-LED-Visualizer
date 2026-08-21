#!/usr/bin/env python3

import sys
import types
sys.path.append('./')
sys.path.append('../')
import unittest
from unittest.mock import MagicMock

# visualizer.py does `import fcntl` at module scope, which is Unix-only and
# unavailable on Windows dev machines. It's only used inside
# ensure_singleton()/handle_shutdown(), neither of which this test calls, so
# a stub is enough to let the module import.
if 'fcntl' not in sys.modules:
    fcntl_stub = types.ModuleType('fcntl')
    fcntl_stub.flock = lambda *args, **kwargs: None
    fcntl_stub.LOCK_EX = 0
    fcntl_stub.LOCK_NB = 0
    sys.modules['fcntl'] = fcntl_stub

# lib/led_effects_processor.py and lib/midi_event_processor.py do
# `from rpi_ws281x import Color` unconditionally at module scope, even
# though the rest of the codebase supports a --leddriver emu / null-driver
# path that never touches real hardware. rpi_ws281x is a Pi-only C
# extension with no Windows wheel, so stub just the one function used.
if 'rpi_ws281x' not in sys.modules:
    ws281x_stub = types.ModuleType('rpi_ws281x')
    ws281x_stub.Color = lambda red, green, blue, white=0: (white << 24) | (red << 16) | (green << 8) | blue
    ws281x_stub.PixelStrip = None
    ws281x_stub.ws = None
    sys.modules['rpi_ws281x'] = ws281x_stub

from visualizer import VisualizerApp


class FakeMenu:
    def __init__(self, screensaver_is_running):
        self.screensaver_is_running = screensaver_is_running
        self.scroll_needed = False
        self.screen_on = 1
        self.show_calls = 0

    def show(self, *args, **kwargs):
        self.show_calls += 1


class FakeStateManager:
    def __init__(self, should_refresh):
        self._should_refresh = should_refresh

    def should_refresh_screen(self):
        return self._should_refresh


class TestUpdateDisplayScreensaverGuard(unittest.TestCase):
    """Regression test for the flicker introduced by e1f84aa
    (Make screensaver non-blocking so physical buttons work while asleep).

    update_display() is now reached every main-loop iteration even while
    the device is asleep (previously the blocking screensaver() loop meant
    the main loop never got this far during sleep). It must not call
    menu.show() while menu.screensaver_is_running is True, or the LCD
    flickers between the screensaver and the normal menu screen every time
    should_refresh_screen()'s 1Hz IDLE tick fires.
    """

    def make_app(self, should_refresh):
        app = VisualizerApp.__new__(VisualizerApp)  # skip __init__ (no hardware/singleton)
        app.state_manager = FakeStateManager(should_refresh)
        app._last_menu_tick = 0.0
        app.screen_hold_time = 16
        return app

    def test_does_not_show_menu_while_screensaver_is_running(self):
        app = self.make_app(should_refresh=True)
        menu = FakeMenu(screensaver_is_running=True)

        # elapsed_time well past screen_hold_time, and should_refresh_screen
        # says yes - the exact conditions that fire during IDLE sleep.
        app.update_display(elapsed_time=9999, menu=menu)

        self.assertEqual(menu.show_calls, 0,
                          "menu.show() must not run while the screensaver is up - "
                          "it overwrites the screensaver render and causes flicker")

    def test_still_shows_menu_normally_when_not_asleep(self):
        app = self.make_app(should_refresh=True)
        menu = FakeMenu(screensaver_is_running=False)

        app.update_display(elapsed_time=9999, menu=menu)

        self.assertEqual(menu.show_calls, 1,
                          "normal (non-screensaver) menu refresh must be unaffected")


if __name__ == '__main__':
    unittest.main()
