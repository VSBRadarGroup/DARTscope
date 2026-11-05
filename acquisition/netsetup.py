"""
acquisition/netsetup.py

Configure devices - tools/setup_dca1000 from the Measure tabs (single-chip and cascade):

    network_status()        does this PC reach the DCA1000 from 192.168.33.30? (no packet
                            is sent - the route the OS would take)
    run_configure()         the set-up with administrator rights: UAC on Windows (the
                            PowerShell script, also from DARTscope.exe), pkexec on Linux,
                            the password dialog on macOS; its output and exit code
    ConfigureDevices        the "Configure devices" button, in a frame that turns red while
                            network_status() finds the wrong address

The old values the set-up replaces are kept in state_file(), in the user's own folder:
DARTscope.exe unpacks its tools into a temporary folder, and the elevated process is
given the path so it writes to the same user's file.

Authors: Daniel Barvik, Dan Hruby, and AI
"""
from __future__ import annotations

import os
import shlex
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path

from .dca1000 import local_ip_towards

HOST_IP = "192.168.33.30"
DCA_IP = "192.168.33.180"
ROOT = Path(__file__).resolve().parents[1]          # the repository, or DARTscope.exe's bundle
PS1 = ROOT / "tools" / "setup_dca1000.ps1"
IS_WIN = sys.platform.startswith("win")


def state_file() -> Path:
    """Where the set-up keeps the old values until a revert."""
    if IS_WIN:
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "DARTscope"
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support" / "DARTscope"
    else:
        base = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "dartscope"
    return base / "setup_dca1000_state.json"


def last_adapter_file() -> Path:
    return state_file().with_name("dca1000_last_adapter.json")


def adapter_mac(ip: str) -> str | None:
    """The hardware address (aa:bb:cc:dd:ee:ff) of this PC's adapter that has the address ip."""
    import json
    import re
    try:
        if IS_WIN:
            out = subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 f"(Get-NetIPAddress -IPAddress '{ip}' -ErrorAction SilentlyContinue | Select-Object -First 1 | "
                 "Get-NetAdapter).MacAddress"],
                capture_output=True, text=True, timeout=20, creationflags=subprocess.CREATE_NO_WINDOW).stdout
        elif sys.platform == "darwin":
            text = subprocess.run(["ifconfig"], capture_output=True, text=True, timeout=10).stdout
            out = next((b for b in re.split(r"\n(?=\S)", text) if f"inet {ip} " in b), "")
            m = re.search(r"ether (\S+)", out)
            out = m.group(1) if m else ""
        else:
            data = json.loads(subprocess.run(["ip", "-j", "-4", "addr"], capture_output=True, text=True,
                                             timeout=10).stdout or "[]")
            name = next((i["ifname"] for i in data for a in i.get("addr_info", []) if a.get("local") == ip), None)
            out = Path(f"/sys/class/net/{name}/address").read_text() if name else ""
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    m = re.search(r"(?:[0-9A-Fa-f]{2}[-:]){5}[0-9A-Fa-f]{2}", out)
    return m.group(0).replace("-", ":").lower() if m else None


def note_answer(host_ip: str = HOST_IP) -> None:
    """The DCA1000 answered: remember through which adapter (silence_hint compares)."""
    import json
    import time
    mac = adapter_mac(host_ip)
    if not mac:
        return
    try:
        f = last_adapter_file()
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps({"mac": mac, "time": time.strftime("%Y-%m-%d %H:%M")}), encoding="utf-8")
    except OSError:
        pass


def silence_hint(host_ip: str = HOST_IP) -> str | None:
    """
    Why a DCA1000 that is reached from the right address may not answer: it last answered
    through another adapter of this PC (another dongle or port). A DCA1000 that stays on keeps
    answering the adapter it first talked to - seen in the lab, when a USB dongle was swapped:
    nothing until a power cycle, then at once. None when nothing points to that.
    """
    import json
    try:
        last = json.loads(last_adapter_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    cur = adapter_mac(host_ip)
    if not cur or not last.get("mac") or cur == last["mac"]:
        return None
    return (f"the DCA1000 last answered through another network adapter ({last['mac']}, {last.get('time', '?')}), "
            f"now it is {cur}: switch the DCA1000 off and on once - it keeps answering the adapter it first talked to")


@dataclass
class NetStatus:
    ok: bool
    source: str | None          # the address this PC sends to the DCA1000 from
    detail: str


def network_status(host_ip: str = HOST_IP, dca_ip: str = DCA_IP) -> NetStatus:
    src = local_ip_towards(dca_ip)
    if src == host_ip:
        return NetStatus(True, src, f"the DCA1000 ({dca_ip}) is reached from {host_ip}")
    return NetStatus(False, src, f"wrong IP: this PC reaches the DCA1000 ({dca_ip}) from {src or 'no adapter'}, "
                                 f"not {host_ip} - press Configure devices")


def run_configure(mode: str = "setup") -> tuple[int, str]:
    """The set-up ("setup" or "revert") with administrator rights; (exit code, its output).
    Exit code 0: everything ready; 1: something left (the output says what)."""
    state = state_file()
    state.parent.mkdir(parents=True, exist_ok=True)
    if IS_WIN:
        return _run_windows(mode, state)
    cmd = [sys.executable, "-m", "tools.setup_dca1000", mode, "--state", str(state)]
    if sys.platform == "darwin":
        sh = f"cd {shlex.quote(str(ROOT))} && " + " ".join(shlex.quote(c) for c in cmd) + " 2>&1"
        script = 'do shell script "' + sh.replace("\\", "\\\\").replace('"', '\\"') + '" with administrator privileges'
        cmd = ["osascript", "-e", script]
    elif os.geteuid() != 0:
        if not _which("pkexec"):
            return 127, ("pkexec is not installed - run in a terminal: "
                         f"cd {ROOT} && {sys.executable} -m tools.setup_dca1000 setup")
        cmd = ["pkexec", "env", f"PYTHONPATH={ROOT}"] + cmd
    try:
        p = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=600)
    except (OSError, subprocess.SubprocessError) as e:
        return 1, str(e)
    text = (p.stdout + ("\n" + p.stderr if p.stderr.strip() else "")).strip()
    if p.returncode in (126, 127) and not p.stdout.strip():
        text = "administrator rights were not given" + (f" ({p.stderr.strip()})" if p.stderr.strip() else "")
    return p.returncode, text


def _which(cmd: str) -> bool:
    import shutil
    return shutil.which(cmd) is not None


def _run_windows(mode: str, state: Path) -> tuple[int, str]:
    if not PS1.exists():
        return 1, f"{PS1} is missing"
    fd, log = tempfile.mkstemp(prefix="dartscope_setup_", suffix=".log")
    os.close(fd)
    args = f'-NoProfile -ExecutionPolicy Bypass -File "{PS1}" -StateFile "{state}" -LogFile "{log}"'
    if mode == "revert":
        args += " -Revert"
    # the elevated window shows the progress; this one waits for it and passes its exit code on
    ps = ("try { $p = Start-Process powershell.exe -Verb RunAs -Wait -PassThru -ArgumentList '"
          + args.replace("'", "''") + "'; exit $p.ExitCode } catch { Write-Output $_.Exception.Message; exit 126 }")
    try:
        p = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps],
                           capture_output=True, text=True, timeout=600,
                           creationflags=subprocess.CREATE_NO_WINDOW)
    except (OSError, subprocess.SubprocessError) as e:
        return 1, str(e)
    try:
        text = Path(log).read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        text = ""
    finally:
        try:
            os.unlink(log)
        except OSError:
            pass
    if p.returncode == 126:
        return 126, "administrator rights were not given: " + p.stdout.strip()
    return p.returncode, _strip_transcript(text) or (p.stdout + p.stderr).strip()


def _strip_transcript(text: str) -> str:
    """The script's lines, without PowerShell's transcript header and footer."""
    lines = text.splitlines()
    out, skip = [], False
    for line in lines:
        if line.startswith("**********************"):
            skip = not skip
            continue
        if not skip and not line.startswith("Transcript started") and line.strip():
            out.append(line)
    return "\n".join(out)


class ConfigureDevices:
    """
    The "Configure devices" button in a frame that turns red while the address is wrong.

        before()          -> a reason not to run now (a take is prepared), or None; it may
                             let go of the DCA1000 so the set-up can ask it
        log(line, level)  each line of the set-up's output ("ok", "warning", "error", None)
        after(code)       when it has finished - the tab checks its devices again
    """

    def __init__(self, parent, before=None, log=None, after=None):
        import tkinter as tk
        from tkinter import ttk
        import theme
        self.theme = theme
        self.before = before
        self.log = log or (lambda line, level=None: None)
        self.after_cb = after
        self.bg = self._background(parent)
        self.box = tk.Frame(parent, highlightthickness=2, highlightbackground=self.bg,
                            highlightcolor=self.bg, bd=0, bg=self.bg)
        self.button = ttk.Button(self.box, text="Configure devices", command=self.run)
        self.button.pack(padx=1, pady=1)
        self.bad = False
        self._result = None

    @staticmethod
    def _background(widget) -> str:
        import theme
        from tkinter import ttk
        if theme.IS_MAC:
            return theme.level_background(widget)
        return ttk.Style().lookup("TLabelframe", "background") or widget.winfo_toplevel().cget("background")

    def pack(self, **kw):
        self.box.pack(**kw)
        return self

    def grid(self, **kw):
        self.box.grid(**kw)
        return self

    def mark(self, status: NetStatus | None):
        """Red around the button while the DCA1000 is reached from the wrong address."""
        self.bad = bool(status and not status.ok)
        c = self.theme.RED if self.bad else self.bg
        self.box.configure(highlightbackground=c, highlightcolor=c)

    def run(self):
        if self._result is not None or str(self.button.cget("state")) == "disabled":
            return
        why = self.before() if self.before else None
        if why:
            self.log(f"Configure devices: {why}", "warning")
            return
        self.button.configure(state="disabled", text="Configuring ...")
        self.log("Configure devices: setting up the network and the USB for the DCA1000 "
                 "(asks for administrator rights) ...", None)
        self._result = None

        def work():
            try:
                self._result = run_configure("setup")
            except Exception as e:
                self._result = (1, f"{type(e).__name__}: {e}")
        threading.Thread(target=work, daemon=True).start()
        self.box.after(300, self._poll)

    def _poll(self):
        if self._result is None:
            try:
                self.box.after(300, self._poll)
            except Exception:
                pass
            return
        code, text = self._result
        self._result = None
        self.button.configure(state="normal", text="Configure devices")
        for line in text.splitlines():
            s = line.strip()
            level = ("ok" if s.startswith(("OK", "SET")) else "warning" if s.startswith("WARN")
                     else "error" if s.startswith(("FAIL", "- ")) else None)
            self.log(line.rstrip(), level)
        self.log("Configure devices: " + ("done - everything is ready" if code == 0 else
                                          "not done: administrator rights were not given" if code == 126 else
                                          "finished, see above what is left"),
                 "ok" if code == 0 else "warning")
        if self.after_cb:
            self.after_cb(code)
