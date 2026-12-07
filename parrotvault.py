#!/usr/bin/env python3
"""ParrotVault - list installed tools/programs and back them up as a re-installable bundle.

Sources: apt, snap, flatpak, pipx, pip (user), npm (global).
Backup = tar.gz containing manifest.json + a standalone restore.sh.
"""
import argparse
import json
import os
import shlex
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import time

VERSION = "2.0.0"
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
def list_apt(show_all=False):
    manual = set(run(["apt-mark", "showmanual"]).split())
    out = run(["dpkg-query", "-W", "-f=${Package}\t${Version}\t${binary:Summary}\n"])
    items = []
    for line in out.splitlines():
        p = line.split("\t")
        if len(p) < 3:
            continue
        if not show_all and p[0] not in manual:
            continue
        items.append({"source": "apt", "name": p[0], "version": p[1], "desc": p[2]})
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


def collect(show_all=False, only=None):
    only = only or SOURCES
    fns = {
        "apt": (lambda: list_apt(show_all), "dpkg-query"),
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
        print(f"{i:4}. {it['name']:<40} {it['version'][:22]:<22} {it['desc'][:50]}")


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


def make_backup(selected, out=None, offline=True, include_essential=False):
    host = socket.gethostname()
    out = out or f"parrotvault-{host}-{time.strftime('%Y%m%d-%H%M')}.tar"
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
        with tarfile.open(out_abs, "w:") as tar:
            for name in sorted(os.listdir(work)):
                tar.add(os.path.join(work, name), arcname=name)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return out_abs, failures


def safe_extract(tar, dest):
    base = os.path.realpath(dest)
    for m in tar.getmembers():
        target = os.path.realpath(os.path.join(dest, m.name))
        if not target.startswith(base + os.sep) and target != base:
            sys.exit(f"Unsafe path in archive: {m.name}")
        if m.issym() or m.islnk() or m.isdev():
            sys.exit(f"Unsafe entry in archive: {m.name}")
    tar.extractall(dest)


def restore(archive, only):
    archive = os.path.abspath(archive)
    work = tempfile.mkdtemp(prefix=".pv-restore-", dir=os.path.dirname(archive))
    try:
        with tarfile.open(archive, "r:*") as tar:
            safe_extract(tar, work)
        with open(os.path.join(work, "manifest.json")) as f:
            mf = json.load(f)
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
    p_list.add_argument("--all", action="store_true", help="include auto-installed apt dependencies")
    p_list.add_argument("--source", help="comma list: " + ",".join(SOURCES))
    p_list.add_argument("--json", action="store_true")

    p_bk = sub.add_parser("backup", help="create a backup (interactive selection by default)")
    p_bk.add_argument("--all", action="store_true", help="include auto-installed apt dependencies")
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
    items = collect(args.all, only)
    if not items:
        sys.exit("Nothing found.")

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
                                 include_essential=args.include_essential)
    size = os.path.getsize(path) / 1048576
    print(f"\nBackup created: {path}  ({len(selected)} items, {size:.1f} MB)")
    if failures:
        print(f"WARNING: {len(failures)} item(s) could not be collected (they will install online if possible):")
        for f in failures[:30]:
            print("  -", f)
    print(f"Restore with:   parrotvault restore {path}")


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        print("\nAborted.")
