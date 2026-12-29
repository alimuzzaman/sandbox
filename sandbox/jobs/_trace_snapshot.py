"""Bounded private reads for local job evidence and the Runs projection.

SQLite never opens the owner path: even a read-only WAL connection can write
shared-memory read marks. Unsupported or changing owner state is unavailable,
not an invitation to recover it or to fall back to a source connection.

The reader walks the owner's B-trees itself and reads only the pages on the
path to the requested rows (WAL frames up to the published head, else the
database file). It copies those rows into a private in-memory database built
from the owner's own table definitions, so callers keep plain SQL. Memory and
I/O follow the rows read, not the size of the job history.
"""

from __future__ import annotations

from contextlib import contextmanager
from itertools import islice
import os
from pathlib import Path
import sqlite3
import stat
import struct
import sys
import time


# The registry itself has no size cap. Reads that copied the whole database
# refused every nested apply's admission (recovery_context_invalid) once a busy
# server's job history passed the cap: 32 MiB on 2026-11-16, 256 MiB on
# 2026-12-06. Only the WAL, which the published head replays, is read whole.
WAL_BYTES = 256 * 1024 * 1024
ROW_BYTES = 16 * 1024 * 1024
PAGE_VISITS = 65_536
SCHEMA_ROWS = 4_096
TREE_DEPTH = 64
MAX_PAGE = 0xFFFF_FFFE
FRAME_LIMIT = 65_536
READ_BYTES = 65_536
_WAL_VERSION = 3_007_000
_NATIVE = '<' if sys.byteorder == 'little' else '>'


class SnapshotUnavailable(ValueError):
    def __init__(self):
        super().__init__('job_evidence_unavailable')


class SnapshotMissing(FileNotFoundError):
    def __init__(self):
        super().__init__('job_missing')


class SnapshotBudget:
    """Standalone legacy reads have a finite budget; traces pass their own."""

    def __init__(self, timeout_seconds: float = 2.5):
        # Admission already owns a five-second publication loop. A legacy
        # read must not add another five seconds to each pass through it.
        self.deadline = time.monotonic() + max(0.1, timeout_seconds)

    def remaining_seconds(self):
        return max(0.0, self.deadline - time.monotonic())

    @property
    def expired(self):
        return self.remaining_seconds() <= 0

    def check(self):
        if self.expired:
            raise SnapshotUnavailable()


def _require(condition):
    if not condition:
        raise SnapshotUnavailable()


def _identity(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid,
            info.st_nlink, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _stat_at(directory, name):
    try:
        return os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return None


def _read(descriptor, length, budget, *, offset=0):
    budget.check()
    _require(0 <= length <= WAL_BYTES)
    result = bytearray(length)
    budget.check()
    start = 0
    while start < length:
        budget.check()
        try:
            chunk = os.pread(descriptor, min(READ_BYTES, length - start), offset + start)
        except InterruptedError:
            continue
        # POSIX may return fewer bytes than asked; only end of file is a refusal.
        _require(0 < len(chunk) <= length - start)
        result[start:start + len(chunk)] = chunk
        start += len(chunk)
        budget.check()
    return result


def _compare(descriptor, expected, budget):
    for start in range(0, len(expected), READ_BYTES):
        budget.check()
        end = min(start + READ_BYTES, len(expected))
        _require(_read(descriptor, end - start, budget, offset=start) == expected[start:end])
        budget.check()


def _checksum(data, endian, state, budget):
    budget.check()
    _require(len(data) <= READ_BYTES and len(data) % 8 == 0)
    first, second = state
    for left, right in struct.iter_unpack(endian + 'II', data):
        first = (first + left + second) & 0xffffffff
        second = (second + right + first) & 0xffffffff
    budget.check()
    return first, second


def _page_size(value):
    _require(512 <= value <= 65_536 and value & (value - 1) == 0)
    return value


def _database_header(data, size, *, committed=False):
    _require(len(data) >= 100 and data[:16] == b'SQLite format 3\x00')
    value = int.from_bytes(data[16:18], 'big')
    page_size = _page_size(65_536 if value == 1 else value)
    _require(size % page_size == 0 and size >= page_size)
    _require(data[18:20] in (b'\x01\x01', b'\x02\x02'))
    _require(data[20] <= page_size - 480)
    # Records are decoded here, so text must be the UTF-8 SQLite stores by default.
    # A new WAL database's base header may still say 0 (unset); the committed
    # page 1 is what counts.
    _require(int.from_bytes(data[56:60], 'big') in ((1,) if committed else (0, 1)))
    return page_size


def _index_header(descriptor, budget):
    first = _read(descriptor, 96, budget)
    _require(first == _read(descriptor, 96, budget))
    _require(first[:48] == first[48:96])
    header = first[:48]
    (version, unused, change, initialized, big_endian, page_size,
     frames, pages, checksum_a, checksum_b) = struct.unpack('=IIIBBHIIII', header[:32])
    _require(version == _WAL_VERSION and initialized == 1 and big_endian in (0, 1))
    _require(_checksum(header[:40], _NATIVE, (0, 0), budget) ==
             struct.unpack('=II', header[40:48]))
    page_size = _page_size(65_536 if page_size == 1 else page_size)
    _require(frames <= FRAME_LIMIT and pages <= MAX_PAGE)
    return {'raw': bytes(first), 'page_size': page_size, 'frames': frames,
            'pages': pages, 'big_endian': big_endian, 'salt': bytes(header[32:40]),
            'checksum': (checksum_a, checksum_b)}


def _wal_header(data, head, budget):
    _require(len(data) >= 32)
    magic, version, page_size, sequence = struct.unpack('>IIII', data[:16])
    _require(magic in (0x377f0682, 0x377f0683) and version == _WAL_VERSION)
    _require(_page_size(page_size) == head['page_size'])
    _require(magic & 1 == head['big_endian'] and data[16:24] == head['salt'])
    endian = '>' if magic & 1 else '<'
    checksum = _checksum(data[:24], endian, (0, 0), budget)
    _require(checksum == struct.unpack('>II', data[24:32]))
    return endian, checksum




class _Pages:
    """The owner's committed pages: WAL frames up to the published head, else the base."""

    def __init__(self, descriptor, header, database_size, wal, head, budget):
        self.descriptor = descriptor
        self.budget = budget
        self.page_size = _database_header(header, database_size)
        self.usable = self.page_size - header[20]
        self.wal = wal
        self.frames = {}
        self.fetched = {}
        self.visits = 0
        base_pages = database_size // self.page_size
        # Base pages above the lowest committed size were dropped by a
        # truncating commit; only a later frame may supply them again.
        self.base_limit = base_pages
        if head is not None:
            _require(head['page_size'] == self.page_size)
        if head is None or head['frames'] == 0:
            _require(head is None or head['pages'] in (0, base_pages))
            self.total = base_pages
        else:
            _require(header[18:20] == b'\x02\x02' and bool(wal))
            self.total = self._replay(head)
        page = self.page(1)
        _require(_database_header(page, self.total * self.page_size, committed=True) == self.page_size)
        declared = int.from_bytes(page[28:32], 'big')
        if declared and page[24:28] == page[92:96]:
            _require(declared == self.total)

    def _replay(self, head):
        budget, wal, page_size = self.budget, self.wal, self.page_size
        endian, checksum = _wal_header(wal, head, budget)
        frame_size = 24 + page_size
        committed = 0
        highest = 0
        for number in range(head['frames']):
            budget.check()
            start = 32 + number * frame_size
            frame = memoryview(wal)[start:start + frame_size]
            _require(len(frame) == frame_size)
            page, committed = struct.unpack('>II', frame[:8])
            _require(0 < page <= MAX_PAGE and committed <= MAX_PAGE)
            _require(frame[8:16] == head['salt'])
            checksum = _checksum(frame[:8], endian, checksum, budget)
            checksum = _checksum(frame[24:], endian, checksum, budget)
            _require(checksum == struct.unpack('>II', frame[16:24]))
            self.frames[page] = start + 24
            highest = max(highest, page)
            if committed:
                # Discard pages each commit removed before their numbers are reused.
                self.base_limit = min(self.base_limit, committed)
                if highest > committed:
                    for index, dropped in enumerate([item for item in self.frames if item > committed]):
                        if index % 512 == 0:
                            budget.check()
                        del self.frames[dropped]
                    highest = committed
        _require(committed > 0 and committed == head['pages'] and checksum == head['checksum'])
        return committed

    def page(self, number):
        self.budget.check()
        self.visits += 1
        _require(self.visits <= PAGE_VISITS and 0 < number <= self.total)
        offset = self.frames.get(number)
        if offset is not None:
            return memoryview(self.wal)[offset:offset + self.page_size]
        _require(number <= self.base_limit)
        data = self.fetched.get(number)
        if data is None:
            data = bytes(_read(self.descriptor, self.page_size, self.budget,
                               offset=(number - 1) * self.page_size))
            self.fetched[number] = data
        return memoryview(data)


@contextmanager
def _owner_pages(path, budget):
    """One optimistic capture; no lock, SQLite connection, or retry on source.

    The body runs inside the capture. Afterwards every file identity, the
    published WAL head and each page that was read must still be unchanged.
    """
    budget.check()
    _require(hasattr(os, 'O_NOFOLLOW') and hasattr(os, 'O_DIRECTORY') and
             hasattr(os, 'pread') and hasattr(os, 'geteuid'))
    database = Path(path).expanduser().absolute()
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, 'O_CLOEXEC', 0)
    directory = None
    descriptors = {}
    sources = {}
    try:
        try:
            directory = os.open(database.parent, flags | os.O_DIRECTORY)
        except FileNotFoundError:
            raise SnapshotMissing() from None
        directory_info = os.fstat(directory)
        _require(stat.S_ISDIR(directory_info.st_mode) and directory_info.st_uid == os.geteuid())
        for suffix in ('', '-wal', '-shm', '-journal'):
            budget.check()
            name = database.name + suffix
            info = _stat_at(directory, name)
            if info is None:
                if not suffix:
                    raise SnapshotMissing()
                sources[suffix] = (name, None)
                continue
            _require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid() and info.st_nlink == 1)
            descriptor = os.open(name, flags, dir_fd=directory)
            descriptors[suffix] = descriptor
            _require(_identity(info) == _identity(os.fstat(descriptor)))
            sources[suffix] = (name, info)
            if not suffix:
                # Read the base before sampling the WAL and its index, so a
                # commit appended meanwhile is included in that later head.
                # The header and every base page used are read again after
                # the body and must still match. An oversized WAL is refused
                # first, without reading anything.
                early_wal = _stat_at(directory, database.name + '-wal')
                _require(info.st_size >= 512 and
                         (early_wal is None or early_wal.st_size <= WAL_BYTES))
                header = _read(descriptor, 100, budget)
        _require(sources['-journal'][1] is None or sources['-journal'][1].st_size == 0)
        database_size = sources[''][1].st_size
        wal_size = sources['-wal'][1].st_size if sources['-wal'][1] is not None else 0
        _require(database_size >= 512 and 0 <= wal_size <= WAL_BYTES)
        head = _index_header(descriptors['-shm'], budget) if '-shm' in descriptors else None
        _require(wal_size == 0 or head is not None)
        # SQLite can truncate a fully checkpointed WAL on last close while
        # retaining the published index. Never infer this from size alone.
        checkpointed = not wal_size and head is not None and head['frames'] > 0
        if checkpointed:
            _require('-wal' in descriptors and header[18:20] == b'\x02\x02')
            _require(head['pages'] * head['page_size'] == database_size)
        before_wal_header = _read(descriptors['-wal'], min(32, wal_size), budget) if wal_size else bytearray()

        def stable():
            budget.check()
            _require(_identity(os.fstat(directory)) == _identity(directory_info))
            _require(_identity(os.stat(database.parent, follow_symlinks=False)) == _identity(directory_info))
            for suffix, (name, info) in sources.items():
                current = _stat_at(directory, name)
                if info is None:
                    _require(current is None)
                else:
                    _require(current is not None and _identity(current) == _identity(info))
                    _require(_identity(os.fstat(descriptors[suffix])) == _identity(info))
            if head is not None:
                _require(_index_header(descriptors['-shm'], budget)['raw'] == head['raw'])
                if checkpointed:
                    # nBackfill follows the two 48-byte index headers.
                    backfill, = struct.unpack('=I', _read(descriptors['-shm'], 4, budget, offset=96))
                    _require(backfill == head['frames'])
            if wal_size:
                _require(_read(descriptors['-wal'], min(32, wal_size), budget) == before_wal_header)
            budget.check()

        wal = _read(descriptors['-wal'], wal_size, budget) if wal_size else bytearray()
        stable()
        prefix = 0 if head is None else 32 + head['frames'] * (24 + head['page_size'])
        if wal_size:
            _require(prefix <= wal_size)
        active = dict(head, frames=0) if checkpointed else head
        pages = _Pages(descriptors[''], header, database_size, wal, active, budget)
        yield pages
        stable()
        # Page 1 may have come from the WAL; the base header still chose the
        # page size and format, so it must not have changed either.
        _require(_read(descriptors[''], 100, budget) == header)
        for number, data in pages.fetched.items():
            budget.check()
            _require(_read(descriptors[''], len(data), budget,
                           offset=(number - 1) * pages.page_size) == data)
        if wal_size:
            _compare(descriptors['-wal'], memoryview(wal)[:prefix], budget)
        stable()
    except SnapshotMissing:
        raise
    except FileNotFoundError:
        # A file that disappears during capture invalidates the snapshot.
        raise SnapshotUnavailable() from None
    finally:
        for descriptor in descriptors.values():
            os.close(descriptor)
        if directory is not None:
            os.close(directory)


def _varint(data, offset):
    value = 0
    for index in range(8):
        _require(offset + index < len(data))
        byte = data[offset + index]
        value = (value << 7) | (byte & 0x7f)
        if byte < 0x80:
            return value, offset + index + 1
    _require(offset + 8 < len(data))
    return (value << 8) | data[offset + 8], offset + 9


def _signed(value):
    return value - (1 << 64) if value >= 1 << 63 else value


def _node(pages, number):
    data = pages.page(number)
    start = 100 if number == 1 else 0
    kind = data[start]
    _require(kind in (2, 5, 10, 13))
    count = int.from_bytes(data[start + 3:start + 5], 'big')
    interior = kind in (2, 5)
    pointers = start + (12 if interior else 8)
    _require(pointers + 2 * count <= pages.usable)
    cells = [int.from_bytes(data[pointers + 2 * index:pointers + 2 * index + 2], 'big')
             for index in range(count)]
    _require(all(pointers + 2 * count <= cell < pages.usable for cell in cells))
    # Interior cells start with a 4-byte child page number.
    _require(not interior or all(cell + 4 <= pages.usable for cell in cells))
    right = int.from_bytes(data[start + 8:start + 12], 'big') if interior else None
    # Callers parse cells from this view, so a varint or payload that runs on
    # can never read the reserved bytes at the end of the page.
    return data[:pages.usable], kind, cells, right


def _payload(pages, data, offset, size, index):
    usable = pages.usable
    _require(size <= ROW_BYTES)
    largest = (usable - 12) * 64 // 255 - 23 if index else usable - 35
    if size <= largest:
        _require(offset + size <= usable)
        return bytes(data[offset:offset + size])
    smallest = (usable - 12) * 32 // 255 - 23
    local = smallest + (size - smallest) % (usable - 4)
    if local > largest:
        local = smallest
    _require(offset + local + 4 <= usable)
    result = bytearray(data[offset:offset + local])
    following = int.from_bytes(data[offset + local:offset + local + 4], 'big')
    seen_overflow = set()
    while len(result) < size:
        _require(following != 0 and following not in seen_overflow)
        seen_overflow.add(following)
        page = pages.page(following)
        result += page[4:4 + min(usable - 4, size - len(result))]
        following = int.from_bytes(page[:4], 'big')
    _require(following == 0)
    return bytes(result)


_WIDTHS = {1: 1, 2: 2, 3: 3, 4: 4, 5: 6, 6: 8}


def _record(payload):
    size, offset = _varint(payload, 0)
    _require(offset <= size <= len(payload))
    kinds = []
    while offset < size:
        kind, offset = _varint(payload, offset)
        kinds.append(kind)
    _require(offset == size)
    values = []
    for kind in kinds:
        if kind in _WIDTHS:
            width = _WIDTHS[kind]
            _require(offset + width <= len(payload))
            value = int.from_bytes(payload[offset:offset + width], 'big', signed=True)
        elif kind == 7:
            width = 8
            _require(offset + width <= len(payload))
            value = struct.unpack('>d', payload[offset:offset + width])[0]
        elif kind in (0, 8, 9):
            width, value = 0, {0: None, 8: 0, 9: 1}[kind]
        else:
            _require(kind >= 12)
            width = (kind - 12) // 2
            _require(offset + width <= len(payload))
            value = bytes(payload[offset:offset + width])
            if kind % 2:
                try:
                    value = value.decode('utf-8')
                except UnicodeDecodeError:
                    raise SnapshotUnavailable() from None
        _require(offset + width <= len(payload))
        values.append(value)
        offset += width
    _require(offset == len(payload))
    return values


def _order(value):
    """SQLite's BINARY ordering across storage classes."""
    if value is None:
        return (0, 0)
    if isinstance(value, (int, float)):
        return (1, value)
    if isinstance(value, str):
        return (2, value.encode())
    return (3, value)


def _table_scan(pages, root, limit):
    rows = []
    pending = [root]
    seen = set()
    while pending:
        number = pending.pop()
        _require(number not in seen)
        seen.add(number)
        data, kind, cells, right = _node(pages, number)
        if kind == 5:
            pending.append(right)
            pending.extend(int.from_bytes(data[cell:cell + 4], 'big') for cell in cells)
            continue
        _require(kind == 13)
        for cell in cells:
            size, offset = _varint(data, cell)
            rowid, offset = _varint(data, offset)
            rows.append((_signed(rowid), _record(_payload(pages, data, offset, size, False))))
            _require(len(rows) <= limit)
    return rows


def _table_find(pages, root, rowid):
    number = root
    for _ in range(TREE_DEPTH):
        data, kind, cells, right = _node(pages, number)
        if kind == 5:
            number = right
            for cell in cells:
                if rowid <= _signed(_varint(data, cell + 4)[0]):
                    number = int.from_bytes(data[cell:cell + 4], 'big')
                    break
            continue
        _require(kind == 13)
        for cell in cells:
            size, offset = _varint(data, cell)
            key, offset = _varint(data, offset)
            if _signed(key) == rowid:
                return _record(_payload(pages, data, offset, size, False))
        return None
    raise SnapshotUnavailable()


def _index_find(pages, root, key):
    """Rowid of the one entry whose first column equals key in a unique index."""
    target = _order(key)
    number = root
    for _ in range(TREE_DEPTH):
        data, kind, cells, right = _node(pages, number)
        _require(kind in (2, 10))
        following = right
        for cell in cells:
            offset = cell
            child = None
            if kind == 2:
                child = int.from_bytes(data[offset:offset + 4], 'big')
                offset += 4
            values = _index_entry(pages, data, offset)
            here = _order(values[0])
            if here == target:
                return values[-1]
            if target < here:
                following = child
                break
        if kind == 10:
            return None
        number = following
    raise SnapshotUnavailable()


def _index_entry(pages, data, offset):
    size, offset = _varint(data, offset)
    values = _record(_payload(pages, data, offset, size, True))
    _require(len(values) >= 2 and type(values[-1]) is int)
    return values


def _descending_index(pages, root, depth=TREE_DEPTH):
    """Visit the rightmost index entries first, including interior entries."""
    _require(depth > 0)
    data, kind, cells, right = _node(pages, root)
    if kind == 10:
        for cell in reversed(cells):
            yield _index_entry(pages, data, cell)
        return
    _require(kind == 2)
    yield from _descending_index(pages, right, depth - 1)
    for cell in reversed(cells):
        yield _index_entry(pages, data, cell + 4)
        child = int.from_bytes(data[cell:cell + 4], 'big')
        yield from _descending_index(pages, child, depth - 1)


def _quote(name):
    return '"' + name.replace('"', '""') + '"'


def _table_layout(connection, schema, table):
    entry = schema.get(('table', table))
    if entry is None:
        return None
    root, sql = entry
    _require(type(root) is int and root > 0 and isinstance(sql, str) and
             sql[:13].upper() == 'CREATE TABLE ')
    connection.execute(sql)
    columns = connection.execute(f'PRAGMA table_xinfo({_quote(table)})').fetchall()
    _require(columns and all(item[6] == 0 for item in columns))
    names = [item[1] for item in columns]
    primary = [item for item in columns if item[5]]
    alias = (names.index(primary[0][1]) if len(primary) == 1 and
             str(primary[0][2]).upper() == 'INTEGER' else None)
    return root, names, alias


def _copy_row(pages, connection, schema, table, column, key):
    """Copy the row whose unique column equals key, if the owner has that table."""
    layout = _table_layout(connection, schema, table)
    if layout is None:
        return
    index_name = None
    for item in connection.execute(f'PRAGMA index_list({_quote(table)})').fetchall():
        if item[2] != 1 or item[4]:
            continue
        keys = [part for part in connection.execute(
            f'PRAGMA index_xinfo({_quote(item[1])})').fetchall() if part[5]]
        if len(keys) == 1 and keys[0][2] == column and keys[0][4] == 'BINARY' and keys[0][3] == 0:
            index_name = item[1]
            break
    _require(index_name is not None)
    index = schema.get(('index', index_name))
    _require(index is not None and type(index[0]) is int and index[0] > 0)
    rowid = _index_find(pages, index[0], key)
    if rowid is not None:
        _copy_entry(pages, connection, table, layout, rowid, ((column, key),))


def _copy_entry(pages, connection, table, layout, rowid, keys):
    root, names, alias = layout
    values = _table_find(pages, root, rowid)
    _require(values is not None and 0 < len(values) <= len(names))
    if alias is not None and alias < len(values):
        _require(values[alias] is None)
        values[alias] = rowid
    for column, key in keys:
        position = names.index(column)
        _require(position < len(values) and values[position] == key)
    # Columns added later by ALTER TABLE are absent from older records; the
    # private table applies the same declared defaults SQLite would read.
    selected = names[:len(values)]
    if alias is None or alias >= len(values):
        selected, values = ['rowid', *selected], [rowid, *values]
    connection.execute(
        f'INSERT INTO {_quote(table)}({",".join(map(_quote, selected))}) '
        f'VALUES ({",".join("?" * len(selected))})', values)


def _copy_newest_jobs(pages, connection, schema, limit):
    _require(type(limit) is int and 1 <= limit <= 100)
    layout = _table_layout(connection, schema, 'jobs')
    index = schema.get(('index', 'jobs_accepted'))
    _require(layout is not None and index is not None and type(index[0]) is int and index[0] > 0
             and index[1] == 'CREATE INDEX jobs_accepted ON jobs(accepted_at, job_id)')
    for entry in islice(_descending_index(pages, index[0]), limit):
        _require(len(entry) == 3 and isinstance(entry[0], str) and isinstance(entry[1], str))
        accepted_at, job_id, rowid = entry
        _copy_entry(pages, connection, 'jobs', layout, rowid,
                    (('accepted_at', accepted_at), ('job_id', job_id)))


def read_connection(path, *, budget, rows, newest_jobs: int | None = None):
    """Return a private query-only connection holding only the requested rows.

    rows holds (table, unique column, value) lookups, one per table. A table
    the owner lacks is left out, so queries against it fail like they would
    on the owner. newest_jobs requests a bounded jobs page in place of a job
    lookup.
    """
    connection = None
    try:
        budget.check()
        with _owner_pages(path, budget) as pages:
            schema = {}
            for _, values in _table_scan(pages, 1, SCHEMA_ROWS):
                _require(len(values) == 5)
                kind, name, _, root, sql = values
                if isinstance(kind, str) and isinstance(name, str):
                    schema[(kind, name)] = (root, sql)
            connection = sqlite3.connect(':memory:', timeout=min(2, budget.remaining_seconds()))
            connection.set_progress_handler(lambda: int(budget.expired), 1000)
            connection.execute('PRAGMA temp_store=MEMORY')
            for table, column, key in rows:
                _copy_row(pages, connection, schema, table, column, key)
            if newest_jobs is not None:
                _copy_newest_jobs(pages, connection, schema, newest_jobs)
            connection.commit()
        budget.check()
        connection.execute('PRAGMA query_only=ON')
        connection.row_factory = sqlite3.Row
        budget.check()
        return connection
    except MemoryError:
        if connection is not None:
            connection.close()
        raise SnapshotUnavailable() from None
    except BaseException:
        if connection is not None:
            connection.close()
        raise


def registry_wal_diagnostics(db_path):
    """Byte sizes of the registry database and its WAL against the read cap.

    Read-only: it stats the files and never opens them. A missing file
    counts as zero bytes; a file that cannot be stated for another reason
    (permissions, I/O) reports None, as do the WAL ratio and warning when the
    WAL size is unknown. wal_warning is set once the WAL passes three
    quarters of WAL_BYTES, before a stalled checkpoint blocks admission.
    """
    def size(path):
        try:
            info = os.stat(path, follow_symlinks=False)
        except (FileNotFoundError, NotADirectoryError):
            return 0
        except OSError:
            return None
        return info.st_size if stat.S_ISREG(info.st_mode) else 0

    database = Path(db_path).expanduser()
    wal_bytes = size(database.with_name(database.name + '-wal'))
    known = wal_bytes is not None
    return {
        'db_bytes': size(database),
        'wal_bytes': wal_bytes,
        'wal_limit_bytes': WAL_BYTES,
        'wal_ratio': round(wal_bytes / WAL_BYTES, 4) if known else None,
        'wal_warning': wal_bytes >= WAL_BYTES * 3 // 4 if known else None,
    }
