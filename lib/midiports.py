import mido
from lib import connectall
import time
import threading
from collections import deque
from lib.log_setup import logger

# Cache for MIDI port names to avoid repeated slow scans
_cached_input_names = None
_cached_output_names = None
_cache_lock = threading.Lock()

# auto_reconnect_loop's steady-state poll interval. USB hotplug detection
# doesn't need sub-second latency, so this stays well above the port-cache
# refresh cost of frequent polling on a 24/7-running Pi.
AUTO_RECONNECT_POLL_SECONDS = 15

def _get_cached_input_names():
    """Get input port names, using cache if available."""
    global _cached_input_names
    with _cache_lock:
        if _cached_input_names is None:
            try:
                _cached_input_names = mido.get_input_names()
            except Exception as e:
                logger.warning(f"Failed to get input names: {e}")
                _cached_input_names = []
        return _cached_input_names.copy()

def _get_cached_output_names():
    """Get output port names, using cache if available."""
    global _cached_output_names
    with _cache_lock:
        if _cached_output_names is None:
            try:
                _cached_output_names = mido.get_output_names()
            except Exception as e:
                logger.warning(f"Failed to get output names: {e}")
                _cached_output_names = []
        return _cached_output_names.copy()

def _is_candidate_input_port(name):
    """True for an ALSA MIDI input name that's plausibly a real user-facing
    device, not a virtual/system port mido or the kernel itself exposes.
    Shared by find_and_set_input()'s fallback scan and switch_to_next_input()
    so both code paths agree on what counts as "switchable"."""
    return ("Through" not in name and "RPi" not in name
            and "RtMidi" not in name and "USB-USB" not in name)


def _refresh_port_cache():
    """Refresh the cached port names."""
    global _cached_input_names, _cached_output_names
    with _cache_lock:
        try:
            _cached_input_names = mido.get_input_names()
        except Exception as e:
            logger.warning(f"Failed to refresh input names: {e}")
            _cached_input_names = []
        try:
            _cached_output_names = mido.get_output_names()
        except Exception as e:
            logger.warning(f"Failed to refresh output names: {e}")
            _cached_output_names = []

class MidiPorts:
    def __init__(self, usersettings):
        self.usersettings = usersettings
        # midi queues will contain a tuple (midi_msg, timestamp)
        self.midifile_queue = deque(maxlen=500)
        self.midi_queue = deque(maxlen=1000)
        self.websocket_midi_queue = deque(maxlen=1000)  # MIDI messages from websocket
        # Count dropped messages when queue is full (diagnostics)
        self.drop_counter = 0
        self.last_activity = 0
        self.inport = None
        self.playport = None
        self.midipending = None
        self.midi_monitor_thread = None
        self.monitor_running = False

        # mido backend python-rtmidi has a bug on some (debian-based) systems
        # involving the library location of alsa plugins
        # https://github.com/SpotlightKid/python-rtmidi/issues/138
        # The bug will cause the first attempt at accessing a port to fail (due to the failed plugin lookup?)
        # but succeed on the second
        # Access once to trigger bug if exists, so open port later will succeed on attempt:
        # Use cached function to avoid blocking if cache exists
        try:
            _get_cached_input_names()
        except Exception as e:
            logger.warning("First access to mido failed.  Possibly from known issue: https://github.com/SpotlightKid/python-rtmidi/issues/138")

        # initial port setup (tries stored settings or first available)
        self.setup_ports()

        self.portname = "inport"

    def setup_ports(self):
        """Try to open the configured or first available ports."""
        # Input port
        port = self.usersettings.get_setting_value("input_port")
        if port and port != "default":
            try:
                self.inport = mido.open_input(port, callback=self.msg_callback)
                logger.info("Inport loaded and set to " + port)
            except Exception as e:
                logger.info("Can't load input port '{}': {}".format(port, e))
                self.inport = None
        else:
            self.find_and_set_input()

        # Output port
        port = self.usersettings.get_setting_value("play_port")
        if port and port != "default":
            try:
                self.playport = mido.open_output(port)
                logger.info("Playport loaded and set to " + port)
            except Exception as e:
                logger.info("Can't load play port '{}': {}".format(port, e))
                self.playport = None
        else:
            self.find_and_set_output()

    def find_and_set_input(self):
        """Find and set an available input port, preferring configured device names."""
        try:
            names = _get_cached_input_names()
            logger.info("Available inputs: {}".format(names))
            
            # Get configured port to prefer its device name
            configured_port = self.usersettings.get_setting_value("input_port")
            preferred_device = self._extract_device_name(configured_port) if configured_port and configured_port != "default" else None
            
            for pname in names:
                # Prefer configured device if present; otherwise skip generic/through ports
                if preferred_device and preferred_device in pname:
                    try:
                        self.inport = mido.open_input(pname, callback=self.msg_callback)
                        self.usersettings.change_setting_value("input_port", pname)
                        logger.info("Inport set to " + pname)
                        return
                    except Exception as e:
                        logger.info("Failed to open input '{}' : {}".format(pname, e))
            
            # If preferred device not found, try any non-generic port
            for pname in names:
                if _is_candidate_input_port(pname):
                    try:
                        self.inport = mido.open_input(pname, callback=self.msg_callback)
                        self.usersettings.change_setting_value("input_port", pname)
                        logger.info("Inport set to " + pname)
                        return
                    except Exception as e:
                        logger.info("Failed to open input '{}' : {}".format(pname, e))
        except Exception as e:
            logger.info("No input port found: {}".format(e))

    def switch_to_next_input(self):
        """Switch the single open mido input to the next candidate port (same
        suitability filter as find_and_set_input(), via the shared
        _is_candidate_input_port predicate), wrapping around. Returns the new
        port name, or None if no suitable candidate exists (current port, if
        any, is left untouched). Always notifies via the LCD, matching
        change_port()'s default and today's legacy swap/next_port_setup UX.
        This is the non-persisted fallback action used when no Setup exists
        yet (physical KEY3 / web "Next Setup") - it never reads or writes
        secondary_input_port."""
        _refresh_port_cache()
        candidates = [n for n in _get_cached_input_names() if _is_candidate_input_port(n)]
        if not candidates:
            if self.menu:
                self.menu.render_message("No other input", "port found", 1500, level="error")
                self.menu.show()
            return None

        current = self.usersettings.get_setting_value("input_port")
        try:
            idx = candidates.index(current)
            next_name = candidates[(idx + 1) % len(candidates)]
        except ValueError:
            next_name = candidates[0]

        self.change_port("inport", next_name)
        return next_name

    def find_and_set_output(self):
        """Find and set an available output port, preferring configured device names."""
        try:
            names = _get_cached_output_names()
            logger.info("Available outputs: {}".format(names))
            
            # Get configured port to prefer its device name
            configured_port = self.usersettings.get_setting_value("play_port")
            preferred_device = self._extract_device_name(configured_port) if configured_port and configured_port != "default" else None
            
            for pname in names:
                # Prefer configured device if present; otherwise skip generic/through ports
                if preferred_device and preferred_device in pname:
                    try:
                        self.playport = mido.open_output(pname)
                        self.usersettings.change_setting_value("play_port", pname)
                        logger.info("Playport set to " + pname)
                        return
                    except Exception as e:
                        logger.info("Failed to open output '{}' : {}".format(pname, e))
            
            # If preferred device not found, try any non-generic port
            for pname in names:
                if "Through" not in pname and "RPi" not in pname and "RtMidi" not in pname and "USB-USB" not in pname:
                    try:
                        self.playport = mido.open_output(pname)
                        self.usersettings.change_setting_value("play_port", pname)
                        logger.info("Playport set to " + pname)
                        return
                    except Exception as e:
                        logger.info("Failed to open output '{}' : {}".format(pname, e))
        except Exception as e:
            logger.info("No play port found: {}".format(e))

    def _extract_device_name(self, port_string):
        """Extract device name from a port string.
        
        Port strings can be in formats like:
        - "CASIO USB-MIDI:0" -> "CASIO"
        - "Yamaha P-125:0" -> "Yamaha"
        - "client_name:port_name 128:0" -> "client_name"
        """
        if not port_string or port_string == "default":
            return None
        
        # Try to extract device name from the port string
        # Format is typically "Device Name:Port" or "Device Name Port"
        parts = port_string.split()
        if parts:
            # Take the first part and remove port number if present
            device_part = parts[0]
            # Remove trailing ":0" or ":1" etc.
            if ":" in device_part:
                device_part = device_part.split(":")[0]
            return device_part
        
        return None

    def _extract_descriptive_port_name(self, port_string):
        """Extract descriptive port name without the trailing client:port ID.
        
        Port strings can be in formats like:
        - "mio:mio MIDI 1 16:0" -> "mio:mio MIDI 1"
        - "MIDI USB-USB:MIDI USB-USB Puerto 1 20:0" -> "MIDI USB-USB:MIDI USB-USB Puerto 1"
        - "CASIO USB-MIDI:0" -> "CASIO USB-MIDI"
        """
        if not port_string or port_string == "default":
            return None
        
        # Remove the trailing "client:port" ID (format: "number:number")
        # This is typically the last space-separated part
        parts = port_string.split()
        if len(parts) > 1:
            # Check if the last part matches the pattern "number:number"
            last_part = parts[-1]
            if ':' in last_part:
                try:
                    # Try to parse as client:port (e.g., "16:0", "20:0")
                    client, port = last_part.split(':')
                    int(client)
                    int(port)
                    # If successful, remove this trailing part
                    return ' '.join(parts[:-1])
                except (ValueError, IndexError):
                    # Not a client:port format, return full string
                    pass
        
        # If no client:port ID found, return the original string
        # but remove any trailing ":number" from the last part
        if parts:
            last_part = parts[-1]
            if ':' in last_part and not last_part.count(':') > 1:
                # Simple format like "CASIO USB-MIDI:0"
                parts[-1] = last_part.split(':')[0]
                return ' '.join(parts)
        
        return port_string

    def _resolve_port_name(self, saved_name, available_names):
        """Resolve a saved port name against the currently available port
        names. Saved names can go stale because the trailing ALSA
        client:port ID (e.g. "20:0") is reassigned whenever the device is
        unplugged/replugged or other devices connect in a different order.
        Matches by descriptive name first (full name minus that volatile
        ID), then by device name prefix, mirroring find_and_set_input()/
        find_and_set_output(). Returns the saved name unchanged if nothing
        matches, so the caller's normal "port not found" handling applies."""
        if not saved_name or saved_name == "default":
            return saved_name

        if saved_name in available_names:
            return saved_name

        descriptive = self._extract_descriptive_port_name(saved_name)
        if descriptive:
            for name in available_names:
                if self._extract_descriptive_port_name(name) == descriptive:
                    return name

        device = self._extract_device_name(saved_name)
        if device:
            for name in available_names:
                if device in name:
                    return name

        return saved_name

    def connectall(self):
        """Reconnect mido ports and then manage aconnect connections.

        connectall.connectall() (the module-level function, not this method)
        is a deprecated transition safety net - see its docstring - kept only
        until the one-time secondary_input_port -> Setup migration
        (lib/port_setup_migration.py) has proven itself in the field for a
        release."""
        # Reconnect the input and playports on a connectall
        self.reconnect_ports()
        # Now connect all the remaining ports
        connectall.connectall(self.usersettings)
        self._reapply_active_setup_extra_connections()

    def _reapply_active_setup_extra_connections(self):
        """Re-assert the active Setup's manually-drawn connections after the
        plain input/secondary bridge. Needed because something else - a
        replugged device re-enumerating, the rtpmidid daemon auto-wiring
        itself to newly-appeared hardware - can grab the port in the gap
        between a hotplug event and this call, leaving the wrong thing
        connected until a Setup happens to be re-applied by hand."""
        port_setup_manager = getattr(self, "port_setup_manager", None)
        if not port_setup_manager:
            return
        try:
            setup = port_setup_manager.get_setup(int(self.usersettings.get_setting_value("active_port_setup_id")))
        except (TypeError, ValueError):
            return
        if not setup or not setup.get("auto_connect"):
            return

        connectall.apply_custom_connections(setup.get("extra_connections") or [])

    def add_instance(self, menu):
        self.menu = menu

    def change_port(self, port, portname, notify=True):
        try:
            destroy_old = None
            if port == "inport":
                destroy_old = self.inport
                self.inport = mido.open_input(portname, callback=self.msg_callback)
                self.usersettings.change_setting_value("input_port", portname)
            elif port == "playport":
                destroy_old = self.playport
                self.playport = mido.open_output(portname)
                self.usersettings.change_setting_value("play_port", portname)
            if notify:
                self.menu.render_message("Changing " + port + " to:", portname, 1500, level="success")
            if destroy_old is not None:
                destroy_old.close()
            if notify:
                self.menu.show()
        except Exception:
            if notify:
                self.menu.render_message("Can't change " + port + " to:", portname, 1500, level="error")
                self.menu.show()

    def apply_setup(self, setup):
        """Apply a saved port setup dict ({id, name, input_port, play_port,
        auto_connect, extra_connections}): opens the input/playback ports,
        optionally restores any manually-drawn extra_connections from the raw
        connection matrix, and remembers this as the active setup so button
        cycling and restarts pick up where they left off. Returns True/False."""
        name = setup.get("name") or "Setup"
        try:
            _refresh_port_cache()
            current_inputs = _get_cached_input_names()
            current_outputs = _get_cached_output_names()

            input_port = self._resolve_port_name(setup.get("input_port"), current_inputs)
            if input_port and input_port != "default":
                self.change_port("inport", input_port, notify=False)

            play_port = self._resolve_port_name(setup.get("play_port"), current_outputs)
            if play_port and play_port != "default":
                self.change_port("playport", play_port, notify=False)

            if setup.get("auto_connect"):
                connectall.apply_custom_connections(setup.get("extra_connections") or [])

            if setup.get("id") is not None:
                self.usersettings.change_setting_value("active_port_setup_id", setup["id"])

            if self.menu:
                # render_message() blocks the whole main loop for its
                # duration (MIDI/LED processing pauses) - 2.5s balances
                # readability against how long everything else freezes.
                self.menu.render_message("Applied setup:", name, 2500, level="success")
                self.menu.show()
            return True
        except Exception as e:
            logger.warning(f"Failed applying port setup '{name}': {e}")
            if self.menu:
                self.menu.render_message("Can't apply setup:", name, 2500, level="error")
                self.menu.show()
            return False

    def cycle_port_setup(self, port_setup_manager):
        """Cycle to the next saved port setup in ascending priority order
        (wrapping around) and apply it. Returns the applied setup dict, or None
        if zero setups are saved (caller should fall back to legacy behavior)."""
        if port_setup_manager is None:
            return None

        setups = port_setup_manager.list_setups()
        if not setups:
            return None

        raw_id = self.usersettings.get_setting_value("active_port_setup_id")
        try:
            current_id = int(raw_id)
        except (TypeError, ValueError):
            current_id = None

        from lib.port_setup_manager import get_next_setup
        next_setup = get_next_setup(setups, current_id)
        self.apply_setup(next_setup)
        return next_setup

    def reconnect_ports(self):
        """Reconnect input and output ports, with fallback to finding available ports."""
        try:
            destroy_old = self.inport
            port = self.usersettings.get_setting_value("input_port")
            if port and port != "default":
                self.inport = mido.open_input(port, callback=self.msg_callback)
                if destroy_old is not None:
                    time.sleep(0.002)
                    try:
                        destroy_old.close()
                    except Exception:
                        pass
                logger.info("Reconnected input port: " + str(port))
            else:
                # No configured port, try to find one
                self.find_and_set_input()
        except Exception as e:
            logger.info("Can't reconnect input port '{}': {}".format(port, e))
            # fallback: try to find any input
            self.find_and_set_input()

        try:
            destroy_old = self.playport
            port = self.usersettings.get_setting_value("play_port")
            if port and port != "default":
                self.playport = mido.open_output(port)
                if destroy_old is not None:
                    time.sleep(0.002)
                    try:
                        destroy_old.close()
                    except Exception:
                        pass
                logger.info("Reconnected play port: " + str(port))
            else:
                # No configured port, try to find one
                self.find_and_set_output()
        except Exception as e:
            logger.info("Can't reconnect play port '{}': {}".format(port, e))
            # fallback: try to find any output
            self.find_and_set_output()

    def msg_callback(self, msg):
        # Bound queue under load: keep notes prioritized; drop others first
        ts = time.perf_counter()
        q = self.midi_queue
        if q.maxlen and len(q) >= q.maxlen:
            self.drop_counter += 1
            # If not a note event, drop silently
            if getattr(msg, 'type', None) not in ('note_on', 'note_off'):
                return
            # Note event: make room by evicting oldest item
            try:
                q.popleft()
            except Exception:
                pass
        q.append((msg, ts))
        
        # If practice mode is active, also forward MIDI to websocket clients
        try:
            from webinterface import app_state, webinterface
            if hasattr(app_state, 'practice_active') and app_state.practice_active:
                # Convert mido message to string format for websocket
                # Format: "midi_eventnote_on channel=0 note=60 velocity=127 time=0"
                msg_type = getattr(msg, 'type', '')
                if msg_type in ('note_on', 'note_off'):
                    channel = getattr(msg, 'channel', 0)
                    note = getattr(msg, 'note', 0)
                    velocity = getattr(msg, 'velocity', 0)
                    time_val = getattr(msg, 'time', 0)
                    
                    midi_string = f"midi_event{msg_type} channel={channel} note={note} velocity={velocity} time={time_val}"
                    
                    # Add to websocket send queue (limit size to prevent memory issues)
                    if len(webinterface.websocket_midi_send) < 100:
                        webinterface.websocket_midi_send.append(midi_string)
        except Exception as e:
            # webinterface may legitimately be unavailable (e.g. during testing),
            # but log at debug level so a real bug here isn't silently invisible
            logger.debug(f"Skipping websocket MIDI forward: {e}")

    def add_websocket_midi_message(self, msg_string):
        """
        Parse a MIDI message string from websocket and add to websocket_midi_queue.
        
        Format: "midi_eventnote_on channel=0 note=60 velocity=127 time=0"
        or: "midi_eventnote_off channel=0 note=60 velocity=0 time=0"
        """
        try:
            # Remove "midi_event" prefix if present
            if msg_string.startswith("midi_event"):
                msg_string = msg_string[10:]  # Remove "midi_event" (10 chars)
            
            # Parse the message string
            # Format: "note_on channel=0 note=60 velocity=127 time=0"
            parts = msg_string.strip().split()
            if not parts:
                return
            
            msg_type = parts[0]  # "note_on" or "note_off"
            if msg_type not in ('note_on', 'note_off'):
                logger.debug(f"Unsupported MIDI message type from websocket: {msg_type}")
                return
            
            # Parse parameters
            channel = 0
            note = 0
            velocity = 0
            time_val = 0
            
            for part in parts[1:]:
                if '=' in part:
                    key, value = part.split('=', 1)
                    try:
                        if key == 'channel':
                            channel = int(value)
                        elif key == 'note':
                            note = int(value)
                        elif key == 'velocity':
                            velocity = int(value)
                        elif key == 'time':
                            time_val = float(value)
                    except ValueError:
                        logger.warning(f"Invalid value in websocket MIDI message: {part}")
                        continue
            
            # Create mido message
            if msg_type == 'note_on':
                msg = mido.Message('note_on', channel=channel, note=note, velocity=velocity, time=time_val)
            else:  # note_off
                msg = mido.Message('note_off', channel=channel, note=note, velocity=velocity, time=time_val)
            
            # Add to queue with timestamp
            ts = time.perf_counter()
            q = self.websocket_midi_queue
            if q.maxlen and len(q) >= q.maxlen:
                # Make room by evicting oldest item
                try:
                    q.popleft()
                except Exception:
                    pass
            q.append((msg, ts))
            
            # Forward MIDI message to active output port (digital piano) if available
            if self.playport is not None:
                try:
                    self.playport.send(msg)
                except Exception as e:
                    logger.debug(f"Skipping playport send: {e}")
            
        except Exception as e:
            logger.warning(f"Error parsing websocket MIDI message: {msg_string}, error: {e}")
    
    def clear_websocket_midi_queue(self):
        """Clear the websocket MIDI queue."""
        self.websocket_midi_queue.clear()
    
    def start_midi_monitor(self):
        """Start monitoring for MIDI device changes and auto-connect"""
        if self.midi_monitor_thread is None or not self.midi_monitor_thread.is_alive():
            self.monitor_running = True
            self.midi_monitor_thread = threading.Thread(target=self.auto_reconnect_loop, daemon=True)
            self.midi_monitor_thread.start()
            logger.info("MIDI device monitor started")
    
    def stop_midi_monitor(self):
        """Stop monitoring for MIDI device changes"""
        self.monitor_running = False
        if self.midi_monitor_thread and self.midi_monitor_thread.is_alive():
            self.midi_monitor_thread.join(timeout=1)
        logger.info("MIDI device monitor stopped")
    
    def _get_watched_device_names(self):
        """Names to watch for hotplug restoration in auto_reconnect_loop():
        the configured input_port's descriptive name, plus every
        source_client/dest_client named in the active Setup's
        extra_connections (only when that Setup has auto_connect on) - i.e.
        the full, arbitrary set of devices a Setup's custom ALSA wiring can
        depend on, not just a hardcoded input/secondary pair."""
        watched_names = set()

        input_port = self.usersettings.get_setting_value("input_port")
        if input_port and input_port != "default":
            descriptive = self._extract_descriptive_port_name(input_port)
            if descriptive:
                watched_names.add(descriptive)

        port_setup_manager = getattr(self, "port_setup_manager", None)
        if port_setup_manager:
            try:
                setup = port_setup_manager.get_setup(int(self.usersettings.get_setting_value("active_port_setup_id")))
            except (TypeError, ValueError):
                setup = None
            if setup and setup.get("auto_connect"):
                for conn in setup.get("extra_connections") or []:
                    source_client = conn.get("source_client")
                    dest_client = conn.get("dest_client")
                    if source_client:
                        watched_names.add(source_client)
                    if dest_client:
                        watched_names.add(dest_client)

        return watched_names

    def auto_reconnect_loop(self):
        """
        Monitor the configured input_port plus every device named in the
        active Setup's extra_connections (see _get_watched_device_names()).
        When any watched device transitions from absent -> present, call
        connectall() to restore its connection(s).
        """
        last_presence = {}  # descriptive/client name -> bool; absent on first sighting

        while self.monitor_running:
            try:
                # Refresh cache periodically in background
                _refresh_port_cache()
                input_names = _get_cached_input_names()

                watched_names = self._get_watched_device_names()

                # extra_connections stores full ALSA client names (from
                # aconnect -l via _parse_client_ports_and_links), while
                # input_port stores mido's "client_name:port_name client:port"
                # strings - different formats, but the client name is always
                # a prefix of the mido string, so a substring check works for
                # both without needing to know which kind of name it is.
                restored = False
                for name in watched_names:
                    present = any(name in n for n in input_names)
                    if present and last_presence.get(name) is False:
                        restored = True
                    last_presence[name] = present

                if restored:
                    logger.info("MIDI port restored. Triggering connectall()")
                    try:
                        self.connectall()
                        logger.info("connectall() completed after port restoration")
                    except Exception as e:
                        logger.info("connectall() raised: {}".format(e))

                # USB hotplug detection doesn't need sub-second latency; a
                # long interval meaningfully cuts continuous ALSA enumeration
                # overhead over a 24/7 uptime (see AUTO_RECONNECT_POLL_SECONDS)
                time.sleep(AUTO_RECONNECT_POLL_SECONDS)
            except Exception as e:
                logger.info("auto_reconnect_loop error: {}".format(e))
                time.sleep(5)
