"""Reference model of the log summary, written from README.md and not from the Crank source."""
import re

CHUNK = 65536
REPORTED = 5
TIME = re.compile(rb'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z')
BLANKS = re.compile(rb'[ \t\r]+')


def entry(line):
    """(service, failed, milliseconds), or the reason the line is malformed."""
    fields = BLANKS.split(line.lstrip(b' \t\r'), maxsplit=4)
    fields += [b''] * (5 - len(fields))
    time, level, service, duration, message = fields
    if not TIME.fullmatch(time):
        return 'time is not YYYY-MM-DDTHH:MM:SSZ'
    if level not in (b'DEBUG', b'INFO', b'WARN', b'ERROR'):
        return 'level is not DEBUG, INFO, WARN or ERROR'
    if not re.fullmatch(rb'[!-~]{1,64}', service):
        return 'service is not 1 to 64 printable characters'
    if not duration:
        return 'duration is missing'
    if not re.fullmatch(rb'[+-]?[0-9]+', duration):
        return 'duration: bad character'
    if not 0 <= int(duration) < 2 ** 32:
        return 'duration: value out of range'
    if not message:
        return 'message is missing'
    return service, level == b'ERROR', int(duration)


def summary(data):
    services, malformed = {}, []
    for number, line in enumerate(data.split(b'\n'), 1):
        if len(line) >= CHUNK:
            malformed.append((number, 'line too long'))
        elif line.strip(b' \t\r'):
            found = entry(line)
            if isinstance(found, str):
                malformed.append((number, found))
            else:
                services.setdefault(found[0], []).append(found[1:])
    width = max([7, *map(len, services)])
    rows = [f"{'service':<{width}}{'count':>10}{'errors':>10}{'mean ms':>14}{'max ms':>12}"]
    for name, seen in sorted(services.items(), key=lambda item: -len(item[1])):
        times = [time for _, time in seen]
        mean = (sum(times) * 10 + len(times) // 2) // len(times)
        rows.append(f'{name.decode():<{width}}{len(seen):>10}{sum(failed for failed, _ in seen):>10}'
                    f"{f'{mean // 10}.{mean % 10}':>14}{max(times):>12}")
    rows.append(f'malformed lines: {len(malformed)}')
    rows += [f'  line {number}: {why}' for number, why in malformed[:REPORTED]]
    return ''.join(row + '\n' for row in rows).encode()
