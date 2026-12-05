"""Жив ли процесс, который ждёт свою задачу и умеет показать подтверждение.

Пока процесс ждёт, он держит блокировку своего файла. ОС снимает её и при сбое.
"""
import sqlite3
from contextlib import contextmanager

_PREFIX = "live:"


def request_id(instance, unique):
    return f"{_PREFIX}{instance}:{unique}"


def instance_of(value):
    if not value.startswith(_PREFIX):
        return None
    return value[len(_PREFIX):].partition(":")[0]


def _path(db, instance):
    return db.path.with_name(f"{db.path.stem}.presence-{instance}.sqlite3")


@contextmanager
def hold(db, instance):
    path = _path(db, instance)
    lock = sqlite3.connect(path, timeout=5)
    try:
        lock.execute("BEGIN EXCLUSIVE")
        yield
    finally:
        lock.close()
        _remove(path)


def alive(db, instance):
    path = _path(db, instance)
    if not path.exists():
        return False
    lock = sqlite3.connect(path, timeout=0)
    try:
        lock.execute("BEGIN EXCLUSIVE")
    except sqlite3.OperationalError as exc:
        if "locked" not in str(exc).lower():
            raise
        return True
    finally:
        lock.close()
    _remove(path)  # остался после аварийного завершения
    return False


def _remove(path):
    try:
        path.unlink()
    except OSError:  # на Windows файл может быть ещё открыт проверяющим
        pass
