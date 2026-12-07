"""Virtual lights inside diyHue: the entertainment frame loop and the panel's Flask API.

Needs the packages of requirements.txt (Flask, requests, paho-mqtt, ...); the
tests are skipped without them. The pure core is covered by
test_virtual_lights.py, which needs no packages.

Run with: PYTHONPATH=BridgeEmulator:tests python -m unittest test_virtual_lights_integration
"""
import atexit
import gc
import importlib.util
from io import BytesIO
from pathlib import Path
import shutil
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "BridgeEmulator"))

NEEDED = ("flask", "flask_login", "flask_restful", "flask_cors", "requests", "paho", "yaml")
MISSING = [m for m in NEEDED if importlib.util.find_spec(m) is None]

if not MISSING:
    if not isinstance(sys.modules.get("configManager"), SimpleNamespace):
        sys.modules["configManager"] = SimpleNamespace(bridgeConfig=SimpleNamespace(
            yaml_config={}, mark_dirty=Mock(), save_config=Mock()))
    configManager = sys.modules["configManager"]
    if not hasattr(configManager.bridgeConfig, "configDir"):
        configManager.bridgeConfig.configDir = tempfile.mkdtemp(prefix="diyhue-test-")
        atexit.register(shutil.rmtree, configManager.bridgeConfig.configDir, True)

    import logManager  # noqa: E402
    logManager.logger.configure_logger("CRITICAL")
    from werkzeug.security import generate_password_hash  # noqa: E402
    from HueObjects import eventstream  # noqa: E402
    from HueObjects.Light import Light  # noqa: E402
    from HueObjects.EntertainmentConfiguration import EntertainmentConfiguration  # noqa: E402
    from lights.protocols import virtual  # noqa: E402
    from lights import discover  # noqa: E402
    from services import entertainment, entertainment_stream  # noqa: E402
    from flaskUI import restful  # noqa: E402
    from flaskUI.virtual_lights import views  # noqa: E402
    import HueEmulator3  # noqa: E402

ESP_A = "192.0.2.20"
ESP_B = "192.0.2.21"
EMAIL = "admin@diyhue.org"
LAN = {"REMOTE_ADDR": "192.0.2.50"}


def v1_frame(entries, colorspace=0):
    out = bytearray(b"HueStream") + bytes([1, 0, 0, 0, 0, colorspace, 0])
    for kind, light_id, a, b, c in entries:
        out += bytes([kind]) + light_id.to_bytes(2, "big") + a.to_bytes(2, "big") + b.to_bytes(2, "big") + c.to_bytes(2, "big")
    return bytes(out)


@unittest.skipIf(MISSING, "needs " + ", ".join(MISSING))
class Base(unittest.TestCase):
    def setUp(self):
        self.config = {"lights": {}, "groups": {"0": Mock(id_v2="g0")}, "behavior_instance": {}, "scenes": {},
                       "apiUsers": {}, "sensors": {},
                       "config": {"ipaddress": "127.0.0.1", "mqtt": {}, "name": "Bridge",
                                  "users": {EMAIL: {"password": generate_password_hash("secret")}}}}
        eventstream.clear()
        for p in (patch.object(entertainment, "bridgeConfig", self.config),
                  patch.object(views, "bridgeConfig", self.config),
                  patch.object(restful, "bridgeConfig", self.config),
                  patch.object(discover, "bridgeConfig", self.config),
                  patch.object(HueEmulator3, "bridgeConfig", self.config),
                  patch.object(virtual, "_bridge_lights", lambda: self.config["lights"]),
                  patch.object(configManager.bridgeConfig, "mark_dirty", Mock())):
            p.start()
            self.addCleanup(p.stop)
        # ESP A: segments 1..4 (ids 1-4), ESP B: segments 1..3 (ids 5-7)
        for nr in range(1, 5):
            self.add("native_multi", {"ip": ESP_A, "light_nr": nr, "mac": "aa"}, "LST002")
        for nr in range(1, 4):
            self.add("native_multi", {"ip": ESP_B, "light_nr": nr, "mac": "bb"}, "LST002")

    def tearDown(self):
        self.config["groups"].clear()
        gc.collect()
        self.config["lights"].clear()

    def add(self, protocol, cfg, model):
        lid = str(len(self.config["lights"]) + 1)
        while lid in self.config["lights"]:
            lid = str(int(lid) + 1)
        light = Light({"id_v1": lid, "modelid": model, "name": "Light " + lid,
                       "protocol": protocol, "protocol_cfg": cfg})
        self.config["lights"][lid] = light
        return light


class EntertainmentHookTests(Base):
    def setUp(self):
        Base.setUp(self)
        self.left = self.add("virtual", {"members": ["1", "2", "5"], "blend": {"2": {"with": "9", "mix": 50}}}, "LCT015")
        self.right = self.add("virtual", {"members": ["3", "6"]}, "LCT015")
        self.assertEqual((self.left.id_v1, self.right.id_v1), ("8", "9"))
        self.group = EntertainmentConfiguration({"id_v1": "5", "name": "TV"})
        self.config["groups"]["5"] = self.group
        self.group.add_light(self.left)
        self.group.add_light(self.right)
        self.sock = Mock()
        for name, value in (("_OWN_PROCS", []), ("_UDP_SOCKET", Mock())):
            p = patch.object(entertainment, name, value)
            p.start()
            self.addCleanup(p.stop)

    def run_worker(self, payload):
        self.group.stream["active"] = True
        proc = Mock(stdout=BytesIO(payload), stderr=BytesIO(), pid=1234)
        proc.poll.return_value = None
        with patch.object(entertainment, "Popen", return_value=proc), \
                patch.object(entertainment, "_wait_udp_bound", return_value=True), \
                patch.object(entertainment_stream.socket, "socket", return_value=self.sock), \
                patch.object(entertainment, "updateNonUdpLight") as non_udp, \
                patch.object(virtual, "_http_put", Mock()), \
                patch.object(entertainment.select, "select", return_value=([proc.stdout], [], [])):
            entertainment.entertainmentService(self.group, SimpleNamespace(username="u", client_key="00ff"))
        self.non_udp = non_udp
        return {c.args[1][0]: c.args[0] for c in self.sock.sendto.call_args_list}

    def test_one_packet_per_esp_with_blend(self):
        # two frames in one read: the newest wins
        old = v1_frame([(0, 8, 0, 0, 0), (0, 9, 0, 0, 0)])
        new = v1_frame([(0, 8, 65535, 0, 0), (0, 9, 0, 0, 65535)])
        packets = self.run_worker(old + new)
        self.assertEqual(self.sock.sendto.call_count, 2)
        # ESP A: seg 1 red (left), seg 2 = 50 % left/right, seg 3 blue (right)
        self.assertEqual(packets[ESP_A], bytes([0, 255, 0, 0, 1, 128, 0, 128, 2, 0, 0, 255]))
        self.assertEqual(packets[ESP_B], bytes([0, 255, 0, 0, 1, 0, 0, 255]))
        self.non_udp.assert_not_called()
        self.assertEqual(virtual.streaming_devices(), [])   # released on teardown


class ApiTests(Base):
    def setUp(self):
        Base.setUp(self)
        HueEmulator3.app.config["TESTING"] = True
        self.client = HueEmulator3.app.test_client()
        with self.client.session_transaction(environ_base=LAN) as session:
            session["_user_id"] = EMAIL

    def post(self, path, body):
        return self.client.post("/virtual-lights/api" + path, json=body, environ_base=LAN)

    def test_needs_login(self):
        anon = HueEmulator3.app.test_client()
        response = anon.get("/virtual-lights/api/state", environ_base=LAN)
        self.assertEqual(response.status_code, 302)

    def test_page_is_served(self):
        response = self.client.get("/virtual-lights", environ_base=LAN)
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Virtual lights", response.data)

    def test_create_with_a_chosen_id(self):
        r = self.post("/lights", {"name": "Top 6", "id": "56"})
        self.assertEqual(r.status_code, 201, r.json)
        self.assertEqual(r.json["id"], "56")
        self.assertEqual(self.config["lights"]["56"].protocol, "virtual")
        self.assertEqual(self.post("/lights", {"name": "Again", "id": "56"}).status_code, 409)
        self.assertEqual(self.post("/lights", {"name": "Bad", "id": "5x"}).status_code, 400)
        self.assertEqual(self.post("/lights", {"name": "Taken", "id": "1"}).status_code, 409)

    def test_create_assign_blend_delete(self):
        r = self.post("/lights", {"name": "Left"})
        self.assertEqual(r.status_code, 201, r.json)
        left = r.json["id"]
        right = self.post("/lights", {"name": "Right"}).json["id"]
        self.assertEqual(self.config["lights"][left].protocol, "virtual")
        self.assertEqual(self.post("/assign", {"light": "1", "virtual": left}).status_code, 200)
        self.assertEqual(self.post("/assign", {"light": "2", "virtual": left}).status_code, 200)
        state = self.post("/assign", {"light": "5", "virtual": right}).json
        self.assertEqual([m["id"] for m in state["virtual_lights"][0]["members"]], ["1", "2"])
        self.assertEqual(state["devices"][0]["lights"][0]["virtual"], left)
        # moving a segment keeps one primary
        state = self.post("/assign", {"light": "2", "virtual": right}).json
        self.assertEqual(self.config["lights"][left].protocol_cfg["members"], ["1"])
        # blend
        r = self.post("/blend", {"light": "1", "with": right, "mix": 30})
        self.assertEqual(r.status_code, 200, r.json)
        self.assertEqual(self.config["lights"][left].protocol_cfg["blend"], {"1": {"with": right, "mix": 30}})
        r = self.post("/blend", {"light": "1", "with": left, "mix": 30})
        self.assertEqual(r.status_code, 400)
        self.assertIn("must differ", r.json["error"])
        # non-JSON change is refused
        r = self.client.post("/virtual-lights/api/assign", data="light=3", environ_base=LAN,
                             content_type="application/x-www-form-urlencoded")
        self.assertEqual(r.status_code, 415)
        # rename, preview, delete
        r = self.client.put("/virtual-lights/api/lights/" + left, json={"name": "L2"}, environ_base=LAN)
        self.assertEqual(self.config["lights"][left].name, "L2")
        preview = self.client.get("/virtual-lights/api/preview", environ_base=LAN).json
        self.assertEqual(len(preview["virtual_lights"]), 2)
        r = self.client.delete("/virtual-lights/api/lights/" + right, environ_base=LAN)
        self.assertEqual(r.status_code, 200)
        self.assertNotIn(right, self.config["lights"])
        self.assertEqual(self.config["lights"][left].protocol_cfg["blend"], {})

    def test_set_light_is_coalesced(self):
        left = self.post("/lights", {"name": "Left"}).json["id"]
        for lid in ("1", "2", "5"):
            self.post("/assign", {"light": lid, "virtual": left})
        calls = []
        timer = []
        from services import virtual_lights as core
        co = core.RestCoalescer(lambda d, p: calls.append((d, p)), timer=lambda d, fn: timer.append(fn) or Mock(),
                                is_streaming=virtual.is_streaming)
        with patch.object(virtual, "coalescer", co):
            self.config["lights"][left].setV1State({"on": True, "bri": 99})
        timer[0]()
        self.assertEqual(sorted(d for d, _ in calls), [ESP_A, ESP_B])
        self.assertEqual(dict(calls)[ESP_A], {"1": {"on": True, "bri": 99}, "2": {"on": True, "bri": 99}})


@unittest.skipIf(MISSING, "needs " + ", ".join(MISSING))
class StateFetchTests(unittest.TestCase):
    """The status poll: virtual lights take reachability from their members."""

    def _light(self, id_v1, protocol, reachable, cfg):
        return SimpleNamespace(id_v1=id_v1, name="L" + id_v1, protocol=protocol,
                               protocol_cfg=cfg, state={"reachable": reachable, "on": True})

    def _one_pass(self, lights):
        from services import stateFetch

        class Stop(Exception):
            pass
        with patch.object(stateFetch, "bridgeConfig", {"lights": lights, "apiUsers": {}}), \
                patch.object(stateFetch, "sleep", side_effect=Stop):
            with self.assertRaises(Stop):
                stateFetch.syncWithLights(False)

    def test_virtual_follows_members_old_and_new_format(self):
        lights = {"1": self._light("1", "mqtt", True, {}),
                  "6": self._light("6", "mqtt", False, {}),
                  "51": self._light("51", "virtual", False, {"linked_lights": ["1", "6"]}),
                  "52": self._light("52", "virtual", True, {"members": ["6"]}),
                  "53": self._light("53", "virtual", True, {"members": []})}
        self._one_pass(lights)
        self.assertTrue(lights["51"].state["reachable"])    # one member reachable
        self.assertFalse(lights["52"].state["reachable"])   # its only member is not
        self.assertFalse(lights["53"].state["reachable"])   # no members

    def test_lights_added_during_the_pass_do_not_stop_it(self):
        lights = {"1": self._light("1", "mqtt", True, {})}
        new_light = self._light("99", "mqtt", True, {})

        class GrowingVirtual(object):
            """Adds a light while the poll reads it, as MQTT discovery does at startup."""
            id_v1, name, protocol = "2", "L2", "virtual"
            state = {"reachable": False}

            @property
            def protocol_cfg(self):
                lights["99"] = new_light
                return {"members": ["1"]}
        lights["2"] = GrowingVirtual()
        self._one_pass(lights)
        self.assertIs(lights["99"], new_light)
        self.assertTrue(lights["2"].state["reachable"])


if __name__ == "__main__":
    unittest.main()
