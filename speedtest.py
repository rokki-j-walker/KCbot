# -*- coding: utf-8 -*-
"""speedtest.py - живая проверка контроллера скорости KCLog5 (DLL-фикса).

С фиксом после меню rate возвращается к ~0.30 (3x пере-применяется).
Без фикса stuck на 1x -> ~0.10.

Требуется ЗАПУЩЕННАЯ игра (окно проверяется до записи speed.txt).
Q11: исходная скорость запоминается и возвращается в finally; ESC шлётся
только при взятом фокусе (иначе закрылось бы чужое окно).
"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import kc_common  # noqa: E402
import bot3  # noqa: E402
import hold  # noqa: E402


def read():
    return bot3.read_state()


def wait_playing(timeout=75.0):
    """По схеме evo: >8 с не-playing -> S на3 с, повтор каждые6 с."""
    t0 = time.time()
    not_playing_since = None
    last_hold = 0.0
    while time.time() - t0 < timeout:
        st = read()
        if st is not None and st.playing:
            return True
        now = time.time()
        if not_playing_since is None:
            not_playing_since = now
        elif now - not_playing_since > 8 and now - last_hold > 6:
            if hold.focus_game():
                hold.send(0x1F, False)
                try:
                    time.sleep(3.0)
                finally:
                    # M9 (B8): Ctrl+C не оставляет S зажатой
                    hold.send(0x1F, True)
                last_hold = now
            not_playing_since = now
    return False


def rate(seconds=6.0):
    """rate при живом playing; None если состояние недоступно."""
    st0 = read()
    if st0 is None or not st0.playing:
        return None
    t0 = time.time()
    time.sleep(seconds)
    st1 = read()
    if st1 is None:
        return None
    dt = st1.time - st0.time
    if dt < 0:
        return None
    return dt / (time.time() - t0)


def rate_retry(seconds=6.0, attempts=3):
    for _ in range(attempts):
        r = rate(seconds)
        if r is not None:
            return r
        time.sleep(2.0)
    return None


def tap_esc():
    hold.send(0x01, False)
    time.sleep(0.15)
    hold.send(0x01, True)


def main():
    kc_common.ensure_utf8_stdout()   # L4: cp1251-пайп не ломает кириллицу
    import argparse
    import gamepath
    ap = argparse.ArgumentParser(
        prog='speedtest.py',
        description='Проверка контроллера скорости KCLog5 (нужна запущенная игра).')
    ap.add_argument('--seconds', type=float, default=6.0,
                    help='длительность одного замера, сек (по умолчанию 6)')
    args = ap.parse_args()
    # Q11: некорректный --seconds (0/nan) - отказ до записи speed.txt.
    # T25: inf тоже сюда (inf > 0 == True, time.sleep(inf) - OverflowError)
    import math
    if not math.isfinite(args.seconds) or args.seconds <= 0:
        print('!! --seconds должен быть конечным > 0, получено: %r'
              % args.seconds)
        return 1
    # D21: путь к speed.txt - из gamepath, а не хардкод Steam-каталога
    gd = gamepath.game_dir()
    if not gd:
        print('!! папка игры не задана (укажите в лаунчере)')
        return 4
    # Q11: игра должна быть запущена ДО записи speed.txt - без неё
    # перезапись файла бессмысленна (и портит настройку пользователя)
    if kc_common.find_window('Kingdom') is None:
        print('!! окно игры не найдено - запустите игру (speed.txt не трогаю)')
        return 4
    spd = os.path.join(gd, 'Kingdom_Data', 'speed.txt')
    # Q11: запоминаем исходную скорость - возвращаем в finally
    old_speed = None
    if os.path.isfile(spd):
        try:
            with open(spd, 'r', encoding='utf-8', errors='replace') as f:
                old_speed = f.read()
        except OSError:
            old_speed = None
    try:
        # S22: атомарно - игра-читатель не увидит пустой файл
        kc_common.atomic_write_text(spd, '3.0')
        time.sleep(2.5)

        if not wait_playing():
            print('FAIL: playing не дождался')
            return 2

        r1 = rate_retry(seconds=args.seconds)
        print('rate BEFORE menu : %s' % ('%.3f' % r1 if r1 else 'None'))
        if r1 is None:
            print('FAIL: замер до меню недоступен')
            return 3

        # Q11: ESC уходит ТОЛЬКО в окно игры - без фокуса закрыли бы
        # чужое активное окно (редактор/чат)
        if not hold.focus_game():
            print('FAIL: фокус игры не взят - ESC не шлю')
            return 5
        tap_esc()                       # открыть меню (timeScale=0)
        time.sleep(2.0)
        if not hold.focus_game():
            print('FAIL: фокус потерян перед вторым ESC - не шлю')
            return 5
        tap_esc()                       # HideMenu() -> timeScale=1f
        time.sleep(2.5)                 # опрос KCLog5: раз в1 с

        r2 = rate_retry(seconds=args.seconds)
        print('rate AFTER  menu : %s   (fix: ~%.2f | bug: ~%.2f)'
              % ('%.3f' % r2 if r2 else 'None', r1, r1 / 3.0))

        if r2 is None:
            print('FAIL: замер после меню недоступен')
            return 3
        if r2 >= r1 * 0.8:
            print('RESULT: FIX CONFIRMED (%.3f -> %.3f)' % (r1, r2))
            return 0
        print('RESULT: SPEED LOST (%.3f -> %.3f)' % (r1, r2))
        return 1
    finally:
        # Q11: исходная скорость возвращается в ЛЮБОМ случае
        try:
            if old_speed is None:
                if os.path.isfile(spd):
                    os.remove(spd)
            else:
                # S22: атомарное восстановление
                kc_common.atomic_write_text(spd, old_speed)
            print('скорость возвращена: %s' % (old_speed or '<нет файла>'))
        except OSError as e:
            print('!! не удалось вернуть скорость: %s' % e)


if __name__ == '__main__':
    sys.exit(main())
