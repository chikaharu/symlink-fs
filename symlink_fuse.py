#!/usr/bin/env python3
"""Linux FUSE driver for the symlink-compression filesystem.

Pure-Python low-level FUSE protocol (no libfuse dependency).
Reads serve from the single store image; writes buffer per handle
and flush as a new generation append (put). Mounting needs
/dev/fuse; without it the driver refuses by name.
"""
import errno
import os
import stat
import struct
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import symlink_fs as fs

# FUSE opcodes
FUSE_LOOKUP = 1
FUSE_FORGET = 2
FUSE_GETATTR = 3
FUSE_OPEN = 14
FUSE_READ = 15
FUSE_WRITE = 16
FUSE_STATFS = 17
FUSE_RELEASE = 18
FUSE_FLUSH = 25
FUSE_INIT = 26
FUSE_READDIR = 28
FUSE_DESTROY = 38

IN_HEADER = struct.Struct("<I II Q I I I I")  # len,opcode,unique,nodeid,uid,gid,pid,pad
OUT_HEADER = struct.Struct("<I i Q")          # len,error,unique
INIT_IN = struct.Struct("<IIIII")
INIT_OUT = struct.Struct("<IIIIIHHHHHHII")
ATTR = struct.Struct("<QQQQIIIIIIII")  # ino,size,blocks,atime,mtime,ctime,atimensec,mtimensec,ctimensec,mode,nlink,uid,gid,rdev,blksize,flags -> packed below manually


class Operations:
    """Filesystem operations over one store image (testable w/o mount)."""

    def __init__(self, image):
        self.image = image
        self.reload()
        self.buffers = {}

    def reload(self):
        self.slices, self.kinds, self.manifest, self.info = fs.load(
            self.image)
        self.files = {"/" + e["path"]: e for e in self.manifest}
        self.dirs = {"/"}
        for path in self.files:
            parts = path.strip("/").split("/")
            for i in range(1, len(parts)):
                self.dirs.add("/" + "/".join(parts[:i]))

    def getattr(self, path):
        if path in self.dirs:
            return {"mode": stat.S_IFDIR | 0o755, "size": 0, "nlink": 2}
        entry = self.files.get(path)
        if entry is None:
            raise OSError(errno.ENOENT, path)
        return {"mode": stat.S_IFREG | 0o644, "size": entry["size"],
                "nlink": 1, "generation": entry["generation"]}

    def readdir(self, path):
        if path not in self.dirs:
            raise OSError(errno.ENOENT, path)
        prefix = path.rstrip("/") + "/"
        names = set()
        for p in list(self.files) + list(self.dirs):
            if p.startswith(prefix) and p != path:
                names.add(p[len(prefix):].split("/")[0])
        return sorted(names)

    def read(self, path, offset, size):
        entry = self.files.get(path)
        if entry is None:
            raise OSError(errno.ENOENT, path)
        return fs.read_file(self.slices, entry)[offset:offset + size]

    def write(self, path, offset, data):
        buf = self.buffers.setdefault(path, bytearray(
            self.read(path, 0, self.files[path]["size"])
            if path in self.files else b""))
        if offset + len(data) > len(buf):
            buf.extend(b"\x00" * (offset + len(data) - len(buf)))
        buf[offset:offset + len(data)] = data
        return len(data)

    def flush(self, path):
        buf = self.buffers.pop(path, None)
        if buf is None:
            return None
        tmp = self.image + ".write_tmp"
        with open(tmp, "wb") as f:
            f.write(buf)
        try:
            fs.put(self.image, path.lstrip("/"), tmp)
        finally:
            os.unlink(tmp)
        self.reload()
        return self.info["max_gen"]

    def statfs(self):
        return {"files": len(self.manifest),
                "logical_bytes": sum(e["size"] for e in self.manifest),
                "generation": self.info["max_gen"]}


def init_reply(unique, major=7, minor=31):
    body = INIT_OUT.pack(major, minor, 131072, 0, 0,
                         12, 12, 0, 0, 0, 0, 0, 0)
    return OUT_HEADER.pack(OUT_HEADER.size + len(body), 0, unique) + body


def mount(image, mountpoint):
    if not os.path.exists("/dev/fuse"):
        print("refused: /dev/fuse absent in this environment; "
              "run on a Linux host with FUSE device access",
              file=sys.stderr)
        return 3
    fd = os.open("/dev/fuse", os.O_RDWR)
    # mount(2) via ctypes: source "symlink-fs", type "fuse",
    # data fd=N,rootmode=40000,user_id=..,group_id=..
    import ctypes
    libc = ctypes.CDLL("libc.so.6", use_errno=True)
    data = ("fd=%d,rootmode=40000,user_id=%d,group_id=%d"
            % (fd, os.getuid(), os.getgid())).encode()
    if libc.mount(b"symlink-fs", mountpoint.encode(), b"fuse",
                  0, data) != 0:
        err = ctypes.get_errno()
        print("refused: mount failed errno=%d %s"
              % (err, os.strerror(err)), file=sys.stderr)
        return 3
    ops = Operations(image)
    serve(fd, ops)
    return 0


def serve(fd, ops):
    """Minimal FUSE request loop (read-only ops + write/flush)."""
    node_paths = {1: "/"}
    next_node = [2]
    handles = {}
    next_handle = [1]

    def reply(unique, body=b"", error=0):
        os.write(fd, OUT_HEADER.pack(
            OUT_HEADER.size + len(body), -error if error else 0,
            unique) + body)

    def attr_body(path):
        a = ops.getattr(path)
        return struct.pack(
            "<QQQQIIIIIIIIII",
            1, a["size"], (a["size"] + 511) // 512, 0, 0, 0,
            0, 0, 0, a["mode"], a["nlink"], os.getuid(), os.getgid(),
            0, 4096, 0)[:88]

    while True:
        packet = os.read(fd, 131072)
        if not packet:
            break
        length, opcode, unique, nodeid = struct.unpack_from(
            "<IIQI", packet, 0)
        payload = packet[IN_HEADER.size:length]
        path = node_paths.get(nodeid, "/")
        try:
            if opcode == FUSE_INIT:
                os.write(fd, init_reply(unique))
            elif opcode == FUSE_LOOKUP:
                name = payload.split(b"\x00")[0].decode()
                child = (path.rstrip("/") + "/" + name) if path != "/" \
                    else "/" + name
                ops.getattr(child)
                node = next_node[0]
                next_node[0] += 1
                node_paths[node] = child
                body = struct.pack("<QQQQ", node, 0, 1, 0) + attr_body(child)
                reply(unique, body)
            elif opcode == FUSE_GETATTR:
                reply(unique, struct.pack("<QQ", 1, 0) + attr_body(path))
            elif opcode == FUSE_READDIR:
                offset, size = struct.unpack_from("<QI", payload, 8)
                entries = b""
                for i, name in enumerate(ops.readdir(path)):
                    raw = name.encode()
                    entries += struct.pack(
                        "<QIII", i + 2, offset + i + 1, len(raw),
                        stat.S_IFREG) + raw
                    entries += b"\x00" * ((8 - len(raw) % 8) % 8)
                reply(unique, entries[offset:offset + size]
                      if offset else entries[:size])
            elif opcode == FUSE_OPEN:
                handle = next_handle[0]
                next_handle[0] += 1
                handles[handle] = path
                reply(unique, struct.pack("<QI", handle, 0))
            elif opcode == FUSE_READ:
                handle, offset, size = struct.unpack_from(
                    "<QQI", payload, 0)
                reply(unique, ops.read(handles[handle], offset, size))
            elif opcode == FUSE_WRITE:
                handle, offset, size = struct.unpack_from(
                    "<QQI", payload, 0)
                written = ops.write(handles[handle], offset,
                                    payload[40:40 + size])
                reply(unique, struct.pack("<I", written))
            elif opcode == FUSE_FLUSH:
                handle = struct.unpack_from("<Q", payload, 0)[0]
                ops.flush(handles[handle])
                reply(unique)
            elif opcode == FUSE_RELEASE:
                handle = struct.unpack_from("<Q", payload, 0)[0]
                handles.pop(handle, None)
                reply(unique)
            elif opcode == FUSE_STATFS:
                s = ops.statfs()
                reply(unique, struct.pack(
                    "<QQQQQQIIII", s["logical_bytes"] // 4096 + 1, 0, 0,
                    s["files"], 0, 4096, 255, 4096, 0, 0))
            elif opcode in (FUSE_FORGET, FUSE_DESTROY):
                if opcode == FUSE_DESTROY:
                    break
            else:
                reply(unique, error=errno.ENOSYS)
        except OSError as e:
            reply(unique, error=e.errno or errno.EIO)


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "mount":
        sys.exit(mount(sys.argv[2], sys.argv[3]))
    print("usage: symlink_fuse.py mount <image> <mountpoint>")
    sys.exit(2)
