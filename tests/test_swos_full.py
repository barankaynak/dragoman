"""The read-only full SwOS backend (agent/swos_full.py, docs/swos_full.md), against a small web server that answers like
a CRS328-24P-4S+ on SwOS 2.20: its pages, fields and widths, with made-up names, addresses, VLANs and numbers."""
import json
import os
import tempfile
import unittest
from unittest import mock

import tests.util  # noqa: F401  (puts agent/ on the path)
import backend
import polled
import portcfg
import settings
import swos
import swos_full
from tests import test_swos
from tests.test_portcfg import cfg

N = 28
UP = (1, 2, 3, 5, 27)          # ports with a link


def mask(*ports):
    return sum(1 << p - 1 for p in ports)


def each(default, **ports):
    """One value per port: each(7, p1=2) is 2 on port 1 and 7 on the others."""
    return [ports.get(f"p{i}", default) for i in range(1, N + 1)]


def name(value):
    return value.encode().hex()


def pages():
    names = [name(f"Port{i}") for i in range(1, 25)] + [name(f"SFP{i}") for i in range(1, 5)]
    names[1], names[26] = name("Desk"), name("Uplink_to_cellar")
    zero = [0] * N
    stats = {k: list(zero) for k in ("rb", "rbh", "tb", "tbh", "rup", "ruph", "rmp", "rmph", "rbp", "rbph", "tup", "tuph",
                                     "tmp", "tmph", "tbp", "tbph", "rfcs", "tec")}
    for k, v in {"rb": 5, "rbh": 2, "tb": 7, "rup": 10, "ruph": 1, "rmp": 20, "rbp": 30, "tup": 1, "tmp": 2, "tbp": 3,
                 "rfcs": 4, "tec": 6}.items():
        stats[k][26] = v
    return {
        "link.b": {"en": mask(*range(1, 29)) & ~mask(4), "an": mask(*range(1, 29)), "lnk": mask(*UP), "dpx": mask(*UP),
                   "spd": each(7, p1=2, p2=1, p3=0, p5=2, p27=3), "prt": N, "sfp": 4, "sfpo": 24, "nm": names},
        "fwd.b": {"vlan": each(3, p6=1), "vlni": each(2, p1=0, p7=1, p27=0), "dvid": each(20, p1=1, p6=1, p8=30, p27=1),
                  "fvid": mask(9)},
        "vlan.b": [{"nm": name("office"), "mbr": mask(*range(1, 29)) & ~mask(6, 8), "vid": 20, "piso": 1, "lrn": 1,
                    "mrr": 0, "igmp": 0},
                   {"nm": name("things"), "mbr": mask(1, 6, 7, 8, 27), "vid": 30, "piso": 1, "lrn": 1, "mrr": 0, "igmp": 0},
                   {"nm": name("empty"), "mbr": 0, "vid": 500, "piso": 1, "lrn": 1, "mrr": 0, "igmp": 0}],
        "rstp.b": {"cst": each(0, p1=4, p27=2), "ena": mask(*range(1, 29)) & ~mask(5), "edge": mask(1),
                   "lrn": mask(*UP), "fwd": mask(*UP), "role": each(3, p27=2)},
        "lacp.b": {"mode": zero, "grp": zero, "sgrp": zero},
        "sys.b": {"upt": 360050, "temp": 48, "brd": name("CRS328-24P-4S+"), "ver": name("2.20")},
        "poe.b": {"poe": [2, 2, 0, 1] + [2] * 20, "poes": [3, 2, 1, 3, 5] + [2] * 19, "curr": [66, 0, 0, 50] + [0] * 20,
                  "volt": [524, 0, 0, 520] + [0] * 20, "pwr": [34, 0, 0, 26] + [0] * 20},
        "stats.b": stats,
        "!dhost.b": [{"adr": "020000000001", "vid": 20, "prt": 0}, {"adr": "020000000002", "vid": 30, "prt": 0},
                     {"adr": "020000000003", "vid": 20, "prt": 26}],
    }


class Handler(test_swos.Handler):
    """Answers a page the switch does not have with a redirect, as SwOS does, and notes every request."""

    def do_GET(self):
        self.server.requests.append((self.command, self.path[1:]))
        if self.command == "GET" and self.path[1:] not in self.server.pages:
            return self.answer(303 if self.headers.get("Authorization") else 401,
                               WWW_Authenticate='Digest realm="x", qop="auth", nonce="n"')
        super().do_GET()

    do_POST = do_PUT = do_GET


class SwosFullTest(unittest.TestCase):
    def start(self, password="secret", **env):
        self.switch = test_swos.Switch(password=password)
        self.switch.pages, self.switch.requests, self.switch.RequestHandlerClass = pages(), [], Handler
        self.addCleanup(self.switch.server_close)
        self.addCleanup(self.switch.shutdown)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = mock.patch.dict(os.environ, {"SWOS_HOST": "127.0.0.1", "SWOS_PORT": str(self.switch.server_address[1]),
                                         "SWOS_USER": "admin", "SWOS_PW": "secret", "SWOS_UPLINK": "27",
                                         "SWOS_POE_BUDGET": "450", **env})
        p.start()
        self.addCleanup(p.stop)
        self.b = swos_full.SwosFullBackend(tmp.name)
        return self.b

    def rows(self):
        self.b.tick()
        return {r["port_idx"]: r for r in self.b.table()}

    # --- reading
    def test_port_table(self):
        self.start()
        rows = self.rows()
        self.assertEqual(sorted(rows), list(range(1, 29)))
        self.assertEqual([p for p in rows if rows[p]["up"]], list(UP))
        self.assertEqual([rows[p]["speed"] for p in (1, 2, 3, 4, 27)], [1000, 100, 10, 0, 10000])
        self.assertEqual([p for p in rows if rows[p]["media"] == "SFP+"], [25, 26, 27, 28])
        self.assertEqual([p for p in rows if not rows[p]["enable"]], [4])
        self.assertEqual([p for p in rows if rows[p]["is_uplink"]], [27])
        self.assertEqual((rows[2]["name"], rows[27]["name"]), ("Desk", "Uplink_to_cellar"))
        self.assertEqual((rows[27]["stp_role"], rows[27]["stp_state"], rows[27]["stp_pathcost"]), ("root", "forwarding", 2))
        self.assertEqual((rows[1]["stp_role"], rows[1]["stp_edge_port"], rows[5]["stp_role"]), ("designated", True, "disabled"))
        self.assertEqual(self.b.system()["uptime"], 3600)
        self.assertEqual(self.b.environment()["general_temperature"], 48)

    def test_counters_use_their_high_words(self):
        self.start()
        row = self.rows()[27]
        self.assertEqual({k: row[k] for k in ("rx_bytes", "tx_bytes", "rx_packets", "tx_packets", "rx_multicast",
                                              "tx_broadcast", "rx_errors", "tx_errors")},
                         {"rx_bytes": 5 + (2 << 32), "tx_bytes": 7, "rx_packets": 60 + (1 << 32), "tx_packets": 6,
                          "rx_multicast": 20, "tx_broadcast": 3, "rx_errors": 4, "tx_errors": 6})

    def test_a_mac_address_is_shown_in_its_own_vlan(self):
        self.start()
        rows = self.rows()
        self.assertEqual([(m["mac"], m["vlan"]) for m in rows[1]["mac_table"]],
                         [("02:00:00:00:00:01", 20), ("02:00:00:00:00:02", 30)])
        self.assertEqual((rows[27]["mac_table_count"], rows[2]["mac_table_count"]), (1, 0))

    def test_counters_under_either_name(self):
        for page in swos_full.STATS:
            with self.subTest(page):
                self.start()
                self.switch.pages[page] = self.switch.pages.pop("stats.b")
                self.assertEqual(self.rows()[27]["tx_bytes"], 7)
                self.switch.requests.clear()
                self.b.read_state()   # found once, the other name is not asked for again
                self.assertEqual({p for _, p in self.switch.requests if "stats" in p}, {page})
        self.start()
        del self.switch.pages["stats.b"]
        self.assertRaisesRegex(OSError, "no counters", self.b.read_state)

    def test_older_versions_without_high_words_for_packets(self):
        self.start()
        for k in ("ruph", "rmph", "rbph", "tuph", "tmph", "tbph"):
            del self.switch.pages["stats.b"][k]
        self.assertEqual(self.rows()[27]["rx_packets"], 60)

    def test_poe(self):
        self.start()
        rows = list(self.rows().values())
        used = backend.poe_fields(self.b, rows)
        self.assertEqual([r["port_idx"] for r in rows if r["port_poe"]], [1, 2, 3, *range(5, 25)])   # 4 is forced on
        self.assertEqual({k: rows[0][k] for k in ("poe_mode", "poe_good", "poe_power", "poe_voltage", "poe_current")},
                         {"poe_mode": "auto", "poe_good": True, "poe_power": "3.40", "poe_voltage": "52.40",
                          "poe_current": "66.00"})
        self.assertEqual((rows[1]["poe_mode"], rows[1]["poe_enable"], rows[2]["poe_mode"]), ("auto", False, "off"))
        self.assertEqual((rows[4]["poe_good"], self.b.poe_budget()), (False, 450))
        self.assertAlmostEqual(used, 3.4)

    def test_poe_is_left_out_without_a_budget(self):
        self.start(SWOS_POE_BUDGET="0")
        self.rows()
        self.assertEqual((self.b.poe_ports(), self.b.poe_budget()), ({}, 0))
        self.assertNotIn(("GET", "poe.b"), self.switch.requests)

    def test_config_is_read(self):
        c = self.start().read_config()
        self.assertEqual(c.ports[1], portcfg.Port(native=None, tagged=frozenset({20, 30})))   # VLAN 1 is not in the table
        self.assertEqual(c.ports[2], portcfg.Port(name="Desk", native=20))
        self.assertEqual((c.ports[4].enabled, c.ports[5].stp, c.ports[3].name), (False, False, None))
        self.assertEqual((c.ports[6].native, c.ports[6].tagged, c.ports[6].odd),
                         (1, frozenset({30}), "VLAN mode is optional, not strict; tagged frames are dropped on the way in"))
        self.assertIn("not taken in untagged", c.ports[7].odd)
        self.assertEqual(c.ports[8], portcfg.Port(native=30))
        self.assertEqual(c.ports[9].odd, "Force VLAN ID is on")
        self.switch.pages["lacp.b"]["grp"] = each(0, p25=1, p26=1)
        self.assertIn("link aggregation", self.b.read_config().ports[25].odd)

    # --- answers it does not know
    def test_other_firmware_is_refused(self):
        b = self.start()
        self.switch.pages["link.b"] = swos.decode(test_swos.PAGES["link.b"])   # SwOS Lite
        self.assertRaisesRegex(ValueError, "not the full SwOS", b.read_config)
        self.assertRaisesRegex(ValueError, "not the full SwOS", b.read_state)
        for page, change in (("link.b", {"spd": [0] * 5}), ("fwd.b", {"dvid": 1}), ("rstp.b", {"ena": []}),
                             ("lacp.b", {"grp": []}), ("vlan.b", None), ("rstp.b", None)):
            with self.subTest(page=page, change=change):
                b = self.start()
                self.switch.pages[page] = {**self.switch.pages[page], **change} if change else {"x": 1}
                self.assertRaises(ValueError, b.read_config)
        for page in ("stats.b", "!dhost.b", "sys.b", "poe.b"):
            with self.subTest(page=page):
                b = self.start()
                self.switch.pages[page] = [{"x": 1}]
                self.assertRaises(polled.ERRORS, b.read_state)

    def test_wrong_password_and_wrong_uplink(self):
        b = self.start(password="other")
        self.assertRaisesRegex(PermissionError, "refused the login", b.read_config)
        b.tick()
        self.assertEqual((b.table(), b.offline()), ([], True))
        self.assertRaisesRegex(ValueError, "SWOS_UPLINK=29", self.start(SWOS_UPLINK="29").read_config)

    # --- never writing
    def test_nothing_but_get_ever_reaches_the_switch(self):
        for first in ("hold", "apply"):
            with self.subTest(first):
                b = self.start(FIRST_PUSH=first, SWOS_APPLY="1")   # the setting check refuses this; the backend ignores it
                before = json.dumps(self.switch.pages)
                self.rows()
                want = {p: {"name": f"New {p}", "status": "disabled", "pvid": 30, "stp.port_mode": "disabled",
                            "poe": "shutdown"} for p in range(1, 29)}
                b.adopted()
                with self.assertLogs("dragoman", "INFO") as logs:
                    self.assertIs(b.apply(cfg(want)), True)
                self.assertIn("PoE: not sent", "\n".join(logs.output))
                b._check_t = b._read_t = 0
                b.tick()   # the drift check
                self.assertFalse(b.set_poe_mode(1, "off"))
                for cmd in backend.COMMANDS:
                    b.command({"cmd": cmd, "port": 1, "mac": "02:00:00:00:00:01"})
                self.assertIsNone(b.reboot({}))
                b.forgotten()
                self.assertEqual({m for m, _ in self.switch.requests}, {"GET"})
                self.assertEqual((self.switch.posts, json.dumps(self.switch.pages)), ([], before))

    def test_the_connection_refuses_to_write(self):
        b = self.start()
        for method in ("POST", "PUT", "DELETE"):
            self.assertRaisesRegex(AssertionError, "read-only", swos.Api.__call__, b.api, method, "link.b", {"en": 1})
        self.assertRaises(AssertionError, b.push, None, None)
        self.assertEqual(self.switch.requests, [])

    def test_a_poe_port_the_controller_does_not_name_is_no_difference(self):
        b = self.start()
        self.rows()
        with self.assertLogs("dragoman", "INFO") as logs:
            b.apply(cfg({1: {"poe": "auto"}}))   # port 3 is off on the switch
        self.assertNotIn("PoE: not sent", "\n".join(logs.output))

    def test_it_claims_nothing_it_does_not_do(self):
        b = self.start()
        caps = b.capabilities()["switch_caps"]
        self.assertEqual({k: v for k, v in caps.items() if v}, {"max_vlan_count": 1000})
        self.assertIsNone(b.adopt_guard("factory", "http://198.51.100.7:8080/inform"))

    def test_settings(self):
        env = {"DEVICE_BACKEND": "swos_full", "DEVICE_MAC": "02:00:00:00:00:01", "SWOS_HOST": "192.0.2.1",
               "SWOS_USER": "admin", "SWOS_PW": "s3cret-value", "SWOS_UPLINK": "27", "SWOS_POE_BUDGET": "450"}
        self.assertEqual(settings.validate(env), ([], []))
        self.assertIn("read-only", settings.validate({**env, "SWOS_APPLY": "1"})[0][0])
        errors, warnings = settings.validate({**env, "SWOS_PW": ""})
        self.assertEqual((errors, len(warnings)), ([], 1))
        self.assertIn("SWOS_PW", settings.validate({**env, "SWOS_PW": "", "DEVICE_BACKEND": "swos"})[0][0])
        with open(os.path.join(tests.util.ROOT, "examples", "mikrotik-swos-full.env")) as fh:
            example = dict(line.strip().split("=", 1) for line in fh if line.strip() and line[0] != "#")
        self.assertEqual(settings.validate({**example, "SWOS_PW": "x"}), ([], []))


if __name__ == "__main__":
    unittest.main()
