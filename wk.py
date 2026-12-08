# -*- coding: utf-8 -*-
from version import __version__
# Woordklok — single HARDWARE key drives all wiring and grid decisions
# 8.21 Use open-meteo, debug logging only
# 8.22 Display Raspberry Pi hardware model in web interface
# 8.23 Auto-dark: switch to dark effect below configurable lux threshold, no changes in this file
# 8.24 Weather on webpage, no changes in this file
# 8.25 Auto-dark hysteresis: two-band threshold prevents rapid on/off flipping
# 8.26 Sensor logging: optional CSV lux log to /home/pi, once per minute
# 8.27 open-meteo "models":             "knmi_harmonie_arome_netherlands",
# 8.28 icon_d2 :German 2km
# 8.29 Weather fallback system
# 8.30 Precipitation from Buienradar radar nowcast (falls back to Open-Meteo models)
# 8.31 Buienradar is now the single primary weather source (station temp/wind + radar precip); Open-Meteo only as fallback
# 8.32 Weather 1.2: Drops now gray when background is blue (temperatures below 0)
# 8.40 Weather thread sleeps (no provider polling) unless a weather effect is the active display.
#      Resumes automatically on switching back; fetches immediately if data is older than the update interval.
# 8.41 Weather 1.21: freeze to change dropcolor
import json
import tomllib
import logging
import time
import os
import threading
import random
import bisect
from rpi_ws281x import PixelStrip, Color
from flask import Flask, request, render_template, jsonify, send_file
from lux_client import get_lux
from effects import discover_effects
from wiring import Wiring

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")

app = Flask(__name__, template_folder='templates_plugin')

# ---------------------------------------------------------------------------
# Hardware profiles — single source of truth
#
# config_loc.toml sets:  hardware = "11x10V" | "11x10H" | "16x16V"
#
# Everything else (wiring name, LED count) is derived here.
# ---------------------------------------------------------------------------
_HARDWARE_PROFILES = {
    "11x10V": {"wiring": "vertical",   "led_count": 114},
    "11x10H": {"wiring": "horizontal", "led_count": 114},
    "16x16V": {"wiring": "matrix16",   "led_count": 256},
    "16x16":  {"wiring": "matrix16",   "led_count": 256},  # legacy alias
}
_HARDWARE_DEFAULT = "11x10V"


class LanguageSettings:
    def __init__(self, config, language):
        self.config   = config
        self.language = language
        self.load_language_settings()

    def load_language_settings(self):
        self.it_is           = self.config["IT_IS"].get(self.language, {})
        self.minute_blocks   = self.config["MINUTE_BLOCKS"].get(self.language, {})
        self.words           = self.config["WORDS"].get(self.language, {})
        self.min_block_check = self.config["MIN_BLOCK_CHECK"].get(self.language, {})
        self.hour_words      = self.config["HOUR_WORDS"].get(self.language, {})

    def update_language(self, new_language):
        if new_language in ["NL", "EN"]:
            self.language = new_language
            self.load_language_settings()
            return True
        return False


class WordClock:
    def __init__(self, config):
        self.version   = __version__
        self.purist    = config["PURIST"]
        self.woordklok = config["WOORDKLOK"]

        # ----------------------------------------------------------------
        # Resolve hardware profile from HARDWARE key.
        # ----------------------------------------------------------------
        hardware = config.get("HARDWARE", _HARDWARE_DEFAULT)

        if hardware not in _HARDWARE_PROFILES:
            logging.warning(
                f"Unknown HARDWARE '{hardware}', falling back to '{_HARDWARE_DEFAULT}'. "
                f"Valid values: {[k for k in _HARDWARE_PROFILES if k != '16x16']}"
            )
            hardware = _HARDWARE_DEFAULT

        if hardware == "16x16":
            logging.warning(
                "HARDWARE='16x16' is a legacy key — please update config_loc.toml "
                "to HARDWARE='16x16V'. Continuing with 16x16V settings."
            )
            hardware = "16x16V"

        profile        = _HARDWARE_PROFILES[hardware]
        self.hardware  = hardware
        wiring_name    = profile["wiring"]
        self.led_count = profile["led_count"]
        self.wiring    = Wiring(wiring_name)

        # Word grid is always 11x10
        self.clock_columns = 11
        self.clock_rows    = 10
        self.columns       = self.clock_columns
        self.rows          = self.clock_rows

        # Physical panel dimensions (used by effects)
        self.panel_columns, self.panel_rows = self.wiring.panel_dims

        # Minute dots: 1-based physical indices from config_loc.toml.
        # Dot order MD1->MD4 matches functional spec (MD1 lights first).
        # The user controls order by arranging MD1..MD4 in config_loc.toml.
        self.dot_order         = ["MD1", "MD2", "MD3", "MD4"]
        self.current_dot_index = 0
        minute_dots_all        = config.get("MINUTE_DOTS", {})
        self.minute_dots       = minute_dots_all.get(hardware, {})
        if not self.minute_dots:
            logging.warning(
                f"No MINUTE_DOTS entry for hardware '{hardware}' in config — dots disabled."
            )

        self.effect_full_panel            = config["EFFECT_FULL_PANEL"]
        self.light_interval               = config["LIGHT_INTERVAL"]
        self.language_settings            = LanguageSettings(config, config["LANGUAGE"])
        self.led_pin                      = config.get("LED_PIN", 18)
        self.led_freq_hz                  = 800000
        self.led_dma                      = 10
        self.led_channel                  = 0
        self.def_brightness               = config["DEF_BRIGHTNESS"]
        self.background_brightness_factor = config["BG_BRIGHTNESS_FACTOR"]
        self.last_brightness              = float(config["DEF_BRIGHTNESS"])
        self.background_color             = config["BACKGROUND_COLOR"]
        self.letter_active_color          = config["LETTER_ACTIVE_COLOR"]
        self.dot_active_color             = config["DOT_ACTIVE_COLOR"]
        self.dot_inactive_color           = config["DOT_INACTIVE_COLOR"]
        self.dot_dark_color               = config["DOT_DARK_COLOR"]
        self.default_effect               = config["DEFAULT_EFFECT"]
        self.rand_color                   = config["RAND_COLOR"]
        self.light_sensor_type            = config.get("SENSOR", "none")
        self.weather_enabled              = config["WEATHER_ENABLED"]
        self.weather_location             = config.get("WEATHER_LOCATION", "none")
        self.weather_lat                  = float(config.get("WEATHER_LAT", 5))
        self.weather_lon                  = float(config.get("WEATHER_LON", 5))
        self.weather_update_interval      = config.get("WEATHER_UPDATE_INTERVAL", 120)

        self.lux             = -1.0
        self.smoothing_alpha = 0.20
        self._smoothed_lux   = -1.0

        self.sensor_scale = config["SENSOR_SCALE"]
        lut = config["LUT"]
        if len(lut) < 2:
            logging.error("LUT must have at least 2 entries — check config_loc.toml")
            exit(1)
        self.lut_in  = [row[0] for row in lut]
        self.lut_out = [row[1] for row in lut]

        self.temperature    = 28
        self.precipitation  = 5
        self.wind_speed     = 5
        self.wind_direction = 270

        # Which source actually produced the last temp/wind reading and the
        # last precipitation reading, plus when weather was last refreshed
        # successfully. Surfaced on the web UI so it's visible when the
        # clock has fallen back to a less-local model or stale data.
        self.weather_model_used  = None
        self.precipitation_source = None
        self.weather_updated_at  = None

        # ----------------------------------------------------------------
        # Weather polling gate (8.40).
        #
        # The weather thread only polls the providers while a weather effect
        # is the active display. Otherwise it blocks on a Condition (zero
        # CPU, zero network).
        #
        # Which effects count as "weather effects":
        #   * optional config_loc.toml key  weather_effect_ids = ["weather", ...]
        #     (exact effect ids; overrides the detection below), or
        #   * an effect class/instance with attribute  uses_weather = True, or
        #   * any effect id containing the text "weather" (default).
        #
        # weather_paused is True while polling is suspended (for the web UI:
        # the displayed weather values are then not live).
        # ----------------------------------------------------------------
        self.weather_effect_ids = config.get("WEATHER_EFFECT_IDS", None)
        self._weather_cond      = threading.Condition()
        self._weather_active    = False
        self.weather_paused     = True

        # ----------------------------------------------------------------
        # Auto-dark: switch to 'dark' effect when lux drops below threshold,
        # restore when it recovers above threshold.
        #
        # Hysteresis prevents rapid on/off flipping near the boundary:
        #   dark turns ON  when lux < (threshold - hysteresis)
        #   dark turns OFF when lux >= (threshold + hysteresis)
        #   in the dead-band between those two levels, state is held.
        #
        # config_loc.toml keys (all optional):
        #   auto_dark_enabled    = true
        #   auto_dark_threshold  = 0.45   # lux midpoint
        #   auto_dark_hysteresis = 0.10   # half-band either side
        # ----------------------------------------------------------------
        self.auto_dark_enabled    = config.get("AUTO_DARK_ENABLED", False)
        self.auto_dark_threshold  = float(config.get("AUTO_DARK_THRESHOLD", 2.0))
        self.auto_dark_hysteresis = float(config.get("AUTO_DARK_HYSTERESIS", 0.10))
        self._auto_dark_active    = False   # True while we have auto-switched to dark
        self._pre_dark_effect     = None    # effect to restore when lux recovers

        # ----------------------------------------------------------------
        # Sensor logging: append a CSV line (timestamp, lux, brightness,
        # auto_dark_state) to a file once per minute, for low-light analysis.
        #
        # config_loc.toml keys (all optional):
        #   sensor_log_enabled = true
        #   sensor_log_path    = "/home/pi/lux_log.csv"   # default
        # ----------------------------------------------------------------
        self.sensor_log_enabled = config.get("SENSOR_LOG_ENABLED", False)
        self.sensor_log_path    = config.get("SENSOR_LOG_PATH", "/home/pi/lux_log.csv")

        logging.info(f"Woordklok    : {self.woordklok}")
        logging.info(f"Version      : {self.version}")
        logging.info(f"Design       : Woosh")
        logging.info(f"Assist       : DeepSeek&Claude")
        logging.info(f"Made by      : GraWoosh Labs")
        logging.info(f"Hardware     : {self.hardware}  (wiring={wiring_name})")
        logging.info(f"Panel        : {self.panel_columns}x{self.panel_rows}")
        logging.info(f"Minute dots  : {self.minute_dots}")
        logging.info(f"Random       : {self.rand_color}")
        logging.info(f"Language     : {self.language_settings.language}")
        logging.info(f"LED_PIN      : {self.led_pin}")
        logging.info(f"Fullpanel    : {self.effect_full_panel}")
        logging.info(f"Light sensor : {self.light_sensor_type}")
        logging.info(f"Smoothing a  : {self.smoothing_alpha}")
        logging.info(f"Lut In       : {self.lut_in}")
        logging.info(f"Lut Out      : {self.lut_out}")
        logging.info(
            f"Auto-dark    : {'enabled' if self.auto_dark_enabled else 'disabled'}"
            f"  ON<{self.auto_dark_threshold - self.auto_dark_hysteresis:.2f}"
            f"  OFF>={self.auto_dark_threshold + self.auto_dark_hysteresis:.2f} lux"
        )
        logging.info(
            f"Sensor log   : {'enabled' if self.sensor_log_enabled else 'disabled'}"
            + (f"  -> {self.sensor_log_path}" if self.sensor_log_enabled else "")
        )

        self.initialize_led()

        if self.light_sensor_type.lower() == "none":
            logging.info("Lux daemon   : sensor=none, fixed brightness = %d", self.def_brightness)
        else:
            initial_lux = get_lux()
            if initial_lux >= 0:
                logging.info(f"Lux daemon   : reachable, initial lux={initial_lux:.2f}")
            else:
                logging.warning("Lux daemon   : not reachable — brightness control disabled")

        if self.weather_enabled:
            # The thread starts blocked; it is released by
            # _update_weather_activity() once a weather effect is active.
            self._weather_thread = threading.Thread(target=self._weather_loop, daemon=True)
            self._weather_thread.start()
            logging.info(f"Weather      : enabled (polls only while a weather effect is active)")
            logging.info(f"Location     : {self.weather_location}")
            logging.info(f"lat, lon     : {self.weather_lat}, {self.weather_lon}")
        else:
            logging.info("Weather      : disabled")

        self.effects = {}
        self.current_effect_id = self.default_effect

        effects_info = discover_effects()
        for effect_id, info in effects_info.items():
            try:
                self.effects[effect_id] = info['class'](self, variant_id=info.get('variant_id'))
            except Exception as e:
                logging.error(f"Failed to load effect {effect_id}: {e}")

        if "DEFAULT_EFFECT" in config:
            self.current_effect_id = config["DEFAULT_EFFECT"]
        elif self.current_effect_id not in self.effects:
            self.current_effect_id = next(iter(self.effects.keys()), "normal")
        logging.info(f"Effect       : {self.current_effect_id}")

        # Release (or keep blocked) the weather thread for the starting effect.
        self._update_weather_activity()

    def initialize_led(self):
        try:
            self.strip = PixelStrip(
                self.led_count, self.led_pin, self.led_freq_hz,
                self.led_dma, False, 100, self.led_channel
            )
            self.strip.begin()
            self.strip.setBrightness(self.def_brightness)
            logging.info("LED strip    : initialized")
        except Exception as e:
            logging.error(f"LED strip init failed: {e}")
            exit(1)

    # ------------------------------------------------------------------
    # Weather polling gate
    # ------------------------------------------------------------------

    def _is_weather_effect(self, effect_id) -> bool:
        """True if the given effect needs live weather data."""
        if self.weather_effect_ids is not None:
            return effect_id in self.weather_effect_ids
        effect = self.effects.get(effect_id)
        if effect is not None and getattr(effect, "uses_weather", False):
            return True
        return "weather" in str(effect_id).lower()

    def _update_weather_activity(self):
        """
        Pause or resume weather polling to match the current effect.
        Cheap and idempotent: safe to call whenever the effect may have
        changed (set_effect, startup, main loop).
        """
        if not self.weather_enabled:
            return
        want = self._is_weather_effect(self.current_effect_id)
        with self._weather_cond:
            if want == self._weather_active:
                return
            self._weather_active = want
            self.weather_paused  = not want
            self._weather_cond.notify_all()
        logging.info(
            f"Weather polling: {'resumed' if want else 'paused'} "
            f"(effect='{self.current_effect_id}')"
        )

    def _wait_until_weather_active(self) -> bool:
        """
        Block (no CPU, no network) until a weather effect is active.
        Returns True if it had to wait (i.e. polling was paused).
        """
        waited = False
        with self._weather_cond:
            while not self._weather_active:
                waited = True
                self._weather_cond.wait()
        return waited

    def _sleep_while_weather_active(self, delay: float) -> bool:
        """
        Sleep up to `delay` seconds, but wake immediately if polling is
        paused. Returns True if the full delay elapsed while still active,
        False if polling was paused in the meantime.
        """
        end = time.monotonic() + delay
        with self._weather_cond:
            while self._weather_active:
                remaining = end - time.monotonic()
                if remaining <= 0:
                    return True
                self._weather_cond.wait(remaining)
            return False

    def _weather_loop(self):
        """
        Poll the weather provider, but only while a weather effect is active.

        - Paused: blocks on a Condition, no provider requests at all.
        - On resume: always refreshes right away (so the weather effect
          starts with fresh data), except that two attempts are never closer
          than RESUME_MIN_GAP seconds, to protect the providers against rapid
          effect switching.
        - First data ever: up to 3 quick retries (5 s apart).
        - Afterwards: exponential backoff on failure, 60s -> 120s -> 240s ...
          capped at BACKOFF_MAX. On success the interval resets to
          weather_update_interval.
        """
        BACKOFF_MAX   = 1800   # 30 minutes maximum between retries
        QUICK_RETRIES = 3
        QUICK_DELAY   = 5
        RESUME_MIN_GAP = 5     # min seconds between two fetch attempts on resume

        interval      = self.weather_update_interval
        target        = interval        # wait between attempts at this moment
        backoff       = interval
        quick_left    = QUICK_RETRIES
        last_attempt  = None            # time.monotonic() of the last fetch attempt
        delay         = None            # None => recompute from last_attempt

        while True:
            # If we were paused (also when the pause hit during a fetch), the
            # old schedule is void: refresh as soon as we are active again.
            if self._wait_until_weather_active():
                delay = None

            if delay is None:
                if last_attempt is None:
                    delay = 0
                else:
                    delay = max(0.0, RESUME_MIN_GAP - (time.monotonic() - last_attempt))

            if delay > 0 and not self._sleep_while_weather_active(delay):
                delay = None     # paused while waiting; recompute on resume
                continue

            if not self._weather_active:
                delay = None
                continue

            success = self._fetch_weather()
            last_attempt = time.monotonic()

            if success:
                backoff    = interval
                target     = interval
                quick_left = 0
            elif self.weather_updated_at is None and quick_left > 0:
                quick_left -= 1
                target      = QUICK_DELAY
                logging.warning(f"Initial weather fetch failed — quick retry in {QUICK_DELAY}s")
            else:
                backoff = min(backoff * 2, BACKOFF_MAX)
                target  = backoff
                logging.warning(f"Weather fetch failed — next retry in {target}s")

            delay = target

    def _fetch_precipitation_buienradar(self):
        """
        Real-time, radar-based precipitation intensity (mm/h) for NL/BE,
        decoded from Buienradar's 5-minute nowcast feed — the same
        underlying radar data Buienalarm and the Buienradar app use for
        "now". Much closer to reality than model-based or station-gauge
        precipitation, since it's derived from actual radar reflectivity
        at your exact coordinates rather than a forecast model or a
        station that may be several km away. Returns None on failure.
        """
        import requests

        url = "https://gpsgadget.buienradar.nl/data/raintext"
        params = {"lat": self.weather_lat, "lon": self.weather_lon}
        try:
            r = requests.get(url, params=params, timeout=10)
            r.raise_for_status()
            lines = r.text.strip().splitlines()
            if not lines:
                raise ValueError("empty raintext response")

            # Each line is "VVV|HH:MM" - one entry per 5 min, out to 2h ahead.
            # The first line (offset 00:00) is "now".
            value_str, _ = lines[0].split("|")
            value = int(value_str)

            if value <= 0:
                return 0.0

            # Buienradar encodes intensity on a logarithmic scale:
            # mm/h = 10 ** ((value - 109) / 32)
            return round(10 ** ((value - 109) / 32), 2)

        except Exception as e:
            logging.warning(f"Buienradar precipitation fetch failed: {e}")
            return None

    def _fetch_weather_buienradar(self) -> bool:
        """
        Primary weather source: a single Buienradar JSON feed for
        temperature/wind (from the nearest of its ~50 KNMI stations) plus
        the radar nowcast for precipitation. One provider, no model
        juggling needed for the common case — Open-Meteo is only used as
        a fallback (see _fetch_weather) if this whole provider is down.
        """
        import requests

        try:
            r = requests.get("https://data.buienradar.nl/2.0/feed/json", timeout=10)
            r.raise_for_status()
            stations = r.json().get("actual", {}).get("stationmeasurements", [])
            if not stations:
                raise ValueError("no station measurements in feed")

            # Nearest station to our fixed coordinates (NL is small enough
            # that plain squared-distance in lat/lon is accurate enough).
            station = min(
                stations,
                key=lambda s: (s.get("lat", 0) - self.weather_lat) ** 2
                            + (s.get("lon", 0) - self.weather_lon) ** 2,
            )

            temperature    = station.get("temperature")
            wind_speed     = station.get("windspeed")             # m/s
            wind_direction = station.get("winddirectiondegrees")  # degrees
            if temperature is None or wind_speed is None or wind_direction is None:
                raise ValueError(f"incomplete data from station {station.get('stationname')}")

            self.temperature    = float(temperature)
            self.wind_speed     = float(wind_speed)
            self.wind_direction = float(wind_direction)

            label = f"buienradar:{station.get('stationname', '?')}"
            self.weather_model_used = label
            self.weather_updated_at = time.time()

            # Precipitation: prefer the radar nowcast at our exact coords
            # over this station's own (possibly distant) rain gauge.
            radar_precip = self._fetch_precipitation_buienradar()
            if radar_precip is not None:
                self.precipitation = radar_precip
                self.precipitation_source = "buienradar_radar"
            else:
                self.precipitation = float(station.get("precipitation", self.precipitation))
                self.precipitation_source = label

            logging.debug(
                f"Weather ({label}): T={self.temperature}C "
                f"wind={self.wind_speed}m/s {self.wind_direction} "
                f"prec={self.precipitation}mm/h ({self.precipitation_source})"
            )
            return True

        except Exception as e:
            logging.warning(f"Buienradar weather fetch failed: {e}")
            return False

    def _fetch_weather_openmeteo(self) -> bool:
        """
        Fallback weather source, only used when Buienradar is entirely
        unreachable. Tries a few Open-Meteo models in order, most local
        first, ending with no "models" param (Open-Meteo's own default).
        """
        import requests

        URL = "https://api.open-meteo.com/v1/forecast"
        MODEL_FALLBACKS = [
            "knmi_harmonie_arome_netherlands",
            "icon_d2",
            "icon_eu",
            None,
        ]

        base_params = {
            "latitude":        self.weather_lat,
            "longitude":       self.weather_lon,
            "current":         "temperature_2m,precipitation,wind_speed_10m,wind_direction_10m",
            "wind_speed_unit": "ms",
            "timezone":        "auto",
        }

        for model in MODEL_FALLBACKS:
            # Stop hammering fallback models if the user switched away
            # from the weather display while we were walking the chain.
            if not self._weather_active:
                return False

            params = dict(base_params)
            if model:
                params["models"] = model
            label = f"open-meteo:{model or 'default'}"
            try:
                r = requests.get(URL, params=params, timeout=10)
                r.raise_for_status()
                current = r.json().get("current", {})

                # Some models only omit certain fields rather than the whole
                # request failing - treat a response with no usable fields as
                # a miss too, so we still fall through.
                if not current:
                    raise ValueError("empty 'current' block in response")

                self.temperature    = float(current.get("temperature_2m",     self.temperature))
                self.precipitation  = float(current.get("precipitation",      self.precipitation))
                self.wind_speed     = float(current.get("wind_speed_10m",     self.wind_speed))
                self.wind_direction = float(current.get("wind_direction_10m", self.wind_direction))

                self.weather_model_used  = label
                self.precipitation_source = label
                self.weather_updated_at  = time.time()

                logging.debug(
                    f"Weather ({label}): T={self.temperature}C "
                    f"wind={self.wind_speed}m/s {self.wind_direction} "
                    f"prec={self.precipitation}mm/h"
                )
                return True

            except Exception as e:
                logging.warning(f"Weather model {label} failed: {e}")
                continue  # try next model in the list

        return False

    def _fetch_weather(self) -> bool:
        """
        Buienradar is the primary source for everything (temp/wind from
        the nearest station, precipitation from the radar nowcast).
        Open-Meteo's model chain only runs if Buienradar fails outright,
        so the clock still gets a full, if less local, reading rather
        than keeping stale data on screen.
        """
        if self._fetch_weather_buienradar():
            return True

        logging.warning("Buienradar unavailable — falling back to Open-Meteo")
        if self._fetch_weather_openmeteo():
            return True

        logging.error("Weather update failed: Buienradar and Open-Meteo both unavailable")
        return False

    def update_brightness(self, raw_lux: float):
        try:
            lux = raw_lux * self.sensor_scale
            lux = max(self.lut_in[0], min(lux, self.lut_in[-1]))
            idx = bisect.bisect_right(self.lut_in, lux) - 1
            idx = max(0, min(idx, len(self.lut_in) - 2))
            x0, x1 = self.lut_in[idx],  self.lut_in[idx + 1]
            y0, y1 = self.lut_out[idx], self.lut_out[idx + 1]
            target = y1 if x1 == x0 or lux >= x1 else y0 + (y1-y0)*(lux-x0)/(x1-x0)
            self.last_brightness = target
            self.strip.setBrightness(int(self.last_brightness))
        except Exception as e:
            logging.error(f"Failed to update brightness: {e}")

    def check_auto_dark(self):
        """
        Switch to the 'dark' effect when lux drops clearly below threshold,
        and restore the previous effect when lux recovers clearly above it.
        A hysteresis dead-band prevents rapid on/off flipping near the boundary:

            dark ON  when lux < (threshold - hysteresis)
            dark OFF when lux >= (threshold + hysteresis)
            dead-band in between: hold current state unchanged

        No-op when auto_dark_enabled is False or the 'dark' effect is not loaded.
        """
        if not self.auto_dark_enabled or "dark" not in self.effects:
            return
        if self.lux < 0:
            return   # sensor unavailable — hold current state

        on_threshold  = self.auto_dark_threshold - self.auto_dark_hysteresis
        off_threshold = self.auto_dark_threshold + self.auto_dark_hysteresis

        if not self._auto_dark_active and self.lux < on_threshold:
            # Lux dropped clearly below the lower band — go dark.
            self._pre_dark_effect  = self.current_effect_id
            self._auto_dark_active = True
            self.set_effect("dark")
            logging.info(
                f"Auto-dark ON  (lux={self.lux:.2f} < {on_threshold:.2f}), "
                f"saved effect='{self._pre_dark_effect}'"
            )
        elif self._auto_dark_active and self.lux >= off_threshold:
            # Lux rose clearly above the upper band — restore.
            self._auto_dark_active = False
            restore = self._pre_dark_effect or self.default_effect
            self.set_effect(restore)
            logging.info(
                f"Auto-dark OFF (lux={self.lux:.2f} >= {off_threshold:.2f}), "
                f"restored effect='{restore}'"
            )
        # else: lux is in the dead-band — do nothing

    def set_background_brightness(self, value):
        self.background_brightness_factor = max(0.0, min(1.0, float(value)))

    def update_language(self, new_language):
        return self.language_settings.update_language(new_language)

    def set_effect(self, effect_id):
        if effect_id in self.effects:
            self.current_effect_id = effect_id
            # Pause/resume weather polling before the first draw, so a
            # weather effect gets its data fetch started right away.
            self._update_weather_activity()
            self.clear_all()
            self.strip.show()
            current_effect = self.effects.get(effect_id)
            if current_effect:
                current_effect.draw()
            logging.info(f"Switched to effect: {effect_id}")
            return True
        return False

    def next_minuteled(self):
        """
        Advance the minute-dot animation by one step.
        Turns off the previous dot, lights the current dot in dot_dark_color,
        then advances the index. Called by EffectDark each tick.
        The dot order (MD1->MD4) is set by the user in config_loc.toml.
        """
        if not self.minute_dots:
            return
        prev_key    = self.dot_order[(self.current_dot_index - 1) % 4]
        current_key = self.dot_order[self.current_dot_index]
        # minute_dots values are 1-based from config; convert to 0-based for strip
        prev_led    = self.minute_dots.get(prev_key, -1) - 1
        current_led = self.minute_dots.get(current_key, -1) - 1
        if prev_led >= 0:
            self.set_led_color(prev_led, (0, 0, 0))
        if current_led >= 0:
            self.set_led_color(current_led, self.dot_dark_color)
        self.current_dot_index = (self.current_dot_index + 1) % 4

    def set_led_color(self, led_index, color):
        """Set a single LED by 0-based physical index."""
        if 0 <= led_index < self.led_count:
            self.strip.setPixelColor(led_index, Color(color[0], color[1], color[2]))

    def map_grid_to_led(self, word_index_1based):
        """
        Convert a 1-based word-index (from config_gen.toml WORDS) to a
        0-based physical LED index via wiring.word_xy().

        word_index_1based: 1..110, left-to-right top-to-bottom (front view).
        Converts to 0-based (x, y) where y=0=top, then calls wiring.word_xy().
        """
        idx = word_index_1based - 1          # 0-based flat index
        x   = idx % self.columns             # 0-based column, 0=left
        y   = idx // self.columns            # 0-based row,    0=top
        return self.wiring.word_xy(x, y)

    def activate_word(self, word):
        """Light all LEDs for a named word using 1-based config indices."""
        if word in self.language_settings.words:
            start, end = self.language_settings.words[word]
            for i in range(start, end + 1):
                led_index = self.map_grid_to_led(i)
                self.set_led_color(led_index, self.letter_active_color)

    def update_clock(self):
        """
        Paint the word LEDs and minute dots for the current time, then
        call strip.show(). Called by effects as their final step.

        On 16x16V the dot LEDs are inside the full panel area — the effect's
        clear_screen() blanks them each frame, so inactive dots are left
        unpainted (the effect colour shows through). On 11x10 hardware dots
        are outside the panel and inactive ones are explicitly blanked.
        """
        now     = time.localtime()
        hours   = now.tm_hour % 12 or 12
        minutes = now.tm_min

        # --- Minute dots ---
        minute_remainder  = minutes % 5
        dots_inside_panel = self.effect_full_panel and \
                            self.wiring.panel_dims != (self.clock_columns, self.clock_rows)
        for i, dot_key in enumerate(self.dot_order):
            led = self.minute_dots.get(dot_key, -1) - 1
            if led < 0:
                continue
            active = minute_remainder >= i + 1
            if active:
                self.set_led_color(led, self.dot_active_color)
            elif not dots_inside_panel:
                self.set_led_color(led, self.dot_inactive_color)

        # --- Words ---
        minute_block   = minutes // 5
        adjusted_hours = hours

        if not self.purist:
            for word in self.language_settings.it_is:
                self.activate_word(word)

        if minute_block >= self.language_settings.min_block_check:
            adjusted_hours = (hours % 12) + 1
            if adjusted_hours == 13:
                adjusted_hours = 1

        if str(minute_block) in self.language_settings.minute_blocks:
            for word in self.language_settings.minute_blocks[str(minute_block)]:
                self.activate_word(word)
            self.activate_word(self.language_settings.hour_words[adjusted_hours - 1])

        self.strip.show()

    def set_random_led(self, tint):
        if self.effect_full_panel:
            self.set_led_color(random.randint(0, self.led_count - 1),
                               self.random_color(tint))
        else:
            self.setcolor_x_y(random.randint(0, self.columns - 1),
                               random.randint(0, self.rows - 1),
                               self.random_color(tint))

    def clear_all(self):
        """
        Wipe every LED on the strip to background_color.
        Used when switching effects to guarantee no residual pixels remain.
        Effects use setcolor_x_y() / clear_screen() in base_effect instead.
        """
        for i in range(self.led_count):
            self.set_led_color(i, self.background_color)

    def setcolor_x_y(self, x, y, color):
        """
        Set one LED by effect coordinate.

        Effect convention (matches all existing effects):
            x = 0 = RIGHT side of clock face (front view)
            x increases leftward
            y = 0 = TOP row, y increases downward

        wiring.py convention (matches spec, front-view):
            x = 0 = LEFT side
            x increases rightward

        The x-flip here bridges the two: wiring_x = (cols - 1 - x).
        This keeps all effects working unchanged while wiring.py
        remains correct per spec.

        effect_full_panel=True:  full panel (e.g. 16x16) via wiring.panel_xy()
        effect_full_panel=False: word grid area (11x10)   via wiring.word_xy()
        """
        if self.effect_full_panel:
            cols, rows = self.wiring.panel_dims
            if x < 0 or x >= cols or y < 0 or y >= rows:
                return
            self.set_led_color(self.wiring.panel_xy(cols - 1 - x, y), color)
        else:
            if x < 0 or x >= self.clock_columns or y < 0 or y >= self.clock_rows:
                return
            self.set_led_color(self.wiring.word_xy(self.clock_columns - 1 - x, y), color)


# ---------------------------------------------------------------------------
# Config loading
# ---------------------------------------------------------------------------

def _toml_to_config(raw: dict) -> dict:
    """
    Flatten a parsed config_loc.toml dict into the canonical flat uppercase
    format that WordClock.__init__ expects.

    TOML uses lowercase keys and a [weather] sub-table.
    All top-level keys are uppercased; weather.* sub-keys are promoted
    to flat WEATHER_* keys to match the existing interface.
    """
    weather = raw.pop("weather", {})
    raw["WEATHER_ENABLED"]         = weather.get("enabled",         False)
    raw["WEATHER_LOCATION"]        = weather.get("location",        "none")
    raw["WEATHER_LAT"]             = weather.get("lat",             5.0)
    raw["WEATHER_LON"]             = weather.get("lon",             5.0)
    raw["WEATHER_UPDATE_INTERVAL"] = weather.get("update_interval", 900)
    return {k.upper(): v for k, v in raw.items()}


def load_merged_config():
    script_dir         = '/home/pi/ds'
    user_config_dir    = '/home/pi/.wordclock'
    system_config_path = os.path.join(script_dir, 'config_gen.toml')
    user_config_path   = os.path.join(user_config_dir, 'config_loc.toml')
    try:
        with open(system_config_path, "rb") as f:
            config_gen = tomllib.load(f)
        logging.info(f"Loaded system config from {system_config_path}")
        if os.path.exists(user_config_path):
            with open(user_config_path, "rb") as f:
                config_loc = _toml_to_config(tomllib.load(f))
            logging.info(f"Loaded user config from {user_config_path}")
        else:
            config_loc = {}
            logging.warning(f"No user config at {user_config_path}, using defaults")
        return {**config_gen, **config_loc}
    except FileNotFoundError as e:
        logging.error(f"Required config file not found: {e}")
        return None
    except tomllib.TOMLDecodeError as e:
        logging.error(f"Invalid TOML in config file: {e}")
        return None
    except Exception as e:
        logging.error(f"Unexpected error loading config: {e}")
        return None


# ---------------------------------------------------------------------------
# Sensor log helpers
# ---------------------------------------------------------------------------

_SENSOR_LOG_HEADER = "timestamp,lux,brightness,auto_dark\n"


def _write_sensor_log(path: str, lux: float, brightness: float, auto_dark: bool):
    """
    Append one CSV line to the sensor log.  Creates the file with a header
    row on first use.  Errors are logged but never propagate to the caller.
    """
    try:
        new_file = not os.path.exists(path)
        with open(path, "a") as f:
            if new_file:
                f.write(_SENSOR_LOG_HEADER)
            ts = time.strftime("%Y-%m-%d %H:%M:%S")
            f.write(f"{ts},{lux:.4f},{brightness:.1f},{int(auto_dark)}\n")
    except Exception as e:
        logging.error(f"Sensor log write failed: {e}")


# ---------------------------------------------------------------------------
# Bootstrap
# ---------------------------------------------------------------------------

config     = load_merged_config()
word_clock = WordClock(config)

import web_routes
web_routes.init_routes(word_clock, app)


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------

def run_clock():
    frame_delay      = 0.01
    last_lux_time    = 0.0   # force an immediate read on first frame
    last_log_time    = 0.0   # force an immediate log entry on first valid lux
    LOG_INTERVAL     = 60.0  # seconds between sensor log entries
    sensor_active    = word_clock.light_sensor_type.lower() != "none"
    last_effect_seen = word_clock.current_effect_id
    try:
        while True:
            now = time.time()

            # Poll lux only when a sensor is configured.
            # When sensor="none", brightness stays fixed at def_brightness.
            if sensor_active and now - last_lux_time >= word_clock.light_interval:
                lux = get_lux()
                word_clock.lux = lux
                last_lux_time  = now
                if lux >= 0:
                    word_clock.update_brightness(lux)
                    word_clock.check_auto_dark()

                    # Write one CSV line per minute when sensor logging is on.
                    if word_clock.sensor_log_enabled and now - last_log_time >= LOG_INTERVAL:
                        _write_sensor_log(
                            word_clock.sensor_log_path,
                            lux,
                            word_clock.last_brightness,
                            word_clock._auto_dark_active,
                        )
                        last_log_time = now

            # Safety net: if something (e.g. a web route) changed
            # current_effect_id directly instead of via set_effect(),
            # keep the weather polling gate in sync.
            if word_clock.current_effect_id != last_effect_seen:
                last_effect_seen = word_clock.current_effect_id
                word_clock._update_weather_activity()

            current_effect = word_clock.effects.get(word_clock.current_effect_id)
            if current_effect:
                current_effect.draw()
            time.sleep(frame_delay)
    except KeyboardInterrupt:
        logging.info("Exiting...")
    finally:
        word_clock.clear_all()
        word_clock.strip.show()


if __name__ == "__main__":
    logging.getLogger('werkzeug').setLevel(logging.ERROR)
    from threading import Thread
    flask_thread = Thread(target=lambda: app.run(host="0.0.0.0", port=8080))
    flask_thread.daemon = True
    flask_thread.start()
    run_clock()
