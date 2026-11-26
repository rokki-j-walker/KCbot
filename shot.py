# -*- coding: utf-8 -*-
"""Скриншот окна игры (PrintWindow, фолбэк - ImageGrab)."""
import ctypes
import ctypes.wintypes as wt
import sys
import time

import kc_common
from PIL import Image, ImageGrab

user32 = ctypes.windll.user32
gdi32 = ctypes.windll.gdi32

PW_RENDERFULLCONTENT = 2


def _make_dpi_aware():
    """Физические пиксели для координат окон.

    Без этого Windows отдаёт НЕaware-процессу логические координаты
    (делённые на масштаб125%) - GetWindowRect врёт, и снимок уезжает
    на чужой участок экрана (ловили чат вместо окна лаунчера).
    """
    try:
        # PROCESS_PER_MONITOR_DPI_AWARE =2 (Win8.1+)
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDpiAwarenessContext(-4)
        except Exception:
            pass


def find_window(title='Kingdom'):
    """Единая реализация - kc_common.find_window.

    Раньше здесь НЕ проверялся процесс: скриншот мог снять чужое окно
    с похожим заголовком («Kingdom» в титуле браузера и т.п.).
    """
    return kc_common.find_window(title)


def focus_window(hwnd):
    """Поднять окно на передний план (для фолбэк-снимка)."""
    user32.keybd_event(0x12, 0, 0, 0)               # Alt down - обход
    user32.SwitchToThisWindow(hwnd, True)           # ограничений foreground
    user32.keybd_event(0x12, 0, 2, 0)               # Alt up
    for _ in range(20):
        if user32.GetForegroundWindow() == hwnd:
            return True
        time.sleep(0.05)
    return False


class _BIH(ctypes.Structure):
    _fields_ = [('biSize', wt.DWORD), ('biWidth', wt.LONG),
                ('biHeight', wt.LONG), ('biPlanes', wt.WORD),
                ('biBitCount', wt.WORD), ('biCompression', wt.DWORD),
                ('biSizeImage', wt.DWORD), ('biXPelsPerMeter', wt.LONG),
                ('biYPelsPerMeter', wt.LONG), ('biClrUsed', wt.DWORD),
                ('biClrImportant', wt.DWORD)]


def _printwindow(hwnd):
    """Снимок содержимого окна (не зависит от Z-порядка и перекрытий).

    Возвращает Image или None. Для Unity-окон старых версий работает;
    если кадр оказался полностью чёрным - отказываемся (фолбэк ниже).
    """
    _make_dpi_aware()
    r = wt.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(r))
    w, h = r.right - r.left, r.bottom - r.top
    if w <= 0 or h <= 0:
        return None
    hdc = user32.GetWindowDC(hwnd)
    mem = gdi32.CreateCompatibleDC(hdc)
    bmp = gdi32.CreateCompatibleBitmap(hdc, w, h)
    gdi32.SelectObject(mem, bmp)
    try:
        if not user32.PrintWindow(hwnd, mem, PW_RENDERFULLCONTENT):
            return None
        bih = _BIH()
        bih.biSize = ctypes.sizeof(_BIH)
        bih.biWidth = w
        bih.biHeight = -h                 # top-down
        bih.biPlanes = 1
        bih.biBitCount = 32
        buf = (ctypes.c_ubyte * (w * h * 4))()
        if gdi32.GetDIBits(mem, bmp, 0, h, buf, ctypes.byref(bih), 0) == 0:
            return None
        img = Image.frombuffer('RGB', (w, h), bytes(buf), 'raw', 'BGRX', 0, 1)
        if img.convert('L').getextrema() == (0, 0):
            return None                   # полностью чёрный - не годится
        return img
    finally:
        gdi32.DeleteObject(bmp)
        gdi32.DeleteDC(mem)
        user32.ReleaseDC(hwnd, hdc)


def _grab_screen(hwnd):
    """Фолбэк: снимок экрана в прямоугольнике окна (с подъёмом окна).

    Многоэкранный нюанс: при all_screens=True PIL трактует bbox
    относительно начала ВИРТУАЛЬНОГО экрана (левый верхний монитор,
    SM_XVIRTUALSCREEN=-2048 у пользователя) - наивный bbox с координатами
    primary-монитора уводил снимок на другой монитор (попадал виджет
    чата вместо окна). Переводим абсолютные координаты в виртуальные.
    """
    _make_dpi_aware()
    r = wt.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(r))
    vx = user32.GetSystemMetrics(76)        # SM_XVIRTUALSCREEN
    vy = user32.GetSystemMetrics(77)        # SM_YVIRTUALSCREEN
    box = (r.left - vx, r.top - vy, r.right - vx, r.bottom - vy)
    focus_window(hwnd)
    # D12: запоминаем, был ли окно TOPMOST до нас, и возвращаем ИСХОДНОЕ
    # состояние (раньше всегда сбрасывалось в NOTOPMOST - меняли чужой
    # Z-порядок)
    ex_style = user32.GetWindowLongW(hwnd, -8)          # GWL_EXSTYLE
    was_topmost = bool(ex_style & 0x0008)               # WS_EX_TOPMOST
    user32.SetWindowPos(hwnd, -1, 0, 0, 0, 0, 0x0001 | 0x0002)   # TOPMOST
    try:
        time.sleep(0.15)
        return ImageGrab.grab(bbox=box, all_screens=True)
    finally:
        user32.SetWindowPos(hwnd, -1 if was_topmost else -2, 0, 0, 0, 0,
                            0x0001 | 0x0002)   # вернуть исходный TOPMOST


def main():
    kc_common.ensure_utf8_stdout()   # C18: cp1251-консоль не ломает кириллицу
    # S18: '--help' раньше становился именем файла и скриншот писался
    # в файл с именем "--help"
    if len(sys.argv) > 1 and sys.argv[1] in ('--help', '-h'):
        print('использование: py shot.py [выходной.png] '
              '(по умолчанию shot.png)')
        return 0
    # D12: DPI-aware ДО первого DPI-зависимого вызова (find_window ->
    # GetWindowRect в unaware-процессе отдаёт виртуализированные координаты)
    _make_dpi_aware()
    out = sys.argv[1] if len(sys.argv) > 1 else 'shot.png'
    hwnd = find_window()
    if not hwnd:
        print('окно не найдено')
        return 1
    img = None
    how = 'PrintWindow'
    try:
        img = _printwindow(hwnd)
    except Exception as e:
        print('!! PrintWindow упал: %r' % (e,))
    if img is None:
        # D12: ошибки фолбэка не должны ронять трейсбеком
        how = 'ImageGrab+TOPMOST'
        try:
            img = _grab_screen(hwnd)
        except Exception as e:
            print('!! фолбэк не удался: %r' % (e,))
            return 1
    if img is None:
        print('!! снимок не удался (оба способа)')
        return 1
    try:
        img.save(out)
    except OSError as e:
        print('!! не удалось сохранить %s: %s' % (out, e))
        return 1
    print('окно %s, %s -> %s %s' % (hwnd, how, out, img.size))
    return 0


if __name__ == '__main__':
    sys.exit(main())
