#!/usr/bin/env python3
"""Poll a Tuya air-quality monitor DIRECTLY over the LAN and write dps to InfluxDB.

LAN-ONLY: no Tuya cloud client, no internet contact. The sensor's internet
access is blocked at the UniFi gateway (traffic rule: client f8:17:2d:7b:3c:bd
-> external zone), so its local_key cannot rotate via the cloud. The local_key
comes from config.yaml (tuya.local_key) or TUYA_LOCAL_KEY.

If the LAN query rejects the key (error 914) the poller logs a warning and keeps
retrying with the same key — there is NO automatic cloud refresh. A persistent
914 means the key changed (re-pair / update tuya.local_key by hand).

Schema is unchanged from the previous pollers, so the Grafana "Home AQI"
dashboard keeps working without edits:
  measurement: tuya_device_{numeric|enum|boolean|string}
  tags:        device_id, dps_key
  field:       value

The device is battery-powered and sleeps; when asleep it does not answer
(short connection_timeout -> error), which is expected and skipped. Pair with
a DHCP reservation so the IP never moves (MAC f8:17:2d:7b:3c:bd). A UDP
broadcast rediscovery fallback is NOT viable from a Docker bridge network
(broadcasts are not forwarded), so the IP must be configured.

Config precedence: environment variable > config.yaml (docker/config.yaml).
Env vars: TUYA_DEVICE_ID, TUYA_DEVICE_IP, TUYA_LOCAL_KEY (required unless set
          in config.yaml), TUYA_DEVICE_VERSION (default 3.5),
          INFLUX_URL, INFLUX_TOKEN, INFLUX_ORG, INFLUX_BUCKET,
          POLL_INTERVAL (seconds, default 60), STATUS_TIMEOUT (seconds,
          default 6), LOG_LEVEL (default INFO).
"""
import logging
import os
import sys
import time

import tinytuya

from influxdb_client import InfluxDBClient, Point
from influxdb_client.client.write_api import SYNCHRONOUS

# Authoritative dps -> type map (from the Tuya cloud device spec, tuya-raw.json).
# LAN status() returns dps keyed by NUMBER, so no code-name mapping is needed.
DPS_TYPES = {
    "1": "enum", "2": "numeric", "3": "numeric", "4": "numeric", "5": "numeric",
    "7": "numeric", "8": "numeric", "9": "numeric", "22": "numeric", "23": "boolean",
    "28": "enum", "101": "numeric", "102": "numeric", "103": "enum", "104": "numeric",
    "105": "numeric", "106": "boolean", "107": "numeric", "108": "numeric",
    "109": "numeric", "110": "numeric", "111": "numeric", "112": "enum",
    "113": "numeric", "114": "numeric", "115": "numeric",
    "116": "boolean", "117": "boolean", "118": "boolean",
}


def load_config():
    try:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.yaml")
        with open(path) as f:
            return yaml_load(f) or {}
    except Exception:
        return {}


def yaml_load(f):
    import yaml
    return yaml.safe_load(f)


def get_cfg(cfg, dotted, env=None, default=None):
    """Env var first, then dotted path into config.yaml, then default."""
    if env:
        val = os.environ.get(env)
        if val is not None and val != "":
            return val
    node = cfg
    for part in dotted.split("."):
        if not isinstance(node, dict) or part not in node:
            return default
        node = node[part]
    return node


def write_points(write_api, bucket, org, device_id, dps, logger):
    """Transform dps dict into InfluxDB points with the legacy schema."""
    points = []
    for key, value in dps.items():
        dtype = DPS_TYPES.get(str(key))
        if dtype is None:
            if isinstance(value, bool):
                dtype = "boolean"
            elif isinstance(value, (int, float)):
                dtype = "numeric"
            else:
                dtype = "string"
        try:
            if dtype == "numeric":
                value = float(value)
            elif dtype == "boolean":
                value = bool(value)
            else:
                value = str(value)
        except (TypeError, ValueError):
            value = str(value)
        points.append(
            Point(f"tuya_device_{dtype}")
            .tag("device_id", device_id)
            .tag("dps_key", str(key))
            .field("value", value)
        )
    write_api.write(bucket=bucket, org=org, record=points)
    logger.info("Wrote %d dps points (keys: %s)", len(points), sorted(dps.keys()))


def main():
    cfg = load_config()

    logging.basicConfig(
        level=getattr(logging, str(get_cfg(cfg, "logging.level", "LOG_LEVEL", "INFO")).upper()),
        format="%(asctime)s - %(levelname)s - %(message)s",
        handlers=[logging.StreamHandler()],
    )
    logger = logging.getLogger("tuya-influx")

    influx_url = get_cfg(cfg, "influxdb.url", "INFLUX_URL", "http://10.100.10.225:8086")
    influx_token = get_cfg(cfg, "influxdb.token", "INFLUX_TOKEN")
    influx_org = get_cfg(cfg, "influxdb.org", "INFLUX_ORG", "homelab")
    influx_bucket = get_cfg(cfg, "influxdb.bucket", "INFLUX_BUCKET", "air_quality")
    try:
        poll_interval = int(get_cfg(cfg, "general.polling_interval", "POLL_INTERVAL", 60))
    except (TypeError, ValueError):
        poll_interval = 60
    try:
        status_timeout = int(get_cfg(cfg, "general.status_timeout", "STATUS_TIMEOUT", 6))
    except (TypeError, ValueError):
        status_timeout = 6

    device_id = get_cfg(cfg, "tuya.device_id", "TUYA_DEVICE_ID")
    device_ip = get_cfg(cfg, "tuya.ip_address", "TUYA_DEVICE_IP") or None
    local_key = get_cfg(cfg, "tuya.local_key", "TUYA_LOCAL_KEY") or None
    try:
        version = float(get_cfg(cfg, "tuya.version", "TUYA_DEVICE_VERSION", 3.5))
    except (TypeError, ValueError):
        version = 3.5

    if not influx_token or not device_id:
        logger.error("Missing config: need INFLUX_TOKEN + TUYA_DEVICE_ID (env or config.yaml).")
        sys.exit(1)
    if not device_ip:
        logger.error("Missing TUYA_DEVICE_IP. The device IP must be configured "
                     "(DHCP reservation recommended); LAN UDP broadcast discovery "
                     "does not work from a Docker bridge network.")
        sys.exit(1)

    write_client = InfluxDBClient(url=influx_url, token=influx_token, org=influx_org)
    write_api = write_client.write_api(write_options=SYNCHRONOUS)
    logger.info("InfluxDB client configured for %s bucket=%s org=%s", influx_url, influx_bucket, influx_org)

    if not local_key:
        logger.error("Missing TUYA_LOCAL_KEY (tuya.local_key in config.yaml); "
                     "the LAN-only poller cannot run without it.")
        sys.exit(1)
    logger.info("LAN-only poller: no Tuya cloud contact (device internet is blocked at UniFi)")

    if device_ip:
        logger.info("LAN poller target: %s:%s (v%s) device %s", device_ip, 6668, version, device_id)
    else:
        logger.error("No device IP configured; exiting.")
        sys.exit(1)

    def poll_once():
        """One LAN status query. Returns (dps, err): dps dict on success,
        otherwise (None, err) where err '914' means the key was rejected."""
        d = tinytuya.Device(device_id, device_ip, local_key or "",
                            version=version, connection_timeout=status_timeout)
        try:
            data = d.status(nowait=False)
        except Exception as e:
            return None, f"exception={e}"
        if not isinstance(data, dict):
            return None, f"unexpected response={data!r}"
        if data.get("Err") == "914":
            return None, "914"
        if isinstance(data.get("dps"), dict) and data["dps"]:
            return data["dps"], None
        return None, str(data.get("Error") or data.get("Err") or data)[:160]

    consecutive_failures = 0
    while True:
        try:
            dps, err = poll_once()

            if err is not None:
                consecutive_failures += 1
                if consecutive_failures in (1, 10, 30) or consecutive_failures % 60 == 0:
                    if err == "914":
                        logger.warning("LAN query rejected the local_key (error 914) "
                                       "[%d in a row] — the key changed; update tuya.local_key",
                                       consecutive_failures)
                    else:
                        # Expected for a sleeping battery device; don't spam the logs.
                        logger.warning("Device not answering (asleep/unreachable) "
                                       "[%d in a row]: %s", consecutive_failures, err)

            if err is None and isinstance(dps, dict) and dps:
                consecutive_failures = 0
                write_points(write_api, influx_bucket, influx_org, device_id, dps, logger)

        except Exception as e:
            logger.error("Poll/write failed: %s", e)

        try:
            time.sleep(poll_interval)
        except KeyboardInterrupt:
            logger.info("Terminated by user")
            write_client.close()
            sys.exit(0)
        except Exception as e:
            logger.error("Unexpected error: %s", e)


if __name__ == "__main__":
    main()