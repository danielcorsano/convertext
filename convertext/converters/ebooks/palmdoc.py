"""Shared PalmDOC (LZ77) compression and the optional MOBI trailing records.

Both the MOBI v6 writer and the KF8/AZW3 writer/reader use these, so they live
in one place. The compressor and decompressor are exact inverses; FLIS and EOF
are the standard optional trailing records (a Kindle reads a file without them).
"""

import struct

FLIS = (b'FLIS\x00\x00\x00\x08\x00\x41\x00\x00\x00\x00\x00\x00'
        b'\xff\xff\xff\xff\x00\x01\x00\x03\x00\x00\x00\x03'
        b'\x00\x00\x00\x01\xff\xff\xff\xff')

EOF = b'\xe9\x8e\x0d\x0a'


def palmdoc_compress(data: bytes) -> bytes:
    """Compress data using PalmDOC LZ77 compression.

    Anchors a 3-byte match with bytes.rfind over the full 2047-byte window
    (C-speed), then extends up to 10 bytes; on a miss, a space followed by a
    character in 0x40-0x7F packs into one byte, else a literal is written.
    A match never overlaps the bytes it produces: decoders that copy with
    memmove rather than byte by byte would otherwise rebuild the wrong text.
    """
    result = bytearray()
    i = 0
    n = len(data)

    while i < n:
        best_len = 0
        best_dist = 0

        if n - i >= 3 and i >= 3:
            window_start = max(0, i - 2047)
            found = data.rfind(data[i:i + 3], window_start, i)
            if found != -1:
                length = 3
                while (length < 10 and i + length < n and found + length < i
                       and data[found + length] == data[i + length]):
                    length += 1
                best_len = length
                best_dist = i - found

        if best_len >= 3:
            code = 0x8000 | (best_dist << 3) | (best_len - 3)
            result.extend(struct.pack('>H', code))
            i += best_len
        elif data[i] == 0x20 and i + 1 < n and 0x40 <= data[i + 1] <= 0x7F:
            result.append(data[i + 1] ^ 0x80)
            i += 2
        elif 0x09 <= data[i] <= 0x7F:
            result.append(data[i])
            i += 1
        else:
            end = i + 1
            while end < n and end - i < 8 and not (0x09 <= data[end] <= 0x7F):
                end += 1
            count = end - i
            result.append(count)
            result.extend(data[i:end])
            i = end
    return bytes(result)


def strip_trailing_entries(record: bytes, extra_data_flags: int) -> bytes:
    """Remove a text record's trailing entries before decompression.

    Each flag bit above bit 0 adds an entry ending in its own size, a varint
    read backwards from the record's end (high bit on its first byte); entries
    are stacked with bit 1 outermost. Bit 0 is the multibyte overlap, whose
    size is the low two bits of its last byte plus one.
    """
    size = len(record)
    for bit in range(1, 16):
        if extra_data_flags & (1 << bit):
            value = 0
            for byte in record[max(0, size - 4):size]:
                value = (byte & 0x7F) if byte & 0x80 else (value << 7) | (byte & 0x7F)
            size -= value
    if extra_data_flags & 1 and size > 0:
        size -= (record[size - 1] & 3) + 1
    return record[:max(size, 0)]


def palmdoc_decompress(data: bytes) -> bytes:
    """Decompress PalmDOC compressed data."""
    result = []
    i = 0

    while i < len(data):
        c = data[i]
        i += 1

        if c == 0:
            result.append(0)
        elif 1 <= c <= 8:
            result.extend(data[i:i + c])
            i += c
        elif 0x09 <= c <= 0x7F:
            result.append(c)
        elif 0xC0 <= c:
            result.append(0x20)
            result.append(c ^ 0x80)
        else:
            if i < len(data):
                c2 = data[i]
                i += 1
                dist = ((c << 8 | c2) >> 3) & 0x7FF
                length = (c2 & 0x07) + 3
                start = len(result) - dist
                if start >= 0:
                    for _ in range(length):
                        if start < len(result):
                            result.append(result[start])
                            start += 1

    return bytes(result)
