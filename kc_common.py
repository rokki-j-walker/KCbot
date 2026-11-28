# -*- coding: utf-8 -*-
"""Общие утилиты KCbot.

Сюда выносится код, который раньше был продублирован в 2-4 файлах
(см. план, Фаза 1: find_window x4, путь сейва x3, load_bounties x2,
запись JSON x3). Модуль должен оставаться лёгким: только stdlib, никаких
тяжёлых импортов (bot3/evo), чтобы его можно было безопасно импортировать
из любого скрипта и из frozen-сборки.
"""
import json
import os
import shutil
import sys
import tempfile
import time


def data_dir():
    """Куда писать ДАННЫЕ приложения (геномы, история, логи, baseline).

    Ресурсы (bot3.py, bounties.txt, locales/, assets/) лежат в HERE и в
    frozen-сборке оказываются в _MEIPASS - это нормально, они только читаются.

    А данные писать туда нельзя (аудит S2):
      * _MEIPASS стирается при каждой пересборке/обновлении;
      * при установке в Program Files каталог вообще неписьменен без прав
        администратора - сохранение генома упало бы с AccessDenied.

    Поэтому в frozen-режиме данные живут в %APPDATA%/KCbot/ (там же, где
    settings.json и launcher_config.json). В разработке - папка проекта,
    как и раньше.
    """
    if getattr(sys, 'frozen', False):
        d = os.path.join(os.environ.get('APPDATA',
                                        os.path.expanduser('~')), 'KCbot')
    else:
        d = os.path.dirname(os.path.abspath(__file__))
    try:
        os.makedirs(d, exist_ok=True)
    except OSError:
        pass
    return d


def ensure_utf8_stdout():
    """Перевести stdout/stderr в UTF-8 (best effort, безопасно для консолей).

    При пайпе Python пишет в локальную кодировку (cp1251 на RU-Windows):
    кириллица превращается в U+FFFD у любого читателя-UTF8 - «кракозабры»
    в консоли при прямом запуске py evo.py/py bot3.py (аудит 2026-11-20).
    В реальную консоль Python и так идёт через Unicode API - поведение
    пользователя не меняется. Повторный вызов идемпотентен.
    """
    for s in (sys.stdout, sys.stderr):
        if s is not None and hasattr(s, 'reconfigure'):
            try:
                s.reconfigure(encoding='utf-8', errors='replace')
            except Exception:
                pass


def atomic_json_dump(path, obj, indent=2):
    """Записать JSON атомарно: временный файл + os.replace.

    Запись напрямую в целевой файл опасна: обрыв/ошибка в момент dump
    оставляет битый JSON, который потом читатели молча отбрасывают
    (best_genome -> дефолты, история эволюции -> пустой список).
    """
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    # тот же каталог, чтобы os.replace оставался на одной файловой системе
    fd, tmp = tempfile.mkstemp(prefix='.tmp_', suffix='.json', dir=directory or None)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(obj, f, ensure_ascii=False, indent=indent)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def atomic_write_text(path, text, encoding='utf-8'):
    """S22: атомарная запись короткого текста (speed.txt).

    Патчер/evo/human_trainer/bot3 пишут speed.txt разными инструментами:
    обычный open(w) даёт читателю (игре) окно, в котором файл пустой или
    обрезанный. Temp + os.replace: видно либо старое, либо новое значение.
    """
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix='.tmp_', suffix='.part',
                               dir=directory or None)
    try:
        with os.fdopen(fd, 'w', encoding=encoding) as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def atomic_copyfile(src, dst):
    """T20: атомарная копия файла (temp рядом с целью + os.replace).

    Обычный shutil.copyfile в целевой путь: обрыв/исключение оставляет
    УСЕЧЁННЫЙ файл - для сейва игры это битый AUTO, который следующий
    рестарт примет за рабочий. Копия сверяется по размеру с источником
    до подмены; неудача не трогает цель.
    """
    directory = os.path.dirname(dst)
    if directory:
        os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix='.tmp_', suffix='.part',
                               dir=directory or None)
    os.close(fd)
    try:
        shutil.copyfile(src, tmp)
        if os.path.getsize(tmp) != os.path.getsize(src):
            raise OSError('скопированная копия не совпала по размеру с %s'
                          % src)
        os.replace(tmp, dst)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def complete_lines(data):
    """Строки из data с отбрасыванием недописанного хвоста (P4).

    KCLog5 дописывает строку целиком (File.AppendAllText, '\\n' в конце),
    но читатель работает ПАРАЛЛЕЛЬНО с записью и может увидеть префикс
    строки без '|pay:'/'|tow:' (буфер StreamWriter ~1 КБ при строке
    1.5-2 КБ). Такой «кадр» даёт ложные дельты (_track_trees: +970 очков,
    ложные building_complete/coin) и ложное playing=True в ожидании
    старта. Любая строка без завершающего '\\n' считается недописанной.
    """
    if not data:
        return []
    if not data.endswith('\n'):
        idx = data.rfind('\n')
        data = data[:idx + 1] if idx >= 0 else ''
    return data.splitlines()


def _process_is(pid, name):
    """Принадлежит ли процесс pid образу с именем name (подстрока).

    D12: handle закрывается в finally - раньше исключение внутри
    (GetModuleBaseNameW) утекало мимо CloseHandle (утечка handle).
    """
    import ctypes
    h = None
    try:
        h = ctypes.windll.kernel32.OpenProcess(0x0410, False, pid)  # QUERY|VM_READ
        if not h:
            return False
        buf = ctypes.create_unicode_buffer(260)
        ctypes.windll.psapi.GetModuleBaseNameW(h, None, buf, 260)
        return name.lower() in buf.value.lower()
    except Exception:
        return False
    finally:
        if h:
            try:
                ctypes.windll.kernel32.CloseHandle(h)
            except Exception:
                pass


def find_window(title='Kingdom', require_process=True):
    """Найти окно игры -> hwnd или None.

    Единая реализация: раньше она была продублирована в шести файлах
    (bot3, evo, restart, human_trainer, shot, baseline) и разошлась —
    shot.py вообще не проверял процесс и мог взять чужое окно с похожим
    заголовком.

    Здесь: заголовок + (по умолчанию) имя процесса, из кандидатов берётся
    самое крупное видимое окно, а не первое в z-порядке.
    """
    import ctypes
    import ctypes.wintypes as wt

    user32 = ctypes.windll.user32
    res = []
    EnumProc = ctypes.WINFUNCTYPE(ctypes.c_bool, wt.HWND, wt.LPARAM)

    def cb(hwnd, lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        n = user32.GetWindowTextLengthW(hwnd)
        if n == 0:
            return True
        buf = ctypes.create_unicode_buffer(n + 1)
        user32.GetWindowTextW(hwnd, buf, n + 1)
        if title.lower() not in buf.value.lower():
            return True
        if require_process:
            pid = wt.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if not _process_is(pid.value, 'kingdom'):
                return True
        area = 0
        r = wt.RECT()
        if user32.GetWindowRect(hwnd, ctypes.byref(r)):
            area = max(0, r.right - r.left) * max(0, r.bottom - r.top)
        res.append((hwnd, area))
        return True

    user32.EnumWindows(EnumProc(cb), 0)
    if not res:
        return None
    res.sort(key=lambda x: x[1], reverse=True)
    return res[0][0]


def require_clean_git(cwd, what='снятие эталона'):
    """C19: перед снятием эталона рабочее дерево должно быть чистым.

    `ref` переписывает золотой файл под ТЕКУЩИЙ код - на грязном дереве
    он узаконил бы только что сломанное поведение (тест подтвердил бы
    любое). Отказ, пока изменения не закоммичены; явный обход -
    переменная окружения KCBOT_REF_FORCE=1. Если git недоступен -
    не мешаем.
    """
    if os.environ.get('KCBOT_REF_FORCE') == '1':
        return
    import subprocess
    try:
        r = subprocess.run(['git', 'status', '--porcelain'], cwd=cwd,
                           capture_output=True, timeout=15)
    except Exception:
        return
    if r.returncode == 0 and r.stdout.strip():
        raise SystemExit(
            '!! рабочее дерево грязное: %s узаконило бы незакоммиченные '
            'правки. Закоммичите изменения или повторите с '
            'KCBOT_REF_FORCE=1.' % what)


def close_game(timeout=2.0):
    """Закрыть игру: WM_CLOSE -> ждём -> taskkill. True = игры нет.

    Единая реализация (паттерн find_window): WM_CLOSE даёт игре сохранить
    партию (приём restart.py), taskkill /F - только запасной вариант.
    Если игра не запущена - мгновенный возврат; вызов идемпотентен.
    T23: окно могло исчезнуть, а процесс остаться (безголовая сирота
    после краша окна) - раньше здесь был мгновенный True и процесс
    висел вечно. Проверяем процесс по имени и добиваем.
    """
    import ctypes
    import subprocess
    import time

    hwnd = find_window()
    if hwnd is None:
        pids = process_pids('Kingdom')
        if not pids:
            return True            # игры действительно нет - быстро
        # окно могло просто не появиться (фаза загрузки) - короткая фору
        t_end = time.time() + 2.0
        while time.time() < t_end:
            time.sleep(0.3)
            hwnd = find_window()
            if hwnd:
                break
        if hwnd is None:
            try:
                subprocess.run(['taskkill', '/F', '/IM', 'Kingdom.exe'],
                               stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL)
            except OSError:
                pass
            t_end = time.time() + 3.0
            while time.time() < t_end and process_pids('Kingdom'):
                time.sleep(0.3)
            return not process_pids('Kingdom')
    try:
        ctypes.windll.user32.PostMessageW(hwnd, 0x0010, 0, 0)   # WM_CLOSE
    except Exception:
        pass
    deadline = time.time() + timeout
    while time.time() < deadline:
        if find_window() is None:
            return True
        time.sleep(0.3)
    try:
        subprocess.run(['taskkill', '/F', '/IM', 'Kingdom.exe'],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass
    deadline = time.time() + 3.0
    while time.time() < deadline:
        if find_window() is None:
            return True
        time.sleep(0.3)
    return find_window() is None


def process_pids(name):
    """PID всех процессов с именем образа `name` (без .exe). T22/T23.

    find_window видит только оконные процессы: безголовая сирота
    Kingdom.exe (краш окна/фаза загрузки) оставалась незамеченной.
    tasklist с фильтром по имени; недоступен/ошибка -> [] (прежнее
    поведение - только окна).
    """
    import subprocess
    exe = '%s.exe' % name
    try:
        # U3: errors='replace' - tasklist отдаёт OEM-кодировку (cp866),
        # а при UTF-8 mode (PYTHONUTF8=1) text=True декодирует её как
        # UTF-8 -> UnicodeDecodeError молча превращался в [] (процесс
        # «не виден»). Имена процессов ASCII - replace безопасен.
        out = subprocess.run(['tasklist', '/FI', 'IMAGENAME eq %s' % exe,
                              '/NH'], capture_output=True, timeout=10,
                             text=True, errors='replace')
    except Exception:
        return []
    pids = []
    for line in (out.stdout or '').splitlines():
        parts = line.split()
        # формат: 'Kingdom.exe  1234  Console  1  ...' (локаль не важна:
        # сверяем только имя первого поля)
        if parts and parts[0].lower() == exe.lower():
            for tok in parts[1:]:
                if tok.isdigit():
                    pids.append(int(tok))
                    break
    return pids


# ---------------------------------------------------- лог обучения (метки)

def train_stamp():
    """Метка РЕАЛЬНОГО (настенного) времени ПК: '2026-11-28 12:34:56'.

    Не игровое/упрощённое время - по запросу 28.11: в логе обучения
    должны стоять метки начала/конца обучения бота и обучения в целом.
    """
    return time.strftime('%Y-%m-%d %H:%M:%S')


def train_log_line(msg):
    """Строка лога обучения: '[2026-11-28 12:34:56] <msg>'."""
    return '[%s] %s' % (train_stamp(), msg)


def append_line(path, line):
    """Дописать строку в конец файла (utf-8, append)."""
    with open(path, 'a', encoding='utf-8') as f:
        f.write(line + '\n')


def last_line(path):
    """Последняя строка файла ('' если пусто/нет файла/ошибка)."""
    try:
        with open(path, 'r', encoding='utf-8', errors='replace') as f:
            text = f.read()
    except OSError:
        return ''
    lines = text.splitlines()
    return lines[-1] if lines else ''


TRAIN_LOG_NAME = 'обучение.log'


def find_train_log(root=None):
    """Путь к logs/<сессия>/обучение.log ПОСЛЕДНЕЙ сессии или None.

    Сессионная папка - logs/<время старта> (её создаёт evo). Файл
    появляется только при старте обучения (первая метка), поэтому
    отсутствие файла = обучение не начиналось.
    """
    root = root or os.path.join(data_dir(), 'logs')
    best, best_mtime = None, -1.0
    try:
        entries = os.listdir(root)
    except OSError:
        return None
    for name in entries:
        path = os.path.join(root, name, TRAIN_LOG_NAME)
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            continue
        if mtime > best_mtime:
            best, best_mtime = path, mtime
    return best


def train_log_is_ended(path):
    """True - последняя строка лога уже содержит метку конца обучения."""
    low = last_line(path).lower()
    return ('обучение' in low
            and any(w in low for w in ('завершено', 'остановлено',
                                       'прервано')))
