import json
import unittest
from unittest.mock import patch

from core.tools.base import ToolError
from skills import http, smart_home as s
from skills.tests.support import api, execute, json_reply, reply

NULL_CAPS = {"type": "devices.capabilities.mode", "state": {"instance": "fan_speed", "value": None}}
SOCKET = {
    "id": "d1", "name": "Розетка чайника", "aliases": ["умная розетка"], "type": "devices.types.socket",
    "online": True,
    "capabilities": [{"type": "devices.capabilities.on_off",
                      "state": {"instance": "on", "value": True}, "retrievable": True}, NULL_CAPS],
    "properties": [{"type": "devices.properties.float",
                    "state": {"instance": "voltage", "value": 219.0}}],
}
LAMP = {
    "id": "d2", "name": "Лампа", "type": "devices.types.light", "online": True,
    "capabilities": [{"type": "devices.capabilities.on_off", "state": {"instance": "on", "value": False}},
                     {"type": "devices.capabilities.range", "state": {"instance": "brightness", "value": 40.0}},
                     {"type": "devices.capabilities.color_setting",
                      "state": {"instance": "temperature_k", "value": 3400}}],
    "properties": [],
}
KETTLE = {
    "id": "d3", "name": "Чайник", "type": "devices.types.kettle", "online": False,
    "capabilities": [{"type": "devices.capabilities.on_off", "state": {"instance": "on", "value": False}},
                     {"type": "devices.capabilities.range",
                      "state": {"instance": "temperature", "value": 85}}],
    "properties": [],
}
HOME = {  # реальная форма /user/info: устройства верхним списком, room — id комнаты
    "status": "ok",
    "rooms": [{"id": "r1", "name": "Гостиная", "devices": ["d1", "d2"]},
              {"id": "r2", "name": "Кухня", "devices": ["d3"]}],
    "groups": [],
    "devices": [dict(SOCKET, room="r1"), dict(LAMP, room="r1"), dict(KETTLE, room="r2")],
    "scenarios": [{"id": "s1", "name": "Вечерний свет", "is_active": False},
                  {"id": "s2", "name": "Уход из дома", "is_active": False}],
    "households": [{"id": "h1", "name": "Дом", "type": "household"}],
}
DONE = {"devices": [{"id": "d2", "actions": [
    {"type": "devices.capabilities.on_off", "state": {"instance": "on", "value": True},
     "action_result": {"status": "DONE"}}]}]}
FAILED = {"devices": [{"id": "d2", "actions": [
    {"type": "devices.capabilities.on_off", "state": {"instance": "on", "value": True},
     "action_result": {"status": "ERROR", "error_code": "DEVICE_OFFLINE",
                       "error_message": "Device is offline"}}]}]}


def fake_home(routes, calls=None):
    calls = [] if calls is None else calls

    def fetch(method, url, headers=None, body=None, **options):
        calls.append((method, url, headers, body))
        path = url.removeprefix(s.API)
        if (method, path) not in routes:
            raise http.HttpError(404, "no such route", url)
        response = routes[(method, path)]
        if isinstance(response, Exception):
            raise response
        return response

    home = s.SmartHome(token="TOKEN", fetch=fetch)
    return home, calls


class ViewsTest(unittest.TestCase):
    def test_home_view(self):
        view = s.home_view(HOME)
        self.assertEqual(view["home"], "Дом")
        self.assertEqual(view["devices"][1]["state"]["brightness"], 40.0)
        self.assertEqual([d["name"] for d in view["devices"]], ["Розетка чайника", "Лампа", "Чайник"])
        self.assertEqual([d["room"] for d in view["devices"]], ["Гостиная", "Гостиная", "Кухня"])
        self.assertEqual(view["devices"][0]["state"], {"on": True})
        self.assertEqual(view["devices"][0]["sensors"], {"voltage": 219.0})
        self.assertEqual([s_["name"] for s_ in view["scenarios"]], ["Вечерний свет", "Уход из дома"])

    def test_find_device_by_name_and_alias(self):
        self.assertEqual(s.find_device(HOME, "лампа")["id"], "d2")
        self.assertEqual(s.find_device(HOME, "розетка")["id"], "d1")  # по имени
        self.assertEqual(s.find_device(HOME, "умная")["id"], "d1")  # по псевдониму
        self.assertEqual(s.find_device(HOME, "d3")["id"], "d3")  # по id из списка совпадений
        with self.assertRaisesRegex(ToolError, "several devices match"):
            s.find_device(HOME, "чайник")  # «Розетка чайника» и «Чайник»
        with self.assertRaisesRegex(ToolError, "not found"):
            s.find_device(HOME, "утюг")
        with self.assertRaisesRegex(ToolError, "pass the device name"):
            s.find_device(HOME, "")


class CapabilityTest(unittest.TestCase):
    def test_bool_is_on_off(self):
        self.assertEqual(s.capability_of(LAMP, None, True),
                         {"type": "devices.capabilities.on_off", "state": {"instance": "on", "value": True}})

    def test_capability_by_instance_or_type(self):
        self.assertEqual(s.capability_of(LAMP, "brightness", 70),
                         {"type": "devices.capabilities.range",
                          "state": {"instance": "brightness", "value": 70}})
        self.assertEqual(s.capability_of(LAMP, "range", 70),
                         {"type": "devices.capabilities.range",
                          "state": {"instance": "brightness", "value": 70}})
        self.assertEqual(s.capability_of(LAMP, "devices.capabilities.color_setting", 4000),
                         {"type": "devices.capabilities.color_setting",
                          "state": {"instance": "temperature_k", "value": 4000}})

    def test_unknown_capability(self):
        with self.assertRaisesRegex(ToolError, "has no capability 'volume'") as caught:
            s.capability_of(LAMP, "volume", 5)
        self.assertIn("brightness, on, temperature_k", str(caught.exception))


class ActionsTest(unittest.TestCase):
    def test_apply_action_sends_batch_and_reports_done(self):
        home, calls = fake_home({("POST", "/devices/actions"): json_reply(DONE), ("GET", "/user/info"): json_reply(HOME)})
        result = s.apply_action(home, LAMP, None, True)
        method, url, headers, body = calls[0]
        self.assertEqual((method, url), ("POST", s.API + "/devices/actions"))
        self.assertEqual(headers["Authorization"], "Bearer TOKEN")
        self.assertEqual(body, {"devices": [{"id": "d2", "actions": [
            {"type": "devices.capabilities.on_off", "state": {"instance": "on", "value": True}}]}]})
        self.assertEqual(result["state"], {"on": True})
        self.assertTrue(result["done"])

    def test_action_error_is_surfaced(self):
        home, _ = fake_home({("POST", "/devices/actions"): json_reply(FAILED)})
        with self.assertRaisesRegex(ToolError, "Device is offline"):
            s.apply_action(home, LAMP, None, True)

    def test_offline_device_is_refused(self):
        home, calls = fake_home({})
        with self.assertRaisesRegex(ToolError, "offline"):
            s.apply_action(home, KETTLE, None, True)
        self.assertEqual(calls, [])  # в API не ходим


class RoomControlTest(unittest.TestCase):
    def test_kind_words(self):
        self.assertEqual(s.resolve_kind("свет"), "light")
        self.assertEqual(s.resolve_kind("Лампочка"), "light")
        self.assertEqual(s.resolve_kind("light"), "light")
        self.assertEqual(s.resolve_kind("devices.types.light"), "devices.types.light")

    def test_room_not_found(self):
        home, calls = fake_home({})
        with self.assertRaisesRegex(ToolError, "room 'спальня' is not found"):
            s.apply_room_action(home, HOME, "спальня", True)
        self.assertEqual(calls, [])

    def test_value_must_be_bool(self):
        home, _ = fake_home({})
        with self.assertRaisesRegex(ToolError, "must be true"):
            s.apply_room_action(home, HOME, "кухня", 1)

    def test_filters_by_room_and_kind(self):
        home, calls = fake_home({("POST", "/devices/actions"): json_reply({"devices": [
            {"id": "d2", "actions": [{"action_result": {"status": "DONE"}}]},
            {"id": "d3", "actions": [{"action_result": {"status": "ERROR",
                                                        "error_code": "DEVICE_OFFLINE"}}]},
        ]})})
        result = s.apply_room_action(home, HOME, "Гостиная", False, kind="свет")
        body = calls[0][3]
        self.assertEqual([item["id"] for item in body["devices"]], ["d2"])  # розетка не «свет»
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["switched"], [{"id": "d2", "name": "Лампа"}])
        self.assertEqual(result["failed"][0]["error"], "DEVICE_OFFLINE")

    def test_room_id_and_no_kind_means_everything_switchable(self):
        home, calls = fake_home({("POST", "/devices/actions"): json_reply({"devices": [
            {"id": "d3", "actions": [{"action_result": {"status": "DONE"}}]}]})})
        result = s.apply_room_action(home, HOME, "r2", True)  # по id комнаты
        self.assertEqual((result["room"], result["count"]), ("Кухня", 1))  # чайник офлайн-модели, но capable

    def test_no_switchable_devices(self):
        empty = {"status": "ok", "rooms": [{"id": "r9", "name": "Сарай", "devices": []}],
                 "devices": [], "scenarios": []}
        home, _ = fake_home({})
        with self.assertRaisesRegex(ToolError, "no switchable devices"):
            s.apply_room_action(home, empty, "Сарай", True)

    def test_tool_roundtrip(self):
        routes = {("GET", "/user/info"): json_reply(HOME),
                  ("POST", "/devices/actions"): json_reply({"devices": [
                      {"id": "d2", "actions": [{"action_result": {"status": "DONE"}}]}]})}
        home, calls = fake_home(routes)
        result = execute(s.SmartHomeControlRoom(home), room="гостиная", value=True, kind="light")
        self.assertEqual((result["room"], result["count"]), ("Гостиная", 1))
        self.assertEqual(calls[-1][1], s.API + "/devices/actions")


class ScenariosTest(unittest.TestCase):
    def test_find_scenario(self):
        self.assertEqual(s.find_scenario(HOME, "вечерний")["id"], "s1")
        with self.assertRaisesRegex(ToolError, "not found"):
            s.find_scenario(HOME, "ночной")
        with self.assertRaisesRegex(ToolError, "pass the scenario name"):
            s.find_scenario(HOME, "  ")


class ToolsTest(unittest.TestCase):
    def test_devices_and_scenarios_tools(self):
        routes = {("GET", "/user/info"): json_reply(HOME)}
        home, calls = fake_home(routes)
        result = execute(s.SmartHomeDevices(home))
        self.assertEqual(result["count"], 3)
        self.assertEqual(result["scenarios"][0]["name"], "Вечерний свет")
        result = execute(s.SmartHomeScenarios(home))
        self.assertEqual(result["count"], 2)
        self.assertEqual(len(calls), 2)

    def test_control_tool(self):
        routes = {("GET", "/user/info"): json_reply(HOME), ("POST", "/devices/actions"): json_reply(DONE)}
        home, calls = fake_home(routes)
        result = execute(s.SmartHomeControl(home), device="лампа", value=True)
        self.assertEqual((result["name"], result["state"]), ("Лампа", {"on": True}))
        self.assertEqual(calls[-1][3]["devices"][0]["id"], "d2")
        result = execute(s.SmartHomeControl(home), device="Лампа", value=70, capability="brightness")
        self.assertEqual(result["state"], {"brightness": 70})

    def test_run_scenario_tool(self):
        started = {"id": "s1", "is_currently_active": True}
        routes = {("GET", "/user/info"): json_reply(HOME),
                  ("POST", "/scenarios/s1/actions"): reply(json.dumps(started), "application/json")}
        home, calls = fake_home(routes)
        result = execute(s.SmartHomeRunScenario(home), name="Вечерний свет")
        self.assertEqual((result["id"], result["started"]), ("s1", True))
        self.assertEqual(calls[-1][1], s.API + "/scenarios/s1/actions")
        self.assertIsNone(calls[-1][3])  # запуск сценария — POST без тела

    def test_error_mapping(self):
        for status, fragment in ((401, "iot:view"), (403, "iot:control"), (404, "not found"), (500, "500")):
            with self.subTest(status=status):
                home, _ = fake_home({("GET", "/user/info"): http.HttpError(status, "boom", "u")})
                with self.assertRaisesRegex(ToolError, fragment):
                    home.get("/user/info")


class CreateToolsTest(unittest.TestCase):
    def test_hidden_without_token(self):
        with patch("skills.smart_home.setting", return_value=None):
            self.assertEqual(s.create_smart_home_tools(), [])

    def test_four_tools_with_token(self):
        tools = s.create_smart_home_tools(s.SmartHome(token="TOKEN", fetch=lambda *a, **k: None))
        self.assertEqual([tool.name for tool in tools],
                         ["smart_home_devices", "smart_home_control", "smart_home_control_room",
                          "smart_home_scenarios", "smart_home_run_scenario"])

    def test_token_from_settings(self):
        with patch("skills.smart_home.setting", return_value="FROM_ENV"):
            self.assertEqual(s.SmartHome().token, "FROM_ENV")


if __name__ == "__main__":
    unittest.main()
