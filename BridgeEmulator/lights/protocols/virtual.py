"""Light protocol ``virtual``: one light that switches a set of real lights together.

A virtual light keeps its definition in its own ``protocol_cfg``
(``{"members": [light ids in order], "order": n}``), so it is saved, backed up
and restored with ``lights.yaml`` like every other light. The model is LCT015,
whose capabilities include ``streaming.renderer: true``, so entertainment
clients (the Philips TV) can stream to it.

* ``set_light`` does no I/O on the calling thread: it mirrors the state into
  the member lights and hands the change to a ``RestCoalescer``, which sends
  one HTTP ``/state`` per ESP about 50 ms later from a timer thread.
* ``get_light_state`` returns the stored state (no I/O); stateFetch skips the
  protocol anyway.
* ``open_stream`` builds the entertainment output for the virtual lights of a
  stream (see services/entertainment.py); while it is open, REST output to
  its devices is suppressed.

The pure logic lives in services/virtual_lights.py.
"""
import threading
import time
from collections import Counter

import logManager
from services import virtual_lights as core

logging = logManager.logger.get_logger(__name__)

PROTOCOL = "virtual"
MODELID = "LCT015"
FLASH_STATE = {"on": True, "bri": 254, "xy": [0.3227, 0.329], "transitiontime": 0}

_streaming_devices = Counter()
_streaming_lock = threading.Lock()
_test_lock = threading.Lock()


def _bridge_lights():
    # Imported late: configManager imports the light objects, which import this module.
    import configManager
    return configManager.bridgeConfig.yaml_config["lights"]


def light_info(light):
    """The plain description of a real light that services.virtual_lights works with."""
    cfg = light.protocol_cfg or {}
    nr = cfg.get("light_nr")
    try:
        nr = int(nr) if nr is not None else None
    except (TypeError, ValueError):
        nr = None
    return {"id": light.id_v1, "name": light.name, "protocol": light.protocol,
            "ip": cfg.get("ip"), "light_nr": nr, "mac": cfg.get("mac"), "modelid": light.modelid}


def lights_info(lights=None):
    lights = _bridge_lights() if lights is None else lights
    return {lid: light_info(light) for lid, light in list(lights.items())}


def virtual_of(light):
    return core.VirtualLight.from_cfg(light.id_v1, light.name, light.protocol_cfg)


def all_virtuals(lights=None):
    lights = _bridge_lights() if lights is None else lights
    return [virtual_of(l) for l in list(lights.values()) if l.protocol == PROTOCOL]


def is_streaming(device):
    with _streaming_lock:
        return _streaming_devices[device] > 0


def streaming_devices():
    with _streaming_lock:
        return sorted(d for d, n in _streaming_devices.items() if n > 0)


def _http_put(device, payload):
    import requests
    requests.put("http://" + device + "/state", json=payload, timeout=2)


def _log_error(device, error):
    logging.warning("virtual light: /state on %s failed: %s", device, error)


coalescer = core.RestCoalescer(_http_put, is_streaming=is_streaming, on_error=_log_error)


# --------------------------------------------------------------------------
# Light protocol interface
# --------------------------------------------------------------------------

def _members(light):
    lights = _bridge_lights()
    out = []
    for m in virtual_of(light).members:
        obj = lights.get(m)
        if obj is not None and obj.protocol != PROTOCOL:
            out.append(obj)
    return out


def _mirror(member, state):
    """Keep a member's state in line with what it was sent (for apps and the panel)."""
    for key in ("on", "bri", "xy", "ct", "hue", "sat"):
        if key in state and key in member.state:
            member.state[key] = list(state[key]) if isinstance(state[key], list) else state[key]
    if "xy" in state:
        member.state["colormode"] = "xy"
    elif "ct" in state:
        member.state["colormode"] = "ct"
    elif "hue" in state or "sat" in state:
        member.state["colormode"] = "hs"


def set_light(light, data):
    if "lights" in data:   # bundled native_multi/mqtt form; never built for this protocol
        return "ignored"
    members = _members(light)
    for member in members:
        _mirror(member, data)
    coalescer.submit([light_info(m) for m in members], data)
    return "queued"


def get_light_state(light):
    return {key: light.state[key] for key in ("on", "bri", "xy", "ct", "hue", "sat", "colormode") if key in light.state}


def discover(detectedLights, *args):
    # Virtual lights are created in the panel, never discovered.
    return detectedLights


# --------------------------------------------------------------------------
# Entertainment
# --------------------------------------------------------------------------

class _Stream(core.VirtualStreamSender):
    """A sender that marks its devices as streaming until closed."""

    def __init__(self, layout):
        core.VirtualStreamSender.__init__(self, layout)
        self._registered = self.devices
        with _streaming_lock:
            _streaming_devices.update(self._registered)

    def close(self):
        if not self.closed:
            with _streaming_lock:
                _streaming_devices.subtract(self._registered)
        core.VirtualStreamSender.close(self)


def open_stream(stream_lights):
    """Entertainment output for the virtual lights among ``stream_lights``, or None.

    Never raises: a broken definition must not stop the stream of the other lights.
    """
    try:
        virtuals = [virtual_of(l) for l in stream_lights if l.protocol == PROTOCOL]
        if not virtuals:
            return None
        info = lights_info()
        errors, warnings = core.validate(all_virtuals(), info)
        for problem in errors + warnings:
            logging.warning("virtual light: %s", problem)
        stream = _Stream(core.build_stream_layout(virtuals, info))
        logging.info("virtual lights: streaming %d virtual lights to %d devices",
                     len(virtuals), len(stream.devices))
        return stream
    except Exception:
        logging.exception("virtual lights: cannot set up streaming")
        return None


# --------------------------------------------------------------------------
# Test actions for the panel
# --------------------------------------------------------------------------

def current_command(state):
    """A /state command that brings members back to the virtual light's state."""
    if not state.get("on", False):
        return {"on": False, "transitiontime": 0}
    cmd = {"on": True, "transitiontime": 0}
    if "bri" in state:
        cmd["bri"] = state["bri"]
    mode = state.get("colormode")
    if mode == "ct" and "ct" in state:
        cmd["ct"] = state["ct"]
    elif mode == "hs" and "hue" in state:
        cmd["hue"] = state["hue"]
        cmd["sat"] = state.get("sat", 254)
    elif "xy" in state:
        cmd["xy"] = list(state["xy"])
    return cmd


def _send_now(light, state):
    infos = [light_info(m) for m in _members(light)]
    core.RestCoalescer(_http_put, timer=_immediate, is_streaming=is_streaming,
                       on_error=_log_error).submit(infos, state)


def _immediate(delay, fn):
    class _Now(object):
        def start(self):
            fn()
    return _Now()


def test_busy_reason(lights_to_test):
    """Why a test cannot run now, or None."""
    for light in lights_to_test:
        for m in _members(light):
            info = light_info(m)
            handler = core.member_handler(info)
            if handler is not None and info.get("ip") and is_streaming(handler.device_key(info)):
                return "an entertainment stream is active on %s" % handler.device_key(info)
    if _test_lock.locked():
        return "another test is still running"
    return None


def _run_test(steps):
    def run():
        with _test_lock:
            for light, on_s in steps:
                try:
                    _send_now(light, FLASH_STATE)
                    time.sleep(on_s)
                    _send_now(light, current_command(light.state))
                except Exception:
                    logging.exception("virtual light test failed for %s", light.id_v1)
    t = threading.Thread(target=run, daemon=True)
    t.start()
    return t


def flash(light, on_s=0.8):
    """Members of one virtual light white for ``on_s`` seconds, then back to its state."""
    return _run_test([(light, on_s)])


def chase(lights_in_order, step_s=0.5):
    """Flash the virtual lights one after the other, in their order."""
    return _run_test([(light, step_s) for light in lights_in_order])
