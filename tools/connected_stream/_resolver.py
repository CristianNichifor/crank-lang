"""Isolated OS resolver shared by the DNS and direct stream supervisors."""
import ipaddress
from pathlib import Path
import socket
import subprocess
import sys


def failure(status):
    return bytes([status]) + bytes(129)


def system_lookup(name, family, *, timeout=5):
    # getaddrinfo has no portable cancellation API. Kill and reap the
    # isolated worker on timeout without leaving a blocked thread behind.
    try:
        output = subprocess.check_output(
            [sys.executable, '-I', Path(__file__), name, str(family)],
            stdin=subprocess.DEVNULL, timeout=min(timeout, 5))
    except subprocess.TimeoutExpired:
        return failure(5)
    except (OSError, subprocess.CalledProcessError):
        return failure(2)
    return output if len(output) == 130 else failure(2)


def lookup(name, family):
    af = socket.AF_INET if family == 4 else socket.AF_INET6
    answers = []
    try:
        # Absolute spelling prevents the system resolver adding search suffixes.
        for kind, _, _, _, address in socket.getaddrinfo(name + '.', None, af, socket.SOCK_STREAM):
            if kind != af or '%' in address[0] or (family == 6 and address[3]):
                return failure(2)
            ip = ipaddress.ip_address(address[0])
            if ip.version != family or (family == 6 and ip.ipv4_mapped is not None):
                return failure(2)
            if ip.packed not in answers:
                if len(answers) == 8:
                    return failure(4)
                answers.append(ip.packed)
    except socket.gaierror as exc:
        if exc.errno in (socket.EAI_NONAME, getattr(socket, 'EAI_NODATA', socket.EAI_NONAME)):
            return failure(3)
        return failure(2)
    except (OSError, ValueError):
        return failure(2)
    if not answers:
        return failure(3)
    slots = b''.join(answer.ljust(16, b'\0') for answer in answers)
    return bytes([0, len(answers)]) + slots.ljust(128, b'\0')


if __name__ == '__main__':
    sys.stdout.buffer.write(lookup(sys.argv[1], int(sys.argv[2])))
