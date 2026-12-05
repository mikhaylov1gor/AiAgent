"""Инструменты-скиллы ассистента: поиск в интернете, GitHub, напоминания,
личный календарь и внешнее расписание.

create_skill_tools() собирает инструменты для одного владельца. Конструирование
ничего не скачивает и не пишет в сеть, поэтому безопасно в тестах.
"""

from __future__ import annotations

from core.tools.base import Tool


def create_skill_tools(db, owner: str) -> list[Tool]:
    """Все инструменты скиллов для одного владельца.

    Импорты внутри функции: `python -m skills.<модуль>` запускает модуль как
    __main__, и предзагрузка из пакета даёт RuntimeWarning.
    """
    from skills.calendar import create_calendar_tools
    from skills.github import create_github_tools
    from skills.reminders import create_reminder_tools
    from skills.smart_home import create_smart_home_tools
    from skills.tsu_schedule import create_tsu_tools
    from skills.web_search import FetchUrlTool, WebSearchTool

    return [
        WebSearchTool(),
        FetchUrlTool(),
        *create_github_tools(),
        *create_reminder_tools(db, owner),
        *create_calendar_tools(),  # пустой список, пока не задан GOOGLE_CLIENT_ID
        *create_smart_home_tools(),  # и пока не задан YANDEX_IOT_TOKEN
        *create_tsu_tools(),
    ]
