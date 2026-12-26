#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Linux FUSE regression test. Run with a build directory and b3sum in PATH."""
import errno
import os
from pathlib import Path
import random
import subprocess
import sys
import tempfile

from user_xattrs_integration import STOCK, mounted, run

NAME = 'user.dwarfs.blake3'


def missing(path):
    assert NAME not in os.listxattr(path, follow_symlinks=False), path
    try:
        os.getxattr(path, NAME, follow_symlinks=False)
    except OSError as err:
        assert err.errno in (errno.ENODATA, errno.ENOTSUP), (path, err)
    else:
        raise AssertionError(f'unexpected hash on {path}')


def main(build):
    with tempfile.TemporaryDirectory(prefix='dwarfs-blake3-') as td:
        tmp = Path(td)
        src = tmp / 'src'
        (src / 'dir').mkdir(parents=True)
        (src / 'empty').touch()
        (src / 'a').write_bytes(b'abc')
        (src / 'b').write_bytes(b'abc')
        (src / 'c').write_bytes(b'xyz')
        os.link(src / 'a', src / 'dir/hard')
        os.symlink('a', src / 'link')
        os.setxattr(src / 'a', 'user.note', b'kept\x00')
        # No size collision, hence no full hash during normal file dedup.
        (src / 'unique').write_bytes(random.Random(7).randbytes(2**20 + 1))
        with (src / 'sparse').open('wb') as f:
            f.seek(2**21)
            f.write(b'end')
        data = random.Random(12).randbytes(2**20 + 123)
        for i in range(3):
            (src / f'dir/large-{i}').write_bytes(data[:-1] + bytes([i % 2]))
        expected = {p.relative_to(src): run('b3sum', '--no-names', p).strip().encode()
                    for p in src.rglob('*') if p.is_file() and not p.is_symlink()}

        def verify(view):
            missing(view)
            missing(view / 'dir')
            missing(view / 'link')
            for rel, digest in expected.items():
                path = view / rel
                assert os.listxattr(path).count(NAME) == 1, rel
                assert os.getxattr(path, NAME) == digest, rel
                assert path.read_bytes() == (src / rel).read_bytes(), rel
            try:
                os.setxattr(view / 'a', NAME, b'changed')
            except OSError as err:
                assert err.errno in (errno.EROFS, errno.EPERM, errno.ENOTSUP)
            else:
                raise AssertionError('hash was writable')

        common = [build / 'mkdwarfs', '-i', src, '-N', '2', '-l', '4']
        plain = tmp / 'plain.dwarfs'
        run(*common, '-o', plain, '--xattrs')
        mounted(build / 'dwarfs', plain, tmp / 'plain', lambda v: missing(v / 'a'))
        for label, args in [('hash', []), ('both', ['--xattrs']),
                            ('no-dedupe', ['--no-dedupe'])]:
            image = tmp / f'{label}.dwarfs'
            run(*common, '-o', image, '--store-blake3', *args)
            run(STOCK / 'dwarfsck', '-q', '--check-integrity', '-i', image)
            mounted(build / 'dwarfs', image, tmp / label, verify)
            mounted(STOCK / 'dwarfs', image, tmp / (label + '-old'),
                    lambda v: missing(v / 'a'))
            restored = tmp / (label + '-restored')
            restored.mkdir()
            run(build / 'dwarfsextract', '-i', image, '-o', restored)
            missing(restored / 'a')
            if label == 'both':
                assert os.getxattr(restored / 'a', 'user.note') == b'kept\x00'
                rebuilt = tmp / 'rebuilt.dwarfs'
                run(build / 'mkdwarfs', '-i', image, '-o', rebuilt,
                    '--rebuild-metadata', '-N', '2')
                mounted(build / 'dwarfs', rebuilt, tmp / 'rebuilt', verify)
        os.setxattr(src / 'a', NAME, b'conflict')
        for flag, reason in [('--hollow', b'non-hollow'),
                             ('--xattrs', b'conflicts with --store-blake3')]:
            rejected = tmp / f'rejected{flag}.dwarfs'
            p = subprocess.run([*common, '--store-blake3', flag, '-o', rejected],
                               capture_output=True, timeout=60)
            assert p.returncode == 1 and reason in p.stderr, p.stderr
            # Upstream opens the output before scanning. A failed scan can
            # leave a header, but it must never leave a readable image.
            if rejected.exists():
                check = subprocess.run([STOCK / 'dwarfsck', '-q', '-i', rejected],
                                       capture_output=True, timeout=30)
                assert check.returncode > 0
        print(f'BLAKE3 xattr passed for {len(expected)} paths, compared with b3sum')


if __name__ == '__main__':
    main(Path(sys.argv[1]).resolve())
