#!/usr/bin/env python3
"""
Extension Sharer - move VS Code / VSCodium (and forks) extensions between
editors, instances and devices, with a simple GUI.

* Single file, Python 3.8+, standard library only (tkinter ships with Python).
* Works on Windows, macOS and Linux.
* Talks to each editor through its own CLI (`code`, `codium`, ...), so it
  installs from whichever marketplace that editor is configured for
  (Microsoft Marketplace for VS Code, Open VSX for VSCodium).
* Side-loaded extensions (installed from a .vsix) are re-packaged and carried
  across as .vsix files, because no marketplace has them.
* If an extension can't be installed on the target it tries, in order: the
  same package from the source, the same extension from Open VSX, and finally
  suggests alternatives for you to pick.

    python ext_sharer.py                      # GUI
    python ext_sharer.py list                 # show detected editors
    python ext_sharer.py export -e codium -o my-extensions.zip
    python ext_sharer.py install my-extensions.zip -e code
"""
from __future__ import annotations

import argparse
import atexit
import json
import math
import mimetypes
import os
import platform
import queue
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

APP_NAME = "Extension Sharer"
MANIFEST_FORMAT = "extension-sharer"
CONFIG_PATH = Path.home() / ".extension-sharer.json"
OVSX = "https://open-vsx.org/api"
MS_GALLERY = "https://marketplace.visualstudio.com/_apis/public/gallery/extensionquery"

# publisher.name, optionally followed by @version
EXT_LINE_RE = re.compile(r"^([A-Za-z0-9][\w-]*\.[A-Za-z0-9][\w.-]*)(?:@([\w.+-]+))?$")


# --------------------------------------------------------------------------- #
# Extension model
# --------------------------------------------------------------------------- #
@dataclass
class Ext:
    id: str
    version: str = ""
    display_name: str = ""
    description: str = ""
    platform: str = ""        # e.g. "win32-x64"; "" = universal
    sideloaded: bool = False  # installed from a .vsix, not a marketplace
    local_dir: str = ""       # installed folder on this machine (if known)
    vsix: str = ""            # an existing .vsix file for this extension (from a bundle)

    @property
    def key(self) -> str:
        return self.id.lower()

    @property
    def name(self) -> str:
        return self.id.split(".", 1)[-1]

    @property
    def has_package(self) -> bool:
        return bool((self.vsix and os.path.isfile(self.vsix)) or (self.local_dir and os.path.isdir(self.local_dir)))

    @property
    def origin(self) -> str:
        if self.sideloaded:
            return "Side-loaded .vsix"
        if self.vsix:
            return "Bundled .vsix"
        return "Marketplace"


def host_platform() -> str:
    m = platform.machine().lower()
    arch = {"amd64": "x64", "x86_64": "x64", "arm64": "arm64", "aarch64": "arm64",
            "x86": "ia32", "i386": "ia32", "i686": "ia32"}.get(m, m)
    return {"Windows": "win32", "Darwin": "darwin", "Linux": "linux"}.get(platform.system(), platform.system().lower()) + "-" + arch


def _norm_platform(p: str) -> str:
    return "" if (p or "").lower() in ("", "undefined", "universal", "web") else p


# --------------------------------------------------------------------------- #
# Editors
# --------------------------------------------------------------------------- #
# stem of the CLI -> default per-user extensions folder name
_DEFAULT_EXT_FOLDER = {
    "code": ".vscode", "code-insiders": ".vscode-insiders", "codium": ".vscode-oss", "vscodium": ".vscode-oss",
    "codium-insiders": ".vscode-oss-insiders", "cursor": ".cursor", "windsurf": ".windsurf", "positron": ".positron",
}
_OVSX_EDITORS = ("codium", "vscodium", "cursor", "windsurf", "positron")


@dataclass
class Editor:
    name: str
    cli: str
    ext_dir: str = ""      # optional --extensions-dir (portable / custom instances)
    custom: bool = False
    _market: str = field(default="", repr=False, compare=False)

    @property
    def label(self) -> str:
        return self.name

    @property
    def stem(self) -> str:
        s = Path(self.cli).name.lower()
        return re.sub(r"\.(cmd|bat|exe)$", "", s)

    def base_args(self) -> List[str]:
        args = [self.cli]
        if self.ext_dir:
            args += ["--extensions-dir", self.ext_dir]
        return args

    def marketplace(self) -> str:
        """'ms' (Microsoft Marketplace) or 'ovsx' (Open VSX), read from the editor's product.json."""
        if self._market:
            return self._market
        real = Path(os.path.realpath(self.cli))
        root = real.parent.parent
        paths = [root / "resources" / "app" / "product.json", root / "product.json"]
        try:
            paths += list(root.glob("*/resources/app/product.json"))
        except OSError:
            pass
        market = ""
        for p in paths:
            try:
                url = json.loads(p.read_text(encoding="utf-8")).get("extensionsGallery", {}).get("serviceUrl", "")
            except (OSError, ValueError):
                continue
            if "open-vsx" in url:
                market = "ovsx"
            elif "visualstudio.com" in url:
                market = "ms"
            if market:
                break
        if not market:
            market = "ovsx" if any(t in (self.stem + self.name).lower() for t in _OVSX_EDITORS) else "ms"
        self._market = market
        return market

    def extensions_root(self) -> Optional[Path]:
        if self.ext_dir:
            return Path(self.ext_dir)
        real = Path(os.path.realpath(self.cli))
        portable = real.parent.parent / "data" / "extensions"
        if portable.is_dir():
            return portable
        folder = _DEFAULT_EXT_FOLDER.get(self.stem)
        if folder and (Path.home() / folder / "extensions").is_dir():
            return Path.home() / folder / "extensions"
        return None


# (display name, cli name, windows sub-paths, macOS app sub-paths, linux paths)
_KNOWN = [
    ("VS Code", "code",
     [r"Microsoft VS Code\bin\code.cmd"],
     ["Visual Studio Code.app/Contents/Resources/app/bin/code"],
     ["/usr/bin/code", "/snap/bin/code", "/usr/share/code/bin/code"]),
    ("VS Code Insiders", "code-insiders",
     [r"Microsoft VS Code Insiders\bin\code-insiders.cmd"],
     ["Visual Studio Code - Insiders.app/Contents/Resources/app/bin/code-insiders"],
     ["/usr/bin/code-insiders", "/snap/bin/code-insiders"]),
    ("VSCodium", "codium",
     [r"VSCodium\bin\codium.cmd"],
     ["VSCodium.app/Contents/Resources/app/bin/codium"],
     ["/usr/bin/codium", "/snap/bin/codium", "/usr/share/codium/bin/codium",
      "/opt/vscodium-bin/bin/codium", "/var/lib/flatpak/exports/bin/com.vscodium.codium"]),
    ("VSCodium", "vscodium", [], [], ["/usr/bin/vscodium"]),
    ("VSCodium Insiders", "codium-insiders",
     [r"VSCodium - Insiders\bin\codium-insiders.cmd"],
     ["VSCodium - Insiders.app/Contents/Resources/app/bin/codium-insiders"],
     ["/usr/bin/codium-insiders"]),
    ("Cursor", "cursor",
     [r"cursor\resources\app\bin\cursor.cmd"],
     ["Cursor.app/Contents/Resources/app/bin/cursor"],
     ["/usr/bin/cursor"]),
    ("Windsurf", "windsurf",
     [r"Windsurf\bin\windsurf.cmd"],
     ["Windsurf.app/Contents/Resources/app/bin/windsurf"],
     ["/usr/bin/windsurf"]),
    ("Positron", "positron",
     [r"Positron\bin\positron.cmd"],
     ["Positron.app/Contents/Resources/app/bin/positron"],
     ["/usr/bin/positron"]),
]


def detect_editors(custom: Optional[List[Editor]] = None) -> List[Editor]:
    found: List[Editor] = []
    seen = set()

    def add(ed: Editor) -> None:
        key = (os.path.normcase(os.path.realpath(ed.cli)), ed.ext_dir)
        if key not in seen and os.path.exists(ed.cli):
            seen.add(key)
            found.append(ed)

    system = platform.system()
    for name, cli, win, mac, lin in _KNOWN:
        on_path = shutil.which(cli)
        if on_path:
            add(Editor(name, on_path))
        if system == "Windows":
            local = os.environ.get("LOCALAPPDATA", "")
            roots = [str(Path(local) / "Programs") if local else "",
                     os.environ.get("ProgramFiles", ""), os.environ.get("ProgramFiles(x86)", "")]
            for root in filter(None, roots):
                for sub in win:
                    add(Editor(name, str(Path(root) / sub)))
        elif system == "Darwin":
            for root in ("/Applications", str(Path.home() / "Applications")):
                for sub in mac:
                    add(Editor(name, str(Path(root) / sub)))
        else:
            for p in lin:
                add(Editor(name, p))

    for ed in custom or []:
        add(ed)
    return found


def _clean_env() -> Dict[str, str]:
    env = dict(os.environ)
    # If we were launched from inside an editor's terminal, don't let the CLI
    # talk to *that* running instance instead of doing the work itself.
    env.pop("VSCODE_IPC_HOOK_CLI", None)
    return env


def run_cli(args: List[str], timeout: int = 300) -> Tuple[int, str]:
    """Run an editor CLI and return (exit_code, combined_output)."""
    kwargs = {}
    cmd: object = args
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        if args[0].lower().endswith((".cmd", ".bat")):
            # Avoid cmd.exe's quote-stripping quirks with several quoted args.
            cmd = 'cmd.exe /d /s /c "%s"' % subprocess.list2cmdline(args)
    try:
        p = subprocess.run(
            cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout, env=_clean_env(), stdin=subprocess.DEVNULL, **kwargs)
    except subprocess.TimeoutExpired:
        return 124, "Timed out after %ss" % timeout
    except OSError as exc:
        return 127, "Could not run %s: %s" % (args[0], exc)
    return p.returncode, ((p.stdout or "") + "\n" + (p.stderr or "")).strip()


# --------------------------------------------------------------------------- #
# Reading what is installed (CLI list + local metadata)
# --------------------------------------------------------------------------- #
def _nls(folder: Path, value: str) -> str:
    """Resolve '%key%' placeholders using package.nls.json."""
    if isinstance(value, str) and value.startswith("%") and value.endswith("%"):
        try:
            nls = json.loads((folder / "package.nls.json").read_text(encoding="utf-8-sig"))
            v = nls.get(value.strip("%"))
            return (v.get("message") if isinstance(v, dict) else v) or ""
        except (OSError, ValueError):
            return ""
    return value or ""


def read_local_metadata(ed: Editor) -> Dict[str, dict]:
    """Per-extension info from the editor's extensions.json + package.json (lower-case id keys)."""
    root = ed.extensions_root()
    out: Dict[str, dict] = {}
    if not root:
        return out
    try:
        data = json.loads((root / "extensions.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return out
    for item in data if isinstance(data, list) else []:
        try:
            eid = item["identifier"]["id"]
        except (KeyError, TypeError):
            continue
        meta = item.get("metadata") or {}
        rel = item.get("relativeLocation")
        folder = (root / rel) if rel else None
        info = {"sideloaded": meta.get("source") == "vsix",
                "platform": _norm_platform(meta.get("targetPlatform", "")),
                "local_dir": str(folder) if folder and folder.is_dir() else "",
                "display_name": "", "description": ""}
        if folder and folder.is_dir():
            try:
                pkg = json.loads((folder / "package.json").read_text(encoding="utf-8-sig"))
                info["display_name"] = _nls(folder, pkg.get("displayName", ""))
                info["description"] = _nls(folder, pkg.get("description", ""))
            except (OSError, ValueError):
                pass
        out[eid.lower()] = info
    return out


def list_extensions(ed: Editor) -> List[Ext]:
    code, out = run_cli(ed.base_args() + ["--list-extensions", "--show-versions"], timeout=120)
    exts: Dict[str, Ext] = {}
    for line in out.splitlines():
        m = EXT_LINE_RE.match(line.strip())
        if m:
            e = Ext(m.group(1), m.group(2) or "")
            exts[e.key] = e
    if not exts and code != 0:
        raise RuntimeError("%s failed (exit %s):\n%s" % (ed.label, code, out[:500]))
    meta = read_local_metadata(ed)
    for key, e in exts.items():
        info = meta.get(key)
        if info:
            e.sideloaded, e.platform, e.local_dir = info["sideloaded"], info["platform"], info["local_dir"]
            e.display_name, e.description = info["display_name"], info["description"]
    return sorted(exts.values(), key=lambda e: e.key)


# --------------------------------------------------------------------------- #
# Packaging an installed extension back into a .vsix
# --------------------------------------------------------------------------- #
def build_vsix(ext: Ext, out_dir: str) -> str:
    """Return a .vsix for this extension (re-packaged from its installed folder if needed)."""
    if ext.vsix and os.path.isfile(ext.vsix):
        return ext.vsix
    if not ext.local_dir or not os.path.isdir(ext.local_dir):
        raise FileNotFoundError("no local files for %s" % ext.id)
    folder = Path(ext.local_dir)
    out = Path(out_dir) / ("%s-%s.vsix" % (ext.id, ext.version or "0"))
    exts_seen = {"vsixmanifest"}
    has_manifest = False
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for p in sorted(folder.rglob("*")):
            if not p.is_file():
                continue
            rel = p.relative_to(folder).as_posix()
            if rel == ".vsixmanifest":
                z.write(p, "extension.vsixmanifest")
                has_manifest = True
            elif rel.startswith(".signature") or rel == ".DS_Store":
                continue
            else:
                z.write(p, "extension/" + rel)
                if p.suffix:
                    exts_seen.add(p.suffix[1:].lower())
        if not has_manifest:
            pub, _, name = ext.id.partition(".")
            z.writestr("extension.vsixmanifest",
                       '<?xml version="1.0" encoding="utf-8"?>\n'
                       '<PackageManifest Version="2.0.0" xmlns="http://schemas.microsoft.com/developer/vsx-schema/2011">'
                       '<Metadata><Identity Language="en-US" Id="%s" Version="%s" Publisher="%s"/>'
                       '<DisplayName>%s</DisplayName></Metadata><Installation>'
                       '<InstallationTarget Id="Microsoft.VisualStudio.Code"/></Installation>'
                       '<Assets><Asset Type="Microsoft.VisualStudio.Code.Manifest" Path="extension/package.json" '
                       'Addressable="true"/></Assets></PackageManifest>'
                       % (name, ext.version, pub, ext.display_name or name))
        types = "".join('<Default Extension="%s" ContentType="%s"/>' % (
            e, mimetypes.types_map.get("." + e, "application/octet-stream")) for e in sorted(exts_seen))
        z.writestr("[Content_Types].xml",
                   '<?xml version="1.0" encoding="utf-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/'
                   'content-types">%s</Types>' % types)
    return str(out)


def ext_from_vsix(path: str) -> Ext:
    with zipfile.ZipFile(path) as z:
        pkg = json.loads(z.read("extension/package.json").decode("utf-8-sig"))
    return Ext("%s.%s" % (pkg["publisher"], pkg["name"]), pkg.get("version", ""),
               pkg.get("displayName", "") if not str(pkg.get("displayName", "")).startswith("%") else "",
               pkg.get("description", "") if not str(pkg.get("description", "")).startswith("%") else "",
               "", True, "", path)


# --------------------------------------------------------------------------- #
# Manifest / bundle files
# --------------------------------------------------------------------------- #
def _ext_to_json(e: Ext, package: str = "") -> dict:
    d = {"id": e.id, "version": e.version}
    if e.display_name:
        d["displayName"] = e.display_name
    if e.description:
        d["description"] = e.description
    if e.platform:
        d["platform"] = e.platform
    if e.sideloaded:
        d["sideloaded"] = True
    if package:
        d["package"] = package
    return d


def save_export(path: str, exts: List[Ext], source_label: str, packages: str = "sideloaded") -> Tuple[str, int, List[str]]:
    """
    Write the list. packages: 'sideloaded' | 'all' | 'none'.  If any .vsix files
    are included the output is a .zip bundle (manifest.json + packages/), else a .json list.
    Returns (actual_path, number_of_packages, warnings).
    """
    warnings: List[str] = []
    with tempfile.TemporaryDirectory(prefix="extsharer-") as td:
        pkg: Dict[str, str] = {}
        if packages != "none":
            for e in exts:
                if (packages == "all" or e.sideloaded) and e.has_package:
                    try:
                        pkg[e.key] = build_vsix(e, td)
                    except (OSError, zipfile.BadZipFile) as exc:
                        warnings.append("Could not package %s: %s" % (e.id, exc))
                elif e.sideloaded:
                    warnings.append("%s is side-loaded but its files weren't found, so it is listed only." % e.id)
                if e.key in pkg and _norm_platform(e.platform) and packages == "all":
                    warnings.append("%s is platform-specific (%s); its package only suits that platform." % (e.id, e.platform))
        data = {"format": MANIFEST_FORMAT, "version": 2,
                "exported_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "source": {"editor": source_label, "host": socket.gethostname(), "platform": platform.system()},
                "extensions": [_ext_to_json(e, "packages/" + os.path.basename(pkg[e.key]) if e.key in pkg else "")
                               for e in exts]}
        p = Path(path)
        if pkg:
            p = p.with_suffix(".zip")
            with zipfile.ZipFile(p, "w", zipfile.ZIP_DEFLATED) as z:
                z.writestr("manifest.json", json.dumps(data, indent=2))
                for f in pkg.values():
                    z.write(f, "packages/" + os.path.basename(f))
        else:
            p = p.with_suffix(".json")
            p.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return str(p), len(pkg), warnings


def _cleanup(path: str) -> None:
    shutil.rmtree(path, ignore_errors=True)


def load_manifest(path: str) -> List[Ext]:
    """Accepts our .zip bundle / .json, a lone .vsix, a JSON list, .vscode/extensions.json, or id-per-line text."""
    exts: Dict[str, Ext] = {}

    def add_ext(e: Ext) -> None:
        exts[e.key] = e

    def add(item, pkg_dir: str = "") -> None:
        if isinstance(item, str):
            m = EXT_LINE_RE.match(item.strip())
            if m:
                add_ext(Ext(m.group(1), m.group(2) or ""))
        elif isinstance(item, dict) and item.get("id"):
            vsix = ""
            if item.get("package") and pkg_dir:
                cand = os.path.join(pkg_dir, os.path.basename(item["package"]))
                vsix = cand if os.path.isfile(cand) else ""
            add_ext(Ext(str(item["id"]), str(item.get("version", "")), item.get("displayName", ""),
                        item.get("description", ""), _norm_platform(item.get("platform", "")),
                        bool(item.get("sideloaded")), "", vsix))

    def from_data(data, pkg_dir: str = "") -> None:
        if isinstance(data, list):
            for item in data:
                add(item, pkg_dir)
        elif isinstance(data, dict):
            for item in data.get("extensions", data.get("recommendations", [])):
                add(item, pkg_dir)

    if path.lower().endswith(".vsix"):
        add_ext(ext_from_vsix(path))
    elif zipfile.is_zipfile(path):
        tmp = tempfile.mkdtemp(prefix="extsharer-")
        atexit.register(_cleanup, tmp)
        with zipfile.ZipFile(path) as z:
            for info in z.infolist():
                base = os.path.basename(info.filename)       # flatten: no path traversal
                if info.filename.startswith("packages/") and base.lower().endswith(".vsix"):
                    with z.open(info) as src, open(os.path.join(tmp, base), "wb") as dst:
                        shutil.copyfileobj(src, dst)
            from_data(json.loads(z.read("manifest.json").decode("utf-8-sig")), tmp)
    else:
        text = Path(path).read_text(encoding="utf-8-sig")
        try:
            from_data(json.loads(text))
        except ValueError:
            for line in text.splitlines():
                add(line.split("#", 1)[0])
    if not exts:
        raise ValueError("No extensions found in %s" % path)
    return sorted(exts.values(), key=lambda e: e.key)


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #
def load_config() -> dict:
    try:
        return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_config(cfg: dict) -> None:
    try:
        CONFIG_PATH.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    except OSError:
        pass


def custom_editors(cfg: dict) -> List[Editor]:
    return [Editor(c["name"], c["cli"], c.get("ext_dir", ""), True) for c in cfg.get("custom_editors", [])]


# --------------------------------------------------------------------------- #
# Marketplaces: Open VSX + Microsoft (search / download)
# --------------------------------------------------------------------------- #
_HEADERS = {"User-Agent": "extension-sharer"}


def http_json(url: str, payload: Optional[dict] = None, timeout: int = 25) -> Optional[dict]:
    headers = dict(_HEADERS, Accept="application/json")
    data = None
    if payload is not None:
        data = json.dumps(payload).encode()
        headers.update({"Content-Type": "application/json", "Accept": "application/json;api-version=3.0-preview.1"})
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data=data, headers=headers), timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except (urllib.error.URLError, ValueError, OSError):
        return None


def http_download(url: str, dest: str, timeout: int = 120) -> bool:
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=_HEADERS), timeout=timeout) as r, \
                open(dest, "wb") as f:
            shutil.copyfileobj(r, f)
    except (urllib.error.URLError, OSError):
        return False
    try:
        return zipfile.is_zipfile(dest)
    except (urllib.error.URLError, OSError):
        return False


def ovsx_info(ext_id: str, version: str = "") -> Optional[dict]:
    """Open VSX metadata for an extension (pinned version, then latest). None if it isn't there."""
    ns, _, name = ext_id.partition(".")
    plat = host_platform()
    base = "%s/%s/%s" % (OVSX, urllib.parse.quote(ns), urllib.parse.quote(name))
    urls = []
    for p in (plat, ""):
        for v in ((version, "") if version else ("",)):
            urls.append(base + ("/" + p if p else "") + ("/" + v if v else ""))
    for u in urls:
        j = http_json(u)
        if j and (j.get("files") or {}).get("download"):
            return j
    return None


def ovsx_download(ext_id: str, version: str, out_dir: str) -> Tuple[Optional[str], str]:
    info = ovsx_info(ext_id, version)
    if not info:
        return None, ""
    dest = os.path.join(out_dir, "%s-%s-ovsx.vsix" % (ext_id, info.get("version", "")))
    return (dest if http_download(info["files"]["download"], dest) else None), info.get("version", "")


@dataclass
class Candidate:
    id: str
    display: str = ""
    description: str = ""
    version: str = ""
    downloads: int = 0
    score: int = 0
    why: str = ""

    @property
    def name(self) -> str:
        return self.id.split(".", 1)[-1]

    @property
    def confidence(self) -> str:
        return "High" if self.score >= 90 else "Medium" if self.score >= 40 else "Low"


def ovsx_search(query: str, size: int = 10) -> List[Candidate]:
    j = http_json("%s/-/search?query=%s&size=%d&sortBy=relevance" % (OVSX, urllib.parse.quote(query), size))
    return [Candidate("%s.%s" % (x["namespace"], x["name"]), x.get("displayName") or x["name"],
                      x.get("description", ""), x.get("version", ""), int(x.get("downloadCount") or 0))
            for x in (j or {}).get("extensions", [])]


def ms_search(query: str, size: int = 10) -> List[Candidate]:
    j = http_json(MS_GALLERY, {"filters": [{"criteria": [
        {"filterType": 8, "value": "Microsoft.VisualStudio.Code"}, {"filterType": 10, "value": query}],
        "pageNumber": 1, "pageSize": size, "sortBy": 0, "sortOrder": 0}], "assetTypes": [], "flags": 914})
    out = []
    try:
        for x in j["results"][0]["extensions"]:
            stats = {s["statisticName"]: s["value"] for s in x.get("statistics", [])}
            out.append(Candidate("%s.%s" % (x["publisher"]["publisherName"], x["extensionName"]),
                                 x.get("displayName", ""), x.get("shortDescription", ""),
                                 (x.get("versions") or [{}])[0].get("version", ""), int(stats.get("install", 0))))
    except (TypeError, KeyError, IndexError):
        pass
    return out


# --------------------------------------------------------------------------- #
# Licence-restricted extensions and curated replacements
# --------------------------------------------------------------------------- #
# Microsoft licences these for use in Microsoft's own VS Code only.  Heuristic list;
# the licence terms are your responsibility.
_RESTRICTED_IDS = {
    "ms-python.vscode-pylance", "ms-vscode.cpptools", "ms-dotnettools.csharp", "ms-dotnettools.csdevkit",
    "ms-dotnettools.vscodeintellicode-csharp", "github.copilot", "github.copilot-chat",
}
_RESTRICTED_PREFIXES = ("ms-vscode-remote.", "ms-vsliveshare.")

# Known Open VSX replacements for restricted extensions (verified to exist before being suggested).
KNOWN_ALTERNATIVES = {
    "ms-python.vscode-pylance": ["detachhead.basedpyright"],
    "ms-dotnettools.csharp": ["muhammad-sammy.csharp"],
    "ms-dotnettools.csdevkit": ["muhammad-sammy.csharp"],
    "ms-vscode.cpptools": ["llvm-vs-code-extensions.vscode-clangd"],
    "ms-vscode-remote.remote-ssh": ["jeanp413.open-remote-ssh"],
    "ms-vscode-remote.remote-ssh-edit": ["jeanp413.open-remote-ssh"],
}


def is_restricted(ext_id: str) -> bool:
    i = ext_id.lower()
    return i in _RESTRICTED_IDS or i.startswith(_RESTRICTED_PREFIXES)


# --------------------------------------------------------------------------- #
# Installing
# --------------------------------------------------------------------------- #
_FAIL_RE = re.compile(r"not found|failed|unable to install|error|not compatible|cannot", re.I)
_OK_RE = re.compile(r"successfully installed|is already installed", re.I)


def _short(text: str) -> str:
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    hit = [l for l in lines if _FAIL_RE.search(l)]
    return (hit or lines or ["unknown error"])[0][:300]


def _install_spec(ed: Editor, spec: str, force: bool) -> Tuple[bool, str]:
    args = ed.base_args() + ["--install-extension", spec]
    if force:
        args.append("--force")
    code, out = run_cli(args)
    ok = code == 0 and bool(_OK_RE.search(out)) and not re.search(r"not found|failed", out, re.I)
    return ok, out


def install_one(ed: Editor, ext_id: str, version: str = "", force: bool = False) -> Tuple[str, str]:
    """Marketplace install, falling back from the pinned version to the latest.
    Returns (status, detail): status in {"ok", "ok-latest", "failed"}."""
    if version:
        ok, out = _install_spec(ed, "%s@%s" % (ext_id, version), force)
        if ok:
            return "ok", out
        ok2, out2 = _install_spec(ed, ext_id, False)
        if ok2:
            return "ok-latest", "v%s unavailable on target; installed latest." % version
        return "failed", _short(out2 or out)
    ok, out = _install_spec(ed, ext_id, force)
    return ("ok", out) if ok else ("failed", _short(out))


def smart_install(ed: Editor, ext: Ext, tgt_ver: str, pin: bool, workdir: str) -> Tuple[str, str]:
    """
    Install one extension, trying everything that still installs *the same extension*:
      1. side-loaded -> its own .vsix            (no marketplace has it)
      2. target marketplace, pinned then latest
      3. package from the source (installed files or bundled .vsix)
      4. Open VSX download (when the target is VS Code)
    Statuses: ok, ok-latest, ok-vsix, ok-ovsx, failed.  Alternatives are a separate, user-approved step.
    """
    market = ed.marketplace()
    restricted = is_restricted(ext.id) and market != "ms"
    plat = _norm_platform(ext.platform)
    pkg_ok = ext.has_package and not restricted and (not plat or plat == host_platform())
    why: List[str] = []

    def from_package() -> Optional[Tuple[str, str]]:
        try:
            path = build_vsix(ext, workdir)
        except (OSError, zipfile.BadZipFile) as exc:
            why.append("could not package: %s" % exc)
            return None
        ok, out = _install_spec(ed, path, True)
        if ok:
            return "ok-vsix", "installed from %s" % ("bundled .vsix" if ext.vsix else "a package rebuilt from the source")
        why.append("package install failed: %s" % _short(out))
        return None

    if ext.sideloaded and pkg_ok:
        r = from_package()
        if r:
            return r
    force = bool(pin and ext.version and tgt_ver and tgt_ver != ext.version)
    status, detail = install_one(ed, ext.id, ext.version if pin else "", force)
    if status != "failed":
        return status, detail
    why.append("not on this editor's marketplace" if "not found" in detail.lower() else detail)
    if pkg_ok and not (ext.sideloaded):
        r = from_package()
        if r:
            return r
    elif restricted:
        why.append("Microsoft licenses this extension for its own VS Code only")
    elif ext.has_package and plat and plat != host_platform():
        why.append("package is for %s, this machine is %s" % (plat, host_platform()))
    if market == "ms" and not ext.sideloaded:
        path, ver = ovsx_download(ext.id, ext.version if pin else "", workdir)
        if path:
            ok, out = _install_spec(ed, path, True)
            if ok:
                return "ok-ovsx", "installed v%s from Open VSX" % ver
            why.append("Open VSX copy failed: %s" % _short(out))
    return "failed", "; ".join(dict.fromkeys(why))


# --------------------------------------------------------------------------- #
# Alternatives
# --------------------------------------------------------------------------- #
_STOP = {"vscode", "vs", "code", "for", "the", "extension", "support", "visual", "studio", "and", "a", "of"}


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def _tokens(s: str) -> set:
    return {t for t in re.findall(r"[a-z0-9]+", s.lower()) if t not in _STOP}


def _score(ext: Ext, c: Candidate) -> None:
    base = ext.name
    dn = ext.display_name or base
    s, why = 0, []
    if c.id.lower() == ext.key:
        s += 110
        why.append("same extension ID is listed here (may be incompatible with this editor version)")
    elif c.name.lower() == base.lower():
        s += 100
        why.append("same extension name, different publisher (likely a fork or re-publish)")
    if _norm(c.display) == _norm(dn) and c.id.lower() != ext.key:
        s += 80
        why.append("same display name")
    else:
        a, b = _tokens(dn + " " + base), _tokens(c.display + " " + c.name)
        if a and b:
            j = len(a & b) / len(a | b)
            s += int(60 * j)
            if j >= 0.5:
                why.append("similar name")
    s += min(10, int(math.log10(c.downloads + 1) * 2))
    c.score, c.why = s, "; ".join(why) or "text search match"


def find_alternatives(ed: Editor, ext: Ext, limit: int = 8) -> List[Candidate]:
    """Search the target's marketplace for something that can stand in for `ext`."""
    market = ed.marketplace()
    found: Dict[str, Candidate] = {}
    if market == "ovsx":
        for cid in KNOWN_ALTERNATIVES.get(ext.key, []):
            info = ovsx_info(cid)
            if info:
                c = Candidate(cid, info.get("displayName", cid), info.get("description", ""), info.get("version", ""),
                              int(info.get("downloadCount") or 0))
                found[cid.lower()] = c
    search = ovsx_search if market == "ovsx" else ms_search
    queries = list(dict.fromkeys(q for q in (ext.display_name, ext.name.replace("-", " "), ext.name) if q))
    for q in queries:
        for c in search(q):
            found.setdefault(c.id.lower(), c)
    for cid, c in found.items():
        _score(ext, c)
        if cid in {x.lower() for x in KNOWN_ALTERNATIVES.get(ext.key, [])}:
            c.score, c.why = max(c.score, 95), "known replacement for this extension"
    return sorted(found.values(), key=lambda c: -c.score)[:limit]


# --------------------------------------------------------------------------- #
# GUI
# --------------------------------------------------------------------------- #
@dataclass
class Row:
    ext: Ext
    tgt_ver: str = ""
    status: str = ""


PACKAGE_MODES = [("Side-loaded only", "sideloaded"), ("All selected", "all"), ("None (list only)", "none")]


def _tk_help() -> str:
    hints = {
        "Linux": "Install Tk for Python, e.g.:\n"
                 "    Debian/Ubuntu:  sudo apt install python3-tk\n"
                 "    Fedora:         sudo dnf install python3-tkinter\n"
                 "    Arch:           sudo pacman -S tk\n"
                 "    openSUSE:       sudo zypper install python3-tk",
        "Darwin": "Install Tk for Python, e.g.:\n"
                  "    Homebrew:       brew install python-tk\n"
                  "    or use the installer from https://www.python.org/downloads/ (it includes Tk)",
        "Windows": "Re-run the Python installer, choose Modify and tick 'tcl/tk and IDLE'.",
    }
    return ("Python's tkinter module is missing, so the GUI can't open.\n%s\n\n"
            "The command line still works: python ext_sharer.py --help"
            % hints.get(platform.system(), "Install your platform's Tk package for Python."))


def run_gui() -> None:
    try:
        import tkinter as tk
        from tkinter import filedialog, messagebox, simpledialog, ttk
    except ImportError:
        sys.exit(_tk_help())

    if os.name == "nt":
        try:
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass

    CHECK, UNCHECK = "☑", "☐"
    HOW = {"ok-latest": " (latest version)", "ok-vsix": " (from .vsix)", "ok-ovsx": " (from Open VSX)"}

    class AltDialog(tk.Toplevel):
        """Pick a replacement for extensions that could not be installed."""

        def __init__(self, app: "App", tgt: Editor, keys: List[str]) -> None:
            super().__init__(app)
            self.app, self.tgt, self.keys = app, tgt, keys
            self.cache: Dict[str, List[Candidate]] = {}
            self.current: Dict[str, Candidate] = {}
            self.working = False
            self.title("Find alternatives - %s" % tgt.label)
            self.geometry("1000x540")
            self.transient(app)
            ttk.Label(self, text="These extensions could not be installed as-is. Pick a replacement from %s's "
                                 "marketplace (best match first), or skip." %
                      ("Open VSX" if tgt.marketplace() == "ovsx" else "the Microsoft Marketplace"),
                      wraplength=950).pack(anchor="w", padx=8, pady=6)
            body = ttk.Frame(self)
            body.pack(fill="both", expand=True, padx=8)
            self.left = ttk.Treeview(body, columns=("ext", "state"), show="headings", selectmode="browse", height=12)
            self.left.heading("ext", text="Could not install")
            self.left.heading("state", text="")
            self.left.column("ext", width=260)
            self.left.column("state", width=90)
            self.left.pack(side="left", fill="y")
            right = ttk.Frame(body)
            right.pack(side="left", fill="both", expand=True, padx=(8, 0))
            self.right = ttk.Treeview(right, columns=("match", "id", "ver", "dl", "why"), show="headings",
                                      selectmode="browse")
            for c, t, w in (("match", "Match", 70), ("id", "Alternative", 250), ("ver", "Version", 70),
                            ("dl", "Downloads", 80), ("why", "Why", 300)):
                self.right.heading(c, text=t)
                self.right.column(c, width=w, stretch=(c == "why"))
            self.right.pack(fill="both", expand=True)
            self.info = tk.StringVar()
            ttk.Label(right, textvariable=self.info, wraplength=620, justify="left").pack(anchor="w", pady=4)
            self.state = tk.StringVar()
            ttk.Label(self, textvariable=self.state).pack(anchor="w", padx=8)
            btns = ttk.Frame(self)
            btns.pack(fill="x", padx=8, pady=8)
            self.btn_one = ttk.Button(btns, text="Install selected alternative", command=self.install_chosen)
            self.btn_one.pack(side="left")
            self.btn_auto = ttk.Button(btns, text="Install all High matches…", command=self.install_high)
            self.btn_auto.pack(side="left", padx=6)
            ttk.Button(btns, text="Close", command=self.destroy).pack(side="right")
            for k in keys:
                r = app.rows[k]
                self.left.insert("", "end", iid=k, values=(r.ext.display_name or r.ext.id, ""))
            self.left.bind("<<TreeviewSelect>>", lambda e: self.on_pick())
            self.right.bind("<<TreeviewSelect>>", lambda e: self.on_cand())
            if keys:
                self.left.selection_set(keys[0])

        def candidates(self, key: str) -> List[Candidate]:
            if key not in self.cache:
                self.cache[key] = find_alternatives(self.tgt, self.app.rows[key].ext)
            return self.cache[key]

        def on_pick(self) -> None:
            sel = self.left.selection()
            if not sel:
                return
            key = sel[0]
            self.right.delete(*self.right.get_children())
            self.current = {}
            self.state.set("Searching…")

            def work() -> None:
                cands = self.candidates(key)
                self.app.ui(lambda: self.show(key, cands))
            threading.Thread(target=work, daemon=True).start()

        def show(self, key: str, cands: List[Candidate]) -> None:
            if not self.winfo_exists() or self.left.selection() != (key,):
                return
            self.right.delete(*self.right.get_children())
            self.current = {c.id: c for c in cands}
            for c in cands:
                self.right.insert("", "end", iid=c.id, values=(c.confidence, c.id, c.version, "{:,}".format(c.downloads), c.why))
            self.state.set("" if cands else "No alternatives found.")
            if cands:
                self.right.selection_set(cands[0].id)

        def on_cand(self) -> None:
            sel = self.right.selection()
            c = self.current.get(sel[0]) if sel else None
            self.info.set("%s - %s" % (c.display, c.description) if c else "")

        def _install(self, pairs: List[Tuple[str, Candidate]]) -> None:
            self.working = True
            for b in (self.btn_one, self.btn_auto):
                b.configure(state="disabled")

            def work() -> None:
                for key, c in pairs:
                    self.app.ui(lambda c=c: self.state.set("Installing %s…" % c.id))
                    status, detail = install_one(self.tgt, c.id)
                    if status == "failed":
                        self.app.ui(lambda c=c, d=detail: self.app.log("FAIL alternative %s: %s" % (c.id, d)))
                        continue
                    self.app.ui(lambda k=key, c=c: self.done(k, c))
                self.app.ui(self.finish)
            threading.Thread(target=work, daemon=True).start()

        def done(self, key: str, c: Candidate) -> None:
            self.app.replaced[key] = c.id
            self.app.failed.pop(key, None)
            self.app.set_cell(key, "Replaced by " + c.id)
            self.app.log("OK   %s -> installed alternative %s" % (self.app.rows[key].ext.id, c.id))
            if self.winfo_exists():
                self.left.set(key, "state", "replaced")

        def finish(self) -> None:
            self.working = False
            if self.winfo_exists():
                self.state.set("Done.")
                for b in (self.btn_one, self.btn_auto):
                    b.configure(state="normal")
            self.app.load_target(auto_select=False, keep=True)

        def install_chosen(self) -> None:
            ls, rs = self.left.selection(), self.right.selection()
            if not ls or not rs:
                return
            c = self.current[rs[0]]
            if messagebox.askyesno(APP_NAME, "Install %s as a replacement for %s?\n\nIt is a different extension and "
                                             "may behave differently." % (c.id, self.app.rows[ls[0]].ext.id), parent=self):
                self._install([(ls[0], c)])

        def install_high(self) -> None:
            self.state.set("Searching all…")
            self.btn_auto.configure(state="disabled")

            def work() -> None:
                picks = []
                for k in self.keys:
                    if self.app.rows[k].status.startswith("Replaced"):
                        continue
                    cs = self.candidates(k)
                    if cs and cs[0].score >= 90:
                        picks.append((k, cs[0]))
                self.app.ui(lambda: self._confirm_high(picks))
            threading.Thread(target=work, daemon=True).start()

        def _confirm_high(self, picks: List[Tuple[str, Candidate]]) -> None:
            self.btn_auto.configure(state="normal")
            self.state.set("")
            if not picks:
                messagebox.showinfo(APP_NAME, "No High-confidence matches found.", parent=self)
                return
            txt = "\n".join("%s  ->  %s" % (self.app.rows[k].ext.id, c.id) for k, c in picks)
            if messagebox.askyesno(APP_NAME, "Install these replacements?\n\n" + txt, parent=self):
                self._install(picks)

    class App(tk.Tk):
        installing = False

        def __init__(self) -> None:
            super().__init__()
            self.title(APP_NAME)
            self.geometry("1040x760")
            self.minsize(860, 600)
            self.cfg = load_config()
            self.editors: List[Editor] = []
            self.sources: List[Tuple[str, object]] = []   # ("editor", Editor) or ("file", path)
            self.rows: Dict[str, Row] = {}
            self.checked: set = set()
            self.failed: Dict[str, str] = {}
            self.replaced: Dict[str, str] = {}
            self.notes: Dict[str, str] = {}
            self.q: "queue.Queue[Callable[[], None]]" = queue.Queue()
            self.cancel = threading.Event()
            self.busy = False
            self.source_label = ""

            style = ttk.Style(self)
            names = style.theme_names()
            native = {"Windows": "vista", "Darwin": "aqua"}.get(platform.system(), "clam")
            style.theme_use(native if native in names else "clam" if "clam" in names else style.theme_use())
            self._build()
            self.refresh_editors()
            self.after(100, self._pump)

        # ---- plumbing ----------------------------------------------------
        def ui(self, fn: Callable[[], None]) -> None:
            self.q.put(fn)

        def _pump(self) -> None:
            try:
                while True:
                    self.q.get_nowait()()
            except queue.Empty:
                pass
            self.after(80, self._pump)

        def log(self, msg: str) -> None:
            self.logbox.configure(state="normal")
            self.logbox.insert("end", msg + "\n")
            self.logbox.see("end")
            self.logbox.configure(state="disabled")

        def set_busy(self, busy: bool, text: str = "") -> None:
            self.busy = busy
            self.status_var.set(text)
            for w in (self.install_btn, self.export_btn, self.alt_btn, self.src_combo, self.tgt_combo):
                w.configure(state="disabled" if busy else ("readonly" if isinstance(w, ttk.Combobox) else "normal"))
            self.cancel_btn.configure(state="normal" if busy and self.installing else "disabled")
            if busy:
                self.progress.configure(mode="indeterminate")
                self.progress.start(12)
            else:
                self.progress.stop()
                self.progress.configure(mode="determinate", value=0)

        # ---- layout ------------------------------------------------------
        def _build(self) -> None:
            pad = {"padx": 8, "pady": 4}
            top = ttk.LabelFrame(self, text="1. Source - where the extensions come from")
            top.pack(fill="x", **pad)
            self.src_var = tk.StringVar()
            self.src_combo = ttk.Combobox(top, textvariable=self.src_var, state="readonly", width=40)
            self.src_combo.pack(side="left", padx=6, pady=6)
            self.src_combo.bind("<<ComboboxSelected>>", lambda e: self.load_source())
            ttk.Button(top, text="Reload", command=self.load_source).pack(side="left", padx=2)
            ttk.Button(top, text="Open file…", command=self.open_file).pack(side="left", padx=2)
            ttk.Button(top, text="Add portable/custom editor…", command=self.add_editor).pack(side="left", padx=2)

            mid = ttk.Frame(self)
            mid.pack(fill="both", expand=True, **pad)
            bar = ttk.Frame(mid)
            bar.pack(fill="x")
            ttk.Label(bar, text="Filter:").pack(side="left")
            self.filter_var = tk.StringVar()
            self.filter_var.trace_add("write", lambda *a: self.render())
            ttk.Entry(bar, textvariable=self.filter_var, width=24).pack(side="left", padx=4)
            ttk.Button(bar, text="Select all", command=lambda: self.select("all")).pack(side="left", padx=2)
            ttk.Button(bar, text="Select none", command=lambda: self.select("none")).pack(side="left", padx=2)
            ttk.Button(bar, text="Only missing on target", command=lambda: self.select("missing")).pack(side="left", padx=2)
            self.count_var = tk.StringVar()
            ttk.Label(bar, textvariable=self.count_var).pack(side="right")

            cols = ("sel", "id", "origin", "src", "tgt", "status")
            wrap = ttk.Frame(mid)
            wrap.pack(fill="both", expand=True, pady=4)
            self.tree = ttk.Treeview(wrap, columns=cols, show="headings", selectmode="extended")
            for c, t, w, a in (("sel", "", 36, "center"), ("id", "Extension", 300, "w"),
                               ("origin", "Origin", 120, "w"), ("src", "Source version", 100, "w"),
                               ("tgt", "Target version", 100, "w"), ("status", "Status on target", 260, "w")):
                self.tree.heading(c, text=t)
                self.tree.column(c, width=w, anchor=a, stretch=(c in ("id", "status")))
            sb = ttk.Scrollbar(wrap, orient="vertical", command=self.tree.yview)
            self.tree.configure(yscrollcommand=sb.set)
            self.tree.pack(side="left", fill="both", expand=True)
            sb.pack(side="right", fill="y")
            self.tree.bind("<Button-1>", self.on_click)
            self.tree.bind("<space>", self.on_space)

            bot = ttk.LabelFrame(self, text="2. Target - where to install them")
            bot.pack(fill="x", **pad)
            row1 = ttk.Frame(bot)
            row1.pack(fill="x")
            self.tgt_var = tk.StringVar()
            self.tgt_combo = ttk.Combobox(row1, textvariable=self.tgt_var, state="readonly", width=40)
            self.tgt_combo.pack(side="left", padx=6, pady=6)
            self.tgt_combo.bind("<<ComboboxSelected>>", lambda e: self.load_target())
            self.pin_var = tk.BooleanVar(value=self.cfg.get("pin", True))
            self.skip_var = tk.BooleanVar(value=self.cfg.get("skip", True))
            ttk.Checkbutton(row1, text="Match source versions", variable=self.pin_var).pack(side="left", padx=6)
            ttk.Checkbutton(row1, text="Skip already installed", variable=self.skip_var).pack(side="left", padx=6)
            self.install_btn = ttk.Button(row1, text="Install selected ▶", command=self.install)
            self.install_btn.pack(side="right", padx=6)
            self.cancel_btn = ttk.Button(row1, text="Cancel", command=self.cancel.set, state="disabled")
            self.cancel_btn.pack(side="right", padx=2)
            self.alt_btn = ttk.Button(row1, text="Find alternatives…", command=self.open_alternatives)
            self.alt_btn.pack(side="right", padx=2)
            row2 = ttk.Frame(bot)
            row2.pack(fill="x", pady=(0, 6))
            ttk.Label(row2, text="Export includes .vsix files for:").pack(side="left", padx=6)
            self.pkg_var = tk.StringVar(value=PACKAGE_MODES[0][0])
            ttk.Combobox(row2, textvariable=self.pkg_var, values=[m[0] for m in PACKAGE_MODES],
                         state="readonly", width=18).pack(side="left")
            self.export_btn = ttk.Button(row2, text="Export selected to file…", command=self.export)
            self.export_btn.pack(side="left", padx=8)

            self.progress = ttk.Progressbar(self, mode="determinate")
            self.progress.pack(fill="x", padx=8)
            self.status_var = tk.StringVar()
            ttk.Label(self, textvariable=self.status_var).pack(anchor="w", padx=10)
            lf = ttk.Frame(self)
            lf.pack(fill="both", expand=False, padx=8, pady=(2, 8))
            self.logbox = tk.Text(lf, height=8, state="disabled", wrap="word")
            lsb = ttk.Scrollbar(lf, orient="vertical", command=self.logbox.yview)
            self.logbox.configure(yscrollcommand=lsb.set)
            self.logbox.pack(side="left", fill="both", expand=True)
            lsb.pack(side="right", fill="y")

        # ---- editors / sources ------------------------------------------
        def refresh_editors(self) -> None:
            self.editors = detect_editors(custom_editors(self.cfg))
            files = [s for s in self.sources if s[0] == "file"]
            self.sources = [("editor", e) for e in self.editors] + files
            self.src_combo["values"] = [self.src_text(s) for s in self.sources]
            self.tgt_combo["values"] = [e.label for e in self.editors]
            if not self.editors:
                self.log("No VS Code / VSCodium CLI found. Use 'Add portable/custom editor…' to point at one.")
            if self.sources:
                self.src_combo.current(0)
            if len(self.editors) > 1:
                self.tgt_combo.current(1)
            elif self.editors:
                self.tgt_combo.current(0)
            self.log("Detected: " + (", ".join("%s (%s, %s)" % (e.label, e.cli, "Open VSX" if e.marketplace() == "ovsx"
                                                                  else "MS Marketplace") for e in self.editors) or "nothing"))
            if self.sources:
                self.load_source()

        @staticmethod
        def src_text(s: Tuple[str, object]) -> str:
            return s[1].label if s[0] == "editor" else "File: %s" % Path(str(s[1])).name  # type: ignore[union-attr]

        def current_source(self):
            i = self.src_combo.current()
            return self.sources[i] if 0 <= i < len(self.sources) else None

        def current_target(self) -> Optional[Editor]:
            i = self.tgt_combo.current()
            return self.editors[i] if 0 <= i < len(self.editors) else None

        def open_file(self) -> None:
            path = filedialog.askopenfilename(
                title="Open extension list, bundle or .vsix",
                filetypes=[("Extension lists / bundles", "*.zip *.json *.txt *.vsix"), ("All files", "*.*")])
            if not path:
                return
            self.sources.append(("file", path))
            self.src_combo["values"] = [self.src_text(s) for s in self.sources]
            self.src_combo.current(len(self.sources) - 1)
            self.load_source()

        def add_editor(self) -> None:
            cli = filedialog.askopenfilename(
                title="Select the editor's CLI (e.g. bin/codium.cmd, bin/code, codium)")
            if not cli:
                return
            name = simpledialog.askstring(APP_NAME, "Name for this instance:",
                                          initialvalue=Path(cli).stem.title() + " (custom)")
            if not name:
                return
            ext_dir = ""
            if messagebox.askyesno(APP_NAME, "Does this instance use its own extensions folder\n"
                                             "(e.g. a portable install's data\\extensions)?"):
                ext_dir = filedialog.askdirectory(title="Select the extensions folder") or ""
            self.cfg.setdefault("custom_editors", []).append({"name": name, "cli": cli, "ext_dir": ext_dir})
            save_config(self.cfg)
            self.refresh_editors()

        # ---- loading -----------------------------------------------------
        def load_source(self) -> None:
            src = self.current_source()
            if not src or self.busy:
                return
            self.source_label = self.src_text(src)
            self.set_busy(True, "Reading %s…" % self.source_label)

            def work() -> None:
                try:
                    exts = list_extensions(src[1]) if src[0] == "editor" else load_manifest(str(src[1]))  # type: ignore[arg-type]
                    self.ui(lambda: self._source_loaded(exts))
                except Exception as exc:  # noqa: BLE001
                    self.ui(lambda: (self.set_busy(False), self.log("ERROR: %s" % exc),
                                     messagebox.showerror(APP_NAME, str(exc))))
            threading.Thread(target=work, daemon=True).start()

        def _source_loaded(self, exts: List[Ext]) -> None:
            self.rows = {e.key: Row(e) for e in exts}
            self.failed.clear()
            self.replaced.clear()
            self.notes.clear()
            self.set_busy(False)
            side = sum(1 for e in exts if e.sideloaded)
            self.log("%s: %d extensions%s" % (self.source_label, len(exts),
                                              " (%d side-loaded from .vsix)" % side if side else ""))
            self.load_target(auto_select=True)

        def load_target(self, auto_select: bool = True, keep: bool = False) -> None:
            tgt = self.current_target()
            if not keep:
                self.failed.clear()
                self.replaced.clear()
                self.notes.clear()
            if not tgt:
                self.apply_target({}, auto_select)
                return
            if self.busy:
                return
            self.set_busy(True, "Reading %s…" % tgt.label)

            def work() -> None:
                try:
                    have = {e.key: e.version for e in list_extensions(tgt)}
                except Exception as exc:  # noqa: BLE001
                    have = {}
                    self.ui(lambda: self.log("ERROR reading target: %s" % exc))
                self.ui(lambda: (self.set_busy(False), self.apply_target(have, auto_select)))
            threading.Thread(target=work, daemon=True).start()

        def apply_target(self, have: Dict[str, str], auto_select: bool) -> None:
            for key, row in self.rows.items():
                row.tgt_ver = have.get(key, "")
                row.status = self.status_for(key, row)
            if auto_select:
                self.checked = {k for k, r in self.rows.items() if r.status != "Installed"}
            self.render()

        def status_for(self, key: str, row: Row) -> str:
            if key in self.replaced:
                return "Replaced by " + self.replaced[key]
            if not row.tgt_ver:
                return "Failed: " + self.failed[key] if key in self.failed else "Missing"
            if row.ext.version and row.ext.version != row.tgt_ver and key not in self.notes:
                return "Different version"
            return "Installed" + self.notes.get(key, "")

        # ---- table -------------------------------------------------------
        def render(self) -> None:
            term = self.filter_var.get().strip().lower()
            self.tree.delete(*self.tree.get_children())
            for key, r in self.rows.items():
                if term and term not in key:
                    continue
                self.tree.insert("", "end", iid=key, values=(
                    CHECK if key in self.checked else UNCHECK, r.ext.id, r.ext.origin, r.ext.version or "-",
                    r.tgt_ver or "-", r.status))
            self.update_count()

        def update_count(self) -> None:
            self.count_var.set("%d selected of %d" % (len(self.checked & set(self.rows)), len(self.rows)))

        def set_check(self, key: str, on: bool) -> None:
            (self.checked.add if on else self.checked.discard)(key)
            if self.tree.exists(key):
                self.tree.set(key, "sel", CHECK if on else UNCHECK)
            self.update_count()

        def on_click(self, event) -> None:
            if self.tree.identify_region(event.x, event.y) == "cell" and self.tree.identify_column(event.x) == "#1":
                key = self.tree.identify_row(event.y)
                if key:
                    self.set_check(key, key not in self.checked)
                    return "break"

        def on_space(self, event) -> str:
            sel = self.tree.selection()
            turn_on = any(k not in self.checked for k in sel)
            for k in sel:
                self.set_check(k, turn_on)
            return "break"

        def select(self, mode: str) -> None:
            visible = list(self.tree.get_children())
            if mode == "all":
                self.checked |= set(visible)
            elif mode == "none":
                self.checked -= set(visible)
            else:
                self.checked = {k for k, r in self.rows.items() if r.status != "Installed"}
            self.render()

        def selected_rows(self) -> List[Row]:
            return [r for k, r in self.rows.items() if k in self.checked]

        def set_cell(self, key: str, text: str) -> None:
            if key in self.rows:
                self.rows[key].status = text
            if self.tree.exists(key):
                self.tree.set(key, "status", text)

        # ---- actions -----------------------------------------------------
        def export(self) -> None:
            rows = self.selected_rows()
            if not rows:
                messagebox.showinfo(APP_NAME, "Nothing selected.")
                return
            mode = dict(PACKAGE_MODES)[self.pkg_var.get()]
            path = filedialog.asksaveasfilename(
                title="Save extension list / bundle", defaultextension=".zip", initialfile="my-extensions.zip",
                filetypes=[("Bundle or list", "*.zip *.json")])
            if not path:
                return
            self.set_busy(True, "Exporting…")

            def work() -> None:
                try:
                    out, n, warns = save_export(path, [r.ext for r in rows], self.source_label, mode)
                except Exception as exc:  # noqa: BLE001
                    self.ui(lambda: (self.set_busy(False), messagebox.showerror(APP_NAME, str(exc))))
                    return

                def done() -> None:
                    self.set_busy(False)
                    for w in warns:
                        self.log("WARN " + w)
                    self.log("Exported %d extensions (%d .vsix packages) to %s" % (len(rows), n, out))
                    messagebox.showinfo(APP_NAME, "Saved %d extensions with %d .vsix package(s) to:\n%s\n\n"
                                                  "Copy it to the other device and open it there with 'Open file…'."
                                        % (len(rows), n, out))
                self.ui(done)
            threading.Thread(target=work, daemon=True).start()

        def install(self) -> None:
            tgt = self.current_target()
            rows = self.selected_rows()
            if not tgt:
                messagebox.showwarning(APP_NAME, "Choose a target editor first.")
                return
            if not rows:
                messagebox.showinfo(APP_NAME, "Nothing selected.")
                return
            src = self.current_source()
            if src and src[0] == "editor" and (src[1].cli, src[1].ext_dir) == (tgt.cli, tgt.ext_dir):  # type: ignore[union-attr]
                messagebox.showwarning(APP_NAME, "Source and target are the same editor.")
                return
            pin, skip = self.pin_var.get(), self.skip_var.get()
            self.cfg.update(pin=pin, skip=skip)
            save_config(self.cfg)
            if not messagebox.askyesno(APP_NAME, "Install %d extension(s) into %s?" % (len(rows), tgt.label)):
                return
            self.cancel.clear()
            self.installing = True
            self.failed.clear()
            self.replaced.clear()
            self.notes.clear()
            self.set_busy(True, "Installing…")
            self.progress.stop()
            self.progress.configure(mode="determinate", maximum=len(rows), value=0)
            self.log("--- Installing %d extension(s) into %s ---" % (len(rows), tgt.label))

            def work() -> None:
                counts = {"ok": 0, "other": 0, "skipped": 0, "failed": 0}
                with tempfile.TemporaryDirectory(prefix="extsharer-") as workdir:
                    for i, row in enumerate(rows, 1):
                        if self.cancel.is_set():
                            self.ui(lambda: self.log("Cancelled."))
                            break
                        key = row.ext.key
                        if skip and row.tgt_ver and (not pin or not row.ext.version or row.ext.version == row.tgt_ver):
                            counts["skipped"] += 1
                            self.ui(lambda i=i: self.progress.configure(value=i))
                            continue
                        self.ui(lambda k=key, i=i, n=len(rows), r=row: (
                            self.set_cell(k, "Installing…"),
                            self.status_var.set("Installing %d/%d: %s" % (i, n, r.ext.id))))
                        status, detail = smart_install(tgt, row.ext, row.tgt_ver, pin, workdir)
                        if status == "ok":
                            counts["ok"] += 1
                            msg, cell = "OK   %s" % row.ext.id, "Installed"
                        elif status != "failed":
                            counts["other"] += 1
                            self.notes[key] = HOW.get(status, "")
                            msg, cell = "OK   %s (%s)" % (row.ext.id, detail), "Installed" + HOW.get(status, "")
                        else:
                            counts["failed"] += 1
                            self.failed[key] = detail
                            msg, cell = "FAIL %s: %s" % (row.ext.id, detail), "Failed: " + detail
                        self.ui(lambda k=key, c=cell, m=msg, i=i: (self.set_cell(k, c), self.log(m),
                                                                   self.progress.configure(value=i)))
                self.ui(lambda: self._install_done(counts))
            threading.Thread(target=work, daemon=True).start()

        def _install_done(self, c: Dict[str, int]) -> None:
            self.installing = False
            self.set_busy(False)
            summary = "Done: %d installed, %d installed by fallback (.vsix / Open VSX / latest), %d skipped, %d failed." % (
                c["ok"], c["other"], c["skipped"], c["failed"])
            self.log(summary)
            self.status_var.set(summary)
            self.load_target(auto_select=False, keep=True)
            if c["failed"] and messagebox.askyesno(
                    APP_NAME, "%d extension(s) could not be installed.\n\nSearch the target's marketplace for "
                              "alternatives?" % c["failed"]):
                self.after(600, self.open_alternatives)

        def open_alternatives(self) -> None:
            tgt = self.current_target()
            keys = [k for k in self.rows if k in self.failed or (k in self.checked and self.rows[k].status == "Missing")]
            if not tgt:
                messagebox.showwarning(APP_NAME, "Choose a target editor first.")
            elif not keys:
                messagebox.showinfo(APP_NAME, "Nothing to find alternatives for.\n\nSelect extensions that show "
                                              "'Missing' or run an install first.")
            else:
                AltDialog(self, tgt, keys)

    App().mainloop()


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def _pick_editor(query: str) -> Editor:
    editors = detect_editors(custom_editors(load_config()))
    q = query.lower()
    for ed in editors:
        if q in ed.label.lower() or q == ed.stem:
            return ed
    sys.exit("No editor matching %r. Detected: %s" % (query, ", ".join(e.label for e in editors) or "none"))


def main(argv: Optional[List[str]] = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("gui", help="open the GUI (default)")
    sub.add_parser("list", help="list detected editors")
    p = sub.add_parser("export", help="write an editor's extensions to a file")
    p.add_argument("-e", "--editor", required=True)
    p.add_argument("-o", "--out", required=True)
    p.add_argument("--packages", choices=["sideloaded", "all", "none"], default="sideloaded",
                   help="which extensions get a .vsix in the bundle (default: sideloaded)")
    p = sub.add_parser("install", help="install extensions from a list/bundle into an editor")
    p.add_argument("file")
    p.add_argument("-e", "--editor", required=True)
    p.add_argument("--no-pin", action="store_true", help="always install the latest version")
    p.add_argument("--reinstall", action="store_true", help="don't skip already-installed extensions")
    p.add_argument("--no-suggest", action="store_true", help="don't search for alternatives for failures")
    args = ap.parse_args(argv)

    if args.cmd in (None, "gui"):
        try:
            run_gui()
        except Exception as exc:  # noqa: BLE001
            if type(exc).__name__ != "TclError":
                raise
            sys.exit("Could not open a window (%s).\nNo display (e.g. over SSH)? Use the command line instead:\n"
                     "    python ext_sharer.py list | export | install  (see --help)" % exc)
    elif args.cmd == "list":
        for ed in detect_editors(custom_editors(load_config())):
            print("%-20s %-6s %s%s" % (ed.label, ed.marketplace(), ed.cli,
                                       "  [ext dir: %s]" % ed.ext_dir if ed.ext_dir else ""))
    elif args.cmd == "export":
        ed = _pick_editor(args.editor)
        exts = list_extensions(ed)
        out, n, warns = save_export(args.out, exts, ed.label, args.packages)
        for w in warns:
            print("WARN", w)
        print("Exported %d extensions from %s to %s (%d .vsix packages)" % (len(exts), ed.label, out, n))
    elif args.cmd == "install":
        ed = _pick_editor(args.editor)
        wanted = load_manifest(args.file)
        have = {e.key: e.version for e in list_extensions(ed)}
        failed: List[Ext] = []
        with tempfile.TemporaryDirectory(prefix="extsharer-") as workdir:
            for i, e in enumerate(wanted, 1):
                pin = not args.no_pin and bool(e.version)
                cur = have.get(e.key, "")
                tag = "[%d/%d]" % (i, len(wanted))
                if cur and not args.reinstall and (not pin or cur == e.version):
                    print(tag, "skip  ", e.id)
                    continue
                status, detail = smart_install(ed, e, cur, pin, workdir)
                if status == "failed":
                    failed.append(e)
                    print(tag, "FAIL  ", e.id, "-", detail)
                else:
                    print(tag, "ok    ", e.id, "" if status == "ok" else "(%s)" % detail)
        if failed and not args.no_suggest:
            print("\nSuggested alternatives (install with: %s --install-extension <id>):" % ed.cli)
            for e in failed:
                cands = find_alternatives(ed, e, 3)
                print("  %s:" % e.id, "none found" if not cands else "")
                for c in cands:
                    print("     [%-6s] %-45s %s" % (c.confidence, c.id, c.why))
        print("Finished with %d failure(s)." % len(failed))
        sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
