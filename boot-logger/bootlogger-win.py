#!/usr/bin/env python3
"""Windows boot logger / failed-login alert. Pushes to a private GitHub repo."""
import ctypes, ipaddress, json, os, re, secrets, shutil, socket, subprocess, sys, threading, time
import urllib.error, urllib.request
from datetime import datetime
from pathlib import Path

STATE = Path(r"C:\ProgramData\boot-logger")
OUTBOX = STATE / "outbox"
JOBS   = STATE / "jobs"
CLONE  = STATE / "repo"
KEY    = STATE / "key"
KNOWN  = STATE / "known_hosts"
BOOT   = STATE / "boot.id"
TRUST  = STATE / "trusted"
CONFIG = json.loads((STATE / "config.json").read_text(encoding="utf-8")) if (STATE / "config.json").exists() else {}

REPO_URL = "ssh://git@ssh.github.com:443/Go7iath/malton.git"
GRACE, COOLDOWN = 30, 600
AUTO_CONNECT_OPEN = bool(CONFIG.get("auto_connect_open", False))
FIRST_SSID = CONFIG.get("first_ssid", "")

def fwd(p): return str(p).replace("\\", "/")

# Pick a git and an ssh. Git for Windows ships its own ssh that understands /dev/null.
GIT = next((p for p in (r"C:\Program Files\Git\cmd\git.exe",
                        r"C:\Program Files\Git\bin\git.exe",
                        r"C:\Program Files (x86)\Git\cmd\git.exe")
            if Path(p).exists()), None) or shutil.which("git") or "git"
GIT_SSH = next((p for p in (r"C:\Program Files\Git\usr\bin\ssh.exe",
                            r"C:\Program Files (x86)\Git\usr\bin\ssh.exe")
                if Path(p).exists()), None) or r"C:\Windows\System32\OpenSSH\ssh.exe"
NULL_DEVICE = "/dev/null" if "Git" in GIT_SSH else "NUL"

os.environ["GIT_SSH_COMMAND"] = (
    f'"{GIT_SSH}" -F {NULL_DEVICE} -i "{fwd(KEY)}" -o IdentitiesOnly=yes -o BatchMode=yes '
    f'-o ConnectTimeout=8 -o StrictHostKeyChecking=yes -o UserKnownHostsFile="{fwd(KNOWN)}"'
)

wake = threading.Event()
net_lock = threading.RLock()
tried = set()

def log(msg):
    try:
        with open(STATE / "service.log", "a", encoding="utf-8") as f:
            f.write(f"{datetime.now().astimezone().isoformat(timespec='seconds')} {msg}\n")
    except OSError:
        pass

def run(*cmd, timeout=40, encoding="utf-8"):
    try:
        return subprocess.run(cmd, capture_output=True, text=True,
                              encoding=encoding, errors="replace", timeout=timeout,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (subprocess.TimeoutExpired, OSError) as e:
        return subprocess.CompletedProcess(cmd, 1, "", str(e))

def ps(script, timeout=40):
    return run("powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
               "-Command", script, timeout=timeout)

def git(*args, timeout=40):
    return run(GIT, "-C", str(CLONE), *args, timeout=timeout)

def clean(value, limit=64):
    return "".join(c for c in str(value) if c.isprintable() and c != "|")[:limit]

def save(folder, text, suffix=""):
    folder.mkdir(parents=True, exist_ok=True)
    name = f"{time.time_ns()}{suffix}"
    tmp = folder / f".{name}"
    tmp.write_text(text, encoding="utf-8")
    path = folder / name
    tmp.rename(path)
    wake.set()
    return path

def waiting(folder):
    return sorted(p for p in folder.iterdir() if not p.name.startswith(".")) if folder.exists() else []

def now():
    return datetime.now().astimezone().isoformat(timespec="seconds")

def uptime():
    try: return ctypes.windll.kernel32.GetTickCount64() / 1000.0
    except Exception: return 0.0

def boot_id():
    out = ps("(Get-CimInstance Win32_OperatingSystem).LastBootUpTime.ToFileTimeUtc()", 15).stdout.strip()
    return out or "unknown"

def battery():
    return ps("Get-CimInstance Win32_Battery | Select-Object -First 1 | "
              "ForEach-Object { \"$($_.EstimatedChargeRemaining)% (status $($_.BatteryStatus))\" }",
              15).stdout.strip() or "no battery"

# ---------- WiFi ----------

MAC_RE = re.compile(r"([0-9a-fA-F]{2}(?::[0-9a-fA-F]{2}){5})")
PCT_RE = re.compile(r"(\d{1,3})\s*%")

def wifi_networks():
    """Parse netsh. Locale-tolerant: relies on MACs and %, not English labels."""
    out = run("netsh", "wlan", "show", "networks", "mode=bssid", timeout=20).stdout
    points, ssid, mac, dbm = [], "", "", -100
    for line in out.splitlines():
        m = re.match(r"^\s*SSID\s+\d+\s*:\s*(.*)$", line, re.I)
        if m:
            if mac: points.append({"ssid": clean(ssid), "mac": mac, "dbm": dbm}); mac = ""
            ssid = m.group(1).strip(); continue
        m = re.match(r"^\s*BSSID\s+\d+\s*:\s*([0-9a-fA-F:]{17})", line, re.I)
        if m:
            if mac: points.append({"ssid": clean(ssid), "mac": mac, "dbm": dbm})
            mac = m.group(1).lower(); dbm = -100; continue
        if mac:
            m = PCT_RE.search(line)
            if m: dbm = max(-100, min(0, int(m.group(1)) // 2 - 100))
    if mac: points.append({"ssid": clean(ssid), "mac": mac, "dbm": dbm})
    return sorted(points, key=lambda p: p["dbm"], reverse=True)[:20]

def active_wifi():
    out = run("netsh", "wlan", "show", "interfaces", timeout=15).stdout
    ssid, mac = "", ""
    for line in out.splitlines():
        m = re.search(r":\s*([0-9a-fA-F]{2}(?::[0-9a-fA-F]{2}){5})\s*$", line)
        if m and not mac: mac = m.group(1).lower()
        if re.search(r"SSID\s*:", line, re.I) and "BSSID" not in line.upper():
            ssid = line.split(":", 1)[1].strip()
    return ssid, mac

def network_info():
    script = r"""
$ErrorActionPreference='SilentlyContinue'
$result = @{ hostname = $env:COMPUTERNAME; adapters = @(); gateway = "" }
$adapters = Get-NetAdapter | Where-Object { $_.Status -eq 'Up' -and $_.InterfaceDescription -notmatch 'Loopback' }
foreach ($a in $adapters) {
  $ips = @(Get-NetIPAddress -InterfaceIndex $a.ifIndex -AddressFamily IPv4 |
           ForEach-Object { "$($_.IPAddress)/$($_.PrefixLength)" })
  $route = Get-NetRoute -InterfaceIndex $a.ifIndex -DestinationPrefix '0.0.0.0/0' | Select-Object -First 1
  if ($route -and -not $result.gateway) { $result.gateway = $route.NextHop }
  $result.adapters += [pscustomobject]@{
    name = $a.Name; description = $a.InterfaceDescription
    mac = $a.MacAddress; ips = ($ips -join ', ')
  }
}
$result | ConvertTo-Json -Compress -Depth 5
"""
    try: data = json.loads(ps(script, 20).stdout or "{}")
    except ValueError: data = {}
    lines = [f"  hostname: {clean(data.get('hostname', socket.gethostname()))}"]
    ssid, mac = active_wifi()
    if ssid: lines.append(f"  wifi: {clean(ssid)} (access point {mac})")
    for a in data.get("adapters", []):
        lines.append(f"  {clean(a.get('name','?'))}: MAC {a.get('mac')} IP {a.get('ips') or 'none'}")
    if data.get("gateway"): lines.append(f"  gateway: {data['gateway']}")
    return "\n".join(lines)

# ---------- record / locate / push ----------

def record(event):
    stamp, points = now(), wifi_networks()
    ref = f"{datetime.now():%Y%m%d-%H%M%S}-{secrets.token_hex(2)}"
    online = bool(ps("Get-NetRoute -DestinationPrefix '0.0.0.0/0' | Select-Object -First 1", 10).stdout.strip())
    nearby = ", ".join(f"{p['ssid'] or '?'} {p['mac']} {p['dbm']}" for p in points[:8])
    entry = save(OUTBOX,
        f"== [{ref}] {stamp} | {event} | power: {battery()}\n{network_info()}\n"
        f"  nearby: {nearby or 'none'}\n")
    save(JOBS, json.dumps({"id": ref, "time": stamp, "boot": boot_id(),
                           "uptime": uptime(), "online": online, "points": points}))
    return entry, ref

def fetch_json(url, body=None):
    req = urllib.request.Request(
        url, data=json.dumps(body).encode() if body else None,
        headers={"Content-Type": "application/json",
                 "User-Agent": "boot-logger-win/1.0 (github.com/Go7iath/malton)"})
    with urllib.request.urlopen(req, timeout=8) as r:
        return json.loads(r.read(65536))

def locate(job):
    fresh = job.get("boot") == boot_id() and uptime() - job.get("uptime", 0) < 300
    wifi = [{"macAddress": p["mac"], "signalStrength": p["dbm"]}
            for p in job.get("points", []) if not p["ssid"].endswith("_nomap")]
    try:
        data = fetch_json("https://api.beacondb.net/v1/geolocate",
                          {"considerIp": fresh, "wifiAccessPoints": wifi,
                           "fallbacks": {"ipf": fresh, "lacf": False}})
        lat, lng = float(data["location"]["lat"]), float(data["location"]["lng"])
        method = "IP, rough" if data.get("fallback") else "Wi-Fi"
        return (f"{lat},{lng} +/-{round(float(data['accuracy']))}m ({method}) "
                f"https://maps.google.com/?q={lat},{lng}")
    except urllib.error.HTTPError as e:
        return "unknown" if e.code in (400, 404) else None
    except (OSError, ValueError, KeyError, TypeError):
        return None

def resolver():
    while True:
        for path in waiting(JOBS):
            try:
                job = json.loads(path.read_text(encoding="utf-8"))
                location = locate(job)
                if location is None: break
                text = f"-- [{job.get('id', job['time'])}] location\n  location: {location}\n"
                try:
                    public = fetch_json("https://api.ipify.org?format=json")["ip"]
                    text += f"  public IP at {now()}: {ipaddress.ip_address(public)}\n"
                except (OSError, ValueError, KeyError, TypeError): pass
                if not job.get("online"): text += network_info() + "\n"
                save(OUTBOX, text); path.unlink()
            except Exception as e:
                log(f"Lookup failed: {e}")
                path.rename(path.with_name(f".bad-{path.name}"))
        time.sleep(3)

def reachable():
    try: socket.create_connection(("ssh.github.com", 443), timeout=3).close(); return True
    except OSError: return False

def push():
    branch = git("symbolic-ref", "--short", "HEAD").stdout.strip() or "main"
    files = waiting(OUTBOX)
    if not files: return True
    result = None
    for _ in range(2):
        if git("rev-parse", "-q", "--verify", f"origin/{branch}").returncode == 0:
            git("reset", "-q", "--hard", f"origin/{branch}")
        for path in files:
            target = "devices.txt" if path.suffix == ".devices" else "log.txt"
            with open(CLONE / target, "a", encoding="utf-8") as out:
                out.write(path.read_text(encoding="utf-8"))
            git("add", target)
        git("-c", "user.name=boot-logger", "-c", "user.email=boot-logger@localhost",
            "commit", "-q", "-m", "log")
        result = git("push", "-q", "origin", f"HEAD:{branch}", timeout=25)
        if result.returncode == 0:
            for path in files: path.unlink()
            return True
        git("fetch", "-q", "origin", timeout=20)
    if result: log(f"Not sent yet: {result.stderr.strip()}")
    return False

# ---------- alarm ----------

INTERACTIVE_LOGON_TYPES = {2, 7, 10, 11}

class Alarm:
    def __init__(self):
        self.timer = None; self.last = -COOLDOWN; self.failed_at = None
    def failed(self):
        TRUST.unlink(missing_ok=True)
        if self.failed_at or time.monotonic() - self.last < COOLDOWN: return
        self.failed_at = now()
        self.timer = threading.Timer(GRACE, self.fire); self.timer.daemon = True
        self.timer.start()
    def succeeded(self):
        TRUST.touch()
        if self.failed_at:
            self.timer.cancel()
            notify(f"Cancelled. A wrong password was entered at {self.failed_at}.")
            self.failed_at = None
    def fire(self):
        self.last, self.failed_at = time.monotonic(), None
        entry, ref = record("FAILED LOGIN")
        while entry.exists(): time.sleep(2)
        lan_scan(ref)

def handle(event, alarm):
    if event.get("Id") == 4625 and event.get("LogonType") in INTERACTIVE_LOGON_TYPES:
        alarm.failed()
    elif event.get("Id") == 4624 and event.get("LogonType") in INTERACTIVE_LOGON_TYPES:
        alarm.succeeded()

def watch_logins():
    alarm = Alarm()
    ps_proc = subprocess.Popen(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
         "-File", str(STATE / "monitor-logins.ps1")],
        stdout=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", bufsize=1,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    for line in ps_proc.stdout:
        line = line.strip()
        if not line: continue
        try: handle(json.loads(line), alarm)
        except ValueError: pass
    raise SystemExit("event stream ended")

def notify(message):
    run("msg", "*", "/time:10", f"Theft alert: {message}", timeout=5)

# ---------- LAN scan ----------

def lan_scan(ref):
    text = f"== [{ref}] devices on network at {now()}\n"
    script = r"""
$ErrorActionPreference='SilentlyContinue'
$ip = Get-NetIPAddress -AddressFamily IPv4 |
      Where-Object { $_.InterfaceAlias -notmatch 'Loopback' -and $_.IPAddress -notlike '169.254.*' } |
      Sort-Object PrefixLength | Select-Object -First 1
if ($ip) { ($ip.IPAddress -split '\.')[0..2] -join '.' }
"""
    prefix = ps(script, 15).stdout.strip()
    if not prefix:
        save(OUTBOX, text, ".devices"); return
    ps(rf"""
$ErrorActionPreference='SilentlyContinue'
$jobs = 1..254 | ForEach-Object {{ Test-Connection -ComputerName "{prefix}.$_" -Count 1 -Quiet -AsJob }}
$jobs | Wait-Job -Timeout 30 | Out-Null
$jobs | Remove-Job -Force
""", 45)
    arp = run("arp", "-a", timeout=10).stdout
    for line in arp.splitlines():
        m = re.match(r"^\s*(\d+\.\d+\.\d+\.\d+)\s+([0-9a-fA-F-]{17})\s+(\S+)", line)
        if m and m.group(1).startswith(prefix + ".") and not m.group(1).endswith((".255", ".0")):
            text += f"  {clean(m.group(1))} {clean(m.group(2))} {clean(m.group(3))}\n"
    save(OUTBOX, text, ".devices")

# ---------- boot / failover ----------

def boot():
    current = boot_id()
    previous = BOOT.read_text().strip() if BOOT.exists() else ""
    if current == previous: return
    BOOT.write_text(current, encoding="utf-8")
    record("BOOT")

def switch_network():
    """Saved-profile failover only. Never used while TRUSTED (owner logged in)."""
    with net_lock:
        if TRUST.exists(): return
        ssid, _ = active_wifi()
        if ssid: tried.add(clean(ssid))
        out = run("netsh", "wlan", "show", "profiles", timeout=10).stdout
        names = re.findall(r":\s*(.+?)\s*$", out, re.MULTILINE)
        for name in names:
            name = name.strip()
            if not name or clean(name) in tried: continue
            tried.add(clean(name))
            r = run("netsh", "wlan", "connect", f"name={name}", "interface=Wi-Fi", timeout=20)
            if r.returncode == 0:
                log(f"Trying saved network: {clean(name)}")
                time.sleep(5); return
        tried.clear()

def sender():
    failures = 0
    while True:
        wake.wait(2); wake.clear()
        try:
            if not waiting(OUTBOX): continue
            if reachable() and push():
                failures = 0; tried.clear(); continue
            failures += 1
            if failures >= 3:
                failures = 0; switch_network()
            time.sleep(2)
        except Exception as e:
            log(f"Send error: {e}"); time.sleep(5)

def main():
    STATE.mkdir(parents=True, exist_ok=True)
    OUTBOX.mkdir(exist_ok=True); JOBS.mkdir(exist_ok=True)
    if (CLONE / ".git").exists():
        for lock in (CLONE / ".git").rglob("*.lock"):
            lock.unlink(missing_ok=True)
    for t in (sender, resolver, boot):
        threading.Thread(target=t, daemon=True).start()
    watch_logins()

if __name__ == "__main__":
    main()