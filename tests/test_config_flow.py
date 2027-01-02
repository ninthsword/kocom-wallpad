"""Run config-flow regressions with real HA in a fresh process, without shims."""

from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path


class ConfigFlowSubprocessTests(unittest.TestCase):
    def test_translation_and_icon_schema(self):
        import json
        import re

        root = Path(__file__).resolve().parents[1] / "custom_components" / "kocom_wallpad"
        en, ko = (json.loads((root / "translations" / f"{lang}.json").read_text()) for lang in ("en", "ko"))
        self.assertNotRegex(json.dumps(en, ensure_ascii=False), "[가-힣]")
        self.assertNotIn("single_instance_allowed", en["config"]["abort"])
        self.assertNotIn("cannot_connect", en["config"]["error"])

        def compare(left, right):
            if isinstance(left, str):
                self.assertIsInstance(right, str)
                return
            self.assertEqual(left.keys(), right.keys())
            for key, value in left.items():
                if key == "state":
                    self.assertTrue(all(re.fullmatch(r"[a-z0-9_-]+", state) for state in value))
                compare(value, right[key])

        compare(en, ko)
        icons = json.loads((root / "icons.json").read_text())["entity"]
        for platform, entities in icons.items():
            for key, icon in entities.items():
                translation = en["entity"][platform][key]
                self.assertTrue(icon["default"].startswith("mdi:"))
                self.assertEqual(set(icon.get("state", {})), set(translation.get("state", {})))

    def test_real_homeassistant_config_flow(self):
        result = subprocess.run(
            [sys.executable, "-B", str(Path(__file__).resolve()), "--real-ha"],
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)


def _run_real_ha_tests():
    # Import the installed dependency only in this child; discovery in the parent
    # may have already installed the protocol tests' narrow module shims.
    import asyncio
    import json
    from tempfile import TemporaryDirectory
    from types import MappingProxyType, SimpleNamespace
    from unittest.mock import AsyncMock, Mock, create_autospec, patch

    from homeassistant import loader
    from homeassistant.config_entries import (
        ConfigEntries,
        ConfigEntry,
        ConfigFlowContext,
    )
    from homeassistant.core import HomeAssistant
    from homeassistant.data_entry_flow import FlowResultType, InvalidData
    from homeassistant.helpers import frame
    from homeassistant.util.hass_dict import HassDict

    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root))
    from custom_components import kocom_wallpad
    from custom_components.kocom_wallpad.config_flow import KocomConfigFlow
    from custom_components.kocom_wallpad.const import (
        CONF_ACK_WAIT,
        CONF_BOILER_DHW,
        CONF_BOILER_HEATING,
        CONF_BOILER_HEATING_STATE,
        CONF_BOILER_POWER,
        CONF_BOILER_TARGET_HOLD,
        CONF_CONVERTER_ID,
        CONF_CUTOFF_RELEASE_AFTER_LIGHT,
        CONF_REPORT_WAIT,
        CONF_VIRTUAL_GASVALVE_CUT_ON,
        CONF_VIRTUAL_GASVALVE_CUT_RELAY,
        CONF_VIRTUAL_GASVALVE_MASTER,
        CONF_WALLPAD_ID,
        DOMAIN,
    )
    from custom_components.kocom_wallpad.gateway import KocomGateway

    boiler_fields = [
        CONF_BOILER_TARGET_HOLD, CONF_BOILER_POWER, CONF_BOILER_HEATING,
        CONF_BOILER_HEATING_STATE, CONF_BOILER_DHW,
    ]
    virtual_fields = [CONF_VIRTUAL_GASVALVE_MASTER, CONF_VIRTUAL_GASVALVE_CUT_RELAY, CONF_VIRTUAL_GASVALVE_CUT_ON]
    connected_key = "connected_devices"
    line_key = "elevator_line"
    line_labels = {"auto": "자동", "wallpad": "월패드", "panel": "현관 패널"}
    device_labels = {
        "light": "조명", "outlet": "콘센트", "thermostat": "난방", "airconditioner": "에어컨",
        "ventilation": "환기", "gasvalve": "가스밸브", "virtual_gasvalve": "가스밸브 가상 단말기",
        "elevator": "엘리베이터", "motion": "현관 움직임 감지기", "airquality": "공기질 센서",
    }
    device_options = list(device_labels)
    # The virtual gas valve is an option but never part of the default selection.
    device_kinds = [kind for kind in device_options if kind != "virtual_gasvalve"]

    def assert_device_selector(test, schema):
        line_selector = schema.schema[line_key]
        test.assertEqual(list(line_labels), line_selector.config["options"])
        test.assertFalse(line_selector.config.get("multiple", False))
        test.assertEqual(line_key, line_selector.config["translation_key"])
        selector = schema.schema[connected_key]
        test.assertEqual(
            (device_options, True, "list", connected_key),
            tuple(selector.config[key] for key in ("options", "multiple", "mode", "translation_key")),
        )

    class RealConfigFlowTests(unittest.IsolatedAsyncioTestCase):
        async def asyncSetUp(self):
            self.flow = KocomConfigFlow()
            self.flow.context = {"source": "user"}
            self.flow.hass = create_autospec(HomeAssistant, instance=True)
            self.manager = create_autospec(ConfigEntries, instance=True)
            self.flow.hass.config_entries = self.manager
            self.flow.hass.data = HassDict()
            self.flow.hass.config = Mock(language="ko")
            self.flow.flow_id = "test"
            self.manager.flow = SimpleNamespace(async_progress_by_handler=lambda domain: [])
            titles = patch("custom_components.kocom_wallpad.config_flow.async_get_translations",
                           new=AsyncMock(side_effect=lambda hass, lang, *args: {
                               f"component.{DOMAIN}.title": "코콤 월패드" if lang == "ko" else "Kocom Wallpad"
                           }))
            titles.start()
            self.addCleanup(titles.stop)
            self.unique_id = AsyncMock(wraps=self.flow.async_set_unique_id)
            self.flow.async_set_unique_id = self.unique_id
            progress = patch.object(self.flow, "_async_in_progress", return_value=[])
            progress.start()
            self.addCleanup(progress.stop)
            # Fail immediately on an accidental TCP or serial probe.
            for target in (
                "asyncio.open_connection",
                "serialx.open_serial_connection",
            ):
                probe = patch(target, side_effect=AssertionError("Unexpected transport probe"))
                probe.start()
                self.addCleanup(probe.stop)
            loop_probe = patch.object(
                asyncio.get_running_loop(), "create_connection",
                side_effect=AssertionError("Unexpected network probe"),
            )
            loop_probe.start()
            self.addCleanup(loop_probe.stop)

        def created_data(self, result):
            """Return the created settings after their two fresh ids."""
            data = dict(result.get("data") or {})
            ids = data.pop(CONF_WALLPAD_ID), data.pop(CONF_CONVERTER_ID)
            self.assertEqual(4, len({*ids, data["host"], ""}))
            return data

        async def test_initial_form(self):
            result = await self.flow.async_step_user()
            self.assertEqual(FlowResultType.FORM, result.get("type"))
            self.assertEqual({}, result.get("errors"))
            schema = result.get("data_schema")
            assert schema is not None
            self.assertEqual(
                ["host", "port", connected_key, CONF_CUTOFF_RELEASE_AFTER_LIGHT, line_key, *boiler_fields, *virtual_fields],
                list(map(str, schema.schema)),
            )
            assert_device_selector(self, schema)
            self.assertEqual(
                {"host": "wallpad.example", "port": 8899, "cutoff_release_after_light": False,
                 connected_key: device_kinds, line_key: "auto", CONF_VIRTUAL_GASVALVE_CUT_ON: True},
                schema({"host": "wallpad.example"}),
            )

        async def test_initial_elevator_line(self):
            payload = {"host": "wallpad.example", "port": 8899}
            for invalid in ("other", None, ["panel"]):
                result = await self.flow.async_step_user({**payload, line_key: invalid})
                self.assertEqual({line_key: "invalid_elevator_line"}, result.get("errors"))
            self.unique_id.assert_not_awaited()
            for line in line_labels:
                result = await self.flow.async_step_user({**payload, line_key: line})
                data = result.get("data")
                assert data is not None
                self.assertEqual(line, data[line_key])

        async def test_boiler_setup_validates_selection_and_saves_optional_sources(self):
            initial = {"host": "wallpad.example", "port": 8899, CONF_BOILER_TARGET_HOLD: True}
            result = await self.flow.async_step_user(initial)
            self.assertEqual({
                CONF_BOILER_POWER: "invalid_boiler_source",
                CONF_BOILER_HEATING: "invalid_boiler_source",
            }, result.get("errors"))
            for power, heating, token, key, expected in (
                ("switch.boiler", "binary_sensor.heating", "heating", CONF_BOILER_POWER, "invalid_boiler_source"),
                ("sensor.boiler", "sensor.boiler", "heating", CONF_BOILER_HEATING, "duplicate_boiler_source"),
                ("sensor.boiler", "sensor.status", "unknown", CONF_BOILER_HEATING_STATE, "invalid_boiler_heating_state"),
            ):
                result = await self.flow.async_step_user({
                    **initial, CONF_BOILER_POWER: power, CONF_BOILER_HEATING: heating,
                    CONF_BOILER_HEATING_STATE: token,
                })
                self.assertEqual(expected, (result.get("errors") or {})[key])
            self.unique_id.assert_not_awaited()
            result = await self.flow.async_step_user({
                **initial, CONF_BOILER_POWER: "sensor.boiler",
                CONF_BOILER_HEATING: "binary_sensor.heating",
            })
            self.assertEqual(FlowResultType.CREATE_ENTRY, result.get("type"))
            self.assertEqual({
                **initial, CONF_CUTOFF_RELEASE_AFTER_LIGHT: False, connected_key: device_kinds,
                CONF_BOILER_POWER: "sensor.boiler", CONF_BOILER_HEATING: "binary_sensor.heating",
                CONF_BOILER_HEATING_STATE: "heating", CONF_BOILER_DHW: None,
            }, self.created_data(result))

        async def test_virtual_gasvalve_setup_validates_and_stores_only_while_selected(self):
            master, relay = CONF_VIRTUAL_GASVALVE_MASTER, CONF_VIRTUAL_GASVALVE_CUT_RELAY
            selected = {"host": "wallpad.example", "port": 8899, connected_key: ["light", "virtual_gasvalve"]}
            required = "virtual_gasvalve_switch_required"
            for submission, errors in (
                ({}, {master: required, relay: required}),
                ({master: "", relay: None}, {master: required, relay: required}),
                ({master: "switch.fire_breaker"}, {relay: required}),
                ({master: "light.kitchen", relay: "switch.induction"}, {master: required}),
                ({master: "switch.same", relay: "switch.same"}, {relay: "virtual_gasvalve_same_switch"}),
                ({master: "switch.fire_breaker", relay: "switch.induction", connected_key: ["gasvalve", "virtual_gasvalve"]},
                 {connected_key: "virtual_gasvalve_with_gasvalve"}),
                ({master: "switch.fire_breaker", relay: "switch.induction", CONF_VIRTUAL_GASVALVE_CUT_ON: "false"},
                 {CONF_VIRTUAL_GASVALVE_CUT_ON: "invalid_virtual_gasvalve_cut_on"}),
            ):
                with self.subTest(submission=submission):
                    result = await self.flow.async_step_user({**selected, **submission})
                    self.assertEqual(FlowResultType.FORM, result.get("type"))
                    self.assertEqual(errors, result.get("errors"))
            self.unique_id.assert_not_awaited()
            result = await self.flow.async_step_user({
                **selected, master: "switch.fire_breaker", relay: "switch.induction",
            })
            self.assertEqual(FlowResultType.CREATE_ENTRY, result.get("type"))
            self.assertEqual({
                **selected, CONF_CUTOFF_RELEASE_AFTER_LIGHT: False,
                master: "switch.fire_breaker", relay: "switch.induction", CONF_VIRTUAL_GASVALVE_CUT_ON: True,
            }, self.created_data(result))
            # Without the option the three values are never written.
            result = await self.flow.async_step_user({
                "host": "other.example", "port": 8899, master: "switch.fire_breaker",
                relay: "switch.induction", CONF_VIRTUAL_GASVALVE_CUT_ON: False,
            })
            self.assertEqual({
                "host": "other.example", "port": 8899, CONF_CUTOFF_RELEASE_AFTER_LIGHT: False,
                connected_key: device_kinds,
            }, self.created_data(result))

        async def test_invalid_fields_do_not_set_unique_id(self):
            for host, port, errors in (
                ("", 8899, {"host": "invalid_host"}),
                (" \t\n", 8899, {"host": "invalid_host"}),
                ("wallpad.example", 0, {"port": "invalid_port"}),
                ("wallpad.example", -1, {"port": "invalid_port"}),
                ("wallpad.example", 65536, {"port": "invalid_port"}),
                ("wallpad.example", True, {"port": "invalid_port"}),
                ("wallpad.example", 1.5, {"port": "invalid_port"}),
                ("wallpad.example", None, {"port": "invalid_port"}),
                ("", 0, {"host": "invalid_host", "port": "invalid_port"}),
            ):
                with self.subTest(host=host, port=port):
                    result = await self.flow.async_step_user({"host": host, "port": port})
                    self.assertEqual(FlowResultType.FORM, result.get("type"))
                    self.assertEqual(errors, result.get("errors"))
            self.unique_id.assert_not_awaited()

        async def test_rejected_input_is_suggested_again(self):
            initial = (await self.flow.async_step_user()).get("data_schema")
            assert initial is not None
            self.assertEqual(
                {}, {str(key): key.description for key in initial.schema if key.description}
            )
            for host, port in (("wallpad.example", 0), ("", 8899), (" \t\n", 70000)):
                with self.subTest(host=host, port=port):
                    result = await self.flow.async_step_user({"host": host, "port": port})
                    self.assertEqual(FlowResultType.FORM, result.get("type"))
                    schema = result.get("data_schema")
                    assert schema is not None
                    suggested = {
                        str(key): (key.description or {}).get("suggested_value")
                        for key in schema.schema
                    }
                    self.assertEqual({
                        "host": host, "port": port, "cutoff_release_after_light": None, connected_key: None, line_key: None,
                        **dict.fromkeys(boiler_fields), **dict.fromkeys(virtual_fields),
                    }, suggested)

        async def test_entry_title_uses_configured_language(self):
            for language, title in (("ko", "코콤 월패드"), ("en", "Kocom Wallpad")):
                with self.subTest(language=language):
                    self.flow.hass.config.language = language
                    result = await self.flow.async_step_user({"host": "wallpad.example", "port": 8899})
                    self.assertEqual(title, result.get("title"))

        async def test_tcp_and_serial_keep_spelling_and_identity(self):
            for host, port, expected_port in (
                ("WallPad.Example", 1, 1),
                ("wallpad.example ", 65535, 65535),
                ("wallpad.example", 8899, 8899),
                ("/dev/serial/by-id/example", 0, None),
                ("/dev/ttyUSB0", 65536, None),
            ):
                with self.subTest(host=host, port=port):
                    result = await self.flow.async_step_user({"host": host, "port": port})
                    self.assertEqual(FlowResultType.CREATE_ENTRY, result.get("type"))
                    self.assertEqual({
                        "host": host, "port": expected_port, "cutoff_release_after_light": False,
                        connected_key: device_kinds,
                    }, self.created_data(result))
                    wid = (result.get("data") or {})[CONF_WALLPAD_ID]
                    self.unique_id.assert_awaited_with(wid)
                    self.assertEqual(wid, self.flow.context.get("unique_id"))

        async def test_duplicate_host_still_aborts(self):
            for host in ("WallPad.Example", "/dev/ttyUSB0"):
                with self.subTest(host=host):
                    self.manager.async_entries.return_value = [SimpleNamespace(data={"host": host}, subentries={})]
                    result = await self.flow.async_step_user({"host": host, "port": 8899})
                    self.assertEqual("already_configured", result.get("reason"))

        async def test_initial_option_is_strict_and_retained_on_port_error(self):
            key = "cutoff_release_after_light"
            for value in (False, True):
                result = await self.flow.async_step_user({"host": "test", "port": 0, key: value})
                schema = result.get("data_schema")
                assert schema is not None
                self.assertIs(value, next(k.description["suggested_value"] for k in schema.schema
                                          if str(k) == key))
                result = await self.flow.async_step_user({"host": "test", "port": 8899, key: value})
                data = result.get("data")
                assert data is not None
                self.assertIs(value, data[key])
            for value in (0, 1, "true", "false", None):
                result = await self.flow.async_step_user({"host": "test", "port": 8899, key: value})
                self.assertEqual({key: "invalid_cutoff_release"}, result.get("errors"))

        async def test_field_errors_are_translated(self):
            for language in ("en", "ko"):
                translation = json.loads((root / "custom_components" / "kocom_wallpad"
                                          / "translations" / f"{language}.json").read_text(encoding="utf-8"))
                config = translation["config"]
                for key in (
                    "invalid_host", "invalid_port", "invalid_cutoff_release",
                    "invalid_ack_wait", "invalid_report_wait", "report_wait_shorter_than_ack_wait",
                ):
                    self.assertTrue(config["error"][key])
                if language == "en":
                    self.assertEqual("Select at least one connected device.", config["error"]["no_connected_devices"])
                    self.assertEqual("Settings saved.", config["abort"]["reconfigure_successful"])
                    self.assertEqual("Entrance panel", translation["selector"][line_key]["options"]["panel"])
                    self.assertEqual("Lights", translation["selector"][connected_key]["options"]["light"])
                    continue
                self.assertEqual("연결된 장치를 하나 이상 선택하세요.", config["error"]["no_connected_devices"])
                for step in ("user", "converter", "add"):
                    field = config["step"][step]
                    self.assertEqual("연결된 장치", field["data"][connected_key])
                    self.assertIn("디밍 조명과 일괄소등", field["data_description"][connected_key])
                    self.assertEqual("엘리베이터 통신 방식", field["data"][line_key])
                self.assertEqual(line_labels, translation["selector"][line_key]["options"])
                self.assertIn("엘리베이터 통신 방식", config["error"]["invalid_elevator_line"])
                self.assertEqual(device_labels, translation["selector"][connected_key]["options"])
                reconfigure = config["step"]["converter"]
                self.assertEqual("단말기 확인 응답 대기", reconfigure["data"][CONF_ACK_WAIT])
                self.assertEqual("단말기 상태 보고 대기", reconfigure["data"][CONF_REPORT_WAIT])
                self.assertIn("기본값은 1초", reconfigure["data_description"][CONF_ACK_WAIT])
                self.assertIn("기본값은 5초", reconfigure["data_description"][CONF_REPORT_WAIT])
                self.assertEqual("설정을 저장했습니다.", config["abort"]["reconfigure_successful"])

        def test_converter_translations_cover_every_form(self):
            for language in ("en", "ko"):
                locale = root / "custom_components" / DOMAIN / "translations" / f"{language}.json"
                text = locale.read_text(encoding="utf-8")
                self.assertNotIn("회선", text)
                texts = json.loads(text)
                states = texts["entity"]["sensor"]["elevator-direction"]["state"]
                self.assertEqual({"idle", "upward", "downward", "arrival", "called"}, set(states))
                self.assertEqual("도착" if language == "ko" else "Arrival", states["arrival"])
                self.assertNotIn("config_subentries", texts)
                config = texts["config"]
                steps = config["step"]
                self.assertEqual({"user", "reconfigure", "converter", "add", "merge"}, set(steps))
                for step in ("reconfigure", "converter", "add", "merge"):
                    self.assertTrue(steps[step]["title"])
                self.assertEqual({"name", *steps["user"]["data"]}, set(steps["add"]["data"]))
                self.assertEqual(
                    {*steps["add"]["data"], CONF_ACK_WAIT, CONF_REPORT_WAIT, "disabled", "remove_converter"},
                    set(steps["converter"]["data"]),
                )
                self.assertLessEqual(set(steps["user"]["data_description"]), set(steps["converter"]["data_description"]))
                self.assertEqual("변환기 이름을 입력하세요." if language == "ko" else "Enter a converter name.", config["error"]["invalid_name"])
                for key in ("entry_gone", "converter_gone", "last_converter", "not_converted", "merged", "merge_failed",
                            "merge_conflict", "already_configured"):
                    self.assertRegex(config["abort"][key], "[가-힣]" if language == "ko" else "[a-zA-Z]")
                self.assertRegex(config["error"]["already_configured"], "[가-힣]" if language == "ko" else "[a-zA-Z]")

    class NativeReconfigureTests(unittest.IsolatedAsyncioTestCase):
        async def asyncSetUp(self):
            config_dir = Path(self.enterContext(TemporaryDirectory()))
            (config_dir / "custom_components").symlink_to(root / "custom_components", target_is_directory=True)
            self.hass = HomeAssistant(str(config_dir))
            self.hass.config.language = "ko"
            self.hass.config.skip_pip = True
            loader.async_setup(self.hass)
            frame.async_setup(self.hass)
            self.manager = ConfigEntries(self.hass, {})
            self.hass.config_entries = self.manager
            self.key = CONF_CUTOFF_RELEASE_AFTER_LIGHT
            self.reload_patch = patch.object(self.manager, "async_schedule_reload")
            self.reload = self.reload_patch.start()
            self.addCleanup(self.reload_patch.stop)
            self.entry = ConfigEntry(
                version=2, minor_version=1, domain=DOMAIN, source="user",
                title="Original title", unique_id="wallpad",
                data={
                    "host": "WallPad.Example ", "port": 8899, "other": "retained",
                    CONF_WALLPAD_ID: "wallpad", CONF_CONVERTER_ID: "first",
                },
                options={"existing": "option"}, discovery_keys=MappingProxyType({}),
                subentries_data=None,
            )
            self.manager._entries[self.entry.entry_id] = self.entry
            self.flow = KocomConfigFlow()
            self.flow.hass = self.hass
            self.flow.context = {"source": "reconfigure", "entry_id": self.entry.entry_id}
            self.flow._converter = "first"

        async def asyncTearDown(self):
            await self.hass.async_block_till_done()
            await self.hass.async_stop()

        def assert_identity(self):
            self.assertEqual("Original title", self.entry.title)
            self.assertEqual("wallpad", self.entry.unique_id)
            self.assertEqual("WallPad.Example ", self.entry.data["host"])
            self.assertEqual(8899, self.entry.data["port"])
            self.assertEqual("retained", self.entry.data["other"])
            self.assertEqual({"existing": "option"}, self.entry.options)

        def schema(self, form):
            schema = form.get("data_schema")
            assert schema is not None
            return schema

        async def open_list(self):
            context = ConfigFlowContext(source="reconfigure", entry_id=self.entry.entry_id)
            form = await self.hass.config_entries.flow.async_init(DOMAIN, context=context)
            self.assertEqual("reconfigure", form.get("step_id"))
            return form

        async def open_reconfigure(self, converter="first"):
            return await self.submit(await self.open_list(), {
                "converter": converter if converter == "add" else f"converter:{converter}",
            })

        async def submit(self, form, data):
            return await self.hass.config_entries.flow.async_configure(form["flow_id"], data)

        def assert_form(self, form, cutoff, ack, report, devices=None):
            self.assertEqual(FlowResultType.FORM, form.get("type"))
            schema = form.get("data_schema")
            assert schema is not None
            self.assertEqual(
                ["name", "host", "port", connected_key, self.key, CONF_ACK_WAIT, CONF_REPORT_WAIT, line_key, *boiler_fields, *virtual_fields],
                list(map(str, schema.schema)),
            )
            assert_device_selector(self, schema)
            self.assertEqual(
                {"name": "변환기 1", "host": "WallPad.Example ", "port": 8899,
                 connected_key: device_kinds if devices is None else devices,
                 line_key: "auto", self.key: cutoff, CONF_ACK_WAIT: ack, CONF_REPORT_WAIT: report,
                 CONF_BOILER_TARGET_HOLD: False, CONF_BOILER_HEATING_STATE: "heating",
                 CONF_VIRTUAL_GASVALVE_CUT_ON: True},
                {str(key): key.description["suggested_value"] for key in schema.schema if key.description},
            )
            self.assertEqual({}, schema({}))
            for key, step in ((CONF_ACK_WAIT, 0.1), (CONF_REPORT_WAIT, 0.5)):
                selector = schema.schema[key]
                self.assertEqual(("box", step, "s"), tuple(
                    selector.config[name] for name in ("mode", "step", "unit_of_measurement")
                ))
                self.assertIsNone(selector.config.get("min"))
                self.assertIsNone(selector.config.get("max"))

        async def test_converter_forms_and_host_conflicts(self):
            original = dict(self.entry.data)
            form = await self.open_list()
            selector = self.schema(form).schema["converter"]
            self.assertEqual(
                [("converter:first", "변환기 1 (WallPad.Example )"), ("add", "변환기 추가")],
                [(option["value"], option["label"]) for option in selector.config["options"]],
            )
            form = await self.submit(form, {"converter": "add"})
            schema = self.schema(form)
            assert_device_selector(self, schema)
            payload = {"name": "조명", "host": "second.invalid"}
            defaults = schema(payload)
            self.assertEqual({**payload, "port": 8899, connected_key: device_kinds,
                              self.key: False, line_key: "auto", CONF_VIRTUAL_GASVALVE_CUT_ON: True},
                             defaults)
            for invalid, errors in (
                ({"name": " ", "host": " ", "port": 0, connected_key: []},
                 {"name": "invalid_name", "host": "invalid_host", "port": "invalid_port",
                  connected_key: "no_connected_devices"}),
                ({CONF_BOILER_TARGET_HOLD: True},
                 {CONF_BOILER_POWER: "invalid_boiler_source", CONF_BOILER_HEATING: "invalid_boiler_source"}),
                ({connected_key: ["virtual_gasvalve", "gasvalve"]},
                 {connected_key: "virtual_gasvalve_with_gasvalve",
                  CONF_VIRTUAL_GASVALVE_MASTER: "virtual_gasvalve_switch_required",
                  CONF_VIRTUAL_GASVALVE_CUT_RELAY: "virtual_gasvalve_switch_required"}),
                ({connected_key: ["virtual_gasvalve"], CONF_VIRTUAL_GASVALVE_MASTER: "switch.one",
                  CONF_VIRTUAL_GASVALVE_CUT_RELAY: "switch.one"},
                 {CONF_VIRTUAL_GASVALVE_CUT_RELAY: "virtual_gasvalve_same_switch"}),
                ({CONF_BOILER_TARGET_HOLD: True, CONF_BOILER_POWER: "sensor.power",
                  CONF_BOILER_HEATING: "sensor.heating", CONF_BOILER_HEATING_STATE: "off"},
                 {CONF_BOILER_HEATING_STATE: "invalid_boiler_heating_state", CONF_BOILER_DHW: "boiler_dhw_required"}),
                ({CONF_BOILER_TARGET_HOLD: True, CONF_BOILER_POWER: "sensor.power",
                  CONF_BOILER_HEATING: "sensor.power"}, {CONF_BOILER_HEATING: "duplicate_boiler_source"}),
            ):
                result = await self.submit(form, {**payload, **invalid})
                self.assertEqual(errors, result.get("errors"))
                self.assertEqual(original, self.entry.data)
            result = await self.submit(form, payload)
            self.assertEqual("reconfigure_successful", result.get("reason"))
            self.reload.assert_called_once_with(self.entry.entry_id)
            (second,) = self.entry.data["converters"]
            key = second[CONF_CONVERTER_ID]
            self.assertEqual({**payload, "port": 8899, connected_key: device_kinds, self.key: False,
                              line_key: "auto", CONF_CONVERTER_ID: key}, second)
            self.assertNotIn(key, ("first", "second.invalid"))
            stored = dict(self.entry.data)
            self.reload.reset_mock()
            for host in (self.entry.data["host"], second["host"]):
                form = await self.open_reconfigure("add")
                result = await self.submit(form, {**payload, "host": host})
                self.assertEqual("already_configured", result.get("reason"))
            parent = await self.manager.flow.async_init(DOMAIN, context=ConfigFlowContext(source="user"))
            result = await self.submit(parent, {"host": second["host"]})
            self.assertEqual("already_configured", result.get("reason"))
            self.assertEqual([self.entry], self.manager.async_entries(DOMAIN))
            form = await self.open_reconfigure(key)
            schema = self.schema(form)
            assert_device_selector(self, schema)
            self.assertIn("remove_converter", schema.schema)
            suggestions = {str(k): k.description["suggested_value"] for k in schema.schema if k.description}
            self.assertEqual(("조명", "second.invalid", 8899, 1.0, 5.0), tuple(
                suggestions[k] for k in ("name", "host", "port", CONF_ACK_WAIT, CONF_REPORT_WAIT)
            ))
            full_form = {connected_key: device_kinds, CONF_VIRTUAL_GASVALVE_CUT_ON: True}
            for invalid, errors in (
                ({"name": " ", connected_key: []}, {"name": "invalid_name", connected_key: "no_connected_devices"}),
                ({"host": " ", "port": 0}, {"host": "invalid_host", "port": "invalid_port"}),
                ({"port": 65536}, {"port": "invalid_port"}),
                ({"host": "WallPad.Example "}, {"host": "already_configured"}),
                # The frontend leaves emptied fields out of a full form.
                (full_form, {"name": "invalid_name", "host": "invalid_host", "port": "invalid_port"}),
                ({CONF_ACK_WAIT: 0, CONF_REPORT_WAIT: 11},
                 {CONF_ACK_WAIT: "invalid_ack_wait", CONF_REPORT_WAIT: "invalid_report_wait"}),
                ({CONF_ACK_WAIT: 3, CONF_REPORT_WAIT: 2}, {CONF_REPORT_WAIT: "report_wait_shorter_than_ack_wait"}),
            ):
                with self.subTest(invalid=invalid):
                    result = await self.submit(form, invalid)
                    self.assertEqual(errors, result.get("errors"))
                    self.assertEqual(stored, self.entry.data)
            self.reload.assert_not_called()
            result = await self.submit(form, {"name": "난방", connected_key: ["thermostat"]})
            self.assertEqual("reconfigure_successful", result.get("reason"))
            self.reload.assert_called_once_with(self.entry.entry_id)
            (second,) = self.entry.data["converters"]
            self.assertEqual(("난방", ["thermostat"], "second.invalid", key), tuple(
                second[k] for k in ("name", connected_key, "host", CONF_CONVERTER_ID)
            ))
            self.assert_identity()

        async def test_disable_without_setup_preserves_partial_edits_and_suggestions(self):
            await self.submit(await self.open_reconfigure("add"), {"name": "둘째", "host": "second.invalid"})
            key = self.entry.data["converters"][0]["id"]

            def suggested(form):
                field = next(k for k in self.schema(form).schema if str(k) == "disabled")
                return field.description["suggested_value"]

            form = await self.open_reconfigure(key)
            self.assertIs(suggested(form), False)
            invalid = await self.submit(form, {"disabled": True, "ack_wait": 0})
            self.assertEqual({"ack_wait": "invalid_ack_wait"}, invalid.get("errors"))
            self.assertIs(suggested(invalid), True)
            await self.submit(invalid, {"disabled": True})
            disabled = self.entry.data["converters"][0]
            self.assertIs(disabled["disabled"], True)
            options = self.schema(await self.open_list()).schema["converter"].config["options"]
            self.assertEqual("둘째 (second.invalid, 비활성화됨)", options[1]["label"])
            form = await self.open_reconfigure(key)
            self.assertIs(suggested(form), True)
            await self.submit(form, {"name": "현관"})
            self.assertEqual({**disabled, "name": "현관"}, self.entry.data["converters"][0])
            for values, field, error in (
                ({"disabled": True}, "disabled", "last_enabled_converter"),
                ({"host": "second.invalid"}, "host", "already_configured"),
            ):
                result = await self.submit(await self.open_reconfigure(), values)
                self.assertEqual({field: error}, result.get("errors"))
            result = await self.submit(await self.open_reconfigure(), {"remove_converter": True})
            self.assertEqual("last_enabled_converter", result.get("reason"))
            await self.submit(await self.open_reconfigure(key), {"remove_converter": True, "disabled": True})
            self.assertNotIn("converters", self.entry.data)

        async def test_malformed_disabled_requires_an_explicit_boolean(self):
            for value in ("yes", 1, None):
                self.manager.async_update_entry(self.entry, data={**self.entry.data, "disabled": value})
                form = await self.open_reconfigure()
                self.assertIn("disabled", self.schema(form).schema)
                for values in ({}, {"disabled": 1}, {"disabled": "yes"}):
                    result = await self.flow.async_step_converter(values)
                    self.assertEqual({"disabled": "invalid_disabled"}, result.get("errors"))
                await self.submit(form, {"disabled": False})
                self.assertNotIn("disabled", self.entry.data)
            await self.submit(await self.open_reconfigure("add"), {"name": "둘째", "host": "second.invalid"})
            self.manager.async_update_entry(self.entry, data={
                **self.entry.data, "disabled": 1, "ack_wait": 1.0, "report_wait": 5.0, self.key: False,
            })
            form = await self.open_reconfigure()
            invalid = await self.submit(form, {})
            self.assertEqual({"disabled": "invalid_disabled"}, invalid.get("errors"))
            await self.submit(invalid, {"disabled": True})
            self.assertIs(self.entry.data["disabled"], True)

        async def test_serial_and_tcp_addresses_replace_each_other(self):
            for submission, stored in (
                ({"host": "/dev/ttyUSB0"}, ("/dev/ttyUSB0", None)),
                ({"port": 1}, ("/dev/ttyUSB0", None)),
                ({"host": "tcp.invalid", "port": 8900}, ("tcp.invalid", 8900)),
            ):
                result = await self.submit(await self.open_reconfigure(), submission)
                self.assertEqual("reconfigure_successful", result.get("reason"))
                self.assertEqual(stored, (self.entry.data["host"], self.entry.data["port"]))
                self.assertEqual("wallpad", self.entry.unique_id)
            self.assertEqual(2, self.reload.call_count)
            self.assertEqual(("wallpad", "first"), (self.entry.data[CONF_WALLPAD_ID], self.entry.data[CONF_CONVERTER_ID]))

        async def test_entry_that_is_not_converted_yet_is_not_changed(self):
            self.manager.async_update_entry(self.entry, version=1, minor_version=2)
            context = ConfigFlowContext(source="reconfigure", entry_id=self.entry.entry_id)
            result = await self.manager.flow.async_init(DOMAIN, context=context)
            self.assertEqual("not_converted", result.get("reason"))

        async def test_managed_setup_requires_a_selection_and_saves_ordered_ids(self):
            form = await self.manager.flow.async_init(DOMAIN, context=ConfigFlowContext(source="user"))
            payload = {"host": "another-wallpad.example", "port": 8899}
            with patch.object(kocom_wallpad, "async_setup_entry", new=AsyncMock(return_value=True)) as setup:
                with self.assertRaises(InvalidData) as rejected:
                    await self.submit(form, {**payload, line_key: "other"})
                self.assertIn(line_key, f"{rejected.exception} {rejected.exception.__context__}")
                with self.assertRaises(InvalidData):
                    await self.submit(form, {**payload, connected_key: ["unknown"]})
                form = await self.submit(form, {**payload, connected_key: []})
                self.assertEqual({connected_key: "no_connected_devices"}, form.get("errors"))
                schema = form.get("data_schema")
                assert schema is not None
                field = next(key for key in schema.schema if str(key) == connected_key)
                self.assertEqual([], field.description["suggested_value"])
                self.assertEqual([self.entry], self.manager.async_entries(DOMAIN))
                setup.assert_not_awaited()

                result = await self.submit(form, {**payload, connected_key: ["motion", "light", "motion"]})
                self.assertEqual(FlowResultType.CREATE_ENTRY, result.get("type"))
                created = result.get("result")
                assert isinstance(created, ConfigEntry)
                self.assertEqual(["light", "motion"], created.data[connected_key])
                self.assertEqual("auto", created.data[line_key])

        async def test_elevator_only_edit_preserves_legacy_data(self):
            original = {
                "host": "WallPad.Example ", "port": 8899, CONF_WALLPAD_ID: "wallpad", CONF_CONVERTER_ID: "first",
            }
            self.manager.async_update_entry(self.entry, data=original)
            self.reload.reset_mock()
            form = await self.open_reconfigure()
            with patch.object(self.manager, "async_update_entry", wraps=self.manager.async_update_entry) as update:
                with self.assertRaises(InvalidData) as rejected:
                    await self.submit(form, {line_key: "other"})
                self.assertIn(line_key, f"{rejected.exception} {rejected.exception.__context__}")
                result = await self.flow.async_step_converter({line_key: "other"})
                self.assertEqual({line_key: "invalid_elevator_line"}, result.get("errors"))
                await self.submit(form, {line_key: "auto"})
                update.assert_not_called()
            self.reload.assert_not_called()
            self.assertEqual(original, self.entry.data)
            for line in ("wallpad", "panel", "auto"):
                await self.submit(await self.open_reconfigure(), {line_key: line})
                self.assertEqual({**original, line_key: line}, self.entry.data)
                self.reload.assert_called_once_with(self.entry.entry_id)
                self.reload.reset_mock()
                with patch.object(self.manager, "async_update_entry", wraps=self.manager.async_update_entry) as update:
                    for submission in ({}, {line_key: line}):
                        form = await self.open_reconfigure()
                        schema = form.get("data_schema")
                        assert schema is not None
                        field = next(key for key in schema.schema if str(key) == line_key)
                        self.assertEqual(line, field.description["suggested_value"])
                        await self.submit(form, submission)
                    update.assert_not_called()
                self.reload.assert_not_called()

        async def test_malformed_elevator_line_is_repaired_on_submit(self):
            for stored in ("other", None, ["panel"]):
                self.manager.async_update_entry(self.entry, data={**self.entry.data, line_key: stored})
                self.reload.reset_mock()
                form = await self.open_reconfigure()
                self.assert_form(form, False, 1.0, 5.0)
                await self.submit(form, {})
                self.assertEqual("auto", self.entry.data[line_key])
                self.reload.assert_called_once_with(self.entry.entry_id)

        async def test_managed_device_reconfigure_rejects_empty_and_only_writes_changes(self):
            original = dict(self.entry.data)
            with patch.object(self.manager, "async_update_entry", wraps=self.manager.async_update_entry) as update:
                form = await self.open_reconfigure()
                self.assert_form(form, False, 1.0, 5.0)
                form = await self.submit(form, {connected_key: []})
                self.assertEqual({connected_key: "no_connected_devices"}, form.get("errors"))
                self.assert_form(form, False, 1.0, 5.0, devices=[])
                self.assertEqual(original, self.entry.data)
                self.reload.assert_not_called()
                result = await self.submit(form, {connected_key: device_kinds})
                self.assertEqual("reconfigure_successful", result.get("reason"))
                update.assert_not_called()
            self.assertEqual(original, self.entry.data)
            self.reload.assert_not_called()

            # An unrelated change does not materialize the missing legacy key.
            result = await self.submit(await self.open_reconfigure(), {self.key: True})
            self.assertEqual("reconfigure_successful", result.get("reason"))
            self.assertNotIn(connected_key, self.entry.data)
            self.reload.reset_mock()

            form = await self.open_reconfigure()
            result = await self.submit(form, {connected_key: ["gasvalve", "light", "gasvalve"]})
            self.assertEqual("reconfigure_successful", result.get("reason"))
            self.assertEqual(["light", "gasvalve"], self.entry.data[connected_key])
            self.reload.assert_called_once_with(self.entry.entry_id)

            self.reload.reset_mock()
            with patch.object(self.manager, "async_update_entry", wraps=self.manager.async_update_entry) as update:
                for submission in ({}, {connected_key: ["gasvalve", "light"]}):
                    form = await self.open_reconfigure()
                    self.assert_form(form, True, 1.0, 5.0, devices=["light", "gasvalve"])
                    result = await self.submit(form, submission)
                    self.assertEqual("reconfigure_successful", result.get("reason"))
                update.assert_not_called()
            self.reload.assert_not_called()

        async def test_managed_device_reconfigure_repairs_noncanonical_storage(self):
            for stored, effective in (
                (["unknown", "motion"], ["motion"]),
                (["motion", "light", "motion"], ["light", "motion"]),
                (["gasvalve", "outlet"], ["outlet", "gasvalve"]),
                ("light", device_kinds),
                (None, device_kinds),
                ([], device_kinds),
                (["unknown"], device_kinds),
            ):
                with self.subTest(stored=stored):
                    self.manager.async_update_entry(self.entry, data={**self.entry.data, connected_key: stored})
                    self.reload.reset_mock()
                    form = await self.open_reconfigure()
                    self.assert_form(form, False, 1.0, 5.0, devices=effective)
                    result = await self.submit(form, {})
                    self.assertEqual("reconfigure_successful", result.get("reason"))
                    self.assertEqual(effective, self.entry.data[connected_key])
                    self.reload.assert_called_once_with(self.entry.entry_id)

        async def test_managed_boiler_reconfigure_validates_sources_and_can_be_disabled(self):
            form = await self.open_reconfigure()
            form = await self.submit(form, {CONF_BOILER_TARGET_HOLD: True})
            self.assertEqual({
                CONF_BOILER_POWER: "invalid_boiler_source",
                CONF_BOILER_HEATING: "invalid_boiler_source",
            }, form.get("errors"))
            self.reload.assert_not_called()
            self.hass.states.async_set("sensor.boiler_status", "idle", {
                "options": ["idle", "firing"],
            })
            settings = {
                CONF_BOILER_TARGET_HOLD: True,
                CONF_BOILER_POWER: "sensor.boiler_power",
                CONF_BOILER_HEATING: "sensor.boiler_status",
                CONF_BOILER_HEATING_STATE: "heating",
            }
            form = await self.submit(form, settings)
            self.assertEqual({
                CONF_BOILER_DHW: "boiler_dhw_required",
            }, form.get("errors"))
            settings[CONF_BOILER_DHW] = "binary_sensor.boiler_dhw"
            form = await self.submit(form, settings)
            self.assertEqual({
                CONF_BOILER_HEATING_STATE: "invalid_boiler_heating_state",
            }, form.get("errors"))
            settings[CONF_BOILER_HEATING_STATE] = "firing"
            result = await self.submit(form, settings)
            self.assertEqual("reconfigure_successful", result.get("reason"))
            self.assert_identity()
            self.assertEqual(settings, {key: self.entry.data[key] for key in settings})
            self.reload.assert_called_once_with(self.entry.entry_id)
            form = await self.open_reconfigure()
            schema = form.get("data_schema")
            assert schema is not None
            suggested = {str(key): key.description["suggested_value"] for key in schema.schema if key.description}
            self.assertEqual(settings, {key: suggested[key] for key in settings})
            result = await self.submit(form, {CONF_BOILER_TARGET_HOLD: False})
            self.assertEqual("reconfigure_successful", result.get("reason"))
            self.assertIs(False, self.entry.data[CONF_BOILER_TARGET_HOLD])

        async def test_managed_virtual_gasvalve_reconfigure_writes_only_valid_selected_settings(self):
            master, relay, cut_on = virtual_fields
            original = dict(self.entry.data)
            required = "virtual_gasvalve_switch_required"
            selected = {connected_key: ["light", "virtual_gasvalve"]}
            address = {"name": "변환기 1", "host": "WallPad.Example ", "port": 8899}
            form = await self.open_reconfigure()
            for submission, errors in (
                (selected, {master: required, relay: required}),
                ({**selected, master: "switch.same", relay: "switch.same"}, {relay: "virtual_gasvalve_same_switch"}),
                ({connected_key: ["gasvalve", "virtual_gasvalve"], master: "switch.fire_breaker",
                  relay: "switch.induction"}, {connected_key: "virtual_gasvalve_with_gasvalve"}),
            ):
                with self.subTest(submission=submission):
                    form = await self.submit(form, submission)
                    self.assertEqual(FlowResultType.FORM, form.get("type"))
                    self.assertEqual(errors, form.get("errors"))
                    self.assertEqual(original, self.entry.data)
                    self.reload.assert_not_called()
            result = await self.submit(form, {
                **address, **selected, master: "switch.fire_breaker", relay: "switch.induction", cut_on: False,
            })
            self.assertEqual("reconfigure_successful", result.get("reason"))
            self.assertEqual(
                {master: "switch.fire_breaker", relay: "switch.induction", cut_on: False},
                {key: self.entry.data[key] for key in virtual_fields},
            )
            self.assertEqual(["light", "virtual_gasvalve"], self.entry.data[connected_key])
            self.reload.assert_called_once_with(self.entry.entry_id)
            self.assert_identity()

            # The stored values are suggested again, and an unchanged form writes nothing.
            self.reload.reset_mock()
            with patch.object(self.manager, "async_update_entry", wraps=self.manager.async_update_entry) as update:
                form = await self.open_reconfigure()
                schema = form.get("data_schema")
                assert schema is not None
                suggested = {str(key): key.description["suggested_value"] for key in schema.schema if key.description}
                self.assertEqual(
                    {master: "switch.fire_breaker", relay: "switch.induction", cut_on: False},
                    {key: suggested[key] for key in virtual_fields},
                )
                result = await self.submit(form, {})
                self.assertEqual("reconfigure_successful", result.get("reason"))
                update.assert_not_called()
            self.reload.assert_not_called()

            # A picker absent from a partial edit keeps its stored switch.
            result = await self.submit(await self.open_reconfigure(), {relay: "switch.induction_2"})
            self.assertEqual("reconfigure_successful", result.get("reason"))
            self.assertEqual("switch.fire_breaker", self.entry.data[master])
            self.assertEqual("switch.induction_2", self.entry.data[relay])

            # A picker present but emptied is a clear and writes nothing.
            self.reload.reset_mock()
            stored = dict(self.entry.data)
            for emptied in ("", None):
                with self.subTest(emptied=emptied):
                    result = await self.flow.async_step_converter({master: emptied})
                    self.assertEqual({master: required}, result.get("errors"))
                    self.assertEqual(stored, self.entry.data)
            result = await self.flow.async_step_converter({
                master: "switch.fire_breaker", relay: "switch.induction_2", cut_on: 1,
            })
            self.assertEqual({cut_on: "invalid_virtual_gasvalve_cut_on"}, result.get("errors"))
            self.assertEqual(stored, self.entry.data)
            # A full form (it always carries the address, the polarity and the device list) omits a
            # cleared picker; the omitted switch is a field error, not the stored one.
            with patch.object(self.manager, "async_update_entry", wraps=self.manager.async_update_entry) as update:
                for omitted, picker in (
                    (master, {relay: "switch.induction_2"}),
                    (relay, {master: "switch.fire_breaker"}),
                ):
                    full_form = {**address, **selected, **picker, cut_on: False}
                    with self.subTest(full_form=full_form):
                        result = await self.flow.async_step_converter(full_form)
                        self.assertEqual({omitted: required}, result.get("errors"))
                        self.assertEqual(stored, self.entry.data)
                update.assert_not_called()
            self.reload.assert_not_called()

            for partial_edit in (
                {connected_key: ["light", "outlet", "virtual_gasvalve"]},
                {cut_on: True},
            ):
                with self.subTest(partial_edit=partial_edit):
                    self.reload.reset_mock()
                    result = await self.submit(await self.open_reconfigure(), partial_edit)
                    self.assertEqual("reconfigure_successful", result.get("reason"))
                    stored.update(partial_edit)
                    self.assertEqual(stored, self.entry.data)
                    self.assertIs(stored[cut_on], self.entry.data[cut_on])
                    self.reload.assert_called_once_with(self.entry.entry_id)

            for repair in (True, False, None):
                # HA treats True and 1 as equal, so remove the field before corrupting it.
                self.manager.async_update_entry(self.entry, data={
                    key: value for key, value in self.entry.data.items() if key != cut_on
                })
                self.manager.async_update_entry(self.entry, data={**self.entry.data, cut_on: 1})
                self.reload.reset_mock()
                before = dict(self.entry.data)
                form = await self.submit(await self.open_reconfigure(), {})
                self.assertEqual({cut_on: "invalid_virtual_gasvalve_cut_on"}, form.get("errors"))
                schema = form.get("data_schema")
                assert schema is not None
                self.assertIs(True, next(k.description["suggested_value"] for k in schema.schema
                                         if str(k) == cut_on))
                self.assertEqual(before, self.entry.data)
                self.assertIs(type(self.entry.data[cut_on]), int)
                self.reload.assert_not_called()
                if repair is not None:
                    result = await self.submit(form, {cut_on: repair})
                    self.assertEqual("reconfigure_successful", result.get("reason"))
                    self.assertIs(repair, self.entry.data[cut_on])
                    self.reload.assert_called_once_with(self.entry.entry_id)

            # Deselection removes the three keys and keeps everything else.
            result = await self.submit(form, {connected_key: ["light"]})
            self.assertEqual("reconfigure_successful", result.get("reason"))
            self.assertEqual(["light"], self.entry.data[connected_key])
            for key in virtual_fields:
                self.assertNotIn(key, self.entry.data)
            self.reload.assert_called_once_with(self.entry.entry_id)
            self.assert_identity()

        async def test_native_update_persists_settings_and_reloads_only_changes(self):
            for value in (True, True, False, False):
                before = self.entry.data.get(self.key)
                self.reload.reset_mock()
                result = await self.flow.async_step_converter({self.key: value})
                self.assertEqual(FlowResultType.ABORT, result.get("type"))
                self.assertEqual("reconfigure_successful", result.get("reason"))
                self.assertIs(value, self.entry.data[self.key])
                self.assertEqual(1.0, self.entry.data[CONF_ACK_WAIT])
                self.assertEqual(5.0, self.entry.data[CONF_REPORT_WAIT])
                self.assertIs(self.entry, self.manager.async_get_entry(self.entry.entry_id))
                self.assert_identity()
                if before is value:
                    self.reload.assert_not_called()
                else:
                    self.reload.assert_called_once_with(self.entry.entry_id)

        async def test_valid_submission_corrects_numeric_legacy_value(self):
            for stored, selected in ((1, True), (0, False)):
                self.manager.async_update_entry(self.entry, data={
                    key: value for key, value in self.entry.data.items() if key != self.key
                })
                self.manager.async_update_entry(self.entry, data={**self.entry.data, self.key: stored})
                self.reload.reset_mock()
                await self.flow.async_step_converter({self.key: selected})
                self.assertIs(selected, self.entry.data[self.key])
                self.reload.assert_called_once_with(self.entry.entry_id)
                self.assert_identity()

        async def test_missing_input_preserves_current_value_and_cancel_does_not_write(self):
            for value in (True, False):
                self.manager.async_update_entry(self.entry, data={**self.entry.data, self.key: value})
                self.reload.reset_mock()
                original = dict(self.entry.data)
                form = await self.flow.async_step_converter()
                self.assert_form(form, value, 1.0, 5.0)
                self.assertEqual(original, self.entry.data)
                self.reload.assert_not_called()
                await self.flow.async_step_converter({})
                self.assertIs(value, self.entry.data[self.key])
                self.reload.assert_not_called()
                self.assert_identity()

        async def test_legacy_and_malformed_values_default_off_and_submissions_reject(self):
            for value in (None, 1, "true"):
                self.manager.async_update_entry(self.entry, data={**self.entry.data, self.key: value})
                form = await self.flow.async_step_converter()
                self.assert_form(form, False, 1.0, 5.0)
                original = dict(self.entry.data)
                for invalid in (None, 0, 1, "true", "false"):
                    result = await self.flow.async_step_converter({self.key: invalid})
                    self.assertEqual({self.key: "invalid_cutoff_release"}, result.get("errors"))
                    self.assertEqual(original, self.entry.data)
                    self.reload.assert_not_called()
            self.assert_identity()

        async def test_native_submission_repairs_malformed_stored_waits(self):
            self.manager.async_update_entry(self.entry, data={
                **self.entry.data, self.key: False, CONF_ACK_WAIT: True, CONF_REPORT_WAIT: 5.0,
            })
            form = await self.flow.async_step_converter()
            self.assert_form(form, False, 1.0, 5.0)
            result = await self.flow.async_step_converter({})
            self.assertEqual("reconfigure_successful", result.get("reason"))
            self.assertIs(type(self.entry.data[CONF_ACK_WAIT]), float)
            self.assertEqual(1.0, self.entry.data[CONF_ACK_WAIT])
            self.assertEqual(5.0, self.entry.data[CONF_REPORT_WAIT])
            self.reload.assert_called_once_with(self.entry.entry_id)
            self.assert_identity()

        async def test_managed_defaults_and_invalid_waits_do_not_write_or_reload(self):
            original = dict(self.entry.data)
            with patch.object(self.manager, "async_update_entry", wraps=self.manager.async_update_entry) as update:
                form = await self.open_reconfigure()
                self.assert_form(form, False, 1.0, 5.0)
                for ack, report, key, error in (
                    (0.4, 5.0, CONF_ACK_WAIT, "invalid_ack_wait"),
                    (3.1, 5.0, CONF_ACK_WAIT, "invalid_ack_wait"),
                    (1.0, 1.9, CONF_REPORT_WAIT, "invalid_report_wait"),
                    (1.0, 10.5, CONF_REPORT_WAIT, "invalid_report_wait"),
                    (3.0, 2.0, CONF_REPORT_WAIT, "report_wait_shorter_than_ack_wait"),
                ):
                    with self.subTest(ack=ack, report=report):
                        form = await self.submit(form, {
                            self.key: True, CONF_ACK_WAIT: ack, CONF_REPORT_WAIT: report,
                        })
                        self.assert_form(form, True, ack, report)
                        self.assertEqual({key: error}, form.get("errors"))
                        self.assertEqual(original, self.entry.data)
                result = await self.submit(form, {
                    self.key: False, CONF_ACK_WAIT: 1.0, CONF_REPORT_WAIT: 5.0,
                })
                self.assertEqual(FlowResultType.ABORT, result.get("type"))
                self.assertEqual("reconfigure_successful", result.get("reason"))
                update.assert_not_called()
            self.assertEqual(original, self.entry.data)
            self.reload.assert_not_called()

        async def test_omitted_values_in_a_second_managed_form_use_current_entry(self):
            first = await self.open_reconfigure()
            second = await self.open_reconfigure()
            self.assert_form(second, False, 1.0, 5.0)
            result = await self.submit(first, {self.key: True, CONF_ACK_WAIT: 3.0})
            self.assertEqual("reconfigure_successful", result.get("reason"))
            self.reload.assert_called_once_with(self.entry.entry_id)
            self.reload.reset_mock()
            original = dict(self.entry.data)
            second = await self.submit(second, {CONF_REPORT_WAIT: 2.0})
            self.assert_form(second, True, 3.0, 2.0)
            self.assertEqual({CONF_REPORT_WAIT: "report_wait_shorter_than_ack_wait"}, second.get("errors"))
            self.assertEqual(original, self.entry.data)
            self.reload.assert_not_called()

            result = await self.submit(second, {self.key: False, CONF_ACK_WAIT: 2.0, CONF_REPORT_WAIT: 2.0})
            self.assertEqual("reconfigure_successful", result.get("reason"))
            self.assertIs(False, self.entry.data[self.key])
            self.assertEqual(2.0, self.entry.data[CONF_ACK_WAIT])
            self.assertEqual(2.0, self.entry.data[CONF_REPORT_WAIT])
            self.reload.assert_called_once_with(self.entry.entry_id)

        async def test_managed_reconfigure_applies_waits_when_the_gateway_is_reloaded(self):
            self.reload_patch.stop()
            with (
                patch.object(kocom_wallpad, "async_wallpad_device", return_value=SimpleNamespace(id="parent")),
                patch.object(kocom_wallpad, "async_assign_rows"),
                patch.object(kocom_wallpad, "async_remove_deleted_converters"),
                patch.object(KocomGateway, "async_get_entity_registry", new=AsyncMock()),
                patch.object(KocomGateway, "async_start", new=AsyncMock()),
                patch.object(KocomGateway, "async_stop", new=AsyncMock()),
                patch.object(self.manager, "async_forward_entry_setups", new=AsyncMock()),
                patch.object(self.manager, "async_unload_platforms", return_value=True) as unload,
            ):
                self.assertTrue(await self.manager.async_setup(self.entry.entry_id))
                initial = next(iter(self.entry.runtime_data.running.values()))
                self.assertEqual((1.0, 5.0), (initial.ack_wait, initial.report_wait))
                form = await self.open_reconfigure()
                result = await self.submit(form, {self.key: True, CONF_ACK_WAIT: 1.25, CONF_REPORT_WAIT: 6.25})
                self.assertEqual("reconfigure_successful", result.get("reason"))
                await self.hass.async_block_till_done()
                self.assertIs(True, self.entry.data[self.key])
                self.assertEqual(1.25, self.entry.data[CONF_ACK_WAIT])
                self.assertEqual(6.25, self.entry.data[CONF_REPORT_WAIT])
                reloaded = next(iter(self.entry.runtime_data.running.values()))
                self.assertIsNot(initial, reloaded)
                self.assertEqual((1.25, 6.25), (reloaded.ack_wait, reloaded.report_wait))
                form = await self.open_reconfigure()
                self.assert_form(form, True, 1.25, 6.25)

                unload.return_value = False
                result = await self.submit(form, {CONF_ACK_WAIT: 2.0, CONF_REPORT_WAIT: 7.0})
                self.assertEqual("reconfigure_successful", result.get("reason"))
                await self.hass.async_block_till_done()
                self.assertEqual(2.0, self.entry.data[CONF_ACK_WAIT])
                self.assertEqual(7.0, self.entry.data[CONF_REPORT_WAIT])
                self.assertIs(reloaded, next(iter(self.entry.runtime_data.running.values())))
                self.assertEqual((1.25, 6.25), (reloaded.ack_wait, reloaded.report_wait))
            self.assert_identity()

    suite = unittest.TestSuite([
        unittest.defaultTestLoader.loadTestsFromTestCase(RealConfigFlowTests),
        unittest.defaultTestLoader.loadTestsFromTestCase(NativeReconfigureTests),
    ])
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    if "--real-ha" in sys.argv:
        raise SystemExit(_run_real_ha_tests())
    unittest.main()
