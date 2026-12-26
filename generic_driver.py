#!/usr/bin/env python3
"""Generic driver for the symlink-compression filesystem.

One image identity (image fingerprint + manifest LNK fingerprint),
driven by per-host backends: FUSE where /dev/fuse exists, else the
CLI backend, else the in-process operations backend. The driver
probes host capability and falls back; the image is never rebuilt.
"""
import hashlib
import json
import os
import platform
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import symlink_fs as fs
import symlink_fuse as fuse


def sha_file(path):
    return hashlib.sha256(open(path, "rb").read()).hexdigest()


def identity(image):
    slices, kinds, manifest, info = fs.load(image)
    manifest_blob = fs.lnkr5_encode(fs.manifest_tokens(manifest))
    return {"image_sha256": sha_file(image),
            "manifest_blnk_sha256": hashlib.sha256(manifest_blob).hexdigest(),
            "manifest_blnk_bytes": len(manifest_blob),
            "generation": info["max_gen"]}


def probe():
    return {"platform": platform.platform(),
            "python": platform.python_version(),
            "fuse_device": os.path.exists("/dev/fuse"),
            "backends": {
                "fuse": os.path.exists("/dev/fuse"),
                "cli": True,
                "ops": True}}


class OpsBackend:
    name = "ops"

    def __init__(self, image):
        self.ops = fuse.Operations(image)

    def ls(self, path="/"):
        return self.ops.readdir(path)

    def cat(self, path):
        return self.ops.read(path, 0, self.ops.getattr(path)["size"])

    def stat(self, path):
        return self.ops.getattr(path)

    def df(self):
        return self.ops.statfs()


class CliBackend:
    name = "cli"

    def __init__(self, image):
        self.image = image
        self.script = os.path.join(os.path.dirname(
            os.path.abspath(__file__)), "symlink_fs.py")

    def _run(self, *args):
        return subprocess.run([sys.executable, self.script, *args],
                              capture_output=True, check=True).stdout

    def ls(self, path="/"):
        prefix = path.strip("/")
        out = self._run("ls", self.image, prefix).decode()
        names = set()
        for line in out.splitlines():
            full = line.split()[-1]
            rest = full[len(prefix):].lstrip("/") if prefix else full
            if rest:
                names.add(rest.split("/")[0])
        return sorted(names)

    def cat(self, path):
        return self._run("cat", self.image, path.lstrip("/"))

    def stat(self, path):
        out = json.loads(self._run("stat", self.image, path.lstrip("/")))
        return {"size": out["size"], "generation": out["generation"]}

    def df(self):
        out = json.loads(self._run("df", self.image))
        return {"files": out["files"],
                "logical_bytes": out["logical_bytes"]}


def select_backend(image, preferred=None):
    caps = probe()["backends"]
    order = [preferred] if preferred else ["fuse", "cli", "ops"]
    for name in order:
        if name == "fuse" and caps["fuse"]:
            return ("fuse", None)
        if name == "cli" and caps["cli"]:
            return ("cli", CliBackend(image))
        if name == "ops" and caps["ops"]:
            return ("ops", OpsBackend(image))
    raise RuntimeError("no backend available")


def main(argv):
    if len(argv) < 3:
        print("usage: generic_driver.py probe|identity <image> | "
              "run <image> [backend]")
        return 2
    cmd, image = argv[1], argv[2]
    if cmd == "probe":
        print(json.dumps({"probe": probe(),
                          "identity": identity(image)}, indent=1))
        return 0
    if cmd == "identity":
        print(json.dumps(identity(image), indent=1))
        return 0
    if cmd == "run":
        preferred = argv[3] if len(argv) > 3 else None
        name, backend = select_backend(image, preferred)
        if name == "fuse":
            print("generic-driver bound: backend=fuse identity=%s"
                  % identity(image)["image_sha256"][:8])
            return fuse.mount(image, argv[4])
        print("generic-driver bound: backend=%s identity=%s "
              "manifest=%s generation=%d"
              % (name, identity(image)["image_sha256"][:8],
                 identity(image)["manifest_blnk_sha256"][:8],
                 identity(image)["generation"]))
        print(json.dumps({"ls_root": backend.ls("/"),
                          "df": backend.df()}, indent=1))
        return 0
    print("unknown command: %s" % cmd, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
