"""Virtual lights core: validation, grouping, packets, stream sender, REST coalescer.

The module under test imports only the standard library, so this runs without
any installed package:

Run with: PYTHONPATH=BridgeEmulator python -m unittest discover -s tests -p "test_virtual_lights.py"
"""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "BridgeEmulator"))

from services import virtual_lights as vl  # noqa: E402
import logManager  # noqa: E402  (standard library only)
logManager.logger.configure_logger("CRITICAL")
from unittest.mock import patch  # noqa: E402
import importlib.util  # noqa: E402

# lights/protocols/__init__.py imports every protocol (requests, paho, ...), so
# load virtual.py on its own; it needs only logManager and the core.
_spec = importlib.util.spec_from_file_location(
    "virtual_protocol_under_test",
    Path(__file__).resolve().parents[1] / "BridgeEmulator" / "lights" / "protocols" / "virtual.py")
virtual = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(virtual)

ESP_A = "192.168.1.20"
ESP_B = "192.168.1.21"


def esp_lights(ip, count, first_id, mac="aa:bb:cc:00:00:01"):
    """count native_multi lights on one ESP with ids first_id.., light_nr 1..count."""
    out = {}
    for nr in range(1, count + 1):
        lid = str(first_id + nr - 1)
        out[lid] = {"id": lid, "name": "ESP %s %d" % (ip[-2:], nr), "protocol": "native_multi",
                    "ip": ip, "light_nr": nr, "mac": mac, "modelid": "LST002"}
    return out


def setup_lights():
    lights = {}
    lights.update(esp_lights(ESP_A, 6, 1))                       # ids 1..6
    lights.update(esp_lights(ESP_B, 8, 11, "aa:bb:cc:00:00:02"))  # ids 11..18
    lights["30"] = {"id": "30", "name": "Bulb", "protocol": "wled", "ip": "192.168.1.40", "modelid": "LCT015"}
    return lights


class FakeSocket(object):
    def __init__(self, fail=False):
        self.sent = []
        self.fail = fail

    def sendto(self, data, addr):
        if self.fail:
            raise OSError("unreachable")
        self.sent.append((bytes(data), addr))

    def close(self):
        self.closed = True


class FakeTimer(object):
    """Records timers; tests fire them by hand."""

    def __init__(self):
        self.timers = []

    def __call__(self, delay, fn):
        timer = _Timer(delay, fn)
        self.timers.append(timer)
        return timer

    def fire(self):
        timers, self.timers = self.timers, []
        for t in timers:
            if t.started:
                t.fn()
        return len(timers)


class _Timer(object):
    def __init__(self, delay, fn):
        self.delay = delay
        self.fn = fn
        self.started = False

    def start(self):
        self.started = True


class ModelTest(unittest.TestCase):
    def test_cfg_round_trip(self):
        cfg = {"members": [1, "2"], "blend": {"2": {"with": 7, "mix": 30}}, "order": 3}   # old "order" ignored
        v = vl.VirtualLight.from_cfg(5, "Left", cfg)
        self.assertEqual(v.id, "5")
        self.assertEqual(v.members, ["1", "2"])
        self.assertEqual(v.to_cfg(), {"members": ["1", "2"], "blend": {"2": {"with": "7", "mix": 30}}})
        self.assertEqual(v.secondary("2"), ("7", 0.3))
        self.assertIsNone(v.secondary("1"))
        self.assertEqual(vl.VirtualLight.from_cfg("6", "x", None).members, [])

    def test_old_linked_lights_are_read_as_members(self):
        # The owner's earlier virtual lights (ids 51-55) look like this.
        old = vl.VirtualLight.from_cfg("51", "Combined 1", {"linked_lights": ["1", "6"]})
        self.assertEqual(old.members, ["1", "6"])
        self.assertEqual(old.to_cfg(), {"members": ["1", "6"], "blend": {}})
        # Once saved, members wins, also when emptied.
        both = vl.VirtualLight.from_cfg("51", "x", {"members": [], "linked_lights": ["1", "6"]})
        self.assertEqual(both.members, [])

    def test_old_layout_validates_cleanly(self):
        infos = {str(i): {"id": str(i), "name": "s", "protocol": "native_multi",
                          "ip": "192.168.2.60:80" if i <= 5 else "192.168.2.71:80",
                          "light_nr": i if i <= 5 else i - 5, "modelid": "LST002"}
                 for i in range(1, 11)}
        virtuals = [vl.VirtualLight.from_cfg(str(50 + n), "c%d" % n, {"linked_lights": [str(n), str(n + 5)]})
                    for n in range(1, 6)]
        errors, warnings = vl.validate(virtuals, infos)
        self.assertEqual(errors, [])
        # The owner's TV sees ids 51-55, so ids above 50 give no warning.
        self.assertEqual(warnings, [])

    def test_secondary_rejects_self_and_bad_mix(self):
        v = vl.VirtualLight("5", "L", ["1", "2", "3"], {"1": {"with": "5", "mix": 50}, "2": {"with": "6", "mix": 150},
                                                       "3": {"with": "", "mix": 50}})
        self.assertIsNone(v.secondary("1"))
        self.assertIsNone(v.secondary("2"))
        self.assertNotIn("3", v.blend)

    def test_sort_by_first_segment_then_id(self):
        lights = setup_lights()
        vs = [vl.VirtualLight("40", "a", ["12"]), vl.VirtualLight("41", "b", ["3", "1"]),
              vl.VirtualLight("42", "c", []), vl.VirtualLight("43", "d", ["2"])]
        self.assertEqual([v.id for v in vl.sort_virtuals(vs, lights)], ["41", "43", "40", "42"])
        self.assertEqual(vl.ordered_members(vs[1], lights), ["1", "3"])


class ValidationTest(unittest.TestCase):
    def setUp(self):
        self.lights = setup_lights()

    def test_valid_set(self):
        vs = [vl.VirtualLight("40", "L", ["1", "2", "11"]), vl.VirtualLight("41", "R", ["3", "12"])]
        errors, warnings = vl.validate(vs, self.lights)
        self.assertEqual(errors, [])
        self.assertEqual(warnings, [])

    def test_double_membership(self):
        vs = [vl.VirtualLight("40", "L", ["1", "2"]), vl.VirtualLight("41", "R", ["2"])]
        errors, _ = vl.validate(vs, self.lights)
        self.assertEqual(len(errors), 1)
        self.assertIn("Light 2 is already a member of virtual light 40", errors[0])

    def test_listed_twice_in_one(self):
        errors, _ = vl.validate([vl.VirtualLight("40", "L", ["1", "1"])], self.lights)
        self.assertEqual(len(errors), 1)
        self.assertIn("twice", errors[0])

    def test_unsupported_protocol(self):
        errors, _ = vl.validate([vl.VirtualLight("40", "L", ["30"])], self.lights)
        self.assertEqual(len(errors), 1)
        self.assertIn("wled", errors[0])

    def test_virtual_as_member(self):
        vs = [vl.VirtualLight("40", "L", ["41"]), vl.VirtualLight("41", "R", [])]
        errors, _ = vl.validate(vs, self.lights)
        self.assertIn("cannot be a member", errors[0])

    def test_more_than_ten_lights_per_device(self):
        lights = esp_lights(ESP_A, 11, 1)
        lights["11"]["light_nr"] = 11
        errors, _ = vl.validate([vl.VirtualLight("40", "L", ["1"])], lights)
        self.assertTrue(any("has 11 lights" in e for e in errors), errors)
        errors, _ = vl.validate([vl.VirtualLight("40", "L", ["11"])], lights)
        self.assertTrue(any("light_nr 11" in e for e in errors), errors)

    def test_ten_lights_per_device_is_fine(self):
        lights = esp_lights(ESP_A, 10, 1)
        errors, _ = vl.validate([vl.VirtualLight("40", "L", [str(i) for i in range(1, 11)])], lights)
        self.assertEqual(errors, [])

    def test_gradient_member_rejected(self):
        self.lights["1"]["modelid"] = "LCX002"
        errors, _ = vl.validate([vl.VirtualLight("40", "L", ["1"])], self.lights)
        self.assertIn("gradient", errors[0])

    def test_id_above_50_is_fine(self):
        # The owner's Philips TV uses virtual lights 51-55 in Hue Sync.
        errors, warnings = vl.validate([vl.VirtualLight("56", "L", ["1"])], self.lights)
        self.assertEqual((errors, warnings), ([], []))

    def test_missing_member_warns(self):
        errors, warnings = vl.validate([vl.VirtualLight("40", "L", ["99"])], self.lights)
        self.assertEqual(errors, [])
        self.assertIn("does not exist", warnings[0])


class GroupingTest(unittest.TestCase):
    def setUp(self):
        self.lights = setup_lights()

    def test_group_members_by_device_keeps_member_order(self):
        v = vl.VirtualLight("40", "L", ["12", "2", "11", "1", "30", "99"])
        grouped = vl.group_members_by_device(v, self.lights)
        self.assertEqual(sorted(grouped), [ESP_A, ESP_B])
        self.assertEqual([i["id"] for i in grouped[ESP_A]], ["2", "1"])
        self.assertEqual([i["id"] for i in grouped[ESP_B]], ["12", "11"])

    def test_stream_layout_indexes(self):
        layout = vl.build_stream_layout([vl.VirtualLight("40", "L", ["1", "13"])], self.lights)
        self.assertEqual(sorted(layout), [(ESP_A, 0, "40", None, 0.0), (ESP_B, 2, "40", None, 0.0)])

    def test_stream_layout_blend_and_stream_ids(self):
        vs = [vl.VirtualLight("40", "L", ["1"], {"1": {"with": "41", "mix": 25}}),
              vl.VirtualLight("41", "R", ["2"], {"2": {"with": "99", "mix": 50}}),   # partner missing: no blend
              vl.VirtualLight("42", "X", ["3"])]
        layout = vl.build_stream_layout(vs, self.lights, stream_ids=["41"])
        # segment 1 is streamed because its blend partner 41 is; 42 is not in the stream
        self.assertEqual(sorted(layout), [(ESP_A, 0, "40", "41", 0.25), (ESP_A, 1, "41", None, 0.0)])

    def test_list_devices(self):
        devices = vl.list_devices(self.lights, [vl.VirtualLight("40", "L", ["2"])])
        self.assertEqual([d["ip"] for d in devices], [ESP_A, ESP_B])
        self.assertEqual(len(devices[0]["lights"]), 6)
        self.assertEqual(devices[0]["lights"][1]["virtual"], "40")
        self.assertIsNone(devices[0]["lights"][0]["virtual"])
        self.assertEqual(devices[1]["mac"], "aa:bb:cc:00:00:02")
        self.assertFalse(devices[0]["too_many"])


class PacketTest(unittest.TestCase):
    def test_packet_bytes(self):
        pkt = vl.build_packet({2: (1, 2, 3), 0: (255, 0, 300)})
        self.assertEqual(pkt, bytes([0, 255, 0, 255, 2, 1, 2, 3]))

    def test_packet_size_for_ten(self):
        pkt = vl.build_packet({i: (i, i, i) for i in range(10)})
        self.assertEqual(len(pkt), 40)
        self.assertLessEqual(len(pkt), 46)

    def test_packet_limits(self):
        with self.assertRaises(ValueError):
            vl.build_packet({i: (0, 0, 0) for i in range(11)})
        with self.assertRaises(ValueError):
            vl.build_packet({10: (0, 0, 0)})


class BlendTest(unittest.TestCase):
    def test_blend_rgb(self):
        self.assertEqual(vl.blend_rgb((255, 0, 0), (0, 0, 255), 0.0), (255, 0, 0))
        self.assertEqual(vl.blend_rgb((255, 0, 0), (0, 0, 255), 1.0), (0, 0, 255))
        self.assertEqual(vl.blend_rgb((200, 0, 100), (0, 100, 0), 0.25), (150, 25, 75))

    def test_blend_levels(self):
        red, blue = (255, 0, 0), (0, 0, 255)
        self.assertEqual(vl.blend_levels((True, 200, red), (True, 100, blue), 0.5), (True, 150, (128, 0, 128)))
        # off side: brightness 0, colour of the lit side
        self.assertEqual(vl.blend_levels((True, 200, red), (False, 100, blue), 0.25), (True, 150, red))
        self.assertEqual(vl.blend_levels((False, 200, red), (True, 100, blue), 0.5), (True, 50, blue))
        self.assertEqual(vl.blend_levels((False, 200, red), (False, 100, blue), 0.5)[0], False)

    def test_blend_validation(self):
        lights = setup_lights()
        ok = [vl.VirtualLight("40", "L", ["1"], {"1": {"with": "41", "mix": 40}}), vl.VirtualLight("41", "R", ["2"])]
        self.assertEqual(vl.validate(ok, lights), ([], []))
        own = [vl.VirtualLight("40", "L", ["1"], {"1": {"with": "40", "mix": 40}})]
        errors, _ = vl.validate(own, lights)
        self.assertIn("must differ", errors[0])
        bad_mix = [vl.VirtualLight("40", "L", ["1"], {"1": {"with": "41", "mix": 101}}), vl.VirtualLight("41", "R")]
        errors, _ = vl.validate(bad_mix, lights)
        self.assertIn("0..100", errors[0])
        dangling = [vl.VirtualLight("40", "L", ["1"], {"1": {"with": "77", "mix": 10}, "5": {"with": "41", "mix": 1}}),
                    vl.VirtualLight("41", "R")]
        errors, warnings = vl.validate(dangling, lights)
        self.assertEqual(errors, [])
        self.assertEqual(len(warnings), 2)
        # the blend partner may own other segments; the primary rule still holds
        twice = [vl.VirtualLight("40", "L", ["1"], {"1": {"with": "41", "mix": 40}}), vl.VirtualLight("41", "R", ["1"])]
        errors, _ = vl.validate(twice, lights)
        self.assertIn("already a member", errors[0])

    def test_rest_targets(self):
        lights = setup_lights()
        vs = [vl.VirtualLight("40", "L", ["1", "2"], {"2": {"with": "41", "mix": 50}}),
              vl.VirtualLight("41", "R", ["11"]), vl.VirtualLight("42", "X", ["3"])]
        t40 = [(i["id"], p, s, m) for i, p, s, m in vl.rest_targets("40", vs, lights)]
        self.assertEqual(t40, [("1", "40", None, 0.0), ("2", "40", "41", 0.5)])
        t41 = sorted((i["id"], p, s, m) for i, p, s, m in vl.rest_targets("41", vs, lights))
        self.assertEqual(t41, [("11", "41", None, 0.0), ("2", "40", "41", 0.5)])


class StreamSenderTest(unittest.TestCase):
    def setUp(self):
        self.lights = setup_lights()
        self.virtuals = [vl.VirtualLight("40", "L", ["1", "2", "11"]),
                         vl.VirtualLight("41", "R", ["3", "12", "13"])]
        self.sock = FakeSocket()
        self.sender = vl.VirtualStreamSender(vl.build_stream_layout(self.virtuals, self.lights), sock=self.sock)

    def test_one_sendto_per_device_per_read(self):
        self.sender.set_colour("40", (255, 0, 0))
        self.sender.set_colour("41", (0, 0, 255))
        self.assertEqual(self.sender.send(now=10.0), 2)
        self.assertEqual(len(self.sock.sent), 2)
        by_ip = {addr[0]: data for data, addr in self.sock.sent}
        self.assertEqual(by_ip[ESP_A], bytes([0, 255, 0, 0, 1, 255, 0, 0, 2, 0, 0, 255]))
        self.assertEqual(by_ip[ESP_B], bytes([0, 255, 0, 0, 1, 0, 0, 255, 2, 0, 0, 255]))
        self.assertTrue(all(addr[1] == 2100 for _, addr in self.sock.sent))

    def test_latest_frame_wins(self):
        # Several frames in one read: only the last colour goes out, once per device.
        for colour in [(1, 1, 1), (2, 2, 2), (9, 8, 7)]:
            self.sender.set_colour("40", colour)
        self.sender.send(now=1.0)
        self.assertEqual(len(self.sock.sent), 2)
        by_ip = {addr[0]: data for data, addr in self.sock.sent}
        self.assertEqual(by_ip[ESP_A], bytes([0, 9, 8, 7, 1, 9, 8, 7]))
        self.assertEqual(by_ip[ESP_B], bytes([0, 9, 8, 7]))

    def test_unchanged_skipped_until_keepalive(self):
        self.sender.set_colour("40", (5, 5, 5))
        self.assertEqual(self.sender.send(now=1.0), 2)
        self.sender.set_colour("40", (5, 5, 5))
        self.assertEqual(self.sender.send(now=1.2), 0)
        self.assertEqual(self.sender.send(now=1.49), 0)
        self.assertEqual(self.sender.send(now=1.5), 2)   # keepalive at most 0.5 s apart
        self.assertEqual(self.sender.send(now=1.6), 0)

    def test_only_changed_device_sent(self):
        self.sender.set_colour("40", (5, 5, 5))
        self.sender.set_colour("41", (6, 6, 6))
        self.sender.send(now=1.0)
        self.sock.sent.clear()
        self.sender.set_colour("41", (7, 7, 7))   # 41 has members on both ESPs
        self.sender.send(now=1.1)
        self.assertEqual(len(self.sock.sent), 2)
        self.sock.sent.clear()
        self.sender.set_colour("40", (5, 5, 5))   # unchanged
        self.assertEqual(self.sender.send(now=1.2), 0)

    def test_unknown_virtual_and_nothing_to_send(self):
        self.assertFalse(self.sender.set_colour("99", (1, 2, 3)))
        self.assertEqual(self.sender.send(now=1.0), 0)
        self.assertIn("40", self.sender)
        self.assertEqual(self.sender.devices, [ESP_A, ESP_B])

    def test_send_error_counted_and_retried(self):
        sock = FakeSocket(fail=True)
        sender = vl.VirtualStreamSender(vl.build_stream_layout(self.virtuals, self.lights), sock=sock)
        sender.set_colour("40", (1, 2, 3))
        self.assertEqual(sender.send(now=1.0), 0)
        self.assertEqual(sender.errors, 2)
        sock.fail = False
        self.assertEqual(sender.send(now=1.01), 2)   # still dirty, sent on the next read

    def test_blended_segment_follows_both_sides(self):
        vs = [vl.VirtualLight("40", "L", ["1", "2"], {"2": {"with": "42", "mix": 50}}),
              vl.VirtualLight("42", "B", ["11"])]
        sender = vl.VirtualStreamSender(vl.build_stream_layout(vs, self.lights), sock=self.sock)
        sender.set_colour("40", (200, 0, 0))
        sender.set_colour("42", (0, 0, 100))
        self.assertEqual(sender.send(now=1.0), 2)
        by_ip = {addr[0]: data for data, addr in self.sock.sent}
        self.assertEqual(by_ip[ESP_A], bytes([0, 200, 0, 0, 1, 100, 0, 50]))   # segment 2 = 50 % mix
        self.sock.sent.clear()
        # Only the secondary changes: ESP A (blended segment) and ESP B are both resent, in one packet each.
        sender.set_colour("42", (0, 0, 200))
        self.assertEqual(sender.send(now=1.1), 2)
        by_ip = {addr[0]: data for data, addr in self.sock.sent}
        self.assertEqual(by_ip[ESP_A], bytes([0, 200, 0, 0, 1, 100, 0, 100]))
        self.sock.sent.clear()
        # Only the primary changes: ESP B is not touched.
        sender.set_colour("40", (0, 200, 0))
        sender.send(now=1.2)
        self.assertEqual([addr[0] for _, addr in self.sock.sent], [ESP_A])

    def test_blend_with_one_side_known(self):
        vs = [vl.VirtualLight("40", "L", ["1"], {"1": {"with": "42", "mix": 50}}), vl.VirtualLight("42", "B", [])]
        sender = vl.VirtualStreamSender(vl.build_stream_layout(vs, self.lights), sock=self.sock)
        sender.set_colour("42", (0, 0, 90))
        sender.send(now=1.0)
        self.assertEqual(self.sock.sent[0][0], bytes([0, 0, 0, 90]))

    def test_closed_sender_sends_nothing(self):
        self.sender.set_colour("40", (1, 2, 3))
        self.sender.close()
        self.assertEqual(self.sender.send(now=1.0), 0)
        self.assertEqual(self.sock.sent, [])

    def test_ip_with_port(self):
        lights = esp_lights(ESP_A + ":8080", 2, 1)
        sender = vl.VirtualStreamSender(vl.build_stream_layout([vl.VirtualLight("40", "L", ["1"])], lights), sock=self.sock)
        sender.set_colour("40", (1, 1, 1))
        sender.send(now=1.0)
        self.assertEqual(self.sock.sent[0][1], (ESP_A, 2100))


class RestCoalescerTest(unittest.TestCase):
    def setUp(self):
        self.lights = setup_lights()
        self.calls = []
        self.timer = FakeTimer()
        self.streaming = set()
        self.co = vl.RestCoalescer(lambda device, payload: self.calls.append((device, payload)),
                                   timer=self.timer, is_streaming=lambda device: device in self.streaming)

    def members(self, *ids):
        return [self.lights[i] for i in ids]

    def test_ten_calls_one_per_device(self):
        # A group command that reaches 10 virtual lights separately.
        groups = [("1",), ("2",), ("3",), ("4",), ("5",), ("11", "12"), ("13",), ("14",), ("15", "6"), ("16",)]
        for i, ids in enumerate(groups):
            self.co.submit(self.members(*ids), {"on": True, "bri": 100 + i, "xy": [0.3, 0.3]})
        self.assertEqual(len(self.timer.timers), 1)   # one timer for the batch
        self.assertAlmostEqual(self.timer.timers[0].delay, 0.05)
        self.assertEqual(self.calls, [])
        self.timer.fire()
        self.assertEqual(len(self.calls), 2)
        payloads = dict(self.calls)
        self.assertEqual(sorted(payloads[ESP_A]), ["1", "2", "3", "4", "5", "6"])
        self.assertEqual(sorted(payloads[ESP_B]), ["1", "2", "3", "4", "5", "6"])
        self.assertEqual(payloads[ESP_A]["1"], {"on": True, "bri": 100, "xy": [0.3, 0.3]})
        self.assertEqual(payloads[ESP_A]["6"]["bri"], 108)

    def test_later_change_merges_into_pending(self):
        self.co.submit(self.members("1"), {"on": True, "bri": 10})
        self.co.submit(self.members("1"), {"xy": [0.1, 0.2], "bri": 20})
        self.timer.fire()
        self.assertEqual(self.calls, [(ESP_A, {"1": {"on": True, "bri": 20, "xy": [0.1, 0.2]}})])

    def test_only_forwarded_keys(self):
        self.co.submit(self.members("1"), {"on": False, "mode": "homeautomation", "name": "x", "transitiontime": 4})
        self.timer.fire()
        self.assertEqual(self.calls, [(ESP_A, {"1": {"on": False, "transitiontime": 4}})])
        self.assertEqual(self.co.submit(self.members("1"), {"name": "only"}), 0)

    def test_new_batch_after_flush(self):
        self.co.submit(self.members("1"), {"on": True})
        self.timer.fire()
        self.co.submit(self.members("2"), {"on": False})
        self.assertEqual(len(self.timer.timers), 1)
        self.timer.fire()
        self.assertEqual(len(self.calls), 2)

    def test_suppressed_while_streaming(self):
        self.streaming = {ESP_A, ESP_B}
        self.assertEqual(self.co.submit(self.members("1", "11"), {"on": True}), 0)
        self.assertEqual(self.timer.timers, [])
        self.assertEqual(self.co.flush(), {})
        self.assertEqual(self.calls, [])
        self.assertEqual(self.co.suppressed, 2)

    def test_suppressed_only_on_streaming_device(self):
        self.streaming = {ESP_A}
        self.assertEqual(self.co.submit(self.members("1", "11"), {"on": True}), 1)
        self.timer.fire()
        self.assertEqual(self.calls, [(ESP_B, {"1": {"on": True}})])

    def test_stream_starting_before_flush_drops_batch(self):
        self.co.submit(self.members("1", "11"), {"on": True})
        self.streaming = {ESP_A}
        self.timer.fire()
        self.assertEqual([d for d, _ in self.calls], [ESP_B])

    def test_unsupported_members_skipped(self):
        self.assertEqual(self.co.submit(self.members("30"), {"on": True}), 0)
        self.assertEqual(self.timer.timers, [])

    def test_error_on_one_device_does_not_block_other(self):
        errors = []

        def http(device, payload):
            if device == ESP_A:
                raise IOError("timeout")
            self.calls.append((device, payload))
        co = vl.RestCoalescer(http, timer=self.timer, on_error=lambda d, e: errors.append(d))
        co.submit(self.members("1", "11"), {"on": True})
        self.timer.fire()
        self.assertEqual([d for d, _ in self.calls], [ESP_B])
        self.assertEqual(errors, [ESP_A])

    def test_payload_is_a_copy(self):
        xy = [0.1, 0.2]
        self.co.submit(self.members("1"), {"xy": xy})
        xy[0] = 0.9
        self.timer.fire()
        self.assertEqual(self.calls[0][1]["1"]["xy"], [0.1, 0.2])


class FakeLight(object):
    """The attributes of HueObjects.Light that the virtual protocol uses."""

    def __init__(self, id_v1, protocol, protocol_cfg, name=None, modelid="LST002"):
        self.id_v1 = id_v1
        self.name = name or "light " + id_v1
        self.protocol = protocol
        self.protocol_cfg = protocol_cfg
        self.modelid = modelid
        self.state = {"on": False, "bri": 1, "xy": [0.0, 0.0], "ct": 300, "hue": 0, "sat": 0,
                      "colormode": "ct", "mode": "homeautomation", "reachable": True}


class ProtocolTest(unittest.TestCase):
    """lights.protocols.virtual against fake Light objects (no configManager)."""

    def setUp(self):
        self.lights = {}
        for lid, info in setup_lights().items():
            self.lights[lid] = FakeLight(lid, info["protocol"], {k: info[k] for k in ("ip", "light_nr", "mac") if k in info})
        self.lights["40"] = FakeLight("40", "virtual", {"members": ["1", "2", "11"], "order": 0}, modelid="LCT015")
        self.lights["41"] = FakeLight("41", "virtual", {"members": ["3", "12"], "order": 1}, modelid="LCT015")
        self.calls = []
        self.timer = FakeTimer()
        coalescer = vl.RestCoalescer(lambda d, p: self.calls.append((d, p)), timer=self.timer,
                                     is_streaming=virtual.is_streaming)
        for p in (patch.object(virtual, "_bridge_lights", lambda: self.lights),
                  patch.object(virtual, "coalescer", coalescer)):
            p.start()
            self.addCleanup(p.stop)

    def test_set_light_coalesces_and_mirrors(self):
        virtual.set_light(self.lights["40"], {"on": True, "bri": 120, "xy": [0.6, 0.3]})
        virtual.set_light(self.lights["41"], {"on": False})
        self.assertEqual(self.calls, [])   # nothing on the calling thread
        self.timer.fire()
        self.assertEqual(dict(self.calls), {
            ESP_A: {"1": {"on": True, "bri": 120, "xy": [0.6, 0.3]}, "2": {"on": True, "bri": 120, "xy": [0.6, 0.3]},
                    "3": {"on": False}},
            ESP_B: {"1": {"on": True, "bri": 120, "xy": [0.6, 0.3]}, "2": {"on": False}}})
        self.assertEqual(self.lights["1"].state["bri"], 120)
        self.assertEqual(self.lights["1"].state["colormode"], "xy")
        self.assertFalse(self.lights["12"].state["on"])

    def test_get_light_state_no_io(self):
        self.lights["40"].state.update({"on": True, "bri": 77})
        state = virtual.get_light_state(self.lights["40"])
        self.assertEqual(state["bri"], 77)
        self.assertNotIn("mode", state)

    def test_open_stream_suppresses_rest_until_closed(self):
        sock = FakeSocket()
        stream = virtual.open_stream([self.lights["40"], self.lights["1"]])
        stream._sock = sock
        self.assertEqual(stream.devices, [ESP_A, ESP_B])
        self.assertTrue(virtual.is_streaming(ESP_A))
        self.assertTrue(stream.set_colour("40", (10, 20, 30)))
        self.assertFalse(stream.set_colour("41", (1, 1, 1)))   # not in this stream
        self.assertEqual(stream.send(1.0), 2)
        virtual.set_light(self.lights["41"], {"on": True})   # members on streaming ESPs
        self.timer.fire()
        self.assertEqual(self.calls, [])
        stream.close()
        stream.close()   # twice is harmless
        self.assertFalse(virtual.is_streaming(ESP_A))
        self.assertEqual(virtual.streaming_devices(), [])
        virtual.set_light(self.lights["41"], {"on": True})
        self.timer.fire()
        self.assertEqual(len(self.calls), 2)

    def test_open_stream_without_virtual_lights(self):
        self.assertIsNone(virtual.open_stream([self.lights["1"]]))

    def test_current_command(self):
        self.assertEqual(virtual.current_command({"on": False, "bri": 5}), {"on": False, "transitiontime": 0})
        self.assertEqual(virtual.current_command({"on": True, "bri": 5, "colormode": "ct", "ct": 300, "xy": [0, 0]}),
                         {"on": True, "transitiontime": 0, "bri": 5, "ct": 300})
        self.assertEqual(virtual.current_command({"on": True, "bri": 5, "colormode": "xy", "xy": [0.2, 0.3]}),
                         {"on": True, "transitiontime": 0, "bri": 5, "xy": [0.2, 0.3]})

    def test_flash_sends_white_then_restores(self):
        sent = []
        self.lights["40"].state.update({"on": True, "bri": 50, "colormode": "xy", "xy": [0.6, 0.3]})
        with patch.object(virtual, "_http_put", lambda d, p: sent.append((d, p))),                 patch.object(virtual.time, "sleep", lambda s: None):
            virtual.flash(self.lights["40"]).join(2)
        self.assertEqual(len(sent), 4)   # white to 2 ESPs, then back to 2 ESPs
        self.assertEqual(sent[0][1]["1"]["bri"], 254)
        self.assertEqual(sent[2][1]["1"], {"on": True, "transitiontime": 0, "bri": 50, "xy": [0.6, 0.3]})

    def test_state_rgb(self):
        self.assertEqual(virtual.state_rgb({"on": False, "bri": 254}), "#000000")
        self.assertEqual(virtual.state_rgb({"on": True, "bri": 254, "colormode": "hs", "hue": 0, "sat": 254}), "#ff0000")
        red = virtual.state_rgb({"on": True, "bri": 254, "colormode": "xy", "xy": [0.675, 0.322]})
        self.assertGreater(int(red[1:3], 16), 200)
        self.assertLess(int(red[5:7], 16), 60)
        warm = virtual.state_rgb({"on": True, "bri": 254, "colormode": "ct", "ct": 454})
        self.assertGreater(int(warm[1:3], 16), int(warm[5:7], 16))

    def test_set_light_updates_blended_segments(self):
        # segment 2 (member of 40) blends 50 % with 41; changing 41 must resend segment 2 too
        self.lights["40"].protocol_cfg["blend"] = {"2": {"with": "41", "mix": 50}}
        self.lights["40"].state.update({"on": True, "bri": 200, "colormode": "hs", "hue": 0, "sat": 254})
        self.lights["41"].state.update({"on": True, "bri": 100, "colormode": "hs", "hue": 43690, "sat": 254})
        virtual.set_light(self.lights["41"], {"on": True, "bri": 100, "transitiontime": 2})
        self.timer.fire()
        payloads = dict(self.calls)
        self.assertEqual(sorted(payloads[ESP_A]), ["2", "3"])
        self.assertEqual(payloads[ESP_A]["3"], {"on": True, "bri": 100, "transitiontime": 2})
        seg = payloads[ESP_A]["2"]
        self.assertEqual(seg["bri"], 150)
        self.assertEqual(seg["transitiontime"], 2)
        self.assertEqual(len(seg["xy"]), 2)
        self.assertEqual(sorted(payloads[ESP_B]), ["2"])   # light 12, member of 41
        self.assertEqual(self.lights["2"].state["bri"], 150)

    def test_open_stream_blend_partner_outside_stream(self):
        self.lights["40"].protocol_cfg["blend"] = {"2": {"with": "41", "mix": 100}}
        self.lights["41"].state.update({"on": True, "bri": 254, "colormode": "hs", "hue": 43690, "sat": 254})
        stream = virtual.open_stream([self.lights["40"]])
        try:
            stream._sock = FakeSocket()
            stream._own_sock = False
            stream.set_colour("40", (255, 0, 0))
            stream.send(1.0)
            by_ip = {addr[0]: data for data, addr in stream._sock.sent}
            self.assertEqual(by_ip[ESP_A][:4], bytes([0, 255, 0, 0]))
            self.assertEqual(by_ip[ESP_A][4], 1)
            self.assertGreater(by_ip[ESP_A][7], 200)   # segment 2 shows 41's blue (mix 100 %)
        finally:
            stream.close()

    def test_test_refused_while_streaming(self):
        stream = virtual.open_stream([self.lights["40"]])
        try:
            self.assertIn("stream", virtual.test_busy_reason([self.lights["41"]]))
        finally:
            stream.close()
        self.assertIsNone(virtual.test_busy_reason([self.lights["41"]]))


if __name__ == "__main__":
    unittest.main()
