#!/usr/bin/env python3

import sys
sys.path.append('./')
sys.path.append('../')
import unittest

from lib import rpi_drivers
from lib import gpio_handler as gpio_handler_module


class TestGpioHandlerImport(unittest.TestCase):
    def test_gpio_handler_uses_shared_rpi_drivers_gpio(self):
        # gpio_handler.py used to `from RPi import GPIO` directly, which
        # raises ModuleNotFoundError on any machine without RPi.GPIO
        # installed (any non-Pi dev/CI box) - meaning the module could never
        # be imported for testing at all. It must go through the same
        # lib.rpi_drivers fallback (real RPi.GPIO on a Pi, GPIOnull
        # elsewhere) as the rest of the codebase (lib/functions.py,
        # lib/menulcd.py, ...).
        self.assertIs(gpio_handler_module.GPIO, rpi_drivers.GPIO)


if __name__ == '__main__':
    unittest.main()
