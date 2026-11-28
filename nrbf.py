# -*- coding: utf-8 -*-
"""nrbf.py - валидация целостности потока BinaryFormatter (MS-NRBF).

Зачем (аудит V1): усечённый реальный сейв проходил проверки «размер +
заголовок + Storage + плотность» - префиксы 131 072 / 150 000 / 283 523 /
567 046 Б из 567 047 Б считались «рабочим» baseline и подменяли бы
игровой сейв при каждом рестарте эпизода.

Решение - полный структурный разбор записей MS-NRBF: поток валиден,
только если он читается ЗАПИСЬ ЗА ЗАПИСЬЮ ровно до последнего байта и
заканчивается записью MessageEnd. Усечённый префикс физически не может
пройти: у него нет MessageEnd, а разбор обязан дочитать до конца.

Формат (MS-NRBF + эталонный паттерн ImHex dotnet_binaryformatter)
проверен на:
  - сэмптах .NET Framework (см. Temp: bf_dump.ps1 -> bf_*.bin:
    string, byte[], List[string], hashtable, DateTime, List[object]+null);
  - реальном saves/baseline.dat (567 047 Б, 3 213 записей, ровно до конца).

Разбор FAIL-CLOSED: любая неизвестная/неконсистентная структура - отказ
(исключение PErr -> False), а не угадывание.
"""
import struct


class PErr(Exception):
    pass


# RecordTypeEnum
_HDR, _CLASS_WITH_ID, _SYS_CLASS, _CLASS = 0, 1, 2, 3
_SYS_CLASS_T, _CLASS_T, _STR, _BARR = 4, 5, 6, 7
_MPT, _MREF, _NULL, _END = 8, 9, 10, 11
_LIB, _NULL256, _NULLN = 12, 13, 14
_ARR_P, _ARR_O, _ARR_S = 15, 16, 17

REC = {
    _HDR: 'SerializationHeaderRecord', _CLASS_WITH_ID: 'ClassWithId',
    _SYS_CLASS: 'SystemClassWithMembers', _CLASS: 'ClassWithMembers',
    _SYS_CLASS_T: 'SystemClassWithMembersAndTypes',
    _CLASS_T: 'ClassWithMembersAndTypes',
    _STR: 'BinaryObjectString', _BARR: 'BinaryArray',
    _MPT: 'MemberPrimitiveTyped', _MREF: 'MemberReference',
    _NULL: 'ObjectNull', _END: 'MessageEnd', _LIB: 'BinaryLibrary',
    _NULL256: 'ObjectNullMultiple256', _NULLN: 'ObjectNullMultiple',
    _ARR_P: 'ArraySinglePrimitive', _ARR_O: 'ArraySingleObject',
    _ARR_S: 'ArraySingleString',
}

# PrimitiveTypeEnum (MS-NRBF): 4=Currency не используется.
# None = длина+байты (Decimal/String - LengthPrefixedString).
TC_SIZE = {
    1: 1,      # Boolean
    2: 1,      # Byte
    3: 2,      # Char (UTF-16)
    5: None,   # Decimal -> строка
    6: 8,      # Double
    7: 2,      # Int16
    8: 4,      # Int32
    9: 8,      # Int64
    10: 1,     # SByte
    11: 4,     # Single
    12: 8,     # TimeSpan
    13: 8,     # DateTime
    14: 2,     # UInt16
    15: 4,     # UInt32
    16: 8,     # UInt64
    17: 0,     # Null
    18: None,  # String -> строка
}

# BinaryTypeEnum
BT_PRIM, BT_STR, BT_OBJ, BT_SYSC, BT_CLS = 0, 1, 2, 3, 4
BT_OBJARR, BT_STRARR, BT_PRIMARR = 5, 6, 7

_MAX_STR = 1 << 26        # длина строки-лимит (защита от мусора)
_MAX_COUNT = 100000000    # лимит счётчиков
_MAX_RECORDS = 100000000


class P(object):
    def __init__(self, data):
        self.d = data
        self.i = 0
        self.by_id = {}       # ObjectId -> (btypes, tcs)
        self.by_name = {}     # имя класса -> (btypes, tcs)
        self.null_count = 0    # из ObjectNullMultiple(256)

    def u8(self):
        if self.i >= len(self.d):
            raise PErr('EOF u8 @%d' % self.i)
        b = self.d[self.i]
        self.i += 1
        return b

    def raw(self, n):
        if n < 0 or self.i + n > len(self.d):
            raise PErr('EOF raw(%d) @%d/%d' % (n, self.i, len(self.d)))
        b = self.d[self.i:self.i + n]
        self.i += n
        return b

    def i32(self):
        return struct.unpack('<i', self.raw(4))[0]

    def s7(self):
        n = 0
        shift = 0
        while True:
            b = self.u8()
            n |= (b & 0x7F) << shift
            if not (b & 0x80):
                break
            shift += 7
            if shift > 35 or n > _MAX_STR:
                raise PErr('bad 7bit len @%d' % self.i)
        if n > len(self.d) - self.i:
            raise PErr('string len %d > remaining %d @%d'
                       % (n, len(self.d) - self.i, self.i))
        return self.raw(n)

    def count(self, cap, tag='count'):
        n = self.i32()
        if n < 0 or n > cap:
            raise PErr('bad %s %d @%d' % (tag, n, self.i - 4))
        return n


def _tc_read(p, tc):
    """Значение примитива по TypeCode."""
    if tc not in TC_SIZE:
        raise PErr('unknown TypeCode %r @%d' % (tc, p.i))
    sz = TC_SIZE[tc]
    if sz is None:
        p.s7()
    else:
        p.raw(sz)


def _tc_read_multi(p, n, tc):
    if tc not in TC_SIZE:
        raise PErr('unknown TypeCode %r @%d' % (tc, p.i))
    sz = TC_SIZE[tc]
    if sz is None:
        for _ in range(n):
            p.s7()
    else:
        p.raw(sz * n)


def _read_typeinfo(p, btypes):
    """AdditionalInfo: Primitive(0)/PrimitiveArray(7) -> TypeCode (1 Б),
    SystemClass(3) -> строка типа, Class(4) -> строка + int32 LibraryId,
    прочие - без доп. инфо."""
    tcs = [None] * len(btypes)
    for i, bt in enumerate(btypes):
        if bt in (BT_PRIM, BT_PRIMARR):
            tcs[i] = p.u8()
        elif bt == BT_SYSC:
            p.s7()
        elif bt == BT_CLS:
            p.s7()
            p.i32()
        elif bt > BT_PRIMARR or bt < 0:
            raise PErr('bad BinaryType %d @%d' % (bt, p.i))
    return tcs


def _read_values(p, btypes, tcs):
    for i, bt in enumerate(btypes):
        if bt == BT_PRIM:
            _tc_read(p, tcs[i])
        else:
            _parse_record(p)


def _array_elements(p, total, bt, tc=None):
    """Элементы массива: Primitive - сырые значения, иначе - записи.

    ObjectNullMultiple(256) внутри массива занимает NullCount слотов.
    """
    if total < 0 or total > _MAX_COUNT:
        raise PErr('bad total %d @%d' % (total, p.i))
    if bt == BT_PRIM:
        for _ in range(total):
            _tc_read(p, tc)
        return
    left = total
    while left > 0:
        r = _parse_record(p)
        if r in ('ObjectNullMultiple', 'ObjectNullMultiple256'):
            left -= p.null_count
        else:
            left -= 1
        if left < 0:
            raise PErr('null-multi перекрыл массив @%d' % p.i)


def _class_record(p, t):
    oid = p.i32()
    if t == _CLASS_WITH_ID:
        # ClassWithId: ObjectId, MetadataId (запасная раскладка - с Name)
        start = p.i
        meta = p.by_id.get(p.i32())
        if meta is None:
            p.i = start
            p.s7()
            meta = p.by_id.get(p.i32())
        if meta is None:
            raise PErr('ClassWithId без эталона @%d' % p.i)
        btypes, tcs = meta
        p.by_id[oid] = (btypes, tcs)
        _read_values(p, btypes, tcs)
        return 'ClassWithId'
    name = p.s7()
    n = p.count(_MAX_STR)
    for _ in range(n):
        p.s7()                            # MemberNames
    if t in (_SYS_CLASS_T, _CLASS_T):
        btypes = [p.u8() for _ in range(n)]
        tcs = _read_typeinfo(p, btypes)
        if t == _CLASS_T:
            p.i32()                       # LibraryId
    else:                                 # * без типов - эталон по имени
        if t == _CLASS:
            p.i32()                       # LibraryId
        meta = p.by_name.get(name)
        if meta is None or len(meta[0]) != n:
            raise PErr('класс без типов и без эталона @%d' % p.i)
        btypes, tcs = meta
    p.by_id[oid] = (btypes, tcs)
    p.by_name[name] = (btypes, tcs)
    _read_values(p, btypes, tcs)
    return REC[t]


def _parse_record(p):
    t = p.u8()
    name = REC.get(t)
    if name is None:
        raise PErr('unknown record 0x%02x @%d' % (t, p.i - 1))
    if t == _HDR:
        p.i32(); p.i32(); p.i32(); p.i32()
        return name
    if t in (_CLASS_WITH_ID, _SYS_CLASS, _CLASS, _SYS_CLASS_T, _CLASS_T):
        return _class_record(p, t)
    if t == _STR:
        p.i32(); p.s7()
        return name
    if t == _BARR:
        oid = p.i32()
        at = p.u8()                       # BinaryArrayTypeEnum
        rank = p.count(32, 'rank')
        lengths = [p.i32() for _ in range(rank)]
        if any(l < 0 or l > _MAX_COUNT for l in lengths):
            raise PErr('bad length @%d' % p.i)
        if at in (3, 4, 5):               # *Offset -> LowerBounds
            for _ in range(rank):
                p.i32()
        if at in (0, 3):                  # Single / SingleOffset
            total = lengths[0] if lengths else 0
        elif at in (1, 2, 4, 5):          # Jagged/Rectangular и offset-варианты
            total = 1
            for l in lengths:
                total *= l
        else:
            raise PErr('bad ArrayType %d @%d' % (at, p.i))
        bt = p.u8()
        tc = None
        if bt in (BT_PRIM, BT_PRIMARR):
            tc = p.u8()
        elif bt == BT_SYSC:
            p.s7()
        elif bt == BT_CLS:
            p.s7()
            p.i32()
        elif bt > BT_PRIMARR or bt < 0:
            raise PErr('bad BinaryType %d @%d' % (bt, p.i))
        _array_elements(p, total, bt, tc)
        p.by_id[oid] = None
        return name
    if t == _MPT:
        _tc_read(p, p.u8())
        return name
    if t == _MREF:
        p.i32()
        return name
    if t == _NULL:
        return name
    if t == _END:
        return name
    if t == _LIB:
        p.i32(); p.s7()
        return name
    if t == _NULL256:
        p.null_count = p.u8()
        return name
    if t == _NULLN:
        p.null_count = p.count(_MAX_COUNT, 'nullcount')
        return name
    if t == _ARR_P:
        p.i32()
        n = p.count(_MAX_COUNT, 'len')
        _tc_read_multi(p, n, p.u8())
        return name
    if t in (_ARR_O, _ARR_S):
        p.i32()
        n = p.count(_MAX_COUNT, 'len')
        _array_elements(p, n, BT_OBJ)
        return name
    raise PErr('unhandled %s' % name)


def validate(data):
    """(True, 'N записей') - поток корректен и читается ровно до конца;
    (False, причина) - битый/усечённый/чужой файл."""
    if not data:
        return False, 'пусто'
    p = P(data)
    try:
        if _parse_record(p) != 'SerializationHeaderRecord':
            return False, 'нет заголовка'
        n = 0
        while True:
            r = _parse_record(p)
            n += 1
            if r == 'MessageEnd':
                break
            if n > _MAX_RECORDS:
                return False, 'слишком много записей'
        if p.i != len(data):
            return False, 'хвост %d Б @%d/%d' % (len(data) - p.i, p.i,
                                                  len(data))
        return True, '%d записей' % n
    except PErr as e:
        return False, str(e)
    except RecursionError:
        return False, 'слишком глубокая вложенность'
    except Exception as e:
        return False, '%r' % (e,)


def is_valid(data):
    """True - поток BinaryFormatter читается без ошибок до последнего байта."""
    return validate(data)[0]
