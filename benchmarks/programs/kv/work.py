"""The fixed workload of kv: work.py LINES prints lines for kv FILE batch, always the same."""
import random
import sys

WORDS = "amber birch cedar delta ember fjord grove heath inlet junco".split()


def lines(count):
    """Half sets of 20 to 190 bytes, 45 % gets and 5 % deletes of keys that are there."""
    choose, live, places = random.Random(7), [], {}
    for _ in range(count):
        what = choose.random()
        if what < 0.5 or not live:
            key = f"{choose.choice(WORDS)}/{choose.randrange(count // 10):05d}"
            if key not in places:
                places[key] = len(live)
                live.append(key)
            yield f"set {key} {' '.join(choose.choice(WORDS) for _ in range(choose.randrange(4, 32)))}"
        elif what < 0.95:
            yield f"get {choose.choice(live)}"
        else:
            key = choose.choice(live)
            last = live.pop()
            at = places.pop(key)
            if last != key:
                live[at], places[last] = last, at
            yield f"delete {key}"


if __name__ == "__main__":
    sys.stdout.writelines(line + "\n" for line in lines(int(sys.argv[1])))
