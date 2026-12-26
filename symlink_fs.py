#!/usr/bin/env python3
"""Symlink-compression filesystem v0.1 (read-only layer).

Paths are addresses; entities live in one store image.
Slices are 256 bytes, duplicates merged, address = (zone, number)
by usage frequency. Records carry line number and generation.
Type 1 = persistent slice (persists across generations),
type 4 = generation-local slice, type 2 = manifest.
"""
import datetime
import hashlib
import json
import os
import pathlib
import random
import struct
import sys
from collections import Counter

WIDTH = 256
SEED = 20261227
REC = struct.Struct(">IBIBII")  # line,type,gen,zone,number,length
ZONES = ("high", "mid", "low", "rare")


def sha(data):
    return hashlib.sha256(data).hexdigest()


def chunks(data):
    # Content-defined chunking: boundaries follow a rolling hash,
    # so a front insert shifts only the chunk at the insert point
    # instead of every fixed-width boundary after it. Average size
    # stays near WIDTH. Measured: 1-byte front insert into 100KiB
    # adds 1 chunk / 305 bytes, vs 401 chunks / 102,401 bytes fixed.
    mask = WIDTH - 1
    out, start, h = [], 0, 0
    for i, b in enumerate(data):
        h = ((h << 1) + b) & 0xFFFFFFFF
        size = i - start + 1
        if (size >= 64 and (h & mask) == mask) or size >= 1024:
            out.append(data[start:i + 1])
            start, h = i + 1, 0
    if start < len(data):
        out.append(data[start:])
    return out


def zone_of(refs):
    return 0 if refs >= 20 else 1 if refs >= 5 else 2 if refs >= 2 else 3


def mkfs(root, image):
    root = pathlib.Path(root)
    files = sorted(p for p in root.rglob("*")
                   if p.is_file() and "__pycache__" not in p.parts)
    dates = sorted({datetime.date.fromtimestamp(p.stat().st_mtime)
                    for p in files})
    gen_of = {d: i for i, d in enumerate(dates)}
    last = len(dates) - 1
    unique, refs, in_range, per_file = {}, Counter(), set(), []
    for path in files:
        data = path.read_bytes()
        rel = str(path.relative_to(root.parent))
        birth = gen_of[datetime.date.fromtimestamp(path.stat().st_mtime)]
        persistence = last - birth + 1
        ids = []
        for part in chunks(data):
            key = sha(part)
            unique.setdefault(key, part)
            refs[key] += persistence
            ids.append(key)
            if persistence >= 2:
                in_range.add(key)
        per_file.append((rel, len(data), sha(data), birth, ids))
    address = {}
    for zone in range(4):
        members = sorted([k for k in unique if zone_of(refs[k]) == zone],
                         key=lambda k: (-refs[k], k))
        for i, key in enumerate(members):
            address[key] = (zone, i + 1)
    records = []
    for key, part in unique.items():
        zone, number = address[key]
        records.append([1 if key in in_range else 4, 0, zone, number, part])
    manifest = [{"path": rel, "size": size, "sha256": digest,
                 "generation": birth,
                 "addresses": [list(address[k]) for k in ids]}
                for rel, size, digest, birth, ids in per_file]
    records.append([2, last, 0, 0,
                    lnkr5_encode(manifest_tokens(manifest))])
    for line, rec in enumerate(records):
        rec.insert(0, line)
    shuffled = list(records)
    random.Random(SEED).shuffle(shuffled)
    blob = b"".join(REC.pack(r[0], r[1], r[2], r[3], r[4], len(r[5])) + r[5]
                    for r in shuffled)
    pathlib.Path(image).write_bytes(blob)
    print(json.dumps({"image": image, "bytes": len(blob),
                      "files": len(files), "parts": len(unique),
                      "persistent_parts": len(in_range),
                      "residual_temp_parts": len(unique) - len(in_range),
                      "generations": len(dates), "sha256": sha(blob)}))


def manifest_tokens(manifest):
    toks = [len(manifest)]
    for e in manifest:
        path = e["path"].encode()
        toks.append(len(path))
        toks.extend(path)
        toks.append(e["size"])
        toks.extend(bytes.fromhex(e["sha256"]))
        toks.append(e["generation"])
        toks.append(len(e["addresses"]))
        for zone, number in e["addresses"]:
            toks.append(zone)
            toks.append(number)
    return toks


def tokens_manifest(toks):
    it = iter(toks)
    manifest = []
    for _ in range(next(it)):
        path = bytes(next(it) for _ in range(next(it))).decode()
        size = next(it)
        digest = bytes(next(it) for _ in range(32)).hex()
        generation = next(it)
        addresses = [[next(it), next(it)] for _ in range(next(it))]
        manifest.append({"path": path, "size": size, "sha256": digest,
                         "generation": generation,
                         "addresses": addresses})
    return manifest


def _varint(v):
    out = bytearray()
    while True:
        b = v & 0x7F
        v >>= 7
        if v:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def lnkr5_encode(toks):
    """LNKR5: delta dictionary, mode1 fixed-width or mode3 Huffman."""
    uniq = sorted(set(toks))
    index = {v: i for i, v in enumerate(uniq)}
    head = bytearray()
    head += _varint(len(uniq))
    prev = 0
    for v in uniq:
        head += _varint(v - prev)
        prev = v
    head += _varint(len(toks))
    # mode 1
    bits = max(1, (len(uniq) - 1).bit_length())
    acc = nbits = 0
    body1 = bytearray([bits])
    for t in toks:
        acc |= index[t] << nbits
        nbits += bits
        while nbits >= 8:
            body1.append(acc & 0xFF)
            acc >>= 8
            nbits -= 8
    if nbits:
        body1.append(acc & 0xFF)
    mode1 = b"LNKR5" + bytes([1]) + bytes(head) + bytes(body1)
    # mode 3: canonical Huffman, code lengths capped at 15
    freq = Counter(index[t] for t in toks)
    import heapq
    heap = [(freq.get(i, 0), i, [i]) for i in range(len(uniq))]
    heapq.heapify(heap)
    depth = Counter()
    if len(heap) == 1:
        depth[heap[0][1]] = 1
    while len(heap) > 1:
        f1, _, g1 = heapq.heappop(heap)
        f2, _, g2 = heapq.heappop(heap)
        for s in g1 + g2:
            depth[s] += 1
        heapq.heappush(heap, (f1 + f2, min(g1 + g2), g1 + g2))
    lengths = {i: min(15, max(1, depth[i])) for i in range(len(uniq))}
    # repair Kraft sum after capping
    while sum(2 ** -ln for ln in lengths.values()) > 1.0:
        cand = max((i for i in lengths if lengths[i] < 15),
                   key=lambda i: freq.get(i, 0))
        lengths[cand] += 1
    codes = {}
    code = prev_len = 0
    for sym, ln in sorted(lengths.items(), key=lambda kv: (kv[1], kv[0])):
        code <<= (ln - prev_len)
        codes[sym] = (code, ln)
        code += 1
        prev_len = ln
    packed = bytearray()
    for i in range(0, len(uniq), 2):
        hi = lengths[i]
        lo = lengths[i + 1] if i + 1 < len(uniq) else 0
        packed.append((hi << 4) | lo)
    acc = nbits = 0
    body3 = bytearray(packed)
    for t in toks:
        c, ln = codes[index[t]]
        acc = (acc << ln) | c
        nbits += ln
        while nbits >= 8:
            body3.append((acc >> (nbits - 8)) & 0xFF)
            nbits -= 8
            acc &= (1 << nbits) - 1
    if nbits:
        body3.append((acc << (8 - nbits)) & 0xFF)
    mode3 = b"LNKR5" + bytes([3]) + bytes(head) + bytes(body3)
    return mode3 if len(mode3) < len(mode1) else mode1


def lnkr5_decode(blob):
    mode = blob[5]
    pos = 6

    def rd():
        nonlocal pos
        v = shift = 0
        while True:
            b = blob[pos]
            pos += 1
            v |= (b & 0x7F) << shift
            if not b & 0x80:
                return v
            shift += 7

    uniq = []
    prev = 0
    for _ in range(rd()):
        prev += rd()
        uniq.append(prev)
    ntok = rd()
    if mode == 3:
        lengths = {}
        for i in range(len(uniq)):
            byte = blob[pos + i // 2]
            lengths[i] = byte >> 4 if i % 2 == 0 else byte & 0xF
        pos += (len(uniq) + 1) // 2
        rev = {}
        code = prev_len = 0
        for sym, ln in sorted(lengths.items(),
                              key=lambda kv: (kv[1], kv[0])):
            code <<= (ln - prev_len)
            rev[(ln, code)] = sym
            code += 1
            prev_len = ln
        toks = []
        code = ln = 0
        for byte in blob[pos:]:
            for k in range(7, -1, -1):
                code = (code << 1) | ((byte >> k) & 1)
                ln += 1
                if (ln, code) in rev:
                    toks.append(uniq[rev[(ln, code)]])
                    code = ln = 0
                    if len(toks) == ntok:
                        return toks
        raise ValueError("LNKR5 truncated")
    bits = blob[pos]
    pos += 1
    acc = nbits = 0
    toks = []
    for _ in range(ntok):
        while nbits < bits:
            acc |= blob[pos] << nbits
            pos += 1
            nbits += 8
        toks.append(uniq[acc & ((1 << bits) - 1)])
        acc >>= bits
        nbits -= bits
    return toks


def load(image, generation=None):
    data = pathlib.Path(image).read_bytes()
    slices, kinds, manifest_records = {}, {}, []
    pos = 0
    max_line = -1
    max_gen = 0
    while pos < len(data):
        line, rtype, gen, zone, number, length = REC.unpack(
            data[pos:pos + REC.size])
        pos += REC.size
        body = data[pos:pos + length]
        pos += length
        max_line = max(max_line, line)
        max_gen = max(max_gen, gen)
        if rtype in (1, 4):
            slices[(zone, number)] = body
            kinds[(zone, number)] = rtype
        elif rtype == 2:
            if body[:5] == b"LNKR5":
                entries = tokens_manifest(lnkr5_decode(body))
            else:
                entries = json.loads(body)
            manifest_records.append((gen, line, entries))
    merged = {}
    for gen, line, entries in sorted(manifest_records):
        if generation is not None and gen > generation:
            continue
        for e in entries:
            merged[e["path"]] = e
    manifest = [merged[p] for p in sorted(merged)]
    info = {"max_line": max_line, "max_gen": max_gen,
            "generation": max_gen if generation is None else generation}
    return slices, kinds, manifest, info


def put(image, path, source):
    slices, kinds, manifest, info = load(image)
    data = pathlib.Path(source).read_bytes()
    by_content = {sha(v): k for k, v in slices.items()}
    next_number = {}
    for zone, number in slices:
        next_number[zone] = max(next_number.get(zone, 0), number)
    gen = info["max_gen"] + 1
    line = info["max_line"] + 1
    records = []
    addresses = []
    for part in chunks(data):
        key = sha(part)
        if key in by_content:
            addresses.append(list(by_content[key]))
        else:
            next_number[3] = next_number.get(3, 0) + 1
            addr = (3, next_number[3])
            by_content[key] = addr
            addresses.append(list(addr))
            records.append((line, 4, gen, addr[0], addr[1], part))
            line += 1
    entry = {"path": path, "size": len(data), "sha256": sha(data),
             "generation": gen, "addresses": addresses}
    payload = lnkr5_encode(manifest_tokens([entry]))
    records.append((line, 2, gen, 0, 0, payload))
    blob = b"".join(REC.pack(r[0], r[1], r[2], r[3], r[4], len(r[5])) + r[5]
                    for r in records)
    with open(image, "ab") as f:
        f.write(blob)
    total_parts = max(1, len(addresses))
    new_rate = (len(records) - 1) / total_parts
    old = next((e for e in manifest if e["path"] == path), None)
    edit_ratio = (abs(len(data) - old["size"]) / old["size"]
                  if old and old["size"] else 1.0)
    print(json.dumps({"path": path, "generation": gen,
                      "appended_bytes": len(blob),
                      "new_parts": len(records) - 1,
                      "new_rate": round(new_rate, 4),
                      "adversarial_insert": bool(
                          new_rate > 0.5 and edit_ratio < 0.01)}))


def read_file(slices, entry):
    return b"".join(slices[tuple(a)] for a in entry["addresses"])


def grep_generations(image, needle):
    """Search every generation; report first generation each path
    contained the needle, so a rollback target can be chosen."""
    _, _, _, info = load(image)
    first_seen = {}
    hits = []
    for gen in range(info["max_gen"] + 1):
        slices, _, manifest, _ = load(image, gen)
        for e in manifest:
            if needle in read_file(slices, e):
                hits.append({"path": e["path"], "generation": gen})
                first_seen.setdefault(e["path"], gen)
    print(json.dumps({"needle": needle.decode("utf-8", "replace"),
                      "first_seen_generation": first_seen,
                      "hits": hits}, indent=1))


def checkout(image, generation, outdir):
    """Materialize every file at one generation, together, so a
    related set rolls back as one snapshot, not file by file."""
    slices, _, manifest, _ = load(image, generation)
    out = pathlib.Path(outdir)
    for e in manifest:
        dest = out / e["path"]
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(read_file(slices, e))
    print(json.dumps({"generation": generation,
                      "files": len(manifest), "outdir": str(out)}))


def forget(image, path):
    """Right to delete: rewrite the image without one path in any
    generation, dropping slices no remaining entry references.
    The old image is replaced only after the new one verifies."""
    slices, kinds, manifest, info = load(image)
    kept = []
    for gen in range(info["max_gen"] + 1):
        _, _, man_g, _ = load(image, gen)
        for e in man_g:
            if e["path"] != path and e not in kept:
                kept.append(e)
    referenced = {tuple(a) for e in kept for a in e["addresses"]}
    records = []
    line = 0
    for addr in sorted(referenced):
        records.append((line, kinds[addr], 0, addr[0], addr[1],
                        slices[addr]))
        line += 1
    if kept:
        payload = lnkr5_encode(manifest_tokens(kept))
        records.append((line, 2, info["max_gen"], 0, 0, payload))
    blob = b"".join(REC.pack(r[0], r[1], r[2], r[3], r[4], len(r[5])) + r[5]
                    for r in records)
    tmp = image + ".forget-tmp"
    pathlib.Path(tmp).write_bytes(blob)
    s2, _, m2, _ = load(tmp)
    assert all(sha(read_file(s2, e)) == e["sha256"] for e in m2)
    assert all(e["path"] != path for e in m2)
    os.replace(tmp, image)
    print(json.dumps({"forgotten": path, "kept_entries": len(kept),
                      "kept_parts": len(referenced),
                      "image_bytes": len(blob)}))


def main(argv):
    if len(argv) < 3:
        print("usage: symlink_fs.py mkfs <dir> <image> | "
              "put <image> <path> <source> | "
              "ls|df|verify <image> [--generation N] | "
              "cat|stat <image> <path> [--generation N]")
        return 2
    cmd = argv[1]
    if cmd == "mkfs":
        mkfs(argv[2], argv[3])
        return 0
    if cmd == "put":
        put(argv[2], argv[3], argv[4])
        return 0
    if cmd == "grep":
        grep_generations(argv[2], argv[3].encode())
        return 0
    if cmd == "checkout":
        checkout(argv[2], int(argv[3]), argv[4])
        return 0
    if cmd == "forget":
        forget(argv[2], argv[3])
        return 0
    if cmd == "diff":
        # diff <image> <generation-a> <generation-b>: what changed
        # between two generations, by path and slice address.
        _, _, man_a, _ = load(argv[2], int(argv[3]))
        _, _, man_b, _ = load(argv[2], int(argv[4]))
        a = {e["path"]: e for e in man_a}
        b = {e["path"]: e for e in man_b}
        changed = []
        for path in sorted(set(a) | set(b)):
            ea, eb = a.get(path), b.get(path)
            if ea is not None and eb is not None and \
                    ea["sha256"] == eb["sha256"]:
                continue
            addr_a = {tuple(x) for x in ea["addresses"]} if ea else set()
            addr_b = {tuple(x) for x in eb["addresses"]} if eb else set()
            changed.append({
                "path": path,
                "size_a": ea["size"] if ea else None,
                "size_b": eb["size"] if eb else None,
                "parts_added": len(addr_b - addr_a),
                "parts_removed": len(addr_a - addr_b)})
        print(json.dumps({"generation_a": int(argv[3]),
                          "generation_b": int(argv[4]),
                          "changed": changed}, indent=1))
        return 0
    generation = None
    if "--generation" in argv:
        i = argv.index("--generation")
        generation = int(argv[i + 1])
        argv = argv[:i] + argv[i + 2:]
    slices, kinds, manifest, info = load(argv[2], generation)
    if cmd == "ls":
        prefix = argv[3] if len(argv) > 3 else ""
        for e in manifest:
            if e["path"].startswith(prefix):
                print("%10d  g%-3d %s" % (e["size"], e["generation"],
                                          e["path"]))
    elif cmd == "cat":
        for e in manifest:
            if e["path"] == argv[3]:
                sys.stdout.buffer.write(read_file(slices, e))
                return 0
        print("not found: %s" % argv[3], file=sys.stderr)
        return 1
    elif cmd == "stat":
        for e in manifest:
            if e["path"] == argv[3]:
                zones = Counter(ZONES[a[0]] for a in e["addresses"])
                print(json.dumps({**{k: e[k] for k in
                                     ("path", "size", "sha256",
                                      "generation")},
                                  "parts": len(e["addresses"]),
                                  "zones": dict(zones)}, indent=1))
                return 0
        print("not found: %s" % argv[3], file=sys.stderr)
        return 1
    elif cmd == "df":
        persistent = sum(len(v) for k, v in slices.items() if kinds[k] == 1)
        resid = sum(len(v) for k, v in slices.items() if kinds[k] == 4)
        print(json.dumps({
            "files": len(manifest),
            "logical_bytes": sum(e["size"] for e in manifest),
            "parts": len(slices),
            "persistent_bytes": persistent,
            "residual_temp_bytes": resid}, indent=1))
    elif cmd == "verify":
        exact = sum(1 for e in manifest
                    if sha(read_file(slices, e)) == e["sha256"])
        print(json.dumps({"exact": exact, "files": len(manifest)}))
        return 0 if exact == len(manifest) else 1
    else:
        print("unknown command: %s" % cmd, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
