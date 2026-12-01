# Extension Sharer

A small GUI tool to move VS Code / VSCodium (also Insiders, Cursor, Windsurf, Positron and portable installs) extensions between editors, instances and devices.

One file (`ext_sharer.py`), Python 3.8+, no dependencies (uses tkinter, which ships with Python).

## Use

Needs Python 3.8+ with tkinter. `ext_sharer.py` is the same on every OS; the launchers just find Python for you.

| OS | Start it |
|---|---|
| Windows | double-click `Extension Sharer.bat` |
| macOS | double-click `Extension Sharer.command` (first time: right-click > Open) |
| Linux | `./run.sh` |
| Any | `python3 ext_sharer.py` |

If a launcher won't run after copying the folder (zip files and some file managers drop the "executable" flag), run once: `chmod +x run.sh "Extension Sharer.command"`, or start it with `sh run.sh` / `python3 ext_sharer.py`.

Missing tkinter? The tool says so and prints the fix. Linux: `sudo apt install python3-tk` (Debian/Ubuntu), `sudo dnf install python3-tkinter` (Fedora). macOS: `brew install python-tk`, or use the python.org installer (includes Tk). On a machine with no display (SSH) use the command line below.

1. **Source**: pick an editor found on this machine, or **Open file…** to load a list/bundle exported on another device (also accepts a single `.vsix`).
2. Tick the extensions you want (filter box, *Select all / none / only missing on target*; click the checkbox or press Space).
3. **Target**: pick the editor to install into. The table shows what is *Missing*, *Installed* or a *Different version* there, and each extension's **Origin** (Marketplace, or Side-loaded .vsix).
4. **Install selected**, or **Export selected to file…** to carry the list to another device.

Between devices: export on device A, copy the file over (USB, cloud drive, git), open it on device B and install.

Portable or non-standard installs: **Add portable/custom editor…**, choose its CLI (`bin\codium.cmd`, `bin/code`, ...) and, if it has its own extensions folder, that folder. It is remembered in `~/.extension-sharer.json`.

## Platform notes

* Editors are found on `PATH` and in each OS's usual install locations (Windows `%LOCALAPPDATA%\Programs` / Program Files; macOS `/Applications`; Linux `/usr/bin`, `/snap/bin`, `/usr/share/...`, Flatpak exports). Anything else: **Add portable/custom editor…**. On macOS the file picker can't open `.app` bundles directly; press Cmd+Shift+G and type the path (e.g. `/Applications/VSCodium.app/Contents/Resources/app/bin/codium`).
* Extension lists move freely between operating systems. Platform-specific extensions are reinstalled from the target marketplace, never copied across.
* Tested: Windows 11 (VS Code) and Linux (Python 3.8 container, with a stand-in editor CLI). macOS uses the same code paths but has not been run on a Mac.

## What it does when an extension isn't available

For each extension it tries, in order, until one works:

1. **Side-loaded (.vsix) extensions**: no marketplace has these, so the tool re-packages the installed files into a `.vsix` and installs that. When you export, these are bundled into the `.zip` so they travel to other devices (the "Export includes .vsix files for" option: side-loaded only / all selected / none).
2. **Target marketplace**, pinned to the source version, then the latest version if that exact one isn't published. (VS Code uses the Microsoft Marketplace, VSCodium uses Open VSX; it reads this from each editor's `product.json`.)
3. **The source's own package** (the installed files, or a bundled `.vsix`), if the extension isn't on the target marketplace.
4. **Open VSX**, when the target is VS Code and the extension isn't on Microsoft's marketplace.
5. **Alternatives** (you approve): anything still failing is flagged; **Find alternatives…** searches the target's marketplace and ranks candidates (same extension name under another publisher or an identical display name rank High; curated replacements such as Pylance → basedpyright, C# → muhammad-sammy.csharp, Remote-SSH → Open Remote SSH are included for VSCodium). You pick one, or use *Install all High matches*, which lists exactly what it will install before doing anything. An alternative is a different extension and may behave differently.

**Licensing guard:** some Microsoft extensions (Pylance, C#, C/C++, Remote-*, Live Share, Copilot) are licensed for Microsoft's own VS Code only. When the target isn't VS Code the tool will not copy those across as packages; it goes straight to alternatives. The list is a heuristic, so check the licence terms yourself.

Platform-specific extensions (e.g. `win32-x64`) are never copied as packages to a different OS/architecture; the marketplace picks the right build instead.

## CLI (for servers / SSH)

```
python ext_sharer.py list
python ext_sharer.py export -e codium -o my-extensions.zip [--packages sideloaded|all|none]
python ext_sharer.py install my-extensions.zip -e code [--no-pin] [--reinstall] [--no-suggest]
```

`-e` matches an editor by name or CLI (`code`, `codium`, ...). Failures are followed by a list of suggested alternatives.

## File formats

* `.zip` bundle: `manifest.json` + `packages/*.vsix` (written when any `.vsix` is included).
* `.json` list: `id` + `version` (+ name/description/platform) per extension.
* Also read: a bare list of IDs (one per line), `.vscode/extensions.json`, a lone `.vsix`.

## Not covered

Settings, keybindings, snippets and themes' user data are not synced; this tool only handles extensions. VS Code's built-in Settings Sync (or copying the `User` folder) does that part.
