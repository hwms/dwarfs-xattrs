#!/usr/bin/env python3
"""Linux integration test: user xattrs, dedup and old/new reader compatibility.

Usage: python3 test/user_xattrs_integration.py BUILD_DIR
BUILD_DIR must contain mkdwarfs, dwarfs and dwarfsextract.
Requires working FUSE and user xattrs on the temporary filesystem.
"""
import os
import pathlib
import subprocess
import sys
import tempfile
import time

TIMEOUT = 120
STOCK = pathlib.Path('/usr/bin')


def run(*args, timeout=TIMEOUT):
    p = subprocess.run([str(x) for x in args], capture_output=True, text=True,
                       timeout=timeout)
    if p.returncode:
        raise RuntimeError(f'{args!r}: exit {p.returncode}\n{p.stdout}\n{p.stderr}')
    return p.stdout


def attrs(path):
    return {n: os.getxattr(path, n, follow_symlinks=False)
            for n in os.listxattr(path, follow_symlinks=False)
            if n.startswith('user.') and not n.startswith('user.dwarfs.')}


def verify(root, expected, with_attrs):
    root = pathlib.Path(root)
    for name in ('a', 'b', 'hard', 'nested/.hidden'):
        assert (root / name).read_bytes() == b'equal data\x00' * 1024, name
    assert os.readlink(root / 'link') == 'a'
    assert (root / 'a').stat().st_ino == (root / 'hard').stat().st_ino
    assert not (root / 'excluded').exists()
    for name, wanted in expected.items():
        got = attrs(root / name)
        assert got == (wanted if with_attrs else {}), (name, got, wanted)
    assert attrs(root / 'link') == {}


def mounted(dwarfs, image, mountpoint, callback):
    mountpoint.mkdir()
    mounted_here = False
    try:
        run(dwarfs, image, mountpoint)
        mounted_here = os.path.ismount(mountpoint)
        if not mounted_here:
            # Some FUSE implementations return just before the mount appears.
            for _ in range(50):
                time.sleep(.1)
                if os.path.ismount(mountpoint):
                    mounted_here = True
                    break
        if not mounted_here:
            raise RuntimeError(f'mount did not appear: {mountpoint}')
        callback(mountpoint)
    finally:
        # Only unmount this test's own, freshly created mountpoint.
        if mounted_here or os.path.ismount(mountpoint):
            run('/usr/bin/fusermount3', '-u', mountpoint, timeout=30)


def main():
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    build = pathlib.Path(sys.argv[1]).resolve()
    for tool in ('mkdwarfs', 'dwarfs', 'dwarfsextract'):
        if not (build / tool).is_file() or not (STOCK / tool).is_file():
            raise SystemExit(f'missing executable: {tool} in {build} or {STOCK}')
    if not (STOCK / 'dwarfsck').is_file():
        raise SystemExit('missing /usr/bin/dwarfsck')
    with tempfile.TemporaryDirectory(prefix='dwarfs-xattr-test-') as tmp:
        tmp = pathlib.Path(tmp)
        src = tmp / 'input'
        (src / 'nested').mkdir(parents=True)
        payload = b'equal data\x00' * 1024
        for name in ('a', 'b', 'nested/.hidden', 'excluded'):
            (src / name).write_bytes(payload)
        os.link(src / 'a', src / 'hard')
        os.symlink('a', src / 'link')
        expected = {
            '.': {'user.b3x.dir': b'root\x00\xff'},
            'a': {'user.b3x': b'B3X\x00\xff\x01', 'user.empty': b''},
            'hard': {'user.b3x': b'B3X\x00\xff\x01', 'user.empty': b''},
            'b': {'user.b3x': b'other\x00\xfe'},
            'nested': {'user.b3x.dir': b'directory\x00'},
            'nested/.hidden': {'user.b3x': b'hidden\x00'},
        }
        for name, values in expected.items():
            for key, value in values.items():
                os.setxattr(src / name, key, value, follow_symlinks=False)
        os.setxattr(src / 'excluded', 'user.b3x', b'excluded')
        common = ['-i', src, '-N', '2', '--filter=- excluded']
        for mode, extra, xattrs in (
                ('default', [], False),
                ('xattrs', ['--xattrs'], True),
                ('global-file', ['--xattrs', '--dedup-global', '4k', '--file-dedup'], True),
                ('global', ['--xattrs', '--dedup-global', '4k'], True)):
            image = tmp / (mode + '.dwarfs')
            run(build / 'mkdwarfs', *common, '-o', image, *extra)
            run(STOCK / 'dwarfsck', '-i', image, '--check-integrity')
            mounted(build / 'dwarfs', image, tmp / (mode + '-mount'),
                    lambda p: verify(p, expected, xattrs))
            out = tmp / (mode + '-extract')
            out.mkdir()
            run(build / 'dwarfsextract', '-i', image, '-o', out)
            verify(out, expected, xattrs)
            if xattrs:
                noattrs = tmp / (mode + '-noattrs')
                noattrs.mkdir()
                run(build / 'dwarfsextract', '-i', image, '-o', noattrs,
                    '--no-xattrs')
                verify(noattrs, expected, False)
                partial = tmp / (mode + '-partial')
                partial.mkdir()
                run(build / 'dwarfsextract', '-i', image, '-o', partial,
                    '--pattern=nested/.hidden')
                assert attrs(partial / 'nested/.hidden') == expected['nested/.hidden']
                assert attrs(partial / 'nested') == attrs(partial) == {}
            # Old readers must traverse/extract contents of the new image.
            mounted(STOCK / 'dwarfs', image, tmp / (mode + '-stock-mount'),
                    lambda p: verify(p, expected, False))
            oldout = tmp / (mode + '-stock-extract')
            oldout.mkdir()
            run(STOCK / 'dwarfsextract', '-i', image, '-o', oldout)
            verify(oldout, expected, False)
        old = tmp / 'stock.dwarfs'
        run(STOCK / 'mkdwarfs', *common, '-o', old)
        mounted(build / 'dwarfs', old, tmp / 'old-mount',
                lambda p: verify(p, expected, False))
        oldout = tmp / 'old-extract'
        oldout.mkdir()
        run(build / 'dwarfsextract', '-i', old, '-o', oldout)
        verify(oldout, expected, False)
        # A plain input list may select a subset of real files.
        listing = tmp / 'list'
        listing.write_text('a\nb\n')
        listed = tmp / 'listed.dwarfs'
        run(build / 'mkdwarfs', '-i', src, '-o', listed, '-N', '2',
            '--input-list', listing, '--xattrs')
        dest = tmp / 'listed-out'
        dest.mkdir()
        run(build / 'dwarfsextract', '-i', listed, '-o', dest)
        for key in ('a', 'b'):
            assert attrs(dest / key) == expected[key]
        assert not (dest / 'hard').exists()
    print('user xattr integration passed')


if __name__ == '__main__':
    main()
