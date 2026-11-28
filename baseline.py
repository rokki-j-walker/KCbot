# -*- coding: utf-8 -*-
"""baseline.py - создание эталонного сейва `saves/baseline.dat`.

Зачем: эволюция перед КАЖДЫМ эпизодом восстанавливает baseline в сейв игры,
чтобы все боты начинали с одинакового состояния (воспроизводимость).

Если baseline нет - раньше evo.py просто падал с ошибкой «запусти сначала
новую игру», и приходилось руками доходить до первой ночи. Теперь бот умеет
сделать это сам.

Логика переноса из C# BaselineBuilder.cs (удалён в Фазе 0, см. коммит
f04830f). Основана на декомпилированной Assembly-CSharp.dll:
  - PersistentManager.GetSavePath("AUTO") = persistentDataPath/storage_*_AUTO.dat
  - Menu.OnButtonNewGame -> подтверждение -> Game.Restart()
  - IntroSequence / Game.AbortIntroAndTutorial() - скип интро
  - Menu.OnButtonSaveAndQuit() -> Save("AUTO") + выход

Запуск отдельно:
    py baseline.py                 # обеспечить baseline
    py baseline.py --force         # пересоздать принудительно
"""
import argparse
import ctypes
import glob
import os
import shutil
import subprocess
import sys
import tempfile
import time

import gamepath
import kc_common
import nrbf

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = kc_common.data_dir()
SAVES_DIR = os.path.join(DATA, 'saves')
BASELINE = os.path.join(SAVES_DIR, 'baseline.dat')

SC_ENTER = 0x1C
SC_ESC = 0x01
SC_S = 0x1F

WM_CLOSE = 0x0010
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32


class RECT(ctypes.Structure):
    _fields_ = [('left', ctypes.c_long), ('top', ctypes.c_long),
                ('right', ctypes.c_long), ('bottom', ctypes.c_long)]


def _default_log(msg):
    print(msg, flush=True)


# U2: строгая валидация сейва. Реальный сейв 26.11: 567 047 Б, заголовок
# потока `00 01 00 00 00 ff ff ff ...`, «Storage» на offset 44, плотность
# ненулевых байт ~0.84 (минимальный 64 КБ-блок ~0.55).
# Слабый критерий «размер >= 4096 + Storage в первых 256» принимал усечённый
# сейв (5 000/20 000/100 000 Б) и `b'Storage' + нули` - такой baseline
# подменял бы рабочий сейв при каждом рестарте эпизода.
_MIN_SAVE_SIZE = 131072          # 128 КБ: реальный 567 КБ; усечённый <= 100 КБ
_SAVE_HEAD = b'\x00\x01\x00\x00\x00'   # заголовок потока (замер 26.11)
_MIN_DENSITY = 0.30              # реальный ~0.84; «Storage+нули» ~0.001


def _baseline_valid(path):
    """Q6/U2/V1: baseline пригоден - полный, структурно целый, похож на сейв.

    Проверки (все - по замеру реального сейва 26.11, 567 047 Б):
      1. размер >= 128 КБ - усечённый до 100 КБ и меньше отсекается;
      2. заголовок потока `00 01 00 00 00 ...` - чужой/мусорный файл
         (в т.ч. `b'Storage' + нули`) не проходит;
      3. «Storage» в первых 256 Б (Q6);
      4. плотность ненулевых байт >= 0.30 - разреженный мусор не проходит;
      5. V1: ПОЛНЫЙ структурный разбор MS-NRBF (nrbf.validate) - записи
         читаются ровно до последнего байта и заканчиваются MessageEnd.
         Порог/плотность НЕ достаточны: префиксы реального сейва
         131 072 / 150 000 / 283 523 / 567 046 Б проходили 1-4, но
         усечённый поток физически не дочитывается до MessageEnd.

    Усечённый/битый файл считать «рабочим» нельзя: он портил бы игровой
    сейв при каждом рестарте эпизода.
    """
    try:
        size = os.path.getsize(path)
        if size < _MIN_SAVE_SIZE:
            return False
        with open(path, 'rb') as f:
            data = f.read()
    except OSError:
        return False
    if not data.startswith(_SAVE_HEAD):
        return False
    if b'Storage' not in data[:256]:
        return False
    # плотность: 1 - доля нулей (data.count быстрее посчёта в цикле)
    if (1.0 - data.count(b'\x00') / len(data)) < _MIN_DENSITY:
        return False
    # V1: структурная целостность BinaryFormatter
    return nrbf.is_valid(data)


def exists():
    """Q6: baseline есть и валиден (раньше - голый isfile)."""
    return _baseline_valid(BASELINE)


def autosave_path():
    """Путь к сейву игры (единая точка правды - gamepath)."""
    return gamepath.save_file()


# ------------------------------------------------------------------- окно/ввод
def find_window(title='Kingdom'):
    """Окно игры. Единая реализация - kc_common.find_window."""
    return kc_common.find_window(title)


def pid_of(hwnd):
    import ctypes.wintypes as wt
    p = wt.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(p))
    return p.value


def alive(pid):
    h = kernel32.OpenProcess(0x1000, False, pid)
    if not h:
        return False
    code = ctypes.wintypes.DWORD()
    kernel32.GetExitCodeProcess(h, ctypes.byref(code))
    kernel32.CloseHandle(h)
    return code.value == 259  # STILL_ACTIVE


def force_focus(hwnd):
    """Забрать фокус: Alt снимает ограничение Windows на SetForegroundWindow."""
    user32.keybd_event(0x12, 0, 0, 0)
    user32.keybd_event(0x12, 0, 2, 0)
    user32.ShowWindow(hwnd, 9)                 # SW_RESTORE
    user32.BringWindowToTop(hwnd)
    user32.SetForegroundWindow(hwnd)
    user32.SetActiveWindow(hwnd)
    for _ in range(20):
        if user32.GetForegroundWindow() == hwnd:
            return True
        time.sleep(0.1)
    return user32.GetForegroundWindow() == hwnd


def tap(sc, hold=0.12):
    """Короткое нажатие клавиши."""
    _key(sc, False)
    try:
        time.sleep(hold)
    finally:
        # B8: Ctrl+C/исключение не оставляет клавишу зажатой
        _key(sc, True)


def hold_key(sc, seconds):
    _key(sc, False)
    try:
        time.sleep(seconds)
    finally:
        _key(sc, True)


def _key(sc, up):
    """Нажатие/отпускание через SendInput (scan-код)."""
    import bot3
    bot3._send(sc, up)


def window_rect(hwnd):
    r = RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(r)):
        return None
    return r


def click(x, y):
    user32.SetCursorPos(int(x), int(y))
    time.sleep(0.2)
    user32.mouse_event(MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
    try:
        time.sleep(0.1)
    finally:
        # S20: Ctrl+C между DOWN и UP оставлял ЛКК зажатой навсегда
        user32.mouse_event(MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
    time.sleep(0.4)


def read_state(game_dir):
    """Последняя строка KC| из kcdbg.txt (без проверки свежести: игра только
    что запустилась, логгер может ещё не писать)."""
    import bot3
    path = os.path.join(game_dir, 'Kingdom_Data', 'kcdbg.txt')
    try:
        size = os.path.getsize(path)
        if size == 0:
            return None
        with open(path, 'rb') as f:
            f.seek(max(0, size - 262144))
            data = f.read().decode('utf-8', 'replace')
    except OSError:
        return None
    last = None
    # P4: недописанный хвост не принимаем за полный кадр
    for line in kc_common.complete_lines(data):
        if line.startswith('KC|'):
            last = line
    try:
        return bot3.parse_line(last) if last else None
    except Exception:
        return None


def close_game(log=_default_log, timeout=30):
    """Мягкое закрытие: WM_CLOSE -> ожидание -> принудительно."""
    hwnd = find_window()
    if not hwnd:
        return True
    pid = pid_of(hwnd)
    user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
    for i in range(int(timeout * 2)):
        time.sleep(0.5)
        if not alive(pid):
            log('  игра закрыта за %.1f с' % ((i + 1) * 0.5))
            return True
    log('  !! игра не закрылась за %d с - убиваю' % timeout)
    try:
        subprocess.run(['taskkill', '/F', '/IM', 'Kingdom.exe'],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        pass
    time.sleep(2)
    return find_window() is None


def wait_window(seconds, log=_default_log):
    t0 = time.time()
    while time.time() - t0 < seconds:
        hwnd = find_window()
        if hwnd:
            return hwnd
        time.sleep(0.5)
    return None


# ------------------------------------------------------------ основной сценарий
def has_autosave():
    p = autosave_path()
    try:
        return os.path.isfile(p) and os.path.getsize(p) > 0
    except OSError:
        return False


def autosave_snapshot():
    """P8: снимок (mtime, size) автосейва; None - файла нет."""
    try:
        st = os.stat(autosave_path())
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def autosave_is_new(snap):
    """P8: сейв появился/изменился относительно снимка до запуска игры.

    Одного has_autosave() мало: он проверяет только «файл есть и size>0»
    и принимал СТАРЫЙ сейв за «появившийся» (create_new_game_save не
    выбирает «New Game» - игра продолжает старую партию).
    """
    now = autosave_snapshot()
    if now is None:
        return False
    return snap is None or now != snap


def _install_baseline(src, log=_default_log):
    """P8: атомарная копия сейва в baseline с проверкой размера.

    Оборванная/нулевая копия не подменяет baseline (temp + os.replace).
    T9: temp валидируется (_baseline_valid) ДО os.replace - источник в
    1 Б / мусор не становится «рабочим» baseline (ensure() раньше
    мог вернуть True, а exists() - False).
    """
    try:
        os.makedirs(SAVES_DIR, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix='.kcbtmp', suffix='.dat',
                                   dir=SAVES_DIR)
        os.close(fd)
        shutil.copyfile(src, tmp)
        sz = os.path.getsize(tmp)
        if sz == 0 or sz != os.path.getsize(src):
            raise OSError('скопированная копия не совпала по размеру (%d)'
                          % sz)
        # T9: содержимое копии - валидный сейв, а не «Storage+нули»
        # или усечённый файл источника
        if not _baseline_valid(tmp):
            raise OSError('скопированная копия не прошла валидацию сейва '
                          '(%d Б)' % sz)
        # Q6: битый/усечённый старый baseline - в карантин (не теряем и
        # не оставляем вместо нормального файла); выполняется только после
        # успешной валидации КОПИИ
        if os.path.isfile(BASELINE) and not _baseline_valid(BASELINE):
            try:
                os.replace(BASELINE, BASELINE + '.bad')
                log('битый baseline отложен в карантин: %s.bad' % BASELINE)
            except OSError as e:
                log('!! карантин baseline не удался: %s' % e)
        os.replace(tmp, BASELINE)
        return True
    except (OSError, IOError) as e:
        log('!! не удалось скопировать сейв: %s' % e)
        try:
            os.remove(tmp)
        except (OSError, UnboundLocalError):
            pass
        return False


def ensure(game_dir=None, log=_default_log, force=False):
    """Гарантировать наличие baseline. True = baseline готов.

    1. Уже есть -> ок
    2. Есть сейв игры -> копируем его
    3. Нет ни того, ни другого -> сами проигрываем игру до автосейва

    P8 (force): старый автосейв откладывается в .kcbold ДО запуска новой
    игры - иначе has_autosave() видел его сразу и в baseline копировался
    СТАРЫЙ сейв. Снимок (mtime, size) дополнительно фиксирует, что сейв
    реально новый; при неудаче старый сейв возвращается на место.
    """
    if exists() and not force:
        log('baseline уже существует: %s' % BASELINE)
        return True

    game_dir = game_dir or gamepath.require_game_dir()
    exe = os.path.join(game_dir, 'Kingdom.exe')
    if not os.path.isfile(exe):
        log('!! не найден файл игры: %s' % exe)
        return False

    os.makedirs(SAVES_DIR, exist_ok=True)
    src = autosave_path()

    # U10: крах между «отложил в .kcbold» и созданием нового сейва мог
    # оставить AUTO отсутствующим, а ЕДИНСТВЕННЫЙ сейв пользователя - в
    # .kcbold. save_file() его не видит (T1 исключает .kcbold из glob),
    # и раньше ensure() молча игнорировал отложенный сейв и запускал
    # новую игру. Восстанавливаем на место; если не вышло или лежит
    # .kcbold другой версии - явно сообщаем путь, а не молчим.
    if not os.path.isfile(src):
        kcbolds = [src + '.kcbold']
        try:
            kcbolds += sorted(glob.glob(
                os.path.join(os.path.dirname(src), 'storage_*_AUTO.dat.kcbold')))
        except OSError:
            pass
        seen = set()
        for bak in kcbolds:
            if bak in seen or not os.path.isfile(bak):
                continue
            seen.add(bak)
            try:
                if os.path.abspath(bak) == os.path.abspath(src + '.kcbold'):
                    os.replace(bak, src)
                    log('отложенный автосейв восстановлен после сбоя: %s' % src)
                else:
                    # чужая версия - не подменяем путь молча, но и не теряем
                    log('!! AUTO-сейва нет, но рядом лежит отложенный: %s '
                        '(восстановите вручную или удалите)' % bak)
            except OSError as e:
                log('!! не удалось восстановить отложенный автосейв (%s): %s'
                    % (bak, e))

    if os.path.isfile(src) and not force:
        if _install_baseline(src, log):
            log('baseline создан из существующего сейва: %s' % src)
            return True
        # копия не удалась - идём ниже: играем новую игру

    # P8: force (или неудачная копия) - старый сейв мешает отличить
    # «новый» от старого: откладываем в сторону, при неудаче вернём
    old_bak = None
    if os.path.isfile(src):
        old_bak = src + '.kcbold'
        try:
            os.replace(src, old_bak)
            log('старый автосейв отложен: %s' % old_bak)
        except OSError as e:
            log('!! не удалось отложить старый автосейв: %s' % e)
            return False
    snap = autosave_snapshot()          # None: файла уже нет

    def _restore_old():
        # T1: при сбое/исключении в create_new_game_save на месте мог
        # остаться ЧАСТИЧНЫЙ новый AUTO - откладываем его в .bad (он битый,
        # игра стартовала бы с него), затем возвращаем старый сейв.
        if os.path.isfile(src):
            try:
                os.replace(src, src + '.bad')
                log('неполный новый автосейв отложен: %s.bad' % src)
            except OSError as e:
                log('!! не удалось отложить неполный автосейв: %s' % e)
        if old_bak and not os.path.isfile(src):
            try:
                os.replace(old_bak, src)
                log('старый автосейв возвращён: %s' % src)
            except OSError as e:
                log('!! старый сейв остался отложенным (%s): %s'
                    % (old_bak, e))

    log('сейв не найден - запускаю новую игру для создания сохранения')
    try:
        created = create_new_game_save(game_dir, log)
    except BaseException:
        # T1: Popen/OSError/Ctrl+C/SystemExit - старый сейв обязан
        # вернуться, иначе save_file() отдаёт ...AUTO.dat.kcbold и
        # следующая копия baseline затирает ЕДИНСТВЕННУЮ копию сейва
        # пользователя; исключение летит наверх (возврата нет)
        _restore_old()
        raise
    if not created:
        _restore_old()
        return False

    if not autosave_is_new(snap):
        # P8: «появился» старый файл (или не появился новый) - не копируем
        log('!! новый сейв не появился: %s' % src)
        _restore_old()
        return False
    if not _install_baseline(src, log):
        # новый сейв есть - старый остаётся в .kcbold (не затираем новый)
        return False
    log('baseline создан: %s' % BASELINE)
    if old_bak:
        log('старый сейв сохранён рядом: %s' % old_bak)
    return True


def create_new_game_save(game_dir, log=_default_log):
    """Сыграть новую игру до автосейва (после первой ночи).

    P8: «новизна» сейва проверяется по снимку (mtime, size) до запуска,
    а не по одному «файл есть» - см. autosave_is_new. Вызывается только
    из ensure(), который ДО этого откладывает старый сейв в .kcbold.
    """
    speed_file = os.path.join(game_dir, 'Kingdom_Data', 'speed.txt')
    old_speed = None
    speed_written = False
    snap = autosave_snapshot()
    try:
        if find_window():
            log('закрываю висящую игру...')
            close_game(log)
            time.sleep(2)

        # ускоряем игру - быстрее дойти до автосейва
        try:
            if os.path.isfile(speed_file):
                with open(speed_file, 'r', encoding='utf-8', errors='replace') as f:
                    old_speed = f.read()
            # S22: атомарно - игра не увидит пустой/обрезанный файл
            kc_common.atomic_write_text(speed_file, '8')
            speed_written = True
        except OSError as e:
            log('  !! не удалось записать скорость: %s' % e)

        exe = os.path.join(game_dir, 'Kingdom.exe')
        log('запускаю игру (новая игра начнётся автоматически)...')
        subprocess.Popen([exe], cwd=game_dir)

        hwnd = wait_window(90, log)
        if not hwnd:
            log('!! окно игры не появилось за 90 с')
            return False
        time.sleep(6)                       # сплэш + загрузка

        # несколько попыток: Enter (закрыть меню) + удержание S (скип обучения)
        for attempt in range(6):
            focused = force_focus(hwnd)
            log('  попытка %d: фокус=%s' % (attempt + 1, 'да' if focused else 'нет'))
            if not focused:
                # C8: без фокуса SendInput ушёл бы в чужое активное окно
                # (редактор/чат) - ввод не шлём, повторяем попытку
                log('    фокус не взят - ввод не шлю (C8)')
                time.sleep(1.0)
                continue
            tap(SC_ENTER, 0.12)
            time.sleep(0.6)
            # Скип обучения: подсказка просит «нажать вниз» = клавиша S,
            # держать 2-3 секунды (проверено вживую; 5 с избыточно).
            hold_key(SC_S, 3.0)
            time.sleep(1.0)
            st = read_state(game_dir)
            if st is not None:
                log('    состояние: playing=%s day=%s purse=%s'
                    % (st.playing, st.day, st.purse))
            if autosave_is_new(snap):
                log('  автосейв появился')
                break
            if st is not None and st.playing and st.day >= 1:
                log('  игра началась')

        # запасной путь: Esc -> меню -> SAVE + QUIT (кнопка внизу слева)
        if not autosave_is_new(snap):
            log('автосейва нет - пробую SAVE + QUIT из меню')
            try:
                if not force_focus(hwnd):
                    # C8: клик вслепую ушёл бы в чужое окно
                    log('  фокус не взят - SAVE+QUIT пропускаю (C8)')
                else:
                    tap(SC_ESC, 0.12)
                    time.sleep(1.2)
                    h2 = find_window()
                    r = window_rect(h2) if h2 else None
                    # C8: кликаем только когда окно действительно в фокусе
                    # (фокус могли отнять за 1.2 с ожидания)
                    fg = user32.GetForegroundWindow() if h2 else 0
                    if r and fg == h2:
                        w = r.right - r.left
                        h = r.bottom - r.top
                        x = r.left + int(w * 0.125)     # 12.5% ширины
                        y = r.top + int(h * 0.686)      # 68.6% высоты
                        log('  нажимаю SAVE + QUIT (%d,%d)' % (x, y))
                        click(x, y)
                        time.sleep(4.0)
                    else:
                        log('  окно не в фокусе - не кликаю (C8)')
            except Exception as e:
                log('  !! не удалось нажать SAVE + QUIT: %s' % e)

        # ждём автосейв (появляется после первой ночи)
        log('жду автосейв (после первой ночи, до 4 минут)...')
        for i in range(240):
            if autosave_is_new(snap):
                break
            if i % 30 == 0:
                log('  ожидание... %d с' % i)
            time.sleep(1.0)

        if autosave_is_new(snap):
            log('сейв найден, закрываю игру...')
            close_game(log)
            return True

        log('!! сейв не появился за 4 минуты')
        return False
    finally:
        # B7: любой выход (успех, таймаут, исключение, Ctrl+C) возвращает
        # скорость и закрывает игру. Раньше восстановление было только на
        # успешном пути (дубль с finally), а при old_speed is None значение
        # 8 оставалось в speed.txt - следующий запуск игры шёл на 8x (обход
        # потолка D7), а игра висела (аудит B7).
        if speed_written:
            try:
                if old_speed is None:
                    # файла не было - убираем наш «8», а не пишем 1.0
                    os.remove(speed_file)
                else:
                    # S22: атомарное восстановление
                    kc_common.atomic_write_text(speed_file, old_speed)
            except OSError:
                pass
        try:
            close_game(log)    # идемпотентно: игра уже закрыта - no-op
        except Exception:
            pass


def main(argv=None):
    kc_common.ensure_utf8_stdout()   # C18: cp1251-консоль не ломает кириллицу
    ap = argparse.ArgumentParser(
        prog='baseline.py',
        description='Создать saves/baseline.dat (эталонный сейв для эволюции).')
    ap.add_argument('--game-dir', default=None,
                    help='папка игры (по умолчанию - из настроек лаунчера)')
    ap.add_argument('--force', action='store_true',
                    help='пересоздать baseline, даже если он уже есть')
    args = ap.parse_args(argv)

    game_dir = (args.game_dir or '').strip().strip('"') or gamepath.game_dir()
    if not game_dir:
        raise SystemExit(
            'Не найдена папка игры. Укажите её в лаунчере KC Bot '
            '(кнопка «Папка игры») или задайте KCBOT_GAME_DIR.')

    ok = ensure(game_dir, force=args.force)
    return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main())
