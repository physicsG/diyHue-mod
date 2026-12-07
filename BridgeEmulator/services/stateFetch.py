import logManager
import configManager
from lights.protocols import protocols
from contextlib import nullcontext
from time import sleep
from datetime import datetime, timedelta, timezone

logging = logManager.logger.get_logger(__name__)
bridgeConfig = configManager.bridgeConfig.yaml_config

def syncWithLights(off_if_unreachable): #update Hue Bridge lights states
    while True:
        logging.info("start lights sync")
        # A copy: MQTT discovery and the web UI add lights while this runs,
        # and changing the dict during iteration killed this thread at startup.
        for key, light in list(bridgeConfig["lights"].items()):
            protocol_name = light.protocol
            if protocol_name == "virtual":
                # A virtual light has no device of its own: it is reachable
                # when at least one of its members is.
                from lights.protocols import virtual as virtual_protocol
                members = [bridgeConfig["lights"].get(m) for m in virtual_protocol.virtual_of(light).members]
                light.state["reachable"] = any(m is not None and m.state.get("reachable", False) for m in members)
                continue
            if protocol_name == "homeassistant_ws":
                from services.homeAssistantWS import reflection_enabled
                if reflection_enabled():
                    continue
            for protocol in protocols:
                if "lights.protocols." + protocol_name == protocol.__name__ and protocol_name not in ["mqtt", "flex", "mi_box", "dummy", "virtual"]:
                    try:
                        logging.debug("fetch " + light.name)
                        newState = protocol.get_light_state(light)
                        logging.debug(newState)
                        from services import homeAssistantWS
                        lock = homeAssistantWS.reconfiguration_lock if protocol_name == 'homeassistant_ws' else nullcontext()
                        with lock:
                            if protocol_name == 'homeassistant_ws' and homeAssistantWS.reflection_enabled():
                                continue
                            light.state.update(newState)
                            light.state["reachable"] = True
                    except Exception as e:
                        from services import homeAssistantWS
                        lock = homeAssistantWS.reconfiguration_lock if protocol_name == 'homeassistant_ws' else nullcontext()
                        with lock:
                            if protocol_name == 'homeassistant_ws' and homeAssistantWS.reflection_enabled():
                                continue
                            light.state["reachable"] = False
                            if off_if_unreachable:
                                light.state["on"] = False
                        logging.warning(light.name + " is unreachable: %s", e)

        sleep(10) #wait at last 10 seconds before next sync
        i = 0
        while i < 300: #sync with lights every 300 seconds or instant if one user is connected
            for key, user in list(bridgeConfig["apiUsers"].items()):
                lu = user.last_use_date
                try: #in case if last use is not a proper datetime
                    lu = datetime.strptime(lu, "%Y-%m-%dT%H:%M:%S")
                    if abs(datetime.now(timezone.utc).replace(tzinfo=None) - lu) <= timedelta(seconds = 2):
                        i = 300
                        break
                except Exception as e:
                    logging.warning(user.last_use_date + " is not: %s", e)
                    logging.warning(e)
            i += 1
            sleep(1)
