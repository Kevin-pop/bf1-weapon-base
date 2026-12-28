"""Check BF1 sound graph exports. Write a new versioned weapon package only with --output."""
from __future__ import annotations

import argparse
from collections import Counter
import hashlib
from itertools import groupby
import json
from pathlib import Path
import re
import shutil
import struct
import tempfile
import zlib

from audio_ebx import decode
from audit_engine import array_counts, imports, unsorted_objects
from audit_fbmod import require, scan
from bf1_payload import MAX_BYTES, payload


def pad16(data):
    data.extend(bytes(-len(data) % 16))


def ordered_graph(raw, order=None):
    """Rebuild an all-export SoundPatchAsset. Never renumber GUIDs, node ports or array indices."""
    layout = {}
    rows = decode(raw, layout=layout)
    require(rows[0][0] == "SoundPatchAsset", "Expected a BF1 SoundPatchAsset")
    require(layout["export_groups"] == layout["group_count"], "Mixed export/private groups")
    require(not array_counts(raw), "EBX array lengths differ")
    guids = [r[1][16:] for r in rows]
    require(len(set(guids)) == len(rows) and all(any(g) for g in guids), "Duplicate or empty export GUID")
    if order is None:
        order = [0] + sorted(range(1, len(rows)), key=guids.__getitem__)
    require(order and order[0] == 0 and sorted(order) == list(range(len(rows))), "Invalid root or permutation")
    objects = layout["objects"]
    mapping = {old: new for new, old in enumerate(order)}
    body, end = layout["body"], layout["end"]
    start, groups, arrays = layout["start"], layout["groups"], layout["arrays"]
    array_end = arrays + 12*layout["array_count"]
    require(not any(raw[groups+4*layout["group_count"]:arrays]) and not any(raw[array_end:start]),
            "Unrecognized data in EBX header padding")
    last = body
    for ci, align, pos, stop in objects:
        require(align in (4, 8, 16) and pos + 16 <= stop and not any(raw[last:pos]),
                "Unsupported sound object layout")
        last = stop
    require(not any(raw[last:end]), "Unrecognized sound object tail")

    # Pointers also occur inside arrays of structs. Collect by byte address to handle aliases.
    data = bytearray(raw)
    internal = 0
    for at in layout["pointers"]:
        require(body <= at <= len(raw)-4, "Invalid pointer address")
        value, = struct.unpack_from("<I", raw, at)
        if value and not value >> 31:
            require(value-1 in mapping, "Internal reference outside sound graph")
            struct.pack_into("<I", data, at, mapping[value-1]+1)
            internal += 1

    # The instance table is a run-length encoding of consecutive class indices.
    runs = [(ci, sum(1 for _ in run)) for ci, run in groupby(objects[i][0] for i in order)]
    require(len(runs) <= 65535 and all(count <= 65535 for _, count in runs), "Too many EBX groups")
    head = bytearray(raw[:groups])
    for ci, count in runs:
        head.extend(struct.pack("<HH", ci, count))
    pad16(head)
    head.extend(raw[arrays:array_end])
    pad16(head)
    blob = bytearray()
    for i in order:
        _, align, pos, stop = objects[i]
        blob.extend(bytes(-len(blob) % align))
        blob.extend(data[pos:stop])
    # Cooked BF1 object sections keep a full padding block when already aligned.
    # Keep the array base on the next 16-byte boundary even in that case.
    blob.extend(bytes(16 - len(blob) % 16))
    tail = data[end:]
    pool = raw[start:body]
    struct.pack_into("<II", head, 4, len(head), len(pool)+len(blob)+len(tail))
    struct.pack_into("<HH", head, 16, len(runs), len(runs))
    struct.pack_into("<I", head, 36, len(blob))
    result = bytes(head + pool + blob + tail)
    require(len(result) <= MAX_BYTES, "Rebuilt graph exceeds the audit limit")
    return result, order, internal


def repair_graph(raw):
    """The inverse permutation must reproduce every byte, including all graph parameters."""
    result, order, internal = ordered_graph(raw)
    old = decode(raw, set())
    new = decode(result, set())
    require(new == [old[i] for i in order] and not unsorted_objects(result), "Export verification failed")
    require(not array_counts(result), "Array counts changed")
    inverse = [0] * len(order)
    for i, old_index in enumerate(order):
        inverse[old_index] = i
    replay, _, after = ordered_graph(result, inverse)
    require(replay == raw and internal == after, "Graph did not round-trip byte for byte")
    return result, dict(exports=len(order), internal_pointers=internal, moved=sum(
        i != x for i, x in enumerate(order)), inverse_verified=True)


def pack_blocks(data):
    stored = bytearray()
    for start in range(0, len(data), 65536):
        chunk = data[start:start+65536]
        compressed = zlib.compress(chunk)
        stored.extend(struct.pack(">IBBH", len(chunk), 2, len(compressed) >> 16, len(compressed) & 65535))
        stored.extend(compressed)
    return bytes(stored)


def inspect(path, rows):
    """Select graphs with actual cross-file lookup failures. Ignore unused private exports."""
    users = {}
    graphs = []
    with path.open("rb") as stream:
        for row in rows:
            if row["kind"] != "ebx" or row["index"] < 0 or row["handler"]:
                continue
            raw = payload(stream, row)
            for ref in imports(raw):
                users.setdefault(ref, set()).add(row["name"])
            if b"SoundPatchAsset\0" in raw and decode(raw, set())[0][0] == "SoundPatchAsset":
                graphs.append((row, unsorted_objects(raw)))
    for row, missing in graphs:
        used = {ref for ref in missing if users.get(ref, set()) - {row["name"]}}
        if used:
            yield row, used


def next_version(old):
    require(re.fullmatch(r"\d+(?:\.\d+)+", old), "Use a numeric dotted source version")
    head, last = old.rsplit(".", 1)
    return head + "." + str(int(last)+1)


def rewrite(source, destination, version, changes):
    """Replace only the selected payloads and metadata. Copy every other slot directly."""
    with source.open("rb") as src, destination.open("xb") as dst:
        prefix = src.read(24)
        offset, slots = struct.unpack_from("<QI", prefix, 12)
        header = bytearray(prefix + src.read(offset-24))
        table = list(struct.iter_unpack("<QQ", src.read(16*slots)))
        base = src.tell()
        for row, stored, size in changes.values():
            pos = row["sha1_offset"]
            require(header[pos:pos+20].hex() == row["sha1"], "Unexpected resource descriptor")
            struct.pack_into("<20sQ", header, pos, hashlib.sha1(stored).digest(), size)
        first = 25 + header[24] + 4
        meta = header[first:].split(b"\0", 6)
        require(len(meta) == 7 and meta[3], "Invalid package metadata")
        previous = bytes(meta[3])
        for i in (0, 3, 4):
            meta[i] = meta[i].replace(previous, version.encode("ascii"))
        header[first:] = b"\0".join(meta)
        struct.pack_into("<Q", header, 12, len(header))
        dst.write(header)
        dst.write(bytes(16*slots))
        begin = dst.tell()
        output_table = []
        for i, (relative, length) in enumerate(table):
            start = dst.tell()
            if i in changes:
                dst.write(changes[i][1])
            else:
                src.seek(base+relative)
                remaining = length
                while remaining:
                    block = src.read(min(remaining, 1 << 20))
                    require(block, "Truncated source payload")
                    dst.write(block)
                    remaining -= len(block)
            output_table.append((start-begin, dst.tell()-start))
        dst.seek(len(header))
        for pair in output_table:
            dst.write(struct.pack("<QQ", *pair))


def run(source, output=None):
    summary, rows = scan(source, verify=True, layout=True)
    result = dict(source=source.name, original=summary["sha256"], version=summary["version"], graphs=[])
    counts = Counter(r["index"] for r in rows)
    changes = {}
    for row, used in inspect(source, rows):
        info = dict(name=row["name"], failed_lookups=len(used))
        result["graphs"].append(info)
        if output is None:
            continue
        require(counts[row["index"]] == 1, "Shared graph slot requires a separate review")
        with source.open("rb") as stream:
            fixed, stats = repair_graph(payload(stream, row))
        info.update(stats)
        changes[row["index"]] = row, pack_blocks(fixed), len(fixed)
    if not changes:
        return result
    version = next_version(summary["version"])
    require(output.suffix.lower() == ".fbmod" and version in output.name, f"Use a .fbmod name containing {version}")
    require(not output.exists() and not output.is_symlink(), "Use a new output path")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as folder:
        staged = Path(folder)/output.name
        rewrite(source, staged, version, changes)
        check, updated = scan(staged, verify=True, layout=True)
        require(check["version"] == version and not list(inspect(staged, updated)), "Post-write audio audit failed")
        for a, b in zip(rows, updated, strict=True):
            skip = {"sha1_offset", "offset"}
            if a["index"] in changes:
                skip.update(("sha1", "size", "stored_bytes"))
                require(b["sha1"] == hashlib.sha1(changes[a["index"]][1]).hexdigest(), "Wrong patched graph")
            require({k: v for k, v in a.items() if k not in skip} ==
                    {k: v for k, v in b.items() if k not in skip}, "Unrelated resource changed")
        with staged.open("rb") as src, output.open("xb") as dst:
            shutil.copyfileobj(src, dst)
        result.update(mod=output.name, version=version, sha256=check["sha256"])
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--output", type=Path, help="Write one new .fbmod only if an affected graph exists")
    args = parser.parse_args()
    print(json.dumps(run(args.source, args.output), ensure_ascii=False, indent=2))
