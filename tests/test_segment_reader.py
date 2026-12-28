# SPDX-License-Identifier: GPL-2.0-or-later
import pytest

pytest.importorskip("gi")

from lindvb.tuner import TS_PACKET, SegmentReader, SegmentStore  # noqa: E402


def packets(first, count):
    return b"".join(bytes([0x47, first + i]) + bytes(TS_PACKET - 2) for i in range(count))


def read_all(reader):
    out = b""
    for _ in range(100):
        data = reader.read()
        if data is None:
            break
        out += data
    return out


def test_reader_drains_the_tail_written_while_switching_segments(tmp_path):
    store = SegmentStore(tmp_path)
    head, tail, nxt = packets(0, 3), packets(3, 2), packets(5, 4)
    store.path(0).write_bytes(head)
    reader = SegmentReader(store, 0)
    assert reader.read() == head

    # The writer appends the tail of seg00000 and opens seg00001 right after
    # the reader hit the end of seg00000, before it looks for the next file.
    real_indices = store.indices
    state = {"done": False}

    def racing_indices():
        if not state["done"]:
            state["done"] = True
            with open(store.path(0), "ab") as f:
                f.write(tail)
            store.path(1).write_bytes(nxt)
        return real_indices()

    store.indices = racing_indices
    store.finished = True
    assert read_all(reader) == tail + nxt
    assert reader.offset == len(head + tail + nxt)


def test_reader_follows_segments_in_order(tmp_path):
    store = SegmentStore(tmp_path)
    parts = [packets(10 * i, 3) for i in range(3)]
    for i, p in enumerate(parts):
        store.path(i).write_bytes(p)
    store.finished = True
    assert read_all(SegmentReader(store, 0)) == b"".join(parts)
