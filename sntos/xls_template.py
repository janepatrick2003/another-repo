"""
Fill cells of an existing Excel 97-2003 workbook (.xls, BIFF8) without disturbing anything else in it.

Writing a new workbook from the data (xlwt, openpyxl, …) would throw away what a template is for: its VBA macros and
user forms, hidden list sheets, defined names, data-validation dropdowns, protection and formatting. This module edits
the template in place instead:

  * Workbook stream — string cells are added to one sheet: the strings go into the shared-string table (SST), the
    cells become LabelSst records, and the sheet's row blocks (Row / DbCell), Dimensions and Index records plus every
    absolute stream offset in the file (BoundSheet8, Index, ExtSST) are recomputed the way Excel writes them.
  * Compound file — only the Workbook stream is rewritten; every other stream (the VBA project included) keeps its
    bytes and its sectors.

Rebuilding a template with no cells reproduces it byte for byte (see the tests): that is the check that the recomputed
structures match what Excel itself wrote. Pure Python, no third-party packages.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import Mapping, Optional

# ── BIFF8 record types ─────────────────────────────────────────────────────────
_BOF, _EOF, _BOUNDSHEET, _SST, _EXTSST, _CONTINUE = 0x0809, 0x000A, 0x0085, 0x00FC, 0x00FF, 0x003C
_INDEX, _DIMENSIONS, _ROW, _DBCELL, _DEFCOLWIDTH = 0x020B, 0x0200, 0x0208, 0x00D7, 0x0055
_BLANK, _MULBLANK, _LABELSST, _FORMULA = 0x0201, 0x00BE, 0x00FD, 0x0006
# Cell records (each starts with rw, col) and the records that belong to the Formula before them.
_CELL_RECORDS = frozenset({0x0201, 0x00BE, 0x00FD, 0x0203, 0x027E, 0x00BD, 0x0006, 0x0204, 0x0205, 0x00D6})
_FORMULA_FOLLOWERS = frozenset({0x0207, 0x0221, 0x04BC, 0x0236})  # String, Array, ShrFmla, Table
_CELL_TABLE = _CELL_RECORDS | _FORMULA_FOLLOWERS | {_ROW, _DBCELL}

_MAX_RECORD_DATA = 8224     # BIFF8 record payload limit (SST CONTINUE records follow it)
_ROWS_PER_BLOCK = 32        # Excel groups Row records in blocks of 32, each closed by a DbCell
_ROW_RECORD_SIZE = 20       # 4-byte header + 16-byte Row payload
_DEFAULT_XF = 0x0F          # the default cell format of every BIFF8 workbook
_MAX_CELL_CHARS = 32_767    # BIFF8 string-cell limit
_F_UNSYNCED = 0x40          # Row flag: the height was set explicitly

# ── Compound File Binary ───────────────────────────────────────────────────────
_CFB_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_FREESECT, _ENDOFCHAIN, _FATSECT = 0xFFFFFFFF, 0xFFFFFFFE, 0xFFFFFFFD
_DIR_ENTRY = 128
_HEADER_DIFAT = 109


class XlsTemplateError(ValueError):
    """The template is not a workbook this module can safely edit; nothing is written."""


@dataclass
class _Record:
    type: int
    data: bytes


# ═══════════════════════════════ public API ═══════════════════════════════════

def is_macro_workbook(data: bytes) -> bool:
    """True for an Excel file that carries a VBA project (.xls with _VBA_PROJECT_CUR, .xlsm with xl/vbaProject.bin)."""
    try:
        if data[:8] == _CFB_MAGIC:
            cfb = _Cfb(data)
            stack, seen = [cfb._entry(0)[4]], set()
            while stack:
                sid = stack.pop()
                if sid == _FREESECT or sid in seen:
                    continue
                seen.add(sid)
                name, kind, left, right, *_ = cfb._entry(sid)
                if kind == 1 and name.casefold() == "_vba_project_cur":
                    return True
                stack += [left, right]
            return False
        if data[:2] == b"PK":
            import io
            import zipfile

            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                return any(n.casefold().endswith("vbaproject.bin") for n in zf.namelist())
    except Exception:
        return False
    return False


def read_workbook_stream(xls: bytes) -> bytes:
    """The BIFF8 Workbook stream of an .xls file."""
    cfb = _Cfb(xls)
    return cfb.read_stream(cfb.find_root_stream("Workbook"))


def fill_string_cells(
    xls: bytes,
    sheet_name: str,
    cells: Mapping[tuple[int, int], str],
    *,
    format_row: Optional[int] = None,
    row_heights: Optional[Mapping[int, int]] = None,
) -> bytes:
    """
    A copy of `xls` with string values written into `sheet_name`.

    cells:       {(row, col): text}, 0-based (row 1 / column D is (1, 3)).
    format_row:  a new cell takes the format of the cell already at its position; failing that, the format of the
                 cell in this row and the same column (e.g. a template's first, empty data row); failing that, the
                 column's default format.
    row_heights: {row: height in twips (1/20 pt)} for rows whose height should be set explicitly.
    """
    cfb = _Cfb(xls)
    sid = cfb.find_root_stream("Workbook")
    stream = cfb.read_stream(sid)
    new_stream = _fill_workbook_stream(stream, sheet_name, cells, format_row, row_heights or {})
    return cfb.replace_stream(sid, new_stream)


# ═══════════════════════════════ BIFF8 stream ═════════════════════════════════

def _parse_records(stream: bytes) -> tuple[list[_Record], bytes]:
    records: list[_Record] = []
    pos = 0
    while pos + 4 <= len(stream):
        rtype, size = struct.unpack_from("<HH", stream, pos)
        if pos + 4 + size > len(stream):
            break
        records.append(_Record(rtype, stream[pos + 4: pos + 4 + size]))
        pos += 4 + size
    return records, stream[pos:]


def _offsets(records: list[_Record]) -> list[int]:
    out, pos = [], 0
    for rec in records:
        out.append(pos)
        pos += 4 + len(rec.data)
    return out


def _substream_end(records: list[_Record], bof: int) -> int:
    """Index of the Eof closing the substream that starts at `bof` (embedded charts nest their own Bof/Eof)."""
    depth = 0
    for i in range(bof, len(records)):
        if records[i].type == _BOF:
            depth += 1
        elif records[i].type == _EOF:
            depth -= 1
            if depth == 0:
                return i
    raise XlsTemplateError("unterminated substream")


def _boundsheet_name(data: bytes) -> str:
    cch, flags = data[6], data[7]
    raw = data[8: 8 + cch * (2 if flags & 1 else 1)]
    return raw.decode("utf-16-le") if flags & 1 else raw.decode("latin-1")


def _fill_workbook_stream(
    stream: bytes,
    sheet_name: str,
    cells: Mapping[tuple[int, int], str],
    format_row: Optional[int],
    row_heights: Mapping[int, int],
) -> bytes:
    records, trailing = _parse_records(stream)
    if not records or records[0].type != _BOF:
        raise XlsTemplateError("the Workbook stream does not start with a BOF record")
    offsets = _offsets(records)
    globals_end = _substream_end(records, 0)

    # Sheets, in BoundSheet8 order: their Bof records are found through the original stream offsets.
    by_offset = {off: i for i, off in enumerate(offsets)}
    boundsheets = [i for i in range(globals_end) if records[i].type == _BOUNDSHEET]
    sheet_bofs: list[_Record] = []
    target_bof: Optional[int] = None
    for i in boundsheets:
        position = struct.unpack_from("<I", records[i].data)[0]
        if position not in by_offset or records[by_offset[position]].type != _BOF:
            raise XlsTemplateError("a BoundSheet8 record does not point at a sheet")
        sheet_bofs.append(records[by_offset[position]])
        if _boundsheet_name(records[i].data) == sheet_name:
            target_bof = by_offset[position]
    if target_bof is None:
        raise XlsTemplateError(f"sheet {sheet_name!r} not found")

    sst = _SharedStrings.parse(records, globals_end)
    texts = list(dict.fromkeys(_clip(t) for t in cells.values()))
    isst = sst.add(texts)

    sheet_end = _substream_end(records, target_bof)
    new_sheet, labelsst_delta = _rebuild_cell_table(
        records[target_bof: sheet_end + 1],
        {cell: isst[_clip(text)] for cell, text in cells.items()},
        format_row,
        row_heights,
    )
    sst.total += labelsst_delta + len(cells)

    records = (
        records[: sst.first]
        + sst.records()
        + [r for r in records[sst.last + 1: target_bof] if r.type != _EXTSST]
        + new_sheet
        + records[sheet_end + 1:]
    )
    records = _place_extsst(records, sst)   # ExtSST goes right after the SST chain, sized for the new string count
    _fix_offsets(records, boundsheets_count=len(boundsheets), sheet_bofs=sheet_bofs, sst=sst)
    return b"".join(struct.pack("<HH", r.type, len(r.data)) + r.data for r in records) + trailing


def _clip(text: str) -> str:
    text = str(text if text is not None else "")
    return text if len(text) <= _MAX_CELL_CHARS else text[: _MAX_CELL_CHARS - 1] + "…"


# ── shared-string table ────────────────────────────────────────────────────────

class _SharedStrings:
    """The SST (+ CONTINUE records). Existing records are kept as they are; new strings go into new CONTINUE records."""

    def __init__(self) -> None:
        self.first = self.last = 0
        self.total = self.unique = 0
        self.dsst = 8
        self.chunks: list[bytes] = []                   # payloads: SST without its 8-byte header, then the CONTINUEs
        self.positions: list[tuple[int, int]] = []      # string start: (chunk index, offset in the chunk payload)
        self.plain: dict[str, int] = {}                 # text → index, for strings without rich runs / phonetics
        self._records: Optional[list[_Record]] = None
        self.extsst: Optional[_Record] = None

    @classmethod
    def parse(cls, records: list[_Record], globals_end: int) -> "_SharedStrings":
        sst = cls()
        try:
            sst.first = next(i for i in range(globals_end) if records[i].type == _SST)
        except StopIteration:
            raise XlsTemplateError("the workbook has no shared-string table") from None
        sst.last = sst.first
        while sst.last + 1 < globals_end and records[sst.last + 1].type == _CONTINUE:
            sst.last += 1
        sst.total, sst.unique = struct.unpack_from("<II", records[sst.first].data)
        sst.chunks = [records[sst.first].data[8:]] + [records[i].data for i in range(sst.first + 1, sst.last + 1)]
        ext = next((records[i] for i in range(sst.last + 1, globals_end) if records[i].type == _EXTSST), None)
        if ext is not None:
            sst.dsst = struct.unpack_from("<H", ext.data)[0] or 8
        sst._read_strings()
        return sst

    def _read_strings(self) -> None:
        chunks, k, off = self.chunks, 0, 0

        def take(n: int) -> bytes:  # bytes that may cross a record boundary (no option byte in between)
            nonlocal k, off
            out = b""
            while n:
                if off >= len(chunks[k]):
                    k, off = k + 1, 0
                    if k >= len(chunks):
                        raise XlsTemplateError("truncated shared-string table")
                piece = chunks[k][off: off + n]
                out, off, n = out + piece, off + len(piece), n - len(piece)
            return out

        for _ in range(self.unique):
            if off >= len(chunks[k]):
                k, off = k + 1, 0
            self.positions.append((k, off))
            cch, flags = struct.unpack("<HB", take(3))
            runs = struct.unpack("<H", take(2))[0] if flags & 0x08 else 0
            ext = struct.unpack("<I", take(4))[0] if flags & 0x04 else 0
            wide, remaining, parts = flags & 0x01, cch, []
            while remaining:
                if off >= len(chunks[k]):  # character data continues in the next record, after a new option byte
                    k, off = k + 1, 0
                    wide = chunks[k][0] & 0x01
                    off = 1
                width = 2 if wide else 1
                count = min(remaining, (len(chunks[k]) - off) // width)
                if count <= 0:
                    raise XlsTemplateError("malformed shared string")
                raw = chunks[k][off: off + count * width]
                parts.append(raw.decode("utf-16-le") if wide else raw.decode("latin-1"))
                off, remaining = off + count * width, remaining - count
            take(4 * runs + ext)
            if not runs and not ext:
                self.plain.setdefault("".join(parts), len(self.positions) - 1)

    def add(self, texts: list[str]) -> dict[str, int]:
        """SST index of each text; texts the table does not have yet are appended."""
        index: dict[str, int] = {}
        new_chunks: list[bytearray] = []
        for text in texts:
            if text in self.plain:
                index[text] = self.plain[text]
                continue
            data = text.encode("utf-16-le")
            header = struct.pack("<HB", len(data) // 2, 0x01)
            if not new_chunks or _MAX_RECORD_DATA - len(new_chunks[-1]) < len(header) + 2:
                new_chunks.append(bytearray())
            self.positions.append((len(self.chunks) + len(new_chunks) - 1, len(new_chunks[-1])))
            new_chunks[-1] += header
            while data:
                room = (_MAX_RECORD_DATA - len(new_chunks[-1])) // 2 * 2
                if room == 0:
                    new_chunks.append(bytearray(b"\x01"))  # continued character data: option byte, UTF-16
                    room = (_MAX_RECORD_DATA - 1) // 2 * 2
                new_chunks[-1] += data[:room]
                data = data[room:]
            self.plain[text] = index[text] = self.unique
            self.unique += 1
        self.chunks = self.chunks + [bytes(c) for c in new_chunks]
        return index

    def records(self) -> list[_Record]:
        if self._records is None:
            head = _Record(_SST, struct.pack("<II", self.total, self.unique) + self.chunks[0])
            self._records = [head] + [_Record(_CONTINUE, c) for c in self.chunks[1:]]
        else:
            self._records[0].data = struct.pack("<II", self.total, self.unique) + self.chunks[0]
        return self._records

    def extsst_size(self) -> int:
        return 2 + 8 * ((self.unique + self.dsst - 1) // self.dsst)

    def extsst_data(self, record_offsets: list[int]) -> bytes:
        """dsst, then for every dsst-th string: its absolute stream position and its offset inside its record."""
        out = bytearray(struct.pack("<H", self.dsst))
        for i in range(0, self.unique, self.dsst):
            k, off = self.positions[i]
            in_record = 4 + off + (8 if k == 0 else 0)   # record header (+ SST counts in the first record)
            out += struct.pack("<IHH", record_offsets[k] + in_record, in_record, 0)
        return bytes(out)


def _place_extsst(records: list[_Record], sst: _SharedStrings) -> list[_Record]:
    chain = sst.records()
    after = next(i for i, r in enumerate(records) if r is chain[-1]) + 1
    sst.extsst = _Record(_EXTSST, b"\x00" * sst.extsst_size())
    return records[:after] + [sst.extsst] + records[after:]


# ── the target sheet's cell table ──────────────────────────────────────────────

@dataclass
class _Cell:
    row: int
    col: int
    records: list[_Record]   # the cell record and, for a Formula, the records that belong to it

    @property
    def size(self) -> int:
        return sum(4 + len(r.data) for r in self.records)


def _xf_of(rec: _Record, col: int) -> int:
    if rec.type == _MULBLANK:
        first = struct.unpack_from("<H", rec.data, 2)[0]
        return struct.unpack_from("<H", rec.data, 4 + 2 * (col - first))[0]
    return struct.unpack_from("<H", rec.data, 4)[0]


def _columns(rec: _Record) -> range:
    row, first = struct.unpack_from("<HH", rec.data)
    if rec.type in (_MULBLANK, 0x00BD):  # MulBlank / MulRk: colFirst … colLast (last u16)
        return range(first, struct.unpack_from("<H", rec.data, len(rec.data) - 2)[0] + 1)
    return range(first, first + 1)


def _blank_cells(row: int, cols_xf: list[tuple[int, int]]) -> list[_Cell]:
    """Blank cells for the given (col, xf) pairs: MulBlank for runs of adjacent columns, Blank for single ones."""
    out: list[_Cell] = []
    run: list[tuple[int, int]] = []

    def flush() -> None:
        if len(run) == 1:
            col, xf = run[0]
            out.append(_Cell(row, col, [_Record(_BLANK, struct.pack("<HHH", row, col, xf))]))
        elif run:
            data = struct.pack("<HH", row, run[0][0]) + b"".join(struct.pack("<H", xf) for _, xf in run)
            out.append(_Cell(row, run[0][0], [_Record(_MULBLANK, data + struct.pack("<H", run[-1][0]))]))

    for col, xf in sorted(cols_xf):
        if run and col != run[-1][0] + 1:
            flush()
            run = []
        run.append((col, xf))
    flush()
    return out


def _rebuild_cell_table(
    sheet: list[_Record],
    values: Mapping[tuple[int, int], int],
    format_row: Optional[int],
    row_heights: Mapping[int, int],
) -> tuple[list[_Record], int]:
    """The sheet substream with `values` (SST indexes) written in; also returns the change in LabelSst count."""
    try:
        dims = next(i for i, r in enumerate(sheet) if r.type == _DIMENSIONS)
    except StopIteration:
        raise XlsTemplateError("the sheet has no Dimensions record") from None
    start = dims + 1
    end = start
    while end < len(sheet) and sheet[end].type in _CELL_TABLE:
        end += 1
    if any(r.type in _CELL_TABLE for r in sheet[end:]) or any(r.type in _CELL_TABLE for r in sheet[:dims]):
        raise XlsTemplateError("the sheet's cells are not in one block after Dimensions")

    rows: dict[int, bytes] = {}
    cells: list[_Cell] = []
    for rec in sheet[start:end]:
        if rec.type == _ROW:
            rows[struct.unpack_from("<H", rec.data)[0]] = rec.data
        elif rec.type in _CELL_RECORDS:
            row, col = struct.unpack_from("<HH", rec.data)
            cells.append(_Cell(row, col, [rec]))
        elif rec.type in _FORMULA_FOLLOWERS:
            if not cells or cells[-1].records[0].type != _FORMULA:
                raise XlsTemplateError("unexpected record after a cell")
            cells[-1].records.append(rec)

    original_xf = {(c.row, col): _xf_of(c.records[0], col)
                   for c in cells if c.records[0].type in (_BLANK, _MULBLANK, _LABELSST, 0x0203, 0x027E, 0x0204, 0x0205)
                   for col in _columns(c.records[0])}
    column_xf = _column_formats(sheet[:dims])
    touched_rows = {row for row, _ in values}
    labelsst_delta = 0

    # Take the target positions out of the existing cells (a MulBlank is split around them).
    kept: list[_Cell] = []
    for cell in cells:
        rec = cell.records[0]
        hit = [col for col in _columns(rec) if (cell.row, col) in values]
        if not hit:
            kept.append(cell)
            continue
        if rec.type == _LABELSST:
            labelsst_delta -= 1
        if rec.type == _MULBLANK:
            kept += _blank_cells(cell.row, [(col, _xf_of(rec, col)) for col in _columns(rec) if col not in hit])
        elif rec.type == 0x00BD:
            raise XlsTemplateError("cannot overwrite a cell stored in a MulRk record")

    for (row, col), isst in values.items():
        xf = original_xf.get((row, col))
        if xf is None and format_row is not None:
            xf = original_xf.get((format_row, col))
        if xf is None:
            xf = column_xf.get(col, _DEFAULT_XF)
        kept.append(_Cell(row, col, [_Record(_LABELSST, struct.pack("<HHHI", row, col, xf, isst))]))

    # Row records: existing ones are kept; new rows copy the format row's record (or a plain default row).
    by_row: dict[int, list[_Cell]] = {}
    for cell in kept:
        by_row.setdefault(cell.row, []).append(cell)
    template_row = rows.get(format_row) if format_row is not None else None
    for row, row_cells in by_row.items():
        lo = min(c.col for c in row_cells)
        hi = max(max(_columns(c.records[0])) for c in row_cells) + 1
        data = bytearray(rows.get(row) or template_row or _default_row(sheet[:dims]))
        struct.pack_into("<H", data, 0, row)
        col_mic, col_mac = struct.unpack_from("<HH", data, 2)
        if row not in rows:
            col_mic, col_mac = lo, hi
        struct.pack_into("<HH", data, 2, min(col_mic, lo), max(col_mac, hi))
        if row in row_heights:
            struct.pack_into("<H", data, 6, max(1, min(int(row_heights[row]), 8190)))
            data[12] |= _F_UNSYNCED
        rows[row] = bytes(data)

    for row_cells in by_row.values():
        if row_cells[0].row in touched_rows:
            row_cells.sort(key=lambda c: c.col)

    # Row blocks of 32 row numbers: Row records, the rows' cells, then a DbCell pointing back into the block. Like
    # Excel, a block range without rows between the first and the last one still gets an (empty) DbCell.
    table: list[_Record] = []
    dbcells: list[_Record] = []
    blocks = range(min(rows) // _ROWS_PER_BLOCK, max(rows) // _ROWS_PER_BLOCK + 1) if rows else range(0)
    for block in blocks:
        block_rows = sorted(r for r in rows if r // _ROWS_PER_BLOCK == block)
        if not block_rows:
            dbcell = _Record(_DBCELL, struct.pack("<I", 0))
            table.append(dbcell)
            dbcells.append(dbcell)
            continue
        table += [_Record(_ROW, rows[r]) for r in block_rows]
        offsets = [(len(block_rows) - 1) * _ROW_RECORD_SIZE]
        for r in block_rows:
            row_cells = by_row.get(r, [])
            for cell in row_cells:
                table += cell.records
            offsets.append(sum(c.size for c in row_cells))
        size = len(block_rows) * _ROW_RECORD_SIZE + sum(offsets[1:])
        dbcell = _Record(_DBCELL, struct.pack("<I", size) + b"".join(struct.pack("<H", o) for o in offsets[:-1]))
        table.append(dbcell)
        dbcells.append(dbcell)

    # Dimensions and Index only ever grow, so a template rebuilt without new cells stays byte-identical.
    all_cols = [col for cell in kept for col in _columns(cell.records[0])]
    rw_mic, rw_mac, col_mic, col_mac, reserved = struct.unpack_from("<IIHHH", sheet[dims].data)
    if rows:
        rw_mic, rw_mac = min(rw_mic, min(rows)), max(rw_mac, max(rows) + 1)
    if all_cols:
        col_mic, col_mac = min(col_mic, min(all_cols)), max(col_mac, max(all_cols) + 1)
    new_dims = _Record(_DIMENSIONS, struct.pack("<IIHHH", rw_mic, rw_mac, col_mic, col_mac, reserved))

    head = list(sheet[:dims])
    for i, rec in enumerate(head):
        if rec.type == _INDEX:
            _, i_mic, i_mac, ib_xf = struct.unpack_from("<IIII", rec.data)
            if rows:
                i_mic, i_mac = min(i_mic, min(rows)), max(i_mac, max(rows) + 1)
            head[i] = _Record(_INDEX, struct.pack("<IIII", 0, i_mic, i_mac, ib_xf) + b"\x00" * (4 * len(dbcells)))
            break
    return head + [new_dims] + table + list(sheet[end:]), labelsst_delta


def _column_formats(head: list[_Record]) -> dict[int, int]:
    out: dict[int, int] = {}
    for rec in head:
        if rec.type == 0x007D:  # ColInfo: colFirst, colLast, width, ixfe
            first, last, _, xf = struct.unpack_from("<HHHH", rec.data)
            for col in range(first, last + 1):
                out[col] = xf
    return out


def _default_row(head: list[_Record]) -> bytes:
    height = 255
    for rec in head:
        if rec.type == 0x0225:  # DefaultRowHeight: flags, miyRw
            height = struct.unpack_from("<H", rec.data, 2)[0]
    return struct.pack("<HHHHHHI", 0, 0, 0, height, 0, 0, 0x000F0100)


# ── absolute stream offsets ────────────────────────────────────────────────────

def _fix_offsets(records: list[_Record], *, boundsheets_count: int, sheet_bofs: list[_Record], sst: _SharedStrings) -> None:
    """Every field that holds an absolute stream position, recomputed after the edit (sizes no longer change)."""
    offsets = _offsets(records)
    where = {id(r): i for i, r in enumerate(records)}

    boundsheets = [r for r in records[: _substream_end(records, 0)] if r.type == _BOUNDSHEET]
    if len(boundsheets) != boundsheets_count:
        raise XlsTemplateError("sheet list changed while editing")
    for bs, bof in zip(boundsheets, sheet_bofs):
        bs.data = struct.pack("<I", offsets[where[id(bof)]]) + bs.data[4:]

    for bof in sheet_bofs:
        first = where[id(bof)]
        last = _substream_end(records, first)
        depth, index, defcolwidth, dbcells = 0, None, None, []
        for i in range(first, last + 1):
            rtype = records[i].type
            if rtype == _BOF:
                depth += 1
            elif rtype == _EOF:
                depth -= 1
            if depth != 1:
                continue
            if rtype == _INDEX and index is None:
                index = records[i]
            elif rtype == _DEFCOLWIDTH and defcolwidth is None:
                defcolwidth = offsets[i]
            elif rtype == _DBCELL:
                dbcells.append(offsets[i])
        if index is None:
            continue
        if len(index.data) != 16 + 4 * len(dbcells):
            raise XlsTemplateError("Index and DbCell records do not agree")
        ib_xf = defcolwidth if defcolwidth is not None else struct.unpack_from("<I", index.data, 12)[0]
        index.data = index.data[:12] + struct.pack("<I", ib_xf) + b"".join(struct.pack("<I", p) for p in dbcells)

    chain = sst.records()
    if sst.extsst is None:
        raise XlsTemplateError("ExtSST record missing")
    sst.extsst.data = sst.extsst_data([offsets[where[id(r)]] for r in chain])


# ═══════════════════════════════ compound file ════════════════════════════════

class _Cfb:
    """Just enough of the Compound File Binary format to read a stream and swap one in place."""

    def __init__(self, data: bytes) -> None:
        if data[:8] != _CFB_MAGIC:
            raise XlsTemplateError("not an Excel 97-2003 (.xls) file")
        self.buf = bytearray(data)
        self.ssz = 1 << struct.unpack_from("<H", data, 0x1E)[0]
        self.num_fat, self.first_dir = struct.unpack_from("<II", data, 0x2C)
        self.mini_cutoff = struct.unpack_from("<I", data, 0x38)[0]
        first_difat, num_difat = struct.unpack_from("<II", data, 0x44)
        if num_difat or first_difat not in (_ENDOFCHAIN, _FREESECT):
            raise XlsTemplateError("compound files with DIFAT sectors are not supported")
        self.fat_sectors = list(struct.unpack_from(f"<{_HEADER_DIFAT}I", data, 0x4C))[: self.num_fat]
        self.fat: list[int] = []
        for s in self.fat_sectors:
            self.fat += struct.unpack_from(f"<{self.ssz // 4}I", self.buf, self._at(s))
        excess = (len(self.buf) - self.ssz) % self.ssz
        if excess:
            self.buf += b"\x00" * (self.ssz - excess)
        self.dir_chain = self._chain(self.first_dir)

    def _at(self, sector: int) -> int:
        return (sector + 1) * self.ssz

    def _sectors(self) -> int:
        return len(self.buf) // self.ssz - 1

    def _chain(self, start: int) -> list[int]:
        chain, seen = [], set()
        while start not in (_ENDOFCHAIN, _FREESECT):
            if start in seen or start >= len(self.fat):
                raise XlsTemplateError("corrupt sector chain")
            seen.add(start)
            chain.append(start)
            start = self.fat[start]
        return chain

    def _entry_at(self, sid: int) -> int:
        per = self.ssz // _DIR_ENTRY
        return self._at(self.dir_chain[sid // per]) + (sid % per) * _DIR_ENTRY

    def _entry(self, sid: int) -> tuple[str, int, int, int, int, int, int]:
        at = self._entry_at(sid)
        name_len = struct.unpack_from("<H", self.buf, at + 64)[0]
        name = bytes(self.buf[at: at + max(name_len - 2, 0)]).decode("utf-16-le")
        kind = self.buf[at + 66]
        left, right, child = struct.unpack_from("<III", self.buf, at + 68)
        start, size = struct.unpack_from("<II", self.buf, at + 116)
        return name, kind, left, right, child, start, size

    def find_root_stream(self, name: str) -> int:
        """sid of the stream `name` directly under the root storage."""
        stack, seen = [self._entry(0)[4]], set()
        while stack:
            sid = stack.pop()
            if sid == _FREESECT or sid in seen:
                continue
            seen.add(sid)
            entry_name, kind, left, right, *_ = self._entry(sid)
            if kind == 2 and entry_name.casefold() == name.casefold():
                return sid
            stack += [left, right]
        raise XlsTemplateError(f"stream {name!r} not found")

    def read_stream(self, sid: int) -> bytes:
        *_, start, size = self._entry(sid)
        if size < self.mini_cutoff:
            raise XlsTemplateError("the stream is stored in the mini stream")
        data = b"".join(bytes(self.buf[self._at(s): self._at(s) + self.ssz]) for s in self._chain(start))
        return data[:size]

    def replace_stream(self, sid: int, data: bytes) -> bytes:
        """The file with stream `sid` replaced; every other stream keeps its bytes and sectors."""
        if len(data) < self.mini_cutoff:
            raise XlsTemplateError("the new stream would belong in the mini stream")
        *_, start, _size = self._entry(sid)
        reuse = self._chain(start)
        for s in reuse:
            self.fat[s] = _FREESECT
        reuse.reverse()                      # popped from the end → reused in their original order
        needed = -(-len(data) // self.ssz)
        chain = [self._allocate(reuse) for _ in range(needed)]
        for here, nxt in zip(chain, chain[1:] + [_ENDOFCHAIN]):
            self.fat[here] = nxt
        for i, s in enumerate(chain):
            piece = data[i * self.ssz: (i + 1) * self.ssz]
            self.buf[self._at(s): self._at(s) + self.ssz] = piece + b"\x00" * (self.ssz - len(piece))
        for i, s in enumerate(self.fat_sectors):
            part = self.fat[i * (self.ssz // 4): (i + 1) * (self.ssz // 4)]
            self.buf[self._at(s): self._at(s) + self.ssz] = struct.pack(f"<{len(part)}I", *part)
        struct.pack_into("<I", self.buf, 0x2C, len(self.fat_sectors))
        difat = self.fat_sectors + [_FREESECT] * (_HEADER_DIFAT - len(self.fat_sectors))
        struct.pack_into(f"<{_HEADER_DIFAT}I", self.buf, 0x4C, *difat)
        at = self._entry_at(sid)
        struct.pack_into("<II", self.buf, at + 116, chain[0], len(data))
        struct.pack_into("<I", self.buf, at + 124, 0)
        return bytes(self.buf)

    def _allocate(self, reuse: list[int]) -> int:
        if reuse:
            s = reuse.pop()
            self.fat[s] = _ENDOFCHAIN                  # taken; linked by the caller
            return s
        for s in range(min(self._sectors(), len(self.fat))):
            if self.fat[s] == _FREESECT:
                self.fat[s] = _ENDOFCHAIN          # reserved; linked by the caller
                return s
        s = self._sectors()
        self.buf += b"\x00" * self.ssz
        while s >= len(self.fat):                 # the FAT must describe the new sector: add a FAT sector
            if len(self.fat_sectors) >= _HEADER_DIFAT:
                raise XlsTemplateError("the file would need DIFAT sectors")
            fat_sector = self._sectors()
            self.buf += b"\x00" * self.ssz
            self.fat += [_FREESECT] * (self.ssz // 4)
            self.fat[fat_sector] = _FATSECT
            self.fat_sectors.append(fat_sector)
            if fat_sector == s:                    # the slot we were about to use became the FAT sector
                s = self._sectors()
                self.buf += b"\x00" * self.ssz
        self.fat[s] = _ENDOFCHAIN
        return s
