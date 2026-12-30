"""Read-only BF1 Weapon Base ABI 1 audit. Does not execute a plugin or load game banks."""
import hashlib
import json
from pathlib import Path
import re
import struct
import zlib

import audit_ant
from audit_fbmod import require

LOCAL = 0xed000000
FIRST = 0x80002
EXTERNAL = 0x80000  # Lower IDs are clips in a separate library
CONTROLLER = 0xC6094710
PROFILE = Path(__file__).resolve().parents[1] / "references" / "stock.json"


def inventory():
    return json.loads(PROFILE.read_text(encoding="utf-8"))


class Reader:
    def __init__(self, data):
        self.data = memoryview(data)
        self.at = 0

    def take(self, size):
        pos = self.at
        self.at += size
        require(self.at <= len(self.data), "U7 truncated data")
        return self.data[pos:self.at]

    def number(self, maximum=0xffffffff):
        n, = struct.unpack("<I", self.take(4))
        require(n <= maximum, "U7 length or count exceeds limit")
        return n

    def items(self):
        return range(self.number(1 << 20))

    def text(self):
        return bytes(self.take(self.number(65536))).decode("utf-8")

    def finish(self):
        require(self.at == len(self.data), "U7 trailing data")


def unpack(data):
    r = Reader(data)
    require(r.take(4) == b"BWL7", "U7 directory signature")
    blocks = {}
    budget = 512 << 20
    for _ in r.items():
        key = r.take(32).hex()
        packed, size = r.number(1 << 28), r.number(1 << 28)
        budget -= size
        require(key not in blocks and packed and size and budget >= 0, "U7 duplicate or oversized block")
        inflater = zlib.decompressobj(-15)
        value = inflater.decompress(r.take(packed), size + 1)
        require(inflater.eof and not inflater.unused_data and len(value) == size, "U7 invalid DEFLATE size")
        blocks[key] = value
    r.finish()
    return blocks


def stock_clips(record, end):
    """Count references to clips outside the main bank. Every one needs its own waiting slot."""
    if audit_ant.u(record, 36) != CONTROLLER:
        return 0
    require(end >= 64, "U7 controller bounds")
    count = audit_ant.u(record, 48)
    start = 16 + int.from_bytes(record[56:64], "big")
    require(start >= 64 and start + 4*count <= end, "U7 controller clip list")
    return sum(0 < audit_ant.u(record, start + 4*i) < EXTERNAL for i in range(count))


def check_unit(data, owner, blobs, clips):
    r = Reader(data)
    require(r.take(4) == b"PRO7" and r.text() == owner, "U7 unit identity mismatch")
    width = r.number(1 << 20)
    column = r.take(1)[0]
    require(column in (0, 1), "U7 column flag")
    deps = {}
    for _ in r.items():
        lib = r.text()
        require(lib not in deps and re.fullmatch(r"\w+", lib), "U7 duplicate or invalid dependency")
        deps[lib] = r.take(32).hex()
    exports = {}
    for _ in r.items():
        key = r.take(16).hex()
        require(key not in exports and int(key, 16), "U7 duplicate or empty export")
        exports[key] = r.number()
    nodes = r.items()

    def resolve(value):
        require(0 < value < LOCAL + len(nodes), "U7 reference outside unit")

    for value in exports.values():
        resolve(value)
    groups = set()
    fixes = 0
    external = 0
    for index in nodes:
        group, other, choice = r.text(), r.number(), r.number()
        slot, field = r.number(), r.number()
        r.text()
        r.text()
        links, = struct.unpack("<i", r.take(4))
        if other:
            require(column and FIRST <= other < LOCAL and group not in groups, "U7 shared vector conflict")
            groups.add(group)
            resolve(choice)
        offsets = [r.number() for _ in r.items()]
        require(len(set(offsets)) == len(offsets), "U7 duplicate relocation")
        fixes += len(offsets)
        length = r.number()
        if length:
            record = r.take(length)
        else:
            key, binding, target = r.take(32).hex(), r.number(), r.number()
            require(key in blobs and len(offsets) == 1, "U7 missing blob or invalid external relocation")
            record = blobs[key]
        require(len(record) >= 52 and record[:8] == b"GD.DATAb" and audit_ant.u(record, 8) == len(record),
                "U7 invalid record header")
        end = audit_ant.u(record, 12)
        require(48 <= end <= len(record)-4 and links <= len(record)//4, "U7 record bounds")
        if length:
            external += stock_clips(record, end)
        if slot:
            require(column and 48 <= slot <= end-4 and slot not in offsets, "U7 column field")
        if field:
            require(column and 48 <= field <= end-16, "U7 name field")
        for offset in offsets:
            require(48 <= offset <= end-4 and not offset % 4, "U7 relocation bounds")
            if length:
                symbol = audit_ant.u(record, offset)
                require(symbol >= LOCAL, "U7 nonlocal relocation")
                resolve(symbol)
        if not length:
            require(48 <= binding <= end-4 and not audit_ant.u(record, binding)
                    and binding != offsets[0], "U7 external binding")
            # Use a representative local relocation only for reading the clip layout.
            # The actual indices depend on the stock bank and all enabled packages.
            clips.setdefault(key, (index, offsets[0], binding, target))
    tickets, extended, edited = {}, set(), set()
    ops = r.items()
    for index in ops:
        kind, host, offset, stride, value = (r.number() for _ in range(5))
        require(FIRST <= host < LOCAL and offset >= 48 and offset % 4 == 0, "U7 operation address")
        if kind == 1:
            require(column and host not in extended | edited, "U7 overlapping vector extension")
            extended.add(host)
        else:
            require(host not in extended, "U7 overlapping vector writes")
            edited.add(host)
        if kind in (1, 2, 3):
            resolve(value)
            if kind == 3:
                require(stride == 16, "U7 reference stride")
                tickets[index] = host
        elif kind == 4:
            require(stride == 2 and tickets.get(value) == host, "U7 invalid push_index")
        else:
            require(kind == 5 and (stride == 4 or (stride == 16 and not value)), "U7 invalid operation")
    r.finish()
    return dict(exports=sorted(exports), nodes=len(nodes), ops=len(ops), relocations=fixes,
                width=width, column=bool(column), dependencies=deps, stock_clips=external)


def registration(entries, packed, raw=False, profile=None):
    require(set(entries) == {"name", "format", "abi"} and entries["format"] == "7"
            and entries["abi"] == "1" and 0 < len(entries["name"]) <= 255, "U7 invalid header or ABI")
    expected = set((inventory() if profile is None else profile).values())
    blocks = unpack(packed)
    require(expected and expected <= blocks.keys(), "U7 missing stock fingerprint, check target profile")
    blobs = {k: v for k, v in blocks.items() if k not in expected}
    for key, record in blobs.items():
        require(hashlib.sha256(record).hexdigest() == key, "U7 blob hash or target profile mismatch")
    clips = {}
    banks = {k: check_unit(blocks[k], entries["name"], blobs, clips) for k in sorted(expected)}
    exports = sorted({key for bank in banks.values() for key in bank["exports"]})
    warnings = []
    if any(bank["exports"] != exports for bank in banks.values()):
        warnings.append("U7 exported roots vary by bank, inspect each selector")
    if clips.keys() != blobs.keys():
        warnings.append("U7 unreferenced data blocks")
    actions, records, view = {}, {}, bytearray()
    for key in sorted(clips):
        index, offset, binding, target = clips[key]
        buf = bytearray(blobs[key])
        struct.pack_into(">I", buf, offset, LOCAL + index)
        struct.pack_into(">I", buf, binding, target)
        if audit_ant.u(buf, 36) not in audit_ant.TYPES:
            warnings.append(f"U7 non-clip external record {key}")
            continue
        info = audit_ant.parse_record(memoryview(buf), len(view))
        # Report the canonical blob ID, not a made-up cross-package clip GUID.
        info.update(record_sha256=key, channel_key=None, clip_key=None)
        records[key] = info
        label = info["name"]
        if label in actions:
            label += "@" + key
        actions[label] = dict(key=key, codec=info["codec"], frames=info["nominal_frames"],
                              stored_name=info["name"])
        if raw:
            view.extend(buf)
    summary = dict(owner=entries["name"], format="7", abi=1, banks=banks, exports=exports,
                   extensions=["format=7"], actions=actions, alternates={}, records=len(records),
                   warnings=warnings, scope="Stored clips only. Confirm resolved channels and selectors after linking.")
    return (summary, records, memoryview(view)) if raw else summary
