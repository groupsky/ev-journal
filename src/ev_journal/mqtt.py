"""Publish to MQTT: the retained summary and the notices."""

import json
import urllib.parse
from urllib.parse import unquote

import paho.mqtt.client as mqtt

TOPIC = "homy/ioniq/journeys"
NOTICE_TOPIC = "homy/ioniq/notice"
HOME_TOPIC = "homy/ioniq/home"
ROAD_TOPIC = "homy/ioniq/road_check"
ROAD_QUOTA_TOPIC = "homy/ioniq/road_quota"


def publish(url: str, payload: dict, topic: str = TOPIC, retain: bool = True) -> None:
    u = urllib.parse.urlparse(url)
    try:
        port = u.port or 1883
    except ValueError:  # its text holds a part of the URL
        raise ValueError("EVJ_MQTT_URL has a bad port") from None
    c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="ev-journal")
    if u.username:
        c.username_pw_set(unquote(u.username), unquote(u.password or ""))
    c.connect(u.hostname, port)
    c.loop_start()
    try:
        info = c.publish(topic, json.dumps(payload), qos=1, retain=retain)
        info.wait_for_publish(timeout=30)
        if not info.is_published():
            raise RuntimeError(f"MQTT publish to {topic} not confirmed")
    finally:
        c.disconnect()
        c.loop_stop()
