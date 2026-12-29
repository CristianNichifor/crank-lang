"""A model of applications/build_tool: what it says about a target file and what it runs.

It shares nothing with the program: targets are Python objects, a file is made with its
mistakes already known, and "out of date" compares contents and not digests.
"""
from dataclasses import dataclass, field


@dataclass
class Target:
    name: str
    needs: list = field(default_factory=list)
    inputs: list = field(default_factory=list)
    outputs: list = field(default_factory=list)
    run: list = field(default_factory=list)


def word(text):
    """A word as the target file has it."""
    if text and not set(text) & set(' \t#"\\'): return text
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def shown(target): return target.name + ":" + "".join(" " + word(part) for part in target.run) + "\n"


class Page:
    """The text of a target file and where each word of it is."""

    def __init__(self, targets):
        self.lines, self.places = [], {}
        for number, target in enumerate(targets):
            self.line("target", (number, "name"), [target.name])
            for key in ("needs", "inputs", "outputs", "run"):
                if getattr(target, key): self.line("  " + key, (number, key), getattr(target, key))

    def line(self, start, key, words):
        for at, text in enumerate(words):
            self.places[(*key, at)] = (len(self.lines) + 1, len(start) + 2)
            start += " " + word(text)
        self.lines.append(start)

    def text(self): return "\n".join(self.lines) + "\n"


def mistakes(name, targets, present):
    """What the program says about Page(targets) when the files in present are there."""
    places, found = Page(targets).places, []

    def say(place, message): found.append((places[place], message))

    first = {}
    for number, target in enumerate(targets):
        if target.name in first:
            say((number, "name", 0), f"target '{target.name}' is already on line {places[first[target.name], 'name', 0][0]}")
        else: first[target.name] = number
    makers = {}
    for number in first.values():
        target = targets[number]
        for at, need in enumerate(target.needs):
            if need not in first: say((number, "needs", at), f"there is no target '{need}'")
        for at, file in enumerate(target.outputs):
            if bad_path(file): say((number, "outputs", at), f"'{file}' is not a plain path beneath the working directory")
            elif file == name + ".state": say((number, "outputs", at), f"'{file}' is reserved for build state")
            elif file in makers: say((number, "outputs", at), f"'{file}' is already made on line {makers[file][1]}")
            else: makers[file] = number, places[number, "outputs", at][0]
        if (target.inputs or target.outputs) and not target.run:
            say((number, "name", 0), f"target '{target.name}' has files but no command")
    for number in first.values():
        for at, file in enumerate(targets[number].inputs):
            place = number, "inputs", at
            if bad_path(file): say(place, f"'{file}' is not a plain path beneath the working directory")
            elif file == name + ".state": say(place, f"'{file}' is reserved for build state")
            elif file not in makers:
                if file not in present: say(place, f"input '{file}': no such file or directory")
            elif makers[file][0] == number: say(place, f"'{file}' is an output of the same target")
            elif makers[file][0] not in below(targets, first, number):
                say(place, f"'{file}' is made by target '{targets[makers[file][0]].name}', which is not needed here")
    done = set()

    def visit(number, way):
        reported = set()
        for at, need in enumerate(targets[number].needs):
            if need not in first: continue
            if first[need] in way:
                if need in reported: continue
                reported.add(need)
                cycle = [targets[step].name for step in way[way.index(first[need]):]] + [need]
                say((number, "needs", at), "targets need each other: " + " -> ".join(cycle))
            elif first[need] not in done: visit(first[need], [*way, first[need]])
        done.add(number)

    for number in first.values():
        if number not in done: visit(number, [number])
    return "".join(f"{name}:{line}:{column}: {message}\n" for (line, column), message in sorted(found))


def bad_path(file): return file.startswith("/") or any(part in ("", ".", "..") for part in file.split("/"))


def below(targets, first, number):
    seen, waiting = set(), [number]
    while waiting:
        for need in targets[waiting.pop()].needs:
            if need in first and first[need] not in seen:
                seen.add(first[need])
                waiting.append(first[need])
    return seen


def ordered(targets, names):
    """The targets with these names and all they need, each after what it needs."""
    known, result = {target.name: target for target in targets}, []

    def visit(name):
        if known[name] in result: return
        for need in known[name].needs: visit(need)
        result.append(known[name])

    for name in names or known: visit(name)
    return result


class Builder:
    """Runs plans whose commands are ["false"] or ["sort", "-o", OUTPUT, INPUT...]."""

    def __init__(self, files): self.files, self.known = files, {}

    def going_in(self, target, seen):
        return (tuple(target.run), tuple(seen[need] for need in target.needs),
                tuple((file, self.files[file]) for file in target.inputs))

    def coming_out(self, target): return tuple((file, self.files.get(file)) for file in target.outputs)

    def is_fresh(self, target, going_in): return self.known.get(target.name) == (going_in, self.coming_out(target))

    def build(self, targets, names):
        """(status, stdout), with files changed as the commands change them."""
        seen, said = {}, ""
        for target in ordered(targets, names):
            going_in = self.going_in(target, seen)
            if target.run and not self.is_fresh(target, going_in):
                self.known.pop(target.name, None)
                said += shown(target)
                if target.run == ["false"]: return 1, said
                lines = [line for file in target.run[3:] for line in self.files[file].splitlines(True)]
                self.files[target.run[2]] = "".join(sorted(lines))
                self.known[target.name] = going_in, self.coming_out(target)
            seen[target.name] = self.coming_out(target) or going_in
        return 0, said

    def follow(self, targets, names, said, jobs):
        """Take over what a build with jobs commands at once did, by its stdout. Returns why that cannot be, or None."""
        order = ordered(targets, names)
        by_line = {shown(target): target for target in order}
        # What each target that is done is seen as, and when it was: the number of commands that had ended.
        seen, failed_at, ended = {}, None, set()

        def settle():
            for target in order:
                if target.name in seen or any(need not in seen for need in target.needs): continue
                going_in = self.going_in(target, seen)
                if not target.run or self.is_fresh(target, going_in): seen[target.name] = self.coming_out(target) or going_in

        settle()
        for number, line in enumerate(said.splitlines(True)):
            target = by_line.get(line)
            if target is None: return f"no such command: {line}"
            if target.name in ended: return f"{target.name} ran twice"
            if target.name in seen: return f"{target.name} ran without need"
            if any(need not in seen for need in target.needs): return f"{target.name} ran before what it needs"
            if failed_at is not None and number - failed_at >= jobs: return f"{target.name} was started after a failure"
            ended.add(target.name)
            self.known.pop(target.name, None)
            if target.run == ["false"]:
                if failed_at is None: failed_at = number
                continue
            going_in = self.going_in(target, seen)
            lines = [text for file in target.run[3:] for text in self.files[file].splitlines(True)]
            self.files[target.run[2]] = "".join(sorted(lines))
            self.known[target.name] = going_in, self.coming_out(target)
            seen[target.name] = self.coming_out(target)
            settle()
        left = [target.name for target in order if target.name not in seen]
        return f"left out: {left}" if left and failed_at is None else None

    def dry_run(self, targets, names):
        seen, runs, said = {}, set(), ""
        for target in ordered(targets, names):
            if not runs & set(target.needs):
                going_in = self.going_in(target, seen)
                if not target.run or self.is_fresh(target, going_in):
                    seen[target.name] = self.coming_out(target) or going_in
                    continue
            runs.add(target.name)
            if target.run: said += shown(target)
        return 0, said
