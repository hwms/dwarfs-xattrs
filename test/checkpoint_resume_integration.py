#!/usr/bin/env python3
"""Exercise phase 2 replay on Linux. Pass a path containing the built tools."""
import os
from pathlib import Path
import random
import signal
import struct
import subprocess as sp
import sys
import tempfile
import time


def interrupt(cmd, checkpoint, log_path, sig):
    with log_path.open('wb') as log:
        proc = sp.Popen(cmd, stdout=log, stderr=log)
        try:
            for _ in range(3000):
                if (checkpoint / 'phase2.state').is_file():
                    proc.send_signal(sig)
                    break
                if proc.poll() is not None:
                    break
                time.sleep(.003)
            rc = proc.wait(timeout=45)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=30)
    assert rc == (1 if sig == signal.SIGINT else -sig), log_path.read_text()[-900:]
    assert (checkpoint / 'phase2.state').is_file()


def test(tools, tmp, sig, tags):
    src = tmp / 'source'
    src.mkdir()
    random_source = random.Random(2)
    for i in range(32):
        file = src / str(i)
        file.write_bytes(random_source.randbytes(1024 * 1024))
        if tags:
            os.setxattr(file, 'user.test', i.to_bytes(4, 'little'))

    checkpoint = tmp / 'checkpoint'
    image = tmp / 'resume.dwarfs'
    cmd = [tools / 'mkdwarfs', '-i', src, '-o', image, '--dedup-global', '4k',
           '--checkpoint-dir', checkpoint, '--checkpoint-interval', '2m',
           '-N', '2', '-l', '4', '-S', '20', '--no-progress',
           '--hash-batch-bytes', '2m']
    if tags:
        cmd.append('--xattrs')
    interrupt(cmd, checkpoint, tmp / 'interrupted.log', sig)
    assert not image.exists()

    def expect_refusal(reason):
        run = sp.run(cmd, capture_output=True, text=True, timeout=60)
        assert run.returncode == 1 and reason in run.stderr, run.stderr[-1200:]
        assert not image.exists()

    status = sp.check_output([tools / 'mkdwarfs', '--checkpoint-dir', checkpoint,
                              '--checkpoint-status'], text=True, timeout=30)
    offset = int(next(line.split()[-1] for line in status.splitlines()
                      if line.startswith('phase2.index_durable_offset:')))
    log = checkpoint / 'dedup_index.log'
    meta = checkpoint / 'dedup_index.meta'
    prefix = log.read_bytes()[:offset]
    assert len(prefix) == offset and offset > 8

    # A shorter log cannot represent the committed image.
    log.write_bytes(prefix[:-1])
    expect_refusal('invalid checkpoint dedup index offset')
    # Simulate interruption between index commit and image checkpoint.
    log.write_bytes(prefix + bytes(28))
    meta.write_bytes(meta.read_bytes()[:4] + struct.pack('=Q', offset + 28))
    if tags:
        path = src / '1'
        orig = os.getxattr(path, 'user.test')
        os.setxattr(path, 'user.test', b'altered')
        expect_refusal('user xattrs do not match')
        assert log.read_bytes() == prefix
        os.setxattr(path, 'user.test', orig)
        payload = path.read_bytes()
        path.write_bytes(payload[:-1])
        expect_refusal('checkpoint file mapping changed')
        path.write_bytes(payload)

    run = sp.run(cmd, capture_output=True, text=True, timeout=60)
    assert run.returncode == 0 and 'resuming from phase 2' in run.stderr, run.stderr[-1200:]
    sp.run(['/usr/bin/dwarfsck', '-q', '--check-integrity', '-i', image],
           check=True, timeout=60)
    dest = tmp / 'out'
    dest.mkdir()
    sp.run([tools / 'dwarfsextract', '-i', image, '-o', dest],
           check=True, timeout=60)
    assert sorted(os.listdir(src)) == sorted(os.listdir(dest))
    for source in src.iterdir():
        output = dest / source.name
        assert source.read_bytes() == output.read_bytes(), source
        if tags:
            assert os.getxattr(source, 'user.test') == os.getxattr(output, 'user.test')
    print(f'{sig.name} xattrs={tags} verified 32 MiB after phase 2 replay')


if __name__ == '__main__':
    tools = Path(sys.argv[1]).resolve()
    for sig, tags in [(signal.SIGINT, False), (signal.SIGINT, True),
                      (signal.SIGKILL, True)]:
        with tempfile.TemporaryDirectory(prefix='dwarfs-checkpoint-') as d:
            test(tools, Path(d), sig, tags)
