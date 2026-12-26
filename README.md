# symlink-fs

A filesystem where locations hold addresses, not entities.

Files are sliced into 256-byte parts. Duplicate parts are merged:
one entity, many address references. Each part's address is
(zone, number) — four usage-frequency zones (high / medium / low /
rare) with a frequency-rank number inside the zone. All entities
live in a single store image; the manifest that maps paths to
address sequences is carried as a compact binary token stream
(delta dictionary + Huffman).

Writes do not overwrite. A write appends only new slices plus a
manifest delta as a new generation, so any earlier generation can
be read back by number:

    python3 symlink_fs.py mkfs <dir> image.fs
    python3 symlink_fs.py ls image.fs
    python3 symlink_fs.py cat image.fs path/to/file
    python3 symlink_fs.py put image.fs path/to/file new_content
    python3 symlink_fs.py cat image.fs path/to/file --generation 3
    python3 symlink_fs.py verify image.fs
    python3 symlink_fs.py df image.fs

## Linux

`symlink_fuse.py` is a pure-Python FUSE driver (no libfuse
dependency). On a Linux host with `/dev/fuse` access:

    python3 symlink_fuse.py mount image.fs /mnt/point

Writes through the mount flush as a new generation append.

## Generic driver

`generic_driver.py` drives one image identity (image fingerprint +
manifest fingerprint) through per-host backends — FUSE where
available, otherwise CLI, otherwise in-process operations. The
image is never rebuilt per host:

    python3 generic_driver.py probe image.fs
    python3 generic_driver.py run image.fs

## Measured behaviour and costs

- Exact reconstruction: every file verified by SHA-256 fingerprint
  in the test corpus (394/394), including after generation rollback.
- Compression works across generations, not on a single snapshot.
  In a 20-generation synthetic test the store was 0.066 of the
  full-copy total; a single generation alone was 1.32x because
  history and address columns are carried.
- A one-file write appended 331 bytes to a 1.1 MB image.
- The single store is a single point of failure; replication is
  out of scope for this prototype.
- FUSE mounting is implemented but was not exercised in the
  development environment (no `/dev/fuse` there); the operations
  layer and protocol encoding are tested.

## License

MIT OR Apache-2.0, at your option.
