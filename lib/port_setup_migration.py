import re

from lib.log_setup import logger


def _descriptive_name_parts(port_string):
    """Split a mido-style port string (e.g. 'Roland Digital Piano:Roland
    Digital Piano MIDI 1 20:0') into (client_name, port_name), stripping the
    trailing volatile 'client:port' ALSA id first. This mirrors the
    descriptive-name convention capture_custom_connections()/extra_connections
    already use (lib/connectall.py), so a migrated bridge resolves through
    apply_custom_connections() exactly the same way any other Setup-drawn
    connection does. Returns (None, None) for an empty/'default' input."""
    if not port_string or port_string == "default":
        return None, None

    parts = port_string.split()
    if len(parts) > 1 and re.match(r"^\d+:\d+$", parts[-1]):
        parts = parts[:-1]
    descriptive = ' '.join(parts)

    if ':' in descriptive:
        client, port = descriptive.split(':', 1)
        return client, port
    return descriptive, descriptive


def _bridge_connections(input_port, secondary_port):
    """Build the two one-way {source_client, source_port, dest_client,
    dest_port} dicts that make up a two-way input<->secondary bridge, in the
    same shape apply_custom_connections()/extra_connections expect. Returns
    [] if either side's name can't be parsed."""
    in_client, in_port = _descriptive_name_parts(input_port)
    sec_client, sec_port = _descriptive_name_parts(secondary_port)
    if not in_client or not sec_client:
        return []
    return [
        {"source_client": in_client, "source_port": in_port,
         "dest_client": sec_client, "dest_port": sec_port},
        {"source_client": sec_client, "source_port": sec_port,
         "dest_client": in_client, "dest_port": in_port},
    ]


def _log_migrated(setup_name, input_port, secondary_port):
    logger.info(f"secondary_input_port migration: bridged '{input_port}' <-> "
                f"'{secondary_port}' into Setup '{setup_name}'")
    # Track how often the actually-motivating "Midi Through"/RtMidi virtual-thru
    # use case shows up on real installs (architecture plan, section 2 step 5),
    # rather than deleting the legacy field blind to how common it is.
    if "Through" in secondary_port or "RtMidi" in secondary_port:
        logger.info("secondary_input_port migration: migrated device name looks like a "
                     "virtual-thru client (contains 'Through'/'RtMidi') - this bridge now "
                     "depends on apply_custom_connections()'s per-call allow_names to "
                     "actually connect (see lib/connectall.py)")


def migrate_secondary_input_port(usersettings, port_setup_manager):
    """One-time, idempotent migration from the deprecated primary/secondary
    input model to the Setup + extra_connections model.

    Converts a non-empty legacy secondary_input_port into extra_connections
    on Setup(s), with auto_connect=True, so a user who already relied on the
    input<->secondary ALSA bridge keeps getting it after upgrading, without
    manual action. See Docs/analysis/architecture_decision_single_input.md,
    section 2, for the full rationale, and section 1.5 for exactly where in
    ComponentInitializer this must be called (right after
    self.port_setup_manager is constructed, before Phase 2/MidiPorts) - this
    function itself has no dependency on MidiPorts or any later component,
    only on usersettings and port_setup_manager.

    Idempotent via the secondary_input_port_migrated flag: a no-op on every
    startup after the first successful run (or the first run where there was
    nothing to migrate).
    """
    if usersettings.get_setting_value("secondary_input_port_migrated") == "1":
        return

    secondary = usersettings.get_setting_value("secondary_input_port")
    setups = port_setup_manager._list_setups_with_legacy_secondary()

    # The global usersettings.secondary_input_port only reflects whichever
    # Setup was last applied - a different, currently-inactive Setup can
    # still carry its own non-default secondary_input_port in its own SQLite
    # row. Checking the global value alone (and returning early when it's
    # "default") would silently drop that Setup's bridge with no log at all.
    # So: only skip migration entirely when NEITHER the global value NOR any
    # individual Setup row has a real (non-default) legacy secondary.
    any_setup_has_secondary = any(
        s.get("secondary_input_port") and s.get("secondary_input_port") != "default"
        for s in setups
    )
    if (not secondary or secondary == "default") and not any_setup_has_secondary:
        usersettings.change_setting_value("secondary_input_port_migrated", "1")
        return

    if setups:
        migrated_any = False
        for setup in setups:
            setup_secondary = setup.get("secondary_input_port")
            if not setup_secondary or setup_secondary == "default":
                continue
            bridge = _bridge_connections(setup["input_port"], setup_secondary)
            if not bridge:
                continue
            existing = setup.get("extra_connections") or []
            merged = existing + [c for c in bridge if c not in existing]
            port_setup_manager.update_setup(
                setup["id"], setup["name"], setup["priority"], setup["input_port"],
                setup["play_port"], True, extra_connections=merged,
            )
            migrated_any = True
            _log_migrated(setup["name"], setup["input_port"], setup_secondary)
        if not migrated_any and secondary and secondary != "default":
            # Symmetric edge case: Setups exist, none carries its own legacy
            # secondary_input_port row, but the global value is still set -
            # can happen with inconsistent/hand-edited legacy data. Don't
            # silently drop it: auto-create a Setup for it, same as the
            # no-Setups-at-all branch below.
            input_port = usersettings.get_setting_value("input_port")
            play_port = usersettings.get_setting_value("play_port")
            bridge = _bridge_connections(input_port, secondary)
            if bridge:
                # priority is UNIQUE - unlike the no-Setups-at-all branch,
                # Setups already exist here, so 1 could collide.
                next_priority = max((s["priority"] for s in setups), default=0) + 1
                created = port_setup_manager.create_setup(
                    "Migrated setup", next_priority, input_port, play_port, True,
                    extra_connections=bridge)
                usersettings.change_setting_value("active_port_setup_id", created["id"])
                migrated_any = True
                _log_migrated(created["name"], input_port, secondary)
        if not migrated_any:
            logger.info("secondary_input_port migration: Setup(s) already exist but none had "
                        "a legacy secondary_input_port configured; nothing to migrate")
    else:
        # No Setups at all yet - auto-create one so the bridge isn't lost
        # (architecture plan section 2, step 3).
        input_port = usersettings.get_setting_value("input_port")
        play_port = usersettings.get_setting_value("play_port")
        bridge = _bridge_connections(input_port, secondary)
        if bridge:
            created = port_setup_manager.create_setup(
                "Migrated setup", 1, input_port, play_port, True, extra_connections=bridge)
            usersettings.change_setting_value("active_port_setup_id", created["id"])
            _log_migrated(created["name"], input_port, secondary)
        else:
            logger.info("secondary_input_port migration: input_port/secondary_input_port "
                        "names couldn't be parsed, skipping auto-created Setup")

    usersettings.change_setting_value("secondary_input_port_migrated", "1")
