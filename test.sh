#!/bin/sh
set -eu
cd "$(dirname "$0")"
rm -rf /tmp/symlink-fs-test
mkdir -p /tmp/symlink-fs-test/data
printf 'hello symlink fs\n' > /tmp/symlink-fs-test/data/a.txt
printf 'hello symlink fs\n' > /tmp/symlink-fs-test/data/b.txt
python3 symlink_fs.py mkfs /tmp/symlink-fs-test/data /tmp/symlink-fs-test/image.fs
python3 symlink_fs.py verify /tmp/symlink-fs-test/image.fs
printf 'hello generation two\n' > /tmp/symlink-fs-test/new.txt
python3 symlink_fs.py put /tmp/symlink-fs-test/image.fs data/a.txt /tmp/symlink-fs-test/new.txt
python3 symlink_fs.py cat /tmp/symlink-fs-test/image.fs data/a.txt
python3 symlink_fs.py cat /tmp/symlink-fs-test/image.fs data/a.txt --generation 0
python3 generic_driver.py run /tmp/symlink-fs-test/image.fs
echo TEST-OK
