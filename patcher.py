# -*- coding: utf-8 -*-
"""patcher.py — патчинг Assembly-CSharp.dll на чистом Python.

Заменяет tools/patch.exe (C#, Mono.Cecil) — решение D22.

Что делает патч
---------------
В начало тела метода `Director.Update()` вставляется инструкция

    call  KCDbg::Tick()

то есть строка `KCLog5.dll` подключается к Assembly-CSharp, и логгер пишет
состояние игры в `kcdbg.txt` (именно его читает bot3.py).

Как устроен пересбор (почему всё так сложно)
--------------------------------------------
Вставка требует ТРЁХ новых строк метаданных:
    AssemblyRef "KCLog5", TypeRef "KCDbg", MemberRef "Tick".
Их нельзя вставить «между» существующими, не сдвинув номера строк, на которые
ссылается существующий IL. Поэтому:

  * новые строки добавляются В КОНЕЦ своих таблиц -> номера старых не меняются;
  * таблица `#~` пересобирается целиком (копия всех таблиц +3 новые строки)
    и записывается в НОВОЕ место, т.к. вставиться в старое нельзя;
  * `#Strings` тоже пересобирается (туда добавляются 3 строки: KCDbg, KCLog5,
    Tick) и уезжает вслед за `#~`;
  * оба новых потока пишутся в секцию `.reloc`, которая последняя в файле и
    заканчивается ровно на EOF -> её просто наращиваем;
  * у `.reloc` снимается флаг DISCARDABLE, иначе загрузчик может выгрузить
    наши метаданные;
  * новое тело метода (262 байта) пишется в свободный хвост секции `.text`
    (444 байта непокрытого raw-данными) с расширением VirtualSize;
  * RVA тела метода и заголовки потоков обновляются на месте.

Ничего существующего не переносится: RVAs, номера строк и смещения всех
старых объектов остаются валидными.

Использование
-------------
    py patcher.py --status            # пропатчена ли игра
    py patcher.py --patch             # пропатчить (спросит про бэкап)
    py patcher.py --patch --no-backup # пропатчить без бэкапа
    py patcher.py --unpatch           # вернуть бэкап
"""
import argparse
import os
import shutil
import struct
import sys
import tempfile

import dotnet
import gamepath

# ------------------------------------------------------------- константы

MARKER = b'KCDbg'              # признак пропатченной сборки

if getattr(sys, 'frozen', False):
    _HERE = getattr(sys, '_MEIPASS', os.path.dirname(sys.executable))
else:
    _HERE = os.path.dirname(os.path.abspath(__file__))


def _u(v, n):
    return int(v).to_bytes(n, 'little')


def managed_dir(game_dir):
    return os.path.join(game_dir, 'Kingdom_Data', 'Managed')


def target_dll(game_dir):
    return os.path.join(managed_dir(game_dir), 'Assembly-CSharp.dll')


def kclog_dll(game_dir):
    return os.path.join(managed_dir(game_dir), 'KCLog5.dll')


def bundled_kclog():
    """P1: путь к KCLog5.dll из поставки (tools/ в сборке), None если нет."""
    p = os.path.join(_HERE, 'tools', 'KCLog5.dll')
    return p if os.path.isfile(p) else None


def _same_bytes(a, b):
    """Побайтовое сравнение двух файлов (OSError -> False)."""
    try:
        if os.path.getsize(a) != os.path.getsize(b):
            return False
        with open(a, 'rb') as fa, open(b, 'rb') as fb:
            return fa.read() == fb.read()
    except OSError:
        return False


def _atomic_copy(src, dst, validate=None):
    """Копия src->dst через временный файл + os.replace (атомарно).

    Оборванная/битая копия никогда не подменяет цель: замена происходит
    только после успешной проверки (P2).
    """
    directory = os.path.dirname(dst) or '.'
    fd, tmp = tempfile.mkstemp(prefix='.kcbtmp', suffix='.part', dir=directory)
    os.close(fd)
    try:
        shutil.copyfile(src, tmp)
        if validate is not None and not validate(tmp):
            raise OSError('скопированная копия не прошла проверку')
        os.replace(tmp, dst)
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def _is_valid_backup(path):
    """Бэкап пригоден для отката: читаемый PE, без маркера патча, НЕ усечён (P2)."""
    try:
        with open(path, 'rb') as f:
            data = f.read()
        if not data or MARKER in data:
            return False
        pe = dotnet.PE(bytearray(data))
        # усечённый файл: заголовки секций влезают, а их raw-данные нет
        end = max((s.pr + s.rs for s in pe.sections), default=0)
        if end > len(data):
            return False
    except Exception:
        return False
    return True


def _kclog_manifest(path):
    """U8: (имя_сборки_из_манифста, версия) таблицы Assembly. None = нет/не читается.

    Тихая версия (без print, в отличие от _parse_kclog) - зовётся из
    _is_valid_kclog при каждом status().
    """
    try:
        c = _Ctx(path)
        t = c.t
        name, ver = None, None
        for i in range(t.counts.get(0x20, 0)):
            r = t.read_fields(0x20, i)
            name = t.read_str(r['Name'])
            ver = (r['MajorVersion'], r['MinorVersion'],
                   r['BuildNumber'], r['RevisionNumber'])
        if name is None:
            return None
        return name, ver
    except Exception:
        return None


def _is_valid_kclog(path):
    """P1: логгер пригоден - PE разбирается, есть KCDbg.Tick(void()).

    НЕ проверяет маркер KCDbg строкой: он присутствует в САМОМ логгере
    (класс KCDbg), поэтому общий _is_valid_backup для него не годится.

    U8: дополнительно сверяем с поставкой имя сборки и версию (как
    ensure_kclog с T12): старый/переименованный логгер с той же
    сигнатурой Tick проходил status=ok, а при пропатченной
    Assembly-CSharp.dll ensure_kclog не вызывается - обучение стартовало
    с чужим логгером. Поставки нет (tools/ не найден) - только Tick.
    """
    try:
        c = _Ctx(path)
        t = c.t
        td = t.find_typedef('KCDbg')
        if td is None:
            return False
        mid = t.find_method(td, 'Tick')
        if mid is None:
            return False
        if bytes(t.read_blob(t.read_fields(6, mid)['Signature'])) != \
                b'\x00\x00\x01':
            return False
    except Exception:
        return False
    # U8: сверка сборки с поставкой (имя манифста + версия)
    ref = bundled_kclog()
    if not ref or os.path.abspath(ref) == os.path.abspath(path):
        return True                  # поставки нет/это сама поставка - только Tick
    mine = _kclog_manifest(path)
    theirs = _kclog_manifest(ref)
    if theirs is None:
        return True                  # поставка не читается - не ужесточаем
    return mine == theirs


def ensure_kclog(game_dir=None, log=print):
    """P1: установить KCLog5.dll в Managed из поставки. True = логгер на месте.

    На чистой установке игры в Managed нет KCLog5.dll (в репозитории он
    лежит в tools/ и когда-то копировался вручную). Ставим поставочный -
    он проверен на сигнатуру KCDbg.Tick(void()). Существующий, отличающийся
    от поставочного, сохраняется в KCLog5.dll.bak (если он сам валиден и с
    той же сигнатурой Tick - не трогаем: пользователь мог обновить сам).
    """
    game_dir = game_dir or gamepath.game_dir()
    if not game_dir:
        log('!! папка игры не задана')
        return False
    dst = kclog_dll(game_dir)
    src = bundled_kclog()
    if src is None:
        log('!! в поставке нет tools/KCLog5.dll - логгер установить нельзя')
        return False
    if not os.path.isdir(managed_dir(game_dir)):
        log('!! нет папки %s' % managed_dir(game_dir))
        return False
    if os.path.isfile(dst):
        if _same_bytes(dst, src):
            return True                      # уже поставочный
        sig_ok = False
        try:
            _n, _v, sig = _parse_kclog(dst)
            _b, _bv, bsig = _parse_kclog(src)
            # T12: сверяем не только сигнатуру Tick, но и ВЕРСИЮ сборки:
            # переименованный KCLog4 с тем же void() считался бы
            # совместимым и оставался бы в игре (патч писал бы AssemblyRef
            # на чужую сборку). Версия поставочного - эталон.
            sig_ok = (sig == bsig == b'\x00\x00\x01' and _v == _bv)
        except Exception as e:
            log('!! существующий логгер не читается: %r' % (e,))
        if sig_ok:
            log('KCLog5.dll уже установлен (версия и сигнатура '
                'KCDbg.Tick совпадают с поставкой)')
            return True
        log('логгер несовместим с поставкой (сигнатура/версия) - '
            'заменяю поставочным')
        try:
            _atomic_copy(dst, dst + '.bak')
            log('существующий логгер сохранён: %s' % (dst + '.bak'))
        except OSError as e:
            log('!! не удалось сохранить существующий логгер: %s' % e)
            return False
    try:
        _atomic_copy(src, dst, validate=_is_valid_kclog)
    except OSError as e:
        log('!! не удалось установить KCLog5.dll: %s' % e)
        return False
    log('логгер установлен: %s' % dst)
    return True


# ------------------------------------------------------------- детект

def is_patched(path=None):
    """Пропатчена ли сборка (ищем строку KCDbg в #Strings).

    S17: маркер ОБЯЗАН быть в полном PE - усечённый DLL, в котором
    остался маркер, раньше считался «пропатчен» (status -> ok), хотя
    патч/игра на нём не работают. Усечённый/нечитаемый -> None
    (статус unknown, а не ok).
    T4: файл, усечённый В ПРЕДЕЛАХ выравнивания последней секции
    (<= 0x200, например 1 253 930 против ожидаемых 1 254 400 - так
    писал старый патчер, игра работает), с МАРКЕРОМ считается
    пропатченным: иначе текущая установка давала unknown и кнопка
    «Патч»/откат не работали. Без маркера допуска НЕТ - к усечённому
    файлу патч применять нельзя (S17).
    """
    path = path or target_dll(gamepath.game_dir())
    try:
        with open(path, 'rb') as f:
            data = f.read()
    except OSError:
        return None            # файла нет / не читается - неизвестно
    try:
        pe = dotnet.PE(bytearray(data))
        end = max((s.pr + s.rs for s in pe.sections), default=0)
    except Exception:
        return None
    if MARKER not in data:
        if end > len(data):
            return None        # S17: усечён и не пропатчен - не трогаем
        return False
    # T4: маркер есть - допуск выравнивания последней секции (0x200)
    if end > len(data) + 0x200:
        return None            # S17: усечён глубже выравнивания - unknown
    return True


def status(game_dir=None):
    """Человеческий статус: ('ok'|'not_patched'|'no_dir'|'missing'|
    'no_kclog'|'unknown', сообщение).

    P1: «нет папки» / «нет Assembly-CSharp» / «нет KCLog5» - разные
    состояния, чтобы лаунчер мог объяснить причину и доустановить логгер,
    а не молчать на любом «missing».
    """
    game_dir = game_dir or gamepath.game_dir()
    if not game_dir:
        return 'no_dir', 'папка игры не задана'
    dll = target_dll(game_dir)
    if not os.path.isfile(dll):
        return 'missing', 'нет файла %s' % dll
    kc = kclog_dll(game_dir)
    # T12: недостаточно isfile - БИТЫЙ/чужой логгер (нет KCDbg.Tick)
    # давал status=ok, лаунчер запускал обучение, а kcdbg.txt не появлялся
    # (патч молча отдавал «логгер не читается»). Невалиден -> no_kclog,
    # лаунчер доустановит поставочный через ensure_kclog.
    if not os.path.isfile(kc):
        return 'no_kclog', 'нет %s (нужен для патча)' % kc
    if not _is_valid_kclog(kc):
        return 'no_kclog', ('логгер повреждён/чужой: %s '
                            '(нет KCDbg.Tick) - нужна замена' % kc)
    patched = is_patched(dll)
    # D17: нечитаемый файл раньше трактовался как «НЕ пропатчена» -
    # это отдельное состояние unknown (is_patched вернул None)
    if patched is None:
        return 'unknown', 'файл не читается: %s' % dll
    if patched:
        return 'ok', 'игра пропатчена'
    return 'not_patched', 'игра НЕ пропатчена - логгер не будет писать kcdbg.txt'


def _find_blob(heap, content):
    """Найти в #Blob запись с нужным СОДЕРЖИМЫМ. Вернуть индекс (смещение
    префикса длины) или -1.

    Простой bytes.find() НЕ годится: в куче лежит '03 00 00 01' (префикс
    длины + данные), а искать нужно структуру записи. find по '00 00 01'
    находил ложное совпадение внутри чужого blob - подпись получалась пустой.
    """
    p = 0
    n = len(heap)
    while p < n:
        b0 = heap[p]
        # D17: схема ECMA-335 сжатых длин - только1/2/4 байта
        # (байты 0xC0-0xDF это 4-байтовая форма110xxxxx; 3-байтовой
        # формы нет вообще - прежняя ветка <0xE0 ломала разбор)
        if b0 < 0x80:
            ln, hdr = b0, 1
        elif b0 < 0xC0:
            if p + 1 >= n:
                break
            ln, hdr = ((b0 & 0x3F) << 8) | heap[p + 1], 2
        else:
            if p + 3 >= n:
                break
            ln = ((b0 & 0x1F) << 24) | (heap[p + 1] << 16) | \
                 (heap[p + 2] << 8) | heap[p + 3]
            hdr = 4
        start = p
        p += hdr
        if p + ln > n:
            break
        if heap[p:p + ln] == content:
            return start
        p += ln
    return -1


# ------------------------------------------------------------- чтение цели

class _Ctx(object):
    def __init__(self, path):
        with open(path, 'rb') as f:
            self.data = bytearray(f.read())
        self.pe = dotnet.PE(self.data)
        self.md = dotnet.Metadata(self.pe, self.pe.cli_off)
        self.t = dotnet.Tables(self.md)


def _parse_kclog(path):
    """Вернуть (имя_сборки, (major,minor,build,rev), blob_сигнатуры Tick).

    Имя сборки для AssemblyRef берётся из ИМЕНИ ФАЙЛА, а не из манифеста.
    В папке игры лежит KCLog5.dll, чей манифест называет сборку
    'KCLog5_new' - Unity резолвит плагины по имени файла, и AssemblyRef со
    значением 'KCLog5_new' даёт FileNotFoundException (проверено на реальной
    игре: 35329 ошибок в output_log.txt, kcdbg.txt не создаётся). Старый
    рабочий patch.exe тоже подставлял 'KCLog5'.
    """
    c = _Ctx(path)
    t = c.t
    ver = (0, 0, 0, 0)
    manifest_name = None
    for i in range(t.counts.get(0x20, 0)):
        r = t.read_fields(0x20, i)
        manifest_name = t.read_str(r['Name'])
        ver = (r['MajorVersion'], r['MinorVersion'],
               r['BuildNumber'], r['RevisionNumber'])
    if manifest_name is None:
        raise ValueError('в %s нет Assembly' % path)
    asm_name = os.path.splitext(os.path.basename(path))[0]
    if asm_name != manifest_name:
        log_name = 'имя в манифсте %r -> используем %r (по имени файла)'
        print('  ' + (log_name % (manifest_name, asm_name)))
    # TypeDef KCDbg -> метод Tick
    td = t.find_typedef('KCDbg')
    if td is None:
        raise ValueError('в %s нет типа KCDbg' % path)
    mid = t.find_method(td, 'Tick')
    if mid is None:
        raise ValueError('в %s нет метода KCDbg.Tick' % path)
    sig = t.read_blob(t.read_fields(6, mid)['Signature'])
    return asm_name, ver, bytes(sig)


# ------------------------------------------------------------- пересбор #~

def _build_tilde(t, insertions):
    """Пересобрать поток #~ с добавленными строками.

    insertions: {table_id: [(index_0based, bytes_строки), ...]}
    Строки добавляются в КОНЕЦ таблицы -> номера существующих не меняются.
    """
    d = t.pe.data
    counts = dict(t.counts)
    for tid, rows in insertions.items():
        counts[tid] += len(rows)

    out = bytearray()
    out += bytes(d[t.off:t.off + 24])          # заголовок (Valid/Sorted те же)
    for tid in sorted(counts):
        out += struct.pack('<I', counts[tid])
    for tid in sorted(t.counts):
        base, rowlen = t.layout[tid]
        rows = [bytes(d[base + i * rowlen: base + (i + 1) * rowlen])
                for i in range(t.counts[tid])]
        for idx, rb in insertions.get(tid, []):
            rows.insert(idx, rb)
        out += b''.join(rows)
    return bytes(out), counts


def _build_strings(t, new_names):
    """Вернуть (новые_байты_кучи, {имя: смещение})."""
    base, size = t.heap_off('str')
    old = bytes(t.pe.data[base:base + size])
    offsets = {}
    buf = bytearray(old)
    for s in new_names:
        offsets[s] = len(buf)
        buf += s.encode('utf8') + b'\0'
    return bytes(buf), offsets


# ------------------------------------------------------------- тело метода

def _read_body(pe, rva):
    """Вернуть (смещение, заголовок_байты, код, фатический_флаг).

    S17: все чтения ограничены концом файла - усечённый DLL даёт
    PEParseError (чистый отказ в точке входа), а не struct.error/
    IndexError трейсбек из середины патча.
    """
    off = pe.rva_to_off(rva)
    if off is None:
        raise dotnet.PEParseError('RVA 0x%x вне секций' % rva)
    d = pe.data
    if off >= len(d):
        raise dotnet.PEParseError('тело метода вне файла (off=0x%X)' % off)
    b0 = d[off]
    if (b0 & 3) == 2:
        ln = b0 >> 2
        if off + 1 + ln > len(d):
            raise dotnet.PEParseError('tiny-тело (%d байт) не влезает в файл'
                                      % ln)
        return off, bytes(d[off:off + 1]), bytes(d[off + 1:off + 1 + ln]), False
    if off + 12 > len(d):
        raise dotnet.PEParseError('заголовок fat не влезает в файл')
    flags_size, maxstack, codesize, lvt = struct.unpack_from('<HHII', d, off)
    hdr = (flags_size >> 12) * 4
    if hdr < 12:
        hdr = 12
    if off + hdr + codesize > len(d):
        raise dotnet.PEParseError('код (%d байт) не влезает в файл' % codesize)
    return off, bytes(d[off:off + hdr]), bytes(d[off + hdr:off + hdr + codesize]), True


def _make_body(old_hdr, old_code, token, is_fat):
    """Новое тело: те же настройки + call token в начале."""
    call = b'\x28' + struct.pack('<I', token)
    code = call + old_code
    if not is_fat:
        if len(code) < 64:
            return bytes([((len(code) << 2) | 2) & 0xFF]) + code
        is_fat = True
    # fat: flags/size(2) MaxStack(2) CodeSize(4) LocalVarSigTok(4)
    if is_fat and len(old_hdr) >= 12:
        flags_size, maxstack, _cs, lvt = struct.unpack_from('<HHII', old_hdr, 0)
    else:
        flags_size, maxstack, lvt = 0x3, 8, 0
    flags = (flags_size & 0x0FFF) | 0x3000        # формат fat + размер 3 dword
    return struct.pack('<HHII', flags, maxstack, len(code), lvt) + code


# ------------------------------------------------------------- основное

def patch(game_dir=None, src=None, dst=None, kclog=None, log=print):
    """Пропатчить сборку. Вернуть True при успехе."""
    game_dir = game_dir or gamepath.game_dir()
    src = src or target_dll(game_dir)
    dst = dst or src
    kclog = kclog or kclog_dll(game_dir)

    if not os.path.isfile(src):
        log('!! нет файла %s' % src)
        return False
    if kclog == kclog_dll(game_dir):
        # P1: на чистой установке логгера нет - пробуем поставить из
        # поставки. T12: то же для БИТОГО/чужого логгера (только isfile
        # раньше пропускал его, и patch падал на «логгер не читается»).
        if not os.path.isfile(kclog) or not _is_valid_kclog(kclog):
            ensure_kclog(game_dir, log=log)
    if not os.path.isfile(kclog):
        log('!! нет логгера %s' % kclog)
        return False
    if not _is_valid_kclog(kclog):
        log('!! логгер нечитаем/несовместим с поставкой (Tick/версия): %s'
            % kclog)
        return False

    c = None
    try:
        c = _Ctx(src)
    except (dotnet.PEParseError, ValueError, struct.error,
            IndexError, TypeError) as e:
        # C12: битый PE/метаданные - чистое сообщение вместо трейсбека
        log('!! файл не читается (повреждён или не .NET-сборка): %s' % e)
        return False
    t = c.t
    pe, md = c.pe, c.md

    # --- уже пропатчена? ---
    # U7: решение «уже пропатчена» принимает is_patched(), а не сырой
    # поиск MARKER: файл с маркером, усечённый глубже допуска 0x200,
    # давал status=unknown/is_patched=None, но patch() врал True («уже
    # пропатчена», ничего не сделав). None -> отказ (S17: к усечённому
    # файлу патч применять нельзя), False -> патчим, True -> уже.
    ip = is_patched(src)
    if ip is True:
        log('сборка уже пропатчена')
        return True
    if ip is None:
        log('!! файл нечитается/усечён глубже допуска (статус unknown) - '
            'патч отменён: %s' % src)
        return False

    # --- цель ---
    # T14: усечённый/битый PE проходит _Ctx (заголовки читаются), но
    # поиск таблиц метаданных бросает PEParseError - раньше это был
    # трейсбек вместо чистого отказа. Оборачиваем ВСЕ чтения строк.
    try:
        td = t.find_typedef('Director')
        if td is None:
            log('!! не найден тип Director')
            return False
        mid = t.find_method(td, 'Update')
        if mid is None:
            log('!! не найден метод Director.Update')
            return False
        mrow = t.read_fields(6, mid)
    except (dotnet.PEParseError, ValueError, struct.error,
            IndexError, TypeError) as e:
        log('!! метаданные не читаются (файл повреждён/усечён): %s' % e)
        return False
    old_rva = mrow['RVA']
    if not old_rva:
        log('!! у Director.Update нет тела')
        return False
    body_off, old_hdr, old_code, is_fat = None, None, None, False
    try:
        body_off, old_hdr, old_code, is_fat = _read_body(pe, old_rva)
    except dotnet.PEParseError as e:
        # S17: усечённое/битое тело - чистый отказ, а не трейсбек
        log('!! тело Director.Update не читается: %s' % e)
        return False
    # C10: EH-секция (try/catch) за телом при вставке НЕ переносится -
    # рантайм прочитает мусор после нового тела -> краш игры. Отказ с
    # понятным сообщением (аудит: сейчас работает только потому, что у
    # Director.Update EH нет).
    if is_fat and (struct.unpack_from('<H', old_hdr, 0)[0] & 0x8):
        log('!! у Director.Update есть EH-секция (try/catch, MoreSects): '
            'патчер не умеет её переносить - автоматический патч отменён')
        return False
    log('цель: Director.Update idx=%d RVA=0x%x тело=%d байт (%s)'
        % (mid, old_rva, len(old_code), 'fat' if is_fat else 'tiny'))

    # --- сборка-логгер ---
    try:
        asm_name, asm_ver, tick_sig = _parse_kclog(kclog)
    except (dotnet.PEParseError, ValueError, struct.error,
            IndexError, TypeError) as e:
        # C12: битый логгер - чистое сообщение вместо трейсбека
        log('!! логгер не читается: %s' % e)
        return False
    log('логгер: %s v%d.%d.%d.%d, KCDbg.Tick сигнатура=%s'
        % ((asm_name,) + asm_ver + (tick_sig.hex(),)))
    # Q5: сверка совместимости ДО патча. Патч вставляет call void(); если
    # в этой сборке логгера KCDbg.Tick имеет другую сигнатуру, патч
    # «успешен», а игра падает MissingMethodException при первом же кадре.
    if tick_sig != b'\x00\x00\x01':
        log('!! KCDbg.Tick: сигнатура %s, ожидается 000001 (void()) - '
            'несовместимая сборка логгера, патч отменён' % tick_sig.hex())
        return False

    # --- куча строк: 3 новых имени ---
    new_str, str_off = _build_strings(t, ['KCDbg', asm_name, 'Tick'])
    log('#Strings: %d -> %d байт' % (t.heap_off('str')[1], len(new_str)))

    # --- сигнатура void(): ищем в #Blob, иначе добавляем ---
    bbase, bsize = t.heap_off('blob')
    blob_old = bytes(pe.data[bbase:bbase + bsize])
    sig_idx = _find_blob(blob_old, b'\x00\x00\x01')     # void()
    new_blob = None
    if sig_idx < 0:
        new_blob = bytearray(blob_old) + b'\x03\x00\x00\x01'
        sig_idx = len(blob_old)
        log('#Blob: добавлена сигнатура void()')
    else:
        log('#Blob: сигнатура void() уже есть (индекс %d)' % sig_idx)

    # --- новые строки таблиц (В КОНЕЦ) ---
    ar_i = t.counts.get(0x23, 0)
    tr_i = t.counts.get(0x01, 0)
    mr_i = t.counts.get(0x0A, 0)

    scope_sz = t._idx_size('c:ResolutionScope')
    parent_sz = t._idx_size('c:MemberRefParent')

    # ВНИМАНИЕ: RID в кодированных индексах - 1-based! Новая строка TypeRef
    # лежит под 0-based индексом tr_i, значит её RID = tr_i + 1. Без +1
    # MemberRef.resolves в TypeRef#392 (IConvertible), а не в KCDbg.
    # Q5: версия AssemblyRef - из манифеста логгера (раньше здесь был
    # wildcard 0.0.0.0: патч «успешен», а при другой сборке логгера
    # рантайм мог не сопоставить ссылку).
    _maj, _mnr, _bld, _rev = asm_ver
    row_ar = (_u(_maj, 2) + _u(_mnr, 2) + _u(_bld, 2) + _u(_rev, 2) +
              _u(0, 4) + _u(0, t.blob_idx) +
              _u(str_off[asm_name], t.str_idx) + _u(0, t.str_idx) +
              _u(0, t.blob_idx))
    row_tr = (_u(((ar_i + 1) << 2) | 2, scope_sz) +
              _u(str_off['KCDbg'], t.str_idx) + _u(0, t.str_idx))
    row_mr = (_u(((tr_i + 1) << 3) | 1, parent_sz) +
              _u(str_off['Tick'], t.str_idx) + _u(sig_idx, t.blob_idx))

    # размеры строк должны совпасть с расчётом схемы
    for tid, row, what in ((0x23, row_ar, 'AssemblyRef'),
                           (0x01, row_tr, 'TypeRef'),
                           (0x0A, row_mr, 'MemberRef')):
        expect = t.row_size(tid)
        if len(row) != expect:
            log('!! %s: собрано %d байт, схема ждёт %d' % (what, len(row), expect))
            return False

    insertions = {0x23: [(ar_i, row_ar)],
                  0x01: [(tr_i, row_tr)],
                  0x0A: [(mr_i, row_mr)]}
    # D17: строка в таблицу, которой нет в маске Valid #~, не читаются
    # рантаймом - раньше здесь был KeyError, сейчас явный отказ
    for _tid in insertions:
        if _tid not in t.counts:
            log('!! таблица 0x%02X отсутствует в #~ - патч отменён' % _tid)
            return False

    token = 0x0A000000 | (mr_i + 1)          # MemberRef токен, 1-based
    log('новые строки: AssemblyRef#%d TypeRef#%d MemberRef#%d -> токен 0x%08X'
        % (ar_i, tr_i, mr_i, token))

    # --- новое тело метода ---
    new_code_body = _make_body(old_hdr, old_code, token, is_fat)
    log('новое тело: %d -> %d байт' % (len(old_hdr) + len(old_code),
                                       len(new_code_body)))

    # --- свободный хвост .text ---
    text = next((s for s in pe.sections if s.name == '.text'), None)
    if text is None:
        log('!! нет секции .text')
        return False
    slack_start = text.pr + text.vs
    slack_end = text.pr + text.rs
    if slack_start + len(new_code_body) > slack_end:
        log('!! не хватает хвоста .text: нужно %d, есть %d'
            % (len(new_code_body), slack_end - slack_start))
        return False
    # выравнивание тела до 4 байт
    body_file = (slack_start + 3) & ~3
    if body_file + len(new_code_body) > slack_end:
        body_file = slack_start
    new_rva = text.va + (body_file - text.pr)
    log('новое тело: файл 0x%x RVA 0x%x (хвост .text %d байт)'
        % (body_file, new_rva, slack_end - slack_start))

    # --- пересбор #~ ДОЛЖЕН идти ПОСЛЕ правки RVA метода, иначе в новые
    # метаданные уедет старый RVA (проверка ловила именно это) ---
    md_root = md.root

    # размещение: сначала #~, затем #Strings, в секции .reloc за EOF
    reloc = next((s for s in pe.sections if s.name == '.reloc'), None)
    if reloc is None:
        log('!! нет секции .reloc')
        return False
    file_end = len(pe.data)
    # C11: допущение «.reloc последняя секция и кончается на EOF» -
    # проверяем: overlay/подпись/чужая секция после .reloc дали бы мусор
    # в raw-диапазоне новой секции (аудит C11)
    if reloc.pr + reloc.rs != file_end:
        log('!! .reloc не заканчивается на EOF (raw кончается 0x%x, '
            'файл 0x%x): есть overlay/подпись - автоматический патч отменён'
            % (reloc.pr + reloc.rs, file_end))
        return False
    for s in pe.sections:
        if s is not reloc and s.rs and s.pr + s.rs > reloc.pr + reloc.rs:
            log('!! после .reloc есть данные секции %s - автоматический '
                'патч отменён' % s.name)
            return False
    place = (file_end + 3) & ~3
    tilde_off = place

    # D17: переполнение 2-байтовых индексов куч молча давало бы
    # битые ссылки - отказ ДО каких-либо правок файла
    if len(new_str) > 0xFFFF and t.str_idx == 2:
        log('!! #Strings вырос до %d байт - индекс кучи 2 байта, '
            'патч отменён' % len(new_str))
        return False
    if new_blob is not None and len(new_blob) > 0xFFFF and t.blob_idx == 2:
        log('!! #Blob вырос до %d байт - индекс кучи 2 байта, '
            'патч отменён' % len(new_blob))
        return False

    # --- применяем изменения ---
    # 1. тело метода + RVA
    pe.data[body_file:body_file + len(new_code_body)] = new_code_body
    t.write_field_u4(6, mid, 'RVA', new_rva)

    # 2. расширение .text (VirtualSize покрывает новое тело)
    need_vs = (body_file + len(new_code_body)) - text.pr
    if need_vs > text.vs:
        struct.pack_into('<I', pe.data, text.hdr_off + 8, need_vs)
        text.vs = need_vs

    # 3. пересбор #~ (теперь RVA уже обновлён)
    new_tilde, counts = _build_tilde(t, insertions)
    strings_off = (tilde_off + len(new_tilde) + 3) & ~3
    # D3: «корректировка end_file на размер нового blob» удалена - ниже
    # (ветка new_blob) end_file пересчитывается целиком, а без нового
    # blob куча не переезжает и корректировка не нужна.
    end_file = strings_off + len(new_str)

    log('#~: 0x%x (%d байт)  #Strings: 0x%x (%d байт)'
        % (tilde_off, len(new_tilde), strings_off, len(new_str)))

    # 4. новые потоки в .reloc
    pe.data.extend(b'\0' * (place - len(pe.data)))
    pe.data[tilde_off:tilde_off + len(new_tilde)] = new_tilde
    if len(pe.data) < strings_off:
        pe.data.extend(b'\0' * (strings_off - len(pe.data)))
    pe.data[strings_off:strings_off + len(new_str)] = new_str
    if new_blob is not None:
        # куча #Blob тоже переехала - копируем целиком
        b_off = (strings_off + len(new_str) + 3) & ~3
        if len(pe.data) < b_off + len(new_blob):
            pe.data.extend(b'\0' * (b_off + len(new_blob) - len(pe.data)))
        pe.data[b_off:b_off + len(new_blob)] = new_blob
        md.set_stream('#Blob', b_off - md_root, len(new_blob))
        end_file = b_off + len(new_blob)
    if len(pe.data) < end_file:
        pe.data.extend(b'\0' * (end_file - len(pe.data)))

    # 4. заголовки потоков (#~, #Strings переехали; #US/#Blob/#GUID на месте)
    # ВАЖНО: CLI header (данные каталоги, индекс 14) НЕ трогаем - там RVA
    # самого CLI header (0x2064), а не метаданных. Поле MetaData.Size лежит
    # ВНУТРИ CLI header на смещении +12, и менять его тоже не нужно: стример
    # читает потоки по их собственным заголовкам, а промежуток между .text и
    # .reloc не является непрерывным диапазоном метаданных.
    md.set_stream('#~', tilde_off - md_root, len(new_tilde))
    md.set_stream('#Strings', strings_off - md_root, len(new_str))

    # 5. секция .reloc: наращиваем, снимаем DISCARDABLE
    new_vs = (end_file - reloc.pr)
    new_rs = end_file - reloc.pr
    align = pe.file_align
    new_rs = (new_rs + align - 1) & ~(align - 1)
    # C11: SizeOfRawData выравнивается вверх - файл обязан достать до него,
    # иначе заголовок секции заявляет больше байт, чем есть в файле
    need_end = reloc.pr + new_rs
    if len(pe.data) < need_end:
        pe.data.extend(b'\0' * (need_end - len(pe.data)))
    struct.pack_into('<I', pe.data, reloc.hdr_off + 8, new_vs)
    struct.pack_into('<I', pe.data, reloc.hdr_off + 16, new_rs)
    new_ch = reloc.ch & ~0x02000000              # убрать DISCARDABLE
    struct.pack_into('<I', pe.data, reloc.hdr_off + 36, new_ch)
    log('.reloc: VS %d -> %d, RS %d -> %d, ch 0x%x -> 0x%x'
        % (reloc.vs, new_vs, reloc.rs, new_rs, reloc.ch, new_ch))

    # 6. SizeOfImage
    img = (reloc.va + new_vs + pe.sect_align - 1) & ~(pe.sect_align - 1)
    if img > pe.size_of_image():
        pe.set_size_of_image(img)
        log('SizeOfImage -> 0x%x' % img)

    # --- запись (сначала во временный файл, проверяем, потом подменяем) ---
    # D17: фиксированное имя давало гонку параллельных запусков -
    # mkstemp даёт уникальное (паттерн .kcbtmp* в .gitignore).
    # L7: mkstemp/запись/replace - любая OSError даёт чистое сообщение,
    # а не трейсбек из середины патча (нет прав/диск переполнен)
    tmp = None
    try:
        fd, tmp = tempfile.mkstemp(prefix='.kcbtmp',
                                   dir=os.path.dirname(dst) or '.')
        os.close(fd)
        with open(tmp, 'wb') as f:
            f.write(pe.data)
    except OSError as e:
        log('!! не удалось записать временный файл: %s' % e)
        if tmp:
            try:
                os.remove(tmp)
            except OSError:
                pass
        return False
    if not _verify(tmp, log):
        try:
            os.remove(tmp)
        except OSError:
            pass
        log('!! файл НЕ подменён: проверка не пройдена')
        return False
    try:
        os.replace(tmp, dst)
    except OSError as e:
        log('!! не удалось подменить файл: %s' % e)
        try:
            os.remove(tmp)
        except OSError:
            pass
        return False
    log('записано: %s (%d байт)' % (dst, len(pe.data)))
    return True


def _verify(path, log=print):
    """Перечитать результат и убедиться, что структура цела."""
    try:
        c = _Ctx(path)
    except Exception as e:
        log('!! проверка: не читается (%r)' % (e,))
        return False
    t = c.t
    problems = []
    # размеры потоков
    for name in ('#~', '#Strings', '#US', '#Blob', '#GUID'):
        s = c.md.stream(name)
        if s is None:
            problems.append('нет потока %s' % name)
    # каталог таблиц сходится с размером потока
    span = t.data_end - t.off
    if span > t.size:
        problems.append('таблицы не влезают в #~ (%d > %d)' % (span, t.size))
    # C9: структурные признаки вместо магических чисел конкретной версии
    # игры (TypeRef>=393 / MemberRef>=2915 / AssemblyRef>=13 ломались при
    # обновлении игры: ложный отказ либо ложное прохождение).
    # Маркер + сам вызов: Director.Update -> call MemberRef "KCDbg.Tick"
    # с сигнатурой void().
    if MARKER not in bytes(c.pe.data):
        problems.append('маркер KCDbg не найден')
    td = c.t.find_typedef('Director')
    mid = c.t.find_method(td, 'Update') if td is not None else None
    if mid is None:
        problems.append('не найден Director.Update')
    else:
        rva = c.t.read_fields(6, mid)['RVA']
        try:
            _off, _h, code, _f = _read_body(c.pe, rva)
            if not code or code[0] != 0x28:
                problems.append('тело не начинается с call (0x28)')
            else:
                tok = struct.unpack('<I', code[1:5])[0]
                if (tok >> 24) != 0x0A:
                    problems.append('токен не MemberRef: 0x%08X' % tok)
                else:
                    log('проверка: call MemberRef#%d (0x%08X)'
                        % (tok & 0xFFFFFF, tok))
                    try:
                        mr = c.t.read_fields(0x0A, (tok & 0xFFFFFF) - 1)
                        if c.t.read_str(mr['Name']) != 'Tick':
                            problems.append('вызов не ведёт на метод Tick')
                        if bytes(c.t.read_blob(mr['Signature'])) != \
                                b'\x00\x00\x01':
                            problems.append('сигнатура вызова не void()')
                        cls = mr['Class']      # MemberRefParent, tag = 3 бита
                        if (cls & 0x7) != 1:   # 1 = TypeRef
                            problems.append('класс вызова не TypeRef (tag=%d)'
                                            % (cls & 0x7))
                        else:
                            tr = c.t.read_fields(0x01, (cls >> 3) - 1)
                            if c.t.read_str(tr['Name']) != 'KCDbg':
                                problems.append('TypeRef не KCDbg')
                    except Exception as e:
                        problems.append('строка вызова не читается: %r' % (e,))
        except Exception as e:
            problems.append('тело не читается: %r' % (e,))

    if problems:
        for p in problems:
            log('!! проверка: %s' % p)
        return False
    log('самопроверка пройдена')
    return True


# ------------------------------------------------------------- бэкап/откат

def backup_path(game_dir=None):
    # D17: без fallback на gamepath падал TypeError при вызове без аргумента
    game_dir = game_dir or gamepath.game_dir()
    return target_dll(game_dir) + '.bak'


def make_backup(game_dir=None, log=print):
    """Создать/обновить бэкап. Вернуть путь или None.

    P2: копия атомарна (временный файл + os.replace) и валидируется
    (PE разбирается, маркера KCDbg нет, размер совпадает с оригиналом) -
    оборванная копия никогда не становится «уже есть».

    Бэкапом считается только НЕпропатченная читаемая сборка: старый .bak
    валиден -> оставляем; битый/пропатченный -> пересоздаём из оригинала;
    пересоздать не из чего -> None (вызывающий обязан прервать патч).
    """
    game_dir = game_dir or gamepath.game_dir()   # D17 fallback
    src = target_dll(game_dir)
    bak = backup_path(game_dir)
    if os.path.isfile(bak):
        if _is_valid_backup(bak):
            log('бэкап уже есть: %s' % bak)
            return bak
        if is_patched(src) is not True and os.path.isfile(src):
            log('существующий бэкап повреждён - пересоздаю из оригинала')
        else:
            log('!! бэкап повреждён, а оригинал недоступен или пропатчен '
                '- откат невозможен: %s' % bak)
            return None
    if not os.path.isfile(src):
        log('!! нет файла %s' % src)
        return None
    if is_patched(src) is True:
        log('!! оригинал пропатчен - бэкап создавать не из чего')
        return None

    def _val(path):
        return (os.path.getsize(path) == os.path.getsize(src)
                and _is_valid_backup(path))

    try:
        _atomic_copy(src, bak, validate=_val)
    except OSError as e:
        log('!! не удалось создать бэкап: %s' % e)
        return None
    log('бэкап создан: %s' % bak)
    return bak


def unpatch(game_dir=None, log=print):
    """Вернуть исходную сборку из бэкапа. True = оригинал восстановлен.

    Аудит B11: раньше здесь был голый shutil.copyfile без проверки результата
    (битый/пропатченный .bak восстанавливался как «успех») и неатомарная
    запись (обрыв оставлял усечённый src). Теперь: проверка бэкапа ДО
    копирования, запись через временный файл + os.replace, проверка ПОСЛЕ.
    P2: восстановленный файл дополнительно сверяется с бэкапом побайтово -
    усечённый .bak не может «успешно» восстановиться.
    """
    game_dir = game_dir or gamepath.game_dir()   # D17 fallback
    src = target_dll(game_dir)
    bak = backup_path(game_dir)
    if not os.path.isfile(bak):
        log('!! бэкап не найден: %s' % bak)
        log('   восстановите файл через Steam: Параметры -> Локальные файлы '
            '-> Проверить целостность файлов игры')
        return False
    # P2: валидация бэкапа ДО копирования - битый/усечённый/пропатченный
    # не должен восстанавливаться «успехом»
    if is_patched(bak) is True:
        # оба пропатчены: настоящего оригинала нет - копировать бессмысленно
        log('!! бэкап сам пропатчен (KCDbg внутри) - настоящего оригинала нет')
        log('   восстановите файл через Steam: Параметры -> Локальные файлы '
            '-> Проверить целостность файлов игры')
        return False
    if not _is_valid_backup(bak):
        log('!! бэкап повреждён или не читается: %s' % bak)
        return False
    directory = os.path.dirname(src) or '.'
    tmp = None
    try:
        # L7: mkstemp в try - OSError (нет прав/диск) -> чистое сообщение
        fd, tmp = tempfile.mkstemp(prefix='.kcbtmp', suffix='.dll',
                                   dir=directory)
        os.close(fd)
        shutil.copyfile(bak, tmp)
        os.replace(tmp, src)                # атомарная подмена
    except OSError as e:
        log('!! не удалось восстановить: %s' % e)
        if tmp:
            try:
                os.remove(tmp)
            except OSError:
                pass
        return False
    # проверка результата: восстановленный файл обязан быть НЕ пропатчен
    if is_patched(src) is not False:
        log('!! восстановленный файл не прошёл проверку (пропатчен '
            'или не читается) - результат не засчитан')
        return False
    # P2: побайтовая сверка с бэкапом - усечённая/подменённая копия
    # не должна пройти как «успешное восстановление»
    if not _same_bytes(src, bak):
        log('!! восстановленный файл не совпал с бэкапом побайтово '
            '- результат не засчитан')
        return False
    log('восстановлено из бэкапа: %s' % src)
    return True


# ------------------------------------------------------------- CLI

def main(argv=None):
    ap = argparse.ArgumentParser(
        prog='patcher.py',
        description='Патчинг Assembly-CSharp.dll (вставка логгера KCDbg).')
    ap.add_argument('--game-dir', default=None, help='папка игры')
    ap.add_argument('--status', action='store_true', help='проверить и выйти')
    ap.add_argument('--patch', action='store_true', help='пропатчить')
    ap.add_argument('--unpatch', action='store_true', help='восстановить бэкап')
    ap.add_argument('--no-backup', action='store_true',
                    help='не создавать бэкап (спрашивать не будем)')
    ap.add_argument('--force', action='store_true',
                    help='игнорировать вопрос (для неразговорчивых вызовов)')
    args = ap.parse_args(argv)

    game_dir = (args.game_dir or '').strip().strip('"') or gamepath.game_dir()
    if not game_dir:
        raise SystemExit('Не найдена папка игры.')

    if args.status or not (args.patch or args.unpatch):
        code, msg = status(game_dir)
        print(msg)
        return {'ok': 0, 'not_patched': 1, 'missing': 2,
                'no_dir': 2, 'no_kclog': 2, 'unknown': 2}[code]

    if args.unpatch:
        return 0 if unpatch(game_dir) else 1

    code, msg = status(game_dir)
    if code == 'ok':
        print(msg)
        return 0
    if code in ('no_dir', 'missing', 'unknown'):
        # D17: нечитаемый/отсутствующий файл - не пытаемся патчить.
        # no_kclog сюда НЕ попадает: patch() сам ставит логгер из поставки (P1)
        print('!! %s' % msg)
        return 2

    # нужен бэкап?
    if not args.no_backup:
        do_backup = True
        if not args.force:
            try:
                ans = input('Игра не пропатчена. Создать бэкап перед патчем? [Y/n] ')
            except EOFError:
                ans = ''        # неинтерактивный запуск (нет терминала) - по умолчанию да
            if ans.strip().lower() in ('n', 'no', 'нет'):
                # B10: отказ пользователя должен быть учтён - раньше
                # сообщение печаталось, но make_backup вызывался всё равно
                do_backup = False
                print('бэкап пропущен по запросу пользователя')
        if do_backup:
            # P2: без бэкапа не патчим - откат был бы невозможен (п.5.4)
            if make_backup(game_dir) is None:
                print('!! бэкап не создан - патч отменён')
                return 2

    return 0 if patch(game_dir=game_dir) else 1


if __name__ == '__main__':
    sys.exit(main())
