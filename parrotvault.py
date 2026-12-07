#!/usr/bin/env python3
"""ParrotVault - list installed tools/programs and back them up as a re-installable bundle.

Sources: apt, snap, flatpak, pipx, pip (user), npm (global).
Backup = tar.gz containing manifest.json + a standalone restore.sh.
"""
import argparse
import glob
import gzip
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.parse
import urllib.request

VERSION = "3.0.0"
SOURCES = ["apt", "snap", "flatpak", "pipx", "pip", "npm"]


# ---------------------------------------------------------------- helpers
def run(cmd, timeout=180):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.stdout if r.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def have(cmd):
    return shutil.which(cmd) is not None


def os_info():
    info = {}
    try:
        with open("/etc/os-release") as f:
            for line in f:
                if "=" in line:
                    k, v = line.strip().split("=", 1)
                    info[k] = v.strip('"')
    except OSError:
        pass
    return {
        "id": info.get("ID", "unknown"),
        "name": info.get("PRETTY_NAME", "unknown"),
        "version": info.get("VERSION_ID", ""),
        "arch": run(["dpkg", "--print-architecture"]).strip() or os.uname().machine,
    }


# ---------------------------------------------------------------- collectors
# ---- which packages did the USER install after the OS was installed?
_PKG_RE = re.compile(r"([^\s,()]+) \(([^)]*)\)")


def _read_text(path):
    try:
        if path.endswith(".gz"):
            with gzip.open(path, "rt", errors="replace") as f:
                return f.read()
        with open(path, errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def _rotated(directory, base):
    """Log files oldest -> newest (history.log.3.gz, .2.gz, .1.gz, history.log)."""
    def key(p):
        m = re.search(r"\.(\d+)(\.gz)?$", p)
        return -int(m.group(1)) if m else 1
    return sorted(glob.glob(os.path.join(directory, base + "*")), key=key)


def apt_user_installs(log_dir="/var/log/apt"):
    """Packages explicitly requested through apt (not auto-installed dependencies).
    Returns (user, seen): user = {name: {"date", "cmd"}} still-installed requests, seen = every name apt ever installed."""
    user, seen = {}, set()
    for path in _rotated(log_dir, "history.log"):
        for block in _read_text(path).split("\n\n"):
            date = cmd = ""
            for line in block.splitlines():
                if line.startswith("Start-Date:"):
                    date = line.split(":", 1)[1].strip()
                elif line.startswith("Commandline:"):
                    cmd = line.split(":", 1)[1].strip()
                elif line.startswith(("Install:", "Reinstall:")):
                    for name, info in _PKG_RE.findall(line.split(":", 1)[1]):
                        name = name.split(":")[0]
                        seen.add(name)
                        if "automatic" not in info:
                            user[name] = {"date": date, "cmd": cmd}
                elif line.startswith(("Remove:", "Purge:")):
                    for name, _ in _PKG_RE.findall(line.split(":", 1)[1]):
                        user.pop(name.split(":")[0], None)
    return user, seen


def os_install_time():
    """Best guess of when the operating system itself was installed."""
    for p in ("/var/log/installer", "/etc/machine-id", "/etc/hostname"):
        try:
            return os.stat(p).st_mtime
        except OSError:
            continue
    return None


def dpkg_user_installs(skip, baseline, log_dir="/var/log"):
    """Packages installed with dpkg -i / a double-clicked .deb after the OS install (not seen by apt)."""
    res = {}
    if baseline is None:
        return res
    rx = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) install (\S+) <none> (\S+)")
    for path in _rotated(log_dir, "dpkg.log"):
        for line in _read_text(path).splitlines():
            m = rx.match(line)
            if not m:
                continue
            ts = time.mktime(time.strptime(m.group(1), "%Y-%m-%d %H:%M:%S"))
            name = m.group(2).split(":")[0]
            if ts > baseline + 86400 and name not in skip:
                res[name] = {"date": m.group(1), "cmd": "dpkg -i"}
    return res


def list_apt(mode="user"):
    """mode: 'user'   = only what was installed after the OS install (default)
             'system' = every manually-installed package (includes the distro's own tools)
             'all'    = everything, including automatic dependencies"""
    manual = set(run(["apt-mark", "showmanual"]).split())
    user, seen = apt_user_installs()
    user.update(dpkg_user_installs(seen, os_install_time()))
    out = run(["dpkg-query", "-W", "-f=${Package}\t${Version}\t${binary:Summary}\n"])
    items = []
    for line in out.splitlines():
        p = line.split("\t")
        if len(p) < 3:
            continue
        name = p[0]
        is_user = name in user and name in manual
        if mode == "user" and not is_user:
            continue
        if mode == "system" and name not in manual:
            continue
        items.append({"source": "apt", "name": name, "version": p[1], "desc": p[2],
                      "date": user.get(name, {}).get("date", ""), "origin": "user" if is_user else "system"})
    return items


def is_snap_base(name):
    return name in {"core", "snapd", "bare", "gtk-common-themes"} or name.startswith(("core", "gnome-", "mesa-"))


def list_snap(bases=False):
    items = []
    for line in run(["snap", "list"]).splitlines()[1:]:
        p = line.split()
        if len(p) < 4:
            continue
        name = p[0]
        if is_snap_base(name) != bases:
            continue
        items.append({"source": "snap", "name": name, "version": p[1], "desc": "",
                      "classic": "classic" in line})
    return items


def list_flatpak():
    items = []
    out = run(["flatpak", "list", "--app", "--columns=application,version,origin"])
    for line in out.splitlines():
        p = line.split("\t")
        if p and p[0]:
            items.append({"source": "flatpak", "name": p[0],
                          "version": p[1] if len(p) > 1 else "", "desc": "",
                          "origin": p[2] if len(p) > 2 and p[2] else "flathub"})
    return items


def list_pipx():
    out = run(["pipx", "list", "--json"])
    items = []
    try:
        for name, v in json.loads(out).get("venvs", {}).items():
            ver = v.get("metadata", {}).get("main_package", {}).get("package_version", "")
            items.append({"source": "pipx", "name": name, "version": ver, "desc": ""})
    except (ValueError, AttributeError):
        pass
    return items


def list_pip():
    pip = "pip3" if have("pip3") else "pip"
    out = run([pip, "list", "--user", "--format=json"])
    items = []
    try:
        for p in json.loads(out):
            items.append({"source": "pip", "name": p["name"], "version": p["version"], "desc": ""})
    except (ValueError, KeyError):
        pass
    return items


def list_npm():
    out = run(["npm", "ls", "-g", "--depth=0", "--json"])
    items = []
    try:
        for name, v in json.loads(out).get("dependencies", {}).items():
            if name in ("npm", "corepack"):
                continue
            items.append({"source": "npm", "name": name, "version": v.get("version", ""), "desc": ""})
    except (ValueError, AttributeError):
        pass
    return items


def collect(mode="user", only=None):
    only = only or SOURCES
    fns = {
        "apt": (lambda: list_apt(mode), "dpkg-query"),
        "snap": (list_snap, "snap"),
        "flatpak": (list_flatpak, "flatpak"),
        "pipx": (list_pipx, "pipx"),
        "pip": (list_pip, "pip3"),
        "npm": (list_npm, "npm"),
    }
    items = []
    for src in only:
        fn, binary = fns[src]
        if have(binary) or (src == "pip" and have("pip")):
            items += fn()
    return items


# ---------------------------------------------------------------- selection UI
def parse_selection(text, n):
    text = text.strip().lower()
    if text in ("all", "a", "*"):
        return set(range(1, n + 1))
    res = set()
    for part in text.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-", 1)
            res.update(range(int(a), int(b) + 1))
        else:
            res.add(int(part))
    return {i for i in res if 1 <= i <= n}


def print_items(view):
    last = None
    for i, it in enumerate(view, 1):
        if it["source"] != last:
            print(f"\n=== {it['source'].upper()} ===")
            last = it["source"]
        print(f"{i:4}. {it['name']:<36} {it['version'][:20]:<20} {it.get('date', '')[:10]:<10} {it['desc'][:44]}")


def pick(items):
    view = items
    while True:
        print_items(view)
        print("\nSelect: numbers (1-5,9) | all | source name (apt/snap/...) | /text to filter | /  to reset | q to quit")
        ans = input("> ").strip()
        if ans.lower() in ("q", "quit", "exit"):
            return None
        if ans.startswith("/"):
            term = ans[1:].strip().lower()
            view = [i for i in items if term in i["name"].lower() or term in i["desc"].lower()] if term else items
            continue
        if ans.lower() in SOURCES:
            return [i for i in view if i["source"] == ans.lower()]
        try:
            idx = parse_selection(ans, len(view))
        except ValueError:
            print("Invalid input.")
            continue
        if idx:
            return [view[i - 1] for i in sorted(idx)]
        print("Nothing selected.")


# ---------------------------------------------------------------- details & Arabic translation
def parse_stanza(text):
    d, key = {}, None
    for line in text.splitlines():
        if line[:1] in (" ", "\t") and key:
            d[key] += "\n" + ("" if line.strip() == "." else line.strip())
        elif ":" in line:
            key, val = line.split(":", 1)
            key = key.strip()
            d[key] = val.strip()
    return d


def get_details(it):
    """Details of one item as an ordered dict with stable keys (the GUI localizes the labels)."""
    d = {"name": it["name"], "version": it["version"], "source": it["source"]}
    if it.get("date"):
        d["date"] = it["date"]
    if it.get("cmd"):
        d["cmd"] = it["cmd"]
    src, name = it["source"], it["name"]
    if src == "apt":
        f = parse_stanza(run(["dpkg-query", "-s", name]))
        if f.get("Installed-Size", "").isdigit():
            kb = int(f["Installed-Size"])
            d["size"] = f"{kb / 1024:.1f} MB" if kb >= 1024 else f"{kb} KB"
        for k, key in (("Section", "section"), ("Homepage", "homepage"), ("Maintainer", "maintainer")):
            if f.get(k):
                d[key] = f[k]
        if f.get("Depends"):
            d["depends"] = f["Depends"]
        d["description"] = f.get("Description", it.get("desc", ""))
    elif src == "snap":
        txt = run(["snap", "info", name])
        info = {}
        for line in txt.splitlines():
            m = re.match(r"^(\w[\w-]*):\s*(.*)$", line)
            if m:
                info[m.group(1)] = m.group(2)
        if info.get("publisher"):
            d["maintainer"] = info["publisher"]
        desc = info.get("summary", "")
        m = re.search(r"^description: \|\n((?:  .*\n?)+)", txt, re.M)
        if m:
            desc += "\n" + "\n".join(x.strip() for x in m.group(1).splitlines())
        d["description"] = desc.strip()
    elif src == "flatpak":
        first = run(["flatpak", "info", name]).strip().splitlines()
        d["description"] = first[0] if first else ""
    elif src in ("pip", "pipx"):
        f = parse_stanza(run(["pip3" if have("pip3") else "pip", "show", name]))
        d["description"] = f.get("Summary", "")
        if f.get("Home-page"):
            d["homepage"] = f["Home-page"]
        if f.get("Requires"):
            d["depends"] = f["Requires"]
    elif src == "npm":
        root = run(["npm", "root", "-g"]).strip()
        try:
            with open(os.path.join(root, name, "package.json")) as fh:
                pj = json.load(fh)
            d["description"] = pj.get("description", "")
            if pj.get("homepage"):
                d["homepage"] = pj["homepage"]
        except (OSError, ValueError):
            pass
    d.setdefault("description", "")
    return d


_TR_CACHE = os.path.join(os.path.expanduser("~"), ".cache", "parrotvault", "ar.json")


def translate_ar(text, timeout=8):
    """English -> Arabic through the public Google Translate web endpoint (unofficial, needs internet, tiny request).
    Returns None when offline/failed. Results are cached on disk so each text is translated only once."""
    text = (text or "").strip()
    if not text:
        return ""
    try:
        with open(_TR_CACHE) as f:
            cache = json.load(f)
    except (OSError, ValueError):
        cache = {}
    if text in cache:
        return cache[text]
    url = ("https://translate.googleapis.com/translate_a/single?client=gtx&sl=auto&tl=ar&dt=t&q="
           + urllib.parse.quote(text[:4500]))
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8"))
        out = "".join(seg[0] for seg in data[0] if seg and seg[0])
    except Exception:  # noqa: BLE001 - offline, blocked, bad JSON... just fall back to English
        return None
    if out:
        cache[text] = out
        try:
            os.makedirs(os.path.dirname(_TR_CACHE), exist_ok=True)
            with open(_TR_CACHE, "w") as f:
                json.dump(cache, f, ensure_ascii=False)
        except OSError:
            pass
    return out or None


# ---------------------------------------------------------------- offline payload collectors
def installed_map():
    """Installed dpkg packages keyed by name (name:arch for foreign arch)."""
    native = run(["dpkg", "--print-architecture"]).strip()
    out = run(["dpkg-query", "-W", "-f=${Package}\t${Architecture}\t${Version}\t${Essential}\t${db:Status-Abbrev}\n"])
    m = {}
    for line in out.splitlines():
        p = line.split("\t")
        if len(p) < 5 or not p[4].startswith("ii"):
            continue
        key = p[0] if p[1] in (native, "all") else f"{p[0]}:{p[1]}"
        m[key] = {"name": p[0], "arch": p[1], "version": p[2], "essential": p[3] == "yes"}
    return m


def apt_closure(names, include_essential=False):
    """Selected packages + all their (installed) dependencies."""
    inst = installed_map()
    out = run(["apt-cache", "depends", "--recurse", "--no-recommends", "--no-suggests", "--no-conflicts",
               "--no-breaks", "--no-replaces", "--no-enhances"] + names, timeout=900)
    wanted = set(names)
    for line in out.splitlines():
        if line and not line[0].isspace() and not line.startswith("<"):
            wanted.add(line.strip())
    res = {}
    for n in wanted:
        info = inst.get(n)
        if not info:
            continue
        if info["essential"] and n not in names and not include_essential:
            continue
        res[n] = info
    return res


def fetch_deb(key, info, dest):
    enc = info["version"].replace(":", "%3a")
    cached = f"/var/cache/apt/archives/{info['name']}_{enc}_{info['arch']}.deb"
    if os.path.exists(cached):
        shutil.copy(cached, dest)
        return True
    r = subprocess.run(["apt-get", "download", f"{key}={info['version']}"], cwd=dest,
                       capture_output=True, timeout=900)
    if r.returncode == 0:
        return True
    if have("dpkg-repack") and os.geteuid() == 0:  # rebuild from installed files (no network)
        return subprocess.run(["dpkg-repack", key], cwd=dest, capture_output=True).returncode == 0
    return False


def write_packages_index(debdir):
    """Create a flat-repo 'Packages' file so apt can resolve dependencies offline."""
    import hashlib
    entries = []
    for f in sorted(os.listdir(debdir)):
        if not f.endswith(".deb"):
            continue
        path = os.path.join(debdir, f)
        ctrl = run(["dpkg-deb", "-f", path]).rstrip("\n")
        if not ctrl:
            continue
        h = hashlib.sha256()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
        entries.append(f"{ctrl}\nFilename: ./{f}\nSize: {os.path.getsize(path)}\nSHA256: {h.hexdigest()}")
    with open(os.path.join(debdir, "Packages"), "w") as fh:
        fh.write("\n\n".join(entries) + "\n")


def backup_apt(items, work, include_essential, failures):
    from concurrent.futures import ThreadPoolExecutor
    debdir = os.path.join(work, "debs")
    os.makedirs(debdir)
    closure = apt_closure([i["name"] for i in items], include_essential)
    print(f"[apt] {len(items)} selected + dependencies = {len(closure)} packages to collect")
    done = 0

    def job(kv):
        return kv[0], fetch_deb(kv[0], kv[1], debdir)

    with ThreadPoolExecutor(max_workers=4) as ex:
        for key, ok in ex.map(job, closure.items()):
            done += 1
            if not ok:
                failures.append(f"apt: {key}")
            print(f"\r[apt] {done}/{len(closure)}", end="", flush=True)
    print()
    write_packages_index(debdir)


def backup_snaps(items, work, failures):
    d = os.path.join(work, "snaps")
    os.makedirs(d)
    bases = [b["name"] for b in list_snap(bases=True)]
    for name in bases + [i["name"] for i in items]:
        print(f"[snap] downloading {name}")
        r = subprocess.run(["snap", "download", name], cwd=d, capture_output=True, text=True)
        if r.returncode != 0:
            failures.append(f"snap: {name}")
    return bases


def backup_flatpaks(items, work, failures):
    d = os.path.join(work, "flatpak")
    os.makedirs(d)
    repos = [r for r in ("/var/lib/flatpak/repo", os.path.expanduser("~/.local/share/flatpak/repo")) if os.path.isdir(r)]

    def bundle(spec, out, runtime):
        if os.path.exists(out):
            return True
        parts = spec.strip().split("/")
        if runtime:  # id/arch/branch
            name, arch, branch = parts[-3:]
        else:        # app/id/arch/branch
            name, arch, branch = parts[-3:]
        for repo in repos:
            cmd = ["flatpak", "build-bundle", f"--arch={arch}"] + (["--runtime"] if runtime else []) + [repo, out, name, branch]
            if subprocess.run(cmd, capture_output=True).returncode == 0:
                return True
        return False

    for it in items:
        app = it["name"]
        print(f"[flatpak] bundling {app}")
        rt = run(["flatpak", "info", "--show-runtime", app]).strip()
        ref = run(["flatpak", "info", "--show-ref", app]).strip()
        if rt and not bundle(rt, os.path.join(d, f"0-rt-{rt.replace('/', '_')}.flatpak"), True):
            failures.append(f"flatpak runtime: {rt}")
        if not (ref and bundle(ref, os.path.join(d, f"1-app-{app}.flatpak"), False)):
            failures.append(f"flatpak: {app}")


def backup_pip(items, work, failures):
    d = os.path.join(work, "pip")
    os.makedirs(d, exist_ok=True)
    pip = "pip3" if have("pip3") else "pip"
    for it in items:
        spec = f"{it['name']}=={it['version']}" if it["version"] else it["name"]
        print(f"[{it['source']}] downloading {spec}")
        r = subprocess.run([pip, "download", "--dest", d, spec], capture_output=True)
        if r.returncode != 0:
            failures.append(f"{it['source']}: {spec}")


def backup_npm(items, work, failures):
    cache = os.path.join(work, "npm-cache")
    os.makedirs(cache)
    with tempfile.TemporaryDirectory() as tmp:
        for it in items:
            spec = f"{it['name']}@{it['version']}" if it["version"] else it["name"]
            print(f"[npm] caching {spec}")
            r = subprocess.run(["npm", "install", "--prefix", tmp, "--cache", cache, "--no-audit", "--no-fund", spec],
                               capture_output=True)
            if r.returncode != 0:
                failures.append(f"npm: {spec}")


# ---------------------------------------------------------------- backup
RESTORE_TEMPLATE = r'''#!/usr/bin/env bash
# Generated by ParrotVault @VERSION@ on @DATE@  (mode: @MODE@)
# Usage: ./restore.sh [sources]   e.g. ./restore.sh apt,snap   (default: all)
# Works OFFLINE when the backup contains payload folders (debs/, snaps/, ...).
DIR="$(cd "$(dirname "$0")" && pwd)"
ONLY="${1:-apt,snap,flatpak,pipx,pip,npm}"
want() { [[ ",$ONLY," == *",$1,"* ]]; }
FAILED="$PWD/restore-failed.log"; : > "$FAILED"
SUDO=""; [ "$(id -u)" -ne 0 ] && SUDO="sudo"

APT=(@APT@)
SNAPBASE=(@SNAPBASE@)
SNAP=(@SNAP@)
FLATPAK=(@FLATPAK@)
PIPX=(@PIPX@)
PIP=(@PIP@)
NPM=(@NPM@)

# ---------------- apt
if want apt && [ ${#APT[@]} -gt 0 ]; then
  echo ">>> apt"
  if [ -f "$DIR/debs/Packages" ]; then
    echo "(offline: using packages stored in the backup)"
    T="$(mktemp -d)"; mkdir -p "$T/lists/partial" "$T/cache/archives/partial"
    ln -s "$DIR/debs" "$T/debs"
    echo "deb [trusted=yes] file:$T/debs ./" > "$T/local.list"
    APTO=(-o Dir::Etc::sourcelist="$T/local.list" -o Dir::Etc::sourceparts=/dev/null
          -o Dir::State::lists="$T/lists" -o Dir::Cache="$T/cache"
          -o APT::Sandbox::User=root -o Acquire::Languages=none)
    $SUDO apt-get "${APTO[@]}" update
    if ! $SUDO apt-get "${APTO[@]}" install -y --no-install-recommends "${APT[@]}"; then
      for p in "${APT[@]}"; do
        $SUDO apt-get "${APTO[@]}" install -y --no-install-recommends "$p" || echo "apt: $p (install failed)" >> "$FAILED"
      done
    fi
    $SUDO rm -rf "$T"
  else
    echo "(online: no offline payload in this backup)"
    $SUDO apt-get update
    OK=()
    for p in "${APT[@]}"; do
      if apt-cache show "$p" >/dev/null 2>&1; then OK+=("$p"); else echo "apt: $p (not in repos)" >> "$FAILED"; fi
    done
    if [ ${#OK[@]} -gt 0 ] && ! $SUDO apt-get install -y "${OK[@]}"; then
      for p in "${OK[@]}"; do $SUDO apt-get install -y "$p" || echo "apt: $p (install failed)" >> "$FAILED"; done
    fi
  fi
fi

# ---------------- snap
snap_local() {
  local n="$1" f="$2" s a
  s="$(ls "$DIR"/snaps/"${n}"_*.snap 2>/dev/null | tail -n1)"
  [ -n "$s" ] || return 1
  a="${s%.snap}.assert"
  [ -f "$a" ] && $SUDO snap ack "$a"
  $SUDO snap install "$s" $f
}
if want snap && [ ${#SNAP[@]} -gt 0 ]; then
  echo ">>> snap"
  for n in "${SNAPBASE[@]}"; do snap_local "$n" "" || true; done
  for e in "${SNAP[@]}"; do
    n="${e%%:*}"; f=""; [[ "$e" == *:classic ]] && f="--classic"
    snap_local "$n" "$f" || $SUDO snap install "$n" $f || echo "snap: $n" >> "$FAILED"
  done
fi

# ---------------- flatpak
if want flatpak && [ ${#FLATPAK[@]} -gt 0 ]; then
  echo ">>> flatpak"
  for b in "$DIR"/flatpak/0-rt-*.flatpak; do [ -f "$b" ] && { flatpak install -y --bundle "$b" || echo "flatpak runtime: $b" >> "$FAILED"; }; done
  for e in "${FLATPAK[@]}"; do
    app="${e##*|}"
    if [ -f "$DIR/flatpak/1-app-$app.flatpak" ]; then
      flatpak install -y --bundle "$DIR/flatpak/1-app-$app.flatpak" || echo "flatpak: $app" >> "$FAILED"
    else
      flatpak install -y "${e%%|*}" "$app" || echo "flatpak: $app" >> "$FAILED"
    fi
  done
fi

# ---------------- pipx / pip
PIPARGS=()
[ -d "$DIR/pip" ] && PIPARGS=(--no-index --find-links "$DIR/pip")
if want pipx && [ ${#PIPX[@]} -gt 0 ]; then
  echo ">>> pipx"
  for p in "${PIPX[@]}"; do
    if [ ${#PIPARGS[@]} -gt 0 ]; then pipx install --pip-args="--no-index --find-links=$DIR/pip" "$p"; else pipx install "$p"; fi \
      || echo "pipx: $p" >> "$FAILED"
  done
fi
if want pip && [ ${#PIP[@]} -gt 0 ]; then
  echo ">>> pip"
  for p in "${PIP[@]}"; do
    pip3 install --user --break-system-packages "${PIPARGS[@]}" "$p" 2>/dev/null \
      || pip3 install --user "${PIPARGS[@]}" "$p" || echo "pip: $p" >> "$FAILED"
  done
fi

# ---------------- npm
if want npm && [ ${#NPM[@]} -gt 0 ]; then
  echo ">>> npm"
  for p in "${NPM[@]}"; do
    if [ -d "$DIR/npm-cache" ]; then $SUDO npm install -g --offline --cache "$DIR/npm-cache" "$p"; else $SUDO npm install -g "$p"; fi \
      || echo "npm: $p" >> "$FAILED"
  done
fi

echo
if [ -s "$FAILED" ]; then echo "Some items failed, see: $FAILED"; cat "$FAILED"; else echo "All done."; rm -f "$FAILED"; fi
'''


def build_restore_script(selected, snap_bases, offline):
    def arr(src, fmt):
        return " ".join(shlex.quote(fmt(i)) for i in selected if i["source"] == src)

    repl = {
        "@VERSION@": VERSION,
        "@DATE@": time.strftime("%Y-%m-%d %H:%M"),
        "@MODE@": "offline" if offline else "list-only",
        "@APT@": arr("apt", lambda i: i["name"]),
        "@SNAPBASE@": " ".join(shlex.quote(b) for b in snap_bases),
        "@SNAP@": arr("snap", lambda i: i["name"] + (":classic" if i.get("classic") else "")),
        "@FLATPAK@": arr("flatpak", lambda i: f"{i.get('origin', 'flathub')}|{i['name']}"),
        "@PIPX@": arr("pipx", lambda i: f"{i['name']}=={i['version']}" if i["version"] else i["name"]),
        "@PIP@": arr("pip", lambda i: f"{i['name']}=={i['version']}"),
        "@NPM@": arr("npm", lambda i: f"{i['name']}@{i['version']}" if i["version"] else i["name"]),
    }
    script = RESTORE_TEMPLATE
    for k, v in repl.items():
        script = script.replace(k, v)
    return script


RUN_HEADER = r"""#!/bin/bash
# ParrotVault self-installing backup | host: @HOST@ | @DATE@ | @COUNT@ items
# Double-click it (choose "Run in Terminal"), or run:   bash THIS_FILE
# Only extract the files:                               bash THIS_FILE --extract DIR
PV_OFFSET=0000000000
SELF="$(readlink -f "$0")"

if [ "${1:-}" = "--extract" ]; then
  mkdir -p "${2:?target directory}" && tail -c +$((10#$PV_OFFSET+1)) "$SELF" | tar -x -C "$2" && echo "Extracted to $2"
  exit $?
fi

# Started from a file manager (no terminal)? Re-open inside a terminal so the user sees progress.
if [ ! -t 1 ] && [ -z "${PV_IN_TERM:-}" ]; then
  export PV_IN_TERM=1
  for t in x-terminal-emulator mate-terminal gnome-terminal xfce4-terminal konsole qterminal lxterminal xterm; do
    command -v "$t" >/dev/null 2>&1 || continue
    case "$t" in
      gnome-terminal) exec "$t" -- bash "$SELF" "$@" ;;
      mate-terminal|xfce4-terminal) exec "$t" -e "bash '$SELF' $*" ;;
      *) exec "$t" -e bash "$SELF" "$@" ;;
    esac
  done
fi

echo "=============================================="
echo " ParrotVault - installer"
echo " Backup of: @HOST@  (@DATE@)  -  @COUNT@ items"
echo "=============================================="
if [ "${PV_YES:-}" != "1" ]; then
  read -r -p "Install now? [Y/n] " ans
  case "${ans:-y}" in [Yy]*) ;; *) echo "Cancelled."; exit 0 ;; esac
fi

TMP="$(mktemp -d "${TMPDIR:-/var/tmp}/parrotvault-XXXXXX")" || exit 1
trap 'rm -rf "$TMP"' EXIT
echo "Extracting files (needs free disk space about the size of this file)..."
tail -c +$((10#$PV_OFFSET+1)) "$SELF" | tar -x -C "$TMP" || { echo "Extraction failed."; read -r -p "Press Enter to close..." _; exit 1; }
cd "$(dirname "$SELF")"
bash "$TMP/restore.sh" "$@"
RC=$?
echo
read -r -p "Press Enter to close..." _
exit $RC
"""

INSTALL_TXT = """\
طريقة تثبيت النسخة الاحتياطية (ParrotVault)
===========================================
الملف: {name}
أُنشئت من جهاز: {host}  ({date})
عدد الأدوات: {count}

الطريقة 1 (الأسهل): اضغط على الملف ضغطتين بالماوس واختر "Run in Terminal" / "تشغيل في الطرفية".
    إن لم يعمل: كليك يمين > خصائص > صلاحيات > فعّل "السماح بتنفيذ الملف كبرنامج".

الطريقة 2 (الطرفية):
    bash "{name}"

تثبيت مصدر واحد فقط (مثلاً apt):
    bash "{name}" apt

فك الملفات فقط بدون تثبيت:
    bash "{name}" --extract مجلد

الواجهة الرسومية (إن كان ParrotVault مثبتاً): افتحه > تبويب "استرجاع" > اختر هذا الملف.

ملاحظات:
- النسخة الكاملة لا تحتاج إنترنت. تحتاج مساحة فارغة تقارب حجم الملف في /var/tmp أثناء التثبيت.
- سيطلب النظام كلمة مرور المدير (sudo).
- ما لم يمكن تثبيته على هذا النظام يُسجَّل في ملف restore-failed.log بجوار هذا الملف.
"""


def make_backup(selected, out=None, offline=True, include_essential=False, fmt="run"):
    host = socket.gethostname()
    stamp = time.strftime("%Y%m%d-%H%M")
    out = out or f"parrotvault-{host}-{stamp}.{'run' if fmt == 'run' else 'tar'}"
    out_abs = os.path.abspath(out)
    work = tempfile.mkdtemp(prefix=".pv-work-", dir=os.path.dirname(out_abs))  # next to output, not in RAM /tmp
    failures, snap_bases = [], []
    try:
        if offline:
            by = {s: [i for i in selected if i["source"] == s] for s in SOURCES}
            if by["apt"]:
                backup_apt(by["apt"], work, include_essential, failures)
            if by["snap"]:
                snap_bases = backup_snaps(by["snap"], work, failures)
            if by["flatpak"]:
                backup_flatpaks(by["flatpak"], work, failures)
            if by["pip"] or by["pipx"]:
                backup_pip(by["pip"] + by["pipx"], work, failures)
            if by["npm"]:
                backup_npm(by["npm"], work, failures)

        manifest = {"tool": "parrotvault", "version": VERSION, "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
                    "host": host, "system": os_info(), "offline": offline, "items": selected,
                    "snap_bases": snap_bases, "download_failures": failures}
        with open(os.path.join(work, "manifest.json"), "w") as f:
            json.dump(manifest, f, indent=2, ensure_ascii=False)
        rs = os.path.join(work, "restore.sh")
        with open(rs, "w") as f:
            f.write(build_restore_script(selected, snap_bases, offline))
        os.chmod(rs, 0o755)

        print("Packing archive...")
        date = time.strftime("%Y-%m-%d %H:%M")
        with open(out_abs, "wb") as fh:
            if fmt == "run":
                head = (RUN_HEADER.replace("@HOST@", host).replace("@DATE@", date)
                        .replace("@COUNT@", str(len(selected)))).encode("utf-8")
                head = head.replace(b"PV_OFFSET=0000000000", b"PV_OFFSET=%010d" % len(head), 1)
                fh.write(head)
                tar = tarfile.open(fileobj=fh, mode="w|")
            else:
                tar = tarfile.open(fileobj=fh, mode="w|")
            with tar:
                for name in sorted(os.listdir(work)):
                    tar.add(os.path.join(work, name), arcname=name)
        if fmt == "run":
            os.chmod(out_abs, 0o755)
            note = out_abs + ".INSTALL.txt"
            with open(note, "w", encoding="utf-8") as f:
                f.write(INSTALL_TXT.format(name=os.path.basename(out_abs), host=host, date=date, count=len(selected)))
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return out_abs, failures


def open_archive(path):
    """Open a .tar / .tar.gz or a self-installing .run (tar payload appended after a shell header)."""
    f = open(path, "rb")
    head = f.read(65536)
    m = re.search(rb"PV_OFFSET=(\d{10})", head) if head.startswith(b"#!") else None
    f.seek(int(m.group(1)) if m else 0)
    return f, tarfile.open(fileobj=f, mode="r|*")


def safe_extract(tar, dest):
    base = os.path.realpath(dest)
    for m in tar:  # streaming: validate every entry right before extracting it
        target = os.path.realpath(os.path.join(dest, m.name))
        if not (target == base or target.startswith(base + os.sep)):
            sys.exit(f"Unsafe path in archive: {m.name}")
        if m.issym() or m.islnk() or m.isdev():
            sys.exit(f"Unsafe entry in archive: {m.name}")
        tar.extract(m, dest)


def restore(archive, only):
    archive = os.path.abspath(archive)
    work = tempfile.mkdtemp(prefix=".pv-restore-", dir=os.path.dirname(archive))
    try:
        f, tar = open_archive(archive)
        with f, tar:
            safe_extract(tar, work)
        with open(os.path.join(work, "manifest.json")) as fh:
            mf = json.load(fh)
        print(f"Backup from {mf['host']} ({mf['system']['name']}, {mf['system']['arch']}) - "
              f"{len(mf['items'])} items - {'offline' if mf.get('offline') else 'list-only'}")
        here = os_info()
        if mf["system"]["arch"] != here["arch"]:
            print(f"WARNING: backup arch {mf['system']['arch']} != this system {here['arch']}; binary packages may not install.")
        if mf["system"]["id"] != here["id"]:
            print("NOTE: different OS - incompatible packages will be reported at the end.")
        subprocess.call(["bash", os.path.join(work, "restore.sh"), only or ",".join(SOURCES)], cwd=os.getcwd())
    finally:
        shutil.rmtree(work, ignore_errors=True)


# ---------------------------------------------------------------- CLI
def main():
    ap = argparse.ArgumentParser(prog="parrotvault", description="List and back up installed tools.")
    ap.add_argument("--version", action="version", version=VERSION)
    sub = ap.add_subparsers(dest="cmd")

    p_list = sub.add_parser("list", help="list installed tools")
    p_list.add_argument("--system", action="store_true", help="also show tools that came with the OS")
    p_list.add_argument("--all", action="store_true", help="show every apt package incl. automatic dependencies")
    p_list.add_argument("--source", help="comma list: " + ",".join(SOURCES))
    p_list.add_argument("--json", action="store_true")

    p_bk = sub.add_parser("backup", help="create a backup (interactive selection by default)")
    p_bk.add_argument("--system", action="store_true", help="also show tools that came with the OS")
    p_bk.add_argument("--all", action="store_true", help="show every apt package incl. automatic dependencies")
    p_bk.add_argument("--format", choices=["run", "tar"], default="run",
                      help="run = self-installing file (double-click). tar = plain archive")
    p_bk.add_argument("--source", help="comma list: " + ",".join(SOURCES))
    p_bk.add_argument("--everything", action="store_true", help="back up everything without asking")
    p_bk.add_argument("-o", "--output")
    p_bk.add_argument("--light", action="store_true",
                      help="list-only backup (tiny file, needs internet on restore). Default is FULL offline backup")
    p_bk.add_argument("--include-essential", action="store_true",
                      help="also bundle Essential base packages (bigger; for very different target systems)")

    p_rs = sub.add_parser("restore", help="install everything from a backup")
    p_rs.add_argument("archive")
    p_rs.add_argument("--only", help="comma list of sources to restore")

    args = ap.parse_args()
    if args.cmd is None:
        args = ap.parse_args(["backup"])

    if args.cmd == "restore":
        restore(args.archive, args.only)
        return

    only = args.source.split(",") if args.source else None
    if only and not set(only) <= set(SOURCES):
        sys.exit("Unknown source. Valid: " + ", ".join(SOURCES))
    items = collect("all" if args.all else "system" if args.system else "user", only)
    if not items:
        sys.exit("Nothing found. (Only tools installed AFTER the OS install are shown; use --system to include the OS tools.)")

    if args.cmd == "list":
        if args.json:
            print(json.dumps(items, indent=2, ensure_ascii=False))
        else:
            print_items(items)
            print(f"\nTotal: {len(items)}")
        return

    selected = items if args.everything else pick(items)
    if not selected:
        print("Cancelled.")
        return
    if not args.light:
        print("\nFull offline backup: this step needs internet ONCE to collect the files "
              "(packages already in the apt cache are reused).")
    path, failures = make_backup(selected, args.output, offline=not args.light,
                                 include_essential=args.include_essential, fmt=args.format)
    size = os.path.getsize(path) / 1048576
    print(f"\nBackup created: {path}  ({len(selected)} items, {size:.1f} MB)")
    if failures:
        print(f"WARNING: {len(failures)} item(s) could not be collected (they will install online if possible):")
        for f in failures[:30]:
            print("  -", f)
    if args.format == "run":
        print(f"Install on any Debian-based system: double-click the file (Run in Terminal) or:  bash '{path}'")
    else:
        print(f"Restore with:   parrotvault restore {path}")


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        print("\nAborted.")
