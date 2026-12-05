"""Приглашения разрешений в терминале. Решение принимается только с клавиатуры."""
import signal
import sys
import threading
import unicodedata

from core.permissions import READ, WRITE, ApprovalUI, TaskCancelled

_QUESTIONS = {
    READ: "Разрешить чтение файлов и списка содержимого этой папки?",
    WRITE: "Разрешить создание и изменение файлов в этой папке?",
}
_MODES = {"ro": "только чтение (ro)", "rw": "чтение и запись, включая удаление (rw)"}


def visible(text, keep_newlines=False):
    """Управляющие и невидимые символы не должны подделывать приглашение."""
    result = []
    for char in text:
        if char == "\n" and keep_newlines:
            result.append(char)
        elif unicodedata.category(char).startswith("C") or char in "  ":
            result.append(char.encode("unicode_escape").decode("ascii"))
        else:
            result.append(char)
    return "".join(result)


def discard_typeahead():
    """Набранное или вставленное до появления вопроса не считается ответом."""
    try:
        if sys.platform == "win32":
            import msvcrt
            while msvcrt.kbhit():
                msvcrt.getwch()
        else:
            import termios
            termios.tcflush(sys.stdin.fileno(), termios.TCIFLUSH)
    except Exception:  # не терминал; termios.error не наследуется от OSError
        pass


class TerminalApproval(ApprovalUI):
    def __init__(self, interactive=None, flush=discard_typeahead, before_output=None):
        self._interactive = interactive or (lambda: sys.stdin is not None and sys.stdin.isatty())
        self._flush = flush
        self._before_output = before_output or (lambda: None)  # убрать строку состояния
        # режим без вопросов о папках; включается только клавишей и нигде не сохраняется
        self.bypass = False

    def toggle_bypass(self):
        self.bypass = not self.bypass

    def without_bypass(self):
        return TerminalApproval(self._interactive, self._flush, self._before_output)

    async def confirm_folder(self, request):
        if self.bypass:
            self._before_output()
            kind = "чтение" if request.access == READ else "запись"
            print(f"  ⏵⏵ bypass: без вопроса разрешено {kind}: {visible(str(request.folder))}")
            return True
        lines = [f"  {_QUESTIONS[request.access]}", "", f"    {visible(str(request.folder))}", "",
                 f"    Первое действие: {visible(request.action)}"]
        if not request.folder_exists:
            note = ("Папки пока нет: она и недостающие родительские папки будут созданы."
                    if request.access != READ else "Такой папки сейчас нет.")
            lines.append(f"    {note}")
        lines.append("    Доступ действует до завершения текущей задачи.")
        return self._ask(lines, "Разрешить для этой задачи")

    async def confirm_shell(self, prompt):
        request = prompt.request
        command = visible(request.command, keep_newlines=True).split("\n")
        lines = ["  Разрешить запуск команды с доступом к внешней папке?", "",
                 f"    Оболочка: {request.shell}", "    Команда:",
                 *(f"      | {line}" for line in command),
                 f"    Рабочий каталог: {visible(str(request.host_dir))} (в контейнере /workspace)",
                 f"    Доступ контейнера: {_MODES[request.mode]}",
                 f"    Тайм-аут: {request.timeout} с",
                 "    Команда увидит всё содержимое каталога, включая .env и .git.",
                 "    Одобрение действует на один запуск."]
        return self._ask(lines, "Разрешить один запуск")

    def report(self, ok, message):
        self._before_output()
        print(f"  {'✓' if ok else '✗'} {visible(message)}")

    def _ask(self, lines, allow):
        self._before_output()
        print()
        print("\n".join(lines))
        print(f"\n    [1] {allow}\n    [2] Отказать\n")
        if not self._interactive():
            print("  Ввод не из терминала: подтвердить некому, отказано.")
            return False
        while True:
            self._flush()
            try:
                answer = self._read("  Ваш выбор [1/2]: ").strip()
            except EOFError:
                print("\n  Ввод закрыт: отказано.")
                return False
            except KeyboardInterrupt:
                print("\n  Задача отменена.")
                raise TaskCancelled() from None
            if answer == "1":
                return True
            if answer == "2":
                print("  Отказано.")
                return False
            print("  Введите 1 или 2.")

    @staticmethod
    def _read(prompt):
        # asyncio.run перехватывает Ctrl+C и не прерывает input(): на время вопроса
        # возвращаем обычный обработчик
        if threading.current_thread() is not threading.main_thread():
            return input(prompt)
        previous = signal.signal(signal.SIGINT, signal.default_int_handler)
        try:
            return input(prompt)
        finally:
            signal.signal(signal.SIGINT, previous)
