# -*- coding: utf-8 -*-
"""
Эволюция ботов для Kingdom: Classic.

Запуск:
    py evo.py --baseline                    # сделать baseline (один раз)
    py evo.py --pop 50 --rounds 15 --episode 60
    py evo.py --help                        # все опции и диапазоны (D1)

Что делает (D2: актуальное поведение, а не C#-версия):
  - берёт базовую сохранёнку (baseline.dat) - состояние свежей партии;
  - для каждого раунда оценивает POP ботов (50 по умолчанию), по
    eval_repeats эпизодов на геном;
  - каждый бот играет EPISODE ИГРОВЫХ секунд (60 по умолчанию; растёт на
    episode-increment с каждым раундом - D52, игровые секунды);
  - отбор: Pareto по (выживание, очки, экономика) - по умолчанию, либо
    чистые очки (--no-pareto); оптимизатор CEM (по умолчанию) или GA;
  - повторяем ROUNDS раз (15 по умолчанию), лучший геном сохраняется
    в data/best_genome.json.
"""
import argparse
import baseline
import ctypes
import gamepath
import json
import kc_common
import math
import os
import random
import shutil
import subprocess
import sys
import time

if getattr(sys, 'frozen', False):
    HERE = getattr(sys, '_MEIPASS', os.path.dirname(sys.executable))
else:
    HERE = os.path.dirname(os.path.abspath(__file__))
# Папка игры задаётся лаунчером через --game-dir (сохраняется в настройках приложения).
GAME_DIR = ''
# Идёт ли обучение: если да - игра обязана быть закрыта даже при исключении.
_TRAINING = False
# Лог обучения: метки реального времени (ПК) в начале/конце обучения
# бота и обучения в целом (задача 28.11). Путь задаёт main() в
# LOGS_DIR/обучение.log; пишется одновременно в файл и в консоль.
TRAIN_LOG = None
_TLOG_STARTED = False
_TLOG_ENDED = False
_TLOG_REASON = None


def tlog(msg):
    """Метка в лог обучения: '[реальное время] msg' в консоль и в файл."""
    line = kc_common.train_log_line(msg)
    print(line, flush=True)
    if TRAIN_LOG:
        try:
            kc_common.append_line(TRAIN_LOG, line)
        except OSError:
            pass


def tlog_end(reason):
    """Метка конца обучения в целом (идемпотентно - только первая)."""
    global _TLOG_ENDED, _TLOG_REASON
    if _TLOG_STARTED and not _TLOG_ENDED:
        _TLOG_ENDED = True
        _TLOG_REASON = reason
        tlog('=== %s ===' % reason)
# Q14: путь сейва НЕ кэшируется на импорте - gamepath.save_file() глобит
# storage_*_AUTO.dat динамически (после смены версии игры v27 путь другой;
# кэш на импорте копировал baseline в устаревший файл). Используем
# gamepath.save_file() в месте каждого использования (см. restart_game).
# Данные (геномы, история, baseline, логи) - в writable-каталог: в frozen-сборке
# HERE = _MEIPASS, который стирается при пересборке и неписьменен в
# Program Files (аудит S2). В разработке DATA == HERE, поведение прежнее.
DATA = kc_common.data_dir()
SAVES_DIR = os.path.join(DATA, 'saves')
BASELINE = os.path.join(SAVES_DIR, 'baseline.dat')
BEST_GENOME = os.path.join(DATA, 'data', 'best_genome.json')
# P6: score рекорда отдельным файлом рядом с геномом - без него каждый
# прогон начинал сравнение с -1e9 и первым же раундом затирал
# best_genome.json, даже если исторический рекорд был выше
BEST_SCORE = os.path.join(DATA, 'data', 'best_genome_score.json')
HISTORY = os.path.join(DATA, 'data', 'evo_history.json')
BOT = os.path.join(HERE, 'bot3.py')       # ресурс, только чтение
PYTHON = sys.executable


def user32():
    return ctypes.windll.user32


def find_window(title='Kingdom'):
    """Единая реализация - kc_common.find_window (проверка процесса)."""
    return kc_common.find_window(title)


def close_game(timeout=10.0):
    """Закрыть игру и УБЕДИТЬСЯ, что она закрылась. True - закрыта.

    Q25: финальное закрытие идёт через kc_common.close_game (WM_CLOSE ->
    ожидание -> taskkill) - игра успевает сохранить партию («Что не
    ломать» №8); безусловный taskkill остался только в restart_game
    (осознанный быстрый рестарт, см. архитектуру).
    """
    return kc_common.close_game(timeout=timeout)


def launcher_env():
    """Среда для запуска лаунчера - без режима evo и аргументов обучения.

    В frozen-сборке лаунчер выставляет дочернему evo KC_RUN_MODULE=evo и
    KC_EVO_ARGS. Если их не убрать, новый процесс KCbot.exe вместо UI
    снова запустит evo с теми же аргументами - скрытое второе обучение
    (баг 2026-11-23: после «Обучение завершено» бот играл ещё 3 часа).
    """
    env = os.environ.copy()
    for key in ('KC_RUN_MODULE', 'KC_EVO_ARGS', 'KC_FROM_LAUNCHER'):
        env.pop(key, None)
    return env


def wait_window(timeout=90):
    t0 = time.time()
    while time.time() - t0 < timeout:
        # C15: F12 ловится и во время ожидания окна - иначе до ~200 с
        # рестарта была «мёртвая зона» и стоп игнорировался
        if _f12_pressed():
            print('Остановка по F12 (ожидание окна)', flush=True)
            raise SystemExit
        h = find_window()
        if h:
            return h
        time.sleep(1)
    return None


def focus_window(hwnd):
    if not hwnd:
        return False
    fg = user32().GetForegroundWindow()
    cur = ctypes.windll.kernel32.GetCurrentThreadId()
    tid = user32().GetWindowThreadProcessId(fg, None) if fg else 0
    attached = False
    if tid and tid != cur:
        user32().AttachThreadInput(cur, tid, True)
        attached = True
    try:
        user32().ShowWindow(hwnd, 9)
        user32().BringWindowToTop(hwnd)
        user32().SetForegroundWindow(hwnd)
        user32().SetActiveWindow(hwnd)
    finally:
        if attached:
            user32().AttachThreadInput(cur, tid, False)
    return user32().GetForegroundWindow() == hwnd


def hold_s(seconds):
    from hold import send as _send
    _send(0x1F, False)
    try:
        time.sleep(seconds)
    finally:
        # B8: Ctrl+C/исключение не должны оставлять клавишу зажатой
        # глобально (ловушка закрыта в bot3 через Input.release)
        _send(0x1F, True)


def _kill_bot(proc):
    """P5: убить бота-подпроцесс, отпустив клавиши до и после kill.

    proc.kill() не даёт bot3 выполнить finally с Input.release() -
    A/D/S/Shift остаются нажатыми в ОС, и следующий эпизод стартует с
    зажатой клавиши. Идемпотентно, исключения kill не глушатся.
    """
    import hold
    hold.release_bot_keys()
    try:
        proc.kill()
        proc.wait()
    finally:
        hold.release_bot_keys()


def _focus_retry(hwnd, tries=3, delay=0.5):
    """Q29: захват фокуса с повторами. False - фокус не взят.

    Результат focus_window() на старте эпизода раньше игнорировался -
    без фокуса бот ждал захвата до 300 с (bot3.ensure_focus).
    """
    for _ in range(tries):
        if focus_window(hwnd):
            return True
        time.sleep(delay)
    return False


def restart_game():
    """Убить игру, восстановить baseline, запустить игру, дождаться playing=True.

    C14: таймаут playing=True - ИСКЛЮЧЕНИЕ, а не «успех» с зависшим меню:
    иначе эпизод шёл бы на меню/интро, 3 ретрая x ~200 с и штраф. Теперь
    ретрай evo начинает с нового перезапуска.
    C15: F12 ловится во всех циклах ожидания (см. также wait_window).
    Q2: лог после kill НЕ очищается - запоминаем смещение и ждём только
    НОВУЮ полную строку: старая «playing=True» прошлого эпизода иначе
    проходила проверку сразу, функция возвращалась, не убедившись в новом
    процессе, и первые секунды загрузки уходили в game_seconds.
    Q14: путь сейва резолвится здесь (gamepath.save_file(), без кэша).
    """
    if _f12_pressed():
        print('Остановка по F12', flush=True)
        raise SystemExit
    if not GAME_DIR:
        raise RuntimeError('не указана папка игры (--game-dir)')
    subprocess.run(['taskkill', '/F', '/IM', 'Kingdom.exe'],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(2)
    # Q14: свежий путь сейва (версия игры могла смениться с момента импорта)
    save = gamepath.save_file()
    # Q6: копируем только валидный baseline (усечённый портил бы сейв).
    # T1: только в настоящий AUTO-путь - в не-AUTO/бэкап копия уничтожала
    # бы файл, который игра не читает как автосейв. T20: атомарно + сверка
    # размера - обрыв не оставляет усечённый AUTO.
    # U11: не-AUTO путь (fallback S16, AUTO вообще нет) - раньше копия
    # МОЛЧА пропускалась и обучение стартовало не с baseline; теперь
    # строим ожидаемый AUTO-путь (storage_vNN.dat -> storage_vNN_AUTO.dat),
    # а если путь не похож на сейв игры - останавливаем с сообщением.
    if baseline.exists():
        tgt = gamepath.expected_auto_save(save)
        if tgt is None:
            raise RuntimeError(
                '!! не удалось определить AUTO-путь сейва (%s) - копия '
                'baseline невозможна, обучение не стартует не с того сейва'
                % save)
        if tgt != save:
            print('!! сейв не AUTO (%s) - baseline копируется в ожидаемый '
                  'AUTO-путь: %s' % (save, tgt), flush=True)
        kc_common.atomic_copyfile(BASELINE, tgt)
    subprocess.Popen([os.path.join(GAME_DIR, 'Kingdom.exe')],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    hwnd = wait_window(90)
    if not hwnd:
        raise RuntimeError('игра не запустилась')
    time.sleep(8)
    focus_window(hwnd)
    time.sleep(2)
    # ждём пока интро пройдёт и playing станет True (до 90 с).
    # Если игра встала на экран новой игры/интро (подсказка «нажать вниз»,
    # а «вниз» = S) - зажимаем S сами. Достаточно 2-3 с, но зажимаем только
    # после 8 с непрерывного playing=False, чтобы не нажимать во время
    # обычной загрузки (там playing=False бывает пару секунд).
    kcdbg = os.path.join(GAME_DIR, 'Kingdom_Data', 'kcdbg.txt')
    # Q2: граница новых данных - убийство уже прошло, всё новое СЛЕВА от
    # смещения (старые строки с playing=True отбрасываем)
    try:
        log_offset = os.path.getsize(kcdbg)
    except OSError:
        log_offset = 0
    t0 = time.time()
    not_playing_since = None
    last_hold = 0.0
    while time.time() - t0 < 90:
        if _f12_pressed():
            print('Остановка по F12 (интро)', flush=True)
            raise SystemExit
        try:
            size = os.path.getsize(kcdbg)
            with open(kcdbg, 'rb') as f:
                # Q2: лог очищен/пересоздан (cleanup, новая версия) ->
                # читаем весь, иначе - только данные после kill
                f.seek(log_offset if size >= log_offset else 0)
                data = f.read().decode('utf-8', 'replace')
            last = None
            # P4: недописанный хвост не принимаем за playing=True
            for line in kc_common.complete_lines(data):
                if line.startswith('KC|'):
                    last = line
            if last and 'playing=True' in last:
                return hwnd
            if last and 'playing=False' in last:
                now = time.time()
                if not_playing_since is None:
                    not_playing_since = now
                if (now - not_playing_since >= 8.0
                        and now - last_hold >= 6.0):
                    # C8: S зажимаем только при взятом фокусе - иначе
                    # SendInput ушёл бы в чужое активное окно
                    if focus_window(hwnd):
                        hold_s(3.0)
                        print('  интро: зажал S для скипа', flush=True)
                    else:
                        print('  интро: фокус не взят - S не шлю', flush=True)
                    last_hold = time.time()
            else:
                not_playing_since = None
        except Exception:
            pass
        time.sleep(1)
    # C14: таймаут - исключение, чтобы ретрай начал с нового перезапуска
    raise RuntimeError('игра не перешла в playing=True за 90 с '
                       '(меню/интро зависло)')


def load_genome(path):
    with open(path, 'r', encoding='utf-8') as f:
        return json.load(f)


def save_genome(path, g):
    """Атомарная запись (kc_common): обрыв не оставляет битый best_genome."""
    kc_common.atomic_json_dump(path, g)


def load_best_score(default=-1e9):
    """P6: score рекорда из сайдкара best_genome.json.

    Возвращает default, если файла нет/битый/не число - тогда сравнение
    идёт как раньше (с default), но файл генома больше не затирается
    мёртвым ботом (см. pick_round_best).
    """
    try:
        with open(BEST_SCORE, 'r', encoding='utf-8') as f:
            v = json.load(f)
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return default
        v = float(v)
        if not (v == v and v not in (float('inf'), float('-inf'))):
            return default          # NaN/Inf
        return v
    except (OSError, ValueError, TypeError):
        return default


def save_best_score(v):
    """Атомарная запись score рекорда (см. load_best_score)."""
    try:
        kc_common.atomic_json_dump(BEST_SCORE, float(v))
    except Exception as e:
        print('!! не удалось сохранить score рекорда: %r' % (e,),
              file=sys.stderr)


def pick_round_best(results):
    """P6: лучший геном раунда - ТОЛЬКО среди выживших; None, если их нет.

    Раньше здесь стояло `[выжившие] or results`: при раунде без выживших
    в сохранение попадал геном с survival=0, и комментарий «смерть не
    должна попадать в сохранение» нарушался - мёртвый бот затирал рекорд.
    """
    pool = [r for r in results if r.get('survival', 0)]
    if not pool:
        return None
    return max(pool, key=lambda r: r.get('score', -1e9))


_DEFAULT_GENOME_CACHE = None


def default_genome():
    """DEFAULT_GENOME из bot3.py.

    Кэшируется: раньше модуль исполнялся заново при КАЖДОМ клампе мутации
    (importlib + exec 92 КБ ради одного словаря).
    """
    global _DEFAULT_GENOME_CACHE
    if _DEFAULT_GENOME_CACHE is None:
        import importlib.util
        spec = importlib.util.spec_from_file_location('bot3', BOT)
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        _DEFAULT_GENOME_CACHE = dict(m.DEFAULT_GENOME)
    return dict(_DEFAULT_GENOME_CACHE)


# Диапазоны генома. Мутация не должна выворачивать логику бота: отрицательные
# цели найма (нанимать никогда), отрицательные веса покупок, нулевые дистанции.
# Ранее клампился только 5 ключей, остальные уходили за границы (аудит E7).
GENOME_BOUNDS = {
    # пороги и таймауты - строго положительные
    'danger_dist': (0.1, None),
    'flee_dist': (0.1, None),
    'pay_tol': (0.05, None),
    'pay_giveup': (0.1, None),
    'coin_timeout': (0.1, None),
    'sprint_min_dist': (0.0, None),
    'sprint_min_stamina': (0.0, 1.0),
    'pay_black_time': (0.0, None),
    'coin_black_time': (0.0, None),
    # счётчики и пороги - неотрицательные
    'keep_coins': (0, None),
    'low_gold_threshold': (0, None),
    'tax_min_coins': (0, None),
    'tree_prio': (0, None),
    'target_archers': (0, None),
    'target_workers': (0, None),
    'target_farmers': (0, None),
    'target_knights': (0, None),
}


def clamp_genome(g):
    """Вернуть геном, приведённый к допустимым диапазонам.

    За границей диапазона значение заменяется на дефолт (а не отрезается
    краем): так бот получает осмысленный параметр вместо краевого значения.
    Q15: NaN/Inf тоже считаются «плохими» - раньше оба сравнения давали
    False и не-конечное значение проходило clamp как есть.
    """
    out = dict(g)
    defaults = None
    # list(): неизвестный ключ с мусором удаляется из dict во время обхода
    for k, v in list(out.items()):
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            continue
        lo = hi = None
        if k in GENOME_BOUNDS:
            lo, hi = GENOME_BOUNDS[k]
        elif k.startswith('w_'):
            lo, hi = 0, None          # веса покупок (меньше = важнее)
        bad = not math.isfinite(v)
        if lo is not None:
            bad = bad or (v < lo) or (hi is not None and v > hi)
        elif not bad:
            continue                  # неизвестный ключ с конечным числом
        if bad:
            if defaults is None:
                defaults = default_genome()
            if k in defaults:
                out[k] = defaults[k]
            elif lo is not None:
                out[k] = lo
            else:
                out.pop(k, None)      # неизвестный ключ с мусором - убираем
    return out


def sanitize_genome(g):
    """Q15: привести геном к валидному виду (загрузка best/human, сохранение).

    - не-dict/пустой -> default_genome() (пустой best «валиден» и ломал
      CEM: он не мутирует ничего);
    - мерж с дефолтом: недостающие ключи получают осмысленные значения;
    - NaN/Inf/строки/bool -> дефолт (см. clamp_genome);
    - clamp диапазонов.
    """
    base = default_genome()
    if not isinstance(g, dict):
        return dict(base)
    out = dict(base)
    for k, v in g.items():
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            continue
        if math.isfinite(v):
            out[k] = v
    return clamp_genome(out)


def mutate(g, rate=0.15, strength=0.25):
    out = dict(g)
    for k, v in list(g.items()):
        if not isinstance(v, (int, float)) or isinstance(v, bool):
            continue
        if random.random() < rate:
            delta = random.uniform(-strength, strength)
            new = v * (1 + delta)
            if isinstance(v, int) or (isinstance(v, float) and float(v).is_integer() and abs(v) < 100):
                new = int(round(new))
            out[k] = new
    return clamp_genome(out)


def crossover(a, b):
    out = {}
    for k in a:
        out[k] = a[k] if random.random() < 0.5 else b.get(k, a[k])
    return out


# --- D25: единая формула скоринга --------------------------------------------
# Раньше здесь была ПОЛНАЯ КОПИЯ bot3.fitness (~75 строк), и копии УЖЕ разошлись:
#   * regular_buys в evo вычитал только инструменты -> покупка замка получала
#     'buy' ВТОРОЙ раз поверх buy_castle_base/buy_castle_upgrade;
#   * отличались дефолты: coin_collect 5.0 vs 2.0, buy 10.0 vs 5.0,
#     crown_lost -50 vs -40.
# Итог: очки, которые показывал бот (SC=), не совпадали с оценкой эволюции -
# отбор шёл не по той метрике, которую видел пользователь.
#
# Теперь bot3.fitness - единственная точка правды.

_bot3 = None


def _bot3_module():
    """Ленивый импорт bot3: модуль тяжёлый, нужен только для формулы."""
    global _bot3
    if _bot3 is None:
        import bot3
        _bot3 = bot3
    return _bot3


def score_episode(m):
    """Очки эпизода для отбора. Делегирует в bot3.fitness (решение D25)."""
    return _bot3_module().fitness(m)


def _f12_pressed():
    u = ctypes.windll.user32
    return bool(u.GetAsyncKeyState(0x7B) & 0x01)  # F12 toggle bit


# B6: бюджет непрерывающейся паузы на эпизод (секунд). Суммарные паузы
# выше - эпизод завершается принудительно (см. run_episode).
PAUSE_BUDGET = 600.0


def run_episode(genome, episode, restart, generation=1, speed=3.0, log_file=None):
    gpath = os.path.join(DATA, '_tmp_genome.json')
    rpath = os.path.join(DATA, '_tmp_result.json')
    save_genome(gpath, genome)
    for p in (rpath,):
        try:
            os.remove(p)
        except OSError:
            pass
    if _f12_pressed():
        print('Остановка по F12', flush=True)
        raise SystemExit
    if restart:
        try:
            restart_game()
        except Exception as e:
            # C14: неудачный перезапуск (нет окна/playing зависло) - ретрай
            # у evo начнёт с нового перезапуска, а не уронит всю сессию
            # (SystemExit - F12 - сюда не попадает, он выше по иерархии)
            print('    !! перезапуск игры не удался: %r - ретрай' % (e,),
                  flush=True)
            return None
    hwnd = find_window()
    if hwnd:
        # Q29: повторяем захват сразу на старте эпизода; bot3 со своим
        # --own-focus доберётся, если и здесь не вышло
        if not _focus_retry(hwnd):
            print('    !! фокус игры не взят на старте эпизода '
                  '(bot3 повторит сам)', flush=True)
    time.sleep(2)
    lpath = os.path.join(DATA, '_tmp_live.json')
    try:
        os.remove(lpath)
    except OSError:
        pass
    cmd = [PYTHON, BOT, '--genome', gpath, '--episode', str(episode),
           '--result', rpath, '--live-result', lpath, '--own-focus',
           '--generation', str(generation), '--speed', str(speed)]
    if GAME_DIR:
        cmd += ['--game-dir', GAME_DIR]
    if log_file:
        cmd += ['--log-file', log_file]
    # PYTHONUTF8=1: вывод ботов - UTF-8 в любом случае. Без флага (прямой
    # запуск `py evo.py` мимо лаунчера) боты пишут в локальную кодировку,
    # и кириллица превращается в кракозабры у любого читателя-UTF8 (аудит).
    # D15: база - launcher_env(): ребёнок не должен наследовать
    # KC_EVO_ARGS/KC_FROM_LAUNCHER (дух D49 - скрытых вторых запусков нет).
    env = launcher_env()
    env['PYTHONUTF8'] = '1'
    if getattr(sys, 'frozen', False):
        env['KC_RUN_MODULE'] = 'bot3'
        # drop the script path; pass args after exe
        child_cmd = [sys.executable] + cmd[1:]
    else:
        child_cmd = cmd
    # Q28: Popen с ретраем - единичный сбой (файл занят антивирусом,
    # временная недоступность) не должен ронять весь прогон; после 3
    # неудач - None, вызывающий делает штатный ретрай/штраф (B5)
    proc = None
    for attempt in range(3):
        try:
            proc = subprocess.Popen(child_cmd, cwd=HERE, env=env)
            break
        except OSError as e:
            print('    !! запуск бота не удался (%r) - попытка %d/3'
                  % (e, attempt + 1), flush=True)
            time.sleep(2)
    if proc is None:
        return None
    t0 = time.time()
    pause_time = 0.0
    last_iter = time.time()
    # P7: эпизод, прерванный по таймауту/budget пауз (kill), - неполный:
    # без пометки aggregate_evals ставил бы survival=1 (deaths=0) и
    # зависший бот попадал в элиту
    incomplete = False
    try:
        while proc.poll() is None:
            time.sleep(2)
            now = time.time()
            iter_elapsed = now - last_iter
            # F12 - остановить всё (бот, обучение, игра)
            if _f12_pressed():
                print('    !! F12 - остановка', flush=True)
                _kill_bot(proc)
                # убить игру
                subprocess.run(['taskkill', '/F', '/IM', 'Kingdom.exe'],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                raise SystemExit
            # проверяем живой результат: смерть короля - завершаем эпизод
            paused = False
            if os.path.exists(lpath):
                try:
                    with open(lpath, 'r', encoding='utf-8') as f:
                        m_live = json.load(f)
                    paused = m_live.get('paused', False)
                    if m_live.get('deaths', 0) > 0:
                        print('    !! смерть короля - завершаем эпизод', flush=True)
                        _kill_bot(proc)
                        break
                except Exception:
                    pass
            # если бот на паузе - не считаем это время в таймаут
            if paused:
                pause_time += iter_elapsed
                print('    .. пауза (%.0f сек накоплено)' % pause_time, flush=True)
            last_iter = now
            # Таймаут в РЕАЛЬНЫХ секундах: episode задан в игровых, поэтому
            # реальная длительность = episode / скорость (паузы вычитаем).
            sp = min(3.0, max(1.0, speed))   # как в bot3: D7-потолок 3x
            if now - t0 - pause_time > episode / sp + 60:
                incomplete = True           # P7: kill по таймауту
                _kill_bot(proc)
                break
            # B6: непрерывающаяся пауза (F8 не отпускают) не должна вешать
            # эпизод навсегда: пока идёт пауза, основной таймаут вычитывает
            # pause_time и никогда не срабатывает. Wall-потолок с бюджетом
            # пауз - принудительное завершение эпизода.
            if now - t0 > episode / sp + 60 + PAUSE_BUDGET:
                print('    !! пауза/простой %.0f с - завершаю эпизод '
                      'принудительно' % pause_time, flush=True)
                incomplete = True           # P7: kill по wall-потолку
                _kill_bot(proc)
                break
    except KeyboardInterrupt:
        _kill_bot(proc)
        subprocess.run(['taskkill', '/F', '/IM', 'Kingdom.exe'],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        raise
    except SystemExit:
        raise
    except Exception:
        # C16: неожиданное исключение цикла опроса не должно оставлять
        # бота-подпроцесс осиротевшим до его собственного таймаута
        _kill_bot(proc)
        raise
    # читаем результат (финальный или живой)
    for p in (rpath, lpath):
        if os.path.exists(p):
            try:
                with open(p, 'r', encoding='utf-8') as f:
                    m = json.load(f)
                if not isinstance(m, dict):
                    continue
                if m.get('error'):
                    # Заглушка раннего выхода бота (B5): очки не считаем,
                    # штрафной score уже внутри - дальше ретрай/штраф.
                    m['score'] = m.get('score', -1e9)
                else:
                    m['score'] = score_episode(m)
                # Для отбора: пауза искажает эпизод (игра идёт, бот нет).
                m['pause_time'] = pause_time
                m['wall_seconds'] = time.time() - t0
                if incomplete:
                    # P7: kill по таймауту - результат неполный
                    m['incomplete'] = True
                return m
            except Exception as e:
                # S4: чтение/скоринг раньше молча глотались в None - причина
                # исчезала, оставался только «нет результата» в ретрае
                print('!! результат %s не разобран/ошибка скоринга: %r'
                      % (p, e), file=sys.stderr)
    # P7: файл результата не найден/битый - None, вызывающий ретраит
    # (при incomplete таймаут и так не должен считаться успехом)
    return None


def mutation_strength(rnd, args):
    """Сила мутации убывает по раундам: mut_strength * mut_decay^(раунд-1), не ниже mut_min."""
    return max(args.mut_min, args.mut_strength * (args.mut_decay ** (rnd - 1)))


# ---------------------------------------------------------------- CEM / Pareto
def _is_num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _genome_bounds(key, value):
    """Границы ключа генома (те же, что в clamp_genome)."""
    if key in GENOME_BOUNDS:
        return GENOME_BOUNDS[key]
    if key.startswith('w_'):
        return 0, None
    return None, None


def _sigma_for(key, value, sigma0):
    lo, hi = _genome_bounds(key, value)
    if lo is not None and hi is not None:
        span = float(hi - lo)
    else:
        span = max(abs(float(value)) * 2.0, 1.0)
    sigma = max(0.02, span * max(0.02, sigma0))
    if isinstance(value, int):
        sigma = max(0.5, sigma)          # целые не должны «замерзать»
    return sigma


class CEMOptimizer(object):
    """Cross-Entropy Method для непрерывного генома.

    Вместо mutation/crossover: выборка из N(mean, sigma^2), отбор элиты,
    пересчёт mean/sigma по элите. Для целых генов — округление, для
    ограниченных — clamp_genome. Это устойчивее GA на ~31 параметре.
    """

    def __init__(self, mean, sigma0=0.2):
        self.mean = {k: v for k, v in mean.items() if _is_num(v)}
        self.sigma = {k: _sigma_for(k, v, sigma0)
                      for k, v in self.mean.items()}

    def sample(self, n):
        out = []
        for _ in range(max(0, n)):
            g = dict(self.mean)
            for k, v in self.mean.items():
                x = v + random.gauss(0.0, self.sigma[k])
                if isinstance(v, int):
                    x = int(round(x))
                g[k] = x
            out.append(clamp_genome(g))
        return out

    def update(self, ranked, elite_frac=0.5):
        """ranked: список dict с ключом 'genome' (лучшие первыми)."""
        if not ranked:
            return
        n = max(2, int(round(len(ranked) * max(0.05, elite_frac))))
        n = min(n, len(ranked))
        elite = ranked[:n]
        weights = [float(n - i) for i in range(n)]
        wsum = sum(weights)
        for k, old in self.mean.items():
            vals = []
            for r in elite:
                try:
                    vals.append(float(r['genome'][k]))
                except (KeyError, TypeError, ValueError):
                    vals.append(float(old))
            mean = sum(w * v for w, v in zip(weights, vals)) / wsum
            var = sum(w * (v - mean) ** 2
                      for w, v in zip(weights, vals)) / wsum
            sigma = max(_sigma_for(k, mean, 0.02), var ** 0.5)
            if isinstance(old, int):
                mean = int(round(mean))
            self.mean[k] = mean
            self.sigma[k] = sigma
        self.mean = clamp_genome(self.mean)


def economy_value(m):
    """Скаляр «качества экономики» для Pareto-отбора (не для очков)."""
    return (m.get('workers', 0) * 4.0
            + m.get('archers', 0) * 3.0
            + m.get('farmers', 0) * 3.0
            + m.get('knights', 0) * 3.0
            + m.get('tool_buys', 0) * 2.0
            + m.get('tree_chops_with_workers', 0) * 1.5
            + m.get('buildings_with_workers', 0) * 2.0
            + m.get('castle_upgrade_buys_with_workers', 0) * 4.0)


def _dominates(a, b):
    """Pareto-доминирование по (выживание, оценка, экономика).

    C5: по оценке берётся rank_score - у элиты это сглаженная по
    elite_window оценка, у остальных она равна сырой. Без этого
    сглаживание не участвовало в pareto-режиме по умолчанию:
    фронты строились по сырому score («Что не ломать» №7).
    """
    def _sc(x):
        return x.get('rank_score', x.get('score', 0))
    ka = (a.get('survival', 0), _sc(a), a.get('economy', 0))
    kb = (b.get('survival', 0), _sc(b), b.get('economy', 0))
    return (all(x >= y for x, y in zip(ka, kb))
            and any(x > y for x, y in zip(ka, kb)))


def pareto_sort(items):
    """Pareto: сначала ВСЕ выжившие, затем погибшие; внутри — по очкам/экономике.

    Чистый Pareto допускал бота с высокой оценкой, но смертью, в первом
    фронте. Для обучения это плохо: смерть должна быть жёстким минусом.
    """
    groups = [
        [x for x in items if x.get('survival', 0) >= 1],
        [x for x in items if x.get('survival', 0) < 1],
    ]
    ranked = []
    front_no = 0
    for group in groups:
        rest = list(group)
        while rest:
            front = [x for x in rest
                     if not any(_dominates(y, x) for y in rest if y is not x)]
            if not front:                # защита от вырожденного сравнения
                front = [rest[0]]
            for x in front:
                x['pareto_rank'] = front_no
            # C5: внутри фронта сортируем по rank_score - иначе сглаживание
            # оценки элиты (elite_window) не участвовало в pareto-режиме по
            # умолчанию (rank_score читался только в ветке --no-pareto),
            # «Что не ломать» №7. У остальных rank_score == сырой score.
            front.sort(key=lambda x: x.get('rank_score',
                                           x.get('score', 0)),
                       reverse=True)
            ranked.extend(front)
            used = {id(x) for x in front}
            rest = [x for x in rest if id(x) not in used]
            front_no += 1
    return ranked


def aggregate_evals(genome, evals):
    """Свести несколько повторных эпизодов одного генома в одну запись."""
    if not evals:
        return {'score': -1e9, 'score_std': 0.0, 'evals': 0,
                'survival': 0, 'economy': 0.0, 'genome': genome,
                'deaths': 0, 'crown_lost': 0}
    out = {}
    keys = set()
    for m in evals:
        keys.update(m.keys())
    for k in keys:
        if k in ('genome', 'paused'):
            continue
        vals = [m.get(k) for m in evals if _is_num(m.get(k))]
        if vals:
            out[k] = sum(vals) / len(vals)
    scores = [m.get('score', -1e9) for m in evals]
    out['score'] = sum(scores) / len(scores)
    mean = out['score']
    out['score_std'] = (sum((s - mean) ** 2 for s in scores) / len(scores)) ** 0.5
    out['evals'] = len(evals)
    out['deaths'] = sum(m.get('deaths', 0) for m in evals)
    out['crown_lost'] = sum(m.get('crown_lost', 0) for m in evals)
    # P7: неполный эпизод (kill по таймауту/budget) - НЕ выживание:
    # зависший бот не должен получать survival-очки и попадать в элиту
    incomplete = any(bool(m.get('incomplete')) for m in evals)
    out['incomplete'] = 1 if incomplete else 0
    # C4: штрафной эпизод (-1e9) - НЕ выживание: иначе пупавший бот
    # попадал в группу выживших выше честно погибших (deaths=0 в штрафе).
    # L19: ЛЮБОЙ штрафной/неполный повтор из N обнуляет survival целиком -
    # это осознанная консервативная семантика: геном с хотя бы одним
    # проваленным эпизодом не считается «выжившим» (иначе средний score
    # маскировал бы нестабильность), менять только вместе со спекой.
    # S5: потеря короны обнуляет survival ТОЛЬКО если её не подняли
    # обратно. prev_hc стартует с 1, поэтому crown_picked считает именно
    # ВОССТАНОВЛЕНИЯ (0->1), а не первый подбор: подняли всё, что потеряли
    # (picked >= lost) -> эпизод не провальный по короне.
    # T5: в out crown_picked - СРЕДНЕЕ (общий цикл), а crown_lost - СУММА:
    # при eval_repeats>=2 сравнение среднего с суммой ломало recovery
    # (2 эпизода: lost=1/picked=1 + без потерь -> 0.5 >= 1 ложно).
    # Сравниваем СУММЫ по эпизодам; отсутствие ключа (legacy-результат)
    # даёт 0, а не KeyError.
    _picked_vals = [m.get('crown_picked') for m in evals]
    sum_picked = sum(v for v in _picked_vals if _is_num(v))
    crown_recovered = (out['crown_lost'] <= 0
                       or sum_picked >= out['crown_lost'])
    if (incomplete or out['deaths']
            or (out['crown_lost'] and not crown_recovered)
            or min(scores) <= -1e8):
        out['survival'] = 0
    else:
        out['survival'] = 1
    out['economy'] = economy_value(out)
    out['genome'] = genome
    return out



def _pid_alive(pid):
    """Жив ли процесс pid (Windows).

    ВНИМАНИЕ: os.kill(pid, 0) на Windows - это TerminateProcess, а НЕ
    проверка existence! Используем OpenProcess + STILL_ACTIVE (паттерн
    restart.py/baseline.py).
    """
    import ctypes
    import ctypes.wintypes as wt
    try:
        h = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
        if not h:
            return False
        code = wt.DWORD()
        ctypes.windll.kernel32.GetExitCodeProcess(h, ctypes.byref(code))
        ctypes.windll.kernel32.CloseHandle(h)
        return code.value == 259                    # STILL_ACTIVE
    except Exception:
        return False


# T21: handle lock-файла с OS-блокировкой (msvcrt) - живёт до
# _release_lock/выхода процесса; None = блокировка не взята
_lock_fh = None


def _lock_holder_alive(pid):
    """L6: жив ли держатель lock.

    PID переиспользуется ОС: чужой НЕpython-процесс, унаследовавший номер
    мёртвого evo, давал ложный отказ («evo уже запущен»). Сверяем и имя
    образа (python у CLI-прогона, KCbot у frozen); не смогли проверить -
    доверяем PID.
    """
    if not _pid_alive(pid):
        return False
    try:
        return (kc_common._process_is(pid, 'python')
                or kc_common._process_is(pid, 'KCbot'))
    except Exception:
        return True


def _acquire_lock():
    """C6: один прогон evo на машину. Вернуть путь к lock или None.

    Общие файлы обмена _tmp_genome/_tmp_live/_tmp_result пишут оба
    прогона - параллельный второй evo (консоль, CLI) перетирал бы
    результаты первого.

    T21: атомарность даёт OS-блокировка (msvcrt.locking, LK_NBLCK) на
    самом lock-файле, а не гонка «прочитал PID -> подменил -> проверил»:
    раньше два процесса могли оба выполнить os.replace и оба стартовать,
    а повторно использованный PID чужого python давал ложный отказ.
    Блокировка снимается ОС при смерти процесса - краш без чистки не
    оставляет «вечный» lock. PID в файле - только для понятного текста
    отказа. msvcrt недоступен -> None (lock-страховка, не условие).
    """
    global _lock_fh
    path = os.path.join(DATA, 'data', 'evo.lock')
    me = str(os.getpid())
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if _lock_fh is not None:
            return path              # уже держим блокировку (повторный вызов)
        import msvcrt
        fh = open(path, 'a+')
        try:
            # T21: лочим байт в ПОЗИЦИИ 64 (вне зоны PID ~10 байт):
            # эксклюзивная блокировка запрещает чтение залоченного
            # диапазона ДРУГОМУ процессу - PID в позиции 0 должен
            # оставаться читаемым для диагностики/сообщений/тестов.
            # Позиция за EOF файла (0 байт) блокируется разрешённо.
            fh.seek(64)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            # занят ЖИВЫМ процессом (блокировку держит он - мёртвый не
            # держит: ОС снимает при выходе). PID - для сообщения.
            try:
                fh.seek(0)
                holder = int((fh.read() or '0').strip() or 0)
            except (OSError, ValueError):
                holder = 0
            try:
                fh.close()
            except OSError:
                pass
            if holder and holder != os.getpid() and _lock_holder_alive(holder):
                raise SystemExit(
                    '!! evo уже запущен (pid %d): второй параллельный прогон '
                    'перетёр бы общие _tmp_* файлы. Дождитесь первого или '
                    'остановите его.' % holder)
            raise SystemExit(
                '!! evo.lock занят другим процессом - второй параллельный '
                'прогон перетёр бы общие _tmp_* файлы. Дождитесь первого '
                'или остановите его.')
        # U5: блокировка наша (msvcrt LK_NBLCK) - этого достаточно.
        # Раньше здесь шла вторая PID-проверка старого держателя из файла:
        # живой посторонний python-PID в stale lock давал ложный отказ
        # «evo уже запущен», хотя OS-блокировку НИКТО не держал (её бы
        # иначе не взяли). PID в файле - только для диагностики/сообщений
        # в OSError-ветке выше.
        # блокировка наша - PID в файл для диагностики/сообщений
        try:
            fh.seek(0)
            fh.truncate()
            fh.write(me)
            fh.flush()
        except OSError:
            pass
        _lock_fh = fh
        return path
    except SystemExit:
        raise
    except OSError:
        return None            # lock - страховка, не условие работы


def _release_lock(path):
    """Снять lock: закрыть свой fd (снимает msvcrt-блокировку) и удалить
    файл, если в нём наш PID (чужой не трогаем)."""
    global _lock_fh
    # T21: сначала закрываем fd - залоченный файл на Windows не удалить
    # (PermissionError), а блокировка живёт ровно до закрытия handle
    fh, _lock_fh = _lock_fh, None
    if fh is not None:
        try:
            fh.close()
        except OSError:
            pass
    try:
        with open(path, 'r', encoding='utf-8') as f:
            holder = (f.read() or '').strip()
        # удаляем ПОСЛЕ закрытия файла: на Windows remove открытого
        # файла даёт PermissionError (он же молча глотался раньше)
        if holder == str(os.getpid()):
            os.remove(path)
    except OSError:
        pass


def load_starting_best():
    """Загрузить/починить best_genome для старта прогона (P6/Q15/T16).

    Пустой/NaN/неполный геном приводится к валидному (sanitize_genome);
    в этом случае сайдкар рекорда сбрасывается (T16) - иначе рекорд,
    записанный для ДРУГОГО генома, никогда не перебивается. Битый JSON -
    дефолт + запись (сайдкар сбрасывается и там).
    """
    best = None
    if os.path.exists(BEST_GENOME):
        try:
            best = load_genome(BEST_GENOME)
            # C17: тип JSON обязан совпадать с контрактом - строка вместо
            # dict ломала бы раунд уже после _TRAINING=True
            if not isinstance(best, dict):
                raise ValueError('ожидался объект, получен %s'
                                 % type(best).__name__)
            # Q15: NaN/Inf/пустой/неполный геном -> валидный (мерж с
            # дефолтом + clamp); иначе CEM не мутирует ничего, а бот
            # падал int(float()) трейсбеком до записи лога
            clean = sanitize_genome(best)
            if clean != best:
                print('!! best_genome приведён к валидному виду '
                      '(пусто/NaN/неполный)')
                # T16: геном уже НЕ тот, что записывал рекорд (пусто/NaN/
                # неполный) - сайдкар с его высоким score сбрасываем,
                # иначе новый (починенный) геном никогда не перебьёт
                # чужой рекорд и лучший геном не обновится
                try:
                    os.remove(BEST_SCORE)
                    print('  сброшен сайдкар рекорда:', BEST_SCORE)
                except OSError:
                    pass
            best = clean
        except Exception as e:
            # битый JSON не должен убивать всю сессию - откатываемся к дефолту
            print('!! %s не читается (%r) - использую геном по умолчанию'
                  % (os.path.basename(BEST_GENOME), e))
            best = None
    if best is None:
        best = default_genome()
        save_genome(BEST_GENOME, best)
        print('стартовый геном:', BEST_GENOME)
        # P6: сайдкар score относится к удалённому/битому геному -
        # иначе дефолт никогда не перебьёт чужой рекорд
        try:
            os.remove(BEST_SCORE)
        except OSError:
            pass
    return best


def main():
    kc_common.ensure_utf8_stdout()   # кириллица в пайпе = UTF-8, не cp1251
    ap = argparse.ArgumentParser()
    # D19: дефолты как в C#-версии (50/15/20/5) - она давала более полную
    # выборку за раунд; лаунчер передаёт значения явно, поэтому расхождение
    # проявлялось только при прямом запуске.
    ap.add_argument('--pop', type=int, default=50)
    ap.add_argument('--rounds', type=int, default=15)
    ap.add_argument('--episode', type=float, default=60.0,
                    help='длительность эпизода в ИГРОВЫХ секундах')
    # D8: дефолт лаунчера (0.1), а не 0.25 из старого evo.py
    ap.add_argument('--top-percent', type=float, default=0.1,
                    help='доля элиты для отбора (по умолчанию 0.1 = 10%%)')
    ap.add_argument('--elite-window', type=int, default=3,
                    help='сколько последних эпизодов элиты усредняется (сглаживание шума)')
    ap.add_argument('--crossover-rate', type=float, default=0.5,
                    help='доля потомков от скрещивания двух родителей (остальные - мутации)')
    ap.add_argument('--mut-strength', type=float, default=0.15,
                    help='стартовая сила мутации (первый раунд)')
    ap.add_argument('--mut-decay', type=float, default=0.9,
                    help='множитель силы мутации за каждый раунд (0.9 = -10%% за раунд)')
    ap.add_argument('--mut-min', type=float, default=0.03,
                    help='минимальная сила мутации')
    # Новый оптимизатор (2026-11-22): CEM устойчивее GA на ~31 параметре.
    ap.add_argument('--optimizer', choices=('cem', 'ga'), default='cem',
                    help='алгоритм поиска: cem (по умолчанию) или ga')
    ap.add_argument('--eval-repeats', type=int, default=1,
                    help='сколько эпизодов оценивать на геном (2 = меньше шума, x2 время)')
    ap.add_argument('--pareto', dest='pareto', action='store_true', default=True,
                    help='Pareto-отбор по выживанию/очкам/экономике (по умолчанию)')
    ap.add_argument('--no-pareto', dest='pareto', action='store_false',
                    help='сортировать только по очкам')
    ap.add_argument('--cem-sigma', type=float, default=0.2,
                    help='стартовая относительная ширина поиска CEM')
    ap.add_argument('--elite-frac', type=float, default=0.5,
                    help='доля элиты для CEM/Pareto (0.5 = половина популяции)')
    # D7: потолок 3x - на 4x и выше тайминги игры ломаются
    ap.add_argument('--speed', type=float, default=3.0,
                    help='скорость игры, максимум 3x (4x и выше ломает игру)')
    ap.add_argument('--episode-increment', type=float, default=15.0,
                    help='на сколько ИГРОВЫХ секунд увеличивается жизнь '
                         'бота с каждым поколением (A1: дефолт лаунчера/спеки)')
    ap.add_argument('--restart', action='store_true', default=True)
    ap.add_argument('--no-restart', dest='restart', action='store_false')
    ap.add_argument('--baseline', action='store_true',
                    help='сделать baseline из текущей сохранёнки и выйти')
    ap.add_argument('--resetAll', action='store_true',
                    help='сбросить всё обучение: удалить геном, историю, baseline, логи')
    ap.add_argument('--human-genomes', type=str, default=None,
                    help='пути к геномам человека через запятую (human_genome_1.json,...)')
    ap.add_argument('--game-dir', type=str, default=None,
                    help='папка с установленной игрой Kingdom: Classic')
    args = ap.parse_args()
    # D1: единая валидация CLI. Раньше --pop 0 молча работал как 1
    # (human-геном не попадал в выборку), --episode <=0 и
    # --episode-increment <0 не проверялись вовсе, --elite-window <=0
    # ломал срез [-0:], --crossover-rate >1 раздувал популяцию,
    # --elite-frac молча клампился. Теперь - SystemExit с перечнем;
    # диапазоны episode/increment продублированы из UI (VALIDATION_RULES).
    errs = []
    # M3: с pop=1 отбор дегенерирует (элита = весь отбор, CEM/GA без
    # выборки) - проверено живым прогоном, который пришлось останавливать
    if args.pop < 2:
        errs.append('--pop >= 2 (получено %g)' % args.pop)
    if args.rounds < 1:
        errs.append('--rounds >= 1 (получено %g)' % args.rounds)
    if not (10 <= args.episode <= 300):
        errs.append('--episode 10..300 игровых с (получено %g)'
                    % args.episode)
    if not (0 <= args.episode_increment <= 60):
        errs.append('--episode-increment 0..60 игровых с (получено %g)'
                    % args.episode_increment)
    if args.elite_window < 1:
        errs.append('--elite-window >= 1 (получено %g)' % args.elite_window)
    if not (0.0 <= args.crossover_rate <= 1.0):
        errs.append('--crossover-rate 0..1 (получено %g)' % args.crossover_rate)
    if not (0.05 <= args.elite_frac <= 1.0):
        errs.append('--elite-frac 0.05..1 (получено %g)' % args.elite_frac)
    if args.eval_repeats < 1:
        errs.append('--eval-repeats >= 1 (получено %g)' % args.eval_repeats)
    if args.speed <= 0:
        errs.append('--speed > 0 (получено %g)' % args.speed)
    if errs:
        raise SystemExit('!! неверные аргументы evo:\n  - '
                         + '\n  - '.join(errs))
    # C6: один прогон evo - см. _acquire_lock (общие _tmp_* файлы).
    # --help уже вышел внутри parse_args; снятие - через atexit (все
    # возвраты/ SystemExit), краш чистится PID-проверкой следующего старта.
    _lock = _acquire_lock()
    if _lock is not None:
        import atexit
        atexit.register(_release_lock, _lock)

    # D7: жёсткий потолок скорости. Раньше --speed вообще не валидировался -
    # можно было передать хоть 50, и игра ломалась по таймингам.
    if not (1.0 <= args.speed <= 3.0):
        raise SystemExit('!! --speed должен быть от 1 до 3 (на 4x+ игра '
                         'ломается), получено: %s' % args.speed)
    if not (0.0 < args.top_percent <= 1.0):
        raise SystemExit('!! --top-percent должен быть в (0, 1], получено: %s'
                         % args.top_percent)
    # L5: <1 уже отсекает D1-валидация выше (ветка мёртвая - удалена);
    # потолок 5 был молчаливым clamp - теперь с предупреждением
    if args.eval_repeats > 5:
        print('!! --eval-repeats ограничен 5 (было %g)' % args.eval_repeats)
        args.eval_repeats = 5
    if not (0.0 < args.elite_frac <= 1.0):
        args.elite_frac = 0.5

    global GAME_DIR
    GAME_DIR = (args.game_dir or '').strip().strip('"') \
        or (os.environ.get('KCBOT_GAME_DIR') or '').strip() \
        or gamepath.game_dir()

    # Загрузка геномов ручного обучения (только если лаунчер их передал).
    human_genomes = []
    if args.human_genomes:
        for path in args.human_genomes.split(","):
            path = path.strip()
            if not path:
                continue
            if not os.path.isabs(path):
                path = os.path.join(DATA, path)
            if os.path.exists(path):
                try:
                    human_genomes.append(sanitize_genome(load_genome(path)))
                    print("  загружен human геном:", path)
                except Exception as e:
                    # один битый файл не должен ронять всё обучение
                    print("  !! human геном %s не читается (%r) - пропускаю"
                          % (path, e))
    if human_genomes:
        print("  human геномов: %d" % len(human_genomes))

    os.makedirs(SAVES_DIR, exist_ok=True)
    # папка для логов
    log_session = time.strftime('%Y-%m-%d_%H-%M-%S')
    LOGS_DIR = os.path.join(DATA, 'logs', log_session)
    os.makedirs(LOGS_DIR, exist_ok=True)
    # Лог обучения (метки реального времени): файл создаётся первой же
    # меткой - «Обучение начато» (см. tlog).
    global TRAIN_LOG
    TRAIN_LOG = os.path.join(LOGS_DIR, kc_common.TRAIN_LOG_NAME)

    if args.resetAll:
        print('=== сброс всего обучения ===')
        # P8: СНАЧАЛА пересоздаём baseline - и только при успехе чистим
        # историю/геномы. Раньше порядок был обратным: при неудаче
        # baseline история была уже удалена, а baseline оставался старым.
        # ensure(force=True) сам отложит старый autosave в .kcbold и
        # атомарно подменит baseline (BASELINE здесь не удаляем).
        if not baseline.ensure(GAME_DIR, log=print, force=True):
            print('!! baseline не пересоздан - сброс ОТМЕНЁН '
                  '(история, геномы и логи НЕ тронуты)')
            print('=== сброс отменён ===')
            return 1            # T18: неудача -> exit 1, а не 0
        print('  baseline пересоздан')
        # P6: сайдкар score удаляется вместе с геномом
        for f in [BEST_GENOME, BEST_SCORE, HISTORY]:
            try:
                os.remove(f)
                print('  удалён:', f)
            except FileNotFoundError:
                print('  не найден:', f)
            except OSError as e:
                # T26: PermissionError и пр. не должны обрывать сброс
                # на середине - сообщаем и продолжаем чистку
                print('  !! не удалён %s: %s' % (f, e))
        # записи и геномы ручного обучения
        import glob as _glob
        for f in sorted(_glob.glob(os.path.join(DATA, 'data', 'human_*.json'))):
            try:
                os.remove(f)
                print('  удалён:', f)
            except OSError:
                pass
        # очистка папки логов
        logs_dir = os.path.join(DATA, 'logs')
        if os.path.exists(logs_dir):
            shutil.rmtree(logs_dir)
            print('  очищена папка:', logs_dir)
        os.makedirs(logs_dir, exist_ok=True)
        print('=== сброс завершён ===')
        return

    if args.baseline:
        # D32: раньше здесь была только копия УЖЕ существующего сейва, а при
        # его отсутствии - ошибка «запусти сначала новую игру». Теперь
        # baseline.py сам запускает игру и доводит её до автосейва.
        ok = baseline.ensure(GAME_DIR, log=print)
        if not ok:
            print('!! не удалось создать baseline')
            return 1                # S19: неудача -> exit 1, а не 0
        return 0

    if not baseline.exists():
        print('baseline отсутствует - создаю автоматически (D32)...')
        if not baseline.ensure(GAME_DIR, log=print):
            print('!! не удалось создать baseline')
            return 1                # S19

    # Q28: ранняя проверка папки/exe ДО _TRAINING: раньше неверный
    # --game-dir давал pop*rounds*3 эпизодов со штрафами (каждый
    # run_episode падал на Popen/restart), а сбой Popen обрывал прогон
    # уже после установки флага обучения
    if not GAME_DIR:
        print('!! папка игры не указана - обучение не начинаю')
        return 1                # T18: ошибка аргументов -> exit 1
    exe = os.path.join(GAME_DIR, 'Kingdom.exe')
    if not os.path.isfile(exe):
        print('!! не найден файл игры: %s - обучение не начинаю' % exe)
        return 1                # T18

    # С этого момента мы обязаны закрыть игру даже при исключении/Ctrl+C.
    # Раньше main() не был обёрнут в try/finally: RuntimeError или сбой Popen
    # роняли обучение и оставляли Kingdom.exe висеть.
    global _TRAINING, _TLOG_STARTED
    _TRAINING = True

    best = load_starting_best()

    history = []
    if os.path.exists(HISTORY):
        try:
            with open(HISTORY, 'r', encoding='utf-8') as f:
                history = json.load(f)
            # C17: строка/объект вместо списка ломали бы append в раунде
            if not isinstance(history, list):
                raise ValueError('ожидался список, получен %s'
                                 % type(history).__name__)
        except Exception as e:
            print('!! история не читается (%r) - начинаю с пустой' % (e,))
            history = []

    print('=== эволюция: pop=%d rounds=%d episode=%.0f игровых с restart=%s '
          'speed=%gx optimizer=%s evals=%d pareto=%s ===' %
          (args.pop, args.rounds, args.episode, args.restart,
           min(3.0, max(1.0, args.speed)),
           args.optimizer, args.eval_repeats, args.pareto))

    elite = dict(best)
    elite_hist = []
    prev_ranked = []
    # Лучший геном за весь прогон (не только элита последнего раунда):
    # раньше в best_genome.json попадал топ последнего раунда, даже если
    # он слабее абсолютного рекорда.
    overall_best = dict(best)
    # P6: стартовое сравнение - с СОХРАНЁННЫМ рекордом, а не с -1e9
    overall_best_score = load_best_score()
    cem = CEMOptimizer(elite, args.cem_sigma) \
        if args.optimizer == 'cem' else None
    # Метка начала обучения в целом (реальное время ПК, задача 28.11):
    # файл logs/<сессия>/обучение.log создаётся именно здесь.
    _TLOG_STARTED = True
    tlog('=== Обучение начато (поколений=%d, ботов=%d, оценок=%d) ==='
         % (args.rounds, args.pop, args.eval_repeats))
    for rnd in range(1, args.rounds + 1):
        if _f12_pressed():
            print('Остановка по F12')
            tlog_end('Обучение остановлено (F12)')
            subprocess.run(['taskkill', '/F', '/IM', 'Kingdom.exe'],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return
        # формула: episode + episode_increment * поколение
        episode_len = args.episode + args.episode_increment * rnd
        s_now = mutation_strength(rnd, args)
        print('\n--- раунд %d / %d  (время жизни: %.0f игровых с = %.0f реальных с при %gx, сила мутации: %.3f, оптимизатор: %s) ---' %
              (rnd, args.rounds, episode_len,
               episode_len / min(3.0, max(1.0, args.speed)),
               min(3.0, max(1.0, args.speed)), s_now, args.optimizer))
        if cem is not None:
            pop = [dict(elite)] + cem.sample(max(0, args.pop - 1))
        else:
            # старая GA-ветка оставлена для A/B-сравнения
            pop = [dict(elite)]
            if rnd == 1 or not prev_ranked:
                while len(pop) < args.pop:
                    pop.append(mutate(elite, rate=0.2, strength=s_now))
            else:
                tops = prev_ranked[:max(1, int(len(prev_ranked) * args.top_percent))]
                n_cross = int((args.pop - 1) * args.crossover_rate)
                for _ in range(n_cross):
                    pa, pb = random.choice(tops), random.choice(tops)
                    child = crossover(pa['genome'], pb['genome'])
                    pop.append(mutate(child, rate=0.2, strength=s_now))
                while len(pop) < args.pop:
                    parent = random.choice(tops)
                    pop.append(mutate(parent['genome'], rate=0.2, strength=s_now))
        # подмешивание human геномов (вместо худших): заменяем последние N ботов
        if human_genomes:
            n_h = min(len(human_genomes), max(1, args.pop - 1))
            keep = max(1, args.pop - n_h)
            if len(pop) > keep:
                pop = pop[:keep]
            for hg in list(human_genomes)[:n_h]:
                g = dict(hg) if rnd == 1 else mutate(hg, rate=0.1, strength=0.1)
                pop.append(g)
            while len(pop) < args.pop:
                pop.append(mutate(elite, rate=0.2, strength=s_now))
            pop = pop[:args.pop]

        results = []
        for i, g in enumerate(pop, 1):
            _tlog_t0 = time.time()
            tlog('--- Бот %d/%d (поколение %d): обучение начато ---'
                 % (i, len(pop), rnd))
            if _f12_pressed():
                print('Остановка по F12')
                close_game(timeout=5.0)
                return
            evals = []
            for rep in range(args.eval_repeats):
                retries = 0
                m = None
                while retries < 3:
                    print('  [%d/%d] эпизод... (оценка %d/%d, попытка %d)' %
                          (i, len(pop), rep + 1, args.eval_repeats,
                           retries + 1), flush=True)
                    suffix = ('' if args.eval_repeats == 1
                              else '_оценка%d' % (rep + 1))
                    # D15: попытки ретраев раньше перезаписывали один файл
                    attempt = ('_попытка%d' % (retries + 1)) if retries else ''
                    log_path = os.path.join(
                        LOGS_DIR, '%d поколения_%d бота%s%s.log' %
                        (rnd, i, suffix, attempt))
                    m = run_episode(g, episode_len, args.restart,
                                    generation=rnd, speed=args.speed,
                                    log_file=log_path)
                    # T17: bot3 пишет no_data_seconds, но evo его не
                    # потреблял: эпизод с длинным молчанием логгера
                    # (мёртвый KCLog5 / ESC-пауза при timeScale=0)
                    # считался обычным и шёл в отбор. Порог 10 с - ниже
                    # NO_DATA_LIMIT=45: короткий эпизод (~20 реальных с
                    # при 3x) физически не успевает набрать 45.
                    if (m is not None and not m.get('error')
                            and m.get('no_data_seconds', 0) >= 10):
                        m['incomplete'] = True
                    # B5: None (нет файла результата/битый JSON), заглушка
                    # раннего выхода бота и НЕПОЛНЫЙ эпизод (P7: kill по
                    # таймауту/budget) ретраятся как и остальные сбои.
                    # Раньше None давал break сразу - один сбой искажал отбор.
                    if m is None or m.get('error') or m.get('incomplete'):
                        reason = (m.get('error') if m and m.get('error')
                                  else ('эпизод не завершился (таймаут/kill)'
                                        if m and m.get('incomplete')
                                        else 'нет результата'))
                        retries += 1
                        print('    !! %s - перезапуск' % reason, flush=True)
                        m = None
                        if retries < 3:
                            continue
                        break
                    if (m.get('seconds', 0) < 5
                            or (m.get('distance', 0) == 0
                                and m.get('coins_in', 0) == 0)):
                        retries += 1
                        print('    !! бот не контролировал игру '
                              '(seconds=%.1f, dist=%.1f) - перезапуск' %
                              (m.get('seconds', 0), m.get('distance', 0)),
                              flush=True)
                        if retries < 3:
                            continue
                        m = None      # C3: 3 неудачи -> штраф, не сырая оценка
                        break
                    # Пауза F8 делает эпизод несравнимым; пауза из-за потери
                    # фокуса — легитимна (метрики стоят, таймер продлён).
                    # Q3: ручная пауза - по СЧЁТЧИКУ бота (paused_total),
                    # а не по локальному pause_time evo: тот включал
                    # устаревший paused=True из live-файла (запись после
                    # resume шла до 5 с) - пауза 3 с давала manual~6 и
                    # ложный ретрай D40. Fallback на старую формулу, если
                    # paused_total в результате нет (старый бот).
                    manual_pause = max(
                        0.0, m.get('paused_total', m.get('pause_time', 0))
                        - m.get('focus_pause_time', 0))
                    if manual_pause > 2.0:
                        retries += 1
                        print('    !! эпизод с паузой %.0f с - не засчитываем'
                              % manual_pause, flush=True)
                        if retries < 3:
                            continue
                        m = None      # C3: после 3 неудач - штраф (D40)
                        break
                    break
                if m is None:
                    # Штрафной эпизод: survival=0 (C4) - иначе aggregate_evals
                    # считал бы пупавшего бота «выжившим» (deaths=0).
                    m = {'score': -1e9, 'coins_in': 0, 'coins_spent': 0,
                         'buys': 0, 'buildings': 0,
                         'buildings_with_workers': 0, 'citizens': 0,
                         'crown_lost': 0, 'deaths': 0, 'seconds': 0,
                         'survival': 0, 'genome': g}
                m['genome'] = g
                m['eval_index'] = rep + 1
                evals.append(m)
                print('    очки=%.1f coins_in=%.0f spent=%.0f buys=%d '
                      'build=%d cit=%d workers=%.0f crown_lost=%d' %
                      (m.get('score', -1e9), m.get('coins_in', 0),
                       m.get('coins_spent', 0), m.get('buys', 0),
                       m.get('buildings', 0), m.get('citizens', 0),
                       m.get('workers', 0), m.get('crown_lost', 0)),
                      flush=True)
            tlog('--- Бот %d/%d (поколение %d): обучение завершено '
                 '(%.1f с реальных) ---'
                 % (i, len(pop), rnd, time.time() - _tlog_t0))
            agg = aggregate_evals(g, evals)
            results.append(agg)
            print('    итог: очки=%.1f ±%.1f (оценок %d) экономика=%.1f '
                  'выживание=%d' %
                  (agg.get('score', -1e9), agg.get('score_std', 0),
                   agg.get('evals', 0), agg.get('economy', 0),
                   agg.get('survival', 0)), flush=True)

        # --- отбор: Pareto (выживание/очки/экономика) или чистые очки ---
        for r in results:
            r['rank_score'] = r.get('score', -1e9)
        elite_res = results[0] if results else None
        if elite_res and elite_res.get('score', -1e9) > -1e8:
            elite_hist.append(elite_res['score'])
            elite_hist = elite_hist[-args.elite_window:]
            elite_res['rank_score'] = sum(elite_hist) / len(elite_hist)
        if args.pareto:
            ranked = pareto_sort(results)
        else:
            ranked = sorted(results,
                            key=lambda r: r.get('rank_score', -1e9),
                            reverse=True)
        if ranked:
            if ranked[0] is not elite_res:
                elite = dict(ranked[0]['genome'])
                elite_hist = ([ranked[0]['score']]
                              if ranked[0].get('score', -1e9) > -1e8 else [])
            else:
                elite = dict(ranked[0]['genome'])
        prev_ranked = ranked
        # P6: в сохранение попадают ТОЛЬКО выжившие (pick_round_best) -
        # раньше `or results` разрешал геному с survival=0 стать «лучшим»
        round_best = pick_round_best(results)
        if (round_best is not None
                and round_best.get('score', -1e9) > overall_best_score):
            overall_best_score = round_best.get('score', -1e9)
            # Q15: сохраняем только валидный геном (мерж + clamp)
            overall_best = sanitize_genome(round_best.get('genome'))
            # score пишем ВМЕСТЕ с геномом: следующий прогон начнёт
            # сравнение с рекордом, а не с -1e9 (P6)
            save_best_score(overall_best_score)
        save_genome(BEST_GENOME, sanitize_genome(overall_best))
        if cem is not None:
            cem.update(ranked, args.elite_frac)

        for idx, r in enumerate(results, 1):
            history.append({
                'score': r.get('score', -1e9),
                'score_std': r.get('score_std', 0),
                'evals': r.get('evals', 0),
                'survival': r.get('survival', 0),
                'economy': r.get('economy', 0),
                'pareto_rank': r.get('pareto_rank', 0),
                'coins_in': r.get('coins_in', 0),
                'coins_spent': r.get('coins_spent', 0),
                'buys': r.get('buys', 0),
                'buildings': r.get('buildings', 0),
                'buildings_completed': r.get('buildings_completed', 0),
                'buildings_with_workers': r.get('buildings_with_workers', 0),
                'buildings_without_workers': r.get('buildings_without_workers', 0),
                'workers': r.get('workers', 0),
                'archers': r.get('archers', 0),
                'farmers': r.get('farmers', 0),
                'knights': r.get('knights', 0),
                'citizens': r.get('citizens', 0),
                'crown_lost': r.get('crown_lost', 0),
                'crown_picked': r.get('crown_picked', 0),
                'deaths': r.get('deaths', 0),
                'recruited_beggars': r.get('recruited_beggars', 0),
                'tool_buys': r.get('tool_buys', 0),
                'hammer_buys': r.get('hammer_buys', 0),
                'bow_buys': r.get('bow_buys', 0),
                'scythe_buys': r.get('scythe_buys', 0),
                'first_worker': r.get('first_worker', 0),
                'first_archer': r.get('first_archer', 0),
                'castle_base_buys': r.get('castle_base_buys', 0),
                'castle_base_buys_without_workers': r.get('castle_base_buys_without_workers', 0),
                'castle_upgrade_buys': r.get('castle_upgrade_buys', 0),
                'castle_upgrade_buys_with_workers': r.get('castle_upgrade_buys_with_workers', 0),
                'trees_chopped': r.get('trees_chopped', 0),
                'trees_marked': r.get('trees_marked', 0),
                'tree_chops_with_workers': r.get('tree_chops_with_workers', 0),
                'unpicked_coins': r.get('unpicked_coins', 0),
                'inactivity_penalty': r.get('inactivity_penalty', 0),
                'pause_time': r.get('pause_time', 0),
                'focus_pause_time': r.get('focus_pause_time', 0),
                'wall_seconds': r.get('wall_seconds', 0),
                'failed_coin': r.get('failed_coin', 0),
                'failed_buy': r.get('failed_buy', 0),
                'failed_recruit': r.get('failed_recruit', 0),
                'failed_tree': r.get('failed_tree', 0),
                'final_purse': r.get('final_purse', 0),
                'distance': r.get('distance', 0),
                'seconds': r.get('seconds', 0),
                'round': rnd, 'episode': episode_len,
                'bot': idx, 'run': log_session,
                'genome': r.get('genome', {})})
        # атомарно: обрыв в момент записи не должен затирать всю историю
        kc_common.atomic_json_dump(HISTORY, history)
        print('  раунд: лучший=%.1f (топ-3: %s); за прогон=%.1f' %
              (ranked[0].get('score', -1e9) if ranked else -1e9,
               ', '.join('%.1f' % r.get('score', -1e9)
                         for r in ranked[:3]),
               overall_best_score))
        print('  лучший геном сохранён:', BEST_GENOME)

        # время жизни увеличивается по формуле: episode + episode_increment * поколение
        # (уже пересчитывается в начале каждого раунда)

    print('\n=== готово. best_genome.json обновлён ===')

    # закрыть игру после завершения обучения (с проверкой - см. close_game)
    print('Закрытие игры...', flush=True)
    if close_game():
        print('Игра закрыта.', flush=True)
    else:
        print('!! игра НЕ закрылась - закройте её вручную', flush=True)

    # запустить лаунчер после обучения (если включено в настройках)
    try:
        import json as _json
        _appdata = os.environ.get('APPDATA', os.path.expanduser('~'))
        _cfg_path = os.path.join(_appdata, 'KCbot', 'launcher_config.json')
        if not os.path.exists(_cfg_path):
            _cfg_path = os.path.join(DATA, 'data', '.launcher_config.json')
        if os.path.exists(_cfg_path):
            with open(_cfg_path, 'r', encoding='utf-8') as _f:
                _cfg = _json.load(_f)
            # Если обучение запущено из лаунчера, он уже открыт и ждёт
            # завершения — второй лаунчер не нужен.
            if (_cfg.get('launch_after', False)
                    and not os.environ.get('KC_FROM_LAUNCHER')):
                print('Запуск лаунчера...', flush=True)
                # Не наследовать режим evo! Иначе вместо лаунчера
                # запустится ЕЩЁ ОДНО обучение без консоли (см.
                # launcher_env, баг 2026-11-23).
                child_env = launcher_env()
                child_cmd = ([sys.executable] if getattr(sys, 'frozen', False)
                             else [sys.executable,
                                   os.path.join(HERE, 'launcher.py')])
                # DEVNULL: лаунчер не должен наследовать наш stdout - иначе
                # пайп остаётся открытым ПОСЛЕ выхода evo и любая обёртка
                # (pipe/Tee) виснет часами (аудит2026-11-20: команда обучения
                # ждала закрытия пайпа9 часов). CREATE_NO_WINDOW: в dev
                # python.exe не создаёт лишнее окно консоли.
                subprocess.Popen(
                    child_cmd,
                    cwd=HERE,
                    env=child_env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=(0x08000000 if os.name == 'nt' else 0))
    except Exception:
        pass


if __name__ == '__main__':
    _rc = 0
    try:
        _rc = main() or 0            # S19: коды возврата main() не теряются
    except KeyboardInterrupt:
        print('\nОстановлено пользователем (Ctrl+C)')
        tlog_end('Обучение остановлено пользователем (Ctrl+C)')
        _rc = 130
    except SystemExit:
        raise
    except Exception as e:
        print('!! обучение прервано: %r' % (e,))
        tlog_end('Обучение прервано: %r' % (e,))
        raise
    finally:
        # метка конца обучения в целом (реальное время; идемпотентно:
        # конкретная причина выше могла уже записать свою)
        tlog_end('Обучение завершено')
        # игра не должна остаться висеть после падения/прерывания обучения.
        # (при штатном завершении main() уже закрыл игру - повторный taskkill
        #  безвреден)
        if _TRAINING:
            close_game(timeout=5.0)
    sys.exit(_rc)