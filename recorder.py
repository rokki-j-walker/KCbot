# -*- coding: utf-8 -*-
"""
recorder.py — запись состояния игры в JSON (для обучения бота).

Запуск:
    py recorder.py --duration 120 --output human_1.json

Читает kcdbg.txt (пишет вклеенный логгер KCLog5) каждые 0.25 сек.
Фокус окна не нужен - скрипт ничего не нажимает.
"""
import os
import sys
import time

import gamepath
import kc_common

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = kc_common.data_dir()
# Папка игры НЕ запрашивается на импорте (иначе import recorder падает).
# Проверка - в main(), там же берётся путь к kcdbg у bot3.
sys.path.insert(0, HERE)
import bot3


def parse_args(argv=None):
    import argparse
    ap = argparse.ArgumentParser(
        prog='recorder.py',
        description='Запись состояния игры Kingdom: Classic в JSON '
                    '(для последующей конвертации в геном).')
    ap.add_argument('--duration', type=float, default=120.0,
                    help='длительность записи, сек (по умолчанию 120)')
    ap.add_argument('--output', default='human_recording.json',
                    help='выходной файл относительно ПАПКИ ДАННЫХ '
                         '(data_dir(): разработка - папка проекта, '
                         'frozen - %%APPDATA%%\\KCbot; D2), '
                         'по умолчанию human_recording.json')
    return ap.parse_args(argv)


def main():
    kc_common.ensure_utf8_stdout()   # C18: cp1251-консоль не ломает кириллицу
    args = parse_args()
    duration = args.duration
    output = args.output
    # M2: duration <= 0 (и nan) писал пустой [] с exit 0.
    # T25: inf тоже (inf > 0 == True - раньше проходил и вёл к
    # бесконечной записи); отказ - до действий с игрой
    import math
    if not math.isfinite(duration) or duration <= 0:
        raise SystemExit('!! --duration должен быть конечным > 0, получено: %s'
                         % duration)

    if not gamepath.game_dir():
        raise SystemExit(
            'Не найдена папка игры. Укажите её в лаунчере KC Bot '
            '(кнопка «Папка игры») или задайте KCBOT_GAME_DIR.')

    out_path = os.path.join(DATA, output)
    os.makedirs(os.path.dirname(out_path) or '.', exist_ok=True)
    if os.path.exists(out_path):
        print('!! файл %s будет перезаписан' % out_path)

    print('Запись %d секунд -> %s' % (duration, out_path))
    print('Играйте в игру. Запись начнётся через 3 секунды...', flush=True)
    time.sleep(3)

    recording = []
    t0 = time.time()
    last_state = None

    def _save():
        # сохраняем (папка создана в начале main)
        # Q8: атомарно (kc_common) - обрыв не оставляет недописанный JSON,
        # который читатели молча отбрасывают
        try:
            kc_common.atomic_json_dump(out_path, recording)
        except Exception as e:
            raise SystemExit('!! не удалось сохранить запись в %s: %s'
                             % (out_path, e))

    try:
        while time.time() - t0 < duration:
            st = bot3.read_state()
            if st is not None:
                # записываем компактное состояние
                entry = {
                    't': round(time.time() - t0, 2),
                    'px': st.px,
                    'purse': st.purse,
                    'action': st.action,
                    'pay_state': st.pay_state,
                    'sel': st.sel.base if st.sel else None,
                    'sel_price': st.sel.price if st.sel else 0,
                    'hc': st.hc,
                    'day': st.day,
                    'time': st.time,
                    'playing': st.playing,
                    'arc': st.arc,
                    'wrk': st.wrk,
                    'frm': st.frm,
                    'knt': st.knt,
                    'wall': st.wall,
                    'shop': st.shop,
                    'farm': st.farm,
                    'portal': st.portal,
                    'enemies': st.enemies,
                    'ground_coins': st.ground_coins,
                }
                # D13: дедупликация сравниваем БЕЗ поля t - иначе (с t)
                # кадры не совпадают никогда, файл рос ~4x (контракт
                # «01 Архитектура»: дедупликация кадров)
                state_key = {k: v for k, v in entry.items() if k != 't'}
                if last_state is None or state_key != last_state:
                    recording.append(entry)
                    last_state = state_key
            time.sleep(0.25)
    except KeyboardInterrupt:
        # B9: прерывание на 119-й секунде 120-секундной сессии не должно
        # терять всю запись - сохраняем частичный результат и выходим.
        print('\nПрервано (Ctrl+C) - сохраняю частичную запись (%d кадров)...'
              % len(recording), flush=True)
        raise
    finally:
        # Q8: сохраняем в ЛЮБОМ случае (успех, Ctrl+C, исключение цикла) -
        # раньше не-Ctrl+C исключения теряли запись целиком
        _save()
    print('Записано %d кадров в %s' % (len(recording), out_path), flush=True)


if __name__ == '__main__':
    main()