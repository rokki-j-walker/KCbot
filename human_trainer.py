# -*- coding: utf-8 -*-
"""
human_trainer.py — обучение бота на игре человека.

Запуск:
    py human_trainer.py --sessions 4 --duration 120

Процесс:
  1. Запускает игру (со старта baseline).
  2. Ждёт окно, берёт фокус и скипывает обучение (до 3 попыток S).
  3. Записывает действия игрока (120 сек по умолчанию).
  4. Сохраняет запись.
  5. Перезапускает игру.
  6. Повторяет sessions раз (4 по умолчанию).
  7. Конвертирует записи в геномы.
  8. Сохраняет геномы в human_genome_1..N.json.
  В finally: закрывает игру и возвращает исходную скорость (C7/D14).

После этого можно запустить эволюцию с подмешиванием:
  py evo.py --pop 50 --rounds 15 --episode 60 --human-genomes human_genome_1.json,human_genome_2.json,...
"""
import os
import subprocess
import sys
import time

import gamepath
import kc_common
# Q7: human_trainer вызывает baseline.ensure() (см. _main)
import baseline  # noqa: F401

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = kc_common.data_dir()
# Папка игры НЕ запрашивается на импорте (иначе import human_trainer падает
# и --help невозможен) - резолвится в main().
GAME_DIR = ''
GAME_EXE = ''
# Q14: путь сейва НЕ кэшируем на импорте - gamepath.save_file() глобит
# storage_*_AUTO.dat динамически (после смены версии игры путь другой)
BASELINE = os.path.join(DATA, 'saves', 'baseline.dat')
# состояние записи speed.txt (D14): main() запоминает исходную скорость,
# wrapper main() в finally возвращает её
_speed_file = None
_old_speed = None
_speed_written = False
# T11: тренировка реально началась? main() в finally закрывал игру
# БЕЗУСЛОВНО - --help/--bogus (возврат/исключение ДО первого
# restart_game) закрывали уже запущенную пользователю игру
_training_started = False


def find_window(title='Kingdom'):
    """Единая реализация - kc_common.find_window (проверка процесса)."""
    return kc_common.find_window(title)


def focus_game(hwnd):
    """Вернуть фокус на окно игры: S должен уйти именно в неё.

    Без этого SendInput уходит в окно, активное на момент запуска
    (терминал/редактор/лаунчер) - скип обучения не срабатывал, а 5-секундное
    зажатие S портило текст в чужом окне.
    """
    import ctypes
    u = ctypes.windll.user32
    # трюк с Alt: Windows разрешает SetForegroundWindow, если предварительно
    # снять ограничение через нажатие Alt
    u.keybd_event(0x12, 0, 0, 0)          # Alt down
    u.keybd_event(0x12, 0, 2, 0)          # Alt up
    u.SetForegroundWindow(hwnd)
    u.SwitchToThisWindow(hwnd, True)
    for _ in range(20):
        if u.GetForegroundWindow() == hwnd:
            return True
        time.sleep(0.1)
    return u.GetForegroundWindow() == hwnd


def restart_game():
    """Перезапустить игру со старта baseline (сессии идут с одинакового
    состояния - осознанно: сейв пользователя затирается baseline-копией,
    D14: это поведение задокументировано, а не молчаливое).
    """
    global _training_started
    _training_started = True    # T11: игру взяли под контроль - закроем в finally
    subprocess.run(['taskkill', '/F', '/IM', 'Kingdom.exe'],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(2)
    # Q6: копируем только ВАЛИДНЫЙ baseline (усечённый портил бы сейв).
    # T1: только в настоящий AUTO-путь; T20: атомарно + сверка размера.
    # U11: не-AUTO путь (AUTO вообще нет) - не молчим, а строим ожидаемый
    # AUTO-путь; без него - остановка (обучение пошло бы не с baseline).
    save = gamepath.save_file()
    if baseline.exists():
        tgt = gamepath.expected_auto_save(save)
        if tgt is None:
            raise RuntimeError(
                '!! не удалось определить AUTO-путь сейва (%s) - копия '
                'baseline невозможна, сессия прервана' % save)
        if tgt != save:
            print('!! сейв не AUTO (%s) - baseline копируется в ожидаемый '
                  'AUTO-путь: %s' % (save, tgt), flush=True)
        import kc_common
        kc_common.atomic_copyfile(BASELINE, tgt)
    subprocess.Popen([GAME_EXE], cwd=GAME_DIR,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    # ждём окно; если оно не появилось - прекращаем сессию, а не пишем пустоту
    hwnd = None
    for _ in range(60):
        time.sleep(1)
        hwnd = find_window()
        if hwnd:
            break
    if not hwnd:
        raise RuntimeError('окно игры не появилось за 60 с - сессия прервана')
    if not focus_game(hwnd):
        # C8: без фокуса SendInput ушёл бы в чужое активное окно (редактор,
        # чат) - прерываем, а не шлём ввод вслепую. Игру в finally закроет
        # main (C7).
        raise SystemExit('!! не удалось забрать фокус у окна игры - '
                         'обучение прервано (ввод в чужое окно недопустим)')
    time.sleep(5)
    # Скип обучения: подсказка на экране просит «нажать вниз», а «вниз» = S.
    # Достаточно 2-3 секунд (проверено вживую) - но на всякий случай
    # повторяем, пока игра не перейдёт в playing=True.
    from hold import send as _send
    import bot3
    for _attempt in range(3):
        _send(0x1F, False)
        try:
            time.sleep(3.0)
        finally:
            # M9 (B8): Ctrl+C/исключение не оставляет S зажатой
            _send(0x1F, True)
        time.sleep(1.5)
        st = bot3.read_state()
        if st is not None and st.playing:
            print('  обучение пропущено (попытка %d)' % (_attempt + 1), flush=True)
            break
        print('  игра ещё не началась, повторяю скип', flush=True)
    time.sleep(2)


def record_session(duration, output):
    import bot3
    print('  Запись %d сек...' % duration, flush=True)
    os.makedirs(os.path.dirname(output) or '.', exist_ok=True)
    recording = []
    t0 = time.time()
    last_state = None

    def _save():
        # Q8: атомарно (kc_common) - обрыв не оставляет битый JSON
        kc_common.atomic_json_dump(output, recording)

    try:
        while time.time() - t0 < duration:
            st = bot3.read_state()
            if st is not None:
                entry = {
                    't': round(time.time() - t0, 2),
                    'px': st.px, 'purse': st.purse, 'action': st.action,
                    'pay_state': st.pay_state, 'sel': st.sel.base if st.sel else None,
                    'sel_price': st.sel.price if st.sel else 0, 'hc': st.hc,
                    'day': st.day, 'time': st.time, 'playing': st.playing,
                    'arc': st.arc, 'wrk': st.wrk, 'frm': st.frm, 'knt': st.knt,
                    'wall': st.wall, 'shop': st.shop, 'farm': st.farm,
                    'portal': st.portal, 'enemies': st.enemies,
                    'ground_coins': st.ground_coins,
                }
                # D13: дедупликация сравнивает состояние БЕЗ поля t -
                # иначе (с t) кадры не совпадают никогда и файл рос ~4x
                state_key = {k: v for k, v in entry.items() if k != 't'}
                if last_state is None or state_key != last_state:
                    recording.append(entry)
                    last_state = state_key
            time.sleep(0.25)
    except KeyboardInterrupt:
        # B9: прерывание не должно терять записанную сессию целиком
        print('\n  Прервано (Ctrl+C) - сохраняю частичную запись (%d кадров)...'
              % len(recording), flush=True)
        raise
    finally:
        # Q8: сохраняем в ЛЮБОМ случае (успех, Ctrl+C, исключение цикла)
        _save()
    print('  Записано %d кадров -> %s' % (len(recording), output), flush=True)


def _restore_speed():
    """D14: вернуть скорость игры к исходной (см. main)."""
    if not _speed_written or _speed_file is None:
        return
    try:
        if _old_speed is not None:
            # S22: атомарное восстановление
            kc_common.atomic_write_text(_speed_file, _old_speed)
        else:
            # файла не было - убираем нашу запись, а не оставляем чужую
            os.remove(_speed_file)
    except OSError:
        pass


def main():
    """Точка входа.

    C7: игра НЕ должна пережить обучение - закрывается в finally в
    ЛЮБОМ случае (успех, ошибка, Ctrl+C), в том числе после успеха:
    следующий запуск восстанавливает baseline, сейв последней сессии
    не нужен. D14: скорость возвращается к исходной.
    """
    kc_common.ensure_utf8_stdout()   # C18: cp1251-консоль не ломает кириллицу
    global _training_started
    _training_started = False        # T11: флаг действует в пределах запуска
    try:
        _main()
    finally:
        # T11: закрываем игру ТОЛЬКО если тренировка реально началась -
        # --help/--bogus не должны трогать уже запущенную пользователю игру
        if _training_started:
            try:
                kc_common.close_game()
            except Exception:
                pass
        _restore_speed()


def _main():
    global GAME_DIR, GAME_EXE
    global _speed_file, _old_speed, _speed_written
    # Q12: --help работает ДО запроса настроек; неизвестный флаг -> отказ
    # (ручной парсер раньше молча игнорировал опечатки в флагах)
    _known = {'--sessions', '--duration', '--speed'}
    for _a in sys.argv[1:]:
        if _a in ('--help', '-h'):
            print('обучение на игре человека: py human_trainer.py '
                  '[--sessions N] [--duration SEC] [--speed 1..3]')
            return
        if _a.startswith('--') and _a not in _known:
            raise SystemExit('!! неизвестный аргумент: %s (список: --help)'
                             % _a)
    GAME_DIR = gamepath.require_game_dir()
    GAME_EXE = os.path.join(GAME_DIR, 'Kingdom.exe')
    if not os.path.isfile(GAME_EXE):
        raise SystemExit('!! не найден файл игры: %s' % GAME_EXE)

    sessions = 4
    duration = 120.0
    speed = 1.0
    for i, a in enumerate(sys.argv):
        # M10: опечатка в значении ('--sessions abc') раньше падала
        # ValueError-трейсбеком уже ПОСЛЕ require_game_dir
        try:
            if a == '--sessions' and i + 1 < len(sys.argv):
                sessions = int(sys.argv[i + 1])
            if a == '--duration' and i + 1 < len(sys.argv):
                duration = float(sys.argv[i + 1])
            if a == '--speed' and i + 1 < len(sys.argv):
                speed = float(sys.argv[i + 1])
        except ValueError:
            raise SystemExit('!! неверное значение для %s: %r (ожидается число)'
                             % (a, sys.argv[i + 1])) from None
    # D7: потолок 3x - на 4x и выше тайминги игры ломаются
    if not (1.0 <= speed <= 3.0):
        raise SystemExit('!! --speed должен быть от 1 до 3, получено: %s' % speed)
    # B3: без валидации --sessions 0 (или отрицательное) проходило мимо
    # цикла сессий, created оставался пустым, и cleanup удалял ВСЕ
    # существующие human-геномы прошлых запусков.
    if sessions < 1:
        raise SystemExit('!! --sessions должен быть >= 1, получено: %s' % sessions)
    # T25: nan/inf до действий с игрой: 'nan <= 0' == False - раньше
    # --duration nan проходил и падал уже после restart_game/speed.txt
    import math
    if not math.isfinite(duration) or duration <= 0:
        raise SystemExit('!! --duration должен быть конечным > 0, получено: %s'
                         % duration)

    # Q7: без baseline каждая сессия стартует с предыдущего сейва - геномы
    # несравнимы (разные стартовые состояния). Как в evo: ensure() сам
    # скопирует существующий автосейв или создаст новый (D32).
    if not baseline.ensure(GAME_DIR, log=print):
        raise SystemExit('!! baseline не создан - обучение прервано '
                         '(сессии начались бы с разных состояний)')

    print('=== Обучение на игре человека: %d сессий по %.0f сек (скорость %.1fx) ===' % (sessions, duration, speed))
    os.makedirs(os.path.join(DATA, 'data'), exist_ok=True)
    # записать скорость в файл для игры (D14: исходную запоминаем -
    # main() вернёт её в finally)
    _speed_file = os.path.join(GAME_DIR, 'Kingdom_Data', 'speed.txt')
    _old_speed = None
    _speed_written = False
    try:
        if os.path.isfile(_speed_file):
            with open(_speed_file, 'r', encoding='utf-8',
                      errors='replace') as f:
                _old_speed = f.read()
        # S22: атомарно - игра-читатель не увидит пустой файл
        kc_common.atomic_write_text(_speed_file, str(speed))
        _speed_written = True
        print('Скорость игры: %.1fx (записано в %s)' % (speed, _speed_file))
    except Exception as e:
        print('Не смог записать скорость: %r' % (e,))

    for s in range(1, sessions + 1):
        print()
        print('--- Сессия %d / %d ---' % (s, sessions))
        print('  Запускаю игру...')
        restart_game()
        print('  Игра запущена. Играйте %d секунд!' % duration)
        out = os.path.join(DATA, 'data', 'human_%d.json' % s)
        record_session(duration, out)
        if s < sessions:
            print('  Перезапуск игры для следующей сессии...')
            time.sleep(2)

    print()
    print('=== Конвертация записей в геномы ===')
    # Сначала конвертируем и проверяем результат, и только потом чистим старое:
    # иначе при ошибке конвертера прошлые геномы уже удалены, а новые не созданы.
    import glob as _glob
    created = []
    failed = []
    for s in range(1, sessions + 1):
        inp = os.path.join(DATA, 'data', 'human_%d.json' % s)
        out = os.path.join(DATA, 'data', 'human_genome_%d.json' % s)
        rc = subprocess.run([sys.executable, os.path.join(HERE, 'converter.py'),
                             '--input', inp, '--output', out],
                            cwd=HERE).returncode
        if rc == 0 and os.path.exists(out):
            created.append(out)
            print('  human_genome_%d.json создан' % s)
        else:
            failed.append(s)
            print('  !! human_genome_%d.json НЕ создан (converter.py rc=%s)'
                  % (s, rc))

    if failed:
        raise SystemExit(
            '!! конвертация не удалась для сессий %s - старые геномы НЕ тронуты, '
            'проверьте записи data/human_*.json' % failed)

    # чистим только лишние геномы прошлых запусков (с другим числом сессий).
    # B3: при пустом created старые геномы НЕ трогаем (защита от полного
    # затирания при сбое конвертации - см. проверку failed выше).
    if created:
        keep = set(os.path.basename(p) for p in created)
        for old in _glob.glob(os.path.join(DATA, 'data', 'human_genome_*.json')):
            if os.path.basename(old) not in keep:
                try:
                    os.remove(old)
                    print('  удалён устаревший %s' % os.path.basename(old))
                except OSError:
                    pass

    print()
    print('=== Готово! ===')
    print('Геномы: human_genome_1.json .. human_genome_%d.json' % sessions)
    print('Для эволюции с подмешиванием запустите:')
    print('  py evo.py --pop 50 --rounds 15 --episode 60 --human-genomes human_genome_1.json,human_genome_2.json,...')


if __name__ == '__main__':
    main()