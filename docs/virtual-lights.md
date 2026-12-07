# Virtual lights

A virtual light is an ordinary diyHue light (protocol `virtual`, model LCT015) whose **members** are real lights. Setting it sets all its members, through the REST API (apps, scenes, groups) or an entertainment stream (Hue Sync, the Philips TV). For now the members are segments of ESP strips running diyHue's own firmware (`native_multi`).

- Each segment belongs to **one** virtual light (its primary).
- Optionally a segment **blends** with a second virtual light. Its colour is then `lerp(primary, second, mix)` in RGB, and brightness is blended the same way. At 0 % the segment shows the primary only; at 100 % it shows the second virtual light only.
- An ESP holds at most **10 segments**: the firmware has `lights[10]` and a 46-byte packet buffer, with no bounds checks.

## The page

Open `http://<bridge>/virtual-lights` after logging in to the diyHue web interface (`/login`). The page is served by diyHue itself, so there is no build step and nothing loads from the internet.

1. **Virtual lights:** create, rename and delete virtual lights. The list follows the devices' segment order (the first segment of each virtual light). It has no separate ordering.
2. **Devices:** every `native_multi` ESP is listed by IP and MAC with its segments in `light_nr` order. For each segment:
   - pick its virtual light, or "none". Picking another virtual light moves the segment there;
   - optionally pick "blend with" (a second virtual light) and set the mix slider.

   Changes are saved immediately, in `lights.yaml`, in each virtual light's `protocol_cfg`:

   ```yaml
   protocol_cfg:
     members: ["3", "4", "5"]
     blend: {"5": {"with": "12", "mix": 30}}
   ```

   So the definitions go into diyHue's normal backups and restores.

   Invalid combinations are refused with a message:
   - a segment in two virtual lights;
   - a blend with its own virtual light;
   - a mix outside 0–100;
   - a non-`native_multi` light, or a gradient model;
   - more than 10 lights on one ESP.
3. **Live preview and test:** colour swatches refresh twice a second.
   - **Flash** turns one virtual light's segments white for 0.8 s, then restores them.
   - **Chase** flashes all virtual lights one after the other, in the list order.

   Tests are refused while an entertainment stream uses the ESP.

The `/virtual-lights/api/...` endpoints need the same web login. Requests that change something must carry a JSON body.

## How it is sent

- **REST:** changes are collected for about 50 ms, then sent as one `PUT http://<esp>/state` per ESP, in the `native_multi` format `{"<light_nr>": {...}}`. A group command that reaches ten virtual lights becomes one request per ESP.
  - Changing a virtual light also updates the segments that blend with it.
  - The member lights' own states are updated to match.
- **Streaming:** one UDP packet per ESP per read of the stream, `[light_nr-1, R, G, B]` per segment, carrying all its segments from all virtual lights. The newest frame wins. An unchanged ESP still gets a keepalive at least every 0.5 s (the firmware leaves streaming mode after 1.5 s).
  - Virtual lights never go through diyHue's slow one-light-per-frame fallback.
  - While a stream uses an ESP, REST output to that ESP is suppressed.
  - A blend partner that is not in the stream keeps its current colour.

## Philips TV (Ambilight + Hue) wizard notes

- Pick the **virtual lights** in the TV wizard, not their member segments.
- The TV only sees light **ids 1–50**. The page warns about a virtual light with a higher id. New virtual lights take the lowest free id.
- The TV probes `/lights/1` as a liveness check. Light 1 must exist and answer quickly; a virtual light answers from memory.
- Virtual lights report `capabilities.streaming.renderer: true` (LCT015), so the TV streams to them instead of falling back to REST.
- Don't put member segments in the same entertainment area as their virtual light, or the stream drives them twice.

## Tests

```sh
# pure core and the protocol module: no packages needed
PYTHONPATH=BridgeEmulator python -m unittest discover -s tests -p "test_virtual_lights.py"
# entertainment hook and Flask API: needs requirements.txt installed (skipped otherwise)
PYTHONPATH=BridgeEmulator:tests python -m unittest test_virtual_lights_integration
```

## Code

| File | Role |
|---|---|
| `BridgeEmulator/services/virtual_lights.py` | Pure core: model, validation, grouping, packets, stream sender, REST coalescer, blending |
| `BridgeEmulator/lights/protocols/virtual.py` | The `virtual` light protocol and glue to diyHue's lights |
| `BridgeEmulator/services/entertainment.py` | Hook in the frame loop (a few lines) |
| `BridgeEmulator/flaskUI/virtual_lights/views.py` | Page and JSON API |
| `BridgeEmulator/flaskUI/templates/virtual_lights.html` | The page |

To add another member type later, add an entry to `MEMBER_PROTOCOLS` in the core. The entry checks the light, names its device, and gives its stream index and REST key.
