"""HTTP client for the Heatmaster LOGO! 8 AJAX interface."""
from __future__ import annotations

from typing import Any

import binascii
import logging
import time
from xml.dom.minidom import Element, parseString
from xml.parsers.expat import ExpatError

import requests

_LOGGER = logging.getLogger(__name__)


class HeatmasterAjax:
    """Communicate with the Heatmaster LOGO! 8 controller over HTTP."""

    # Keep the controller's screen state aligned with each poll; otherwise a
    # status transition can produce a valid response with no readings.
    _STATUS_MESSAGE_IDS = {0: 0, 1: 1, 2: 14}
    _STATUS_LABELS = {0: "Heating", 1: "Idle", 2: "Cold Start"}
    _RETRY_DELAYS = (1, 2)
    # Recover from brief controller-side socket resets without failing an HA poll.
    _REQUEST_RETRY_DELAYS = (1,)
    _READING_RETRY_DELAY = 1
    _REQUEST_TIMEOUT = (3, 5)

    def __init__(
        self,
        ip_address: str,
        username: str = "Web User",
        password: str = "heatmaster",
        no_login: bool = False,
    ) -> None:
        """Initialize without network I/O; login lazily on the first poll."""
        self.ip_address = ip_address
        self.url = f"http://{ip_address}/AJAX"
        self.username = username
        self.password = password
        self.status = 1
        self.bypass = "Off"
        self.alarm = "Off"
        self.auth_cookie: dict[str, str] | None = None
        self._session = requests.Session()
        # Keep accepting the old argument so existing callers remain compatible.
        self._no_login = no_login

    def login(self) -> bool:
        """Perform the original two-step challenge, with bounded retries."""
        # Authentication is deferred until polling so setup does not depend on
        # the controller being reachable, and can be repeated after session expiry.
        self.auth_cookie = None
        for attempt in range(len(self._RETRY_DELAYS) + 1):
            try:
                challenge = self._session.post(
                    self.url,
                    data="UAMCHAL:3,4,1,2,3,4",
                    timeout=self._REQUEST_TIMEOUT,
                )
                challenge.raise_for_status()
                challenge_fields = challenge.text.strip().split(",")
                if len(challenge_fields) < 3 or challenge_fields[0] != "700":
                    raise ValueError("Malformed LOGO! challenge response")

                server_key = int(challenge_fields[2])
                password_challenge = self._generate_password_challenge(server_key)
                server_challenge = self._generate_server_challenge(server_key)
                login_response = self._session.post(
                    self.url,
                    data=f"UAMLOGIN:{self.username},{password_challenge},{server_challenge}",
                    cookies={"Security-Hint": challenge_fields[1]},
                    timeout=self._REQUEST_TIMEOUT,
                )
                login_response.raise_for_status()
                login_fields = login_response.text.strip().split(",")
                if len(login_fields) < 2 or login_fields[0] != "700" or not login_fields[1]:
                    raise ValueError("Malformed LOGO! login response")

                self.auth_cookie = {"Security-Hint": login_fields[1]}
                _LOGGER.info("Login for Heatmaster at %s succeeded", self.ip_address)
                return True
            except (requests.exceptions.RequestException, ValueError) as err:
                _LOGGER.warning(
                    "Heatmaster login attempt %s/%s failed: %s",
                    attempt + 1,
                    len(self._RETRY_DELAYS) + 1,
                    err,
                )
                if attempt < len(self._RETRY_DELAYS):
                    time.sleep(self._RETRY_DELAYS[attempt])
        return False

    def _generate_server_challenge(self, server_key: int) -> int:
        """Generate the server challenge response with the existing protocol."""
        return 1 ^ 2 ^ 3 ^ 4 ^ server_key

    def _generate_password_challenge(self, server_key: int) -> int:
        """Generate the CRC32 password challenge with the existing protocol."""
        password_string = f"{self.password}+{server_key}"
        return binascii.crc32(password_string.encode("utf-8")) ^ server_key

    def _set_status(self, status_text: list[Any]) -> bool:
        """Update primary status and separately track alarm and bypass overlays."""
        # Alarm/bypass text can overlay the operating screen, so preserve the
        # last known primary status unless a recognized operating label appears.
        previous_status = self.status
        status_label = ""
        bypass_label = ""
        # Treat alarm and bypass as overlays so they do not erase the operating
        # state needed to choose the next controller screen.
        for item in status_text:
            item_id = item.getAttribute("id")
            value = item.getAttribute("v").strip()
            if "BYPASS" in value.upper() or "BY-PASS" in value.upper():
                bypass_label = value
            if item_id == "1":
                status_label = value

        if "Heating" in status_label:
            self.status = 0
            self.alarm = "Off"
        elif "Idle" in status_label:
            self.status = 1
            self.alarm = "Off"
        elif "Cold" in status_label:
            self.status = 2
            self.alarm = "Off"
        elif "ALARM" in status_label.upper():
            self.alarm = "On"
        elif status_label:
            _LOGGER.warning("Unrecognized Heatmaster status label: %r", status_label)

        self.bypass = "On" if bypass_label else "Off"

        if self.status != previous_status:
            _LOGGER.info("Heatmaster status changed to %s", self._STATUS_LABELS[self.status])
        if self.alarm == "On":
            _LOGGER.warning("Heatmaster alarm is active; primary status remains %s", self._STATUS_LABELS[self.status])
        return self.status != previous_status

    def _fetch_raw_data(self) -> str:
        """Fetch the message associated with the controller's current status."""
        # LOGO! can reset a connection while still reachable; retry only transient
        # transport failures and let HTTP/protocol errors follow their own paths.
        message_id = self._STATUS_MESSAGE_IDS[self.status]
        for attempt in range(len(self._REQUEST_RETRY_DELAYS) + 1):
            try:
                response = self._session.post(
                    self.url,
                    data=f"MSGGET:bm,{message_id}",
                    cookies=self.auth_cookie,
                    timeout=self._REQUEST_TIMEOUT,
                )
                _LOGGER.debug(
                    "Heatmaster request: status=%s message_id=%s HTTP=%s",
                    self._STATUS_LABELS[self.status],
                    message_id,
                    response.status_code,
                )
                response.raise_for_status()
                _LOGGER.debug("Heatmaster raw AJAX payload: %r", response.text)
                return response.text
            except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as err:
                if attempt >= len(self._REQUEST_RETRY_DELAYS):
                    raise
                delay = self._REQUEST_RETRY_DELAYS[attempt]
                _LOGGER.warning(
                    "Heatmaster request failed (%s); retrying in %s second(s)",
                    err,
                    delay,
                )
                time.sleep(delay)
        raise RuntimeError("Heatmaster request retry loop ended unexpectedly")

    def _fetch_authenticated_data(self) -> str | None:
        """Login lazily and retry the data request after session expiration."""
        # Expiry may be signaled either by HTTP 401 or by a successful response
        # containing text; normalize both forms into the same one-relogin path.
        if self.auth_cookie is None and not self.login():
            return None

        try:
            payload = self._fetch_raw_data()
        except requests.exceptions.HTTPError as err:
            if err.response is None or err.response.status_code != 401:
                raise
            payload = "Session Expired"

        if "Session Expired" in payload:
            _LOGGER.warning("Heatmaster session expired; refreshing login")
            if not self.login():
                return None
            payload = self._fetch_raw_data()
            if "Session Expired" in payload:
                _LOGGER.error("Heatmaster session expired again immediately after login")
                return None

        return payload

    def _parse_payload(self, payload: str) -> tuple[dict[str, str | float], bool]:
        """Parse a message by XML attribute names and tolerate incomplete data."""
        # Responses can describe a screen transition instead of providing
        # readings; callers need to know when a second poll is required.
        if not payload or not payload.strip():
            _LOGGER.warning("Heatmaster returned an empty AJAX response")
            return {}, False
        try:
            document = parseString(payload)
        except (ExpatError, TypeError, ValueError) as err:
            _LOGGER.warning("Heatmaster returned malformed XML: %s", err)
            return {}, False

        response: dict[str, str | float] = {"Status": self._STATUS_LABELS[self.status]}
        # Screen transitions update the state for the next request; they are not
        # sensor samples and must not be treated as current readings.
        status_tags = document.getElementsByTagName("t")
        if status_tags:
            labels = [
                {"id": item.getAttribute("id"), "v": item.getAttribute("v").strip()}
                for item in status_tags
            ]
            previous_status = self.status
            status_changed = self._set_status(status_tags)
            _LOGGER.debug(
                "Heatmaster status-only payload: labels=%s old_status=%s new_status=%s changed=%s",
                labels,
                self._STATUS_LABELS[previous_status],
                self._STATUS_LABELS[self.status],
                status_changed,
            )
            response["Status"] = self._STATUS_LABELS[self.status]
            response["Alarm"] = self.alarm
            response["Bypass"] = self.bypass
            if self.status == 2:
                # Owner confirmed the top damper reads MaxAir during Cold Start.
                response["Top Damper"] = "MaxAir"
            return response, status_changed

        key_by_id = {
            "0": "Temperature",
            "1": "o2",
            "2": "Top Damper",
            "3": "Bot Damper",
        }
        raw_readings = {
            item.getAttribute("id"): item.getAttribute("v").strip()
            for item in document.getElementsByTagName("p")
        }
        _LOGGER.debug(
            "Heatmaster reading fields: status=%s raw_by_id=%s",
            self._STATUS_LABELS[self.status],
            raw_readings,
        )
        for item in document.getElementsByTagName("p"):
            item_id = item.getAttribute("id")
            value = item.getAttribute("v").strip()
            # Omit unavailable values rather than exposing a misleading numeric state.
            if item_id not in key_by_id or not value or value.lower() == "n":
                continue
            try:
                response[key_by_id[item_id]] = float(value)
            except ValueError:
                _LOGGER.warning(
                    "Ignoring non-numeric Heatmaster p id=%s value %r",
                    item_id,
                    value,
                )

        response["Alarm"] = self.alarm
        response["Bypass"] = self.bypass
        if self.status == 2:
            response["Top Damper"] = "MaxAir"
        return response, False

    def get_data(self) -> dict[str, str | float] | None:
        """Fetch status and readings; failures return None rather than aborting HA."""
        try:
            payload = self._fetch_authenticated_data()
            if payload is None:
                return None

            response, status_changed = self._parse_payload(payload)
            if not response:
                return None

            if status_changed:
                # Transition replies contain only screen labels; fetch once using
                # the new message ID so this poll returns the current screen.
                payload = self._fetch_authenticated_data()
                if payload is None:
                    return response
                refreshed, _ = self._parse_payload(payload)
                if refreshed:
                    response.update(refreshed)

            reading_keys = ("Temperature", "o2", "Top Damper", "Bot Damper")
            missing_readings = [key for key in reading_keys if key not in response]
            _LOGGER.debug(
                "Heatmaster poll result: status=%s keys=%s missing=%s",
                response.get("Status"),
                sorted(response),
                missing_readings,
            )
            has_numeric_reading = any(
                isinstance(response.get(key), (int, float)) for key in reading_keys
            )
            has_cold_start_marker = (
                self.status == 2 and response.get("Top Damper") == "MaxAir"
            )
            if not has_numeric_reading and not has_cold_start_marker:
                # Empty numeric fields can be transient; MaxAir itself is a
                # valid Cold Start indication and should not trigger a retry.
                _LOGGER.warning("Heatmaster returned no numeric readings; retrying once")
                time.sleep(self._READING_RETRY_DELAY)
                payload = self._fetch_authenticated_data()
                if payload is not None:
                    retried, status_changed = self._parse_payload(payload)
                    if status_changed:
                        payload = self._fetch_authenticated_data()
                        if payload is not None:
                            refreshed, _ = self._parse_payload(payload)
                            retried.update(refreshed)
                    if retried:
                        response.update(retried)

            _LOGGER.debug("Polled Heatmaster data: %s", response)
            return response
        except requests.exceptions.RequestException as err:
            _LOGGER.warning("Unable to fetch Heatmaster at %s: %s", self.ip_address, err)
            return None