"""Read-only admission checks for the dedicated Linux loopback scale runner."""
from pathlib import Path
import sys

from tools.bench.server_capacity import Unavailable


# Planning allowance for two mostly idle TCP endpoints, an epoll watch and
# client/server state per connection. Keep extra room for the runner, transient
# queues and batched traffic. These are admission estimates, not measured RSS.
BYTES_PER_PEER = 32 * 1024
RESERVE_BYTES = 1024**3
TRANCHE = 25_000
MAX_SOURCES = 65534


def read(path):
    return Path(path).read_text(encoding="utf-8").strip()


def cgroup_room():
    """Remaining bytes under the tightest visible memory ancestor, without reclaim."""
    groups = []
    for line in read("/proc/self/cgroup").splitlines():
        _, controllers, path = line.split(":", 2)
        if not controllers:
            groups.append(("/sys/fs/cgroup", path, "memory.max", "memory.current"))
        elif "memory" in controllers.split(","):
            groups.append(("/sys/fs/cgroup/memory", path, "memory.limit_in_bytes", "memory.usage_in_bytes"))
    room = []
    for root, path, limit, usage in groups:
        if not path.startswith("/") or ".." in Path(path).parts:
            raise Unavailable("cannot resolve memory cgroup in this namespace")
        folder = Path(root) / path.lstrip("/")
        while True:
            try:
                ceiling = read(folder / limit)
            except FileNotFoundError:
                # The unified root or a group without the memory controller
                # has no memory.max. Verify the hierarchy itself is visible.
                if limit != "memory.max":
                    raise
                read(folder / "cgroup.controllers")
            else:
                if ceiling != "max":
                    room.append(max(0, int(ceiling) - int(read(folder / usage))))
            if folder == Path(root):
                break
            folder = folder.parent
    return min(room, default=None)


def ports(size, limits):
    low, high = map(int, read("/proc/sys/net/ipv4/ip_local_port_range").split())
    if not 1 <= low <= high <= 65535:
        raise Unavailable("invalid local port range")
    reserved = set()
    for entry in read("/proc/sys/net/ipv4/ip_local_reserved_ports").split(","):
        if entry:
            first, _, last = entry.partition("-")
            reserved.update(range(max(low, int(first)), min(high, int(last or first)) + 1))
    # Leave half of each source's ephemeral range for unrelated allocations
    # and reuse delays. Do not write sysctls or reserve any ports.
    per_source = (high - low + 1 - len(reserved)) // 2
    limits.update(port_range=[low, high], reserved_ports=len(reserved), ports_per_source=per_source)
    if not per_source:
        limits["blockers"].append("insufficient usable ephemeral ports")
        return
    sources = (size + per_source - 1) // per_source
    limits["sources"] = sources
    if sources > MAX_SOURCES:
        limits["blockers"].append(f"need {sources} loopback sources, maximum {MAX_SOURCES}")


def require(limits, name, available, needed):
    if available < needed:
        limits["blockers"].append(f"{name}: need {needed}, available {available}")


def ceilings(size, limits):
    import resource

    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    # capacity.descriptors can raise the soft limit up to the hard ceiling.
    needed = size + 200
    limits.update(soft=soft, hard=hard, required_descriptors=needed)
    if hard != resource.RLIM_INFINITY:
        require(limits, "RLIMIT_NOFILE hard limit", hard, needed)
    limits["nr_open"] = int(read("/proc/sys/fs/nr_open"))
    require(limits, "fs.nr_open", limits["nr_open"], needed)
    limits["epoll_max_user_watches"] = int(read("/proc/sys/fs/epoll/max_user_watches"))
    require(limits, "epoll watches", limits["epoll_max_user_watches"], size + 2)
    ports(size, limits)


def headroom(remaining, limits):
    allocated, _, maximum = map(int, read("/proc/sys/fs/file-nr").split())
    limits["file_handles_available"] = maximum - allocated
    require(limits, "system file handles", limits["file_handles_available"], 2 * (remaining + 200))
    try:
        maximum = read("/proc/sys/net/netfilter/nf_conntrack_max")
    except FileNotFoundError:
        limits["conntrack_available"] = None  # The kernel exposes no tracking table.
    else:
        count = int(read("/proc/sys/net/netfilter/nf_conntrack_count"))
        limits.update(conntrack_max=int(maximum), conntrack_count=count, conntrack_available=int(maximum) - count)
        require(limits, "connection tracking slots", limits["conntrack_available"], remaining)

    # Recheck before each tranche. Already open sockets are reflected in
    # MemAvailable and cgroup usage, so never charge their estimate twice.
    values = read("/proc/meminfo").splitlines()
    line = next((line for line in values if line.startswith("MemAvailable:")), "")
    if not line.endswith(" kB"):
        raise Unavailable("missing MemAvailable in /proc/meminfo")
    tranche = min(remaining, TRANCHE)
    required = RESERVE_BYTES + tranche * BYTES_PER_PEER
    limits.update(mem_available_bytes=int(line.split()[1]) * 1024, required_bytes=required,
                  tranche=tranche, bytes_per_peer=BYTES_PER_PEER, reserve_bytes=RESERVE_BYTES)
    require(limits, "host memory bytes", limits["mem_available_bytes"], required)
    room = limits["cgroup_available_bytes"] = cgroup_room()
    if room is not None:
        require(limits, "cgroup memory bytes", room, required)


def check(size, limits, connected=None):
    if sys.platform != "linux":
        raise Unavailable("scale stages require Linux")
    limits["blockers"] = []
    try:
        if connected is None:
            ceilings(size, limits)
        headroom(size - (connected or 0), limits)
    except (OSError, ValueError, Unavailable) as exc:
        limits["blockers"].append(f"cannot determine Linux resource limits: {exc}")
    if limits["blockers"]:
        raise Unavailable("; ".join(limits["blockers"]))


def preflight(size, stage):
    """Check the target against system ceilings before any clients are opened."""
    limits = stage["limits"] = {}
    check(size, limits)


def recheck(stage, connected):
    """Save live evidence even when the next tranche would exhaust headroom."""
    limits = {"connected": connected}
    stage.setdefault("headroom", []).append(limits)
    check(stage["size"], limits, connected)
