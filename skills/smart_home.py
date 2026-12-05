"""Умный дом Яндекса: устройства и сценарии, включение, яркость, температура и сенсоры.

Пользовательский IoT API https://api.iot.yandex.net/v1.0 с OAuth-токеном из
YANDEX_IOT_TOKEN (права iot:view и iot:control; как получить — skills/README.md).
Токен меняет реальный дом, поэтому инструмент управления требует, чтобы модель
сначала назвала устройство и состояние владельцу.
"""

from __future__ import annotations

import argparse
import json
import webbrowser
from typing import Any, Callable

from core.tools.base import Tool, ToolError
from shared.config import setting
from skills import cli, http

API = "https://api.iot.yandex.net/v1.0"
AUTHORIZE_URL = "https://oauth.yandex.ru/authorize"
ON_OFF = "devices.capabilities.on_off"


def describe_error(exc: http.HttpError) -> str:
    if exc.status in (401, 403):
        return ("Yandex rejected the token (%d): check YANDEX_IOT_TOKEN and that the OAuth app "
                "has the iot:view and iot:control permissions" % exc.status)
    if exc.status == 404:
        return "not found (404): wrong device or scenario id"
    return f"Yandex API error {exc.status}: {exc.body[:300]}"


class SmartHome:
    """Пользовательский IoT API Яндекса с Bearer-токеном."""

    def __init__(self, token: str | None = None, fetch: Callable = http.request) -> None:
        self.token = token or setting("YANDEX_IOT_TOKEN")
        self.fetch = fetch

    def get(self, path: str) -> dict:
        try:
            return self.fetch("GET", API + path, headers={"Authorization": "Bearer " + self.token}).json()
        except http.HttpError as exc:
            raise ToolError(describe_error(exc)) from exc

    def post(self, path: str, body: dict | None = None) -> dict:
        try:
            response = self.fetch("POST", API + path, headers={"Authorization": "Bearer " + self.token}, body=body)
        except http.HttpError as exc:
            raise ToolError(describe_error(exc)) from exc
        return response.json() if response.body.strip() else {}


def home_view(home: dict) -> dict:
    """Весь дом: устройства по комнатам (с возможностями и сенсорами) и сценарии.

    В /user/info устройства лежат верхним списком с полем room (имя комнаты),
    а rooms[].devices содержит только их id.
    """
    rooms = {room.get("id"): room.get("name", "") for room in home.get("rooms", [])}
    view: dict[str, Any] = {
        "devices": [device_view(device, rooms.get(device.get("room", ""), device.get("room", "")))
                    for device in home.get("devices", [])],
        "scenarios": [{"id": s["id"], "name": s.get("name", "")}
                      for s in home.get("scenarios", [])],
    }
    households = home.get("households") or []
    if households:
        view["home"] = households[0].get("name", "")
    return view


def device_view(device: dict, room: str = "") -> dict:
    view: dict[str, Any] = {"id": device["id"], "name": device.get("name", "")}
    if device.get("aliases"):
        view["aliases"] = device["aliases"]
    room = room or device.get("room", "")
    if room:
        view["room"] = room
    if "online" in device:
        view["online"] = device["online"]
    state = {}
    for capability in device.get("capabilities", []):
        capability_state = capability.get("state") or {}
        if capability_state.get("instance") and capability_state.get("value") is not None:
            state[capability_state["instance"]] = capability_state["value"]
    if state:
        view["state"] = state
    sensors = {}
    for item in device.get("properties", []):
        item_state = item.get("state") or {}
        if item_state.get("instance") and item_state.get("value") is not None:
            sensors[item_state["instance"]] = item_state["value"]
    if sensors:
        view["sensors"] = sensors
    return view


def find_device(home: dict, query: str) -> dict:
    """Устройство по имени или псевдониму без учёта регистра; неоднозначность — ошибка."""
    raw = " ".join(str(query or "").split())
    query = raw.casefold()
    if not query:
        raise ToolError("pass the device name, for example 'лампа'")
    matches = [device for _, device in rooms_devices(home)
               if device["id"] == raw  # точный id из списка совпадений — способ различить одинаковые имена
               or query in device.get("name", "").casefold()
               or any(query in alias.casefold() for alias in device.get("aliases", []))]
    if not matches:
        raise ToolError(f"device {query!r} is not found; see smart_home_devices for the list")
    if len(matches) > 1:
        offered = ", ".join(f"{m.get('name', '')} ({m['id']})" for m in matches)
        raise ToolError(f"several devices match {query!r}: {offered}")
    return matches[0]


def rooms_devices(home: dict):
    for device in home.get("devices", []):
        yield device.get("room", ""), device


def capability_of(device: dict, capability: str | None, value: Any) -> dict:
    """Возможность устройства для действия: bool -> on_off, иначе ищем по имени."""
    if capability is None or capability in ("", "on"):
        if isinstance(value, bool):
            return {"type": ON_OFF, "state": {"instance": "on", "value": value}}
    wanted = (capability or "").strip().casefold()
    available = []
    for item in device.get("capabilities", []):
        state = item.get("state") or {}
        instance = state.get("instance") or item["type"].rsplit(".", 1)[-1]
        available.append(instance)
        if wanted in (instance, item["type"], item["type"].rsplit(".", 1)[-1]):
            return {"type": item["type"], "state": {"instance": instance, "value": value}}
    listed = ", ".join(sorted(set(available))) or "none"
    raise ToolError(f"device {device.get('name', '')!r} has no capability {capability!r} "
                    f"(available: {listed})")


def apply_action(home: SmartHome, device: dict, capability: str | None, value: Any) -> dict:
    if device.get("online") is False:
        raise ToolError(f"device {device.get('name', '')!r} is offline")
    action = capability_of(device, capability, value)
    body = {"devices": [{"id": device["id"], "actions": [action]}]}
    answer = home.post("/devices/actions", body)
    result = ((answer.get("devices") or [{}])[0].get("actions") or [{}])[0]
    outcome = result.get("action_result") or {"status": "DONE"}
    if outcome.get("status") != "DONE":
        raise ToolError(f"Yandex could not apply the action: "
                        f"{outcome.get('error_message') or outcome.get('error_code') or outcome}")
    view = device_view(device)
    view.update({"done": True, "state": {action["state"]["instance"]: action["state"]["value"]}})
    return view


def find_scenario(home: dict, query: str) -> dict:
    query = " ".join(str(query or "").split()).casefold()
    if not query:
        raise ToolError("pass the scenario name")
    matches = [s for s in home.get("scenarios", [])
               if query in s.get("name", "").casefold()]
    if not matches:
        raise ToolError(f"scenario {query!r} is not found; see smart_home_scenarios for the list")
    if len(matches) > 1:
        offered = ", ".join(m.get("name", "") for m in matches)
        raise ToolError(f"several scenarios match {query!r}: {offered}")
    return matches[0]


class SmartHomeDevices(Tool):
    name = "smart_home_devices"
    description = ("List the user's Yandex Smart Home devices with rooms, on/off state, "
                   "capabilities (brightness, temperature and so on) and sensor readings.")
    parameters = {"type": "object", "properties": {}, "additionalProperties": False}

    def __init__(self, home: SmartHome) -> None:
        self.home = home

    def execute(self) -> dict:
        view = home_view(self.home.get("/user/info"))
        return {"count": len(view["devices"]), **view}


class SmartHomeControl(Tool):
    name = "smart_home_control"
    parameters = {
        "type": "object",
        "properties": {
            "device": {"type": "string", "description": "Device name or alias, for example 'лампа'"},
            "value": {"description": "true/false to switch on/off; a number or a string for "
                                     "brightness, temperature and other capabilities"},
            "capability": {"type": "string", "description": "Optional: on, brightness, temperature, "
                                                            "temperature_k, fan_speed and the like; "
                                                            "default is on/off for true/false values"},
        },
        "required": ["device", "value"],
        "additionalProperties": False,
    }

    def __init__(self, home: SmartHome) -> None:
        self.home = home
        self.description = ("Control a Yandex Smart Home device: switch it on or off, or set "
                            "brightness, temperature and other capabilities. This changes the "
                            "user's real home: say which device you are switching and to what "
                            "state, and ask the owner first if the request is ambiguous.")

    def execute(self, device: str, value, capability: str | None = None):
        found = find_device(self.home.get("/user/info"), device)
        if capability is None and isinstance(value, bool):
            pass  # on/off по умолчанию
        return apply_action(self.home, found, capability, value)


class SmartHomeScenarios(Tool):
    name = "smart_home_scenarios"
    description = "List the user's Yandex Smart Home scenarios (ready-made automations)."
    parameters = {"type": "object", "properties": {}, "additionalProperties": False}

    def __init__(self, home: SmartHome) -> None:
        self.home = home

    def execute(self) -> dict:
        scenarios = self.home.get("/user/info").get("scenarios", [])
        return {"count": len(scenarios), "scenarios": [{"id": s["id"], "name": s.get("name", "")}
                                                       for s in scenarios]}


class SmartHomeRunScenario(Tool):
    name = "smart_home_run_scenario"
    description = ("Run a Yandex Smart Home scenario by its name. This changes the user's real "
                   "home: say which scenario you are starting, and ask the owner first if the "
                   "request is ambiguous.")
    parameters = {"type": "object", "properties": {"name": {"type": "string"}},
                  "required": ["name"], "additionalProperties": False}

    def __init__(self, home: SmartHome) -> None:
        self.home = home

    def execute(self, name: str) -> dict:
        home_data = self.home.get("/user/info")
        scenario = find_scenario(home_data, name)
        answer = self.home.post(f"/scenarios/{scenario['id']}/actions")
        if answer.get("is_currently_active") is False:
            raise ToolError(f"Yandex did not start the scenario {scenario['name']!r}")
        return {"id": scenario["id"], "name": scenario["name"], "started": True}


TOOLS = (SmartHomeDevices, SmartHomeControl, SmartHomeScenarios, SmartHomeRunScenario)


def create_smart_home_tools(home: SmartHome | None = None) -> list[Tool]:
    """Инструменты умного дома; без YANDEX_IOT_TOKEN список пуст — скилл не настроен."""
    home = home or SmartHome()
    if not home.token:
        return []
    return [tool(home) for tool in TOOLS]


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Умный дом Яндекса")
    commands = parser.add_subparsers(dest="command", required=True)
    auth = commands.add_parser("auth", help="открыть вход и показать, куда вставить токен")
    auth.add_argument("--client-id", default=setting("YANDEX_CLIENT_ID"),
                      help="client_id приложения на oauth.yandex.ru (или YANDEX_CLIENT_ID в .env)")
    commands.add_parser("devices", help="список устройств и сенсоров")
    commands.add_parser("scenarios", help="список сценариев")
    run = commands.add_parser("run", help="запустить сценарий")
    run.add_argument("name")
    control = commands.add_parser("set", help="изменить состояние устройства")
    control.add_argument("device")
    control.add_argument("value", help="true/false или число/строка")
    control.add_argument("--capability", help="on, brightness, temperature и другие")
    args = parser.parse_args(argv)
    if args.command == "auth":
        if not args.client_id:
            raise SystemExit("Укажите --client-id или YANDEX_CLIENT_ID в .env")
        webbrowser.open(f"{AUTHORIZE_URL}?response_type=token&client_id={args.client_id}")
        print("После входа скопируйте access_token из адресной строки и добавьте в .env:\n"
              "  YANDEX_IOT_TOKEN=<токен>")
        return
    home = SmartHome()
    if args.command == "devices":
        result = SmartHomeDevices(home).execute()
    elif args.command == "scenarios":
        result = SmartHomeScenarios(home).execute()
    elif args.command == "run":
        result = SmartHomeRunScenario(home).execute(args.name)
    else:
        value = args.value
        if value in ("true", "True"):
            value = True
        elif value in ("false", "False"):
            value = False
        elif value.replace("-", "", 1).replace(".", "", 1).isdigit():
            value = float(value) if "." in value else int(value)
        result = SmartHomeControl(home).execute(args.device, value, args.capability)
    print(json.dumps(result, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    cli.run(main)
