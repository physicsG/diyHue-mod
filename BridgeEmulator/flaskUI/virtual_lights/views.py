"""Virtual lights panel: the page and its JSON API.

Every route needs a web login (flask_login), like the other pages of the web
interface. Changing routes accept only JSON bodies: a cross-site form post
cannot send application/json without a CORS preflight, and this blueprint has
no CORS (HueEmulator3 enables it for /api/* and /clip/* only).

Definitions live in each virtual light's protocol_cfg and are saved with
lights.yaml (configManager.bridgeConfig.mark_dirty("lights")).
"""
import threading

from flask import Blueprint, render_template, request, jsonify
import flask_login

import configManager
import logManager
from lights.protocols import virtual
from services import virtual_lights as core

logging = logManager.logger.get_logger(__name__)
bridgeConfig = configManager.bridgeConfig.yaml_config

virtual_lights = Blueprint('virtual_lights', __name__)

API = '/virtual-lights/api'
_edit_lock = threading.RLock()   # Flask serves requests on threads: one edit at a time
MAX_NAME = 32


def _locked(view):
    """Run a changing route under the edit lock (read, validate and write as one step)."""
    from functools import wraps

    @wraps(view)
    def wrapper(*args, **kwargs):
        with _edit_lock:
            return view(*args, **kwargs)
    return wrapper


def _error(message, status=400, **extra):
    body = {"error": message}
    body.update(extra)
    return jsonify(body), status


def _json_body():
    if not request.is_json:
        return None
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else None


def _virtual_light(light_id):
    light = bridgeConfig["lights"].get(str(light_id))
    if light is None or light.protocol != virtual.PROTOCOL:
        return None
    return light


def _virtual_lights_sorted(info=None):
    """Virtual light objects in the devices' segment order (first member's device, light_nr)."""
    info = virtual.lights_info() if info is None else info
    lights = [l for l in list(bridgeConfig["lights"].values()) if l.protocol == virtual.PROTOCOL]
    order = {v.id: i for i, v in enumerate(core.sort_virtuals([virtual.virtual_of(l) for l in lights], info))}
    return sorted(lights, key=lambda l: order[l.id_v1])


def _check(virtuals):
    return core.validate(virtuals, virtual.lights_info())


def _save():
    configManager.bridgeConfig.mark_dirty("lights")


def _state():
    info = virtual.lights_info()
    virtuals = [virtual.virtual_of(l) for l in _virtual_lights_sorted(info)]
    errors, warnings = core.validate(virtuals, info)
    result = []
    for v in virtuals:
        entry = v.to_dict()
        entry["members"] = [{"id": m, "name": info[m]["name"] if m in info else None,
                             "ip": info.get(m, {}).get("ip"), "light_nr": info.get(m, {}).get("light_nr"),
                             "exists": m in info, "blend": v.blend.get(m)}
                            for m in core.ordered_members(v, info)]
        result.append(entry)
    return {"virtual_lights": result, "devices": core.list_devices(info, virtuals),
            "errors": errors, "warnings": warnings, "streaming": virtual.streaming_devices(),
            "max_lights_per_device": core.MAX_LIGHTS_PER_DEVICE}


def _apply(changes):
    """Validate and apply {virtual id: (members, blend)}; returns an error response or None.

    A blend for a light that is no longer a member is dropped with it.
    """
    with _edit_lock:
        return _apply_locked(changes)


def _apply_locked(changes):
    virtuals = []
    for light in _virtual_lights_sorted():
        v = virtual.virtual_of(light)
        if v.id in changes:
            members, blend = changes[v.id]
            v.members = [str(m) for m in members]
            v.blend = {m: b for m, b in core.VirtualLight(v.id, v.name, v.members, blend).blend.items()
                       if m in v.members}
        virtuals.append(v)
    errors, warnings = _check(virtuals)
    if errors:
        return _error("Not saved: " + "; ".join(errors), errors=errors, warnings=warnings)
    for v in virtuals:
        if v.id in changes:
            cfg = bridgeConfig["lights"][v.id].protocol_cfg
            cfg.update(v.to_cfg())
            cfg.pop("order", None)
            cfg.pop("linked_lights", None)   # older format, now stored as members
    _save()
    return None


def _apply_members(changes):
    """{virtual id: [member ids]}, keeping existing blends of remaining members."""
    full = {}
    for vid, members in changes.items():
        full[vid] = (members, virtual.virtual_of(bridgeConfig["lights"][vid]).blend)
    return _apply(full)


@virtual_lights.route('/virtual-lights')
@flask_login.login_required
def page():
    return render_template('virtual_lights.html')


@virtual_lights.route(API + '/state')
@flask_login.login_required
def state():
    return jsonify(_state())


@virtual_lights.route(API + '/devices')
@flask_login.login_required
def devices():
    return jsonify(_state()["devices"])


@virtual_lights.route(API + '/lights', methods=['GET'])
@flask_login.login_required
def list_lights():
    return jsonify(_state()["virtual_lights"])


@virtual_lights.route(API + '/lights', methods=['POST'])
@flask_login.login_required
@_locked
def create_light():
    data = _json_body()
    if data is None:
        return _error("JSON body expected", 415)
    from lights.discover import addNewLight
    existing = _virtual_lights_sorted()
    name = str(data.get("name") or "Virtual light %d" % (len(existing) + 1)).strip()[:MAX_NAME]
    wanted = data.get("id")
    if wanted in (None, ""):
        wanted = None
    else:
        wanted = str(wanted).strip()
        if not wanted.isdigit() or not 1 <= int(wanted) <= 999:
            return _error("The id must be a number from 1 to 999")
        wanted = str(int(wanted))
        if wanted in bridgeConfig["lights"]:
            return _error("Light id %s is already in use" % wanted, 409)
    new_id = addNewLight(virtual.MODELID, name, virtual.PROTOCOL, {"members": [], "blend": {}}, light_id=wanted)
    if not new_id:
        return _error("Could not create the light", 500)
    logging.info("virtual light %s (%s) created", new_id, name)
    return jsonify({"id": new_id, "name": name, "warnings": []}), 201


@virtual_lights.route(API + '/lights/<light_id>', methods=['PUT'])
@flask_login.login_required
@_locked
def update_light(light_id):
    data = _json_body()
    if data is None:
        return _error("JSON body expected", 415)
    light = _virtual_light(light_id)
    if light is None:
        return _error("No virtual light %s" % light_id, 404)
    if "members" in data:
        if not isinstance(data["members"], list):
            return _error("members must be a list of light ids")
        failed = _apply_members({light.id_v1: data["members"]})
        if failed:
            return failed
    if "name" in data:
        name = str(data["name"]).strip()[:MAX_NAME]
        if not name:
            return _error("The name cannot be empty")
        light.update_attr({"name": name})
        _save()
    return jsonify(_state())


@virtual_lights.route(API + '/lights/<light_id>', methods=['DELETE'])
@flask_login.login_required
@_locked
def delete_light(light_id):
    light = _virtual_light(light_id)
    if light is None:
        return _error("No virtual light %s" % light_id, 404)
    from flaskUI.restful import GroupZeroMessage
    del light
    # Blends with the deleted light end with it.
    for other in _virtual_lights_sorted():
        blends = other.protocol_cfg.get("blend") or {}
        for member in [m for m, b in blends.items() if str(b.get("with")) == str(light_id)]:
            del blends[member]
    # The same steps as a DELETE /api/<user>/lights/<id> (flaskUI/restful.py).
    del bridgeConfig["lights"][str(light_id)]
    GroupZeroMessage()
    configManager.bridgeConfig.mark_dirty("groups")
    configManager.bridgeConfig.mark_dirty("scenes")
    _save()
    logging.info("virtual light %s deleted", light_id)
    return jsonify(_state())


@virtual_lights.route(API + '/assign', methods=['POST'])
@flask_login.login_required
@_locked
def assign():
    """Move one real light to a virtual light (or to none): {"light": id, "virtual": id|null}."""
    data = _json_body()
    if data is None or "light" not in data:
        return _error("JSON body with \"light\" expected", 415 if data is None else 400)
    member = str(data["light"])
    target = data.get("virtual")
    target = str(target) if target not in (None, "") else None
    if target is not None and _virtual_light(target) is None:
        return _error("No virtual light %s" % target, 404)
    changes = {}
    for light in _virtual_lights_sorted():
        v = virtual.virtual_of(light)
        if member in v.members and v.id != target:
            changes[v.id] = [m for m in v.members if m != member]
    if target is not None:
        v = virtual.virtual_of(_virtual_light(target))
        if member not in v.members:
            changes[target] = v.members + [member]
    if changes:
        failed = _apply_members(changes)
        if failed:
            return failed
    return jsonify(_state())


@virtual_lights.route(API + '/blend', methods=['POST'])
@flask_login.login_required
@_locked
def blend():
    """Set or clear a segment's blend: {"light": id, "with": virtual id|null, "mix": 0..100}.

    The segment must already be a member (its primary) of a virtual light.
    """
    data = _json_body()
    if data is None or "light" not in data:
        return _error("JSON body with \"light\" expected", 415 if data is None else 400)
    member = str(data["light"])
    owner = None
    for light in _virtual_lights_sorted():
        if member in virtual.virtual_of(light).members:
            owner = virtual.virtual_of(light)
            break
    if owner is None:
        return _error("Light %s is not assigned to a virtual light; assign it first" % member)
    partner = data.get("with")
    blends = dict(owner.blend)
    if partner in (None, ""):
        blends.pop(member, None)
    else:
        partner = str(partner)
        if _virtual_light(partner) is None:
            return _error("No virtual light %s" % partner, 404)
        try:
            mix = int(round(float(data.get("mix", 50))))
        except (TypeError, ValueError):
            return _error("mix must be a number 0..100")
        blends[member] = {"with": partner, "mix": mix}
    failed = _apply({owner.id: (owner.members, blends)})
    if failed:
        return failed
    return jsonify(_state())


@virtual_lights.route(API + '/preview')
@flask_login.login_required
def preview():
    """Current colours. A member shows what its virtual light(s) set it to:
    the primary's colour, blended with the partner's when it has a blend. This
    also holds while streaming, when the member lights' own states are not
    updated per frame."""
    lights = bridgeConfig["lights"]
    result = []
    for light in _virtual_lights_sorted():
        v = virtual.virtual_of(light)
        own = virtual.state_rgb(light.state)
        members = []
        for m in v.members:
            if m not in lights:
                continue
            rgb = own
            sec = v.secondary(m)
            partner = lights.get(sec[0]) if sec else None
            if partner is not None and partner.protocol == virtual.PROTOCOL:
                rgb = "#%02x%02x%02x" % core.blend_rgb(virtual.state_rgb_tuple(light.state),
                                                       virtual.state_rgb_tuple(partner.state), sec[1])
            members.append({"id": m, "rgb": rgb})
        result.append({"id": light.id_v1, "name": light.name, "on": bool(light.state.get("on")),
                       "bri": light.state.get("bri"), "mode": light.state.get("mode"),
                       "rgb": virtual.state_rgb(light.state), "members": members})
    return jsonify({"virtual_lights": result, "streaming": virtual.streaming_devices()})


@virtual_lights.route(API + '/lights/<light_id>/flash', methods=['POST'])
@flask_login.login_required
def flash(light_id):
    if _json_body() is None:
        return _error("JSON body expected", 415)
    light = _virtual_light(light_id)
    if light is None:
        return _error("No virtual light %s" % light_id, 404)
    busy = virtual.test_busy_reason([light])
    if busy:
        return _error("Cannot test now: " + busy, 409)
    virtual.flash(light)
    return jsonify({"started": "flash", "id": light.id_v1})


@virtual_lights.route(API + '/chase', methods=['POST'])
@flask_login.login_required
def chase():
    if _json_body() is None:
        return _error("JSON body expected", 415)
    lights = [l for l in _virtual_lights_sorted() if virtual.virtual_of(l).members]
    if not lights:
        return _error("No virtual light has members yet")
    busy = virtual.test_busy_reason(lights)
    if busy:
        return _error("Cannot test now: " + busy, 409)
    virtual.chase(lights)
    return jsonify({"started": "chase", "ids": [l.id_v1 for l in lights]})
