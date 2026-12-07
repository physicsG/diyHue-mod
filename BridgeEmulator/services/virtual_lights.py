"""Virtual lights: one diyHue light that switches a set of real lights together.

A virtual light is an ordinary diyHue light (protocol ``virtual``) whose
*members* are real lights. Setting it, through the REST API or an
entertainment stream, sets every member to its colour. Each real light is the
member (its *primary*) of at most one virtual light. Optionally a member can
also blend with a second virtual light: its colour is then
``lerp(primary, secondary, mix)`` in RGB, brightness blended the same way
(mix 0 % = primary only, 100 % = secondary only).

This module is the pure part: it imports only the standard library, so it can
be tested with ``python -m unittest`` and no installed packages. It knows
nothing about diyHue's Light objects. Callers describe the real lights as
plain dicts ("light infos"):

    {"id": "7", "name": "Strip A 1", "protocol": "native_multi",
     "ip": "192.168.1.20", "light_nr": 1, "mac": "aa:bb:..", "modelid": "LST002"}

Building blocks:

* ``VirtualLight`` and ``validate``: the model and its rules (a member in at
  most one virtual light, a blend partner different from the primary, mix
  0..100, members must be supported, at most 10 lights per ESP device, a
  warning for virtual light ids above 50).
* ``MEMBER_PROTOCOLS``: the per-protocol hook. Only ``native_multi`` (diyHue's
  ESP firmware) is supported for now; another protocol is added by giving it
  an entry here.
* ``group_members_by_device`` / ``build_stream_layout`` / ``build_packet``:
  member lights per physical device and the UDP packet for one device.
  ``sort_virtuals`` orders virtual lights by their first segment on the
  devices (device, then light_nr); there is no separate order.
* ``VirtualStreamSender``: during entertainment streaming, one UDP packet per
  device per read with all its segments from all virtual lights, blends
  recomputed when either side changes, latest frame wins, keepalive at most
  0.5 s apart.
* ``blend_rgb`` / ``blend_levels`` / ``rest_targets``: the blend maths and the
  segments a REST change of one virtual light touches.
* ``RestCoalescer``: outside streaming, changes are collected for about 50 ms
  and then sent as one HTTP ``/state`` call per device; nothing is sent while
  a stream is active.
"""
import json
import threading
import time

NATIVE_PORT = 2100
MAX_LIGHTS_PER_DEVICE = 10   # firmware: state lights[10], packetBuffer[46], no bounds checks
MAX_TV_LIGHT_ID = 50         # the Philips TV parses light ids 1..50 only
KEEPALIVE_S = 0.5            # firmware leaves entertainment mode after 1.5 s without a packet
COALESCE_S = 0.05
GRADIENT_MODELS = ("LCX001", "LCX002", "LCX003", "915005987201", "LCX004", "LCX006")

# Keys of a v1 state that are forwarded to member lights.
FORWARD_KEYS = ("on", "bri", "xy", "ct", "hue", "sat", "alert", "transitiontime")


class VirtualLight(object):
    """A virtual light: id, name, member light ids and optional blends.

    ``blend`` maps a member id to ``{"with": <virtual id>, "mix": 0..100}``:
    that member shows ``lerp(this light, the other light, mix %)``.
    """

    def __init__(self, id, name, members=None, blend=None):
        self.id = str(id)
        self.name = name
        self.members = [str(m) for m in (members or [])]
        self.blend = {}
        for m, b in (blend or {}).items():
            if isinstance(b, dict) and b.get("with") not in (None, ""):
                self.blend[str(m)] = {"with": str(b["with"]), "mix": b.get("mix", 50)}

    @classmethod
    def from_cfg(cls, id, name, protocol_cfg):
        cfg = protocol_cfg or {}
        # Older virtual lights (an earlier attempt) stored their members as
        # ``linked_lights``; read those as members so they keep working. The
        # first save writes ``members`` and from then on that key wins.
        members = cfg["members"] if "members" in cfg else cfg.get("linked_lights", [])
        return cls(id, name, members, cfg.get("blend", {}))

    def to_cfg(self):
        return {"members": list(self.members),
                "blend": {m: dict(b) for m, b in self.blend.items()}}

    def to_dict(self):
        d = self.to_cfg()
        d.update({"id": self.id, "name": self.name})
        return d

    def secondary(self, member):
        """(virtual id, mix 0..1) of a member's blend, or None."""
        b = self.blend.get(str(member))
        if not b or b["with"] == self.id:
            return None
        try:
            mix = float(b["mix"])
        except (TypeError, ValueError):
            return None
        if not 0 <= mix <= 100:
            return None
        return b["with"], mix / 100.0

    def __repr__(self):
        return "VirtualLight(%r, %r, %r, %r)" % (self.id, self.name, self.members, self.blend)


def segment_key(info):
    """Position of a real light on the devices: (device, light_nr)."""
    handler = member_handler(info) if info else None
    if handler is None or handler.check(info):
        return ("~", 0, str((info or {}).get("id")))
    return (handler.device_key(info), info["light_nr"], "")


def ordered_members(virtual, lights_info):
    """Member ids in device segment order (missing lights last)."""
    return sorted(virtual.members, key=lambda m: segment_key(lights_info.get(m, {"id": m})))


def sort_virtuals(virtuals, lights_info=None):
    """Virtual lights in display/chase order: by their first segment, then id."""
    lights_info = lights_info or {}

    def key(v):
        positions = [segment_key(lights_info.get(m, {"id": m})) for m in v.members]
        return (min(positions) if positions else ("~~",), _id_key(v.id))
    return sorted(virtuals, key=key)


def _id_key(light_id):
    try:
        return (0, int(light_id))
    except (TypeError, ValueError):
        return (1, str(light_id))


# --------------------------------------------------------------------------
# Per-protocol hook
# --------------------------------------------------------------------------

class NativeMultiMember(object):
    """diyHue ESP firmware (``native_multi``): UDP 2100 for streaming, HTTP /state for REST."""

    name = "native_multi"

    @staticmethod
    def check(info):
        """Return an error string, or None when the light can be a member."""
        if not info.get("ip"):
            return "has no IP address"
        nr = info.get("light_nr")
        if not isinstance(nr, int) or nr < 1:
            return "has no valid light_nr"
        if nr > MAX_LIGHTS_PER_DEVICE:
            return "has light_nr %d, the firmware holds at most %d lights per device" % (nr, MAX_LIGHTS_PER_DEVICE)
        if info.get("modelid") in GRADIENT_MODELS:
            return "is a gradient light, which is not supported as a member"
        return None

    @staticmethod
    def device_key(info):
        # "ip:port" is accepted by diyHue for native lights; the UDP target is the host part.
        return info["ip"]

    @staticmethod
    def stream_index(info):
        return info["light_nr"] - 1

    @staticmethod
    def rest_key(info):
        return str(info["light_nr"])


MEMBER_PROTOCOLS = {"native_multi": NativeMultiMember}


def member_handler(info):
    return MEMBER_PROTOCOLS.get(info.get("protocol"))


# --------------------------------------------------------------------------
# Validation and grouping
# --------------------------------------------------------------------------

def validate(virtuals, lights_info):
    """Check a set of virtual lights against the real lights.

    ``virtuals``: iterable of VirtualLight. ``lights_info``: {light id: info}.
    Returns ``(errors, warnings)``, two lists of strings. Errors make the set
    unusable (the panel refuses to save it); warnings are shown only.
    """
    errors = []
    warnings = []
    virtuals = list(virtuals)
    virtual_ids = {v.id for v in virtuals}
    owner = {}
    per_device = {}
    for v in sort_virtuals(virtuals, lights_info):
        for m, b in sorted(v.blend.items()):
            if m not in v.members:
                warnings.append("Blend for light %s in virtual light %s is ignored: it is not a member" % (m, v.id))
            elif b["with"] == v.id:
                errors.append("Light %s blends with its own virtual light %s; the second virtual light must differ"
                              % (m, v.id))
            elif b["with"] not in virtual_ids:
                warnings.append("Light %s blends with virtual light %s, which does not exist (blend ignored)"
                                % (m, b["with"]))
            else:
                try:
                    mix = float(b["mix"])
                except (TypeError, ValueError):
                    mix = -1
                if not 0 <= mix <= 100:
                    errors.append("Light %s: mix %r must be 0..100 %%" % (m, b["mix"]))
        try:
            if int(v.id) > MAX_TV_LIGHT_ID:
                warnings.append("Virtual light %s (%s) has id %s: the Philips TV only sees light ids 1..%d"
                                % (v.id, v.name, v.id, MAX_TV_LIGHT_ID))
        except ValueError:
            pass
        seen = set()
        for m in v.members:
            if m in seen:
                errors.append("Light %s is listed twice in virtual light %s (%s)" % (m, v.id, v.name))
                continue
            seen.add(m)
            if m in virtual_ids:
                errors.append("Virtual light %s cannot be a member of virtual light %s" % (m, v.id))
                continue
            if m in owner:
                errors.append("Light %s is already a member of virtual light %s; a light can be in one virtual light only"
                              % (m, owner[m]))
                continue
            owner[m] = v.id
            info = lights_info.get(m)
            if info is None:
                warnings.append("Member light %s of virtual light %s (%s) does not exist (any more)" % (m, v.id, v.name))
                continue
            handler = member_handler(info)
            if handler is None:
                errors.append("Light %s (%s) uses protocol %s; only %s lights can be members for now"
                              % (m, info.get("name", m), info.get("protocol"), ", ".join(sorted(MEMBER_PROTOCOLS))))
                continue
            problem = handler.check(info)
            if problem:
                errors.append("Light %s (%s) %s" % (m, info.get("name", m), problem))
                continue
            per_device.setdefault((handler.name, handler.device_key(info)), set()).add(m)
    # The firmware limit counts every light of a device, members or not.
    device_lights = {}
    for lid, info in lights_info.items():
        handler = member_handler(info)
        if handler is not None and info.get("ip"):
            device_lights.setdefault((handler.name, handler.device_key(info)), set()).add(lid)
    for key in sorted(per_device):
        count = len(device_lights.get(key, set()) | per_device[key])
        if count > MAX_LIGHTS_PER_DEVICE:
            errors.append("Device %s has %d lights; the ESP firmware holds at most %d"
                          % (key[1], count, MAX_LIGHTS_PER_DEVICE))
    return errors, warnings


def group_members_by_device(virtual, lights_info):
    """Members of one virtual light per device: {device key: [info, ...]} in member order.

    Members that do not exist or are not supported are left out.
    """
    out = {}
    for m in virtual.members:
        info = lights_info.get(m)
        if info is None:
            continue
        handler = member_handler(info)
        if handler is None or handler.check(info):
            continue
        out.setdefault(handler.device_key(info), []).append(info)
    return out


def build_stream_layout(virtuals, lights_info, stream_ids=None):
    """Segments to stream: [(device, index, primary id, secondary id or None, mix 0..1)].

    ``virtuals`` are all virtual lights (blend partners are looked up among
    them); ``stream_ids`` are the ids in the stream (None: all). A segment is
    streamed when its primary or its blend partner is in the stream.
    """
    ids = {v.id for v in virtuals}
    stream_ids = ids if stream_ids is None else {str(i) for i in stream_ids}
    segments = []
    for v in virtuals:
        for device, infos in group_members_by_device(v, lights_info).items():
            handler = member_handler(infos[0])
            for info in infos:
                sec = v.secondary(info["id"])
                if sec is not None and sec[0] not in ids:
                    sec = None
                if v.id not in stream_ids and (sec is None or sec[0] not in stream_ids):
                    continue
                segments.append((device, handler.stream_index(info), v.id,
                                 sec[0] if sec else None, sec[1] if sec else 0.0))
    return segments


def blend_rgb(primary, secondary, mix):
    """lerp in RGB; mix 0..1 (0 = primary)."""
    return tuple(int(round(p + (s - p) * mix)) for p, s in zip(primary, secondary))


def blend_levels(primary, secondary, mix):
    """Blend two (on, bri, (r, g, b) at full brightness) for REST: (on, bri, rgb).

    An off side counts as brightness 0 and does not pull the colour.
    """
    p_on, p_bri, p_rgb = primary
    s_on, s_bri, s_rgb = secondary
    p_bri = p_bri if p_on else 0
    s_bri = s_bri if s_on else 0
    bri = int(round(p_bri + (s_bri - p_bri) * mix))
    if p_on and s_on:
        rgb = blend_rgb(p_rgb, s_rgb, mix)
    else:
        rgb = tuple(s_rgb if s_on and not p_on else p_rgb)
    return bri > 0, bri, rgb


def rest_targets(virtual_id, virtuals, lights_info):
    """Segments a change of ``virtual_id`` touches: [(info, primary id, secondary id|None, mix)].

    Its own members (blended or not) and members of other virtual lights that
    blend with it.
    """
    virtual_id = str(virtual_id)
    ids = {v.id for v in virtuals}
    out = []
    for v in virtuals:
        for infos in group_members_by_device(v, lights_info).values():
            for info in infos:
                sec = v.secondary(info["id"])
                if sec is not None and sec[0] not in ids:
                    sec = None
                if v.id == virtual_id or (sec is not None and sec[0] == virtual_id):
                    out.append((info, v.id, sec[0] if sec else None, sec[1] if sec else 0.0))
    return out


def build_packet(segments):
    """native_multi entertainment packet: ``[light_nr-1, R, G, B]`` per segment, by index.

    ``segments``: {index: (r, g, b)}. At most MAX_LIGHTS_PER_DEVICE entries
    (40 bytes) fit the firmware's 46-byte buffer.
    """
    if len(segments) > MAX_LIGHTS_PER_DEVICE:
        raise ValueError("%d segments for one device, at most %d" % (len(segments), MAX_LIGHTS_PER_DEVICE))
    out = bytearray()
    for index in sorted(segments):
        if not 0 <= index < MAX_LIGHTS_PER_DEVICE:
            raise ValueError("segment index %r out of range" % (index,))
        r, g, b = segments[index]
        out += bytes((index, _byte(r), _byte(g), _byte(b)))
    return bytes(out)


def _byte(value):
    return max(0, min(255, int(value)))


def list_devices(lights_info, virtuals=()):
    """Supported devices with their lights, for the panel.

    Returns a list of {"ip", "mac", "protocol", "lights": [{"id", "name",
    "light_nr", "virtual", "supported", "problem"}]} sorted by ip, lights by
    light_nr. ``virtual`` is the id of the virtual light that owns the light.
    """
    owner = {}
    for v in virtuals:
        for m in v.members:
            owner.setdefault(m, v.id)
    devices = {}
    for lid, info in lights_info.items():
        handler = member_handler(info)
        if handler is None or not info.get("ip"):
            continue
        key = (handler.name, handler.device_key(info))
        dev = devices.setdefault(key, {"ip": key[1], "mac": info.get("mac"), "protocol": handler.name, "lights": []})
        if not dev["mac"] and info.get("mac"):
            dev["mac"] = info.get("mac")
        problem = handler.check(info)
        dev["lights"].append({"id": lid, "name": info.get("name", lid), "light_nr": info.get("light_nr"),
                              "virtual": owner.get(lid), "supported": problem is None, "problem": problem})
    result = []
    for key in sorted(devices):
        dev = devices[key]
        dev["lights"].sort(key=lambda l: (l["light_nr"] if isinstance(l["light_nr"], int) else 999, _id_key(l["id"])))
        dev["too_many"] = len(dev["lights"]) > MAX_LIGHTS_PER_DEVICE
        result.append(dev)
    return result


# --------------------------------------------------------------------------
# Streaming
# --------------------------------------------------------------------------

class VirtualStreamSender(object):
    """Entertainment output for the virtual lights of one stream.

    ``segments`` comes from ``build_stream_layout``. ``set_colour`` only
    records a virtual light's colour (latest wins) and marks the devices of
    every segment that depends on it, as primary or as blend partner.
    ``send(now)`` sends one UDP packet per device that changed since its last
    packet, or whose last packet is ``keepalive`` seconds old. Call ``send``
    once per read of the stream, after all frames of that read, so a backlog
    of frames becomes one packet per device.
    """

    def __init__(self, segments, sock=None, keepalive=KEEPALIVE_S, port=NATIVE_PORT):
        self.segments = list(segments)
        self.keepalive = keepalive
        self.port = port
        self._sock = sock
        self._own_sock = sock is None
        self._colours = {}       # virtual id -> (r, g, b)
        self._deps = {}          # virtual id -> devices
        self._by_device = {}     # device -> [(index, primary, secondary, mix)]
        for device, index, primary, secondary, mix in self.segments:
            self._by_device.setdefault(device, []).append((index, primary, secondary, mix))
            for vid in (primary, secondary):
                if vid is not None:
                    self._deps.setdefault(vid, set()).add(device)
        self._dirty = set()
        self._last_sent = {}     # device -> monotonic time
        self.sent = 0
        self.errors = 0
        self.closed = False

    def __contains__(self, virtual_id):
        return str(virtual_id) in self._deps

    @property
    def devices(self):
        return sorted(self._by_device)

    def set_colour(self, virtual_id, rgb):
        virtual_id = str(virtual_id)
        devices = self._deps.get(virtual_id)
        if not devices:
            return False
        colour = (_byte(rgb[0]), _byte(rgb[1]), _byte(rgb[2]))
        if self._colours.get(virtual_id) != colour:
            self._colours[virtual_id] = colour
            self._dirty.update(devices)
        return True

    def device_segments(self, device):
        """{index: (r, g, b)} for one device from the current colours."""
        out = {}
        for index, primary, secondary, mix in self._by_device.get(device, ()):
            p = self._colours.get(primary)
            s = self._colours.get(secondary) if secondary is not None else None
            if p is not None and s is not None:
                out[index] = blend_rgb(p, s, mix)
            elif p is not None or s is not None:
                out[index] = p if p is not None else s
        return out

    def packet(self, device):
        return build_packet(self.device_segments(device))

    def send(self, now=None):
        """Send what is due; returns the number of packets sent."""
        if self.closed:
            return 0
        now = time.monotonic() if now is None else now
        count = 0
        for device in sorted(self._by_device):
            due = device in self._dirty or now - self._last_sent.get(device, -1e9) >= self.keepalive
            if not due:
                continue
            packet = self.packet(device)
            if not packet:
                continue
            try:
                self._socket().sendto(packet, (device.split(":")[0], self.port))
            except OSError:
                # Unreachable or buffer full: drop this packet, the next read retries.
                self.errors += 1
                continue
            self._dirty.discard(device)
            self._last_sent[device] = now
            self.sent += 1
            count += 1
        return count

    def _socket(self):
        if self._sock is None:
            import socket
            self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self._sock.setblocking(False)
        return self._sock

    def close(self):
        self.closed = True
        if self._own_sock and self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None


# --------------------------------------------------------------------------
# REST (outside streaming)
# --------------------------------------------------------------------------

def forward_state(state):
    """The part of a v1 state that member lights receive."""
    return {k: state[k] for k in FORWARD_KEYS if k in state}


class RestCoalescer(object):
    """Collect member state changes and send one call per device.

    ``submit(member infos, state)`` merges the state into the pending payload
    of each member's device; the first submit arms a timer of ``delay``
    seconds and the timer's ``flush`` sends one ``http(device, payload)`` per
    device, with payload ``{"<light_nr>": {...}}`` as native_multi.set_light
    sends it. A group command that reaches ten virtual lights separately
    therefore becomes one call per device. While ``is_streaming(device)`` is
    true nothing is sent to that device and its changes are dropped (the
    entertainment stream owns it).

    ``http(device, payload)`` and ``timer(delay, fn)`` (returning an object
    with ``start()``) are injectable for tests.
    """

    def __init__(self, http, timer=None, delay=COALESCE_S, is_streaming=None, on_error=None):
        self.http = http
        self.timer = timer or _thread_timer
        self.delay = delay
        self.is_streaming = is_streaming or (lambda device: False)
        self.on_error = on_error
        self._lock = threading.Lock()
        self._pending = {}       # device -> {rest key: state}
        self._armed = False
        self.calls = 0
        self.suppressed = 0

    def submit(self, members, state):
        """Queue ``state`` for the member infos; returns the number of members queued."""
        state = forward_state(state)
        if not state:
            return 0
        queued = 0
        with self._lock:
            for info in members:
                handler = member_handler(info)
                if handler is None or handler.check(info):
                    continue
                device = handler.device_key(info)
                if self.is_streaming(device):
                    self.suppressed += 1
                    continue
                slot = self._pending.setdefault(device, {}).setdefault(handler.rest_key(info), {})
                slot.update(json.loads(json.dumps(state)))   # a private copy (xy lists)
                queued += 1
            arm = queued and not self._armed
            if arm:
                self._armed = True
        if arm:
            self.timer(self.delay, self.flush).start()
        return queued

    def flush(self):
        """Send the pending payloads; returns {device: payload} that was sent."""
        with self._lock:
            pending, self._pending = self._pending, {}
            self._armed = False
        sent = {}
        for device in sorted(pending):
            if self.is_streaming(device):   # a stream started meanwhile
                self.suppressed += 1
                continue
            payload = pending[device]
            try:
                self.http(device, payload)
                sent[device] = payload
                self.calls += 1
            except Exception as e:  # one unreachable ESP must not block the others
                if self.on_error is not None:
                    self.on_error(device, e)
        return sent


def _thread_timer(delay, fn):
    t = threading.Timer(delay, fn)
    t.daemon = True
    return t
