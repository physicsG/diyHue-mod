"""Light protocol ``virtual``: one light that switches a set of real lights together.

A virtual light keeps its definition in its own ``protocol_cfg``
(``{"members": [light ids], "blend": {member id: {"with": id, "mix": %}}}``),
so it is saved, backed up
and restored with ``lights.yaml`` like every other light. The model is LCT015,
whose capabilities include ``streaming.renderer: true``, so entertainment
clients (the Philips TV) can stream to it.

* ``set_light`` does no I/O on the calling thread: it works out the new state
  of every segment the change touches (its own members, blended or not, and
  members of other virtual lights that blend with it), mirrors it into those
  lights and hands it to a ``RestCoalescer``, which sends one HTTP ``/state``
  per ESP about 50 ms later from a timer thread.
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
from functions.colors import convert_rgb_xy, convert_xy, hsv_to_rgb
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


def _levels(state):
    """(on, bri, (r, g, b) at full brightness) of a light state, for blending."""
    on = bool(state.get("on", False))
    bri = state.get("bri") or 0
    rgb = _state_rgb_tuple(dict(state, on=True), 254)
    return on, bri, rgb


def segment_states(light, data):
    """[(member Light, info, state to send)] for the segments a change of ``light`` touches.

    Unblended members of ``light`` get the change itself (``data``), so ct
    and hs commands stay exact. Blended segments get a full state computed
    from both virtual lights' current states.
    """
    lights = _bridge_lights()
    info = lights_info(lights)
    out = []
    for member_info, primary, secondary, mix in core.rest_targets(light.id_v1, all_virtuals(lights), info):
        member = lights.get(member_info["id"])
        if member is None:
            continue
        if secondary is None:
            out.append((member, member_info, data))
            continue
        p_light, s_light = lights.get(primary), lights.get(secondary)
        if p_light is None or s_light is None:
            continue
        on, bri, rgb = core.blend_levels(_levels(p_light.state), _levels(s_light.state), mix)
        if on:
            state = {"on": True, "bri": max(1, min(254, bri)), "xy": convert_rgb_xy(*rgb)}
        else:
            state = {"on": False}
        if "transitiontime" in data:
            state["transitiontime"] = data["transitiontime"]
        out.append((member, member_info, state))
    return out


def set_light(light, data):
    if "lights" in data:   # bundled native_multi/mqtt form; never built for this protocol
        return "ignored"
    for member, member_info, state in segment_states(light, data):
        _mirror(member, state)
        coalescer.submit([member_info], state)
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

    def __init__(self, segments):
        core.VirtualStreamSender.__init__(self, segments)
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
        stream_ids = [l.id_v1 for l in stream_lights if l.protocol == PROTOCOL]
        if not stream_ids:
            return None
        lights = _bridge_lights()
        info = lights_info(lights)
        virtuals = all_virtuals(lights)
        errors, warnings = core.validate(virtuals, info)
        for problem in errors + warnings:
            logging.warning("virtual light: %s", problem)
        stream = _Stream(core.build_stream_layout(virtuals, info, stream_ids))
        # A blend partner outside the stream keeps its current colour.
        for vid in {seg[i] for seg in stream.segments for i in (2, 3)} - set(stream_ids) - {None}:
            if vid in lights:
                stream.set_colour(vid, _state_rgb_tuple(lights[vid].state))
        logging.info("virtual lights: streaming %d virtual lights to %d devices",
                     len(stream_ids), len(stream.devices))
        return stream
    except Exception:
        logging.exception("virtual lights: cannot set up streaming")
        return None


def state_rgb(state):
    """Approximate display colour of a light state as "#rrggbb" ("#000000" when off)."""
    return "#%02x%02x%02x" % _state_rgb_tuple(state)


def _state_rgb_tuple(state, bri=None):
    """(r, g, b) 0..255 of a light state; ``bri`` overrides its brightness."""
    if not state.get("on", False):
        return (0, 0, 0)
    bri = (state.get("bri") or 0) if bri is None else bri
    mode = state.get("colormode")
    try:
        if mode == "ct" and "ct" in state:
            rgb = _ct_rgb(state["ct"], bri)
        elif mode == "hs" and "hue" in state:
            rgb = hsv_to_rgb(state["hue"], state.get("sat", 254), bri)
        elif state.get("xy"):
            x, y = state["xy"]
            rgb = convert_xy(x, y, bri) if y else [0, 0, 0]
        else:
            rgb = [bri, bri, bri]
    except (TypeError, ValueError, ZeroDivisionError):
        rgb = [bri, bri, bri]
    return tuple(max(0, min(255, int(round(c)))) for c in rgb[:3])


def _ct_rgb(mired, bri):
    """Rough white point for a mired value (Tanner Helland's fit), scaled by bri."""
    import math
    k = 10000.0 / max(153, min(500, mired))   # kelvin / 100
    r = 255 if k <= 66 else 329.7 * ((k - 60) ** -0.1332)
    g = 99.47 * math.log(k) - 161.12 if k <= 66 else 288.12 * ((k - 60) ** -0.0755)
    b = 255 if k >= 66 else (0 if k <= 19 else 138.52 * math.log(k - 10) - 305.04)
    scale = bri / 254.0
    return [max(0, min(255, c)) * scale for c in (r, g, b)]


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


def _sender_now():
    """A coalescer that sends only when flush() is called (on the test thread)."""
    return core.RestCoalescer(_http_put, timer=_manual, is_streaming=is_streaming, on_error=_log_error)


def _send_now(light, state):
    """Send ``state`` to the members of ``light`` (blends left out), right now."""
    sender = _sender_now()
    sender.submit([light_info(m) for m in _members(light)], state)
    sender.flush()


def _restore_now(light):
    """Bring every segment ``light`` touches back to its current (blended) state."""
    sender = _sender_now()
    for member, member_info, state in segment_states(light, current_command(light.state)):
        sender.submit([member_info], state)
    sender.flush()


def _manual(delay, fn):
    class _Manual(object):
        def start(self):
            pass
    return _Manual()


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
                    _restore_now(light)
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
