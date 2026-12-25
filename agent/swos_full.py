"""MikroTik full SwOS backend, read-only: a CRS3xx or CSS3xx behind the UniFi controller (docs/swos_full.md).

  read     link.b, rstp.b, stats.b, !dhost.b, sys.b, sfp.b and poe.b: ports, spanning tree, counters, MAC table,
           SFP modules, PoE
  compare  fwd.b, vlan.b, link.b, rstp.b and lacp.b against the controller's config; differences are logged
  write    nothing. ReadOnlyApi refuses every request that is not a GET, before it opens a connection

Full SwOS has the wire format and login of SwOS Lite (swos.py) with other names for its settings, another code for the
"strict" VLAN mode, and the VLAN of each MAC address.
"""

import logging
import math
import os
import re

import backend
import polled
import portcfg
import swos
from backend import POE_8023AF, POE_8023AT
from polled import PolledBackend
from swos import ONLY_TAGGED, ONLY_UNTAGGED, bit, text

log = logging.getLogger("dragoman.swos_full")

READ_EVERY = 15          # seconds: the switch's own page asks more often than this
MODES = ("disabled", "optional", "enabled", "strict")   # VLAN mode; on SwOS Lite strict is 2
STRICT = 3
POE_OFF, POE_ON, POE_AUTO = 0, 1, 2
POE_POWERED = 3          # poes: 1 disabled, 2 waiting for load, 3 powered on, 4 overload, 5 short circuit
# What counts as an error or a dropped packet, by the names of the switch's own Errors page. Pauses, collisions that were
# retried and deferred packets are none.
RX_ERRORS = ("rte", "rfcs", "rae", "rr", "fr")   # MAC errors, FCS errors, jabber, runts, fragments
TX_ERRORS = ("tur", "tec", "tlc")                # underruns, excessive collisions, late collisions
RX_DROPPED = ("rov",)                            # overruns
NO_READING = -128        # sfp.b tmp: no module, or one without diagnostics
STATS = ("stats.b", "!stats.b")   # the page has one name or the other, by model and version


class ReadOnlyApi(swos.Api):
    """swos.Api that can only GET."""

    def _once(self, method, path, body, auth=None):
        if method != "GET":
            raise AssertionError(f"{method} {path}: the full SwOS backend is read-only")
        return super()._once(method, path, body, auth)

    def __call__(self, page):
        return super().__call__("GET", page)


def lists(page, names, count):
    """Raises ValueError unless every one of `names` on the page is a list of `count` entries."""
    for name in names:
        if not isinstance(page.get(name), list) or len(page[name]) != count:
            raise ValueError(f"not the full SwOS settings this backend knows ({name})")


def numbers(page, names):
    for name in names:
        if not isinstance(page.get(name), int):
            raise ValueError(f"not the full SwOS settings this backend knows ({name})")


def cages(link):
    """(number of ports, port indexes that are SFP cages), as the switch says itself."""
    if not isinstance(link, dict):
        raise ValueError("not the full SwOS settings this backend knows (link.b)")
    numbers(link, ("prt", "sfp", "sfpo", "en", "lnk", "dpx"))
    lists(link, ("nm", "spd"), link["prt"])
    return link["prt"], range(link["sfpo"], link["sfpo"] + link["sfp"])


# --- the switch's configuration ------------------------------------------------------------------------------------

def config(fwd, vlan, link, rstp, lacp):
    """The switch's configuration as a portcfg.Config. A frame leaves a port untagged when its VLAN is the port's
    default VLAN, and tagged in every other VLAN the port is a member of."""
    count, sfp = cages(link)
    if not all(isinstance(p, dict) for p in (fwd, rstp, lacp)) or not isinstance(vlan, list):
        raise ValueError("not the full SwOS settings this backend knows")
    lists(fwd, ("vlan", "vlni", "dvid"), count)
    lists(lacp, ("grp",), count)
    numbers(fwd, ("fvid",))
    numbers(rstp, ("ena",))
    for v in vlan:
        numbers(v, ("vid", "mbr"))
    out = {}
    for i in range(count):
        mode, receive, default = fwd["vlan"][i], fwd["vlni"][i], fwd["dvid"][i]
        member = {v["vid"] for v in vlan if bit(v["mbr"], i)}
        # As on SwOS Lite: strict drops a VLAN the port is not a member of. Not proven for the default VLAN here
        # (docs/swos_full.md, "What differs from SwOS Lite").
        native = default if receive != ONLY_TAGGED and (default in member or mode != STRICT) else None
        tagged, odd = frozenset(member - {default}), []
        if mode != STRICT:
            odd.append(f"VLAN mode is {MODES[mode] if mode < len(MODES) else mode}, not strict")
        if bit(fwd["fvid"], i):
            odd.append("Force VLAN ID is on")
        if receive == ONLY_UNTAGGED and tagged:
            odd.append("tagged frames are dropped on the way in")
        if native is None and default in member:
            odd.append(f"VLAN {default} leaves untagged but is not taken in untagged")
        if lacp["grp"][i]:
            odd.append("in a link aggregation, which the agent does not manage")
        name = text(link["nm"][i])
        out[i + 1] = portcfg.Port(
            enabled=bit(link["en"], i), native=native, tagged=tagged, stp=bit(rstp["ena"], i),
            name=None if name == swos.default_name(i, count, len(sfp)) else portcfg.clean_name(name), odd="; ".join(odd))
    return portcfg.Config(out)


# --- the port table ------------------------------------------------------------------------------------------------

def optics(page, count):
    """[the inform's sfp_* fields] of each cage, from sfp.b. SwOS does not name the module's standard, and what it says of
    a copper cable (a wavelength, "multi-mode fiber") is wrong, so sfp_compliance is left out."""
    names = {"sfp_vendor": "vnd", "sfp_part": "pnr", "sfp_rev": "rev", "sfp_serial": "ser"}
    lists(page, (*names.values(), "tmp", "vcc", "tbs", "tpw", "rpw"), count)
    out = []
    for i in range(count):
        row = {ours: text(page[theirs][i]).strip() for ours, theirs in names.items()}
        if not any(row.values()):
            out.append({"sfp_found": False})
            continue
        row["sfp_found"] = True
        celsius = page["tmp"][i] - (1 << 32 if page["tmp"][i] >> 31 else 0)
        if celsius != NO_READING:
            # Power is in 0.1 uW; -40 dBm, the least that can be said with it, is also no light at all.
            row.update(sfp_temperature=celsius, sfp_voltage=page["vcc"][i] / 1000, sfp_current=page["tbs"][i],
                       **{f"sfp_{way}power": round(10 * math.log10(max(page[f"{way[0]}pw"][i], 1) / 10000), 2)
                          for way in ("tx", "rx")})
        out.append(row)
    return out


def table(link, rstp, stats, hosts, modules=()):
    count, sfp = cages(link)
    numbers(rstp, ("ena", "lrn", "fwd", "edge"))
    lists(rstp, ("role", "cst"), count)
    lists(stats, ("rb", "rbh", "tb", "tbh", "rup", "rmp", "rbp", "tup", "tmp", "tbp", "rfcs", "tec"), count)
    macs, rows = {}, []
    for h in hosts:
        macs.setdefault(h["prt"], []).append(
            {"mac": ":".join(re.findall("..", h["adr"])), "vlan": h["vid"], "static": False, "age": 0})

    def total(names, i):
        """The sum of the counters this version has."""
        return sum(stats[n][i] for n in names if n in stats)

    def wide(name, i):
        """A counter with its high word, which older versions have for the bytes only."""
        high = stats.get(name + "h")
        return stats[name][i] + ((high[i] << 32) if high else 0)

    for i in range(count):
        up, code = bit(link["lnk"], i), link["spd"][i]
        counters = {"rx_bytes": wide("rb", i), "tx_bytes": wide("tb", i),
                    "rx_packets": sum(wide(n, i) for n in ("rup", "rmp", "rbp")),
                    "tx_packets": sum(wide(n, i) for n in ("tup", "tmp", "tbp")),
                    "rx_multicast": wide("rmp", i), "rx_broadcast": wide("rbp", i),
                    "tx_multicast": wide("tmp", i), "tx_broadcast": wide("tbp", i),
                    "rx_errors": total(RX_ERRORS, i), "tx_errors": total(TX_ERRORS, i)}
        if "rov" in stats:
            counters["rx_dropped"] = total(RX_DROPPED, i)
        role = swos.ROLES[rstp["role"][i]] if bit(rstp["ena"], i) and rstp["role"][i] < len(swos.ROLES) else None
        state = swos.STATES[bit(rstp["lrn"], i) + 2 * bit(rstp["fwd"], i)]
        rows.append(polled.row(
            i + 1, text(link["nm"][i]), up, swos.SPEEDS[code] if code < len(swos.SPEEDS) else 0, i in sfp,
            bit(link["dpx"], i), bit(link["en"], i), macs.get(i, []), counters,
            flowctrl_rx=up and bit(link.get("rfct", 0), i), flowctrl_tx=up and bit(link.get("tfct", 0), i),
            **(modules[i - sfp.start] if modules and i in sfp else {}),
            **polled.stp_fields(role, state, rstp["cst"][i], bit(rstp["edge"], i), up)))
    return rows


def poe(page):
    """{UniFi port: Backend.poe_status() readings}. A port forced on has no equivalent in UniFi and is left out."""
    count = len(page["poe"])
    lists(page, ("poe", "poes", "curr", "volt", "pwr"), count)
    out = {}
    for i, mode in enumerate(page["poe"]):
        if mode not in (POE_OFF, POE_AUTO):
            continue
        on = page["poes"][i] == POE_POWERED
        out[i + 1] = {"poe_mode": "auto" if mode == POE_AUTO else "off", "poe_enable": on, "poe_good": on,
                      "poe_class": "Unknown", "poe_power": f"{page['pwr'][i] / 10 if on else 0:.2f}",
                      "poe_voltage": f"{page['volt'][i] / 10 if on else 0:.2f}",
                      "poe_current": f"{page['curr'][i] if on else 0:.2f}"}
    return out


class SwosFullBackend(PolledBackend):
    label, docs = "swos_full", "docs/swos_full.md"
    read_only, read_every = True, READ_EVERY
    features = frozenset({"device-ssh"})

    def __init__(self, state_dir, mac=None):
        super().__init__(state_dir, mac, os.environ["SWOS_HOST"], [], int(os.environ.get("SWOS_UPLINK", "0") or 0),
                         False, False, "")
        self.api = ReadOnlyApi(self.host, int(os.environ.get("SWOS_PORT", "80")), os.environ["SWOS_USER"],
                               os.environ["SWOS_PW"])
        self.budget = int(os.environ.get("SWOS_POE_BUDGET", "0") or 0)
        if os.environ.get("SWOS_SHOW_VLANS") == "1":   # the controller refuses a port's VLANs for a switch without
            self.features = self.features | {"vlan-access", "vlan-tagging"}
        self._stats, self._poe, self._poe_said, self._sfp_said = None, {}, None, False

    # --- read ---------------------------------------------------------------------------------------------------
    def _read_stats(self):
        if self._stats:
            return self.api(self._stats)
        for page in STATS:
            try:
                found = self.api(page)
            except (PermissionError, TimeoutError):
                raise
            except polled.ERRORS as exc:   # a redirect or an empty answer: this version has the other name
                problem = exc
                continue
            self._stats = page
            return found
        raise OSError(f"no counters ({problem})")

    def _read_optics(self, count):
        """The modules, or () from a switch without cages or with a page this backend does not know: the ports are shown
        all the same."""
        if not count:
            return ()
        try:
            return optics(self.api("sfp.b"), count)
        except (PermissionError, TimeoutError):
            raise
        except (*polled.ERRORS, AttributeError, TypeError) as exc:
            if not self._sfp_said:
                log.info("SFP modules not shown: %s", exc)
            self._sfp_said = True
            return ()

    def read_state(self):
        link, rstp, hosts, sys = (self.api(p) for p in ("link.b", "rstp.b", "!dhost.b", "sys.b"))
        stats, power = self._read_stats(), self.api("poe.b") if self.budget else None
        try:
            rows = table(link, rstp, stats, hosts, self._read_optics(len(cages(link)[1])))
            self._poe = poe(power) if power else {}
            system, env = {"uptime": sys["upt"] // 100}, {}
            if 0 < sys.get("temp", 0) < 128:
                env = {"has_temperature": True, "general_temperature": sys["temp"]}
        except (AttributeError, KeyError, IndexError, TypeError) as exc:
            raise ValueError(f"an answer this backend does not know ({type(exc).__name__}: {exc})") from None
        self._found(len(rows))
        return rows, system, [], env

    def _found(self, count):
        """The switch says how many ports it has."""
        if self.uplink and self.uplink > count:
            raise ValueError(f"SWOS_UPLINK={self.uplink}: the switch has {count} ports")
        self.ports = [f"port{i}" for i in range(1, count + 1)]

    def read_config(self):
        try:
            found = config(*(self.api(p) for p in ("fwd.b", "vlan.b", "link.b", "rstp.b", "lacp.b")))
        except (AttributeError, KeyError, TypeError) as exc:
            raise ValueError(f"an answer this backend does not know ({type(exc).__name__}: {exc})") from None
        self._found(len(found.ports))
        return found

    def fit(self, want, notes):
        """SwOS finds edge ports by itself and has no BPDU guard: neither is a difference."""
        return want._replace(ports={i: p._replace(edge="auto", guard=False) for i, p in want.ports.items()},
                             priority=None)

    # --- PoE ----------------------------------------------------------------------------------------------------
    def poe_ports(self):
        return dict.fromkeys(self._poe, POE_8023AF | POE_8023AT)

    def poe_budget(self):
        return self.budget if self._poe else 0

    def poe_status(self):
        return self._poe

    def power_cycle(self, port):
        log.info("power-cycle port %d: not done, this backend is read-only", port)

    # --- never written --------------------------------------------------------------------------------------------
    def apply(self, system_cfg):
        result = super().apply(system_cfg)
        kv = dict(line.split("=", 1) for line in system_cfg.splitlines() if "=" in line)
        # Only ports the controller names: backend.poe_modes() takes silence for "auto".
        asked = backend.poe_modes(kv, [p for p in self._poe if f"switch.port.{p}.poe" in kv])
        differs = [f"port {p} {self._poe[p]['poe_mode']}, wanted {mode}" for p, mode in sorted(asked.items())
                   if mode != self._poe[p]["poe_mode"]]
        if differs and differs != self._poe_said:
            log.info("PoE: not sent, this backend is read-only: %s", "; ".join(differs))
        self._poe_said = differs
        return result

    def _reconcile(self, drift=False):
        super()._reconcile(drift)
        return True   # nothing is ever sent, whatever the comparison said

    def push(self, want, live):
        raise AssertionError("the full SwOS backend is read-only")
