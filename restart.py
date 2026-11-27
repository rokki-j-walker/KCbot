# -*- coding: utf-8 -*-
"""
restart.py - мягко перезапустить игру Kingdom:
  1) закрыть окно (WM_CLOSE) -> игра успевает сохранить партию
  2) дождаться выхода процесса
  3) запустить Kingdom.exe заново
  4) показать геометрию окна (размер и позицию не меняем)

py restart.py            # закрыть + запустить
py restart.py --close    # только закрыть
py restart.py --kill     # если игра не закрылась за 30 с - убить принудительно
"""
import ctypes
import ctypes.wintypes as wt
import os
import subprocess
import sys
import time

import gamepath
import kc_common

# Папка игры НЕ запрашивается на импорте: модуль можно импортировать для
# переиспользования find_window()/alive(), а --help работает без настроек.
GAME_DIR = ''
GAME_EXE = ''
# Q14: путь сейва НЕ кэшируем на импорте - см. save_info()

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32

WM_CLOSE = 0x0010
SW_RESTORE = 9


def find_window(title='Kingdom'):
    """Единая реализация - kc_common.find_window (проверка процесса)."""
    return kc_common.find_window(title)


def pid_of(hwnd):
    p = wt.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(p))
    return p.value


def alive(pid):
    h = kernel32.OpenProcess(0x1000, False, pid)   # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return False
    code = wt.DWORD()
    kernel32.GetExitCodeProcess(h, ctypes.byref(code))
    kernel32.CloseHandle(h)
    return code.value == 259                        # STILL_ACTIVE


def save_info():
    try:
        # Q14: свежий путь сейва (глоб динамический, версия игры меняется)
        st = os.stat(gamepath.save_file())
        return '%d bytes  %s' % (st.st_size, time.strftime('%H:%M:%S', time.localtime(st.st_mtime)))
    except OSError:
        return 'нет файла'


def main():
    global GAME_DIR, GAME_EXE
    kc_common.ensure_utf8_stdout()   # C18: cp1251-консоль не ломает кириллицу
    import argparse
    ap = argparse.ArgumentParser(
        prog='restart.py',
        description='Перезапустить игру Kingdom: сначала закрыть окно '
                    '(WM_CLOSE - игра успевает сохранить партию), потом '
                    'запустить заново с теми же размером и позицией.')
    ap.add_argument('--close', action='store_true',
                    help='только закрыть игру, без перезапуска')
    ap.add_argument('--kill', action='store_true',
                    help='если игра не закрылась за 30 с ИЛИ живёт без '
                         'окна (безголовая сирота) - убить принудительно '
                         'по PID')
    args = ap.parse_args()

    # D18: папку игры и наличие exe резолвим ДО закрытия - раньше
    # require_game_dir() мог упасть SystemExit уже ПОСЛЕ kill, и игра
    # оставалась закрытой без перезапуска
    if not args.close:
        GAME_DIR = gamepath.require_game_dir()
        GAME_EXE = os.path.join(GAME_DIR, 'Kingdom.exe')
        if not os.path.isfile(GAME_EXE):
            raise SystemExit('!! не найден файл игры: %s' % GAME_EXE)

    print('сохранение до: %s' % save_info())
    hwnd = find_window()
    if hwnd:
        pid = pid_of(hwnd)
        print('окно hwnd=%s pid=%s -> WM_CLOSE' % (hwnd, pid))
        user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
        for i in range(60):
            time.sleep(0.5)
            if not alive(pid):
                print('процесс завершился за %.1f с' % (i * 0.5 + 0.5))
                break
        else:
            print('!! процесс не завершился за 30 с')
            if args.kill:
                h = kernel32.OpenProcess(1, False, pid)
                if h:
                    kernel32.TerminateProcess(h, 1)
                    kernel32.CloseHandle(h)
                    print('принудительно убит')
                else:
                    print('!! не удалось открыть процесс (права или он уже вышел)')
    else:
        print('окно не найдено (игра не запущена?)')

    time.sleep(2)
    print('сохранение после выхода: %s' % save_info())
    # Q13: старый процесс жив (не закрылся за 30 с, --kill не задан или
    # не помог) - НЕ запускаем второй Kingdom.exe: две игры на одном
    # сейве затирают друг друга.
    # T22: одного окна мало - безголовая сирота (краш окна) не видна
    # find_window: сверяем и список процессов по имени.
    alive_pids = kc_common.process_pids('Kingdom')
    # U3: --kill работал только при найденном окне (ветка WM_CLOSE выше):
    # безголовый процесс (окна нет) оставался живым, скрипт лишь советовал
    # сам себе --kill и возвращал 1. Теперь --kill убивает и по PID.
    if alive_pids and args.kill:
        print('процесс жив без окна/не закрылся - убиваю по PID: %s'
              % ', '.join(str(p) for p in alive_pids))
        for proc_pid in alive_pids:
            subprocess.run(['taskkill', '/F', '/PID', str(proc_pid)],
                           stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL)
        time.sleep(1)
        alive_pids = kc_common.process_pids('Kingdom')
    if find_window() is not None or alive_pids:
        print('!! игра всё ещё запущена%s - новый экземпляр НЕ запускаю '
              '%s'
              % ((' (процессы: %s)' % ', '.join(str(p) for p in alive_pids))
                 if find_window() is None else '',
                 '(kill не помог - права?)' if args.kill else
                 '(для зависшего процесса: restart.py --kill)'))
        return 1
    if args.close:
        return 0

    print('запускаю %s' % GAME_EXE)
    subprocess.Popen([GAME_EXE], cwd=os.path.dirname(GAME_EXE))
    hwnd = None
    for i in range(120):
        time.sleep(1)
        hwnd = find_window()
        if hwnd:
            print('окно появилось через %d с: hwnd=%s' % (i + 1, hwnd))
            break
    if not hwnd:
        print('!! окно не появилось')
        return 1
    time.sleep(3)
    user32.ShowWindow(hwnd, SW_RESTORE)
    # размер и позицию окна не меняем - используем текущие
    r = wt.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(r))
    print('окно: %d,%d %dx%d' % (r.left, r.top, r.right - r.left, r.bottom - r.top))
    return 0


if __name__ == '__main__':
    # Q13: exit-код main() не должен теряться (1 = игра не закрылась/
    # окно не появилось)
    sys.exit(main())
