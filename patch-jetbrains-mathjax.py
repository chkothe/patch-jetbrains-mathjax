#!/usr/bin/env python3
"""
patch-jetbrains-mathjax.py — Replace the slim MathJax `tex-svg.js` bundle inside
a JetBrains IDE's bundled markdown plugin with the full bundle, so commands like
\\boldsymbol, \\bm, mhchem reactions, the physics package, etc. render in the
markdown preview.

Background
----------
The JetBrains markdown plugin uses MathJax 3.x (NOT KaTeX, despite a common
assumption). It ships the slim `tex-svg.js` bundle, which only enables the
`base` package. Other packages are listed in MathJax's autoload table and would
normally be fetched on demand, but the JCEF preview can't reach the loader's
URL, so commands not in `base` silently fail. Swapping to `tex-svg-full.js`
preloads everything (boldsymbol, bm, ams, braket, cancel, color, mhchem,
physics, etc.).

Critical detail: IntelliJ's classloader requires a 5-byte EOCD archive comment
of the shape b"\\x04" + <2 bytes> + b"e\\x00" (the 2 middle bytes are a
per-build fingerprint that varies across IDE versions — e.g. " $" in PyCharm
2026.1, "\\xa8B" in CLion/GoLand/RustRover/WebStorm 2025.3.3). Standard tools
like `zip -u` strip the comment; the resulting JAR loads zero classes (every
lookup throws ClassNotFoundException). This script does in-place binary
surgery to swap one entry while preserving whatever comment was there — and
every other byte not strictly required to change.

Discovery
---------
By default, JetBrains installs are discovered from
~/.local/share/JetBrains/Toolbox/state.json (the canonical source — works
regardless of where Toolbox actually placed the install). Manual paths under
~/Software, /opt, /snap that look like a JetBrains IDE root are also picked up.

Usage
-----
  patch-jetbrains-mathjax.py                        # interactive
  patch-jetbrains-mathjax.py --list                 # just list discovered IDEs
  patch-jetbrains-mathjax.py --product pycharm      # patch first matching
  patch-jetbrains-mathjax.py --product pycharm --all # patch every match
  patch-jetbrains-mathjax.py --path /opt/idea       # patch a specific install
  patch-jetbrains-mathjax.py --revert               # restore markdown.jar.bak
  patch-jetbrains-mathjax.py --mathjax-version 3.2.2  # override autodetect

Linux only. Python 3.8+. No third-party deps.
"""
import argparse
import json
import os
import re
import shutil
import struct
import sys
import time
import urllib.request
import zipfile
import zlib
from collections import Counter
from pathlib import Path

TARGET_ENTRY = "org/intellij/plugins/markdown/extensions/common/tex-svg.js"
# JetBrains' bundled-plugin JARs carry a 5-byte EOCD archive comment of the form
# b"\x04" + <2 bytes of per-build data> + b"e\x00". Observed variants:
#   PyCharm 2026.1.1:           b"\x04 $e\x00"     (\x04 \x20 \x24 \x65 \x00)
#   CLion/Go/Rust/Web 2025.3.3: b"\x04\xa8Be\x00"  (\x04 \xa8 \x42 \x65 \x00)
# The byte at index 0 appears to be a format version; the bytes at positions 3-4
# are a fixed terminator; the middle two bytes vary per markdown.jar build (plausibly
# a short hash used by IntelliJ's ImmutableZipFile classloader). We preserve whatever
# comment is present; we only flag comments that don't fit the expected shape.
EOCD_SIG = b"PK\x05\x06"
LFH_SIG = b"PK\x03\x04"
CD_SIG = b"PK\x01\x02"
CDN_URL = "https://cdn.jsdelivr.net/npm/mathjax@{ver}/es5/tex-svg-full.js"
GH_URL = "https://raw.githubusercontent.com/mathjax/MathJax/{ver}/es5/tex-svg-full.js"
DEFAULT_MATHJAX_FALLBACK = "3.2.2"


# ----------------------------------------------------------------------------
# Discovery
# ----------------------------------------------------------------------------

def _discover_toolbox():
    state_file = Path.home() / ".local/share/JetBrains/Toolbox/state.json"
    if not state_file.exists():
        return []
    try:
        state = json.loads(state_file.read_text())
    except Exception as e:
        print(f"warning: could not parse {state_file}: {e}", file=sys.stderr)
        return []
    out = []
    for tool in state.get("tools", []):
        loc = tool.get("installLocation")
        if loc and Path(loc).exists():
            out.append({
                "name": tool.get("displayName") or tool.get("toolId") or "Unknown",
                "tag": (tool.get("tag") or "").lower(),
                "version": tool.get("displayVersion", "?"),
                "path": Path(loc),
                "source": "toolbox",
            })
    return out


def _discover_manual():
    """Look for install roots under common JetBrains install locations.

    Bounded recursion (max depth 3) to avoid scanning snap mounts etc., and
    PermissionError-tolerant.
    """
    roots = [Path.home() / "Software", Path("/opt"),
             Path.home() / ".local/share/JetBrains/Toolbox/apps"]
    out = []

    def looks_like_ide(p):
        try:
            return ((p / "product-info.json").is_file()
                    and (p / "bin").is_dir()
                    and (p / "plugins").is_dir())
        except (PermissionError, OSError):
            return False

    def walk(p, depth):
        if depth < 0:
            return
        try:
            children = [c for c in p.iterdir() if c.is_dir()]
        except (PermissionError, OSError, NotADirectoryError):
            return
        for c in children:
            if looks_like_ide(c):
                out.append({
                    "name": c.name,
                    "tag": c.name.lower(),
                    "version": "?",
                    "path": c.resolve(),
                    "source": "scan",
                })
            else:
                walk(c, depth - 1)

    for d in roots:
        if d.exists():
            walk(d, depth=3)
    return out


def discover_installs():
    seen = set()
    installs = []
    for entry in _discover_toolbox() + _discover_manual():
        key = entry["path"].resolve()
        if key in seen:
            continue
        seen.add(key)
        # Try to read product-info.json for a more accurate version
        pinfo = entry["path"] / "product-info.json"
        if pinfo.exists():
            try:
                pj = json.loads(pinfo.read_text())
                if pj.get("version"):
                    entry["version"] = pj["version"]
                if pj.get("name"):
                    entry["name"] = pj["name"]
            except Exception:
                pass
        installs.append(entry)
    installs.sort(key=lambda e: (e["name"], e["version"]))
    return installs


def find_markdown_jar(install_path):
    j = install_path / "plugins" / "markdown" / "lib" / "markdown.jar"
    return j if j.exists() else None


# ----------------------------------------------------------------------------
# Inspection helpers
# ----------------------------------------------------------------------------

def _looks_like_jb_comment(c):
    """Is this a plausibly-JetBrains bundled-plugin EOCD comment?

    Observed form: b"\\x04" + 2 bytes + b"e\\x00" (5 bytes total). Matching the
    shape (not the exact bytes) since the 2 variable bytes differ per build.
    """
    return len(c) == 5 and c[0:1] == b"\x04" and c[3:5] == b"e\x00"


def detect_mathjax_version(jar_path):
    """Return a 'X.Y.Z' MathJax version string from inside the JAR, or None."""
    with zipfile.ZipFile(jar_path) as z:
        if TARGET_ENTRY not in z.namelist():
            return None
        data = z.read(TARGET_ENTRY).decode("utf-8", "ignore")
    versions = re.findall(r'"(3\.\d+\.\d+)"', data)
    if not versions:
        return None
    return Counter(versions).most_common(1)[0][0]


def is_already_patched(jar_path):
    with zipfile.ZipFile(jar_path) as z:
        if TARGET_ENTRY not in z.namelist():
            return False
        return b"BoldsymbolConfiguration" in z.read(TARGET_ENTRY)


# ----------------------------------------------------------------------------
# Download
# ----------------------------------------------------------------------------

def fetch_full_bundle(version, dest):
    last_err = None
    for url in (CDN_URL.format(ver=version), GH_URL.format(ver=version)):
        try:
            print(f"  downloading {url}")
            with urllib.request.urlopen(url, timeout=60) as r:
                data = r.read()
            if b"BoldsymbolConfiguration" not in data:
                raise RuntimeError(
                    f"bundle from {url} missing BoldsymbolConfiguration — wrong file?")
            dest.write_bytes(data)
            print(f"  wrote {dest} ({len(data):,} bytes)")
            return data
        except Exception as e:
            last_err = e
            print(f"  ! {e}", file=sys.stderr)
    raise SystemExit(f"all download attempts failed: {last_err}")


# ----------------------------------------------------------------------------
# Binary surgery
# ----------------------------------------------------------------------------

def surgical_swap(jar_path, new_data, out_path):
    """Replace TARGET_ENTRY's bytes inside jar_path; write to out_path.

    Preserves: EOCD archive comment, every other entry (LFH+data+CD entry),
    target entry's compression method (must be Stored), filename, extra fields.
    Only target entry's CRC/sizes change, plus offsets of CD entries whose LFH
    sits after the target shift by exactly delta = new_size - old_size.
    """
    target = TARGET_ENTRY.encode()
    orig = jar_path.read_bytes()
    new_crc = zlib.crc32(new_data) & 0xFFFFFFFF

    eocd_off = orig.rfind(EOCD_SIG)
    if eocd_off < 0:
        raise SystemExit(f"EOCD not found in {jar_path}")
    (_, _, _, _, n_entries, cd_size, cd_off, comment_len) = struct.unpack(
        "<IHHHHIIH", orig[eocd_off:eocd_off + 22])
    if eocd_off + 22 + comment_len != len(orig):
        raise SystemExit("trailing bytes after EOCD comment — unsupported JAR layout")
    archive_comment = orig[eocd_off + 22 : eocd_off + 22 + comment_len]
    if not _looks_like_jb_comment(archive_comment):
        print(f"  note: archive comment is {archive_comment!r} — unfamiliar shape, "
              f"but preserving as-is (YMMV; tested only on JetBrains 2025.3.x / 2026.1.x)",
              file=sys.stderr)

    # Walk central directory
    cd_data = orig[cd_off:cd_off + cd_size]
    records = []
    p = 0
    target_idx = None
    while p < len(cd_data):
        if cd_data[p:p + 4] != CD_SIG:
            raise SystemExit(f"bad CD sig at {p}")
        f = struct.unpack("<IHHHHHHIIIHHHHHII", cd_data[p:p + 46])
        nl, el, cl = f[10], f[11], f[12]
        name = cd_data[p + 46:p + 46 + nl]
        extra = cd_data[p + 46 + nl:p + 46 + nl + el]
        cmt = cd_data[p + 46 + nl + el:p + 46 + nl + el + cl]
        full = 46 + nl + el + cl
        if name == target:
            if target_idx is not None:
                raise SystemExit("target entry appears twice in CD")
            target_idx = len(records)
        records.append((p, full, list(f), name, extra, cmt))
        p += full
    if target_idx is None:
        raise SystemExit(f"{TARGET_ENTRY} not found in JAR")

    trec = records[target_idx]
    target_lfh_off = trec[2][16]
    target_old_csize = trec[2][8]
    if trec[2][4] != 0:
        raise SystemExit("target entry is not Stored (would need recompression)")

    lfh = orig[target_lfh_off:target_lfh_off + 30]
    if lfh[:4] != LFH_SIG:
        raise SystemExit(f"bad LFH sig at {target_lfh_off}")
    lfh_f = list(struct.unpack("<IHHHHHIIIHH", lfh))
    lfh_nl, lfh_el = lfh_f[9], lfh_f[10]
    if lfh_f[2] & 0x08:
        raise SystemExit("target LFH uses data-descriptor flag — unsupported")
    lfh_name = orig[target_lfh_off + 30 : target_lfh_off + 30 + lfh_nl]
    lfh_extra = orig[target_lfh_off + 30 + lfh_nl :
                     target_lfh_off + 30 + lfh_nl + lfh_el]
    if lfh_name != target:
        raise SystemExit("LFH name mismatch with CD name")
    old_data_off = target_lfh_off + 30 + lfh_nl + lfh_el
    old_data_end = old_data_off + lfh_f[7]   # uncompressed size (Stored)
    if lfh_f[7] != target_old_csize:
        raise SystemExit("LFH size disagrees with CD")
    delta = len(new_data) - target_old_csize

    # Patched LFH header
    lfh_f[6] = new_crc
    lfh_f[7] = len(new_data)
    lfh_f[8] = len(new_data)
    new_lfh_hdr = struct.pack("<IHHHHHIIIHH", *lfh_f)

    # Patched target CD header
    new_cd = list(trec[2])
    new_cd[7] = new_crc
    new_cd[8] = len(new_data)
    new_cd[9] = len(new_data)
    target_cd_hdr = struct.pack("<IHHHHHHIIIHHHHHII", *new_cd)

    out = bytearray()
    out += orig[:target_lfh_off]
    out += new_lfh_hdr + lfh_name + lfh_extra + new_data
    out += orig[old_data_end:cd_off]
    for i, (rel_pos, full, fields, name, extra, cmt) in enumerate(records):
        if i == target_idx:
            out += target_cd_hdr + name + extra + cmt
        else:
            f2 = list(fields)
            if f2[16] > target_lfh_off:
                f2[16] += delta
            out += struct.pack("<IHHHHHHIIIHHHHHII", *f2) + name + extra + cmt
    new_cd_off = cd_off + delta
    out += struct.pack("<IHHHHIIH", 0x06054b50, 0, 0, n_entries, n_entries,
                       cd_size, new_cd_off, comment_len)
    out += archive_comment

    if len(out) != len(orig) + delta:
        raise SystemExit(
            f"size accounting mismatch: out={len(out)} expected={len(orig) + delta}")
    out_path.write_bytes(bytes(out))


def verify_patched(jar_path):
    with zipfile.ZipFile(jar_path) as z:
        body = z.read(TARGET_ENTRY)
        if b"BoldsymbolConfiguration" not in body:
            raise SystemExit("verify: BoldsymbolConfiguration not in patched bundle")
        for inf in z.infolist():
            try:
                z.read(inf.filename)
            except Exception as e:
                raise SystemExit(f"verify: failed to read {inf.filename!r}: {e}")


# ----------------------------------------------------------------------------
# Commands
# ----------------------------------------------------------------------------

def select_targets(installs, args):
    if args.path:
        return [{"name": args.path.name, "tag": args.path.name.lower(),
                 "version": "?", "path": args.path, "source": "explicit"}]
    if args.product:
        q = args.product.lower()
        matched = [t for t in installs
                   if q in t["tag"] or q in t["name"].lower()]
        if not matched:
            avail = ", ".join(t["name"] for t in installs) or "(none)"
            raise SystemExit(f"No install matches {args.product!r}. Available: {avail}")
        return matched if args.all else [matched[0]]
    if not installs:
        raise SystemExit("No JetBrains installs found. Use --path to point at one explicitly.")
    if len(installs) == 1:
        return installs
    print("Multiple JetBrains installs found:")
    for i, t in enumerate(installs, 1):
        print(f"  {i}) {t['name']} ({t['version']}) — {t['path']}")
    sel = input("Pick number (or 'all', or 'q' to quit): ").strip().lower()
    if sel in ("q", "quit", ""):
        raise SystemExit("aborted")
    if sel == "all":
        return installs
    try:
        return [installs[int(sel) - 1]]
    except (ValueError, IndexError):
        raise SystemExit("invalid selection")


def cmd_list(installs):
    if not installs:
        print("No JetBrains installs found.")
        return
    print(f"{'NAME':<32} {'VERSION':<10} {'SOURCE':<8} PATH")
    for t in installs:
        jar = find_markdown_jar(t["path"])
        marker = ""
        if jar:
            try:
                if is_already_patched(jar):
                    marker = "  [patched]"
                else:
                    mj = detect_mathjax_version(jar) or "?"
                    marker = f"  [slim, MathJax {mj}]"
            except Exception as e:
                marker = f"  [?: {e}]"
        else:
            marker = "  [no markdown plugin]"
        print(f"{t['name']:<32} {t['version']:<10} {t['source']:<8} {t['path']}{marker}")


def cmd_patch(targets, args, cache_dir):
    cache_dir.mkdir(parents=True, exist_ok=True)
    for t in targets:
        path = t["path"]
        print(f"\n=== {t['name']} ({t['version']}) at {path} ===")
        jar = find_markdown_jar(path)
        if not jar:
            print(f"  no markdown.jar — skipping")
            continue
        if is_already_patched(jar):
            if not args.force:
                print(f"  {jar.name} already patched (BoldsymbolConfiguration present) — skipping")
                continue
            print(f"  --force given; will re-patch (skipping backup overwrite)")
        mj_version = args.mathjax_version or detect_mathjax_version(jar) or DEFAULT_MATHJAX_FALLBACK
        print(f"  bundled MathJax: {mj_version}")

        bundle = cache_dir / f"tex-svg-full-{mj_version}.js"
        if bundle.exists() and not args.refresh:
            print(f"  using cached {bundle}")
            new_data = bundle.read_bytes()
            if b"BoldsymbolConfiguration" not in new_data:
                print("  ! cached bundle is missing BoldsymbolConfiguration; re-downloading")
                new_data = fetch_full_bundle(mj_version, bundle)
        else:
            new_data = fetch_full_bundle(mj_version, bundle)

        bak = jar.with_suffix(".jar.bak")
        if bak.exists():
            if is_already_patched(bak):
                stamp = jar.with_suffix(f".jar.bak.{int(time.time())}")
                print(f"  existing {bak.name} appears patched; saving current to {stamp.name} instead")
                bak = stamp
                shutil.copy2(jar, bak)
            else:
                print(f"  backup {bak.name} already exists (presumed pristine) — keeping")
        else:
            print(f"  backing up {jar.name} -> {bak.name}")
            shutil.copy2(jar, bak)

        tmp = jar.with_suffix(".jar.new")
        if tmp.exists():
            tmp.unlink()
        print(f"  patching {jar.name} (new tex-svg.js: {len(new_data):,} bytes) ...")
        surgical_swap(jar, new_data, tmp)
        verify_patched(tmp)
        os.replace(tmp, jar)
        print(f"  OK — {jar} now {jar.stat().st_size:,} bytes")
    print("\nDone. Restart the IDE for the change to take effect.")


def cmd_revert(targets):
    for t in targets:
        path = t["path"]
        jar = find_markdown_jar(path)
        if not jar:
            continue
        bak = jar.with_suffix(".jar.bak")
        if not bak.exists():
            print(f"  {jar}: no .bak — skipping")
            continue
        if is_already_patched(bak):
            print(f"  {bak}: appears patched — refusing to use it as a restore source")
            continue
        print(f"  reverting {jar} <- {bak}")
        os.replace(bak, jar)
    print("\nDone. Restart the IDE for the change to take effect.")


def main():
    if sys.platform != "linux":
        raise SystemExit("This script is Linux-only.")
    p = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--list", action="store_true", help="list JetBrains installs and exit")
    p.add_argument("--path", type=Path, help="explicit IDE install root (e.g. ~/Software/PyCharm/pycharm-2026.1)")
    p.add_argument("--product", help="substring of product name/tag (pycharm, idea, goland, ...)")
    p.add_argument("--all", action="store_true", help="apply to every match (default: first only)")
    p.add_argument("--mathjax-version", help="override MathJax version (default: autodetect from JAR)")
    p.add_argument("--refresh", action="store_true", help="re-download bundle even if cached")
    p.add_argument("--force", action="store_true", help="re-patch even if already patched")
    p.add_argument("--revert", action="store_true", help="restore markdown.jar.bak instead of patching")
    p.add_argument("--cache-dir", type=Path,
                   default=Path.home() / ".cache/patch-jetbrains-mathjax",
                   help="where to cache downloaded MathJax bundles")
    args = p.parse_args()

    installs = discover_installs()
    if args.list:
        cmd_list(installs)
        return
    targets = select_targets(installs, args)
    if args.revert:
        cmd_revert(targets)
    else:
        cmd_patch(targets, args, args.cache_dir)


if __name__ == "__main__":
    main()
