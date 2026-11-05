"""
Sets up this computer for the DCA1000EVM - the network and the USB - checks it, and puts
everything back as it was. Windows, Linux and macOS.

    python -m tools.setup_dca1000 check      only look (default)
    python -m tools.setup_dca1000 setup      set up what is missing, then check
    python -m tools.setup_dca1000 revert     back to the settings from before the first setup
        [--adapter NAME]                     the wired adapter (enp3s0, en7, "Ethernet 2")

Which port: the one the DCA1000 answers on. Adapters with a gateway or an address of
another network carry the internet or a LAN - Wi-Fi, a cable, a dock, whatever people have
- and are never touched; the other wired ones with a link get the address in turn and are
asked for the DCA1000's FPGA version; the address stays only where it answers (and moves
there from a port this tool set up before). --adapter skips the search.

What it sets, the DCA1000 being 192.168.33.180 and this computer 192.168.33.30:

    LAN    the wired adapter to the DCA1000 - built in, or a USB / USB-C / Thunderbolt
           dongle or dock: 192.168.33.30 / 255.255.255.0, no gateway (so the other networks
           keep the default route); the firewall lets in UDP 4096 (config) and 4098 (data)
           from the DCA1000; the adapter's power saving (EEE) off; the receive buffers the
           kernel allows a socket large enough for the DCA1000's bursts
    USB    access to the DCA1000's FTDI (0451:FD03), the IWR6843AOPEVM's CP2105 (10C4:EA70)
           and the XDS110 (0451:BEF3): drivers on Windows, udev rules on Linux (no root,
           no autosuspend, ModemManager hands off), libusb on macOS

    Windows  runs tools/setup_dca1000.ps1 (which needs no Python; setup_dca1000.cmd starts it
             with a double-click)
    Linux    NetworkManager profile "DARTscope-DCA1000" (else 'ip addr', until the next
             boot), ufw or firewalld, sysctl net.core.rmem_max, ethtool, udev
    macOS    networksetup on the adapter's network service, the application firewall,
             sysctl kern.ipc.maxsockbuf (until the next boot)

Before it changes a setting the old value goes to the user's setup_dca1000_state.json
(acquisition.netsetup.state_file(); --state another) - only the
first time, so setting up twice still reverts to what was there before the first; revert
restores them and deletes the file. Root rights come from sudo, asked for when needed.

Authors: Daniel Barvik, Dan Hruby, and AI
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

HOST_IP = "192.168.33.30"
DCA_IP = "192.168.33.180"
PREFIX = 24
PORTS = (4096, 4098)
SUBNET = ipaddress.ip_network(f"{HOST_IP}/{PREFIX}", strict=False)

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
STATE_FILE: Path        # set in main(): --state, else acquisition.netsetup.state_file()
OLD_STATE_FILE = HERE / "setup_dca1000_state.json"      # where earlier versions kept it

NM_PROFILE = "DARTscope-DCA1000"
UDEV_RULES = Path("/etc/udev/rules.d/99-dartscope-dca1000.rules")
SYSCTL_CONF = Path("/etc/sysctl.d/99-dartscope-dca1000.conf")
LINUX_RMEM = 268435456        # 256 MiB: the receiver asks for 2 GiB, Linux caps it at rmem_max silently
MAC_MAXSOCKBUF = 134217728    # 128 MiB: macOS refuses larger requests, the receiver falls back to 64 MiB

USB_DEVICES = (
    # vid, pid, name, needed for the DCA1000 itself
    (0x0451, 0xFD03, "DCA1000EVM FTDI (AR-DevPack-EVM-012)", True),
    (0x10C4, 0xEA70, "IWR6843AOPEVM CP2105 (radar UART)", False),
    (0x0451, 0xBEF3, "XDS110 (ISK/ODS boards, cascade JTAG)", False),
)

UDEV_TEXT = """\
# DARTscope (tools/setup_dca1000.py): the DCA1000's FTDI (pyftdi over libusb) and the radar
# boards' UARTs - open without root, never autosuspended, left alone by ModemManager
SUBSYSTEM=="usb", ATTR{idVendor}=="0451", ATTR{idProduct}=="fd03", MODE="0666", ATTR{power/control}="on", ENV{ID_MM_DEVICE_IGNORE}="1"
SUBSYSTEM=="usb", ATTR{idVendor}=="0451", ATTR{idProduct}=="bef3", MODE="0666", ATTR{power/control}="on", ENV{ID_MM_DEVICE_IGNORE}="1"
SUBSYSTEM=="usb", ATTR{idVendor}=="10c4", ATTR{idProduct}=="ea70", MODE="0666", ATTR{power/control}="on", ENV{ID_MM_DEVICE_IGNORE}="1"
SUBSYSTEM=="tty", ATTRS{idVendor}=="0451", ATTRS{idProduct}=="fd03", MODE="0666", ENV{ID_MM_DEVICE_IGNORE}="1"
SUBSYSTEM=="tty", ATTRS{idVendor}=="0451", ATTRS{idProduct}=="bef3", MODE="0666", ENV{ID_MM_DEVICE_IGNORE}="1"
SUBSYSTEM=="tty", ATTRS{idVendor}=="10c4", ATTRS{idProduct}=="ea70", MODE="0666", ENV{ID_MM_DEVICE_IGNORE}="1"
"""


# --- output ----------------------------------------------------------------------------------

class Report:
    COLORS = {"OK": "32", "SET": "36", "WARN": "33", "FAIL": "31", "..": "0"}

    def __init__(self):
        self.problems: list[str] = []
        self.tty = sys.stdout.isatty()

    def _line(self, tag, msg):
        t = f"{tag:<5}"
        if self.tty:
            t = f"\033[{self.COLORS[tag]}m{t}\033[0m"
        print(f"  {t} {msg}")

    def ok(self, m): self._line("OK", m)
    def info(self, m): self._line("..", m)
    def done(self, m): self._line("SET", m)
    def warn(self, m): self._line("WARN", m)

    def fail(self, m):
        self._line("FAIL", m)
        self.problems.append(m)

    @staticmethod
    def section(title):
        print(f"\n== {title}")


R = Report()


# --- running commands ------------------------------------------------------------------------

def which(cmd: str) -> str | None:
    return shutil.which(cmd) or next((p for p in (f"/usr/sbin/{cmd}", f"/sbin/{cmd}",
                                                  f"/usr/libexec/ApplicationFirewall/{cmd}")
                                      if os.access(p, os.X_OK)), None)


def run(cmd: list[str], root: bool = False, check: bool = False, input: str | None = None) -> subprocess.CompletedProcess:
    """A command's result with its output as text; root=True goes through sudo when not root."""
    if root and os.geteuid() != 0:
        cmd = ["sudo"] + cmd
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, input=input, timeout=120)
    except (OSError, subprocess.SubprocessError) as e:
        p = subprocess.CompletedProcess(cmd, 127, "", str(e))
    if check and p.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd)}: {(p.stderr or p.stdout).strip()}")
    return p


def out(cmd: list[str]) -> str:
    return run(cmd).stdout


def write_root(path: Path, text: str):
    run(["tee", str(path)], root=True, check=True, input=text)


def remove_root(path: Path):
    run(["rm", "-f", str(path)], root=True, check=True)


# --- the state -------------------------------------------------------------------------------

class State:
    """Old values, kept from the first setup until a revert."""

    def __init__(self, os_name: str, dry: bool):
        self.os = os_name
        self.dry = dry
        self.data: dict = {}
        if STATE_FILE.exists():
            try:
                d = json.loads(STATE_FILE.read_text(encoding="utf-8-sig"))
                if d.get("os") == os_name:
                    self.data = d
            except (OSError, ValueError):
                pass

    def remember(self, key: str, value):
        if self.dry or key in self.data:
            return
        if not self.data:
            self.data = {"os": self.os, "created": time.strftime("%Y-%m-%dT%H:%M:%S")}
        self.data[key] = value
        STATE_FILE.write_text(json.dumps(self.data, indent=2), encoding="utf-8")

    def items(self, prefix: str = ""):
        return [(k, v) for k, v in self.data.items() if k.startswith(prefix) and k not in ("os", "created")]

    def forget(self, key: str):
        if self.data.pop(key, None) is not None:
            STATE_FILE.write_text(json.dumps(self.data, indent=2), encoding="utf-8")

    def clear(self):
        STATE_FILE.unlink(missing_ok=True)


# --- finding the DCA1000's port --------------------------------------------------------------

def probe_dca(tries: int = 3, timeout_s: float = 1.0):
    """READ_FPGA_VERSION from HOST_IP:4096, where the DCA1000 answers. The FPGA version,
    "busy" when another program (DARTscope's Measure tab) holds the port, None without answer."""
    import errno
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        try:
            s.bind((HOST_IP, PORTS[0]))
        except OSError as e:
            return "busy" if e.errno in (errno.EADDRINUSE, errno.EACCES) else None
        s.settimeout(timeout_s)
        for _ in range(tries):
            try:
                s.sendto(bytes.fromhex("5aa50e000000aaee"), (DCA_IP, PORTS[0]))
                data, _ = s.recvfrom(64)
            except OSError:
                continue
            if len(data) >= 8 and data[:3] == b"\x5a\xa5\x0e":
                st = data[4] | data[5] << 8
                return f"{st & 0x7F}.{(st >> 7) & 0x7F}"
        return None
    finally:
        s.close()


class Platform:
    """The common part of Linux and macOS: which wired port the DCA1000 is on.

    A candidate is wired, has a link and is on no other network (no gateway, no address but
    ours or a link-local one) - whatever carries the internet stays untouched. Setting up gives
    each candidate the address in turn, asks the DCA1000, and keeps it only where it answers.
    The subclass gives: wired(), label(i), up(i), other_network(i), has_host_ip(i),
    apply_ip(i), undo_ip(i), key(i)."""

    dry: bool
    st: "State"

    def find(self, wired: list):
        if not wired:
            R.fail("no wired Ethernet adapter found - plug in the Ethernet port or USB dongle the DCA1000 is wired to")
            return None
        for w in wired:
            if self.up(w) and self.other_network(w):
                R.info(f"{self.label(w)}: on another network (internet / LAN) - left alone")
        free = [w for w in wired if not self.other_network(w)]
        cands = sorted((w for w in free if self.up(w)), key=lambda w: not self.has_host_ip(w))
        if not cands:
            if len(free) == 1:
                R.warn(f"no wired port has a link - {self.label(free[0])} is the only one free, "
                       "set up for when the DCA1000 is on")
                return free[0]
            R.fail("no wired port has a link to the DCA1000 - the cable, the DCA1000's 5 V and its power switch")
            return None
        asked = False
        for c in cands:
            had = self.has_host_ip(c)
            if not had:
                if self.dry:
                    continue
                self.move_from_others(c)        # one port with the address at a time: the route
                try:
                    self.apply_ip(c)
                except Exception as e:
                    R.fail(f"{self.label(c)}: address not set: {e}")
                    continue
            asked = True
            v = probe_dca()
            if v == "busy":
                R.warn(f"UDP {PORTS[0]} is held by another program (DARTscope's Measure tab?) - "
                       "cannot ask the DCA1000; close it and run this again")
                if len(cands) == 1:
                    return c
                if not had:
                    self.undo_ip(c)
                return None
            if v:
                R.ok(f"the DCA1000 answers on {self.label(c)}, FPGA {v}")
                return c
            R.info(f"{self.label(c)}: no answer from the DCA1000 behind it")
            if not had and len(cands) > 1:
                self.undo_ip(c)
        if len(cands) == 1:
            if asked:
                R.warn(f"the DCA1000 does not answer, {self.label(cands[0])} is the only free wired port with a "
                       "link - taken (5 V, power switch, SW1/SW2 as for mmWave Studio?)")
            else:
                R.info(f"{self.label(cands[0])} is the only free wired port with a link - most likely the "
                       "DCA1000's ('setup' asks it)")
            return cands[0]
        names = ", ".join(self.label(c) for c in cands)
        if not asked:
            R.fail(f"more than one free wired port with a link ({names}) - 'setup' asks the DCA1000 on each")
        else:
            R.fail(f"the DCA1000 answered on none of {names} - power it, check its switches, or choose with --adapter")
        return None

    def move_from_others(self, chosen):
        """Another port this tool gave the address before gets its old settings back."""
        if self.dry:
            return
        for key, _ in self.st.items():
            other = self.from_key(key)
            if other is not None and self.key(other) != self.key(chosen) and self.has_host_ip(other):
                self.undo_ip(other)
                R.info(f"the address moved from {self.label(other)} to {self.label(chosen)}")


# --- shared checks ---------------------------------------------------------------------------

def check_conflicts(iface: str, addresses: dict[str, list[str]]):
    """Another interface in 192.168.33.0/24 would take the DCA1000's traffic."""
    for name, addrs in addresses.items():
        if name == iface:
            continue
        for a in addrs:
            try:
                if ipaddress.ip_address(a.split("/")[0]) in SUBNET:
                    R.fail(f"{name} also has {a} in {SUBNET} - the DCA1000 traffic may leave through it; "
                           "disconnect that network or change its address")
            except ValueError:
                pass


def check_python_usb():
    """pyftdi / pyserial / libusb - what DARTscope drives the radar with off Windows."""
    missing = [m for m in ("pyftdi", "serial", "usb") if not _importable(m)]
    if missing:
        names = {"serial": "pyserial", "usb": "pyusb"}
        R.fail("Python packages missing: " + " ".join(names.get(m, m) for m in missing) +
               f" - pip install pyftdi pyserial  (for {sys.executable})")
        return
    sys.path.insert(0, str(REPO))
    try:
        from acquisition.mmwavelink import LinkError, usb_backend
        usb_backend()
        R.ok("pyftdi, pyserial and libusb found")
    except LinkError as e:
        R.fail(str(e))
    except Exception as e:
        R.warn(f"libusb not checked: {e}")


def _importable(mod: str) -> bool:
    import importlib.util
    return importlib.util.find_spec(mod) is not None


def check_ports():
    sys.path.insert(0, str(REPO))
    try:
        from acquisition.ports import detect
        det = detect()
    except Exception as e:
        R.info(f"serial ports not listed ({e})")
        return
    R.info(det.summary())
    for n in det.notes:
        R.info(n)


def check_programs():
    R.section("Programs")
    sys.path.insert(0, str(REPO))
    try:
        from acquisition.ports import process_running
        busy = [p for p in ("mmWaveStudio", "DCA1000EVM_CLI_Record", "DCA1000EVM_CLI_Control") if process_running(p)]
    except Exception:
        busy = []
    if busy:
        R.warn(f"running: {', '.join(busy)} - it holds the DCA1000's USB / UDP ports; close it before recording")
    else:
        R.ok("mmWave Studio and the DCA1000 CLI are not running")


def check_dca():
    R.section("DCA1000 (python -m acquisition check)")
    p = subprocess.run([sys.executable, "-m", "acquisition", "check"], cwd=REPO, capture_output=True, text=True)
    for line in (p.stdout + p.stderr).splitlines():
        print(f"  {line}")
    if p.returncode != 0:
        R.problems.append("python -m acquisition check reported a FAIL")


# --- Linux -----------------------------------------------------------------------------------

class Linux(Platform):
    name = "linux"

    def __init__(self, args, state: State):
        self.a = args
        self.st = state
        self.dry = args.cmd == "check"

    # the wired interfaces
    @staticmethod
    def _sys(iface: str, f: str) -> str:
        try:
            return Path(f"/sys/class/net/{iface}/{f}").read_text().strip()
        except OSError:
            return ""

    def wired(self) -> list[str]:
        out_ = []
        for n in sorted(os.listdir("/sys/class/net")):
            base = Path(f"/sys/class/net/{n}")
            if n == "lo" or not (base / "device").exists():       # virtual: bridges, docker, vpn
                continue
            if (base / "wireless").exists() or (base / "phy80211").exists() or self._sys(n, "type") != "1":
                continue
            out_.append(n)
        return out_

    def bus(self, iface: str) -> str:
        p = os.path.realpath(f"/sys/class/net/{iface}/device")
        return "USB" if "/usb" in p else "PCI" if "/pci" in p else "?"

    def link(self, iface: str) -> tuple[bool, str]:
        up = self._sys(iface, "carrier") == "1"
        speed = self._sys(iface, "speed")
        return up, (f"{speed} Mb/s" if speed and not speed.startswith("-") else "")

    @staticmethod
    def addresses() -> dict[str, list[str]]:
        try:
            data = json.loads(out(["ip", "-j", "-4", "addr", "show"]) or "[]")
        except ValueError:
            return {}
        return {i["ifname"]: [f"{a['local']}/{a['prefixlen']}" for a in i.get("addr_info", [])] for i in data}

    # what Platform.find needs
    def label(self, i: str) -> str:
        return f"{i} ({self.bus(i)})"

    def up(self, i: str) -> bool:
        return self.link(i)[0]

    def has_host_ip(self, i: str) -> bool:
        return f"{HOST_IP}/{PREFIX}" in self.addresses().get(i, [])

    def other_network(self, i: str) -> bool:
        if self._default_route(i):
            return True
        return any(not a.startswith(("169.254.", HOST_IP + "/")) for a in self.addresses().get(i, []))

    @staticmethod
    def key(i: str) -> str:
        return i

    @staticmethod
    def from_key(key: str) -> str | None:
        m = re.match(r"^(nm|ip):(.+)$", key)
        return m.group(2) if m else None

    @staticmethod
    def profile(i: str) -> str:
        return f"{NM_PROFILE}-{i}"

    def apply_ip(self, i: str):
        if self.nm_manages(i):
            prof = self.profile(i)
            prev = out(["nmcli", "-g", "GENERAL.CONNECTION", "device", "show", i]).strip()
            exists = run(["nmcli", "-t", "connection", "show", prof]).returncode == 0
            self.st.remember(f"nm:{i}", {"device": i, "profile": prof, "previous": prev if prev != prof else "",
                                         "existed": exists})
            settings = ["ipv4.method", "manual", "ipv4.addresses", f"{HOST_IP}/{PREFIX}", "ipv4.gateway", "",
                        "ipv4.never-default", "yes", "ipv6.method", "ignore", "connection.autoconnect", "yes",
                        "connection.autoconnect-priority", "100", "connection.interface-name", i]
            if exists:
                run(["nmcli", "connection", "modify", prof] + settings, root=True, check=True)
            else:
                run(["nmcli", "connection", "add", "type", "ethernet", "con-name", prof, "ifname", i] + settings,
                    root=True, check=True)
            run(["nmcli", "connection", "up", prof], root=True)
        else:
            self.st.remember(f"ip:{i}", {"device": i})
            run(["ip", "addr", "add", f"{HOST_IP}/{PREFIX}", "dev", i], root=True, check=True)
            run(["ip", "link", "set", i, "up"], root=True)
        for _ in range(20):                         # until the address is there to bind to
            if self.has_host_ip(i):
                break
            time.sleep(0.25)

    def undo_ip(self, i: str):
        for key in (f"nm:{i}", f"ip:{i}"):
            v = self.st.data.get(key)
            if v is not None:
                self._restore(key, v)
                self.st.forget(key)

    def _restore(self, key: str, v: dict):
        if key.startswith("nm"):
            prof = v.get("profile", NM_PROFILE)
            if not v["existed"]:
                run(["nmcli", "connection", "delete", prof], root=True)
                R.done(f"NetworkManager profile {prof} deleted")
            if v["previous"]:
                run(["nmcli", "connection", "up", v["previous"]], root=True)
                R.done(f"{v['device']}: profile {v['previous']} again")
        else:
            run(["ip", "addr", "del", f"{HOST_IP}/{PREFIX}", "dev", v["device"]], root=True)
            R.done(f"{v['device']}: {HOST_IP} removed")

    def nm_manages(self, iface: str) -> bool:
        if not which("nmcli"):
            return False
        for line in out(["nmcli", "-t", "-f", "DEVICE,STATE", "device"]).splitlines():
            dev, _, state = line.partition(":")
            if dev == iface:
                return "unmanaged" not in state
        return False

    def lan(self):
        R.section("LAN")
        self.firewall()                 # first: the DCA1000's answer to the probe has to get in
        if self.a.adapter:
            iface = self.a.adapter
        else:
            iface = self.find(self.wired())
        if not iface:
            return
        up, speed = self.link(iface)
        bus = self.bus(iface)
        R.info(f"adapter: {iface}, {bus}, {'link ' + speed if up else 'no link'}")
        if bus == "USB":
            R.info("a USB adapter: the profile is tied to its interface name - after another dongle run this again")
        if not up:
            R.warn("no link - the cable, the DCA1000's 5 V and its power switch (the address is set anyway)")
        elif speed and speed != "1000 Mb/s" and not speed.startswith(("2500", "5000", "10000")):
            R.warn(f"link at {speed} - the DCA1000 needs 1 Gbps" +
                   (" (a USB 2.0 socket or hub caps a dongle at 100 Mbps)" if bus == "USB" else ""))
        mine = self.addresses().get(iface, [])
        nm = self.nm_manages(iface)
        if f"{HOST_IP}/{PREFIX}" in mine and not self._default_route(iface):
            R.ok(f"{HOST_IP}/{PREFIX}, no gateway" + (f" (profile {self.profile(iface)})" if nm else ""))
        elif self.dry:
            R.fail(f"address is {', '.join(mine) or 'none'} - needs {HOST_IP}/{PREFIX}")
        else:
            try:
                self.apply_ip(iface)
                R.done(f"{iface}: {HOST_IP}/{PREFIX}, no gateway" +
                       (f" (NetworkManager profile {self.profile(iface)})" if nm else
                        " - until the next boot (no NetworkManager here: for good, add it to netplan / "
                        "systemd-networkd / ifupdown)"))
            except Exception as e:
                R.fail(f"{iface}: address not set: {e}")
        self.move_from_others(iface)
        check_conflicts(iface, self.addresses())
        self.ethtool(iface)
        self.rmem()

    @staticmethod
    def _default_route(iface: str) -> bool:
        return f"dev {iface}" in out(["ip", "-4", "route", "show", "default"])

    def ethtool(self, iface: str):
        if not which("ethtool"):
            R.info("ethtool not installed - EEE and ring buffers not checked")
            return
        eee = out(["ethtool", "--show-eee", iface])
        if re.search(r"EEE status:\s*enabled", eee):
            if self.dry:
                R.warn("Energy Efficient Ethernet on (drops packets on some adapters)")
            elif run(["ethtool", "--set-eee", iface, "eee", "off"], root=True).returncode == 0:
                self.st.remember(f"eee:{iface}", "on")
                R.done("Energy Efficient Ethernet off (until the next boot)")
        ring = out(["ethtool", "-g", iface])
        m = re.search(r"Pre-set maximums:.*?RX:\s*(\d+).*?Current hardware settings:.*?RX:\s*(\d+)", ring, re.S)
        if m:
            top, cur = int(m.group(1)), int(m.group(2))
            if cur >= top:
                R.ok(f"RX ring: {cur}")
            elif self.dry:
                R.warn(f"RX ring {cur} of {top} (more is fewer lost packets)")
            elif run(["ethtool", "-G", iface, "rx", str(top)], root=True).returncode == 0:
                self.st.remember(f"ring:{iface}", cur)
                R.done(f"RX ring {cur} -> {top} (until the next boot)")

    def firewall(self):
        if which("ufw"):
            # ufw tells its status only to root; a check does not ask for the password
            p = run(["ufw", "status"], root=True) if not self.dry or os.geteuid() == 0 else run(["sudo", "-n", "ufw", "status"])
            if p.returncode != 0:
                R.warn("ufw is installed, its status needs root - not checked (run 'setup', or the check with sudo)")
                return
            status = p.stdout
            if re.search(r"Status:\s*active", status):
                rule = ["from", DCA_IP, "to", "any", "port", ",".join(map(str, PORTS)), "proto", "udp"]
                if DCA_IP in status and all(str(p) in status for p in PORTS):
                    R.ok("ufw: UDP from the DCA1000 allowed")
                elif self.dry:
                    R.fail("ufw is active and does not allow UDP 4096 / 4098 from the DCA1000")
                else:
                    run(["ufw", "allow"] + rule, root=True, check=True)
                    self.st.remember("ufw", rule)
                    R.done(f"ufw: UDP {', '.join(map(str, PORTS))} from {DCA_IP} allowed")
                return
        if which("firewall-cmd") and out(["firewall-cmd", "--state"]).strip() == "running":
            have = run(["firewall-cmd", "--zone=trusted", f"--query-source={DCA_IP}"]).returncode == 0
            if have:
                R.ok("firewalld: the DCA1000 is in the trusted zone")
            elif self.dry:
                R.fail("firewalld runs and the DCA1000 is not in the trusted zone")
            else:
                run(["firewall-cmd", "--permanent", "--zone=trusted", f"--add-source={DCA_IP}"], root=True, check=True)
                run(["firewall-cmd", "--reload"], root=True)
                self.st.remember("firewalld", DCA_IP)
                R.done(f"firewalld: {DCA_IP} in the trusted zone")
            return
        R.ok("no ufw / firewalld active (a hand-made nftables / iptables set must let UDP 4096, 4098 in)")

    def rmem(self):
        cur = int(out(["sysctl", "-n", "net.core.rmem_max"]).strip() or 0)
        if cur >= LINUX_RMEM:
            R.ok(f"net.core.rmem_max {cur}")
        elif self.dry:
            R.warn(f"net.core.rmem_max {cur} - a socket gets at most that, too little for the DCA1000's bursts")
        else:
            self.st.remember("rmem_max", {"value": cur, "conf": SYSCTL_CONF.exists()})
            write_root(SYSCTL_CONF, f"# DARTscope: room for the DCA1000's UDP bursts\nnet.core.rmem_max = {LINUX_RMEM}\n")
            run(["sysctl", "-w", f"net.core.rmem_max={LINUX_RMEM}"], root=True, check=True)
            R.done(f"net.core.rmem_max {cur} -> {LINUX_RMEM} ({SYSCTL_CONF})")

    # USB
    @staticmethod
    def usb_present() -> set[tuple[int, int]]:
        found = set()
        for d in Path("/sys/bus/usb/devices").glob("*"):
            try:
                found.add((int((d / "idVendor").read_text(), 16), int((d / "idProduct").read_text(), 16)))
            except (OSError, ValueError):
                pass
        return found

    def usb(self):
        R.section("USB")
        present = self.usb_present()
        for vid, pid, name, _ in USB_DEVICES:
            R.info(f"{name}: {'plugged in' if (vid, pid) in present else 'not plugged in'}")
        cur = UDEV_RULES.read_text() if UDEV_RULES.exists() else None
        if cur == UDEV_TEXT:
            R.ok(f"udev rules {UDEV_RULES}")
        elif self.dry:
            R.fail(f"no udev rules for the DCA1000 / radar USB ({UDEV_RULES}) - only root could open them")
        else:
            self.st.remember("udev", cur)
            write_root(UDEV_RULES, UDEV_TEXT)
            run(["udevadm", "control", "--reload-rules"], root=True)
            run(["udevadm", "trigger", "--subsystem-match=usb", "--subsystem-match=tty"], root=True)
            R.done(f"udev rules {UDEV_RULES} (replug the boards once)")
        if which("systemctl") and out(["systemctl", "is-active", "brltty"]).strip() == "active":
            R.warn("brltty runs - it grabs USB serial adapters on some distributions (sudo apt remove brltty)")
        check_python_usb()
        check_ports()

    def revert(self):
        for key, v in reversed(self.st.items()):
            try:
                if re.match(r"^(nm|ip)(:|$)", key):
                    self._restore(key, v)
                elif key.startswith("eee:"):
                    run(["ethtool", "--set-eee", key[4:], "eee", "on"], root=True)
                    R.done(f"{key[4:]}: Energy Efficient Ethernet on again")
                elif key.startswith("ring:"):
                    run(["ethtool", "-G", key[5:], "rx", str(v)], root=True)
                    R.done(f"{key[5:]}: RX ring {v} again")
                elif key == "ufw":
                    run(["ufw", "delete", "allow"] + v, root=True, check=True)
                    R.done("ufw rule removed")
                elif key == "firewalld":
                    run(["firewall-cmd", "--permanent", "--zone=trusted", f"--remove-source={v}"], root=True, check=True)
                    run(["firewall-cmd", "--reload"], root=True)
                    R.done(f"firewalld: {v} out of the trusted zone")
                elif key == "rmem_max":
                    if not v["conf"]:
                        remove_root(SYSCTL_CONF)
                    run(["sysctl", "-w", f"net.core.rmem_max={v['value']}"], root=True, check=True)
                    R.done(f"net.core.rmem_max {v['value']} again")
                elif key == "udev":
                    if v is None:
                        remove_root(UDEV_RULES)
                    else:
                        write_root(UDEV_RULES, v)
                    run(["udevadm", "control", "--reload-rules"], root=True)
                    R.done(f"udev rules {UDEV_RULES} as before")
            except Exception as e:
                R.fail(f"{key} not reverted: {e}")


# --- macOS -----------------------------------------------------------------------------------

class Mac(Platform):
    name = "macos"
    NOT_WIRED = re.compile(r"Wi-?Fi|AirPort|Bluetooth|Thunderbolt Bridge|iPhone|iPad|VPN|FireWire|Modem", re.I)
    FW = "/usr/libexec/ApplicationFirewall/socketfilterfw"

    def __init__(self, args, state: State):
        self.a = args
        self.st = state
        self.dry = args.cmd == "check"

    @staticmethod
    def services() -> list[dict]:
        """Network services with their hardware port and device: [{service, port, device, enabled}]."""
        text = out(["networksetup", "-listnetworkserviceorder"])
        found = []
        for m in re.finditer(r"^\((\d+|\*)\)\s*(.+?)\s*\n\(Hardware Port:\s*(.*?),\s*Device:\s*(\S*)\)", text, re.M):
            found.append({"service": m.group(2).lstrip("*").strip(), "port": m.group(3), "device": m.group(4),
                          "enabled": m.group(1) != "*"})
        return found

    def wired(self) -> list[dict]:
        return [s for s in self.services() if s["device"].startswith("en") and not self.NOT_WIRED.search(s["port"])
                and "ether" in out(["ifconfig", s["device"]])]

    @staticmethod
    def link(dev: str) -> tuple[bool, str]:
        t = out(["ifconfig", dev])
        m = re.search(r"media:.*?\((.*?)\)", t)
        return "status: active" in t, (m.group(1) if m else "")

    @staticmethod
    def addresses() -> dict[str, list[str]]:
        found: dict[str, list[str]] = {}
        dev = None
        for line in out(["ifconfig"]).splitlines():
            m = re.match(r"^(\S+):", line)
            if m:
                dev = m.group(1)
            m = re.search(r"inet (\d+\.\d+\.\d+\.\d+) netmask (0x[0-9a-f]+)", line)
            if m and dev:
                found.setdefault(dev, []).append(f"{m.group(1)}/{bin(int(m.group(2), 16)).count('1')}")
        return found

    # what Platform.find needs
    @staticmethod
    def label(s: dict) -> str:
        return f"{s['service']} ({s['device']})"

    def up(self, s: dict) -> bool:
        return self.link(s["device"])[0]

    def has_host_ip(self, s: dict) -> bool:
        return f"{HOST_IP}/{PREFIX}" in self.addresses().get(s["device"], [])

    def other_network(self, s: dict) -> bool:
        info = self.getinfo(s["service"])
        if info["router"] and info["router"] != HOST_IP:
            return True
        return any(not a.startswith(("169.254.", HOST_IP + "/")) for a in self.addresses().get(s["device"], []))

    @staticmethod
    def key(s: dict) -> str:
        return s["device"]

    def from_key(self, key: str) -> dict | None:
        m = re.match(r"^service:(.+)$", key)
        if not m:
            return None
        return next((s for s in self.services() if s["device"] == m.group(1)), None)

    def apply_ip(self, s: dict):
        self.st.remember(f"service:{s['device']}", {"service": s["service"], **self.getinfo(s["service"])})
        r = run(["networksetup", "-setmanual", s["service"], HOST_IP, "255.255.255.0"], root=True)
        if r.returncode != 0 or "Error" in r.stdout:
            run(["networksetup", "-setmanual", s["service"], HOST_IP, "255.255.255.0", ""], root=True, check=True)
        for _ in range(20):
            if self.has_host_ip(s):
                break
            time.sleep(0.25)

    def undo_ip(self, s: dict):
        key = f"service:{s['device']}"
        v = self.st.data.get(key)
        if v is not None:
            self._restore(v)
            self.st.forget(key)

    @staticmethod
    def _restore(v: dict):
        if v["dhcp"] or not v["ip"]:
            run(["networksetup", "-setdhcp", v["service"]], root=True, check=True)
            R.done(f"{v['service']}: DHCP again")
        else:
            args = [v["ip"], v["mask"]] + ([v["router"]] if v["router"] else [])
            run(["networksetup", "-setmanual", v["service"]] + args, root=True, check=True)
            R.done(f"{v['service']}: manual {v['ip']} again")

    def pick(self) -> dict | None:
        if self.a.adapter:
            hit = [s for s in self.services() if self.a.adapter in (s["service"], s["device"], s["port"])]
            if not hit:
                raise SystemExit(f"no network service or device '{self.a.adapter}' (networksetup -listallhardwareports)")
            return hit[0]
        return self.find(self.wired())

    @staticmethod
    def getinfo(service: str) -> dict:
        t = out(["networksetup", "-getinfo", service])
        def g(k):
            m = re.search(rf"^{k}:\s*(.*)$", t, re.M)
            v = m.group(1).strip() if m else ""
            return "" if v in ("(null)", "none") else v
        return {"dhcp": "DHCP Configuration" in t, "manual": "Manual Configuration" in t,
                "ip": g("IP address"), "mask": g("Subnet mask"), "router": g("Router")}

    def lan(self):
        R.section("LAN")
        self.firewall()                 # first: the DCA1000's answer to the probe has to get in
        s = self.pick()
        if not s:
            return
        svc, dev = s["service"], s["device"]
        up, media = self.link(dev)
        usb = bool(re.search(r"USB|Thunderbolt|Dock|AX88|RTL", s["port"], re.I))
        R.info(f"adapter: {svc} ({dev}, {s['port']}), {'link ' + media if up else 'no link'}")
        if usb:
            R.info("a USB / Thunderbolt adapter: the setting belongs to its network service - after another dongle run this again")
        if not s["enabled"]:
            R.fail(f"the network service {svc} is switched off (System Settings > Network)")
        if not up:
            R.warn("no link - the cable, the DCA1000's 5 V and its power switch (the address is set anyway)")
        elif media and "1000base" not in media and "2500" not in media and "10Gbase" not in media:
            R.warn(f"link at {media} - the DCA1000 needs 1 Gbps" + (" (a USB 2.0 socket or hub?)" if usb else ""))
        info = self.getinfo(svc)
        if info["manual"] and info["ip"] == HOST_IP and info["mask"] == "255.255.255.0" and info["router"] in ("", HOST_IP):
            R.ok(f"{HOST_IP} / 255.255.255.0, manual, no router")
        elif self.dry:
            R.fail(f"{svc} is {'DHCP' if info['dhcp'] else 'manual'} {info['ip'] or 'without address'} - needs {HOST_IP} / 255.255.255.0")
        else:
            try:
                self.apply_ip(s)
                R.done(f"{svc}: {HOST_IP} / 255.255.255.0, no router")
            except Exception as e:
                R.fail(f"{svc}: address not set: {e}")
        self.move_from_others(s)
        check_conflicts(dev, self.addresses())
        self.sockbuf()

    def firewall(self):
        if not os.access(self.FW, os.X_OK):
            return
        if "enabled" not in out([self.FW, "--getglobalstate"]).lower():
            R.ok("application firewall off")
            return
        if "enabled" in out([self.FW, "--getblockall"]).lower():
            R.fail("the firewall blocks all incoming connections - System Settings > Network > Firewall > Options")
        apps = out([self.FW, "--listapps"])
        exe = os.path.realpath(sys.executable)
        if exe in apps and "Allow incoming" in apps.split(exe, 1)[1][:200]:
            R.ok(f"application firewall lets {exe} in")
        elif self.dry:
            R.warn(f"application firewall on - {exe} not allowed yet (macOS asks at the first recording)")
        else:
            self.st.remember("fwapp", {"path": exe, "listed": exe in apps})
            run([self.FW, "--add", exe], root=True)
            run([self.FW, "--unblockapp", exe], root=True, check=True)
            R.done(f"application firewall lets {exe} in")

    def sockbuf(self):
        cur = int(out(["sysctl", "-n", "kern.ipc.maxsockbuf"]).strip() or 0)
        if cur >= MAC_MAXSOCKBUF:
            R.ok(f"kern.ipc.maxsockbuf {cur}")
        elif self.dry:
            R.warn(f"kern.ipc.maxsockbuf {cur} - the receiver gets the default buffer and may lose bursts")
        else:
            self.st.remember("maxsockbuf", cur)
            run(["sysctl", "-w", f"kern.ipc.maxsockbuf={MAC_MAXSOCKBUF}"], root=True, check=True)
            R.done(f"kern.ipc.maxsockbuf {cur} -> {MAC_MAXSOCKBUF} (until the next boot: run setup again after one)")

    def usb(self):
        R.section("USB")
        tree = out(["ioreg", "-p", "IOUSB", "-l", "-w0"])
        ids = set()
        for block in tree.split("+-o ")[1:]:
            v = re.search(r'"idVendor" = (\d+)', block)
            p = re.search(r'"idProduct" = (\d+)', block)
            if v and p:
                ids.add((int(v.group(1)), int(p.group(1))))
        for vid, pid, name, _ in USB_DEVICES:
            R.info(f"{name}: {'plugged in' if (vid, pid) in ids else 'not plugged in'}")
        check_python_usb()
        check_ports()

    def revert(self):
        for key, v in reversed(self.st.items()):
            try:
                if re.match(r"^service(:|$)", key):
                    self._restore(v)
                elif key == "fwapp":
                    run([self.FW, "--remove" if not v["listed"] else "--blockapp", v["path"]], root=True)
                    R.done(f"application firewall: {v['path']} as before")
                elif key == "maxsockbuf":
                    run(["sysctl", "-w", f"kern.ipc.maxsockbuf={v}"], root=True, check=True)
                    R.done(f"kern.ipc.maxsockbuf {v} again")
            except Exception as e:
                R.fail(f"{key} not reverted: {e}")


# --- common ----------------------------------------------------------------------------------

def windows(args) -> int:
    ps1 = HERE / "setup_dca1000.ps1"
    cmd = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ps1)]
    if args.cmd == "check":
        cmd.append("-CheckOnly")
    elif args.cmd == "revert":
        cmd.append("-Revert")
    if args.adapter:
        cmd += ["-Adapter", args.adapter]
    cmd += ["-StateFile", str(STATE_FILE)]
    return subprocess.call(cmd)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="python -m tools.setup_dca1000", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("cmd", nargs="?", default="check", choices=("check", "setup", "revert"))
    p.add_argument("--adapter", help="the wired adapter: enp3s0 / enx00e04c... (Linux), en7 or the service name (macOS)")
    p.add_argument("--state", help="the file with the old values (default: the user's DARTscope folder)")
    args = p.parse_args(argv)

    global STATE_FILE
    sys.path.insert(0, str(REPO))
    from acquisition.netsetup import state_file
    STATE_FILE = Path(args.state) if args.state else state_file()
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    if OLD_STATE_FILE.exists() and not STATE_FILE.exists():
        shutil.move(str(OLD_STATE_FILE), str(STATE_FILE))

    if sys.platform.startswith("win"):
        return windows(args)
    os_name = "macos" if sys.platform == "darwin" else "linux"
    st = State(os_name, dry=args.cmd == "check")
    sysimpl = Mac(args, st) if os_name == "macos" else Linux(args, st)
    print(f"DARTscope - DCA1000 set-up ({args.cmd}, {os_name})")

    if args.cmd == "revert":
        R.section("Revert")
        if not st.data:
            R.info(f"nothing to revert ({STATE_FILE.name} does not exist - nothing was set up, or it was reverted)")
            return 0
        R.info(f"back to the settings from before {st.data.get('created')}")
        sysimpl.revert()
        if R.problems:
            R.warn(f"{STATE_FILE} kept - revert again once the cause is fixed")
            return 1
        st.clear()
        return 0

    if args.cmd == "setup" and os.geteuid() != 0:
        print("Root rights are needed for the network settings - sudo asks for the password once.")
        run(["sudo", "-v"], check=False)
    sysimpl.lan()
    sysimpl.usb()
    check_programs()
    check_dca()

    R.section("Result")
    if not R.problems:
        print("  Everything is ready for the DCA1000.")
        return 0
    for m in R.problems:
        print(f"  - {m}")
    if args.cmd == "check":
        print("  'setup' sets up what can be set up.")
    print("  'revert' puts back what setup changed.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
