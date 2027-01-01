#!/usr/bin/env python3
"""
Records GraalVM reachability metadata for Minecraft clients and popular Fabric mods.

For every Minecraft release it launches, through JudgeLib and with the native-image tracing agent attached:

  1. the vanilla client                -> entries without a condition
  2. the client with only Fabric       -> what 1 lacks, if Fabric Loader is reached
  3. the client with one mod + its     -> what 1, 2 and the dependencies lack, if that mod's
     required dependencies, per mod       entrypoint class is reached

and merges the result into versions/<version>/reachability-metadata.json. versions/<version>/sources.json
records what has been covered, so a later run only launches what is new, and which mods define classes at run time,
which a closed-world native image cannot do. Python standard library only.
"""

import argparse
import contextlib
import gzip
import hashlib
import io
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePosixPath
from typing import NamedTuple

import metadata
import runtime_classes

CI = Path(__file__).resolve().parent
VERSIONS = CI.parent / "versions"
MANIFEST_URL = "https://piston-meta.mojang.com/mc/game/version_manifest_v2.json"
FABRIC_META = "https://meta.fabricmc.net/v2"
MODRINTH = "https://api.modrinth.com/v2"
USER_AGENT = os.environ.get("HTTP_USER_AGENT", "reachability-metadata-ci/1.0")
FABRIC_CONDITION = "net.fabricmc.loader.impl.FabricLoaderImpl"

WORLD = "ci"
SCREEN = "1280x720"
START_TIMEOUT = 420
STOP_TIMEOUT = 90
PACK_START_TIMEOUT = 1200
PACK_HEAP = "8G"
SETTLE = 25  # from joining until the terrain is there; software rendering is slow
PLAYER = "MetadataCI"  # as in Launch.java
CHAT = "metadata walkthrough"
TELEPORT_REPLY = rf"Teleported .*{PLAYER}"
DRAGON_REPLY = r"Modified entity data|Nothing changed"
REPLY_TIMEOUT = 15
SAY_ATTEMPTS = 5
END = "/execute in minecraft:the_end run tp 0 128 0"

# Without its data version the game treats this as an old file and resets the graphics backend.
OPTIONS = """\
version:{data_version}
preferredGraphicsBackend:"{backend}"
onboardAccessibility:false
skipMultiplayerWarning:true
joinedFirstServer:true
tutorialStep:none
pauseOnLostFocus:false
narrator:0
renderDistance:4
simulationDistance:5
maxFps:30
soundCategory_master:0.0
"""


class Say(NamedTuple):
    text: str
    reply: str
    pause: float


WALKTHROUGH = [
    Say(CHAT, CHAT, 2),
    (["key", "F3"], 2), (["key", "F3"], 1),
    (["key", "F5"], 1), (["key", "F5"], 1), (["key", "F5"], 1),
    (["key", "F2"], 2),
    (["key", "e"], 3), (["mousemove", "640", "360", "click", "1"], 1), (["key", "Escape"], 1),
    (["keydown", "w"], 2), (["key", "space"], 1), (["keyup", "w"], 1),
    (["mousemove_relative", "--", "60", "200"], 1), (["click", "1"], 1), (["click", "3"], 1),
    (["key", "l"], 2), (["key", "Escape"], 1),
    # The dragon fight creates every phase of the dragon through reflection. Waiting for all of them to happen would
    # take a whole fight, so step through them. 9 is dying, so it comes last.
    Say(END, TELEPORT_REPLY, 25),
    *(Say(f"/data merge entity @e[type=ender_dragon,limit=1] {{DragonPhase:{phase}}}", DRAGON_REPLY, 1.5)
      for phase in (0, 1, 2, 3, 4, 5, 6, 7, 8, 10, 9)),
    (["key", "Escape"], 3),
]


def log(message) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {message}", flush=True)


# --------------------------------------------------------------------------- #
# Downloads
# --------------------------------------------------------------------------- #
def http_get(url: str, body=None) -> bytes:
    for attempt in range(4):
        try:
            headers = {"User-Agent": USER_AGENT}
            if body is not None:
                headers["Content-Type"] = "application/json"
            req = urllib.request.Request(url, data=body, headers=headers)
            with urllib.request.urlopen(req, timeout=60) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            if e.code != 429 and e.code < 500 or attempt == 3:
                raise
        except (urllib.error.URLError, TimeoutError):
            if attempt == 3:
                raise
        time.sleep(5 * 2 ** attempt)


def get_json(url: str, **query):
    if query:
        url += "?" + urllib.parse.urlencode(query)
    return json.loads(http_get(url))


def post_json(url: str, body):
    return json.loads(http_get(url, json.dumps(body).encode()))


def download(url: str, dest: Path, algorithm: str, digest: str) -> Path:
    if dest.is_file() and hashlib.new(algorithm, dest.read_bytes()).hexdigest() == digest:
        return dest
    data = http_get(url)
    if hashlib.new(algorithm, data).hexdigest() != digest:
        raise RuntimeError(f"Checksum mismatch for {url}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f"{dest.name}.{threading.get_ident()}.part")
    tmp.write_bytes(data)
    tmp.replace(dest)
    return dest


# --------------------------------------------------------------------------- #
# What to cover
# --------------------------------------------------------------------------- #
def select_versions(manifest, wanted, minimum):
    """Explicit versions, or every release from the newest down to minimum plus those already in versions/."""
    releases = [v["id"] for v in manifest["versions"] if v["type"] == "release"]
    known = {v["id"] for v in manifest["versions"]}
    for v in [*wanted, minimum]:
        if v not in known:
            raise SystemExit(f"Unknown Minecraft version: {v}")
    if wanted:
        return wanted
    if minimum not in releases:
        raise SystemExit(f"--min-version must be a release: {minimum}")
    tracked = {p.name for p in VERSIONS.iterdir() if p.is_dir()} if VERSIONS.is_dir() else set()
    cut = releases.index(minimum)
    return [v for i, v in enumerate(releases) if i <= cut or v in tracked]


class Mods:
    """The mods to cover for one Minecraft version, including their required dependencies."""

    def __init__(self, mc: str, cache: Path, compatible=()):
        self.mc = mc
        self.cache = cache
        self.compatible = list(compatible)
        self.by_id = {}

    def select(self, amount: int, include, exclude):
        slugs = list(include)
        facets = json.dumps([["project_type:mod"], ["categories:fabric"], [f"versions:{v}" for v in (self.mc, *self.compatible)],
                             ["client_side:required", "client_side:optional"]])
        offset = 0
        while amount > 0 and offset < 1000:
            hits = get_json(f"{MODRINTH}/search", facets=facets, index="downloads", limit=100, offset=offset)["hits"]
            for hit in hits:
                if hit["slug"] not in exclude and hit["slug"] not in slugs and amount > 0:
                    slugs.append(hit["slug"])
                    amount -= 1
            if len(hits) < 100:
                break
            offset += 100
        for slug in slugs:
            try:
                self.resolve(slug)
            except (LookupError, urllib.error.HTTPError) as e:
                log(f"  {slug}: skipped, {e}")
        return self

    def resolve(self, project: str, trail=()):
        info = get_json(f"{MODRINTH}/project/{urllib.parse.quote(project)}")
        pid = info["id"]
        if pid in self.by_id or pid in trail:
            return pid
        for built_for in (self.mc, *self.compatible):
            versions = get_json(f"{MODRINTH}/project/{pid}/version", loaders='["fabric"]',
                                game_versions=json.dumps([built_for]))
            if versions:
                break
        else:
            raise LookupError(f"{info['slug']} has no Fabric build for {' or '.join((self.mc, *self.compatible))}")
        version = next((v for v in versions if v["version_type"] == "release"), versions[0])
        requires = []
        for dep in version["dependencies"]:
            if dep["dependency_type"] != "required":
                continue
            dep_id = dep["project_id"] or get_json(f"{MODRINTH}/version/{dep['version_id']}")["project_id"]
            requires.append(self.resolve(dep_id, (*trail, pid)))
        self.by_id[pid] = {"slug": info["slug"], "version": version, "requires": requires,
                            "built_for": built_for}
        return pid

    def require(self, slug: str, needed) -> None:
        for mod in [m for m in self.by_id.values() if m["slug"] == slug]:
            for other in needed:
                try:
                    pid = self.resolve(other)
                except (LookupError, urllib.error.HTTPError) as e:
                    log(f"  {slug}: launched without {other}, {e}")
                    continue
                if pid not in mod["requires"]:
                    mod["requires"].append(pid)

    def closure(self, pid):
        """Every transitive dependency of pid, without pid."""
        found, queue = [], list(self.by_id[pid]["requires"])
        while queue:
            dep = queue.pop()
            if dep != pid and dep not in found and dep in self.by_id:
                found.append(dep)
                queue.extend(self.by_id[dep]["requires"])
        return found

    def jar(self, pid) -> Path:
        files = self.by_id[pid]["version"]["files"]
        file = next((f for f in files if f["primary"]), files[0])
        sha = file["hashes"]["sha512"]
        return download(file["url"], self.cache / f"{sha[:24]}.jar", "sha512", sha)


def mod_ids(jar) -> list:
    with zipfile.ZipFile(jar) as zf:
        names = set(zf.namelist())
        if "fabric.mod.json" not in names:
            return []
        mod = mod_json(zf, "fabric.mod.json")
        ids = [mod["id"]]
        for nested in mod.get("jars", []):
            if nested["file"] in names:
                ids += mod_ids(io.BytesIO(zf.read(nested["file"])))
        return ids


def ignore_minecraft_version(ids) -> dict:
    return {"version": 1, "overrides": {i: {"-depends": {"minecraft": ""}} for i in sorted(set(ids))}}


def mod_links(jar):
    with zipfile.ZipFile(jar) as zf:
        names = set(zf.namelist())
        if "fabric.mod.json" not in names:
            return [], set()
        mod = mod_json(zf, "fabric.mod.json")
        ids, depends = [mod["id"], *mod.get("provides", [])], set(mod.get("depends", {}))
        for nested in mod.get("jars", []):
            if nested["file"] in names:
                nested_ids, nested_depends = mod_links(io.BytesIO(zf.read(nested["file"])))
                ids += nested_ids
                depends |= nested_depends
        return ids, depends


def jar_contents(jar) -> set:
    found = set()
    with zipfile.ZipFile(jar) as zf:
        for name in zf.namelist():
            if name.endswith(".jar"):
                found |= jar_contents(io.BytesIO(zf.read(name)))
            elif not name.endswith("/"):
                found.add(name)
    return found


class Modpack(Mods):
    def __init__(self, link: str, cache: Path):
        super().__init__(None, cache / "mods")
        self.files = {}
        self.jars = []
        self.slug = None
        pack = self.fetch(link, cache / "modpacks")
        self.version_id = hashlib.sha512(pack.read_bytes()).hexdigest()[:24]
        try:
            self.read(pack)
        except (zipfile.BadZipFile, KeyError, TypeError, ValueError) as e:
            raise RunFailed(f"{link} is not a valid .mrpack: {e!r}")

    def fetch(self, link: str, cache: Path) -> Path:
        if "://" not in link:
            path = Path(link).expanduser()
            if not path.is_file():
                raise RunFailed(f"{link} is neither a file nor a link")
            return path
        url = urllib.parse.urlsplit(link)
        if url.scheme != "https":
            raise RunFailed(f"{link} is not an https link")
        parts = [urllib.parse.unquote(part) for part in url.path.split("/") if part]
        if url.hostname not in ("modrinth.com", "www.modrinth.com"):
            data = http_get(link)
            path = cache / f"{hashlib.sha512(data).hexdigest()[:24]}.mrpack"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            return path
        if len(parts) < 2:
            raise RunFailed(f"{link} is not the page of a modpack")
        project = f"{MODRINTH}/project/{urllib.parse.quote(parts[1], safe='')}"
        info = get_json(project)
        if info["project_type"] != "modpack":
            raise RunFailed(f"{link} is a {info['project_type']}, not a modpack")
        self.slug = info["slug"]
        versions = get_json(f"{project}/version", loaders='["fabric"]')
        if len(parts) > 3 and parts[2] == "version":
            versions = [v for v in versions if parts[3] in (v["id"], v["version_number"])]
        if not versions:
            raise RunFailed(f"{link} has no such version for Fabric")
        version = next((v for v in versions if v["version_type"] == "release"), versions[0])
        file = next((f for f in version["files"] if f["primary"]), version["files"][0])
        sha = file["hashes"]["sha512"]
        return download(file["url"], cache / f"{sha[:24]}.mrpack", "sha512", sha)

    def read(self, pack: Path) -> None:
        with zipfile.ZipFile(pack) as zf:
            index = json.loads(zf.read("modrinth.index.json"))
            if index["game"] != "minecraft" or "fabric-loader" not in index["dependencies"]:
                raise RunFailed(f"{index['name']} is not a Fabric modpack")
            self.mc = index["dependencies"]["minecraft"]
            self.name, self.version = index["name"], index["versionId"]
            self.slug = self.slug or re.sub(r"[^a-z0-9]+", "-", self.name.lower()).strip("-") or self.version_id
            listed = [f for f in index["files"] if f.get("env", {}).get("client") not in ("unsupported", "optional")]
            with ThreadPoolExecutor(8) as pool:
                files = dict(zip([self.inside(f["path"]) for f in listed], pool.map(self.obtain, listed)))
            for folder in ("overrides/", "client-overrides/"):
                for name in zf.namelist():
                    if name.startswith(folder) and not name.endswith("/"):
                        files[self.inside(name[len(folder):])] = self.store(zf.read(name), name)
        mods = {}
        for path, file in files.items():
            if path.parent == PurePosixPath("mods") and path.suffix == ".jar":
                self.jars.append(file)
                mods[file] = mod_links(file)
                if not mods[file][0]:
                    log(f"  {path.name}: not a Fabric mod")
            elif path != PurePosixPath("options.txt") and path.parts[0] != "saves":
                self.files[path] = file
        self.identify({file: links for file, links in mods.items() if links[0]})

    @staticmethod
    def inside(path: str) -> PurePosixPath:
        found = PurePosixPath(path)
        if not found.parts or found.is_absolute() or ".." in found.parts or "\\" in path or ":" in path:
            raise RunFailed(f"the modpack has a file outside of the game directory: {path}")
        return found

    def cached(self, sha: str, name: str) -> Path:
        return self.cache / f"{sha[:24]}{PurePosixPath(name).suffix}"

    def obtain(self, file) -> Path:
        sha = file["hashes"]["sha512"]
        error = RunFailed(f"{file['path']} has no https download")
        for url in file["downloads"]:
            if url.startswith("https://"):
                try:
                    return download(url, self.cached(sha, file["path"]), "sha512", sha)
                except (OSError, RuntimeError) as e:
                    error = e
        raise error

    def store(self, data: bytes, name: str) -> Path:
        path = self.cached(hashlib.sha512(data).hexdigest(), name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def identify(self, mods) -> None:
        hashes = {file: hashlib.sha512(file.read_bytes()).hexdigest() for file in mods}
        known = post_json(f"{MODRINTH}/version_files", {"hashes": list(hashes.values()), "algorithm": "sha512"})
        projects = sorted({v["project_id"] for v in known.values()})
        slugs = {}
        for at in range(0, len(projects), 100):
            for project in get_json(f"{MODRINTH}/projects", ids=json.dumps(projects[at:at + 100])):
                slugs[project["id"]] = project["slug"]
        providers = {}
        for file, (ids, _) in mods.items():
            for mod_id in ids[1:]:
                providers.setdefault(mod_id, ids[0])
        providers.update({ids[0]: ids[0] for ids, _ in mods.values()})
        hosted = {}
        for file, (ids, _) in mods.items():
            if hashes[file] in known:
                hosted[known[hashes[file]]["project_id"]] = hosted[known[hashes[file]]["id"]] = ids[0]
        used = set()
        for file, (ids, depends) in mods.items():
            version = known.get(hashes[file])
            slug = slugs.get(version["project_id"], ids[0]) if version else ids[0]
            if slug in used:
                slug = ids[0]
            used.add(slug)
            if version is None:
                with zipfile.ZipFile(file) as zf:
                    mod = mod_json(zf, "fabric.mod.json")
                version = {"id": hashes[file][:24], "version_number": mod["version"]}
            requires = {providers[d] for d in depends - set(ids) if d in providers}
            for dep in version.get("dependencies", []):
                if dep["dependency_type"] == "required":
                    requires.add(hosted.get(dep["project_id"] or dep["version_id"], ids[0]))
            requires.discard(ids[0])
            self.by_id[ids[0]] = {"slug": slug, "version": version, "requires": sorted(requires),
                                  "built_for": self.mc, "jar": file}

    def resolve(self, project: str, trail=()):
        for pid, mod in self.by_id.items():
            if mod["slug"] == project:
                return pid
        raise LookupError(f"{project} is not in the modpack")

    def jar(self, pid) -> Path:
        return self.by_id[pid]["jar"]

    def dependency_overrides(self) -> dict:
        path = PurePosixPath("config/fabric_loader_dependencies.json")
        return {path: self.files[path]} if path in self.files else {}

    def owners(self, conditions) -> dict:
        found = {}
        for pid, condition in conditions.items():
            for name in jar_contents(self.jar(pid)):
                found.setdefault(name, set()).add(condition)
        return {name: classes.copy().pop() for name, classes in found.items() if len(classes) == 1 and None not in classes}


def split_by_owner(doc, owners) -> dict:
    out = {}
    for path, entries in metadata.sections(doc):
        for entry in entries:
            about = entry.get("type", entry.get("glob", ""))
            if isinstance(about, dict):
                about = about.get("proxy") or about.get("lambda", {}).get("declaringClass", "")
            names = about if isinstance(about, list) else [about]
            if "type" in entry:
                names = [name.removesuffix("[]").replace(".", "/") + ".class" for name in names if isinstance(name, str)]
            condition = next((owners[name] for name in names if name in owners), FABRIC_CONDITION)
            metadata.append(out.setdefault(condition, {}), path, entry)
    return out


JSON_EXTRAS = re.compile(r'("(?:\\.|[^"\\])*")|/\*.*?\*/|//[^\n]*|#[^\n]*|,(?=(?:\s|/\*.*?\*/|//[^\n]*|#[^\n]*)*[}\]])', re.S)


def mod_json(zf, name) -> dict:
    text = zf.read(name).decode("utf-8-sig")
    try:
        found = json.loads(text, strict=False)
    except ValueError:
        try:
            found = json.loads(JSON_EXTRAS.sub(lambda m: m[1] or " ", text), strict=False)
        except ValueError as e:
            raise ValueError(f"{name} is not valid JSON: {e}") from None
    if not isinstance(found, dict):
        raise ValueError(f"{name} does not contain a JSON object")
    return found


def condition_class(jar) -> str:
    """The class whose initialization means "this mod is present". It has to live in the mod's own jar, because a
    bundled library can also be there without the mod.

    An entry is only usable once its condition is reached, so the earliest class wins: Fabric creates language
    adapters first and then runs preLaunch, main and client. Mods without those still have a mixin plugin or an entrypoint for another mod. Wrapper jars
    such as Fabric API have no classes at all; the first bundled mod that has a condition class stands in for them.
    """
    with zipfile.ZipFile(jar) as zf:
        names = set(zf.namelist())
        if "fabric.mod.json" not in names:
            return None

        mod = mod_json(zf, "fabric.mod.json")
        entrypoints = mod.get("entrypoints", {})

        def of_stage(stage):
            values = entrypoints.get(stage, [])
            for value in values if isinstance(values, list) else [values]:
                yield (value["value"] if isinstance(value, dict) else value).split("::")[0]

        stages = ("preLaunch", "main", "client")
        candidates = list(mod.get("languageAdapters", {}).values())
        candidates += [name for stage in stages for name in of_stage(stage)]
        for config in mod.get("mixins", []):
            config = config["config"] if isinstance(config, dict) else config
            if config in names:
                try:
                    candidates.append(mod_json(zf, config).get("plugin"))
                except ValueError as e:
                    log(f"  {mod.get('id')}: skipped a mixin config, {e}")
        candidates += [name for stage in entrypoints if stage not in stages for name in of_stage(stage)]
        for name in candidates:
            if name and name.replace(".", "/") + ".class" in names:
                return name

        if not any(name.endswith(".class") for name in names):
            for nested in mod.get("jars", []):
                found = nested["file"] in names and condition_class(io.BytesIO(zf.read(nested["file"])))
                if found:
                    return found
    return None


# --------------------------------------------------------------------------- #
# Running the game
# --------------------------------------------------------------------------- #
class RunFailed(Exception):
    pass


def run_xdotool(env, *command):
    return subprocess.run(["xdotool", *command], env=env, timeout=30, capture_output=True, text=True)


def visible_windows(env) -> list:
    return run_xdotool(env, "search", "--onlyvisible", "--maxdepth", "1", "--name", "").stdout.split()


def game_window(env, before) -> str:
    """The largest window on the screen that was not there before the launch. Leaves the pointer on it."""
    screen = [int(side) for side in SCREEN.split("x")]
    found = {}
    for window in visible_windows(env):
        shell = run_xdotool(env, "getwindowgeometry", "--shell", window).stdout
        g = {k: int(v) for k, v in re.findall(r"^(X|Y|WIDTH|HEIGHT)=(-?\d+)$", shell, re.M)}
        if window not in before and len(g) == 4:
            left, top = max(g["X"], 0), max(g["Y"], 0)
            right, bottom = min(g["X"] + g["WIDTH"], screen[0]), min(g["Y"] + g["HEIGHT"], screen[1])
            found[window] = (left, top, right, bottom)
    usable = {w: box for w, box in found.items() if box[2] - box[0] >= 100 and box[3] - box[1] >= 100}
    if not usable:
        raise RunFailed(f"no Minecraft window, the screen has {found or 'no windows'}")
    window = max(usable, key=lambda w: (usable[w][2] - usable[w][0]) * (usable[w][3] - usable[w][1]))
    left, top, right, bottom = usable[window]
    run_xdotool(env, "mousemove", str((left + right) // 2), str((top + bottom) // 2))
    return window


class Harness:
    def __init__(self, args, mc: str, name: str):
        self.args = args
        self.mc = mc
        self.java = str(args.graalvm / "bin" / "java")
        self.dir = args.work / "runs" / name
        self.world = self.dir / "world"
        self.generated = {}
        shutil.rmtree(self.dir, ignore_errors=True)
        self.dir.mkdir(parents=True)

    def judgelib(self, *command, heap="3G") -> list:
        return [self.java, f"-Dheap={heap}", "-cp", str(self.args.judgelib), str(CI / "Launch.java"), *map(str, command)]

    def install(self, loader: str) -> None:
        out = self.dir / f"install-{loader.lower()}.log"
        with open(out, "wb") as f:
            code = subprocess.run(self.judgelib("install", loader, self.mc, self.args.work / "cache",
                                                self.dir / "instances" / loader, self.args.graalvm),
                                  stdout=f, stderr=subprocess.STDOUT, timeout=1800).returncode
        if code != 0:
            raise RunFailed(f"installing {loader} failed, see {out}")

    def classpath(self, loader: str) -> list:
        config = json.loads((self.dir / "instances" / loader / "instancecfg.json").read_text())
        return [Path(p) for p in config["classpath"].split(os.pathsep) if p.endswith(".jar")]

    def data_version(self) -> int:
        with zipfile.ZipFile(self.args.work / "cache" / "libraries" / "versions" / self.mc / f"{self.mc}.jar") as jar:
            return json.loads(jar.read("version.json"))["world_version"]

    def start_server(self, server):
        """Starts the vanilla server in offline mode. Its world is also what the singleplayer runs load."""
        home = self.dir / "server"
        home.mkdir()
        jar = download(server["url"], self.args.work / "cache" / "servers" / f"{server['sha1']}.jar",
                       "sha1", server["sha1"])
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        (home / "eula.txt").write_text("eula=true\n")
        (home / "server.properties").write_text(
            f"online-mode=false\nenforce-secure-profile=false\nwhite-list=false\nenforce-whitelist=false\nserver-ip=127.0.0.1\nserver-port={port}\n"
            f"level-name={WORLD}\nlevel-seed=metadata\ngamemode=creative\nview-distance=5\nmax-tick-time=-1\n")
        # Without an account the server derives the UUID from the name. The op command would do so from the lower-case
        # name, which is a different player.
        player = uuid.UUID(bytes=hashlib.md5(f"OfflinePlayer:{PLAYER}".encode()).digest(), version=3)
        (home / "ops.json").write_text(json.dumps([{"uuid": str(player), "name": PLAYER, "level": 4,
                                                    "bypassesPlayerLimit": False}]))
        out = home / "server.log"
        process = subprocess.Popen([self.java, "-Xmx1500M", "-jar", str(jar), "nogui"], cwd=home,
                                   stdin=subprocess.PIPE, stdout=open(out, "wb"), stderr=subprocess.STDOUT)
        try:
            self.wait_for(out, "Done (", process, START_TIMEOUT)
            process.stdin.write(b"save-all flush\n")
            process.stdin.flush()
            self.wait_for(out, "Saved the game", process, 120)
            shutil.copytree(home / WORLD, self.world, ignore=shutil.ignore_patterns("session.lock"))
            self.allow_commands(self.world / "level.dat")
        except BaseException:
            process.kill()
            process.wait()
            raise
        return process, port

    @staticmethod
    def allow_commands(level: Path) -> None:
        """Turns on cheats for singleplayer. Server worlds have the tag, but set to 0."""
        data = gzip.decompress(level.read_bytes())
        tag = b"\x01\x00\x0dallowCommands"  # TAG_Byte, name length, name
        if data.count(tag) != 1:
            raise RunFailed(f"no allowCommands in {level}")
        at = data.index(tag) + len(tag)
        level.write_bytes(gzip.compress(data[:at] + b"\x01" + data[at + 1:]))

    @staticmethod
    def stop_server(process) -> None:
        try:
            process.communicate(b"stop\n", timeout=60)
        except (subprocess.TimeoutExpired, BrokenPipeError):
            process.kill()
            process.wait()

    @staticmethod
    def wait_for(path: Path, text: str, process, timeout: int) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if text.encode() in path.read_bytes():
                return
            if process.poll() is not None:
                raise RunFailed(f"exited with {process.returncode} before {text!r}, see {path}")
            time.sleep(1)
        raise RunFailed(f"no {text!r} within {timeout}s, see {path}")

    def record(self, name: str, loader: str, mods=(), port=None, backend="default", unlisted=(), files=None,
               heap="3G", timeout=START_TIMEOUT) -> dict:
        """Launches the client, joins a world, plays a little and returns what the agent recorded."""
        run = self.dir / name
        shutil.rmtree(run, ignore_errors=True)
        instance = run / "instance"
        game = instance / "minecraft"
        (game / "mods").mkdir(parents=True)
        config = json.loads((self.dir / "instances" / loader / "instancecfg.json").read_text())
        config.update(instanceDir=str(instance), gameDir=str(game))
        (instance / "instancecfg.json").write_text(json.dumps(config))
        (game / "options.txt").write_text(OPTIONS.format(data_version=self.data_version(), backend=backend))
        for jar in mods:
            shutil.copy(jar, game / "mods")
        for path, file in (files or {}).items():
            (game / path).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(file, game / path)
        if unlisted:
            (game / "config").mkdir()
            (game / "config" / "fabric_loader_dependencies.json").write_text(
                json.dumps(ignore_minecraft_version(unlisted)))

        if port is None:
            shutil.copytree(self.world, game / "saves" / WORLD)
            join = ["--quickPlaySingleplayer", WORLD]
        else:
            join = ["--quickPlayMultiplayer", f"127.0.0.1:{port}"]

        agent, out = run / "agent", run / "game.log"
        display_read, display_write = os.pipe()
        xvfb = subprocess.Popen(["Xvfb", "-displayfd", str(display_write), "-screen", "0", f"{SCREEN}x24",
                                 "-nolisten", "tcp"], pass_fds=[display_write],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        os.close(display_write)
        launcher = None
        try:
            with os.fdopen(display_read) as f:
                number = f.readline().strip()
            if not number:
                raise RunFailed("Xvfb did not start")
            env = {k: v for k, v in os.environ.items() if k not in ("WAYLAND_DISPLAY", "XAUTHORITY")}
            # Xvfb may have no GLX visual with sRGB, which the game asks for. EGL does not need one.
            env["SDL_VIDEO_FORCE_EGL"] = "1"
            env.update(DISPLAY=f":{number}", LIBGL_ALWAYS_SOFTWARE="1", __GLX_VENDOR_LIBRARY_NAME="mesa",
                       SDL_VIDEODRIVER="x11", SDL_VIDEO_DRIVER="x11", XDG_SESSION_TYPE="x11", ALSOFT_DRIVERS="null")
            before = visible_windows(env)
            launcher = subprocess.Popen(
                self.judgelib("launch", loader, self.mc, self.args.work / "cache", instance, self.args.graalvm,
                              agent, *join, heap=heap),
                env=env, stdin=subprocess.DEVNULL, stdout=open(out, "wb"), stderr=subprocess.STDOUT,
                start_new_session=True)
            joined = out if port is None else self.dir / "server" / "server.log"
            self.wait_for(joined, f"{PLAYER} joined the game", launcher, timeout)
            time.sleep(SETTLE)
            try:
                self.play(env, out, before)
            finally:
                with contextlib.suppress(subprocess.TimeoutExpired):
                    subprocess.run(["import", "-window", "root", str(run / "screen.png")], env=env, timeout=30,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if launcher.poll() is not None:
                raise RunFailed(f"the game exited during the walkthrough, see {out}")
            text = out.read_text(errors="replace")
            used = re.search(r"Using graphics backend (\w+)", text)
            if used and backend not in ("default", used[1].lower()):
                log(f"  {name}: this machine has no {backend}, the game used {used[1]}; its metadata will be missing")
            if CHAT not in text or not re.search(TELEPORT_REPLY, text) or "Modified entity data" not in text:
                # Mods may well rebind or cover the chat, but plain Minecraft has to react to the input.
                if not mods:
                    raise RunFailed(f"the walkthrough had no effect, see {run / 'screen.png'}")
                log(f"  {name}: the chat or the trip to the End did not get through")
            self.stop_game(launcher)
        finally:
            if launcher and launcher.poll() is None:
                os.killpg(launcher.pid, signal.SIGKILL)
                launcher.wait()
            xvfb.terminate()
            xvfb.wait()
        doc = metadata.clean(metadata.load(agent / "reachability-metadata.json"))
        if not doc.get("reflection"):
            raise RunFailed(f"the agent wrote no metadata to {agent}")
        classes = run / "classes.txt"
        if not classes.is_file():
            raise RunFailed(f"the JVM wrote no class loading log to {classes}")
        self.generated[name] = runtime_classes.observed(classes)
        if not self.args.keep:
            classes.unlink()
            shutil.rmtree(instance, ignore_errors=True)
        return doc

    @staticmethod
    def play(env, out: Path, before) -> None:
        def xdotool(*command):
            return run_xdotool(env, *command)

        def replies(pattern: str) -> int:
            text = "\n".join(line for line in out.read_text(errors="replace").splitlines() if "[CHAT]" in line)
            return len(re.findall(pattern, text))

        def replied(pattern: str, before: int, timeout: float) -> bool:
            deadline = time.monotonic() + timeout
            while replies(pattern) <= before:
                if time.monotonic() > deadline:
                    return False
                time.sleep(0.25)
            return True

        def say(step: Say, attempts: int) -> bool:
            before = replies(step.reply)
            for attempt in range(1, attempts + 1):
                xdotool("key", "t")
                time.sleep(attempt)
                xdotool("type", "--delay", "25", step.text)
                time.sleep(0.5 * attempt)
                xdotool("key", "Return")
                if replied(step.reply, before, REPLY_TIMEOUT):
                    time.sleep(step.pause)
                    return True
                xdotool("key", "Escape")
                time.sleep(attempt)
                if replies(step.reply) > before:
                    return True
            return False

        # There is no window manager, so nothing else gives the window keyboard focus.
        xdotool("windowfocus", game_window(env, before))
        attempts = SAY_ATTEMPTS
        for step in WALKTHROUGH:
            if isinstance(step, Say):
                attempts = SAY_ATTEMPTS if say(step, attempts) else 1
            else:
                command, pause = step
                xdotool(*command)
                time.sleep(pause)

    @staticmethod
    def stop_game(launcher) -> None:
        """SIGTERM lets the JVM shut down in order, which is when the agent writes its output."""
        children = Path(f"/proc/{launcher.pid}/task").glob("*/children")
        for pid in " ".join(c.read_text() for c in children).split():
            os.kill(int(pid), signal.SIGTERM)
        try:
            launcher.wait(STOP_TIMEOUT)
        except subprocess.TimeoutExpired:
            raise RunFailed(f"the game did not stop within {STOP_TIMEOUT}s")


# --------------------------------------------------------------------------- #
# What the walkthrough cannot reach
# --------------------------------------------------------------------------- #
def class_names(jars) -> set:
    names = set()
    for jar in jars:
        with zipfile.ZipFile(jar) as zf:
            names.update(n[:-6].replace("/", ".") for n in zf.namelist() if n.endswith(".class"))
    return names


def authlib_metadata(jars) -> dict:
    """Authlib's JSON classes. CI plays without an account, so the game never gets to parse most of the responses."""
    authlib = [jar for jar in jars if jar.name.startswith("authlib-")]
    found = [n for n in class_names(authlib) if re.search(r"\.(request|response)\.", n)]
    if not found:
        raise RunFailed("authlib has no request and response classes, authlib_metadata needs an update")
    return {"reflection": [{"type": name, "allDeclaredFields": True, "allDeclaredConstructors": True,
                            "allDeclaredMethods": True, "unsafeAllocated": True} for name in sorted(found)]}


def nearest_covered(manifest, mc: str):
    """The covered version released closest to mc."""
    order = [v["id"] for v in manifest["versions"]]
    covered = [v for v in order if v != mc and (VERSIONS / v / "reachability-metadata.json").is_file()]
    return min(covered, key=lambda v: abs(order.index(v) - order.index(mc)), default=None)


def carry_forward(doc, jars) -> dict:
    """The vanilla entries of another version that still make sense for the version with these jars. This keeps what
    was recorded by hand, for example with a real account or in the End."""
    classes = class_names(jars)

    def applies(name) -> bool:
        base = name.removesuffix("[]")
        if "." not in base:  # primitives, or obfuscated names, which mean another class in every version
            return base in ("boolean", "byte", "char", "short", "int", "long", "float", "double")
        return base in classes or not base.startswith(("net.minecraft.", "com.mojang."))

    out = {}
    for path, entries in metadata.sections(metadata.unconditional(metadata.clean(doc))):
        for entry in entries:
            if not isinstance(entry.get("type"), str) or applies(entry["type"]):
                metadata.append(out, path, entry)
    return out


def fabric_supports(mc: str) -> bool:
    try:
        return bool(get_json(f"{FABRIC_META}/versions/loader/{urllib.parse.quote(mc)}"))
    except urllib.error.HTTPError as e:
        if e.code in (400, 404):
            return False
        raise


# --------------------------------------------------------------------------- #
# Classes defined at run time
# --------------------------------------------------------------------------- #
def scan_jars(args, sources, records, mods: Mods, version) -> list:
    """Looks for defineClass calls in every jar that sources.json has no scan of. Returns what was scanned."""
    client = version["downloads"]["client"]
    jars = {"minecraft": (sources, lambda: download(
        client["url"], args.work / "cache" / "clients" / f"{client['sha1']}.jar", "sha1", client["sha1"]))}
    for pid, mod in mods.by_id.items():
        state = records.get(mod["slug"])
        if state and state["version_id"] == mod["version"]["id"]:
            jars[mod["slug"]] = (state, lambda pid=pid: mods.jar(pid))
    scanned = []
    for name, (state, jar) in jars.items():
        if "callers" in state.get("runtime_classes", {}):
            continue
        try:
            note_runtime_classes(state, callers=runtime_classes.scan(jar()))
            scanned.append(name)
        except Exception as e:
            log(f"  {name}: could not look for defineClass calls, {e}")
    return scanned


def note_runtime_classes(state, **found) -> None:
    state["runtime_classes"] = {**state.get("runtime_classes", {}), **found}


def unhandled_classes(sources, records) -> dict:
    states = {"minecraft": sources, "fabric": sources.get("fabric", {}), **records}
    found = {name: runtime_classes.unhandled(state.get("runtime_classes", {})) for name, state in states.items()}
    return {name: classes for name, classes in found.items() if classes}


def describe_unhandled(mc: str, sources, records, names) -> list:
    lines = []
    for name, classes in unhandled_classes(sources, records).items():
        line = f"{mc}: {name} defines classes at run time that MCNativeTools does not handle: {', '.join(classes)}"
        log(f"  WARNING {line}")
        if name in names:
            lines.append(line)
    return lines


def commit(args, mc: str, message: str, *paths) -> None:
    if not args.commit:
        return
    subprocess.run(["git", "add", "--", *map(str, paths)], cwd=CI.parent, check=True)
    if subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=CI.parent).returncode:
        subprocess.run(["git", "commit", "-q", "-m", f"{mc}: update reachability metadata", "-m", message],
                       cwd=CI.parent, check=True)


# --------------------------------------------------------------------------- #
# One Minecraft version
# --------------------------------------------------------------------------- #
def covered(sources, mod) -> dict:
    tables = [sources["mods"], *(pack["mods"] for pack in sources.get("modpacks", {}).values())]
    states = [table[mod["slug"]] for table in tables if mod["slug"] in table]
    states = [state for state in states if state["version_id"] == mod["version"]["id"]]
    return next((state for state in states if state["status"] == "ok"), states[0] if states else None)


def cover(args, manifest, mc: str, deadline: float, pack: Modpack = None) -> list:
    """Brings versions/<mc> up to date. Returns a line for the report, or an empty list if nothing was new."""
    target = VERSIONS / mc / "reachability-metadata.json"
    sources_path = VERSIONS / mc / "sources.json"
    sources = metadata.load(sources_path) or {"minecraft": mc, "mods": {}}
    config = json.loads((CI / "mods.json").read_text())
    mods = pack or Mods(mc, args.work / "cache" / "mods", config["compatible"].get(mc, ()))
    title = f"{mc}, modpack {pack.name} {pack.version}" if pack else mc
    # A new release often has to do without Fabric for some days. A later run adds it.
    loaders = ["VANILLA"]
    if fabric_supports(mc):
        loaders.append("FABRIC")
        if not pack:
            mods.select(args.mods, config["include"], config["exclude"])
    elif pack:
        raise RunFailed("no Fabric Loader for this version")
    else:
        log(f"{mc}: no Fabric Loader yet")
    for slug, needed in config.get("requires", {}).items():
        mods.require(slug, needed)

    conditions = {pid: config["conditions"].get(mod["slug"]) or condition_class(mods.jar(pid))
                  for pid, mod in mods.by_id.items()} if pack else {}
    alone = [pid for pid in mods.by_id if not pack or conditions[pid]]
    previous = sources.get("modpacks", {}).get(pack.slug, {}) if pack else {}
    launch_pack = pack and (args.force or previous.get("version_id") != pack.version_id
                            or previous["status"] == "postponed"
                            or args.retry_failed and previous["status"] == "failed")
    records = previous.get("mods", {}) if pack else sources["mods"]

    def is_new(pid):
        mod = mods.by_id[pid]
        done = covered(sources, mod) if pack else sources["mods"].get(mod["slug"])
        if done is None or done["version_id"] != mod["version"]["id"]:
            return True
        return args.force or args.retry_failed and done["status"] == "failed"

    todo = [pid for pid in alone if is_new(pid)]
    need_baseline = args.force or any(loader.lower() not in sources for loader in loaders)
    entry = next(v for v in manifest["versions"] if v["id"] == mc)
    version = get_json(entry["url"])
    if not todo and not need_baseline and not launch_pack:
        if args.plan:
            log(f"{title}: up to date")
            return []
        scanned = scan_jars(args, sources, records, mods, version)
        unhandled = describe_unhandled(mc, sources, records, scanned)
        if not scanned:
            log(f"{title}: up to date")
            return []
        metadata.save(sources_path, sources)
        report = f"{title}: checked {len(scanned)} jars for classes defined at run time"
        commit(args, mc, "\n".join([report, *unhandled]), sources_path)
        return [report, *unhandled]
    log(f"{title}: {'baseline and ' if need_baseline else ''}{'the whole modpack and ' if launch_pack else ''}{len(todo)} of {len(mods.by_id)} mods to record")
    if args.plan:
        for pid in todo:
            mod = mods.by_id[pid]
            print(f"  {mod['slug']} {mod['version']['version_number']}"
                  + (f" (built for {mod['built_for']})" if mod["built_for"] != mc else ""))
        return []

    harness = Harness(args, mc, f"{mc}-{pack.slug}" if pack else mc)
    for loader in loaders:
        harness.install(loader)

    def attempt(name, *run_args, **run_kwargs):
        try:
            return harness.record(name, *run_args, **run_kwargs)
        except RunFailed as e:
            log(f"  {name}: {e}; trying once more")
            return harness.record(name, *run_args, **run_kwargs)

    # The baselines are always recorded, because the mods are diffed against them.
    server, port = harness.start_server(version["downloads"]["server"])
    try:
        with ThreadPoolExecutor(args.jobs) as pool:
            baseline = {
                (loader, kind): pool.submit(attempt, f"{loader.lower()}-{kind}", loader,
                                            port=port if kind == "multiplayer" else None,
                                            backend="vulkan" if kind == "multiplayer" else "opengl")
                for loader in loaders for kind in ("singleplayer", "multiplayer")
                # Two clients with the same name cannot be on the server at once, so Fabric only does singleplayer.
                if (loader, kind) != ("FABRIC", "multiplayer")
            }
            baseline = {k: f.result() for k, f in baseline.items()}
    finally:
        harness.stop_server(server)
    vanilla, fabric = {}, {}
    for (loader, _), doc in baseline.items():
        metadata.merge_into(vanilla if loader == "VANILLA" else fabric, doc)
    log(f"  baseline: {metadata.count(vanilla)} vanilla entries, {metadata.count(fabric)} with Fabric")

    doc = metadata.load(target)
    metadata.merge_into(doc, vanilla)
    jars = harness.classpath("VANILLA")
    metadata.merge_into(doc, authlib_metadata(jars))
    if not target.is_file():
        source = nearest_covered(manifest, mc)
        if source:
            carried = carry_forward(metadata.load(VERSIONS / source / target.name), jars)
            log(f"  {metadata.merge_into(doc, carried)} entries carried over from {source}")
            sources["carried_from"] = source
    unconditional = metadata.unconditional(doc)
    metadata.merge_into(doc, metadata.with_condition(metadata.subtract(fabric, unconditional), FABRIC_CONDITION))
    for loader in loaders:
        sources[loader.lower()] = {"graalvm": args.graalvm_version}
    generated = {loader: set().union(*(harness.generated[f"{l.lower()}-{kind}"] for l, kind in baseline if l == loader))
                 for loader in loaders}
    note_runtime_classes(sources, generated=sorted(generated["VANILLA"]))
    if "FABRIC" in loaders:
        note_runtime_classes(sources["fabric"], generated=sorted(generated["FABRIC"] - generated["VANILLA"]))

    def record_mod(pid):
        """Launches one mod with its dependencies. Raises RunFailed if it does not get into a world."""
        if time.monotonic() > deadline:
            return None
        slug = mods.by_id[pid]["slug"]
        used = [pid, *mods.closure(pid)]
        jars = [mods.jar(p) for p in used]
        unlisted = [i for p, jar in zip(used, jars) if mods.by_id[p]["built_for"] != mc for i in mod_ids(jar)]
        condition = conditions.get(pid) or config["conditions"].get(slug) or condition_class(jars[0])
        if condition is None:
            raise RunFailed("found no class to use as the condition, set one under conditions in ci/mods.json")
        started = time.monotonic()
        recorded = attempt(f"mod-{slug}", "FABRIC", mods=jars, unlisted=unlisted,
                           files=pack.dependency_overrides() if pack else None)
        log(f"  {slug}: recorded in {time.monotonic() - started:.0f}s")
        return condition, recorded, harness.generated[f"mod-{slug}"]

    whole, status = None, previous.get("status")
    if launch_pack:
        status = "postponed"
        if time.monotonic() <= deadline:
            try:
                whole = attempt("modpack", "FABRIC", mods=pack.jars, files=pack.files, heap=PACK_HEAP,
                                timeout=PACK_START_TIMEOUT)
                status = "ok"
            except Exception as e:
                log(f"  the whole modpack: failed, {e}")
                status = "failed"
    if pack:
        records = {}
        for pid, mod in mods.by_id.items():
            state = covered(sources, mod)
            if state:
                records[mod["slug"]] = dict(state)
            elif pid not in alone:
                records[mod["slug"]] = {"version": mod["version"]["version_number"],
                                        "version_id": mod["version"]["id"], "status": "modpack only"}

    # A mod's metadata must not repeat its dependencies', so those are recorded even if they are not new.
    wanted = list(dict.fromkeys(p for pid in todo for p in [pid, *mods.closure(pid)] if p in alone))
    with ThreadPoolExecutor(args.jobs) as pool:
        futures = {pid: pool.submit(record_mod, pid) for pid in wanted}
    results = {}
    failed, postponed = [], 0
    for pid, future in futures.items():
        mod = mods.by_id[pid]
        state = {"version": mod["version"]["version_number"], "version_id": mod["version"]["id"]}
        if mod["built_for"] != mc:
            state["built_for"] = mod["built_for"]
        try:
            results[pid] = future.result()
        except Exception as e:  # one broken mod must not lose the others
            log(f"  {mod['slug']}: failed, {e}")
            failed.append(mod["slug"])
            records[mod["slug"]] = {**state, "status": "failed"}
            continue
        if results[pid] is None:
            postponed += 1
        else:
            records[mod["slug"]] = {**state, "status": "ok", "condition": results[pid][0]}

    recorded = 0
    for pid in wanted:
        if not results.get(pid):
            continue
        condition, own, defined = results[pid]
        deps = [results[p][1] for p in mods.closure(pid) if results.get(p)]
        extra = metadata.subtract(own, unconditional, fabric, *deps)
        known = set().union(*generated.values(), *(results[p][2] for p in mods.closure(pid) if results.get(p)))
        note_runtime_classes(records[mods.by_id[pid]["slug"]], generated=sorted(defined - known))
        metadata.merge_into(doc, metadata.with_condition(extra, condition))
        log(f"  {mods.by_id[pid]['slug']}: {metadata.count(extra)} entries if {condition} is reached")
        recorded += 1

    if whole:
        usable = {None, FABRIC_CONDITION, *conditions.values()}
        extra = metadata.subtract(whole, metadata.applying(doc, usable), fabric)
        for condition, part in split_by_owner(extra, pack.owners(conditions)).items():
            metadata.merge_into(doc, metadata.with_condition(part, condition))
        log(f"  the whole modpack: {metadata.count(extra)} entries that no mod needs on its own")

    scanned = scan_jars(args, sources, records, mods, version)
    unhandled = describe_unhandled(mc, sources, records,
                                   {"minecraft", "fabric", *scanned, *(mods.by_id[p]["slug"] for p in wanted)})
    records = dict(sorted(records.items()))
    if pack:
        sources.setdefault("modpacks", {})[pack.slug] = {
            "name": pack.name, "version": pack.version, "version_id": pack.version_id, "status": status,
            "mods": records}
    else:
        sources["mods"] = records
    metadata.save(target, doc)
    metadata.save(sources_path, sources)
    report = f"{title}: {' and '.join(loader.capitalize() for loader in loaders)} and {recorded} mods recorded"
    if launch_pack:
        report += f", the whole modpack: {status}"
    if failed:
        report += f", failed: {', '.join(sorted(failed))}"
    if postponed:
        report += f", {postponed} left for the next run"
    commit(args, mc, "\n".join([report, *unhandled]), target, sources_path)
    return [report, *unhandled]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("versions", nargs="*", help="Minecraft versions (default: walk releases down to --min-version)")
    ap.add_argument("--modpack", action="append", default=[], metavar="LINK",
                    help="cover a Fabric modpack: a Modrinth page, a link to an .mrpack or a file. Can be repeated. "
                         "Without versions, only modpacks are covered")
    ap.add_argument("--min-version", default="26.4", help="oldest release to walk to (default: %(default)s)")
    ap.add_argument("--mods", type=int, default=25, help="most-downloaded Fabric mods per version (default: %(default)s)")
    ap.add_argument("--jobs", type=int, default=2, help="clients to run at once, about 4 GB each (default: %(default)s)")
    ap.add_argument("--budget-minutes", type=int, default=360, help="start no further mods or versions after this long")
    ap.add_argument("--graalvm", type=Path, required=True, help="GraalVM home with the native-image agent")
    ap.add_argument("--judgelib", type=Path, required=True, help="JudgeLib jar with its dependencies")
    ap.add_argument("--work", type=Path, default=CI.parent / "work", help="downloads and run directories")
    ap.add_argument("--report", type=Path, help="write a Markdown summary here")
    ap.add_argument("--commit", action="store_true", help="commit each version when it is done")
    ap.add_argument("--retry-failed", action="store_true", help="launch mods again that failed before")
    ap.add_argument("--force", action="store_true", help="record everything again")
    ap.add_argument("--plan", action="store_true", help="only print what would be recorded")
    ap.add_argument("--keep", action="store_true", help="keep the game directories of successful runs")
    args = ap.parse_args()
    args.graalvm, args.judgelib, args.work = (p.resolve() for p in (args.graalvm, args.judgelib, args.work))

    missing = [t for t in ("Xvfb", "xdotool", "import") if not shutil.which(t)]
    if missing and not args.plan:
        raise SystemExit(f"Missing on this machine: {', '.join(missing)} (packages: xvfb, xdotool, imagemagick)")
    if not (args.graalvm / "lib" / "libnative-image-agent.so").is_file():
        raise SystemExit(f"{args.graalvm} has no native-image agent")
    release = dict(line.split("=", 1) for line in (args.graalvm / "release").read_text().splitlines() if "=" in line)
    args.graalvm_version = release.get("GRAALVM_VERSION", release.get("JAVA_VERSION", "")).strip('"')

    deadline = time.monotonic() + args.budget_minutes * 60
    manifest = get_json(MANIFEST_URL)
    report, broken = [], []
    modpacks = args.modpack
    if not args.modpack and not args.versions:
        modpacks = json.loads((CI / "mods.json").read_text())["modpacks"]
    versions = []
    if args.versions or not args.modpack:
        versions = select_versions(manifest, args.versions, args.min_version)
    for mc in versions:
        if time.monotonic() > deadline:
            report.append(f"{mc}: left for the next run")
            continue
        try:
            report += cover(args, manifest, mc, deadline)
        except (RunFailed, OSError, subprocess.SubprocessError) as e:
            log(f"{mc}: failed, {e}")
            broken.append(mc)
            report.append(f"{mc}: failed, {e}")
    for link in modpacks:
        if time.monotonic() > deadline:
            report.append(f"{link}: left for the next run")
            continue
        try:
            pack = Modpack(link, args.work / "cache")
            if pack.mc not in {v["id"] for v in manifest["versions"]}:
                raise RunFailed(f"unknown Minecraft version {pack.mc}")
            report += cover(args, manifest, pack.mc, deadline, pack)
        except (RunFailed, RuntimeError, OSError, subprocess.SubprocessError) as e:
            log(f"{link}: failed, {e}")
            broken.append(link)
            report.append(f"{link}: failed, {e}")
    for line in report:
        log(line)
    if args.report:
        args.report.write_text("".join(f"- {line}\n" for line in report), encoding="utf-8")
    sys.exit(1 if broken else 0)


if __name__ == "__main__":
    main()
