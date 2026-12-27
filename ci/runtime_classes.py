"""Finds code that defines classes at run time, which a closed-world native image cannot do."""

import io
import json
import re
import struct
import zipfile
from pathlib import Path

HANDLED = Path(__file__).resolve().parent / "runtime-classes.json"
DEFINERS = {"defineClass", "defineHiddenClass", "defineHiddenClassWithClassData", "defineAnonymousClass"}
CONSTANT_SIZES = {3: 4, 4: 4, 5: 8, 6: 8, 7: 2, 8: 2, 9: 4, 10: 4, 11: 4, 12: 4, 15: 3, 16: 2, 17: 4, 18: 4,
                  19: 2, 20: 2}
LOADED = re.compile(r"\]\s*(\S+) source: (.+?)\s*$")
FROM_DISK = ("file:", "jrt:", "jar:", "shared objects file")
SUPPORTED = re.compile(r"^(java|javax|jdk|sun|com\.sun)\."
                       r"|\$\$(Lambda|StringConcat|InjectedInvoker|TypeSwitch)\b|\$Proxy\d+$")


def called_definers(data: bytes) -> set:
    if data[:4] != b"\xca\xfe\xba\xbe":
        return set()
    count, at, index = struct.unpack_from(">H", data, 8)[0], 10, 1
    text, names, calls = {}, {}, []
    while index < count:
        tag = data[at]
        if tag == 1:
            length = struct.unpack_from(">H", data, at + 1)[0]
            text[index] = data[at + 3:at + 3 + length]
            at += 3 + length
        else:
            if tag in (10, 11):
                calls.append(struct.unpack_from(">H", data, at + 3)[0])
            elif tag == 12:
                names[index] = struct.unpack_from(">HH", data, at + 1)
            at += 1 + CONSTANT_SIZES[tag]
        index += 2 if tag in (5, 6) else 1
    found = set()
    for call in calls:
        name, descriptor = (text[i] for i in names[call])
        if name.decode("latin-1") in DEFINERS and descriptor.endswith(
                (b")Ljava/lang/Class;", b")Ljava/lang/invoke/MethodHandles$Lookup;")):
            found.add(name.decode("latin-1"))
    return found


def scan(jar) -> dict:
    found = {}
    with zipfile.ZipFile(jar) as zf:
        for name in zf.namelist():
            if name.endswith(".jar"):
                found.update(scan(io.BytesIO(zf.read(name))))
            elif name.endswith(".class") and not name.startswith("META-INF/versions/"):
                calls = called_definers(zf.read(name))
                if calls:
                    found[name[:-6].replace("/", ".")] = sorted(calls)
    return dict(sorted(found.items()))


def stable_name(name: str) -> str:
    name = re.sub(r"/0x[0-9a-f]+$", "", name)
    return re.sub(r"\$(?=[0-9A-Fa-f]*\d)[0-9A-Fa-f]+(?=\$|$)", "$*", name)


def observed(log: Path) -> set:
    found = set()
    if not log.is_file():
        return found
    with open(log, encoding="utf-8", errors="replace") as lines:
        for line in lines:
            match = LOADED.search(line)
            if match and not match[2].startswith(FROM_DISK) and not SUPPORTED.search(match[1].split("/0x")[0]):
                found.add(stable_name(match[1]))
    return found


def unhandled(record: dict) -> list:
    handled = json.loads(HANDLED.read_text(encoding="utf-8"))
    callers = [name for name in record.get("callers", {}) if name not in handled["callers"]]
    generated = [name for name in record.get("generated", [])
                 if not any(re.fullmatch(pattern, name) for pattern in handled["generated"])]
    return callers + generated
