"""HTTP client for the Heatmaster LOGO! 8 AJAX interface."""
from __future__ import annotations

import binascii
import logging
import re
import time
from xml.dom.minidom import Element, parseString
from xml.parsers.expat import ExpatError

import requests

_LOGGER = logging.getLogger(__name__)


class HeatmasterAjax:
    """Communicate with the Heatmaster LOGO! 8 controller over HTTP."""

    # Message-ID guesses used only until the controller reports its real current
    # message ID (<msg id=...>); the reported ID always wins. On this controller
    # Cold Start is message 21, not 14.
    _STATUS_MESSAGE_IDS = {0: 0, 1: 1, 2: 14}
    _STATUS_LABELS = {0: "Heating", 1: "Idle", 2: "Cold Start"}
    _RETRY_DELAYS = (1, 2)
    # Recover from brief controller-side socket resets without failing an HA poll.
    _REQUEST_RETRY_DELAYS = (1,)
    _REQUEST_TIMEOUT = (3, 5)
    # After the displayed message changes, LOGO! serves it in stages across
    # repeated requests for the same ID: text rows 0-2 (type='s'), text rows 3-5,
    # value positions (sometimes twice), then values. Its own web page makes the
    # same follow-up requests; once values flow, every request returns them.
    _FRAME_REQUEST_DELAY = 0.5
    # Bypass and alarm are notice screens (bypass: message 3, "* BY-PASS *" /
    # "DOOR IS" / "OPEN"; alarm: message 9, "*ALARM*" / "BY-PASS OPEN" /
    # "OVER-TIME" / "SHUT-DOWN"). The controller always serves whichever screen
    # it is showing, whatever ID is requested.
    # With the bypass open the screens swap on a fixed ~6 s cycle (about 3 s
    # each). HA polls every 30 s, a multiple of that cycle, so a poll that
    # stopped at the first readings would always land on the same screen. Each
    # poll therefore watches one full cycle before it finishes.
    _CYCLE_WATCH_SECONDS = 7
    _MAX_POLL_REQUESTS = 16
    # A notice stays On until it has not been seen for longer than one poll
    # interval, so a single missed cycle does not flip it Off.
    _NOTICE_HOLD_SECONDS = 45
    # While the dampers open on a timer between burns, the operating screen
    # alternates with message 8: "TIMER CYCLE" / "OFF IN" / countdown. LOGO!
    # shows the countdown in its own time format: "02:53m" is minutes:seconds,
    # "01:30h" hours:minutes and "12:50s" seconds:hundredths.
    _COUNTDOWN_FORMAT = re.compile(r"(\d+):(\d+)\s*([hms])", re.IGNORECASE)
    _COUNTDOWN_UNIT_SECONDS = {"h": (3600, 60), "m": (60, 1), "s": (1, 0.01)}
    # Readings are matched to the text on their display row, because the value
    # index differs per screen (in Cold Start value 2 is on the "Bot Air %" row).
    _ROW_LABEL_KEYS = (
        ("water", "Temperature"),
        ("oxygen", "o2"),
        ("top air", "Top Damper"),
        ("bot air", "Bot Damper"),
    )
    # Fallback when a value's row is known but that row's text was not delivered
    # (the controller sometimes skips the frame with text rows 3-5). Matches the
    # observed screen layout: Water row 2, Oxygen 3, Top Air 4, Bot Air 5.
    _DEFAULT_KEY_BY_ROW = {
        2: "Temperature",
        3: "o2",
        4: "Top Damper",
        5: "Bot Damper",
    }
    # Last resort when the value positions haven't been received either.
    _DEFAULT_KEY_BY_ID = {
        "0": "Temperature",
        "1": "o2",
        "2": "Top Damper",
        "3": "Bot Damper",
    }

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
        self.alarm_message = "None"
        # time.monotonic() of the last frame showing each notice screen.
        self._bypass_seen_at: float | None = None
        self._alarm_seen_at: float | None = None
        # What the current message shows. Only its first frame carries the text,
        # so these persist across the message's later (text-less) frames.
        self._screen_shows_bypass = False
        self._screen_shows_alarm = False
        self._screen_shows_timer = False
        self.timer_cycle = "Off"
        self.timer_remaining = 0
        self._timer_seen_at: float | None = None
        # time.monotonic() at which the last countdown reaches zero.
        self._timer_ends_at: float | None = None
        self.auth_cookie: dict[str, str] | None = None
        # Current message as reported by the controller, and its layout so far:
        # display row -> text, and value id -> display row.
        self._message_id: int | None = None
        self._row_text: dict[int, str] = {}
        self._param_row: dict[str, int] = {}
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

    @property
    def _on_notice_screen(self) -> bool:
        """True while the current message is a bypass or alarm notice screen."""
        return self._screen_shows_bypass or self._screen_shows_alarm

    def _set_status(self, row_text: dict[int, str]) -> bool:
        """Update primary status and note whether this is a notice screen."""
        # row_text is the whole screen gathered so far, because the controller
        # delivers its text rows across more than one frame. Notice screens never
        # change the operating status, which picks the next screen to request.
        previous_status = self.status
        status_label = row_text.get(1, "")
        texts = [value for _, value in sorted(row_text.items()) if value]
        self._screen_shows_bypass = any(
            "BYPASS" in value.upper() or "BY-PASS" in value.upper() for value in texts
        )
        self._screen_shows_alarm = "ALARM" in status_label.upper()
        self._screen_shows_timer = "TIMER CYCLE" in status_label.upper()
        if self._screen_shows_alarm:
            # The alarm reason is the screen's other text rows, for example
            # "BY-PASS OPEN, OVER-TIME, SHUT-DOWN".
            reason = [value for value in texts if "ALARM" not in value.upper()]
            self.alarm_message = ", ".join(reason) or "Alarm"

        if "Heating" in status_label:
            self.status = 0
        elif "Idle" in status_label:
            self.status = 1
        elif "Cold" in status_label:
            self.status = 2
        elif (
            status_label
            and not self._on_notice_screen
            and not self._screen_shows_timer
        ):
            _LOGGER.warning("Unrecognized Heatmaster status label: %r", status_label)

        if self.status != previous_status:
            _LOGGER.info("Heatmaster status changed to %s", self._STATUS_LABELS[self.status])
        return self.status != previous_status

    def _refresh_notices(self) -> None:
        """Hold bypass/alarm On while their screens keep appearing."""
        # Called for every frame: a steady alarm screen sends its text only once,
        # so each later frame of the same notice message also counts as seen.
        now = time.monotonic()
        if self._screen_shows_alarm:
            self._alarm_seen_at = now
        if self._screen_shows_bypass:
            self._bypass_seen_at = now

        previous_alarm, previous_bypass = self.alarm, self.bypass
        self.alarm = "On" if self._notice_active(self._alarm_seen_at, now) else "Off"
        self.bypass = "On" if self._notice_active(self._bypass_seen_at, now) else "Off"
        if self.alarm == "Off":
            self.alarm_message = "None"

        if self.bypass != previous_bypass:
            _LOGGER.info("Heatmaster bypass is now %s", self.bypass)
        if self.alarm != previous_alarm:
            if self.alarm == "On":
                _LOGGER.warning("Heatmaster alarm: %s", self.alarm_message)
            else:
                _LOGGER.info("Heatmaster alarm cleared")

    def _refresh_timer(self, screen_appeared: bool) -> None:
        """Track the timer cycle from its screen and countdown."""
        now = time.monotonic()
        if self._screen_shows_timer:
            self._timer_seen_at = now
            if (
                screen_appeared
                and self._timer_ends_at is not None
                and self._timer_ends_at <= now
            ):
                # The screen is back after its countdown ran out: a new cycle.
                self._timer_ends_at = None

        # The countdown ends the cycle on time; the hold period only covers a
        # cycle whose countdown was never received.
        counting = self._timer_ends_at is None or now < self._timer_ends_at
        previous_timer = self.timer_cycle
        if counting and self._notice_active(self._timer_seen_at, now):
            self.timer_cycle = "On"
            if self._timer_ends_at is not None:
                self.timer_remaining = round(self._timer_ends_at - now)
        else:
            self.timer_cycle = "Off"
            self.timer_remaining = 0
        if self.timer_cycle != previous_timer:
            _LOGGER.info("Heatmaster timer cycle is now %s", self.timer_cycle)

    def _parse_countdown(self, value: str) -> float | None:
        """Convert a LOGO! time value such as "02:53m" to seconds."""
        match = self._COUNTDOWN_FORMAT.fullmatch(value)
        if match is None:
            return None
        major, minor = self._COUNTDOWN_UNIT_SECONDS[match[3].lower()]
        return int(match[1]) * major + int(match[2]) * minor

    def _notice_active(self, seen_at: float | None, now: float) -> bool:
        """Return True if a notice screen was seen within the hold period."""
        return seen_at is not None and now - seen_at < self._NOTICE_HOLD_SECONDS

    def _fetch_raw_data(self) -> str:
        """Fetch one frame of the screen the controller is showing."""
        # LOGO! can reset a connection while still reachable; retry only transient
        # transport failures and let HTTP/protocol errors follow their own paths.
        message_id = (
            self._message_id
            if self._message_id is not None
            else self._STATUS_MESSAGE_IDS[self.status]
        )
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

    def _key_for_param(self, param_id: str) -> str | None:
        """Return the reading name for a value, using the text on its display row."""
        row = self._param_row.get(param_id)
        if row is not None:
            label = self._row_text.get(row, "").lower()
            for fragment, key in self._ROW_LABEL_KEYS:
                if fragment in label:
                    return key
            if label:
                # The layout is known and this row is not a reading we expose.
                return None
            return self._DEFAULT_KEY_BY_ROW.get(row)
        return self._DEFAULT_KEY_BY_ID.get(param_id)

    def _parse_payload(self, payload: str) -> tuple[dict[str, str | float], bool]:
        """Parse one frame; return (fields, True if the frame carried readings)."""
        # A frame may hold only text rows or only value positions, because the
        # controller delivers a new screen in stages; only frames with values
        # count as readings.
        if not payload or not payload.strip():
            _LOGGER.warning("Heatmaster returned an empty AJAX response")
            return {}, False
        try:
            document = parseString(payload)
        except (ExpatError, TypeError, ValueError) as err:
            _LOGGER.warning("Heatmaster returned malformed XML: %s", err)
            return {}, False

        root = document.documentElement
        try:
            reported_id = int(root.getAttribute("id"))
        except ValueError:
            reported_id = -1
        if reported_id >= 0 and reported_id != self._message_id:
            # A different screen: the previous screen's layout no longer applies.
            _LOGGER.debug(
                "Heatmaster message id changed: %s -> %s", self._message_id, reported_id
            )
            self._message_id = reported_id
            self._row_text = {}
            self._param_row = {}
            self._screen_shows_bypass = False
            self._screen_shows_alarm = False
            self._screen_shows_timer = False

        status_changed = False
        text_rows = document.getElementsByTagName("t")
        for item in text_rows:
            try:
                self._row_text[int(item.getAttribute("id"))] = item.getAttribute("v").strip()
            except ValueError:
                continue
        if text_rows:
            previous_status = self.status
            status_changed = self._set_status(self._row_text)
            _LOGGER.debug(
                "Heatmaster screen text: rows=%s old_status=%s new_status=%s changed=%s",
                self._row_text,
                self._STATUS_LABELS[previous_status],
                self._STATUS_LABELS[self.status],
                status_changed,
            )

        response: dict[str, str | float] = {"Status": self._STATUS_LABELS[self.status]}
        has_values = False
        raw_readings: dict[str, str] = {}
        for item in document.getElementsByTagName("p"):
            param_id = item.getAttribute("id")
            if item.hasAttribute("y"):
                try:
                    self._param_row[param_id] = int(item.getAttribute("y"))
                except ValueError:
                    pass
            if not item.hasAttribute("v"):
                continue
            value = item.getAttribute("v").strip()
            raw_readings[param_id] = value
            if self._screen_shows_timer:
                # The countdown sits on the row used for Oxygen on the operating
                # screen, and is not a boiler reading.
                remaining = self._parse_countdown(value)
                if remaining is None:
                    _LOGGER.debug("Unrecognized Heatmaster countdown %r", value)
                else:
                    self._timer_ends_at = time.monotonic() + remaining
                continue
            has_values = True
            key = self._key_for_param(param_id)
            # Omit unavailable values rather than exposing a misleading numeric state.
            if key is None or not value or value.lower() == "n":
                continue
            try:
                response[key] = float(value)
            except ValueError:
                _LOGGER.warning(
                    "Ignoring non-numeric Heatmaster p id=%s value %r", param_id, value
                )
        if raw_readings:
            _LOGGER.debug(
                "Heatmaster readings: status=%s raw_by_id=%s rows_by_id=%s",
                self._STATUS_LABELS[self.status],
                raw_readings,
                self._param_row,
            )

        self._refresh_notices()
        response["Alarm"] = self.alarm
        response["Alarm Message"] = self.alarm_message
        response["Bypass"] = self.bypass
        self._refresh_timer(screen_appeared=bool(text_rows))
        response["Timer Cycle"] = self.timer_cycle
        response["Timer Remaining"] = self.timer_remaining
        if self.status == 2:
            # Owner confirmed the top damper reads MaxAir during Cold Start; the
            # controller shows it as text ("Top Air % MaxAir"), not a value.
            response["Top Damper"] = "MaxAir"
        if status_changed:
            _LOGGER.debug("Heatmaster status changed in this frame")
        return response, has_values

    def get_data(self) -> dict[str, str | float] | None:
        """Fetch status and readings; failures return None rather than aborting HA."""
        try:
            response: dict[str, str | float] = {}
            has_values = False
            saw_notice = False
            saw_timer = False
            started = time.monotonic()
            for attempt in range(self._MAX_POLL_REQUESTS):
                if attempt:
                    time.sleep(self._FRAME_REQUEST_DELAY)
                payload = self._fetch_authenticated_data()
                if payload is None:
                    break
                frame, frame_has_values = self._parse_payload(payload)
                response.update(frame)
                has_values = has_values or frame_has_values
                saw_notice = saw_notice or self._on_notice_screen
                # The timer screen does not end the poll early, because the
                # bypass can be opened while a timer cycle is running.
                saw_timer = saw_timer or self._screen_shows_timer
                if has_values and saw_notice:
                    break
                if time.monotonic() - started >= self._CYCLE_WATCH_SECONDS and (
                    has_values or saw_notice or saw_timer
                ):
                    # One full cycle seen; waiting longer shows nothing new.
                    break

            if not response:
                return None
            if not has_values and not saw_notice and not saw_timer:
                # Status text alone is still worth publishing; sensors without a
                # reading keep their last value until values arrive. Notice
                # screens (bypass, alarm) and the timer screen never carry readings.
                _LOGGER.warning(
                    "Heatmaster sent no readings after %s requests (message %s)",
                    attempt + 1,
                    self._message_id,
                )

            reading_keys = ("Temperature", "o2", "Top Damper", "Bot Damper")
            _LOGGER.debug(
                "Heatmaster poll result: status=%s message=%s keys=%s missing=%s",
                response.get("Status"),
                self._message_id,
                sorted(response),
                [key for key in reading_keys if key not in response],
            )
            return response
        except requests.exceptions.RequestException as err:
            _LOGGER.warning("Unable to fetch Heatmaster at %s: %s", self.ip_address, err)
            return None
