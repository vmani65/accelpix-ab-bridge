"""Build an isolated second AmiBroker for running the nqTicker plugin next to TrueData.

The production AmiBroker is only read. The copy gets:
  - its own database (a copy of TrueData's, switched to the nqTicker plugin)
  - only the nqTicker plugin, not TrueData's
  - log-only copies of every formula: where the original calls nqCore over
    HTTP, the copy appends the URL to signals.log instead

Run with AmiBroker closed:  python setup\\parallel_instance.py
"""
import re
import shutil
import subprocess
import sys
from pathlib import Path

SOURCE = Path(r"C:\Program Files (x86)\AmiBroker")
TARGET = Path(r"C:\AmiBrokerNq")
PLUGIN = Path(__file__).resolve().parent.parent / "build" / "NqTicker.dll"

# Chart panes refer to formulas by absolute path, stored with a length prefix,
# so the replacement folder must be exactly as long as the original.
FORMULA_DIR = Path(r"C:\Users\autotrading\Downloads")
LOG_ONLY_DIR = TARGET / "LogOnlyFormulas"
SIGNAL_LOG = TARGET / "signals.log"

SOURCE_DB, TARGET_DB = "TrueData", "NqTicker"

# broker.workspace keeps the data plugin's ID as four bytes at this offset.
PLUGIN_ID_OFFSET = 123932
TRUEDATA_ID, NQTICKER_ID = b"2VDT", b"KTQN"

HTTP_CALL = re.compile(r"\bInternet(OpenURL|PostRequest)\s*\(", re.IGNORECASE)
LOG_ONLY = (
    "// Log-only copy for the nqTicker parallel run: no call leaves this machine.\n"
    "function NqLogOnly( url )\n"
    "{\n"
    '    fh = fopen( "%s", "a" );\n'
    '    if( fh ) { fputs( Now() + " " + url + "\\n", fh ); fclose( fh ); }\n'
    "    return 0;\n"
    "}\n\n"
) % str(SIGNAL_LOG).replace("\\", "\\\\")


def fail(message):
    sys.exit("STOPPED: " + message)


def replace_bytes(path, old, new):
    """Swap every occurrence of old for new (same length) and return the count."""
    assert len(old) == len(new)
    data = path.read_bytes()
    count = data.count(old)
    if count:
        path.write_bytes(data.replace(old, new))
    return count


def make_log_only(path):
    """Turn the formula's HTTP calls into log lines. Returns how many were changed."""
    text = path.read_text(encoding="latin-1")
    text, count = HTTP_CALL.subn("NqLogOnly(", text)
    if count:
        path.write_text(LOG_ONLY + text, encoding="latin-1")
    return count


def main():
    if TARGET.exists():
        fail(f"{TARGET} already exists; delete it first to rebuild")
    if not PLUGIN.exists():
        fail(f"{PLUGIN} is missing; run build.bat")
    if len(str(LOG_ONLY_DIR)) != len(str(FORMULA_DIR)):
        fail("the log-only formula folder must keep the original's path length")
    tasks = subprocess.run(["tasklist", "/FI", "IMAGENAME eq Broker.exe"], capture_output=True, text=True)
    if "Broker.exe" in tasks.stdout:
        fail("AmiBroker is running; close it so its files are copied complete")

    shutil.copytree(SOURCE, TARGET)

    # Database: own name, own plugin. broker.prefs holds the default database as
    # a full path in a zero-padded field, so the shorter new path is padded too.
    database = TARGET / "Databases" / TARGET_DB
    (TARGET / "Databases" / SOURCE_DB).rename(database)
    old_db = str(SOURCE / "Databases" / SOURCE_DB).encode()
    new_db = str(database).encode()
    if len(new_db) > len(old_db):
        fail("the new database path must not be longer than the original")
    if replace_bytes(TARGET / "broker.prefs", old_db, new_db.ljust(len(old_db), b"\0")) != 1:
        fail("expected the default database exactly once in broker.prefs")
    workspace = database / "broker.workspace"
    data = bytearray(workspace.read_bytes())
    if data[PLUGIN_ID_OFFSET:PLUGIN_ID_OFFSET + 4] != TRUEDATA_ID:
        fail("broker.workspace does not hold the TrueData plugin ID where expected")
    data[PLUGIN_ID_OFFSET:PLUGIN_ID_OFFSET + 4] = NQTICKER_ID
    workspace.write_bytes(data)

    # Plugins: ours in, TrueData's out. The uninstaller would act on production.
    for unwanted in [*(TARGET / "Plugins").glob("TrueData*.dll"), *TARGET.glob("unins*")]:
        unwanted.unlink()
    shutil.copy2(PLUGIN, TARGET / "Plugins" / PLUGIN.name)

    # Formulas: the charts' own, redirected to copies, then every HTTP call logged instead.
    shutil.copytree(FORMULA_DIR, LOG_ONLY_DIR, ignore=lambda d, names: [n for n in names if not n.lower().endswith(".afl")])
    old, new = (str(FORMULA_DIR) + "\\").encode(), (str(LOG_ONLY_DIR) + "\\").encode()
    redirected = sum(replace_bytes(p, old, new) for p in TARGET.rglob("*")
                     if p.is_file() and p.suffix.lower() not in (".afl", ".dll", ".exe"))
    changed = {p: n for p in TARGET.rglob("*.afl") if (n := make_log_only(p))}

    # Nothing in the copy may still reach production, the originals or the network.
    production = str(SOURCE).encode()
    for p in TARGET.rglob("*"):
        if not p.is_file() or p.suffix.lower() in (".dll", ".exe", ".chm"):
            continue
        raw = p.read_bytes()
        if production in raw or production.decode().encode("utf-16-le") in raw:
            fail(f"{p} still refers to {SOURCE}")
        if old in raw or old.decode().encode("utf-16-le") in raw:
            fail(f"{p} still refers to {FORMULA_DIR}")
        if p.suffix.lower() == ".afl" and HTTP_CALL.search(raw.decode("latin-1")):
            fail(f"{p} still makes an HTTP call")

    print(f"Built {TARGET}")
    print(f"  database    {database}")
    print(f"  chart formula references redirected: {redirected}")
    for p, n in sorted(changed.items()):
        print(f"  log-only    {p.relative_to(TARGET)}  ({n} calls)")
    print(f"  signals go to {SIGNAL_LOG}")


if __name__ == "__main__":
    main()
