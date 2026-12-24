"""Persistent MQTT client for Bambu Lab P1S status updates."""

from __future__ import annotations

import json
import logging
import ssl
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

import paho.mqtt.client as mqtt

LOGGER = logging.getLogger(__name__)


def _safe_int(value: Any) -> int | None:
    try:
        if value is None or value == "":
            return None
        return int(value)
    except (TypeError, ValueError):
        return None


@dataclass
class BambuStatus:
    gcode_state: str | None = None
    mc_percent: int | None = None
    subtask_name: str | None = None
    gcode_file: str | None = None
    print_error: int | None = None
    tray_now: int | None = None
    ams_mapping: list[Any] | None = None
    raw_print_keys: set[str] = field(default_factory=set)
    last_update_ts: float | None = None


class BambuMqttClient:
    """MQTT client with reconnect backoff and defensive payload parsing."""

    def __init__(
        self,
        *,
        host: str,
        port: int,
        serial: str,
        access_code: str,
        on_status: Callable[[BambuStatus, dict[str, Any]], None] | None = None,
        pushall_cooldown_s: float = 60.0,
    ) -> None:
        self.host = host
        self.port = port
        self.serial = serial
        self._access_code = access_code
        self._on_status = on_status
        self._pushall_cooldown_s = pushall_cooldown_s

        self.status = BambuStatus()
        self._stop_event = threading.Event()
        self._connected_event = threading.Event()
        self._lock = threading.Lock()
        self._last_pushall_ts = 0.0
        self._saw_running_fields_logged = False

        self._client = self._create_client()
        self._configure_client()

    def _create_client(self) -> mqtt.Client:
        # paho-mqtt v2 supports CallbackAPIVersion; v1 does not.
        try:
            return mqtt.Client(callback_api_version=mqtt.CallbackAPIVersion.VERSION2)
        except Exception:
            return mqtt.Client()

    def _configure_client(self) -> None:
        self._client.username_pw_set("bblp", self._access_code)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        self._client.tls_set_context(ctx)
        self._client.reconnect_delay_set(min_delay=2, max_delay=60)

        # Assign callbacks compatible with both paho-mqtt v1 and v2 signatures.
        self._client.on_connect = self._on_connect  # type: ignore[assignment]
        self._client.on_disconnect = self._on_disconnect  # type: ignore[assignment]
        self._client.on_message = self._on_message  # type: ignore[assignment]

    @property
    def report_topic(self) -> str:
        return f"device/{self.serial}/report"

    @property
    def request_topic(self) -> str:
        return f"device/{self.serial}/request"

    def start(self) -> None:
        LOGGER.info("Connecting MQTT client to printer (host configured, port=%s)", self.port)
        self._client.connect_async(self.host, self.port, keepalive=60)
        self._client.loop_start()

    def stop(self) -> None:
        self._stop_event.set()
        try:
            self._client.disconnect()
        except Exception:
            pass
        try:
            self._client.loop_stop()
        except Exception:
            pass

    def wait_until_connected(self, timeout: float | None = None) -> bool:
        return self._connected_event.wait(timeout=timeout)

    def request_pushall(self, *, force: bool = False) -> bool:
        """Request a full status push. Returns True if a request was sent."""
        now = time.monotonic()
        with self._lock:
            if not force and (now - self._last_pushall_ts) < self._pushall_cooldown_s:
                return False
            self._last_pushall_ts = now
        payload = {"pushing": {"sequence_id": "0", "command": "pushall"}}
        result = self._client.publish(self.request_topic, json.dumps(payload), qos=0)
        if result.rc != mqtt.MQTT_ERR_SUCCESS:
            LOGGER.warning("Could not publish pushall request (rc=%s)", result.rc)
            return False
        LOGGER.info("Sent pushall request")
        return True

    def _reason_code_from_args(self, *args: Any, **kwargs: Any) -> Any:
        """Extract reason code across paho-mqtt v1/v2 callback signatures."""
        if "reason_code" in kwargs:
            return kwargs["reason_code"]
        if len(args) == 1:
            return args[0]
        if len(args) >= 2:
            # v2 connect: (flags, reason_code, properties)
            # v2 disconnect: (disconnect_flags, reason_code, properties)
            # v1 connect: (flags, rc)
            return args[1]
        return None

    def _is_success_reason(self, rc: Any) -> bool:
        if rc == 0:
            return True
        if getattr(rc, "is_failure", None) is False:
            return True
        return getattr(rc, "value", None) == 0

    # Callback signatures differ between v1/v2; accept *args/**kwargs defensively.
    def _on_connect(self, client: mqtt.Client, userdata: Any, *args: Any, **kwargs: Any) -> None:
        rc = self._reason_code_from_args(*args, **kwargs)
        if not self._is_success_reason(rc):
            LOGGER.warning("MQTT connect failed (rc=%s)", rc)
            self._connected_event.clear()
            return
        self._connected_event.set()
        LOGGER.info("MQTT connected; subscribing to report topic")
        client.subscribe(self.report_topic, qos=0)
        # One pushall on connect (cooldown protected).
        self.request_pushall(force=False)

    def _on_disconnect(self, client: mqtt.Client, userdata: Any, *args: Any, **kwargs: Any) -> None:
        rc = self._reason_code_from_args(*args, **kwargs)
        self._connected_event.clear()
        if self._stop_event.is_set():
            LOGGER.info("MQTT disconnected (stop requested)")
            return
        LOGGER.warning("MQTT disconnected unexpectedly (rc=%s); client will retry with backoff", rc)

    def _on_message(self, client: mqtt.Client, userdata: Any, msg: mqtt.MQTTMessage) -> None:
        try:
            payload = json.loads(msg.payload.decode("utf-8", errors="replace"))
        except Exception as exc:
            LOGGER.warning("Ignoring non-JSON MQTT payload: %s", exc)
            return
        if not isinstance(payload, dict):
            return
        print_payload = payload.get("print")
        if not isinstance(print_payload, dict):
            return
        self._handle_print_payload(print_payload)

    def _handle_print_payload(self, print_payload: dict[str, Any]) -> None:
        with self._lock:
            st = self.status
            st.raw_print_keys.update(str(k) for k in print_payload.keys())
            if "gcode_state" in print_payload:
                st.gcode_state = str(print_payload.get("gcode_state"))
            if "mc_percent" in print_payload:
                st.mc_percent = _safe_int(print_payload.get("mc_percent"))
            if "subtask_name" in print_payload:
                val = print_payload.get("subtask_name")
                st.subtask_name = None if val is None else str(val)
            if "gcode_file" in print_payload:
                val = print_payload.get("gcode_file")
                st.gcode_file = None if val is None else str(val)
            if "print_error" in print_payload:
                st.print_error = _safe_int(print_payload.get("print_error"))

            # Prefer ams.tray_now (string in observed payloads), fallback to top-level tray_now.
            tray_now: int | None = None
            ams = print_payload.get("ams")
            if isinstance(ams, dict) and "tray_now" in ams:
                tray_now = _safe_int(ams.get("tray_now"))
            if tray_now is None and "tray_now" in print_payload:
                tray_now = _safe_int(print_payload.get("tray_now"))
            if tray_now is not None:
                st.tray_now = tray_now

            if "ams_mapping" in print_payload:
                mapping = print_payload.get("ams_mapping")
                if isinstance(mapping, list):
                    st.ams_mapping = mapping
                else:
                    st.ams_mapping = None
                    LOGGER.warning("Unexpected ams_mapping type: %s", type(mapping).__name__)

            st.last_update_ts = time.time()

            # Log observed RUNNING fields once to support first live verification.
            if st.gcode_state == "RUNNING" and not self._saw_running_fields_logged:
                observed = {
                    "gcode_state": st.gcode_state,
                    "mc_percent": st.mc_percent,
                    "subtask_name_present": "subtask_name" in print_payload,
                    "gcode_file_present": "gcode_file" in print_payload,
                    "print_error_present": "print_error" in print_payload,
                    "tray_now": st.tray_now,
                    "ams_mapping_present": "ams_mapping" in print_payload,
                }
                LOGGER.info("Observed RUNNING print payload fields: %s", observed)
                self._saw_running_fields_logged = True

            snapshot = BambuStatus(
                gcode_state=st.gcode_state,
                mc_percent=st.mc_percent,
                subtask_name=st.subtask_name,
                gcode_file=st.gcode_file,
                print_error=st.print_error,
                tray_now=st.tray_now,
                ams_mapping=list(st.ams_mapping) if isinstance(st.ams_mapping, list) else None,
                raw_print_keys=set(st.raw_print_keys),
                last_update_ts=st.last_update_ts,
            )

        if self._on_status is not None:
            try:
                self._on_status(snapshot, print_payload)
            except Exception:
                LOGGER.exception("on_status callback failed")
