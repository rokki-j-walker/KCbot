# -*- coding: utf-8 -*-
"""difftest.py - дифференциальный тест парсера состояния игры.

Нужен при ЛЮБОЙ правке parse_line/State: даёт зелёный или красный прогон
на реальных данных, а не на выдуманных.

Как работает
------------
1. Собирает реальные строки KC| из <game>/Kingdom_Data/kcdbg.txt
   (последние 2 МБ) и дополняет их синтетическими строками на ветки,
   которых в живых данных нет (cit, sel с ~, pt/fallback, неизвестные
   секции, пустые значения).
2. Разбирает каждую строку и сериализует все поля State.
3. Сравнивает с сохранённым эталоном.

Запуск:
    py difftest.py refresh  # обновить образцы из свежего kcdbg.txt
    py difftest.py ref      # снять эталон ПЕРЕД рефакторингом!
    py difftest.py check    # сравнить текущий код с эталоном
    py difftest.py status   # только покрытие, без сравнения

Любое расхождение = КРАСНЫЙ ПРОГОН, код не отдавать.
"""
import io
import os
import re
import sys
import kc_common

# C19: эталоны и образцы живут В РЕПОЗИТОРИИ (tests/ref/), а не в %TEMP% -
# иначе чистка TEMP теряет золотой файл, и на другой машине тест
# невоспроизводим.
HERE = os.path.dirname(os.path.abspath(__file__))
REF_DIR = os.path.join(HERE, 'tests', 'ref')
SAMPLES = os.path.join(REF_DIR, 'kc_samples.txt')
REF = os.path.join(REF_DIR, 'kc_state_ref.txt')

# секции, которые умеет parse_line - для отчёта о покрытии
KNOWN_SECTIONS = ['sel', 'ps', 'as', 'crown', 'gc', 'camps', 'ports', 'stat',
                  'tow', 'cit', 'kng', 'tool', 'walls', 'farms', 'shops',
                  'pay', 'enm']

# ветки, которых обычно нет в живой игре - добираем синтетикой.
# Q1 (26.11): каждый синтетический кадр теперь содержит playing/purse/hc -
# parse_line отбрасывает кадры без этих полей, и без правки ветки cit/sel/
# tow и т.п. выпали бы из покрытия (валидные формы: pt-блок + day с playing)
SYNTHETIC = [
    'KC|px=1.0,py=2.0|cit:Peasant@12.5:7,Peasant@-4:0|pt:0.00,hp=0,purse=0,hc=1|day=1,time=0.0,playing=True,next=|',
    'KC|px=0.0|cit:Knight@3|pt:0.00,hp=0,purse=0,hc=1|day=2,time=0.0,playing=True,next=|',
    'KC|px=5.0|sel:PayableTree,10@5.5~MyName|pt:0.00,hp=0,purse=0,hc=1|day=3,time=0.0,playing=True,next=|',
    'KC|px=5.0|sel:-|pt:0.00,hp=0,purse=0,hc=1|day=3,time=0.0,playing=True,next=|',
    'KC|px=7.0|pt:1.0,hp=3,purse=7,hc=1|day=4,time=0.0,playing=True,next=|',
    'KC|px=8.0|zzz:abc|pt:0.00,hp=0,purse=0,hc=1|day=5,time=0.0,playing=True,next=|',
    'KC|px=9.0|crown:-|gc:|camps:|pt:0.00,hp=0,purse=0,hc=1|day=6,time=0.0,playing=True,next=|',
    'KC|px=10.0|enm:Troll@3.5:1|pt:0.00,hp=0,purse=0,hc=1|day=7,time=0.0,playing=True,next=|',
    'KC|px=11.0|enm:Ogre@-2.0:0|pt:0.00,hp=0,purse=0,hc=1|day=8,time=0.0,playing=True,next=|',
    'KC|px=12.0|ports:17:3,88:2:1|pt:0.00,hp=0,purse=0,hc=1|day=9,time=0.0,playing=True,next=|',
    'KC|px=13.0|stat:Archer@2.4:1.5,Worker@0.5|pt:0.00,hp=0,purse=0,hc=1|day=10,time=0.0,playing=True,next=|',
    'KC|px=14.0|tow:5.5:1,Peasant@-3:12,Peasant@9|pt:0.00,hp=0,purse=0,hc=1|day=11,time=0.0,playing=True,next=|',
    'KC|px=15.0|kng:2.0:Knight:Idle,3.5|pt:0.00,hp=0,purse=0,hc=1|day=12,time=0.0,playing=True,next=|',
    'KC|px=16.0|tool:Hammer@1.5,Bow@-2|pt:0.00,hp=0,purse=0,hc=1|day=13,time=0.0,playing=True,next=|',
    'KC|px=17.0|walls:1.5:2:0,9.0:1|pt:0.00,hp=0,purse=0,hc=1|day=14,time=0.0,playing=True,next=|',
    'KC|px=18.0|farms:2.5:True,7.0:False|pt:0.00,hp=0,purse=0,hc=1|day=15,time=0.0,playing=True,next=|',
    'KC|px=19.0|shops:Mason@3.0|pt:0.00,hp=0,purse=0,hc=1|day=16,time=0.0,playing=True,next=|',
    'KC|px=20.0|pay:PayableWall,25@4.0~Wall0~1|pt:0.00,hp=0,purse=0,hc=1|day=17,time=0.0,playing=True,next=|',
    'KC|px=21.0|pay:PayableTree,10@5.5~Tree_3|pt:0.00,hp=0,purse=0,hc=1|day=18,time=0.0,playing=True,next=|',
    # ветка меню: playing=False (сохраняем - на ней держится закрытие меню)
    'KC|px=0.0,py=0.0|pt:0.00,hp=0,purse=0,hc=1|playing=False,next=|day=0|',
    'KC|px=-32.75,py=0.125,st=0.5|pt:0.00,hp=0,purse=0,hc=1|day=19,time=0.0,playing=True,next=|',
]


def collect_samples(write=True):
    """Реальные KC| из kcdbg.txt + синтетика на недостающие ветки.

    T15: при нуле реальных строк файл НЕ пишется (иначе refresh
    затирал kc_samples.txt одним мусором до проверки в main).
    """
    import gamepath
    kcdbg = os.path.join(gamepath.game_dir(), 'Kingdom_Data', 'kcdbg.txt')
    real = []
    try:
        size = os.path.getsize(kcdbg)
        with open(kcdbg, 'rb') as f:
            f.seek(max(0, size - 2_000_000))
            data = f.read().decode('utf-8', 'replace')
        lines = kc_common.complete_lines(data)
        if size > 2_000_000 and lines:
            lines = lines[1:]      # первая строка могла быть обрезана seek'ом
        # P4: недописанный хвост kcdbg не попадает в образцы
        for line in lines:
            if line.startswith('KC|'):
                real.append(line)
                if len(real) >= 3000:
                    break
    except OSError:
        pass
    seen = set(real)
    extra = [l for l in SYNTHETIC if l not in seen]
    if real and write:
        os.makedirs(os.path.dirname(SAMPLES), exist_ok=True)
        with io.open(SAMPLES, 'w', encoding='utf-8') as f:
            f.write('\n'.join(real + extra) + '\n')
    return real, extra


def load_samples():
    """Прочитать образцы. НЕ создаёт и НЕ перезаписывает файл (M8).

    Раньше при отсутствии SAMPLES здесь же вызвался collect_samples(),
    который пишет образцы из ТЕКУЩЕГО kcdbg - в check-режиме это
    негласная перезапись золотого файла под актуальное состояние лога.
    Пишет только режим refresh; отсутствие образцов - явная ошибка с
    подсказкой (образцы лежат в репозитории: tests/ref/, C19).
    """
    if not os.path.isfile(SAMPLES):
        print('нет образцов: %s' % SAMPLES)
        print('обновите из свежего kcdbg: py difftest.py refresh '
              '(затем py difftest.py ref на чистом дереве)')
        sys.exit(2)
    with io.open(SAMPLES, encoding='utf-8') as f:
        return [l for l in f.read().split('\n') if l]


def dump_states():
    import bot3
    out, bad, none = [], 0, 0
    for i, line in enumerate(load_samples()):
        try:
            st = bot3.parse_line(line)
        except Exception as e:
            bad += 1
            out.append('%04d EXC %r' % (i, e))
            continue
        if st is None:
            none += 1
            out.append('%04d None' % i)
            continue
        fields = ['%s=%r' % (k, v) for k, v in sorted(vars(st).items())]
        out.append('%04d %s' % (i, ' '.join(fields)))
    return out, bad, none


def coverage():
    """Какие секции/kv реально покрыты образцами."""
    import collections
    sec, kv = collections.Counter(), collections.Counter()
    for line in load_samples():
        for part in line[3:].split('|'):
            m = re.match(r'^([A-Za-z]+):(.*)$', part, re.S)
            if m:
                sec[m.group(1)] += 1
                if m.group(1) == 'KC':
                    for kp in m.group(2).split(','):
                        if '=' in kp:
                            kv[kp.split('=', 1)[0].strip()] += 1
            else:
                sec['<без имени>'] += 1
                for kp in part.split(','):
                    if '=' in kp:
                        kv[kp.split('=', 1)[0].strip()] += 1
    missing = [s for s in KNOWN_SECTIONS if not sec.get(s)]
    print('строк образцов : %d' % len(load_samples()))
    print('покрыто секций : %d из %d' % (len(KNOWN_SECTIONS) - len(missing),
                                         len(KNOWN_SECTIONS)))
    print('   НЕ покрыто  : %s' % (', '.join(missing) if missing else 'нет'))
    print('kv-ключи       : %d' % len(kv))
    return not missing


def main():
    kc_common.ensure_utf8_stdout()   # C18: cp1251-консоль не ломает кириллицу
    mode = sys.argv[1] if len(sys.argv) > 1 else 'check'

    if mode == 'status':
        return 0 if coverage() else 1

    if mode == 'refresh':
        # E5: обновить ОБРАЗЦЫ из свежего kcdbg.txt (эталон не трогаем -
        # после refresh состояния изменятся и нужен новый `ref`)
        real, extra = collect_samples()
        print('образцы обновлены: реальных %d + синтетика %d -> %s'
              % (len(real), len(extra), SAMPLES))
        if not real:
            print('!! реальных строк 0 (kcdbg недоступен) - в образцах '
                  'только синтетика')
            return 1
        print('дальше: py difftest.py ref (на чистом дереве!)')
        return 0

    if mode == 'ref':
        # C19: не снимаем эталон на грязном дереве (узаконил бы поломку)
        kc_common.require_clean_git(HERE, 'снятие эталона difftest')

    # C20: без реальных строк (kcdbg недоступен) тест собрал бы только
    # 21 синтетическую строку и мог бы дать «зелёный» без реальных
    # данных - п.13 ждёт ~336. Явный КРАСНЫЙ, а не тихий пропуск.
    samples = load_samples()
    syn = set(SYNTHETIC)
    real = [l for l in samples if l not in syn]
    if not real and os.environ.get('KCBOT_REF_FORCE') != '1':
        print('КРАСНЫЙ ПРОГОН: реальных строк 0 (kcdbg недоступен) - '
              'сравнение без реальных данных запрещено (п.13 ждёт ~336). '
              'Образцы: %s' % SAMPLES)
        return 1

    states, bad, none = dump_states()

    # Q10: битые строки не легализуются НИ В ref, НИ В check: раньше
    # EXC-строки писались в золото, а check при bad=336/diffs=0 был
    # «зелёным» (парсер сломан целиком - тест доволен)
    if bad:
        print('КРАСНЫЙ ПРОГОН: строк с ошибкой парсинга: %d из %d - '
              'эталон/сравнение не выполняются' % (bad, len(samples)))
        return 1
    if not states:
        print('КРАСНЫЙ ПРОГОН: 0 состояний')
        return 1
    # T15: parse_line -> None для ВСЕХ строк (например, сломан фильтр
    # Director) легализовался как золото «0000 None...» с exit 0.
    # Доля распознанных должна быть ненулевой - иначе красный.
    ok_states = len(states) - none
    if ok_states <= 0:
        print('КРАСНЫЙ ПРОГОН: распознано 0 строк из %d (все None) - '
              'эталон/сравнение не выполняются' % len(states))
        return 1
    if none:
        print('распознано %d из %d (None: %d)'
              % (ok_states, len(states), none))

    if mode == 'ref':
        with io.open(REF, 'w', encoding='utf-8') as f:
            f.write('\n'.join(states))
        coverage()
        print('эталон снят: %d состояний (ошибок парсинга: %d)'
              % (len(states), bad))
        return 0

    if not os.path.isfile(REF):
        print('нет эталона. Снимите ДО рефакторинга: py difftest.py ref')
        return 2

    with io.open(REF, encoding='utf-8') as f:
        ref = f.read().split('\n')

    if len(ref) != len(states):
        print('КРАСНЫЙ ПРОГОН: состояний %d -> %d' % (len(ref), len(states)))
        return 1

    diffs, shown = 0, 0
    for i, (a, b) in enumerate(zip(ref, states)):
        if a != b:
            diffs += 1
            if shown < 5:
                print('  строка %d:\n    эталон: %s\n    сейчас: %s'
                      % (i, a[:280], b[:280]))
                shown += 1
    if bad:
        print('ошибок парсинга: %d' % bad)
    if diffs:
        print('КРАСНЫЙ ПРОГОН: расхождений %d из %d' % (diffs, len(ref)))
        return 1
    print('ЗЕЛЁНЫЙ ПРОГОН: %d строк, 0 расхождений, ошибок парсинга %d'
          % (len(states), bad))
    return 0


if __name__ == '__main__':
    sys.exit(main())
