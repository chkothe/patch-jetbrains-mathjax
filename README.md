# patch-jetbrains-mathjax
Patch full MathJax support into Jetbrains' markdown (pre)viewer. Linux only.

Makes `\boldsymbol`, `\bm`, mhchem reactions, the `physics` package, and the
rest of the MathJax extension set render properly in the JetBrains markdown
preview.

> ⚠ This will **not** be actively maintained by the author. ⚠ Feel free to fork this repo to add custom functionality. 


## The problem

JetBrains IDEs (PyCharm, IntelliJ IDEA, GoLand, CLion, RustRover, WebStorm, …)
ship a bundled markdown plugin that renders LaTeX math via **MathJax 3.x**
(despite the common assumption that they use KaTeX). The plugin bundles the
slim `tex-svg.js` build, which only enables MathJax's `base` package. The
other packages — `boldsymbol`, `bm`, `ams` extensions, `braket`, `cancel`,
`color`, `mhchem`, `physics`, etc. — are listed in the autoload table but
their code is not in the bundle. MathJax can't fetch them on demand from
inside the JCEF preview, so the affected commands silently fail to render.

Swapping the slim bundle for `tex-svg-full.js` (same MathJax version) preloads
every package and fixes the gap.

## The catch

You can't just `zip -u` the JAR. JetBrains' bundled-plugin JARs carry a
5-byte ZIP archive comment of the form `\x04 XX YY e \x00`. The IntelliJ
classloader (`PathClassLoader` / `ImmutableZipFile`) requires the marker to
be present; standard zip tools strip it; without it, every class lookup in
the JAR raises `ClassNotFoundException` and the IDE's markdown plugin fails
to load entirely.

This script does in-place binary surgery instead — it swaps the single
`tex-svg.js` entry while preserving the EOCD comment and every other byte
that doesn't strictly have to change.

## Usage

```bash
# Discover JetBrains installs and show their patch status.
./patch-jetbrains-mathjax.py --list

# Patch a specific product (interactive if multiple match).
./patch-jetbrains-mathjax.py --product pycharm

# Patch every product the script can find.
./patch-jetbrains-mathjax.py --all

# Patch a specific install root explicitly.
./patch-jetbrains-mathjax.py --path /opt/idea-IC-261.22158.340

# Restore from the backup the script took on first patch.
./patch-jetbrains-mathjax.py --product pycharm --revert

# Re-download the MathJax bundle even if cached.
./patch-jetbrains-mathjax.py --refresh

# Re-patch a JAR that's already patched.
./patch-jetbrains-mathjax.py --force
```

The IDE must be closed when you patch or revert. **Restart the IDE afterwards**
so the new bundle is loaded.

## What it does

1. Discovers JetBrains installs from `~/.local/share/JetBrains/Toolbox/state.json`
   (canonical) and a bounded scan of `~/Software`, `/opt`, and
   `~/.local/share/JetBrains/Toolbox/apps`. Validates each candidate against
   `product-info.json`.
2. Inspects the bundled `tex-svg.js` to detect the MathJax version (e.g. `3.2.2`).
3. Downloads `tex-svg-full.js` for that version from jsDelivr, with GitHub raw
   as a fallback. Caches at `~/.cache/patch-jetbrains-mathjax/`. Refuses to use
   any bundle that doesn't contain `BoldsymbolConfiguration`.
4. Backs up the live JAR to `markdown.jar.bak` (only if no backup exists yet).
5. Performs in-place binary surgery: rewrites the target entry's local file
   header (CRC + sizes), data, and central-directory entry; shifts the LFH
   offsets of the entries that come after by exactly the size delta;
   preserves the EOCD archive comment verbatim.
6. Verifies the resulting JAR by reading every entry through Python's
   `zipfile` and confirming `BoldsymbolConfiguration` is in the patched bundle.

The script is idempotent: re-running on an already-patched JAR is a no-op
(`--force` to override).

## Surviving Toolbox upgrades

When Toolbox updates an IDE, it replaces the install directory wholesale —
your patch and the `.bak` are both gone. Just re-run the script after the
upgrade. It will detect the freshly-shipped slim JAR, take a new `.bak`,
and re-patch.

## Caveats

- **Linux only.** No Windows or macOS support. (Should be straightforward to
  port — the surgery is OS-independent — but the discovery code uses Linux
  paths.)
- Tested against JetBrains 2025.3.x and 2026.1.x with bundled MathJax 3.2.2.
  Different IDE versions have different per-build values in the EOCD comment;
  the script preserves whatever comment is present rather than hardcoding a
  value, so other versions should work too. If a future build changes the
  marker shape, the script will print a "note" and continue.
- Unsigned modification of a bundled IDE plugin. JetBrains may at some point
  add signature checks to their bundled plugins, in which case this approach
  would stop working.
- Python 3.8+. No third-party dependencies — uses only the standard library.

## Why not just file a YouTrack issue?

Existing tickets touch this area without specifically targeting the
slim-vs-full MathJax bundle:

- [IJPL-92157](https://youtrack.jetbrains.com/issue/IJPL-92157/Add-math-support-to-the-markdown-plugin)
- [IDEA-253763](https://youtrack.jetbrains.com/issue/IDEA-253763/Add-mathjax-support-to-the-HTML-templates-used-to-render-markdown)
- [PY-24264](https://youtrack.jetbrains.com/issue/PY-24264)

A focused report asking JetBrains to either ship `tex-svg-full.js` or enable
the wider package set would be a better long-term fix. In the meantime, this
script.

## License

BSD 3-clause. See [LICENSE](LICENSE).
