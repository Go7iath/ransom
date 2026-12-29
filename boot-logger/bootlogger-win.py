#!/usr/bin/env python3
"""Windows boot logger / failed-login alert. Sends events by SMTP (write-only)."""
import ctypes, json, os, re, secrets, socket, subprocess, sys, threading, time, uuid
import urllib.error, urllib.request
from ctypes import wintypes
from datetime import datetime
from email.message import EmailMessage
from pathlib import Path
import smtplib

STATE   = Path(r"C:\ProgramData\boot-logger")
OUTBOX  = STATE / "outbox"
JOBS    = STATE / "jobs"
PASSFILE = STATE / "smtp.pass"
CONFIG  = STATE / "config.json"
BOOT    = STATE / "boot.id"
TRUST   = STATE / "trusted"
LOG     = STATE / "service.log"
DEV_ID  = STATE / "device.id"

GRACE, COOLDOWN = 30, 600
CFG = json.loads(CONFIG.read_text(encoding="utf-8")) if CONFIG.exists() else {}
SMTP_HOST = CFG.get("smtp_host", "smtp.gmail.com")
SMTP_PORT = int(CFG.get("smtp_port", 587))
SMTP_USER = CFG.get("smtp_user", "")
SMTP_TO   = CFG.get("smtp_to",   "")
FIRST_SSID = CFG.get("first_ssid", "")

wake = threading.Event()
net_lock = threading.RLock()
tried = set()

def log(msg):
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(f"{datetime.now().astimezone().isoformat(timespec='seconds')} {msg}\n")
    except OSError:
        pass

def run(*cmd, timeout=40, encoding="utf-8"):
    try:
        return subprocess.run(
            cmd, capture_output=True, text=True, encoding=encoding, errors="replace",
            timeout=timeout, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (subprocess.TimeoutExpired, OSError) as e:
        return subprocess.CompletedProcess(cmd, 1, "", str(e))

def ps(script, timeout=40):
    return run("powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
               "-Command", script, timeout=timeout)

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
    try:
        return ctypes.windll.kernel32.GetTickCount64() / 1000.0
    except Exception:
        return 0.0

def boot_id():
    out = ps("(Get-CimInstance Win32_OperatingSystem).LastBootUpTime.ToFileTimeUtc()", 15).stdout.strip()
    return out or "unknown"

def battery():
    return ps("Get-CimInstance Win32_Battery | Select-Object -First 1 | "
              "ForEach-Object { \"$($_.EstimatedChargeRemaining)% (status $($_.BatteryStatus))\" }",
              15).stdout.strip() or "no battery"

# ---------- DPAPI + SMTP password ----------

class _BLOB(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

def dpapi_unprotect(blob: bytes) -> bytes:
    in_b = _BLOB(len(blob), ctypes.create_string_buffer(blob, len(blob)))
    out_b = _BLOB()
    if not ctypes.windll.crypt32.CryptUnprotectData(
            ctypes.byref(in_b), None, None, None, None, 0, ctypes.byref(out_b)):
        raise OSError(f"CryptUnprotectData failed: {ctypes.GetLastError()}")
    try:
        return ctypes.string_at(out_b.pbData, out_b.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(out_b.pbData)

def smtp_password() -> str:
    if not PASSFILE.exists():
        return ""
    return dpapi_unprotect(PASSFILE.read_bytes()).decode("utf-8", "replace")

# ---------- WiFi / network info ----------

PCT_RE = re.compile(r"(\d{1,3})\s*%")

def wifi_networks():
    out = run("netsh", "wlan", "show", "networks", "mode=bssid", timeout=20).stdout
    points, ssid, mac, dbm = [], "", "", -100
    for line in out.splitlines():
        m = re.match(r"^\s*SSID\s+\d+\s*:\s*(.*)$", line, re.I)
        if m:
            if mac:
                points.append({"ssid": clean(ssid), "mac": mac, "dbm": dbm})
                mac = ""
            ssid = m.group(1).strip()
            continue
        m = re.match(r"^\s*BSSID\s+\d+\s*:\s*([0-9a-fA-F:]{17})", line, re.I)
        if m:
            if mac:
                points.append({"ssid": clean(ssid), "mac": mac, "dbm": dbm})
            mac = m.group(1).lower()
            dbm = -100
            continue
        if mac:
            m = PCT_RE.search(line)
            if m:
                dbm = max(-100, min(0, int(m.group(1)) // 2 - 100))
    if mac:
        points.append({"ssid": clean(ssid), "mac": mac, "dbm": dbm})
    return sorted(points, key=lambda p: p["dbm"], reverse=True)[:20]

def active_wifi():
    out = run("netsh", "wlan", "show", "interfaces", timeout=15).stdout
    ssid, mac = "", ""
    for line in out.splitlines():
        m = re.search(r":\s*([0-9a-fA-F]{2}(?::[0-9a-fA-F]{2}){5})\s*$", line)
        if m and not mac:
            mac = m.group(1).lower()
        if re.search(r"SSID\s*:", line, re.I) and "BSSID" not in line.upper():
            ssid = line.split(":", 1)[1].strip()
    return ssid, mac

def network_info():
    script = r"""
$ErrorActionPreference='SilentlyContinue'
$r = @{ hostname = $env:COMPUTERNAME; adapters = @(); gateway = "" }
$addrs = Get-NetAdapter | Where-Object { $_.Status -eq 'Up' -and $_.InterfaceDescription -notmatch 'Loopback' }
foreach ($a in $addrs) {
  $ips = @(Get-NetIPAddress -InterfaceIndex $a.ifIndex -AddressFamily IPv4 |
           ForEach-Object { "$($_.IPAddress)/$($_.PrefixLength)" })
  $rt = Get-NetRoute -InterfaceIndex $a.ifIndex -DestinationPrefix '0.0.0.0/0' | Select-Object -First 1
  if ($rt -and -not $r.gateway) { $r.gateway = $rt.NextHop }
  $r.adapters += [pscustomobject]@{
    name=$a.Name; description=$a.InterfaceDescription; mac=$a.MacAddress; ips=($ips -join ', ')
  }
}
$r | ConvertTo-Json -Compress -Depth 5
"""
    try:
        data = json.loads(ps(script, 20).stdout or "{}")
    except ValueError:
        data = {}
    lines = [f"  hostname: {clean(data.get('hostname', socket.gethostname()))}"]
    ssid, mac = active_wifi()
    if ssid:
        lines.append(f"  wifi: {clean(ssid)} (access point {mac})")
    for a in data.get("adapters", []):
        lines.append(f"  {clean(a.get('name','?'))}: MAC {a.get('mac')} IP {a.get('ips') or 'none'}")
    if data.get("gateway"):
        lines.append(f"  gateway: {data['gateway']}")
    return "\n".join(lines)

# ---------- record / locate ----------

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
        lat = float(data["location"]["lat"])
        lng = float(data["location"]["lng"])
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
                if location is None:
                    break
                text = f"-- [{job.get('id', job['time'])}] location\n  location: {location}\n"
                try:
                    public = fetch_json("https://api.ipify.org?format=json")["ip"]
                    text += f"  public IP at {now()}: {public}\n"
                except (OSError, ValueError, KeyError, TypeError):
                    pass
                if not job.get("online"):
                    text += network_info() + "\n"
                save(OUTBOX, text)
                path.unlink()
            except Exception as e:
                log(f"Lookup failed: {e}")
                path.rename(path.with_name(f".bad-{path.name}"))
        time.sleep(3)

# ---------- SMTP transport ----------

def ensure_device():
    if not DEV_ID.exists():
        DEV_ID.write_text(str(uuid.uuid4()), encoding="utf-8")
    return DEV_ID.read_text(encoding="utf-8").strip()

def push():
    files = waiting(OUTBOX)
    if not files:
        return True
    if not (SMTP_USER and SMTP_TO):
        log("SMTP not configured (smtp_user/smtp_to empty in config.json)")
        return False
    password = smtp_password()
    if not password:
        log("smtp.pass missing — re-run installer to set the SMTP app password")
        return False

    device = ensure_device()
    payload = "".join(p.read_text(encoding="utf-8") for p in files)

    msg = EmailMessage()
    msg["From"] = SMTP_USER
    msg["To"] = SMTP_TO
    msg["Subject"] = f"boot-logger {device[:8]} {socket.gethostname()}"
    msg.set_content(payload)

    try:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=20) as s:
            s.starttls()
            s.login(SMTP_USER, password)
            s.send_message(msg)
        for p in files:
            p.unlink()
        return True
    except smtplib.SMTPAuthenticationError as e:
        log(f"SMTP auth failed: {e.smtp_code} {e.smtp_error!r}")
        return False
    except (OSError, smtplib.SMTPException) as e:
        log(f"SMTP send failed: {e}")
        return False

def reachable():
    try:
        socket.create_connection((SMTP_HOST, SMTP_PORT), timeout=3).close()
        return True
    except OSError:
        return False

# ---------- alarm ----------

class Alarm:
    def __init__(self):
        self.timer = None
        self.last = -COOLDOWN
        self.failed_at = None

    def failed(self):
        TRUST.unlink(missing_ok=True)
        if self.failed_at or time.monotonic() - self.last < COOLDOWN:
            return
        self.failed_at = now()
        self.timer = threading.Timer(GRACE, self.fire)
        self.timer.daemon = True
        self.timer.start()

    def succeeded(self):
        TRUST.parent.mkdir(parents=True, exist_ok=True)
        TRUST.touch()
        if self.failed_at:
            self.timer.cancel()
            notify(f"Cancelled. A wrong password was entered at {self.failed_at}.")
            self.failed_at = None

    def fire(self):
        self.last, self.failed_at = time.monotonic(), None
        entry, ref = record("FAILED LOGIN")
        while entry.exists():
            time.sleep(2)
        lan_scan(ref)

INTERACTIVE_LOGON_TYPES = {2, 7, 10, 11}

def handle(event, alarm):
    if event.get("Id") == 4625 and event.get("LogonType") in INTERACTIVE_LOGON_TYPES:
        alarm.failed()
    elif event.get("Id") == 4624 and event.get("LogonType") in INTERACTIVE_LOGON_TYPES:
        alarm.succeeded()

def watch_logins():
    alarm = Alarm()
    watcher = STATE / "monitor-logins.ps1"
    if not watcher.exists():
        raise SystemExit(f"missing {watcher}")
    proc = subprocess.Popen(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(watcher)],
        stdout=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", bufsize=1,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    for line in proc.stdout:
        line = line.strip()
        if not line:
            continue
        try:
            handle(json.loads(line), alarm)
        except ValueError:
            pass
    raise SystemExit("event stream ended")

def notify(message):
    # best-effort: msg.exe pops on the console session when a user is logged in
    run("msg", "*", "/time:10", f"Theft alert: {message}", timeout=5)

# ---------- LAN scan ----------

def lan_scan(ref):
    text = f"== [{ref}] devices on network at {now()}\n"
    prefix = ps(r"""
$ErrorActionPreference='SilentlyContinue'
$ip = Get-NetIPAddress -AddressFamily IPv4 |
      Where-Object { $_.InterfaceAlias -notmatch 'Loopback' -and $_.IPAddress -notlike '169.254.*' } |
      Sort-Object PrefixLength | Select-Object -First 1
if ($ip) { ($ip.IPAddress -split '\.')[0..2] -join '.' }
""", 15).stdout.strip()
    if not prefix:
        save(OUTBOX, text, ".devices")
        return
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
    if current == previous:
        return
    BOOT.parent.mkdir(parents=True, exist_ok=True)
    BOOT.write_text(current, encoding="utf-8")
    record("BOOT")

def switch_network():
    """Saved-profile failover only. Never used while TRUSTED (owner logged in)."""
    with net_lock:
        if TRUST.exists():
            return
        ssid, _ = active_wifi()
        if ssid:
            tried.add(clean(ssid))
        out = run("netsh", "wlan", "show", "profiles", timeout=10).stdout
        names = re.findall(r":\s*(.+?)\s*$", out, re.MULTILINE)
        for name in names:
            name = name.strip()
            if not name or clean(name) in tried:
                continue
            tried.add(clean(name))
            r = run("netsh", "wlan", "connect", f"name={name}", "interface=Wi-Fi", timeout=20)
            if r.returncode == 0:
                log(f"Trying saved network: {clean(name)}")
                time.sleep(5)
                return
        tried.clear()

def sender():
    failures = 0
    while True:
        wake.wait(2)
        wake.clear()
        try:
            if not waiting(OUTBOX):
                continue
            if reachable() and push():
                failures = 0
                tried.clear()
                continue
            failures += 1
            if failures >= 3:
                failures = 0
                switch_network()
            time.sleep(2)
        except Exception as e:
            log(f"Send error: {e}")
            time.sleep(5)

def main():
    STATE.mkdir(parents=True, exist_ok=True)
    OUTBOX.mkdir(exist_ok=True)
    JOBS.mkdir(exist_ok=True)
    log(f"starting (device {ensure_device()})")
    for t in (sender, resolver, boot):
        threading.Thread(target=t, daemon=True).start()
    watch_logins()

if __name__ == "__main__":
    main()