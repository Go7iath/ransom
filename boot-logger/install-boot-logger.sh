#!/usr/bin/env bash
# Boot logger / theft alert for Linux. SMTP transport (no GitHub login needed).
# If a deploy key already exists (from an older install), git push also runs.
set -euo pipefail
umask 077

REPO="Go7iath/malton"
URL="ssh://git@ssh.github.com:443/$REPO.git"
STATE=/var/lib/boot-logger
BIN=/usr/local/sbin/boot-logger
UNIT=/etc/systemd/system/boot-logger.service
HOOK="auth optional pam_exec.so quiet /usr/bin/logger -t boot-logger-auth-ok ok"
PAMS="lightdm xfce4-screensaver light-locker login"

# EDIT BEFORE DEPLOYMENT (public, not credentials)
SMTP_USER="gmaul.halten@gmail.com"
SMTP_TO="gmaul.halten@gmail.com"

remove_hooks() {
    for name in $PAMS; do
        [ -f "/etc/pam.d/$name" ] && sed -i '/boot-logger-auth-ok/d' "/etc/pam.d/$name"
    done
    return 0
}

# ---------------------------------------------------------------------------
# Uninstall (needs root; re-exec via sudo if not)
# ---------------------------------------------------------------------------
if [ "${1:-}" = "--uninstall" ]; then
    if [ "$(id -u)" -ne 0 ]; then
        exec sudo bash "$0" --uninstall
    fi
    systemctl disable --now boot-logger.service || true
    remove_hooks
    rm -rf "$UNIT" "$BIN" /etc/boot-logger.ssid "$STATE"
    systemctl daemon-reload
    echo "Removed. Delete the deploy key on GitHub too if you had one."
    exit 0
fi

# ---------------------------------------------------------------------------
# Collect SMTP password as user, then re-exec with sudo (env preserved)
# ---------------------------------------------------------------------------
if [ "$(id -u)" -ne 0 ]; then
    if [ -z "${SMTP_PASS:-}" ]; then
        read -rsp "SMTP password (Enter to skip email): " SMTP_PASS
        echo
    fi
    export SMTP_PASS
    exec sudo -E bash "$0" "$@"
fi

# Running as root — if password not provided (e.g. ran with sudo directly), prompt
if [ -z "${SMTP_PASS:-}" ]; then
    read -rsp "SMTP password (Enter to skip email): " SMTP_PASS
    echo
fi

# ---------------------------------------------------------------------------
# Packages — only install what's missing (fast on re-run)
# ---------------------------------------------------------------------------
need_pkgs=""
for pkg in curl network-manager python3 nmap libnotify-bin nftables; do
    dpkg -s "$pkg" >/dev/null 2>&1 || need_pkgs="$need_pkgs $pkg"
done
if [ -n "$need_pkgs" ]; then
    apt-get update
    apt-get install -y $need_pkgs
fi

# ---------------------------------------------------------------------------
# State dir + SMTP config
# ---------------------------------------------------------------------------
systemctl stop boot-logger.service 2>/dev/null || true
install -d -m 700 "$STATE" "$STATE/outbox" "$STATE/jobs"
printf '%s' "${1:-}" > /etc/boot-logger.ssid

if [ -n "${SMTP_PASS:-}" ]; then
    cat > "$STATE/smtp.json" <<EOF
{
  "smtp_host": "smtp.gmail.com",
  "smtp_port": 587,
  "smtp_user": "$SMTP_USER",
  "smtp_to": "$SMTP_TO"
}
EOF
    printf '%s' "$SMTP_PASS" > "$STATE/smtp.pass"
    chmod 600 "$STATE/smtp.json" "$STATE/smtp.pass"
    echo "SMTP configured."
fi
unset SMTP_PASS

# ---------------------------------------------------------------------------
# Optional git: only if deploy key + repo already exist (from a prior install).
# Never calls gh auth — so this whole block is skipped on fresh machines.
# ---------------------------------------------------------------------------
USE_GIT=0
if [ -f "$STATE/key" ] && [ -f "$STATE/known_hosts" ]; then
    export GIT_SSH_COMMAND="ssh -F /dev/null -i $STATE/key -o IdentitiesOnly=yes -o BatchMode=yes -o StrictHostKeyChecking=yes -o UserKnownHostsFile=$STATE/known_hosts"
    if git ls-remote "$URL" >/dev/null 2>&1; then
        [ -d "$STATE/repo/.git" ] && git -C "$STATE/repo" remote set-url origin "$URL" || \
            git clone -q -c core.symlinks=false "$URL" "$STATE/repo" 2>/dev/null || USE_GIT=0
        [ -d "$STATE/repo/.git" ] && USE_GIT=1
    fi
fi
echo "Git fallback: $([ "$USE_GIT" = 1 ] && echo enabled || echo disabled)"

# ---------------------------------------------------------------------------
# Embedded logger — SMTP primary, git optional fallback
# ---------------------------------------------------------------------------
cat > "$BIN" <<'PYTHON'
#!/usr/bin/python3 -I
"""Log boots and failed logins. SMTP primary; git push if a deploy key exists."""
import ipaddress, json, os, re, secrets, smtplib, socket, subprocess, threading, time
import urllib.error, urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime
from email.message import EmailMessage
from pathlib import Path

STATE = Path("/var/lib/boot-logger")
OUTBOX = STATE / "outbox"
JOBS = STATE / "jobs"
CLONE = STATE / "repo"
SSID_FILE = Path("/etc/boot-logger.ssid")
SMTP_CONFIG = STATE / "smtp.json"
SMTP_PASSFILE = STATE / "smtp.pass"
GRACE = 30
COOLDOWN = 600
os.environ["GIT_SSH_COMMAND"] = (
    f"ssh -F /dev/null -i {STATE}/key -o IdentitiesOnly=yes -o BatchMode=yes "
    f"-o ConnectTimeout=8 -o StrictHostKeyChecking=yes "
    f"-o UserKnownHostsFile={STATE}/known_hosts"
)
wake = threading.Event()
TRUSTED = Path("/run/boot-logger/trusted")
TEMP = "boot-logger-open"
net_lock = threading.RLock()
tried = set()

def run(*cmd, timeout=40):
    try:
        return subprocess.run(cmd, capture_output=True, text=True,
                              errors="replace", timeout=timeout)
    except (subprocess.TimeoutExpired, OSError) as error:
        return subprocess.CompletedProcess(cmd, 1, "", str(error))

def git(*args, timeout=40):
    return run("git", "-C", str(CLONE), *args, timeout=timeout)

def clean(value, limit=64):
    return "".join(c for c in str(value) if c.isprintable() and c != "|")[:limit]

def save(folder, text, suffix=""):
    name = f"{time.time_ns()}{suffix}"
    temp = folder / f".{name}"
    temp.write_text(text)
    path = folder / name
    temp.rename(path)
    wake.set()
    return path

def waiting(folder):
    return sorted(p for p in folder.iterdir() if not p.name.startswith("."))

def now():
    return datetime.now().astimezone().isoformat(timespec="seconds")

def uptime():
    return float(Path("/proc/uptime").read_text().split()[0])

def boot_id():
    return Path("/proc/sys/kernel/random/boot_id").read_text().strip()

def battery():
    found = []
    for supply in sorted(Path("/sys/class/power_supply").glob("*")):
        def read(name):
            try:
                return (supply / name).read_text().strip()
            except OSError:
                return ""
        if read("type") == "Battery" and read("scope") != "Device" and read("capacity"):
            found.append(f"{read('capacity')}% ({read('status')})")
    return ", ".join(found) or "no battery"

def nm_fields(line):
    return [f.replace("\\:", ":").replace("\\\\", "\\")
            for f in re.split(r"(?<!\\):", line)]

def access_points():
    out = run("nmcli", "-t", "-f", "ACTIVE,BSSID,SIGNAL,SSID", "device", "wifi", "list").stdout
    points = []
    for line in out.splitlines():
        f = nm_fields(line)
        if len(f) >= 4 and f[2].isdigit():
            points.append({"active": f[0] == "yes", "mac": f[1],
                           "dbm": int(f[2]) // 2 - 100, "ssid": clean(f[3])})
    return sorted(points, key=lambda p: p["dbm"], reverse=True)[:20]

def ip_json(*args):
    try:
        return json.loads(run("ip", "-j", *args).stdout or "[]")
    except ValueError:
        return []

def network_info(points):
    lines = [f"  hostname: {clean(socket.gethostname())}"]
    for p in points:
        if p["active"]:
            lines.append(f"  wifi: {p['ssid']} (access point {p['mac']}, {p['dbm']} dBm)")
    for link in ip_json("address", "show"):
        if link.get("ifname") == "lo":
            continue
        ips = ", ".join(f"{a['local']}/{a['prefixlen']}" for a in link.get("addr_info", []))
        real = f" (hardware {link['permaddr']})" if link.get("permaddr") else ""
        lines.append(f"  {link.get('ifname')}: MAC {link.get('address')}{real} IP {ips or 'none'}")
    for route in ip_json("route", "show", "default"):
        lines.append(f"  gateway: {route.get('gateway')} via {route.get('dev')}")
    return "\n".join(lines)

def record(event):
    stamp, points = now(), access_points()
    ref = f"{datetime.now():%Y%m%d-%H%M%S}-{secrets.token_hex(2)}"
    online = bool(ip_json("route", "show", "default"))
    nearby = ", ".join(f"{p['ssid'] or '?'} {p['mac']} {p['dbm']}" for p in points[:8])
    entry = save(OUTBOX, f"== [{ref}] {stamp} | {event} | power: {battery()}\n"
                         f"{network_info(points)}\n  nearby: {nearby or 'none'}\n")
    save(JOBS, json.dumps({"id": ref, "time": stamp, "boot": boot_id(), "uptime": uptime(),
                           "online": online, "points": points}))
    return entry, ref

def fetch_json(url, body=None):
    request = urllib.request.Request(
        url, data=json.dumps(body).encode() if body else None,
        headers={"Content-Type": "application/json",
                 "User-Agent": "boot-logger/2.0 (github.com/Go7iath/malton)"})
    with urllib.request.urlopen(request, timeout=8) as response:
        return json.loads(response.read(65536))

def locate(job):
    fresh = job["boot"] == boot_id() and uptime() - job["uptime"] < 300
    wifi = [{"macAddress": p["mac"], "signalStrength": p["dbm"]}
            for p in job["points"] if not p["ssid"].endswith("_nomap")]
    try:
        data = fetch_json("https://api.beacondb.net/v1/geolocate",
                          {"considerIp": fresh, "wifiAccessPoints": wifi,
                           "fallbacks": {"ipf": fresh, "lacf": False}})
        lat = float(data["location"]["lat"])
        lng = float(data["location"]["lng"])
        method = "IP, rough" if data.get("fallback") else "Wi-Fi"
        return (f"{lat},{lng} +/-{round(float(data['accuracy']))}m ({method}) "
                f"https://maps.google.com/?q={lat},{lng}")
    except urllib.error.HTTPError as error:
        return "unknown" if error.code in (400, 404) else None
    except (OSError, ValueError, KeyError, TypeError):
        return None

def resolver():
    while True:
        for path in waiting(JOBS):
            try:
                job = json.loads(path.read_text())
                location = locate(job)
                if location is None:
                    break
                text = f"-- [{job.get('id', job['time'])}] location\n  location: {location}\n"
                try:
                    public = fetch_json("https://api.ipify.org?format=json")["ip"]
                    text += f"  public IP at {now()}: {ipaddress.ip_address(public)}\n"
                except (OSError, ValueError, KeyError, TypeError):
                    pass
                if not job["online"]:
                    text += network_info(access_points()) + "\n"
                save(OUTBOX, text)
                path.unlink()
            except Exception as error:
                print(f"Lookup failed: {error}", flush=True)
                path.rename(path.with_name(f".bad-{path.name}"))
        time.sleep(3)

def smtp_params():
    if not SMTP_CONFIG.exists() or not SMTP_PASSFILE.exists():
        return None
    try:
        cfg = json.loads(SMTP_CONFIG.read_text())
        return (cfg["smtp_host"], int(cfg["smtp_port"]), cfg["smtp_user"],
                cfg["smtp_to"], SMTP_PASSFILE.read_text().strip())
    except Exception as e:
        print(f"SMTP config error: {e}", flush=True)
        return None

def reachable():
    params = smtp_params()
    if params:
        try:
            socket.create_connection((params[0], params[1]), timeout=3).close()
            return True
        except OSError:
            pass
    if (STATE / "key").exists() and (CLONE / ".git").exists():
        try:
            socket.create_connection(("ssh.github.com", 443), timeout=3).close()
            return True
        except OSError:
            pass
    return False

def send_mail(payload):
    params = smtp_params()
    if not params:
        return False
    host, port, user, to, pw = params
    msg = EmailMessage()
    msg["From"] = user
    msg["To"] = to
    msg["Subject"] = f"boot-logger {socket.gethostname()}"
    msg.set_content(payload)
    try:
        with smtplib.SMTP(host, port, timeout=20) as s:
            s.starttls()
            s.login(user, pw)
            s.send_message(msg)
        return True
    except smtplib.SMTPAuthenticationError as e:
        print(f"SMTP auth failed: {e.smtp_code} {e.smtp_error}", flush=True)
        return False
    except Exception as e:
        print(f"SMTP send failed: {e}", flush=True)
        return False

def git_push(files):
    if not (STATE / "key").exists() or not (CLONE / ".git").exists():
        return False
    branch = git("symbolic-ref", "--short", "HEAD").stdout.strip() or "main"
    for _ in range(2):
        if git("rev-parse", "-q", "--verify", f"origin/{branch}").returncode == 0:
            git("reset", "-q", "--hard", f"origin/{branch}")
        for path in files:
            target = "devices.txt" if path.suffix == ".devices" else "log.txt"
            with open(CLONE / target, "a") as out:
                out.write(path.read_text())
            git("add", target)
        git("-c", "user.name=boot-logger", "-c", "user.email=boot-logger@localhost",
            "commit", "-q", "-m", "log")
        result = git("push", "-q", "origin", f"HEAD:{branch}", timeout=25)
        if result.returncode == 0:
            return True
        git("fetch", "-q", "origin", timeout=20)
    print(f"Not sent yet: {result.stderr.strip()}", flush=True)
    return False

def push():
    files = waiting(OUTBOX)
    if not files:
        return True
    payload = "".join(p.read_text() for p in files)
    if send_mail(payload):
        for p in files:
            p.unlink()
        return True
    if git_push(files):
        for p in files:
            p.unlink()
        return True
    return False

def on_open_network():
    out = run("nmcli", "-t", "-f", "NAME", "connection", "show", "--active").stdout
    return TEMP in out.splitlines()

def release():
    with net_lock:
        run("nmcli", "connection", "delete", TEMP)
        run("nft", "delete", "table", "inet", "bootlogger")

def shield(device):
    rules = ("table inet bootlogger { chain input { "
             "type filter hook input priority -10; policy accept; "
             f'iifname "{device}" ct state established,related accept; '
             f'iifname "{device}" udp dport {{ 68, 546 }} accept; '
             f'iifname "{device}" meta l4proto ipv6-icmp accept; '
             f'iifname "{device}" drop; }}; }}')
    return run("nft", rules).returncode == 0

def candidates():
    seen = {}
    out = run("nmcli", "-t", "-f", "SIGNAL,SECURITY,SSID", "device", "wifi", "list",
              "--rescan", "yes").stdout
    for line in out.splitlines():
        f = nm_fields(line)
        if len(f) >= 3 and f[0].isdigit() and f[2]:
            signal, security = int(f[0]), f[1]
            if signal > seen.get(f[2], (0, ""))[0]:
                seen[f[2]] = (signal, security)
    saved = {}
    for line in run("nmcli", "-t", "-f", "TYPE,NAME", "connection", "show").stdout.splitlines():
        f = nm_fields(line)
        if len(f) >= 2 and f[0] == "802-11-wireless" and f[1] != TEMP:
            ssid = run("nmcli", "-g", "802-11-wireless.ssid", "connection", "show",
                       f[1]).stdout.rstrip("\n")
            saved[ssid] = f[1]
    first = SSID_FILE.read_text().strip() if SSID_FILE.exists() else ""
    order = sorted(seen, key=lambda n: (n != first, n not in saved, -seen[n][0]))
    return [(n, saved.get(n)) for n in order
            if n in saved or seen[n][1] in ("", "--")]

def wifi_device():
    for line in run("nmcli", "-t", "-f", "TYPE,DEVICE", "device").stdout.splitlines():
        f = nm_fields(line)
        if len(f) >= 2 and f[0] == "wifi":
            return f[1]
    return ""

def switch_network():
    with net_lock:
        if TRUSTED.exists():
            return
        device = wifi_device()
        if not device:
            return
        current = [p["ssid"] for p in access_points() if p["active"]]
        tried.update(current)
        release()
        run("nmcli", "radio", "wifi", "on")
        for ssid, profile in candidates():
            if clean(ssid) in tried or TRUSTED.exists():
                continue
            tried.add(clean(ssid))
            if profile is None:
                if not shield(device):
                    continue
                run("nmcli", "connection", "add", "type", "wifi", "con-name", TEMP,
                    "ifname", device, "ssid", ssid, "connection.autoconnect", "no")
                profile = TEMP
            if run("nmcli", "--wait", "12", "connection", "up", "id", profile,
                   timeout=15).returncode == 0:
                print(f"Trying network: {clean(ssid)}", flush=True)
                return
            release()
        tried.clear()

def sender():
    for lock in (CLONE / ".git").rglob("*.lock"):
        lock.unlink(missing_ok=True)
    failures = 0
    while True:
        wake.wait(2)
        wake.clear()
        try:
            if not waiting(OUTBOX):
                if on_open_network() and not waiting(JOBS):
                    release()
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
        except Exception as error:
            print(f"Send error: {error}", flush=True)
            time.sleep(5)

def notify(message):
    for line in run("loginctl", "list-sessions", "--no-legend").stdout.splitlines():
        fields = line.split()
        if len(fields) < 2 or not fields[1].isdigit() or int(fields[1]) < 1000:
            continue
        uid = fields[1]
        gid = run("id", "-g", uid).stdout.strip()
        run("setpriv", f"--reuid={uid}", f"--regid={gid}", "--init-groups",
            "env", f"DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/{uid}/bus",
            "notify-send", "-u", "critical", "Theft alert", message, timeout=5)
        return

def lan_scan(ref):
    text = f"== [{ref}] devices on network at {now()}\n"
    routes = ip_json("route", "show", "default")
    device = routes[0].get("dev", "") if routes else ""
    for link in ip_json("-4", "address", "show", "dev", device) if device else []:
        for address in link.get("addr_info", []):
            prefix = max(address["prefixlen"], 24)
            network = ipaddress.ip_network(f"{address['local']}/{prefix}", strict=False)
            if not network.is_private:
                continue
            out = run("nmap", "-sn", "--host-timeout", "5s", "-oX", "-", str(network), timeout=60)
            if not out.stdout:
                continue
            for host in ET.fromstring(out.stdout).iter("host"):
                found = {a.get("addrtype"): a for a in host.findall("address")}
                name = host.find("hostnames/hostname")
                mac = found.get("mac")
                text += "  " + " ".join(clean(part) for part in (
                    found["ipv4"].get("addr") if "ipv4" in found else "?",
                    mac.get("addr") if mac is not None else "(this machine)",
                    mac.get("vendor", "") if mac is not None else "",
                    name.get("name") if name is not None else "") if part) + "\n"
    save(OUTBOX, text, ".devices")


class Alarm:
    def __init__(self):
        self.timer = None
        self.last = -COOLDOWN
        self.failed_at = None

    def failed(self):
        TRUSTED.unlink(missing_ok=True)
        if self.failed_at or time.monotonic() - self.last < COOLDOWN:
            return
        self.failed_at = now()
        self.timer = threading.Timer(GRACE, self.fire)
        self.timer.daemon = True
        self.timer.start()

    def succeeded(self):
        TRUSTED.touch()
        if on_open_network():
            release()
        if self.failed_at:
            self.timer.cancel()
            notify(f"Cancelled. A wrong password was entered at {self.failed_at}.")
            self.failed_at = None

    def fire(self):
        self.last, self.failed_at = time.monotonic(), None
        entry, ref = record("FAILED LOGIN")
        while entry.exists():
            time.sleep(2)
        if not on_open_network():
            lan_scan(ref)


FAILURE = re.compile(r"pam_unix\((lightdm|xfce4-screensaver|light-locker|login):auth\): "
                     r"authentication failure")


def handle(entry, alarm):
    if entry.get("SYSLOG_IDENTIFIER") == "boot-logger-auth-ok":
        alarm.succeeded()
    elif isinstance(entry.get("MESSAGE"), str) and FAILURE.search(entry["MESSAGE"]):
        alarm.failed()


def watch_logins():
    alarm = Alarm()
    journal = subprocess.Popen(["journalctl", "-f", "-n", "0", "-o", "json"],
                               stdout=subprocess.PIPE, text=True, errors="replace")
    for line in journal.stdout:
        try:
            handle(json.loads(line), alarm)
        except ValueError:
            pass
    raise SystemExit("journal stream ended")


def boot():
    marker = Path("/run/boot-logger/booted")
    if marker.exists():
        return
    run("nmcli", "radio", "wifi", "on")
    run("nm-online", "-q", "-t", "10")
    record("BOOT")
    marker.touch()


if __name__ == "__main__":
    release()
    for target in (sender, resolver, boot):
        threading.Thread(target=target, daemon=True).start()
    watch_logins()
PYTHON
chmod 700 "$BIN"

# ---------------------------------------------------------------------------
# Systemd unit (unchanged)
# ---------------------------------------------------------------------------
cat > "$UNIT" <<EOF
[Unit]
Description=Boot logger and failed-login alert
Wants=NetworkManager.service
After=NetworkManager.service

[Service]
ExecStart=$BIN
Restart=always
RestartSec=5
UMask=0077
RuntimeDirectory=boot-logger
RuntimeDirectoryPreserve=yes
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=read-only
PrivateTmp=yes
ReadWritePaths=$STATE
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
RestrictSUIDSGID=yes
LockPersonality=yes
CapabilityBoundingSet=CAP_NET_RAW CAP_NET_ADMIN CAP_SETUID CAP_SETGID

[Install]
WantedBy=multi-user.target
EOF

# PAM hooks (unchanged)
remove_hooks
for name in $PAMS; do
    file="/etc/pam.d/$name"
    if [ -f "$file" ] && grep -q '^@include common-auth' "$file"; then
        sed -i "/^@include common-auth/a $HOOK" "$file"
        echo "Login watch added: $name"
    fi
done

systemctl daemon-reload
systemctl enable --now boot-logger.service
echo "Installed. Watch: sudo journalctl -u boot-logger -f"
