"""Compare prebuilt native gzip expansion and loopback chunked HTTPS guests."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import gzip
import os
from pathlib import Path
import socket
import statistics
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[2]
GUEST_FD = 200
PIECE = bytes(range(256)) * 64
SIZES = (8 << 20, 80 << 20)
RUNS = 7

BUILD = """
from pathlib import Path
import sys
from crank_lang.backends.c import backend
from crank_lang.frontend.modules import compile_path
from tools.connected_stream._direct import checked_program

app, output, fd = sys.argv[1:]
source = Path('applications') / app / 'main.crk'
options = {}
if app == 'https_get':
    checked = checked_program(source.resolve(), True, Path.cwd(), ['tls'])
    options['_network_grants'] = (int(fd),)
else:
    _, checked, diagnostics, _ = compile_path(source, target='native')
    if diagnostics:
        raise ValueError(diagnostics[0].render(source.read_text(), str(source)))
backend.NATIVE_ALLOC_PROFILE = True
backend.build(checked, Path(output), target='native', optimize=True, **options)
"""


def build(repo, app, output):
    output.mkdir()
    subprocess.run([sys.executable, '-c', BUILD, app, str(output), str(GUEST_FD)], cwd=repo, check=True)
    return output / 'program'


def timed(program, args, folder, *, pass_fds=()):
    profile, rss = folder / 'allocations', folder / 'rss'
    profile.unlink(missing_ok=True)
    started = time.monotonic()
    subprocess.run(['/usr/bin/time', '-f', '%M', '-o', rss, program, *args], cwd=folder,
                   pass_fds=pass_fds, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                   env={**os.environ, 'UNI_ALLOC_PROFILE_OUT': str(profile)}, check=True, timeout=60)
    seconds = time.monotonic() - started
    name, version, *fields = profile.read_text().split()
    if (name, version, len(fields)) != ('uni-alloc-profile', '1', 8):
        raise ValueError(f'Unexpected allocation profile in {profile}')
    counts = list(map(int, fields))
    return seconds, counts[0] + counts[3], counts[6], int(rss.read_text())


def send_response(settings, server, size):
    with settings.wrap_socket(server, server_side=True) as tls:
        asked = b''
        while not asked.endswith(b'\r\n\r\n'):
            data = tls.recv(4096)
            if not data:
                raise ConnectionError('Guest closed before requesting a page')
            asked += data
        tls.sendall(b'HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n')
        chunk = b'%x\r\n%s\r\n' % (len(PIECE), PIECE)
        for _ in range(size // len(PIECE)):
            tls.sendall(chunk)
        tls.sendall(b'0\r\n\r\n')


def download(program, folder, settings, size):
    guest, server = socket.socketpair()
    with guest, server, ThreadPoolExecutor(1) as pool:
        server.settimeout(30)
        serving = pool.submit(send_response, settings, server, size)
        os.dup2(guest.fileno(), GUEST_FD)
        guest.close()
        try:
            sample = timed(program, ['echo.test', '/', 'root.pem'], folder, pass_fds=(GUEST_FD,))
        finally:
            os.close(GUEST_FD)
        serving.result()
        return sample


def fixture(folder, size):
    with gzip.GzipFile(filename=folder / 'stored.gz', mode='wb', compresslevel=0, mtime=0) as stored:
        for _ in range(size // len(PIECE)):
            stored.write(PIECE)


def report(app, size, label, samples):
    seconds, allocations, heap, rss = zip(*samples)
    assert len(set(allocations)) == len(set(heap)) == 1, samples
    throughput = size / (1 << 20) / statistics.median(seconds)
    print(f'{app:9} {size >> 20:3} {label:6} {throughput:9.1f} {allocations[0]:6} {heap[0]:9} {max(rss):10}', flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('before', type=Path, help='checkout before the streaming changes')
    args = parser.parse_args()
    sys.path.insert(0, str(ROOT))
    from tests.test_tls import Authority

    with tempfile.TemporaryDirectory() as scratch:
        folder = Path(scratch)
        ca = Authority(folder)
        ca.make('root', authority=True)
        ca.make('server', 'root', names='DNS:echo.test')
        settings = ca.server(protocols=['http/1.1'])
        print('app       MiB version     MiB/s allocs heap peak    RSS KiB', flush=True)
        for app in ('gzip_tool', 'https_get'):
            programs = {label: build(repo, app, folder / f'{app}-{label}')
                        for label, repo in (('before', args.before.resolve()), ('after', ROOT))}
            for size in SIZES:
                if app == 'gzip_tool':
                    fixture(folder, size)
                samples = {label: [] for label in programs}
                for run in range(RUNS):
                    order = programs if run % 2 == 0 else reversed(programs)
                    for label in order:
                        program = programs[label]
                        sample = (timed(program, ['expand', 'stored.gz'], folder) if app == 'gzip_tool'
                                  else download(program, folder, settings, size))
                        samples[label].append(sample)
                for label in programs:
                    report(app, size, label, samples[label])


if __name__ == '__main__':
    main()
