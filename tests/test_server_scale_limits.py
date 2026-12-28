"""Synthetic Linux limits only. No host files, sockets or limit changes."""
from pathlib import PureWindowsPath
import sys
import unittest
from unittest.mock import Mock, patch

from tools.bench import server_scale_limits as scale


class ScaleLimits(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(sys, "platform", "linux"))
        self.interfaces = self.enterContext(patch.object(scale.socket, "if_nameindex", return_value=[(1, "lo"), (2, "eth0")]))
        self.enterContext(patch.dict(scale.os.environ, CRANK_PARENT_NETNS="net:[10]"))
        self.link = self.enterContext(patch.object(scale.os, "readlink", return_value="net:[20]"))
        self.resource = Mock(RLIMIT_NOFILE=7, RLIM_INFINITY=-1)
        self.resource.getrlimit.return_value = (1024, 1048576)
        self.enterContext(patch.dict(sys.modules, resource=self.resource))
        self.files = {
            "/proc/sys/fs/nr_open": "1048576",
            "/proc/sys/fs/epoll/max_user_watches": "2000000",
            "/proc/sys/fs/file-nr": "1000 0 3000000",
            "/proc/sys/net/ipv4/ip_local_port_range": "30000 59999",
            "/proc/sys/net/ipv4/ip_local_reserved_ports": "",
            "/proc/meminfo": "MemTotal: 16000000 kB\nMemAvailable: 10000000 kB",
            "/proc/self/cgroup": "0::/jobs/runner",
            "/sys/fs/cgroup/jobs/runner/memory.max": "max",
            "/sys/fs/cgroup/jobs/memory.max": "6000000000",
            "/sys/fs/cgroup/jobs/memory.current": "2000000000",
            "/sys/fs/cgroup/cgroup.controllers": "cpu memory",
        }
        self.read = self.enterContext(patch.object(scale, "read", side_effect=self.lookup))
        self.stage = {"size": 1_000_000}

    def lookup(self, path):
        key = path if isinstance(path, str) else path.as_posix()
        if key not in self.files:
            raise FileNotFoundError(key)
        return self.files[key]

    def test_linux_fixture_paths_on_a_windows_host(self):
        path = PureWindowsPath("/sys/fs/cgroup/jobs/memory.current")
        self.assertEqual(self.lookup(path), "2000000000")

    def preflight(self):
        scale.preflight(self.stage["size"], self.stage)
        return self.stage["limits"]

    def test_large_target_reserves_a_tranche_without_changing_system_limits(self):
        limits = self.preflight()
        self.assertEqual(limits["sources"], 134)
        self.assertEqual(limits["ports_per_source"], 7500)
        self.assertEqual(limits["mem_available_bytes"], 10000000 * 1024)
        self.assertEqual(limits["cgroup_available_bytes"], 4000000000)
        self.assertEqual(limits["required_bytes"], 1024**3 + 25000 * 32768)
        self.assertEqual(limits["blockers"], [])
        self.resource.setrlimit.assert_not_called()

    def test_reports_all_ceiling_failures_together(self):
        self.resource.getrlimit.return_value = (4096, 4096)
        self.files.update({
            "/proc/sys/fs/nr_open": "1000000",
            "/proc/sys/fs/epoll/max_user_watches": "1000001",
            "/proc/sys/fs/file-nr": "1000 0 2001000",
            "/proc/sys/net/netfilter/nf_conntrack_max": "1000000",
            "/proc/sys/net/netfilter/nf_conntrack_count": "1",
            "/proc/meminfo": "MemAvailable: 512 kB",
            "/sys/fs/cgroup/jobs/memory.current": "6000000001",
        })
        with self.assertRaises(scale.Unavailable) as error:
            self.preflight()
        self.assertEqual(len(self.stage["limits"]["blockers"]), 7)
        for label in ("RLIMIT_NOFILE", "fs.nr_open", "epoll", "file handles", "connection tracking",
                      "host memory", "cgroup memory"):
            self.assertIn(label, str(error.exception))

    def test_live_recheck_charges_only_remaining_sockets_and_retains_failed_snapshot(self):
        self.preflight()
        self.files.update({
            "/proc/sys/net/netfilter/nf_conntrack_max": "1000000",
            "/proc/sys/net/netfilter/nf_conntrack_count": "990000",
            "/proc/sys/fs/file-nr": "1980000 0 2000400",
            "/sys/fs/cgroup/jobs/memory.current": "4500000000",
        })
        scale.recheck(self.stage, 990000)
        self.files["/sys/fs/cgroup/jobs/memory.current"] = "4800000000"
        with self.assertRaisesRegex(scale.Unavailable, "cgroup memory"):
            scale.recheck(self.stage, 991000)
        first, blocked = self.stage["headroom"]
        self.assertEqual((first["connected"], first["tranche"], first["blockers"]), (990000, 10000, []))
        self.assertEqual(blocked["cgroup_available_bytes"], 1200000000)
        self.assertEqual(len(blocked["blockers"]), 1)

    def isolated(self):
        self.interfaces.return_value = [(1, "lo")]
        self.files["/proc/sys/net/netfilter/nf_conntrack_max"] = "262144"
        self.files["/proc/sys/net/netfilter/nf_conntrack_count"] = "0"

    def test_isolated_loopback_rechecks_even_after_observing_no_tracking(self):
        self.isolated()
        initial = self.preflight()
        self.assertEqual(initial["network_mode"], "isolated-loopback")
        self.assertEqual(initial["conntrack_mode"], "probe")
        self.assertEqual(initial["conntrack_required"], 25000)
        scale.recheck(self.stage, 25000)
        self.files["/proc/sys/net/netfilter/nf_conntrack_count"] = "237144"
        scale.recheck(self.stage, 237144)
        self.files["/proc/sys/net/netfilter/nf_conntrack_count"] = "237145"
        with self.assertRaisesRegex(scale.Unavailable, "need 25000, available 24999"):
            scale.recheck(self.stage, 237145)
        untracked, active, stopped = self.stage["headroom"]
        self.assertEqual(untracked["conntrack_mode"], "untracked-loopback")
        self.assertEqual(active["conntrack_mode"], "active")
        self.assertEqual(stopped["conntrack_available"], 24999)
        self.assertEqual(self.interfaces.call_count, 4)

    def test_isolation_requires_both_loopback_only_and_a_distinct_namespace(self):
        self.isolated()
        for interfaces, current in (([(1, "lo")], 10), ([(1, "lo"), (2, "eth0")], 20), ([(2, "lo")], 20)):
            self.interfaces.return_value = interfaces
            self.link.return_value = f"net:[{current}]"
            with self.subTest(interfaces=interfaces, inode=current), self.assertRaisesRegex(scale.Unavailable, "need 1000000"):
                self.preflight()
            self.assertEqual(self.stage["limits"]["network_mode"], "ordinary")
            self.assertEqual(self.stage["limits"]["conntrack_mode"], "full-stage")

    def test_missing_or_malformed_parent_identity_cannot_authorize_tranche_accounting(self):
        self.isolated()
        for parent in ("", "net:[020]", "mnt:[10]", "net:[10]junk"):
            with self.subTest(parent=parent), patch.dict(scale.os.environ, CRANK_PARENT_NETNS=parent):
                with self.assertRaisesRegex(scale.Unavailable, "need 1000000"):
                    self.preflight()

    def test_unverifiable_namespace_reverts_to_full_stage_accounting(self):
        self.isolated()
        self.preflight()
        self.link.side_effect = PermissionError("namespace not visible")
        with self.assertRaisesRegex(scale.Unavailable, "need 975000"):
            scale.recheck(self.stage, 25000)
        self.assertIn("not visible", self.stage["headroom"][0]["isolation_error"])

    def test_even_the_first_tranche_must_fit_the_isolated_table(self):
        self.isolated()
        self.files["/proc/sys/net/netfilter/nf_conntrack_max"] = "20000"
        with self.assertRaisesRegex(scale.Unavailable, "need 25000"):
            self.preflight()
        self.stage["size"] = 10000
        self.assertEqual(self.preflight()["conntrack_required"], 10000)

    def test_legacy_cgroup_and_unlimited_descriptors(self):
        self.resource.getrlimit.return_value = (1024, -1)
        self.files.update({
            "/proc/self/cgroup": "1:cpu:/jobs\n2:memory:/",
            "/sys/fs/cgroup/memory/memory.limit_in_bytes": "3000000000",
            "/sys/fs/cgroup/memory/memory.usage_in_bytes": "500000000",
        })
        self.assertEqual(self.preflight()["cgroup_available_bytes"], 2500000000)

    def test_unlimited_cgroup_still_honors_host_memory(self):
        self.files["/sys/fs/cgroup/jobs/memory.max"] = "max"
        self.assertIsNone(self.preflight()["cgroup_available_bytes"])
        self.files["/proc/meminfo"] = "MemAvailable: 1024000 kB"
        with self.assertRaisesRegex(scale.Unavailable, "host memory"):
            scale.recheck(self.stage, 0)

    def test_ports_account_for_overlapping_reserved_ranges_and_round_up(self):
        self.files["/proc/sys/net/ipv4/ip_local_reserved_ports"] = "29990-30001,30001,59999-60010"
        self.stage["size"] = 7500
        limits = self.preflight()
        self.assertEqual((limits["reserved_ports"], limits["ports_per_source"], limits["sources"]),
                         (3, 7499, 2))

    def test_large_stages_use_at_most_a_quarter_of_each_source_range(self):
        self.files["/proc/sys/net/ipv4/ip_local_port_range"] = "32768 60999"
        for size, sources in ((500000, 71), (1000000, 142)):
            self.stage["size"] = size
            limits = self.preflight()
            self.assertEqual(limits["sources"], sources)
            self.assertIn("bind contention", limits["source_policy"])
            busiest = (size + sources - 1) // sources
            self.assertLessEqual(4 * busiest, limits["usable_ports"])

    def test_source_ceiling_preserves_smaller_stage_without_relaxing_the_budget(self):
        self.files["/proc/sys/net/ipv4/ip_local_port_range"] = "40000 40059"
        smaller = {}
        scale.preflight(500000, smaller)
        with self.assertRaisesRegex(scale.Unavailable, "need 66667 loopback sources, maximum 65534"):
            self.preflight()
        self.assertEqual(smaller["limits"]["sources"], 33334)
        self.assertEqual(smaller["limits"]["blockers"], [])
        self.assertEqual(self.stage["limits"]["ports_per_source"], 15)

    def test_insufficient_port_space_stops_before_connecting(self):
        for span in ("40000 40002", "40000 40001", "40000 40000", "40001 40000"):
            self.files["/proc/sys/net/ipv4/ip_local_port_range"] = span
            with self.subTest(span=span), self.assertRaisesRegex(scale.Unavailable, "port|loopback"):
                self.preflight()

    def test_missing_or_unreadable_data_is_not_treated_as_unlimited(self):
        for path in ("/proc/sys/fs/file-nr", "/proc/meminfo", "/sys/fs/cgroup/jobs/memory.current"):
            with self.subTest(path=path), patch.dict(self.files), self.assertRaisesRegex(scale.Unavailable, path):
                del self.files[path]
                self.preflight()
        self.files["/proc/self/cgroup"] = "0::/../runner"
        with self.assertRaisesRegex(scale.Unavailable, "namespace"):
            self.preflight()

    def test_non_linux_does_not_probe_any_files(self):
        with patch.object(sys, "platform", "darwin"), self.assertRaisesRegex(scale.Unavailable, "Linux"):
            self.preflight()
        self.read.assert_not_called()
        self.resource.getrlimit.assert_not_called()
