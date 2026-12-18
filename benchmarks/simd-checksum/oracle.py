"""Independent scalar checksum for u32 seed and round count."""
import argparse


def checksum(seed, rounds):
    lanes = [(seed + rounds * increment) & 0xFFFFFFFF
             for increment in (1, 3, 7, 2147483649)]
    return sum(weight * lane for weight, lane in zip((1, 3, 5, 7), lanes))


def u32(value):
    parsed = int(value)
    if not 0 <= parsed <= 0xFFFFFFFF:
        raise argparse.ArgumentTypeError('expected an unsigned 32-bit integer')
    return parsed


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('seed', type=u32)
    parser.add_argument('rounds', type=u32)
    args = parser.parse_args()
    print(checksum(args.seed, args.rounds))
