#!/usr/bin/env python3
"""Local-repository regression tests for G-CVSNT.

Exercises the code paths that carry the highest risk of silent regression:
Entries bookkeeping, sticky tags, the -C / -n backup rules, tag and branch
numbering, and directory pruning.  Everything runs against a local repository,
so no server, no lock server and no blob store are required.

Usage:
    python regress.py --cvs <path-to-cvs> [--libdir <dir>] [-v]

--libdir is the directory holding the protocol/trigger plugins; it becomes the
global -L option.  It is needed when cvs is run from a build tree rather than
an installation.

Exit status is 0 if every test passed.
"""

import argparse
import contextlib
import errno
import hashlib
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time

CVS = None
LIBDIR = None
VERBOSE = False

FAILURES = []
PASSED = 0
XFAILED = []
CURRENT = "<none>"


# --------------------------------------------------------------------------- infra

def run(args, cwd, expect_ok=True, env=None):
    """Run cvs with the global options, return (rc, stdout+stderr).
    env adds to (or overrides) the inherited environment."""
    cmd = [CVS]
    if LIBDIR:
        cmd += ["-L", LIBDIR]
    cmd += args
    if VERBOSE:
        print("    $ " + " ".join(cmd) + ("   (in %s)" % cwd))
    full_env = None
    if env:
        full_env = dict(os.environ)
        full_env.update(env)
    p = subprocess.run(cmd, cwd=cwd, stdout=subprocess.PIPE, env=full_env,
                       stderr=subprocess.STDOUT, universal_newlines=True, timeout=600)
    if VERBOSE and p.stdout:
        print("      " + p.stdout.rstrip().replace("\n", "\n      "))
    if expect_ok and p.returncode != 0:
        fail("command failed (rc=%d): %s\n%s" % (p.returncode, " ".join(args), p.stdout))
    return p.returncode, p.stdout


def fail(msg):
    FAILURES.append((CURRENT, msg))


def check(cond, msg):
    if not cond:
        fail(msg)
    return cond


def check_eq(got, want, what):
    if got != want:
        fail("%s: expected %r, got %r" % (what, want, got))
        return False
    return True


class PserverShim:
    """A :pserver: endpoint on 127.0.0.1 that accepts any login and pipes
    each session into `cvs server` for REPO, so a client/server session
    needs no system account and no installed server."""

    def __init__(self, repo):
        self.repo = repo
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(4)
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def root(self):
        sep = "" if self.repo.startswith("/") else ":"
        return ":pserver:shim:shim@127.0.0.1:%d%s%s" % (self.port, sep, self.repo)

    def close(self):
        self.sock.close()

    def _accept(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            self._serve(conn)

    def _serve(self, conn):
        # Bytewise, so no request data is consumed.
        line = b""
        while line not in (b"END AUTH REQUEST", b"END VERIFICATION REQUEST"):
            line = b""
            while not line.endswith(b"\n"):
                c = conn.recv(1)
                if not c:
                    conn.close()
                    return
                line += c
            line = line.rstrip(b"\r\n")
        conn.sendall(b"I LOVE YOU\n")
        cmd = [CVS] + (["-L", LIBDIR] if LIBDIR else []) + ["--allow-root=" + self.repo, "server"]
        p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL)

        def to_server():
            try:
                while True:
                    data = conn.recv(65536)
                    if not data:
                        break
                    p.stdin.write(data)
                    p.stdin.flush()
            except OSError:
                pass
            p.stdin.close()

        threading.Thread(target=to_server, daemon=True).start()
        self._pump(p, conn)
        p.wait()
        conn.close()

    def _pump(self, p, conn):
        try:
            while True:
                data = p.stdout.read1(65536)
                if not data:
                    break
                conn.sendall(data)
        except OSError:
            p.kill()


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", newline="\n") as f:
        f.write(text)


def read(path):
    with open(path, "r") as f:
        return f.read()


def entries_of(wcdir):
    """Parse CVS/Entries (plus Entries.Log) into {name: line}."""
    out = {}
    for fn in ("Entries", "Entries.Log"):
        p = os.path.join(wcdir, "CVS", fn)
        if not os.path.exists(p):
            continue
        for line in read(p).splitlines():
            body = line
            cmd = None
            if fn == "Entries.Log":
                if len(line) > 1 and line[1] == " ":
                    cmd, body = line[0], line[2:]
                else:
                    cmd = "A"
            if not body.startswith("/") and not body.startswith("D/"):
                continue
            name = body.lstrip("D").split("/")[1] if body.startswith("D/") else body.split("/")[1]
            if cmd == "R":
                out.pop(name, None)
            else:
                out[name] = body
    return out


VALID_RESPONSES = (
    "ok error Valid-requests Checked-in New-entry Checksum Copy-file "
    "Blob-ref Blob-ref-created Blob-OTP Blob-url "
    "Updated Created Update-existing Merged Patched Rcs-diff Mode "
    "Mod-time Removed Remove-entry Set-static-directory "
    "Clear-static-directory Set-sticky Clear-sticky Template "
    "Notified Module-expansion Clear-rename Rename EntriesExtra "
    "M Mbinary E F MT")


def server_session(r, reqs, env=None):
    """Pipe REQS, request lines or raw bytes, into `cvs server` for r.repo.
    Return (exit code, stdout, stderr); a timeout kills the server and raises.
    env adds to (or overrides) the inherited environment."""
    if not isinstance(reqs, bytes):
        reqs = "".join(s + "\n" for s in reqs).encode("utf-8")
    cmd = [CVS] + (["-L", LIBDIR] if LIBDIR else []) + ["--allow-root=" + r.repo, "server"]
    full_env = None
    if env:
        full_env = dict(os.environ)
        full_env.update(env)
    p = subprocess.Popen(cmd, cwd=tempfile.mkdtemp(dir=r.root), stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=full_env)
    try:
        out_b, err_b = p.communicate(reqs, timeout=120)
    except subprocess.TimeoutExpired:
        p.kill()
        p.communicate()
        raise
    return p.returncode, out_b.decode("utf-8", "replace"), err_b.decode("utf-8", "replace")


class Repo:
    """A throwaway repository plus a working copy."""

    def __init__(self, root):
        self.root = root
        self.repo = os.path.join(root, "repo")
        self.wc = os.path.join(root, "wc")
        os.makedirs(self.repo)
        os.makedirs(self.wc)
        # -n: skip registering the repository in the machine-global settings,
        # which needs privileges we do not want a test to require.
        run(["-d", self.repo, "init", "-n"], cwd=root)

    def cvs(self, args, cwd=None, expect_ok=True, env=None):
        return run(["-d", self.repo] + args, cwd=cwd or self.wc, expect_ok=expect_ok,
                   env=env)

    def import_tree(self, module, files):
        imp = os.path.join(self.root, "imp")
        if os.path.exists(imp):
            shutil.rmtree(imp)
        os.makedirs(imp)
        for rel, text in files.items():
            write(os.path.join(imp, rel), text)
        self.cvs(["import", "-m", "initial", module, "VENDOR", "REL0"], cwd=imp)

    def checkout(self, module):
        self.cvs(["checkout", module])
        return os.path.join(self.wc, module)


def test(name):
    def deco(fn):
        fn._test_name = name
        return fn
    return deco

def xfail(name, reason):
    """A test that pins a known-open defect: it is expected to fail today.
    Reported XFAIL when it fails (no suite failure) and XPASS when it
    unexpectedly passes - which means the defect is fixed and the marker
    should come off.  An XPASS counts as a suite failure so it is not
    missed."""
    def deco(fn):
        fn._test_name = name
        fn._xfail = reason
        return fn
    return deco


# --------------------------------------------------------------------------- tests

@test("import, checkout and log round trip")
def t_roundtrip(r):
    r.import_tree("m", {"a.txt": "one\n", "sub/b.txt": "two\n"})
    wc = r.checkout("m")
    check(os.path.isfile(os.path.join(wc, "a.txt")), "a.txt not checked out")
    check(os.path.isfile(os.path.join(wc, "sub", "b.txt")), "sub/b.txt not checked out")
    check_eq(read(os.path.join(wc, "a.txt")), "one\n", "a.txt content")
    _, out = r.cvs(["log", "a.txt"], cwd=wc)
    check("Initial revision" in out, "log lacks the initial revision")


@test("commit creates a new revision")
def t_commit(r):
    r.import_tree("m", {"a.txt": "one\n"})
    wc = r.checkout("m")
    write(os.path.join(wc, "a.txt"), "one\ntwo\n")
    _, out = r.cvs(["commit", "-m", "second"], cwd=wc)
    check("new revision: 1.2" in out, "commit did not produce revision 1.2:\n" + out)
    _, out = r.cvs(["status", "a.txt"], cwd=wc)
    check(re.search(r"Working revision:\s+1\.2", out) is not None,
          "status does not report 1.2:\n" + out)


@test("Entries lists each file once; a surviving Entries.Log has one line per command")
def t_entries_no_duplicates(r):
    # BUG-update-08 (open): Scratch_Entry/Rename_Entry/Register write every
    # Entries.Log record twice, the second copy without its command prefix,
    # and replay reads an unprefixed line as an implicit A. A clean run
    # collapses the log in Entries_Close, so the pair is observable only in
    # a log that survived an interrupted run. This case pins the final
    # Entries shape, and holds any surviving log to the one-command-one-line
    # format with the same implicit-A reading the replay uses.
    r.import_tree("m", {"a.txt": "one\n", "c.txt": "three\n"})
    wc = r.checkout("m")
    write(os.path.join(wc, "a.txt"), "one\nchanged\n")
    r.cvs(["commit", "-m", "x"], cwd=wc)

    ent = os.path.join(wc, "CVS", "Entries")
    lines = [l for l in read(ent).splitlines() if l.strip() and l.strip() != "D"]
    names = {}
    for l in lines:
        parts = l.split("/")
        name = parts[1] if len(parts) > 2 else l
        names[name] = names.get(name, 0) + 1
    dupes = {k: v for k, v in names.items() if v > 1}
    check(not dupes, "Entries lists a file more than once: %r" % (dupes,))

    log = os.path.join(wc, "CVS", "Entries.Log")
    if os.path.exists(log):
        # Strip the "X " command prefix the way fgetentent does; a body that
        # then appears twice is the BUG-update-08 double write (the second
        # copy replays as an implicit A and resurrects scratched entries).
        body = {}
        for l in read(log).splitlines():
            if not l.strip():
                continue
            stripped = l[2:] if len(l) > 2 and l[1] == " " else l
            body[stripped] = body.get(stripped, 0) + 1
        dupes = {k: v for k, v in body.items() if v > 1}
        check(not dupes, "Entries.Log records an entry twice: %r" % (dupes,))


@test("tag and branch produce the right revision numbers")
def t_tag_branch(r):
    r.import_tree("m", {"a.txt": "one\n"})
    wc = r.checkout("m")
    write(os.path.join(wc, "a.txt"), "one\ntwo\n")
    r.cvs(["commit", "-m", "second"], cwd=wc)
    r.cvs(["tag", "REL1"], cwd=wc)
    r.cvs(["tag", "-b", "BR1"], cwd=wc)
    _, out = r.cvs(["log", "a.txt"], cwd=wc)
    m = re.search(r"^\tREL1:\s*(\S+)$", out, re.M)
    check(m is not None, "REL1 missing from symbolic names:\n" + out)
    if m:
        check_eq(m.group(1), "1.2", "REL1 revision")
    m = re.search(r"^\tBR1:\s*(\S+)$", out, re.M)
    check(m is not None, "BR1 missing from symbolic names:\n" + out)
    if m:
        # A branch tag is stored as a magic revision: <branchpoint>.0.<n>
        check(re.match(r"^1\.2\.0\.\d+$", m.group(1)) is not None,
              "BR1 is not a magic branch revision: %r" % m.group(1))


@test("a new tag is written first in the symbol list, byte for byte, and later commands see it")
def t_tag_raw_symbols(r):
    r.import_tree("m", {"a.txt": "one\n", "b.txt": "two\n"})
    wc = r.checkout("m")
    files = {"a.txt": "one\nsecond\n", "b.txt": "two\nsecond\n"}
    for name, content in files.items():
        write(os.path.join(wc, name), content)
    r.cvs(["commit", "-m", "second"], cwd=wc)
    r.cvs(["tag", "T1"], cwd=wc)
    r.cvs(["tag", "T2"], cwd=wc)

    def archive(name):
        with open(os.path.join(r.repo, "m", name + ",v"), "rb") as f:
            return f.read()

    def check_insert(args, symbol, names, cwd=None):
        before = {name: archive(name) for name in names}
        r.cvs(["-f"] + args, cwd=cwd)
        for name, data in before.items():
            pos = data.index(b"\nsymbols") + len(b"\nsymbols")
            expected = data[:pos] + b"\n\t" + symbol + data[pos:]
            check_eq(archive(name), expected, name + ",v after " + " ".join(args))

    check_insert(["tag", "NEW"], b"NEW:1.2", files, cwd=wc)
    check_insert(["rtag", "NEW2", "m"], b"NEW2:1.2", files)

    before = {name: archive(name) for name in files}
    r.cvs(["-f", "tag", "NEW"], cwd=wc)
    for name in files:
        check_eq(archive(name), before[name], name + ",v after repeated tag NEW")

    files["a.txt"] += "third\n"
    write(os.path.join(wc, "a.txt"), files["a.txt"])
    r.cvs(["commit", "-m", "third", "a.txt"], cwd=wc)
    old = archive("a.txt")
    _, out = r.cvs(["-f", "tag", "NEW", "a.txt"], cwd=wc)
    check("NEW already exists on version 1.2 : NOT MOVING tag to version 1.3" in out,
          "missing warning for tag NEW without -F:\n" + out)
    check_eq(archive("a.txt"), old, "a.txt,v after tag NEW without -F")
    r.cvs(["-f", "tag", "-F", "NEW", "a.txt"], cwd=wc)
    data = archive("a.txt")
    pos = data.index(b"\nsymbols") + len(b"\nsymbols")
    symbols = data[pos:data.index(b";", pos)].split()
    expected = [b"NEW:1.3", b"NEW2:1.2", b"T1:1.2", b"T2:1.2",
                b"VENDOR:1.1.1", b"REL0:1.1.1.1"]
    check_eq(sorted(symbols), sorted(expected), "a.txt,v symbols after tag -F NEW")
    _, out = r.cvs(["-f", "log", "a.txt"], cwd=wc)
    check(re.search(r"^\tNEW:\s*1\.3$", out, re.M) is not None,
          "NEW did not move to 1.3:\n" + out)

    r.cvs(["-f", "checkout", "-r", "REL0", "-d", "fresh", "m"])
    fresh = os.path.join(r.wc, "fresh")
    write(os.path.join(wc, "b.txt"), files["b.txt"] + "third\n")
    r.cvs(["commit", "-m", "third", "b.txt"], cwd=wc)
    data = archive("b.txt")
    check(data.startswith(b"head\t1.3;"), "b.txt,v head is not 1.3")
    pos = data.index(b"\nsymbols") + len(b"\nsymbols")
    symbols = data[pos:data.index(b";", pos)]
    check(b"\n\tNEW:1.2\n" in symbols + b"\n", "b.txt,v NEW does not point to 1.2")
    r.cvs(["-f", "update", "-r", "NEW"], cwd=fresh)
    for name, content in files.items():
        check_eq(read(os.path.join(fresh, name)), content, name + " at NEW")

    check_insert(["tag", "NEW3X", "a.txt"], b"NEW3X:1.3", ["a.txt"], cwd=wc)
    check_insert(["tag", "XNEW3", "a.txt"], b"XNEW3:1.3", ["a.txt"], cwd=wc)
    check_insert(["tag", "NEW3", "a.txt"], b"NEW3:1.3", ["a.txt"], cwd=wc)


@test("tag -b of a new name takes the next free branch number and writes it first, byte for byte")
def t_tag_branch_raw_symbols(r):
    r.import_tree("m", {"a.txt": "one\n"})
    wc = r.checkout("m")
    write(os.path.join(wc, "a.txt"), "one\ntwo\n")
    r.cvs(["-f", "commit", "-m", "second"], cwd=wc)
    r.cvs(["-f", "tag", "-b", "B1"], cwd=wc)
    r.cvs(["-f", "tag", "-b", "B2"], cwd=wc)
    r.cvs(["-f", "update", "-r", "B2"], cwd=wc)
    write(os.path.join(wc, "a.txt"), "one\ntwo\nb2\n")
    r.cvs(["-f", "commit", "-m", "on b2"], cwd=wc)
    r.cvs(["-f", "update", "-A"], cwd=wc)
    r.cvs(["-f", "tag", "-d", "-B", "B2"], cwd=wc)

    _, out = r.cvs(["-f", "log", "a.txt"], cwd=wc)
    check(re.search(r"^\tB1:\s*1\.2\.0\.2$", out, re.M) is not None, "missing B1 at 1.2.0.2:\n" + out)
    check("\tB2:" not in out, "B2 still present after deletion:\n" + out)
    check("revision 1.2.4.1" in out.splitlines(), "log lacks revision 1.2.4.1:\n" + out)

    def archive():
        with open(os.path.join(r.repo, "m", "a.txt,v"), "rb") as f:
            return f.read()

    def check_insert(tag, symbol):
        data = archive()
        r.cvs(["-f", "tag", "-b", tag], cwd=wc)
        pos = data.index(b"\nsymbols") + len(b"\nsymbols")
        expected = data[:pos] + b"\n\t" + symbol + data[pos:]
        check_eq(archive(), expected, "a.txt,v after tag -b " + tag)

    check_insert("NEWB", b"NEWB:1.2.0.6")
    check_insert("NEWB2", b"NEWB2:1.2.0.8")

    r.cvs(["-f", "checkout", "-d", "fresh", "m"])
    fresh = os.path.join(r.wc, "fresh")
    r.cvs(["-f", "update", "-r", "NEWB"], cwd=fresh)
    write(os.path.join(fresh, "a.txt"), "one\ntwo\nnewb\n")
    r.cvs(["-f", "commit", "-m", "on newb"], cwd=fresh)
    _, out = r.cvs(["-f", "log", "a.txt"], cwd=fresh)
    check("revision 1.2.6.1" in out.splitlines(), "log lacks revision 1.2.6.1:\n" + out)


@test("update -r makes the tag sticky, update -A clears it")
def t_sticky(r):
    r.import_tree("m", {"a.txt": "one\n"})
    wc = r.checkout("m")
    r.cvs(["tag", "REL1"], cwd=wc)
    write(os.path.join(wc, "a.txt"), "one\ntwo\n")
    r.cvs(["commit", "-m", "second"], cwd=wc)

    r.cvs(["update", "-r", "REL1"], cwd=wc)
    check_eq(read(os.path.join(wc, "a.txt")), "one\n", "content at REL1")
    _, out = r.cvs(["status", "a.txt"], cwd=wc)
    check(re.search(r"Sticky Tag:\s+REL1", out) is not None,
          "sticky tag not set after update -r:\n" + out)

    r.cvs(["update", "-A"], cwd=wc)
    check_eq(read(os.path.join(wc, "a.txt")), "one\ntwo\n", "content after update -A")
    _, out = r.cvs(["status", "a.txt"], cwd=wc)
    check(re.search(r"Sticky Tag:\s+\(none\)", out) is not None,
          "sticky tag not cleared by update -A:\n" + out)


@test("a command that meets a held write lock says that it waits and goes on when the lock is free")
def t_lock_wait_then_obtain(r):
    r.import_tree("m", {"a.txt": "one" + chr(10)})
    wc = r.checkout("m")
    try:
        if os.name == "nt":
            s = socket.create_connection(("127.0.0.1", 2402), timeout=60)
        else:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(60)
            s.connect("/tmp/lockserver_addr.sock")
    except (ConnectionRefusedError, FileNotFoundError):
        print("          (skipped: no lock server on the default endpoint)")
        return
    _append_cvsroot(r, "config", "LockServer=127.0.0.1:2402" + chr(10) + "ReadLocks=yes" + chr(10))
    root = r.repo.replace(os.sep, "/")
    f = s.makefile("rwb", buffering=0)

    def ask(text):
        f.write((text + chr(10)).encode())
        return f.readline().decode().strip()

    f.readline()
    check(ask("Client regress|%s|localhost" % root).startswith("000"),
          "the lock server did not accept the client")
    reply = ask("Lock Write|%s/m/a.txt,v" % root)
    if not check(reply.startswith("000") and "(" in reply,
                 "the lock server did not grant the write lock: " + reply):
        f.close()
        s.close()
        return
    lock_id = reply.split("(")[1].split(")")[0]

    cmd = [CVS] + (["-L", LIBDIR] if LIBDIR else []) + ["-d", r.repo, "log", "a.txt"]
    p = subprocess.Popen(cmd, cwd=wc, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, universal_newlines=True)
    watchdog = threading.Timer(300, p.kill)
    watchdog.start()
    try:
        lines = []
        waits = 0
        unlock_reply = ""
        for line in p.stdout:
            lines.append(line)
            if "waiting for" in line:
                waits += 1
                if waits == 2:
                    unlock_reply = ask("Unlock " + lock_id)
        rc = p.wait()
    finally:
        watchdog.cancel()
        f.close()
        s.close()
        if p.poll() is None:
            p.kill()

    out = "".join(lines)
    check(waits >= 2, "wait messages before the lock was free: expected at least 2, got %d:" % waits + chr(10) + out)
    check(unlock_reply.startswith("000"), "the lock server did not accept the unlock: " + unlock_reply)
    check("obtained lock" in out, "no 'obtained lock' line:" + chr(10) + out)
    check_eq(rc, 0, "status of the command that waited")
    check("RCS file:" in out, "the log did not arrive after the wait:" + chr(10) + out)
    order = [out.rfind("waiting for"), out.find("obtained lock"), out.find("RCS file:")]
    check(-1 not in order and order == sorted(order),
          "wait, obtain and log output are not in this order:" + chr(10) + out)


@test("update -C reverts and leaves a .# backup")
def t_update_C_backup(r):
    r.import_tree("m", {"a.txt": "one\n"})
    wc = r.checkout("m")
    write(os.path.join(wc, "a.txt"), "locally modified\n")
    r.cvs(["update", "-C"], cwd=wc)
    check_eq(read(os.path.join(wc, "a.txt")), "one\n", "content after update -C")
    backups = [f for f in os.listdir(wc) if f.startswith(".#a.txt")]
    check(backups, "update -C left no .#a.txt backup")
    if backups:
        check_eq(read(os.path.join(wc, backups[0])), "locally modified\n",
                 "backup content")


@test("update -C -n reverts without leaving a backup")
def t_update_C_nobackup(r):
    r.import_tree("m", {"a.txt": "one\n"})
    wc = r.checkout("m")
    write(os.path.join(wc, "a.txt"), "locally modified\n")
    r.cvs(["update", "-C", "-n"], cwd=wc)
    check_eq(read(os.path.join(wc, "a.txt")), "one\n", "content after update -C -n")
    backups = [f for f in os.listdir(wc) if f.startswith(".#a.txt")]
    check(not backups, "update -C -n left a backup: %r" % backups)


def _merge_setup(r):
    """Set up a repository where both merge producers can fire: rev 1.2 on
    the trunk, a branch JBR with one commit on it (for -j joins), and the
    first working copy left at its original revision with a non-conflicting
    local edit, so that an update there has to merge.  Returns that copy."""
    r.import_tree("m", {"a.txt": "line one\nline two\nline three\n"})
    wc = r.checkout("m")
    wc2root = os.path.join(r.root, "wc2")
    os.makedirs(wc2root)
    r.cvs(["checkout", "m"], cwd=wc2root)
    wc2 = os.path.join(wc2root, "m")
    write(os.path.join(wc2, "a.txt"), "line one\nline two\nthree changed\n")
    r.cvs(["commit", "-m", "second"], cwd=wc2)           # -> 1.2
    r.cvs(["tag", "-b", "JBR"], cwd=wc2)
    r.cvs(["update", "-r", "JBR"], cwd=wc2)
    write(os.path.join(wc2, "a.txt"), "one branch\nline two\nthree changed\n")
    r.cvs(["commit", "-m", "on branch"], cwd=wc2)        # -> 1.2.2.1
    write(os.path.join(wc, "a.txt"), "one local\nline two\nline three\n")
    return wc


MERGED = "one local\nline two\nthree changed\n"
JOINED = "one branch\nline two\nthree changed\n"


def _join_wc(r, sub):
    """A fresh trunk working copy for a -j join."""
    root = os.path.join(r.root, sub)
    os.makedirs(root)
    r.cvs(["checkout", "m"], cwd=root)
    return os.path.join(root, "m")


@test("merging updates leave .# backups of the pre-merge files")
def t_merge_backup_default(r):
    wc = _merge_setup(r)
    r.cvs(["update"], cwd=wc)
    check_eq(read(os.path.join(wc, "a.txt")), MERGED, "merged content")
    backups = [f for f in os.listdir(wc) if f.startswith(".#a.txt")]
    check(backups, "merge left no .#a.txt backup")
    if backups:
        check_eq(read(os.path.join(wc, backups[0])),
                 "one local\nline two\nline three\n", "backup content")

    # A -j join backs up the pre-join file the same way.
    wc3 = _join_wc(r, "wc3")
    r.cvs(["update", "-j", "JBR", "a.txt"], cwd=wc3)
    check_eq(read(os.path.join(wc3, "a.txt")), JOINED, "joined content")
    backups = [f for f in os.listdir(wc3) if f.startswith(".#a.txt")]
    check(backups, "join left no .#a.txt backup")


@test("update -n / --no-backups merges without leaving .# backups")
def t_merge_no_backup(r):
    wc = _merge_setup(r)
    r.cvs(["update", "-n"], cwd=wc)
    check_eq(read(os.path.join(wc, "a.txt")), MERGED,
             "merged content with -n")
    backups = [f for f in os.listdir(wc) if f.startswith(".#")]
    check(not backups, "update -n left backups: %r" % backups)

    wc3 = _join_wc(r, "wc3")
    r.cvs(["update", "--no-backups", "-j", "JBR", "a.txt"], cwd=wc3)
    check_eq(read(os.path.join(wc3, "a.txt")), JOINED,
             "joined content with --no-backups")
    backups = [f for f in os.listdir(wc3) if f.startswith(".#")]
    check(not backups, "update --no-backups left backups: %r" % backups)


@test("update -n on a nonmergeable conflict installs the repository revision and keeps no copy")
def t_no_backup_nonmergeable(r):
    # The most destructive -n consequence, pinned: a -kb file with a local
    # edit meets a newer repository revision.  A binary merge is a conflict
    # by definition, so the repository revision replaces the local file,
    # and the pre-merge copy that would have held the local edit is
    # removed before the command returns - nothing names where it went.
    payload1 = bytes(range(256)) * 2
    payload2 = bytes(reversed(range(256))) * 3
    local = b"local edit " * 40
    imp = os.path.join(r.root, "impbin")
    os.makedirs(imp)
    with open(os.path.join(imp, "b.dat"), "wb") as f:
        f.write(payload1)
    r.cvs(["import", "-m", "bin", "-kb", "mb", "VENDOR", "REL0"], cwd=imp)
    wc = r.checkout("mb")
    wc2root = os.path.join(r.root, "wc2")
    os.makedirs(wc2root)
    r.cvs(["checkout", "mb"], cwd=wc2root)
    wc2 = os.path.join(wc2root, "mb")
    with open(os.path.join(wc2, "b.dat"), "wb") as f:
        f.write(payload2)
    r.cvs(["commit", "-m", "second"], cwd=wc2)
    with open(os.path.join(wc, "b.dat"), "wb") as f:
        f.write(local)

    rc, out = r.cvs(["update", "-n"], cwd=wc, expect_ok=False)
    check("nonmergeable file needs merge" in out,
          "update -n did not report the nonmergeable conflict:" + chr(10) + out)
    check("file from working directory is now in" not in out,
          "update -n named a copy it does not keep:" + chr(10) + out)
    check_eq(open(os.path.join(wc, "b.dat"), "rb").read(), payload2,
             "b.dat content after update -n on a nonmergeable conflict")
    backups = [f for f in os.listdir(wc) if f.startswith(".#")]
    check(not backups, "update -n left a pre-merge copy: %r" % backups)


def _in_the_way_setup(r):
    """Commit a new file b.txt from a second working copy and obstruct its
    path in the first working copy with an unversioned file.  Returns the
    first working copy."""
    r.import_tree("m", {"a.txt": "aaa\n"})
    wc = r.checkout("m")
    wc2root = os.path.join(r.root, "wc2")
    os.makedirs(wc2root)
    r.cvs(["checkout", "m"], cwd=wc2root)
    wc2 = os.path.join(wc2root, "m")
    write(os.path.join(wc2, "b.txt"), "repo version\n")
    r.cvs(["add", "b.txt"], cwd=wc2)
    r.cvs(["commit", "-m", "add b"], cwd=wc2)
    write(os.path.join(wc, "b.txt"), "local stuff\n")
    return wc


@test("an unversioned file in the way blocks the update, run after run")
def t_in_the_way_default(r):
    wc = _in_the_way_setup(r)
    for attempt in ("first", "second"):
        rc, out = r.cvs(["update"], cwd=wc, expect_ok=False)
        check(rc != 0, "%s update with an obstruction exited 0" % attempt)
        check("move away b.txt; it is in the way" in out,
              "%s update lacks the move-away message:\n%s" % (attempt, out))
        check_eq(read(os.path.join(wc, "b.txt")), "local stuff\n",
                 "obstructing file content after %s update" % attempt)
        check(not [f for f in os.listdir(wc) if f.startswith(".#")],
              "update without the option created .# files")


@test("update --move-in-the-way renames the obstruction and converges")
def t_in_the_way_moved(r):
    wc = _in_the_way_setup(r)
    rc, out = r.cvs(["update", "--move-in-the-way"], cwd=wc, expect_ok=False)
    check_eq(rc, 0, "update --move-in-the-way exit status:\n" + out)
    check("move away" not in out, "still asks to move away:\n" + out)
    check_eq(read(os.path.join(wc, "b.txt")), "repo version\n",
             "b.txt content after recovery")
    aside = [f for f in os.listdir(wc) if f.startswith(".#b.txt.notversioned.")]
    check_eq(len(aside), 1, "aside backups: %r" % aside)
    if aside:
        check_eq(read(os.path.join(wc, aside[0])), "local stuff\n",
                 "aside backup content")
    rc, out = r.cvs(["update"], cwd=wc, expect_ok=False)
    check_eq(rc, 0, "plain update after recovery is not clean:\n" + out)

    # checkout into a pre-populated directory shares the option.
    wc3root = os.path.join(r.root, "wc3")
    os.makedirs(os.path.join(wc3root, "m"))
    write(os.path.join(wc3root, "m", "b.txt"), "other local\n")
    rc, out = r.cvs(["checkout", "--move-in-the-way", "m"], cwd=wc3root,
                    expect_ok=False)
    check_eq(rc, 0, "checkout --move-in-the-way exit status:\n" + out)
    check_eq(read(os.path.join(wc3root, "m", "b.txt")), "repo version\n",
             "b.txt content after checkout recovery")
    aside = [f for f in os.listdir(os.path.join(wc3root, "m"))
             if f.startswith(".#b.txt.notversioned.")]
    check_eq(len(aside), 1, "checkout aside backups: %r" % aside)


@test("a missing CVS/Entries aborts the whole update")
def t_missing_entries_default(r):
    r.import_tree("m", {"a.txt": "aaa\n", "sub/b.txt": "bbb\n",
                        "sub/nested/d.txt": "ddd\n"})
    wc = r.checkout("m")
    os.remove(os.path.join(wc, "sub", "CVS", "Entries"))
    rc, out = r.cvs(["update"], cwd=wc, expect_ok=False)
    check(rc != 0, "update with a missing Entries exited 0")
    check("CVS/Entries is missing" in out,
          "missing-Entries message absent:\n" + out)
    check(not os.path.exists(os.path.join(wc, "sub", "CVS", "Entries")),
          "update recreated Entries without being asked to")


@test("update --recreate-entries repairs a missing CVS/Entries")
def t_missing_entries_recreated(r):
    r.import_tree("m", {"a.txt": "aaa\n", "sub/b.txt": "bbb\n",
                        "sub/nested/d.txt": "ddd\n"})
    wc = r.checkout("m")
    os.remove(os.path.join(wc, "sub", "CVS", "Entries"))
    rc, out = r.cvs(["update", "--recreate-entries"], cwd=wc, expect_ok=False)
    check_eq(rc, 0, "update --recreate-entries exit status:\n" + out)
    check("recreated missing" in out, "no recreation notice:\n" + out)
    ents = entries_of(os.path.join(wc, "sub"))
    check("b.txt" in ents, "b.txt not re-registered: %r" % ents)
    check("nested" in ents, "nested/ lost from the recreated Entries: %r" % ents)
    check_eq(read(os.path.join(wc, "sub", "b.txt")), "bbb\n", "b.txt content")
    check_eq(read(os.path.join(wc, "sub", "nested", "d.txt")), "ddd\n",
             "nested/d.txt content")
    rc, out = r.cvs(["update"], cwd=wc, expect_ok=False)
    check_eq(rc, 0, "plain update after the repair is not clean:\n" + out)


@test("--rename-in-use is accepted globally and inert when nothing is locked")
def t_rename_in_use_inert(r):
    # The recovery branch itself (destination in use when the temp file is
    # renamed over it) is reachable only through the client/server
    # update_entries path with a running image holding the file: a local
    # update -C renames the old file aside first, and a mapping held by a
    # plain file handle blocks that rename too, so it cannot be driven from
    # this local-mode suite.  A real test needs the piped-server harness
    # and a spawned executable; recorded as open.  Here we pin that the
    # global switch parses and is a no-op on the ordinary path.
    r.import_tree("m", {"a.txt": "one\n"})
    wc = r.checkout("m")
    write(os.path.join(wc, "a.txt"), "one\ntwo\n")
    r.cvs(["commit", "-m", "second"], cwd=wc)
    write(os.path.join(wc, "a.txt"), "local\n")
    rc, out = run(["--rename-in-use", "-d", r.repo, "update", "-C"], cwd=wc,
                  expect_ok=False)
    check_eq(rc, 0, "update -C with --rename-in-use exit status:\n" + out)
    check_eq(read(os.path.join(wc, "a.txt")), "one\ntwo\n",
             "content after update -C with the switch")
    check(not [f for f in os.listdir(wc) if ".inuse." in f],
          "the switch created an inuse aside with nothing locked")


@test("update -d picks up a directory added after checkout")
def t_update_d(r):
    r.import_tree("m", {"a.txt": "one\n"})
    wc = r.checkout("m")
    # Add a second module directory through a separate import, then update.
    imp = os.path.join(r.root, "imp2")
    os.makedirs(os.path.join(imp, "newdir"))
    write(os.path.join(imp, "newdir", "n.txt"), "new\n")
    r.cvs(["import", "-m", "add dir", "m/newdir", "VENDOR", "REL0"],
          cwd=os.path.join(imp, "newdir"))

    r.cvs(["update"], cwd=wc)
    check(not os.path.isdir(os.path.join(wc, "newdir")),
          "update without -d created newdir anyway")

    r.cvs(["update", "-d"], cwd=wc)
    check(os.path.isfile(os.path.join(wc, "newdir", "n.txt")),
          "update -d did not bring in newdir/n.txt")


@test("remove plus commit plus update -P prunes the empty directory")
def t_prune(r):
    r.import_tree("m", {"a.txt": "one\n", "sub/b.txt": "two\n"})
    wc = r.checkout("m")
    sub = os.path.join(wc, "sub")
    os.remove(os.path.join(sub, "b.txt"))
    r.cvs(["remove", "b.txt"], cwd=sub)
    r.cvs(["commit", "-m", "drop b"], cwd=sub)
    r.cvs(["update", "-P"], cwd=wc)
    check(not os.path.isdir(sub), "update -P did not prune the empty sub/")


@test("binary file survives a commit/checkout round trip byte for byte")
def t_binary(r):
    payload = bytes(range(256)) * 8
    imp = os.path.join(r.root, "impbin")
    os.makedirs(imp)
    with open(os.path.join(imp, "bin.dat"), "wb") as f:
        f.write(payload)
    r.cvs(["import", "-m", "bin", "-kb", "mb", "VENDOR", "REL0"], cwd=imp)
    r.cvs(["checkout", "mb"])
    got = open(os.path.join(r.wc, "mb", "bin.dat"), "rb").read()
    check_eq(got, payload, "binary import/checkout")

    # The commit half of the round trip: change the bytes, commit, and
    # read them back through a fresh checkout.
    payload2 = bytes(reversed(payload)) + b"\x00\x01\x02"
    with open(os.path.join(r.wc, "mb", "bin.dat"), "wb") as f:
        f.write(payload2)
    r.cvs(["commit", "-m", "bin2"], cwd=os.path.join(r.wc, "mb"))
    wcroot = os.path.join(r.root, "wcbin2")
    os.makedirs(wcroot)
    r.cvs(["checkout", "mb"], cwd=wcroot)
    got = open(os.path.join(wcroot, "mb", "bin.dat"), "rb").read()
    check_eq(got, payload2, "binary commit/checkout round trip")


@test("second commit of a binary file round trips byte for byte")
def t_binary_second_commit(r):
    # Import only exercises the inline-storage path; a *commit* goes through
    # RCS_checkin, which routes binary content into the content-addressed
    # blob store.  In local mode that store's root must resolve to the
    # repository - not the process working directory - and must work in a
    # repository that has no blobs/ directory yet, or the second revision of
    # every binary file either aborts or is silently lost.
    payload1 = bytes(range(256)) * 4
    payload2 = bytes(reversed(range(256))) * 6 + b"\x00tail"
    imp = os.path.join(r.root, "impbin")
    os.makedirs(imp)
    with open(os.path.join(imp, "b.dat"), "wb") as f:
        f.write(payload1)
    r.cvs(["import", "-m", "bin", "-kb", "mb", "VENDOR", "REL0"], cwd=imp)
    wc = r.checkout("mb")

    with open(os.path.join(wc, "b.dat"), "wb") as f:
        f.write(payload2)
    _, out = r.cvs(["commit", "-m", "second"], cwd=wc)
    check("new revision" in out, "second binary commit did not succeed:\n" + out)

    # The blob must not have been sprayed into the working copy.
    check(not os.path.isdir(os.path.join(wc, "blobs")),
          "commit created a blobs/ directory inside the working copy")

    # A fresh checkout elsewhere must reproduce the committed bytes exactly.
    wc2root = os.path.join(r.root, "wc2")
    os.makedirs(wc2root)
    r.cvs(["checkout", "mb"], cwd=wc2root)
    got = open(os.path.join(wc2root, "mb", "b.dat"), "rb").read()
    check_eq(len(got), len(payload2), "second-revision size after fresh checkout")
    check_eq(got, payload2, "second-revision content after fresh checkout")

    # And the first revision must still be reachable.
    r.cvs(["update", "-r", "1.1.1.1", "b.dat"], cwd=os.path.join(wc2root, "mb"))
    got = open(os.path.join(wc2root, "mb", "b.dat"), "rb").read()
    check_eq(got, payload1, "first-revision content via update -r")


@test("interrupted checkout leaves well-formed Entries logs")
def t_entries_log_format(r):
    # A checkout that dies mid-directory (here: on a corrupt ,v) leaves
    # CVS/Entries.Log and CVS/Entries.Extra.Log behind for the next command
    # to replay.  Every record in them must be complete: a command prefix
    # ("A " / "R ") is optional, but a prefix with no record after it is
    # corruption.  Replaying the surviving log must yield exactly the files
    # that were checked out before the failure.
    r.import_tree("m", {"a.txt": "one\n", "b.txt": "two\n", "z.txt": "three\n"})
    zv = os.path.join(r.repo, "m", "z.txt,v")
    os.chmod(zv, 0o644)                 # ,v files are checked in read-only
    with open(zv, "w") as f:
        f.write("this is not an rcs file\n")
    wcroot = os.path.join(r.root, "wcbad")
    os.makedirs(wcroot)
    rc, out = r.cvs(["checkout", "m"], cwd=wcroot, expect_ok=False)
    check(rc != 0, "checkout of a corrupt ,v unexpectedly succeeded")
    wc = os.path.join(wcroot, "m")
    check(os.path.isfile(os.path.join(wc, "a.txt")), "a.txt missing after partial checkout")
    check(os.path.isfile(os.path.join(wc, "b.txt")), "b.txt missing after partial checkout")
    for fn in ("Entries.Log", "Entries.Extra.Log"):
        p = os.path.join(wc, "CVS", fn)
        if not os.path.exists(p):
            continue
        for line in read(p).splitlines():
            if not line.strip():
                continue
            body = line
            if len(line) >= 2 and line[1] == " " and line[0] in "AR":
                body = line[2:]
            check(body.startswith("/") or body.startswith("D/"),
                  "%s has a malformed record: %r" % (fn, line))
    ents = entries_of(wc)
    check_eq(sorted(ents), ["a.txt", "b.txt"], "entries after interrupted checkout")


@test("rtag, tag -F and tag -d update the symbol table correctly")
def t_tag_move_delete(r):
    r.import_tree("m", {"a.txt": "one\n", "sub/b.txt": "two\n"})
    wc = r.checkout("m")
    r.cvs(["tag", "T1"], cwd=wc)                       # T1 -> 1.1
    write(os.path.join(wc, "a.txt"), "one\ntwo\n")
    r.cvs(["commit", "-m", "second"], cwd=wc)          # a.txt -> 1.2
    r.cvs(["tag", "-F", "T1"], cwd=wc)                 # move T1 -> 1.2
    r.cvs(["rtag", "-r", "T1", "R1", "m"])             # R1 -> wherever T1 is
    r.cvs(["rtag", "-b", "BR2", "m"])                  # branch tag off head

    _, out = r.cvs(["log", "a.txt"], cwd=wc)
    for tag, pat in (("T1", r"^1\.2$"), ("R1", r"^1\.2$"), ("BR2", r"^1\.2\.0\.\d+$")):
        m = re.search(r"^\t%s:\s*(\S+)$" % tag, out, re.M)
        check(m is not None, "%s missing from symbolic names:\n%s" % (tag, out))
        if m:
            check(re.match(pat, m.group(1)) is not None,
                  "%s points at %r, expected %r" % (tag, m.group(1), pat))

    r.cvs(["tag", "-d", "T1"], cwd=wc)                 # delete via tag
    r.cvs(["rtag", "-d", "R1", "m"])                   # delete via rtag
    _, out = r.cvs(["log", "a.txt"], cwd=wc)
    check(re.search(r"^\tT1:", out, re.M) is None, "T1 still present after tag -d:\n" + out)
    check(re.search(r"^\tR1:", out, re.M) is None, "R1 still present after rtag -d:\n" + out)
    check(re.search(r"^\tBR2:", out, re.M) is not None, "BR2 lost by the deletes:\n" + out)

    # The rewritten ,v files must still be fully usable afterwards.
    write(os.path.join(wc, "a.txt"), "one\ntwo\nthree\n")
    _, out = r.cvs(["commit", "-m", "third"], cwd=wc)
    check("new revision: 1.3" in out, "commit after tagging did not produce 1.3:\n" + out)
    r.cvs(["update", "-r", "BR2"], cwd=wc)
    check_eq(read(os.path.join(wc, "a.txt")), "one\ntwo\n", "content on branch BR2")
    r.cvs(["update", "-A"], cwd=wc)
    check_eq(read(os.path.join(wc, "a.txt")), "one\ntwo\nthree\n", "content back on head")


@test("tag takes one write lock for each ,v file, and commit still takes its write lock")
def t_tag_write_lock_count(r):
    r.import_tree("m", {"a.txt": "one" + chr(10)})
    wc = r.checkout("m")

    def write_locks(args):
        _, out = r.cvs(["-t", "-t", "-t"] + args, cwd=wc)
        count = 0
        rewrites = 0
        rewrite_started = False
        before_rewrite = False
        for line in out.split(chr(10)):
            if "RCS_rewrite(" in line and "/m/a.txt,v" in line:
                rewrite_started = True
                rewrites += 1
            if "do_lock_file(" in line and "/m/a.txt,v,Write)" in line:
                if count == 0:
                    before_rewrite = not rewrite_started
                count += 1
        return count, before_rewrite, rewrites

    def tag_rev(name):
        _, out = r.cvs(["log", "a.txt"], cwd=wc)
        m = re.search(r"^\t%s: (\S+)" % name, out, re.M)
        return m.group(1) if m else None

    count, before_rewrite, rewrites = write_locks(["tag", "T1"])
    check_eq(count, 1, "write locks of a.txt,v in cvs tag T1")
    check(rewrites >= 1, "cvs tag T1: no rewrite of a.txt,v in the trace")
    check(before_rewrite, "cvs tag T1: the write lock came after the rewrite started")
    check_eq(tag_rev("T1"), "1.1.1.1", "revision of T1 after its creation")
    count, before_rewrite, rewrites = write_locks(["tag", "-b", "B1"])
    check_eq(count, 1, "write locks of a.txt,v in cvs tag -b B1")
    check(rewrites >= 1, "cvs tag -b B1: no rewrite of a.txt,v in the trace")
    check(before_rewrite, "cvs tag -b B1: the write lock came after the rewrite started")
    write(os.path.join(wc, "a.txt"), "one" + chr(10) + "two" + chr(10))
    count, before_rewrite, rewrites = write_locks(["commit", "-m", "second"])
    check(count >= 1, "cvs commit took no write lock of a.txt,v")
    check(not before_rewrite, "cvs commit took its write lock before the rewrite; the test expects a read lock at the open")
    count, before_rewrite, rewrites = write_locks(["tag", "-F", "T1"])
    check_eq(count, 1, "write locks of a.txt,v in cvs tag -F T1")
    check(rewrites >= 1, "cvs tag -F T1: no rewrite of a.txt,v in the trace")
    check(before_rewrite, "cvs tag -F T1: the write lock came after the rewrite started")
    check_eq(tag_rev("T1"), "1.2", "revision of T1 after the move")
    check_eq(tag_rev("B1"), "1.1.1.1.0.2", "revision of B1")


def _open_files_survive_rename(path):
    if sys.platform.startswith("darwin"):
        return True
    if not sys.platform.startswith("linux"):
        return False
    out = subprocess.run(["stat", "-f", "-c", "%t", path], stdout=subprocess.PIPE,
                         universal_newlines=True).stdout.strip()
    return int(out or "0", 16) in (0xEF53, 0x58465342, 0x9123683E, 0x01021994,
                                   0x2FC12FC1, 0xF2F52010, 0x794C7630)


@test("read-only commands take no file lock where the file system allows it; ReadLocks=yes forces the locks")
def t_read_locks(r):
    r.import_tree("m", {"a.txt": "one\n"})
    wc = r.checkout("m")

    def locks(args):
        _, out = r.cvs(["-t", "-t", "-t"] + args, cwd=wc)
        if args[0] == "log":
            check("revision 1.1" in out.splitlines(), "log lacks revision 1.1:\n" + out)
        if args[0] == "status":
            check("Status: Up-to-date" in out, "unexpected status of a.txt:\n" + out)
        match = re.search(r"open files survive a rename on this file system: (yes|no)\b", out)
        survives = match.group(1) if match else None
        reads = writes = 0
        for line in out.splitlines():
            if "do_lock_file(" in line:
                line = line.replace("\\", "/")
                if "/m/a.txt,v,Read)" in line:
                    reads += 1
                elif "/m/a.txt,v,Write)" in line:
                    writes += 1
        return reads, writes, survives

    def tag_rev(name):
        _, out = r.cvs(["log", "a.txt"], cwd=wc)
        m = re.search(r"^\t%s: (\S+)" % name, out, re.M)
        return m.group(1) if m else None

    expected = "yes" if _open_files_survive_rename(r.repo) else "no"
    for args in (["update"], ["log", "a.txt"], ["status", "a.txt"], ["diff", "a.txt"]):
        reads, writes, survives = locks(args)
        if args[0] == "update":
            check_eq(survives, expected, "open files survive a rename in cvs update")
        if expected == "yes":
            check_eq((reads, writes), (0, 0), "locks of a.txt,v in cvs " + " ".join(args))
        else:
            check(reads >= 1, "cvs %s took no read lock by default" % args[0])
            check_eq(writes, 0, "write locks of a.txt,v in cvs " + " ".join(args))
    check_eq(read(os.path.join(wc, "a.txt")), "one\n", "content after update")

    reads, writes, _ = locks(["tag", "T1"])
    check_eq(writes, 1, "write locks of a.txt,v in cvs tag T1")
    if expected == "yes":
        check_eq(reads, 0, "read locks of a.txt,v in cvs tag T1")
    check_eq(tag_rev("T1"), "1.1.1.1", "revision of T1")

    write(os.path.join(wc, "a.txt"), "one\ntwo\n")
    reads, writes, _ = locks(["commit", "-m", "second"])
    check(reads >= 1, "cvs commit took no read lock of a.txt,v")
    check(writes >= 1, "cvs commit took no write lock of a.txt,v")
    _, out = r.cvs(["log", "a.txt"], cwd=wc)
    check("revision 1.2" in out.splitlines(), "log lacks revision 1.2:\n" + out)

    _append_cvsroot(r, "config", "ReadLocks=yes\n")
    for args in (["update"], ["log", "a.txt"]):
        reads, writes, _ = locks(args)
        check(reads >= 1, "cvs %s took no read lock with ReadLocks=yes" % args[0])
        check_eq(writes, 0, "write locks of a.txt,v in cvs %s with ReadLocks=yes" % args[0])

    wc2root = os.path.join(r.root, "wc2")
    os.makedirs(wc2root)
    r.cvs(["checkout", "m"], cwd=wc2root)
    check_eq(read(os.path.join(wc2root, "m", "a.txt")), "one\ntwo\n",
             "content after second checkout")


@test("a plain tag parses each ,v file two times, not three")
def t_tag_parse_count(r):
    r.import_tree("m", {"a.txt": "one" + chr(10)})
    wc = r.checkout("m")

    def opens(args):
        _, out = r.cvs(["-t", "-t", "-t"] + args, cwd=wc)
        return sum(1 for l in out.split(chr(10)) if "rcsbuf_open(" in l and "/m/a.txt,v)" in l)

    def tag_rev(name):
        _, out = r.cvs(["log", "a.txt"], cwd=wc)
        m = re.search(r"^\t%s: (\S+)" % name, out, re.M)
        return m.group(1) if m else None

    check_eq(opens(["tag", "T1"]), 2, "opens of a.txt,v in cvs tag T1")
    check_eq(opens(["tag", "-b", "B1"]), 2, "opens of a.txt,v in cvs tag -b B1")
    write(os.path.join(wc, "a.txt"), "one" + chr(10) + "two" + chr(10))
    r.cvs(["commit", "-m", "second"], cwd=wc)
    check_eq(tag_rev("T1"), "1.1.1.1", "revision of T1 before the move")
    check_eq(opens(["tag", "-F", "T1"]), 2, "opens of a.txt,v in cvs tag -F T1")
    check_eq(tag_rev("T1"), "1.2", "revision of T1 after the move")
    check_eq(opens(["tag", "-d", "T1"]), 2, "opens of a.txt,v in cvs tag -d T1")
    check_eq(tag_rev("T1"), None, "revision of T1 after tag -d")
    check_eq(tag_rev("B1"), "1.1.1.1.0.2", "revision of B1 after the tag commands")


@test("text file bigger than the RCS parse buffer round trips")
def t_large_text(r):
    # ~205 KiB, which crosses several 64 KiB RCSBUF_BUFSIZE boundaries in
    # rcsbuf_fill and exercises the buffered delta walk; the @s exercise RCS
    # @-escaping.  See t_huge_text for the regime past MAX_INCR.
    payload = "".join("line %05d %s @@ at@sign\n" % (i, "x" * (i % 60))
                      for i in range(4000))
    r.import_tree("m", {"big.txt": payload})
    wc = r.checkout("m")
    check_eq(read(os.path.join(wc, "big.txt")), payload, "content after first checkout")

    write(os.path.join(wc, "big.txt"), payload + "tail\n")
    r.cvs(["commit", "-m", "second"], cwd=wc)

    r.cvs(["update", "-r", "1.1", "big.txt"], cwd=wc)
    check_eq(read(os.path.join(wc, "big.txt")), payload, "content of revision 1.1")
    r.cvs(["update", "-A", "big.txt"], cwd=wc)
    check_eq(read(os.path.join(wc, "big.txt")), payload + "tail\n", "content of head")

    wc2root = os.path.join(r.root, "wc2")
    os.makedirs(wc2root)
    r.cvs(["checkout", "m"], cwd=wc2root)
    check_eq(read(os.path.join(wc2root, "m", "big.txt")), payload + "tail\n",
             "content after second checkout")


_ADMIN_DESC = "a second admin -t replaces the description"


@test(_ADMIN_DESC)
def t_admin_desc(r):
    r.import_tree("m", {"a.txt": "one\n"})
    wc = r.checkout("m")
    _, out = r.cvs(["log", "a.txt"], cwd=wc)
    author = re.search(r"author: ([^;]+);", out)
    if not check(author is not None, "log lacks the author:\n" + out):
        return
    write(os.path.join(r.repo, "CVSROOT", "admin"), author.group(1) + "\n")

    def desc():
        rc, out = r.cvs(["log", "-t", "a.txt"], cwd=wc, expect_ok=False)
        if not check_eq(rc, 0, "log -t failed:\n" + out):
            return None
        lines = iter(out.splitlines())
        for line in lines:
            if line == "description:":
                break
        text = []
        for line in lines:
            if line.startswith("===="):
                return "\n".join(text)
            text.append(line)

    def set_desc(text):
        rc, out = r.cvs(["admin", "-t-" + text, "a.txt"], cwd=wc, expect_ok=False)
        return check_eq(rc, 0, "admin -t-%s failed:\n%s" % (text, out))

    if not set_desc("first description"):
        return
    if not check_eq(desc(), "first description", "description after first admin -t"):
        return
    if not set_desc("second description"):
        return
    if not check_eq(desc(), "second description", "description after second admin -t"):
        return

    if not set_desc("third description"):
        return
    check_eq(desc(), "third description", "description after third admin -t")


@test("empty file round trips")
def t_empty_file(r):
    # Pins the smallest-possible ,v through the parse-buffer pre-size (the
    # ,v of an empty file still carries the admin block and desc, so the
    # st_size == 0 branch is unreachable for a parseable file - this case
    # covers the tiny-file end of the pre-size, not a zero-size one).
    r.import_tree("m", {"empty.txt": "", "a.txt": "one\n"})
    wc = r.checkout("m")
    check(os.path.isfile(os.path.join(wc, "empty.txt")), "empty.txt not checked out")
    check_eq(read(os.path.join(wc, "empty.txt")), "", "empty file content")
    write(os.path.join(wc, "empty.txt"), "now has content\n")
    r.cvs(["commit", "-m", "fill it"], cwd=wc)
    r.cvs(["update", "-r", "1.1", "empty.txt"], cwd=wc)
    check_eq(read(os.path.join(wc, "empty.txt")), "", "empty file at revision 1.1")


@test("text file past the RCS buffer growth threshold round trips")
def t_huge_text(r):
    # The parse-buffer pre-size exists for ,v files past MAX_INCR (2 MiB),
    # where expand_string stops doubling and grows by a constant instead.  The
    # 205 KiB case above never leaves the geometric regime, so it cannot show a
    # regression in the path the optimization actually targets.  ~3 MiB puts
    # the ,v above MAX_INCR and below the 8 MiB pre-size cap.
    line = "the quick brown fox jumps over the lazy dog 0123456789 @@\n"
    payload = line * (3 * 1024 * 1024 // len(line))
    r.import_tree("m", {"huge.txt": payload})
    wc = r.checkout("m")
    check_eq(len(read(os.path.join(wc, "huge.txt"))), len(payload), "huge file size")
    check_eq(read(os.path.join(wc, "huge.txt")), payload, "huge file content")

    write(os.path.join(wc, "huge.txt"), payload + "tail\n")
    r.cvs(["commit", "-m", "second"], cwd=wc)
    r.cvs(["update", "-r", "1.1", "huge.txt"], cwd=wc)
    check_eq(read(os.path.join(wc, "huge.txt")), payload, "huge file at revision 1.1")
    r.cvs(["update", "-A", "huge.txt"], cwd=wc)
    check_eq(read(os.path.join(wc, "huge.txt")), payload + "tail\n", "huge file at head")

    # Tagging rewrites the whole ,v, which is the RCS_copydeltas path.
    r.cvs(["tag", "REL1"], cwd=wc)
    r.cvs(["update", "-r", "REL1", "huge.txt"], cwd=wc)
    check_eq(read(os.path.join(wc, "huge.txt")), payload + "tail\n",
             "huge file content at REL1 after the ,v was rewritten")


@test("a ,v present in both the repository and the Attic is listed once")
def t_attic_duplicate(r):
    r.import_tree("m", {"a.txt": "one\n", "b.txt": "two\n"})
    attic = os.path.join(r.repo, "m", "Attic")
    os.makedirs(attic, exist_ok=True)
    shutil.copyfile(os.path.join(r.repo, "m", "a.txt,v"),
                    os.path.join(attic, "a.txt,v"))
    wc = r.checkout("m")
    check_eq(read(os.path.join(wc, "a.txt")), "one\n", "a.txt content")
    ents = entries_of(wc)
    check_eq(sorted(ents), ["a.txt", "b.txt"], "entries with an Attic duplicate")
    # An update in the working copy walks Entries plus repository plus Attic;
    # the duplicate name must still collapse to a single entry.
    _, out = r.cvs(["update"], cwd=wc)
    ents = entries_of(wc)
    check_eq(sorted(ents), ["a.txt", "b.txt"], "entries after update")


def branch_num(r, wc, fname, tag):
    """Return the magic branch revision the symbol TAG carries for FNAME."""
    _, out = r.cvs(["log", fname], cwd=wc)
    m = re.search(r"^\t%s:\s*(\S+)$" % re.escape(tag), out, re.M)
    if not check(m is not None, "%s missing from symbolic names:\n%s" % (tag, out)):
        return None
    return m.group(1)


@test("branch numbers are assigned in order and nest correctly")
def t_branch_numbers_multi(r):
    # Sequential branches must get the even magic numbers 2, 4, 6: with no
    # deletions both the scan-from-2 loop and a highest-plus-2 assignment
    # agree, so these are exact.
    r.import_tree("m", {"a.txt": "one\n"})
    wc = r.checkout("m")
    write(os.path.join(wc, "a.txt"), "one\ntwo\n")
    r.cvs(["commit", "-m", "second"], cwd=wc)          # -> 1.2
    for tag, num in (("BR1", 2), ("BR2", 4), ("BR3", 6)):
        r.cvs(["tag", "-b", tag], cwd=wc)
        check_eq(branch_num(r, wc, "a.txt", tag), "1.2.0.%d" % num,
                 "%s branch number" % tag)

    # A commit on BR1 turns the magic branch into the physical branch 1.2.2.
    r.cvs(["update", "-r", "BR1"], cwd=wc)
    write(os.path.join(wc, "a.txt"), "one\ntwo\nbr1\n")
    _, out = r.cvs(["commit", "-m", "on br1"], cwd=wc)
    check("1.2.2.1" in out, "commit on BR1 did not create 1.2.2.1:\n" + out)

    # A branch off that branch revision starts its own magic numbering at 2.
    r.cvs(["tag", "-b", "SUB1"], cwd=wc)
    check_eq(branch_num(r, wc, "a.txt", "SUB1"), "1.2.2.1.0.2",
             "SUB1 branch-off-branch number")

    # Everything must still be usable afterwards.
    r.cvs(["update", "-A"], cwd=wc)
    check_eq(read(os.path.join(wc, "a.txt")), "one\ntwo\n", "content at head")
    r.cvs(["update", "-r", "BR1"], cwd=wc)
    check_eq(read(os.path.join(wc, "a.txt")), "one\ntwo\nbr1\n", "content on BR1")
    r.cvs(["update", "-A"], cwd=wc)


@test("a branch created after deleting an unused branch stays unique")
def t_branch_after_delete_uncommitted(r):
    # Deleting BR2 (never committed on) frees magic number 4.  Whether a new
    # branch reuses the freed number or takes a fresh one is an implementation
    # choice; what must hold is that the new number is even, well-formed and
    # different from every live branch, and that the branch works.
    r.import_tree("m", {"a.txt": "one\n"})
    wc = r.checkout("m")
    write(os.path.join(wc, "a.txt"), "one\ntwo\n")
    r.cvs(["commit", "-m", "second"], cwd=wc)          # -> 1.2
    for tag in ("BR1", "BR2", "BR3"):
        r.cvs(["tag", "-b", tag], cwd=wc)
    r.cvs(["tag", "-d", "-B", "BR2"], cwd=wc)

    r.cvs(["tag", "-b", "BR4"], cwd=wc)
    num = branch_num(r, wc, "a.txt", "BR4")
    if num:
        m = re.match(r"^1\.2\.0\.(\d+)$", num)
        check(m is not None, "BR4 is not a magic branch off 1.2: %r" % num)
        if m:
            n = int(m.group(1))
            check(n % 2 == 0, "BR4 branch number %d is odd" % n)
            check(n not in (2, 6), "BR4 number %d collides with BR1/BR3" % n)

    # The branch must accept a commit that lands on its own branch number.
    r.cvs(["update", "-r", "BR4"], cwd=wc)
    write(os.path.join(wc, "a.txt"), "one\ntwo\nbr4\n")
    _, out = r.cvs(["commit", "-m", "on br4"], cwd=wc)
    if num:
        branchrev = num.replace(".0.", ".", 1) + ".1"
        check(branchrev in out,
              "commit on BR4 did not create %s:\n%s" % (branchrev, out))
    r.cvs(["update", "-A"], cwd=wc)
    check_eq(read(os.path.join(wc, "a.txt")), "one\ntwo\n", "content at head")


@test("a deleted branch with commits still blocks its branch number")
def t_branch_after_delete_committed(r):
    # BR1 gets 1.2.0.2 and a commit creates the physical branch 1.2.2.
    # Deleting the tag afterwards removes the symbol but not the branch, so
    # the next branch must skip number 2 and take 1.2.0.4: candidates are
    # validated against the delta tree, not just the symbol table.
    r.import_tree("m", {"a.txt": "one\n"})
    wc = r.checkout("m")
    write(os.path.join(wc, "a.txt"), "one\ntwo\n")
    r.cvs(["commit", "-m", "second"], cwd=wc)          # -> 1.2
    r.cvs(["tag", "-b", "BR1"], cwd=wc)
    check_eq(branch_num(r, wc, "a.txt", "BR1"), "1.2.0.2", "BR1 branch number")
    r.cvs(["update", "-r", "BR1"], cwd=wc)
    write(os.path.join(wc, "a.txt"), "one\ntwo\nbr1\n")
    r.cvs(["commit", "-m", "on br1"], cwd=wc)          # -> 1.2.2.1
    r.cvs(["update", "-A"], cwd=wc)
    r.cvs(["tag", "-d", "-B", "BR1"], cwd=wc)

    r.cvs(["tag", "-b", "BRX"], cwd=wc)
    check_eq(branch_num(r, wc, "a.txt", "BRX"), "1.2.0.4",
             "BRX must skip the committed branch 1.2.2")


@test("adding a new file writes a fully usable ,v")
def t_new_file_add_commit(r):
    # cvs add + commit of a brand-new file takes the write-a-fresh-,v path in
    # RCS_checkin (not RCS_rewrite).  The file must then survive the normal
    # rewrite paths: a second commit, a branch tag, and a branch commit.
    r.import_tree("m", {"a.txt": "one\n"})
    wc = r.checkout("m")
    payload = "".join("new file line %04d @@ at@\n" % i for i in range(200))
    write(os.path.join(wc, "n.txt"), payload)
    r.cvs(["add", "n.txt"], cwd=wc)
    _, out = r.cvs(["commit", "-m", "add n"], cwd=wc)

    wc2root = os.path.join(r.root, "wc2")
    os.makedirs(wc2root)
    r.cvs(["checkout", "m"], cwd=wc2root)
    check_eq(read(os.path.join(wc2root, "m", "n.txt")), payload,
             "new file content after fresh checkout")

    write(os.path.join(wc, "n.txt"), payload + "second\n")
    r.cvs(["commit", "-m", "second"], cwd=wc)
    r.cvs(["tag", "-b", "NBR"], cwd=wc)
    r.cvs(["update", "-r", "NBR", "n.txt"], cwd=wc)
    write(os.path.join(wc, "n.txt"), payload + "second\nbranch\n")
    r.cvs(["commit", "-m", "on branch"], cwd=wc)
    r.cvs(["update", "-A", "n.txt"], cwd=wc)
    check_eq(read(os.path.join(wc, "n.txt")), payload + "second\n",
             "new file content at head after branch commit")
    r.cvs(["update", "-r", "1.1", "n.txt"], cwd=wc)
    check_eq(read(os.path.join(wc, "n.txt")), payload, "new file revision 1.1")
    r.cvs(["update", "-A", "n.txt"], cwd=wc)


@test("a piped server session completes several commands without stalling")
def t_server_session(r):
    # Drive `cvs server` through its stdin/stdout protocol the way a network
    # client would: one session issuing valid-requests, a checkout, a noop and
    # an rlog.  Pins request dispatch, that the whole session's output arrives
    # in protocol order, and that it never deadlocks.  It does not pin the
    # per-command flush timing: communicate() sends every request before
    # reading, so the EOF flush alone satisfies the byte checks - verifying
    # the boundary flush needs an interactive read of each "ok", which is not
    # portable over these pipes.
    r.import_tree("m", {"a.txt": "one\n", "sub/b.txt": "sub content\n"})
    root = r.repo.replace(os.sep, "/")

    rc, out, _ = server_session(r, [
        "Root " + root,
        "Valid-responses " + VALID_RESPONSES,
        "valid-requests",
        "UseUnchanged",
        "Argument m",
        "Directory .",
        root,
        "co",
        "noop",
        "Argument m",
        "rlog",
    ])

    check_eq(rc, 0, "server exit status (output:\n%s)" % out)
    lines = out.split("\n")
    check_eq(len([l for l in lines if l == "ok"]), 4,
             "one ok per command (valid-requests, co, noop, rlog):\n" + out)
    check(not any(l.startswith("error") for l in lines),
          "server reported an error:\n" + out)
    vr = [l for l in lines if l.startswith("Valid-requests ")]
    check(vr and " co " in vr[0] and " noop " in vr[0],
          "Valid-requests line missing or incomplete:\n" + out)
    check("one\n" in out, "checked-out content of a.txt missing:\n" + out)
    check("sub content\n" in out, "checked-out content of sub/b.txt missing:\n" + out)
    # rlog output is M text; its internal line order must be preserved.
    i_rcs = out.find("M RCS file:")
    i_rev = out.find("M revision 1.1")
    i_msg = out.find("M Initial revision")
    check(0 <= i_rcs < i_rev < i_msg,
          "rlog output incomplete or reordered (%d,%d,%d):\n%s"
          % (i_rcs, i_rev, i_msg, out))
    # The checkout must have been complete by the time its ok (the second of
    # the four) arrived: nothing of the checkout may trail its terminator.
    ok_at = [i for i, l in enumerate(lines) if l == "ok"]
    content_at = [i for i, l in enumerate(lines) if l == "one" or l == "sub content"]
    if len(ok_at) >= 2 and content_at:
        check(max(content_at) < ok_at[1],
              "checkout content arrived after the co terminator:\n" + out)


@test("checkout -p sends the file body before its trailing partial line")
def t_server_pipeout_order(r):
    # `co -p` on a file that does not end in a newline emits, in order:
    #   NoTranslateBegin / M <body> / MT text <tail> / NoTranslateEnd
    # The body goes through cvs_output (staged); the tail and the
    # NoTranslate brackets are written straight to the network buffer.  If
    # staged text is not drained before those direct writes, the client
    # prints the tail before the body, and - worse - NoTranslateEnd arrives
    # first, so the client re-enables codepage translation before the body
    # and silently mistranslates it.
    body = "alpha\nbeta\ngamma no trailing newline"
    r.import_tree("m", {"p.txt": body})
    root = r.repo.replace(os.sep, "/")

    out = server_session(r, [
        "Root " + root,
        "Valid-responses " + VALID_RESPONSES + " NoTranslateBegin NoTranslateEnd",
        "valid-requests",
        "UseUnchanged",
        "Argument -p",
        "Argument m/p.txt",
        "co",
    ])[1]

    i_begin = out.find("NoTranslateBegin")
    i_body = out.find("M alpha")
    i_tail = out.find("MT text")
    i_end = out.find("NoTranslateEnd")

    if i_begin < 0 or i_end < 0:
        # The server only emits the brackets when the client advertises them;
        # if this build does not, there is nothing to order.
        check(i_body >= 0, "file body missing entirely:\n" + out)
        return

    check(0 <= i_begin < i_body,
          "body arrived before NoTranslateBegin (%d,%d):\n%s" % (i_begin, i_body, out))
    check(0 <= i_body < i_end,
          "NoTranslateEnd arrived before the file body (%d,%d) - the client "
          "would re-enable codepage translation before receiving it:\n%s"
          % (i_body, i_end, out))
    if i_tail >= 0:
        check(i_body < i_tail,
              "trailing partial line arrived before the body (%d,%d):\n%s"
              % (i_body, i_tail, out))


@test("the server rejects a Blob-transfer whose hash is not 64 lowercase hex characters")
def t_blob_transfer_bad_hash(r):
    # Blob-transfer names the blob by its hash, which also places it in the
    # blob store.  Any other argument must be refused before the store is
    # touched, so no file appears anywhere.
    blobs = os.path.join(r.repo, "blobs")
    payload = b"blob body\n"
    blob = struct.pack("<4sHHQ", b"NONE", 16, 0, len(payload)) + payload

    def snapshot():
        found = set()
        for d, dirs, files in os.walk(r.root):
            found.update(os.path.join(d, n) for n in dirs + files)
        return found

    def session_dir(p):
        # server_session runs each server in a fresh empty directory of r.root.
        return os.path.dirname(p) == r.root and os.path.isdir(p) and not os.listdir(p)

    def transfer(arg, body):
        reqs = "".join(s + "\n" for s in [
            "Root " + r.repo.replace(os.sep, "/"),
            "Valid-responses " + VALID_RESPONSES,
            "UseUnchanged",
            "Blob-transfer " + arg,
            str(len(body)),
        ]).encode("utf-8") + body
        _, out, err = server_session(r, reqs)
        return out + err

    for arg in ("../." + "0" * 60, "...." + "0" * 60, "0" * 63, "0" * 65,
                "A" * 64, "0" * 62 + "/x"):
        before = snapshot()
        out = transfer(arg, blob)
        check(any(l.startswith("error") for l in out.split("\n")),
              "Blob-transfer %r was not refused:\n%s" % (arg, out))
        created = sorted(p for p in snapshot() - before if not session_dir(p))
        check(not created, "Blob-transfer %r created files: %r" % (arg, created))

    # A conforming hash is still accepted: a stored blob pushed back after
    # its file is removed lands under its hash again.
    imp = os.path.join(r.root, "impblob")
    os.makedirs(imp)
    with open(os.path.join(imp, "b.dat"), "wb") as f:
        f.write(bytes(range(256)))
    r.cvs(["import", "-kB", "-m", "i", "mb", "VENDOR", "REL0"], cwd=imp)
    stored = [os.path.join(d, n) for d, _, files in os.walk(blobs) for n in files]
    if not check_eq(len(stored), 1, "blobs stored by import -kB"):
        return
    with open(stored[0], "rb") as f:
        body = f.read()
    os.remove(stored[0])
    out = transfer(os.path.basename(stored[0]), body)
    check(not any(l.startswith("error") for l in out.split("\n")),
          "a conforming Blob-transfer hash was refused:\n%s" % out)
    check(os.path.isfile(stored[0]) and open(stored[0], "rb").read() == body,
          "the pushed blob was not stored under its hash")

    # A well-formed hash that is not the content's own is refused, and
    # neither the blob nor its temp file is left in the store.
    before = snapshot()
    out = transfer("ab" * 32, blob)
    check(any(l.startswith("error") for l in out.split("\n")),
          "Blob-transfer of content under another hash was not refused:\n%s" % out)
    created = sorted(p for p in snapshot() - before if os.path.isfile(p))
    check(not created, "Blob-transfer under another hash left files: %r" % created)


def _reserve_master_blob_port():
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", 2403))
    except OSError as e:
        s.close()
        if e.errno == errno.EADDRINUSE or getattr(e, "winerror", None) in (10013, 10048):
            return None
        raise
    return s


@test("a checkout whose blob downloads fail ends with an error status and says how many files it did not get")
def t_blob_download_failure_reported(r):
    master = _reserve_master_blob_port()
    if master is None:
        print("          (skipped: 127.0.0.1:2403, the master blob port, is in use)")
        return
    s = shim = thread = None
    try:
        n = 40
        imp = os.path.join(r.root, "impblobs")
        os.makedirs(imp)
        for i in range(n):
            with open(os.path.join(imp, "b%02d.dat" % i), "wb") as f:
                f.write(bytes([i]) * 300 + bytes(range(256)))
        r.cvs(["import", "-kB", "-m", "i", "mb", "VENDOR", "REL0"], cwd=imp)

        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        s.listen()
        s.settimeout(0.2)
        port = s.getsockname()[1]
        connections = 0

        def accept_connections():
            nonlocal connections
            while True:
                try:
                    conn, _ = s.accept()
                except socket.timeout:
                    continue
                except OSError:
                    return
                connections += 1
                conn.close()

        thread = threading.Thread(target=accept_connections, daemon=True)
        thread.start()

        shim = PserverShim(r.repo.replace(os.sep, "/"))
        rc, out = run(["-f", "-d", shim.root(), "checkout", "mb"], cwd=r.wc, expect_ok=False,
                      env={"CVS_BLOBS_URL": "127.0.0.1@%d" % port, "CVS_BLOB_DOWNLOAD_THREADS": "4", "CVS_ENCRYPT_BLOBS": "OFF"})
    finally:
        try:
            if shim is not None:
                run(["-f", "-d", shim.root(), "logout"], cwd=r.wc, expect_ok=False,
                    env={"CVS_BLOBS_URL": "127.0.0.1@%d" % port, "CVS_BLOB_DOWNLOAD_THREADS": "4", "CVS_ENCRYPT_BLOBS": "OFF"})
                shim.close()
        finally:
            master.close()
            if s is not None:
                s.close()
            if thread is not None:
                thread.join()
    check_eq(rc, 1, "status of a checkout with a dead blob server (output:" + chr(10) + out + ")")
    check("%d binary file(s) were not transferred" % n in out,
          "no summary line for the files that did not arrive:" + chr(10) + out)
    tried = len(set(re.findall(r"ERROR: can't download (\S+) <", out)))
    check(16 <= tried <= 19,
          "%d files tried; 4 workers must go on after a failed file and stop after 16:" % tried + chr(10) + out)
    check(connections >= tried,
          "%d connections to the blob endpoint for %d failed files; each file must ask the endpoint again:" % (connections, tried) + chr(10) + out)
    mb = os.path.join(r.wc, "mb")
    got = sorted(f for f in os.listdir(mb) if f.endswith(".dat")) if os.path.isdir(mb) else []
    check(not got, "files arrived from a dead blob server: %r" % got)


@test("a blob endpoint that accepts the connection and sends no greeting fails the file; the client hangs up first")
def t_blob_greeting_timeout(r):
    master = _reserve_master_blob_port()
    if master is None:
        print("          (skipped: 127.0.0.1:2403, the master blob port, is in use)")
        return
    s = shim = thread = None
    connection_threads = []
    client_closed_first = []
    try:
        imp = os.path.join(r.root, "impgreet")
        os.makedirs(imp)
        with open(os.path.join(imp, "b.dat"), "wb") as f:
            f.write(bytes(range(256)))
        r.cvs(["import", "-kB", "-m", "i", "mgreet", "VENDOR", "REL0"], cwd=imp)

        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        s.listen()
        s.settimeout(0.2)
        port = s.getsockname()[1]

        def wait_for_close(conn):
            with conn:
                conn.settimeout(90)
                try:
                    client_closed_first.append(conn.recv(1) == b"")
                except socket.timeout:
                    client_closed_first.append(False)
                except OSError:
                    client_closed_first.append(True)

        def accept_connections():
            while True:
                try:
                    conn, _ = s.accept()
                except socket.timeout:
                    continue
                except OSError:
                    return
                worker = threading.Thread(target=wait_for_close, args=(conn,), daemon=True)
                worker.start()
                connection_threads.append(worker)

        thread = threading.Thread(target=accept_connections, daemon=True)
        thread.start()

        env = {"CVS_BLOBS_URL": "127.0.0.1@%d" % port, "CVS_BLOB_DOWNLOAD_THREADS": "1", "CVS_ENCRYPT_BLOBS": "OFF"}
        shim = PserverShim(r.repo.replace(os.sep, "/"))
        rc, out = run(["-f", "-d", shim.root(), "checkout", "mgreet"], cwd=r.wc, expect_ok=False, env=env)
    finally:
        try:
            if shim is not None:
                run(["-f", "-d", shim.root(), "logout"], cwd=r.wc, expect_ok=False, env=env)
                shim.close()
        finally:
            master.close()
            if s is not None:
                s.close()
            if thread is not None:
                thread.join()
            for worker in connection_threads:
                worker.join()
    check_eq(rc, 1, "status of a checkout with a silent blob endpoint (output:" + chr(10) + out + ")")
    check("1 binary file(s) were not transferred" in out,
          "no summary line for the file that did not arrive:" + chr(10) + out)
    check(client_closed_first, "no connection to the silent blob endpoint:" + chr(10) + out)
    check(all(client_closed_first),
          "the client must give up a silent endpoint itself, not wait until the endpoint closes: %r" % client_closed_first + chr(10) + out)


@test("a commit of a -kB file goes over the CVS connection when the blob server is dead")
def t_blob_upload_fallback(r):
    master = _reserve_master_blob_port()
    if master is None:
        print("          (skipped: 127.0.0.1:2403, the master blob port, is in use)")
        return
    s = shim = None
    try:
        r.import_tree("mu", {"a.txt": "one" + chr(10)})
        seed = os.path.join(r.root, "impseed")
        os.makedirs(seed)
        with open(os.path.join(seed, "s.dat"), "wb") as f:
            f.write(bytes(range(256)))
        r.cvs(["import", "-kB", "-m", "seed", "seed", "VENDOR", "REL0"], cwd=seed)
        wcroot = os.path.join(r.root, "pswc")
        os.makedirs(wcroot)
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        dead = s.getsockname()[1]
        env = {"CVS_BLOBS_URL": "127.0.0.1@%d" % dead, "CVS_BLOB_DOWNLOAD_THREADS": "4", "CVS_ENCRYPT_BLOBS": "OFF"}

        shim = PserverShim(r.repo.replace(os.sep, "/"))
        rc, out = run(["-f", "-d", shim.root(), "checkout", "mu"], cwd=wcroot, expect_ok=False, env=env)
        if not check_eq(rc, 0, "checkout over :pserver: failed:" + chr(10) + out):
            return
        wc = os.path.join(wcroot, "mu")
        files = {"u%d.dat" % i: bytes([i]) * 300 + bytes(range(256)) for i in range(3)}
        for name, data in files.items():
            with open(os.path.join(wc, name), "wb") as f:
                f.write(data)
        run(["-f", "add", "-kB"] + list(files), cwd=wc, env=env)
        rc, out = run(["-f", "commit", "-m", "bin"], cwd=wc, expect_ok=False, env=env)
        check_eq(rc, 0, "status of the commit with a dead blob server (output:" + chr(10) + out + ")")
        check("can't upload file" in out,
              "the pre-send did not fail, so the test did not use the fallback; is a blob server on 127.0.0.1:2403?" + chr(10) + out)
    finally:
        try:
            if shim is not None:
                run(["-f", "-d", shim.root(), "logout"], cwd=wcroot, expect_ok=False, env=env)
                shim.close()
        finally:
            master.close()
            if s is not None:
                s.close()

    local = os.path.join(r.root, "local")
    os.makedirs(local)
    r.cvs(["checkout", "mu"], cwd=local)
    for name, data in files.items():
        path = os.path.join(local, "mu", name)
        if check(os.path.isfile(path), name + " missing from local checkout"):
            with open(path, "rb") as f:
                check_eq(f.read(), data, name + " content after local checkout")


@test("an update that cannot remove a busy -kB file keeps its old revision in CVS/Entries")
def t_blob_update_busy_file(r):
    if sys.platform != "win32":
        print("          (skipped: an open file can be removed on this system)")
        return
    master = _reserve_master_blob_port()
    if master is None:
        print("          (skipped: 127.0.0.1:2403, the master blob port, is in use)")
        return
    s = shim = thread = None
    try:
        payload1 = bytes(range(256))
        payload2 = b"B" * 300 + payload1
        imp = os.path.join(r.root, "impblobs")
        os.makedirs(imp)
        with open(os.path.join(imp, "busy.dat"), "wb") as f:
            f.write(payload1)
        r.cvs(["import", "-kB", "-n", "-m", "i", "mk"], cwd=imp)

        wc = r.checkout("mk")
        path = os.path.join(wc, "busy.dat")
        wc2root = os.path.join(r.root, "wc2")
        os.makedirs(wc2root)
        r.cvs(["checkout", "mk"], cwd=wc2root)
        wc2 = os.path.join(wc2root, "mk")
        with open(os.path.join(wc2, "busy.dat"), "wb") as f:
            f.write(payload2)
        r.cvs(["commit", "-m", "second", "busy.dat"], cwd=wc2)

        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        s.listen()
        s.settimeout(0.2)
        port = s.getsockname()[1]
        connections = 0

        def accept_connections():
            nonlocal connections
            while True:
                try:
                    conn, _ = s.accept()
                except socket.timeout:
                    continue
                except OSError:
                    return
                connections += 1
                conn.close()

        thread = threading.Thread(target=accept_connections, daemon=True)
        thread.start()

        env = {"CVS_BLOBS_URL": "127.0.0.1@%d" % port, "CVS_BLOB_DOWNLOAD_THREADS": "4", "CVS_ENCRYPT_BLOBS": "OFF"}
        shim = PserverShim(r.repo.replace(os.sep, "/"))
        with open(path, "rb"):
            rc, out = run(["-f", "-d", shim.root(), "update"], cwd=wc, expect_ok=False, env=env)
    finally:
        try:
            if shim is not None:
                run(["-f", "-d", shim.root(), "logout"], cwd=r.wc, expect_ok=False, env=env)
                shim.close()
        finally:
            master.close()
            if s is not None:
                s.close()
            if thread is not None:
                thread.join()

    check_eq(rc, 1, "status of an update with a busy file:\n" + out)
    check_eq(connections, 0, "the client asked the blob endpoint for a file that it could not replace")
    check("1 binary file(s) were not transferred" in out, "no summary line for busy.dat:\n" + out)
    check(any("cannot replace" in line and "busy.dat" in line for line in out.splitlines()), "update did not name busy.dat:\n" + out)
    entry = entries_of(wc).get("busy.dat", "")
    check(entry.startswith("/busy.dat/1.1/"), "wrong CVS/Entries revision for busy.dat: " + entry)
    with open(path, "rb") as f:
        check_eq(f.read(), payload1, "busy.dat content after update")


class _HoldingShim(PserverShim):
    def __init__(self, repo, release):
        self.release = release
        self.released_before_cut = False
        super().__init__(repo)

    def _pump(self, p, conn):
        def cut_connection():
            self.released_before_cut = self.release.wait(60)
            with contextlib.suppress(OSError):
                conn.shutdown(socket.SHUT_RDWR)
            conn.close()

        threading.Thread(target=cut_connection, daemon=True).start()
        pending = b""
        saw_blob = False
        try:
            while True:
                data = p.stdout.read1(65536)
                if not data:
                    break
                pending += data
                if b"Blob-ref " in pending or b"Blob-ref-created " in pending:
                    saw_blob = True
                if saw_blob and pending.endswith(b"ok\n"):
                    end = len(pending) - 3
                else:
                    end = pending.rfind(b"\n") + 1
                if end:
                    conn.sendall(pending[:end])
                    pending = pending[end:]
        except OSError:
            while p.stdout.read1(65536):
                pass


_FATAL_EXIT_NAME = "a fatal error while blob workers wait ends with status 1, not a crash"
@test(_FATAL_EXIT_NAME)
def t_blob_fatal_exit_with_workers(r):
    master = _reserve_master_blob_port()
    if master is None:
        print("          (skipped: 127.0.0.1:2403, the master blob port, is in use)")
        return
    s = shim = thread = None
    connections = []
    release = threading.Event()
    try:
        imp = os.path.join(r.root, "impblobs")
        os.makedirs(imp)
        for i in range(8):
            with open(os.path.join(imp, "b%02d.dat" % i), "wb") as f:
                f.write(bytes([i]) * 64 + bytes(range(256)))
        r.cvs(["import", "-kB", "-m", "i", "mf", "VENDOR", "REL0"], cwd=imp)

        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        s.listen()
        s.settimeout(0.2)
        port = s.getsockname()[1]

        def accept_connections():
            while True:
                try:
                    conn, _ = s.accept()
                except socket.timeout:
                    continue
                except OSError:
                    return
                connections.append(conn)
                if len(connections) == 1:
                    release.set()

        thread = threading.Thread(target=accept_connections, daemon=True)
        thread.start()

        env = {"CVS_BLOBS_URL": "127.0.0.1@%d" % port, "CVS_BLOB_DOWNLOAD_THREADS": "4", "CVS_ENCRYPT_BLOBS": "OFF"}
        shim = _HoldingShim(r.repo.replace(os.sep, "/"), release)
        rc, out = run(["-f", "-d", shim.root(), "checkout", "mf"], cwd=r.wc, expect_ok=False, env=env)
    finally:
        if shim is not None:
            with contextlib.suppress(Exception):
                run(["-f", "-d", shim.root(), "logout"], cwd=r.wc, expect_ok=False, env=env)
            shim.close()
        if s is not None:
            s.close()
        if thread is not None:
            thread.join()
        for conn in connections:
            conn.close()
        master.close()
    check(shim.released_before_cut, "no blob worker connected before the checkout was cut:" + chr(10) + out)
    check_eq(rc, 1, "status of a checkout cut while blob workers wait (output:" + chr(10) + out + ")")
    check(re.search(r"end of file from server|reading from server", out) is not None, "missing server disconnect diagnostic (output:" + chr(10) + out + ")")
    check("terminat" not in out, "checkout reported abnormal termination:" + chr(10) + out)


_BLOB_NO_STORE = "a Blob-transfer into a repository with no blobs/ directory stores the blob"


def _blob_transfer(r, arg, body, tail=b"", timeout=120):
    responses = " ".join(word for word in VALID_RESPONSES.split()
                         if word not in ("Blob-url", "Blob-OTP"))
    reqs = "".join(s + "\n" for s in [
        "Root " + r.repo.replace(os.sep, "/"),
        "Valid-responses " + responses,
        "UseUnchanged",
        "Blob-transfer " + arg,
        str(body if isinstance(body, int) else len(body)),
    ]).encode("utf-8")
    cmd = [CVS] + (["-L", LIBDIR] if LIBDIR else []) + ["--allow-root=" + r.repo, "server"]
    p = subprocess.Popen(cmd, cwd=tempfile.mkdtemp(dir=r.root), stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    stdin = p.stdin
    p.stdin = None
    closed_early = [False]

    def write_request():
        try:
            stdin.write(reqs)
            if isinstance(body, int):
                chunk = bytes(1 << 20)
                count, remainder = divmod(body, len(chunk))
                for _ in range(count):
                    stdin.write(chunk)
                stdin.write(chunk[:remainder])
            else:
                stdin.write(body)
            stdin.write(tail)
            stdin.flush()
        except OSError:
            closed_early[0] = True
        with contextlib.suppress(OSError):
            stdin.close()

    writer = threading.Thread(target=write_request, daemon=True)
    writer.start()
    try:
        out_b, err_b = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        p.kill()
        exc.output, exc.stderr = p.communicate()
        raise
    writer.join(timeout=timeout)
    return p.returncode, out_b.decode("utf-8", "replace"), err_b.decode("utf-8", "replace"), closed_early[0]


@test(_BLOB_NO_STORE)
def t_blob_transfer_no_store(r):
    blobs = os.path.join(r.repo, "blobs")
    imp = os.path.join(r.root, "impblob")
    os.makedirs(imp)
    with open(os.path.join(imp, "b.dat"), "wb") as f:
        f.write(bytes(range(256)))
    r.cvs(["import", "-kB", "-m", "i", "mb", "VENDOR", "REL0"], cwd=imp)
    stored = [os.path.join(d, n) for d, _, files in os.walk(blobs) for n in files]
    if not check_eq(len(stored), 1, "blobs stored by import -kB"):
        return
    rel = os.path.relpath(stored[0], blobs)
    blob_hash = os.path.basename(rel)
    with open(stored[0], "rb") as f:
        body = f.read()

    shutil.rmtree(blobs)
    rc, out, err, _ = _blob_transfer(r, blob_hash, body)
    details = "\nstdout:\n%s\nstderr:\n%s" % (out, err)
    check_eq(rc, 0, "Blob-transfer exit status with a missing blob store" + details)
    check(out == "", "a stored Blob-transfer must give no response" + details)
    path = os.path.join(blobs, rel)
    if check(os.path.isfile(path), "Blob-transfer did not store " + rel):
        with open(path, "rb") as f:
            check(f.read() == body, "Blob-transfer changed the bytes of " + rel)

    if os.path.isdir(blobs):
        shutil.rmtree(blobs)
    write(blobs, "")
    tail = ("Blob-transfer " + "cd" * 32 + "\n16\n").encode("utf-8") + b"\0" * 16 + b"noop\n"
    rc, out, err, closed_early = _blob_transfer(r, "ab" * 32, b"\0" * (4 << 20), tail=tail)
    os.remove(blobs)
    details = "\nstdout:\n%s\nstderr:\n%s" % (out, err)
    check(closed_early is False, "the server closed the connection before it read the blob body" + details)
    check_eq(rc, 0, "Blob-transfer exit status with an unwritable blob store" + details)
    check(re.fullmatch(r"E [^\n]*cannot store blob " + "ab" * 32 + r"\nok\n", out),
          "expected one E line that names the first blob, then ok" + details)


@test("a Blob-transfer above 2 GiB is read whole")
def t_blob_transfer_above_2gib(r):
    blobs = os.path.join(r.repo, "blobs")
    if os.path.isdir(blobs):
        shutil.rmtree(blobs)
    write(blobs, "")
    try:
        rc, out, err, closed_early = _blob_transfer(r, "ab" * 32, 2**31 + 1, tail=b"noop\n", timeout=300)
    except subprocess.TimeoutExpired as exc:
        fail("Blob-transfer timed out\nstdout:\n%s\nstderr:\n%s" %
             (exc.stdout.decode("utf-8", "replace"), exc.stderr.decode("utf-8", "replace")))
        return
    finally:
        os.remove(blobs)
    details = "\nstdout:\n%s\nstderr:\n%s" % (out, err)
    check(closed_early is False, "the server closed the connection before it read the blob body" + details)
    check_eq(rc, 0, "Blob-transfer exit status with an unwritable blob store" + details)
    check(re.fullmatch(r"E [^\n]*cannot store blob " + "ab" * 32 + r"\nok\n", out),
          "expected one E line that names the blob, then ok" + details)


@test("a fileattr.xml with an old server's watch nodes checks out writable and commits")
def t_old_watch_data_ignored(r):
    r.import_tree("m", {"w.txt": "watched\n"})
    write(os.path.join(r.repo, "m", "CVS", "fileattr.xml"),
          '<?xml version="1.0"?>\n<fileattr>\n'
          '  <directory><default><watched/></default></directory>\n'
          '  <file name="w.txt">\n    <watched/>\n'
          '    <editor name="someone"><time>x</time><hostname>h</hostname></editor>\n'
          '  </file>\n</fileattr>\n')
    wc = r.checkout("m")
    check(os.access(os.path.join(wc, "w.txt"), os.W_OK),
          "w.txt checked out read-only from old watch data")
    write(os.path.join(wc, "w.txt"), "changed\n")
    write(os.path.join(wc, "n.txt"), "new\n")
    r.cvs(["add", "n.txt"], cwd=wc)
    r.cvs(["commit", "-m", "change"], cwd=wc)
    check("changed" in read(os.path.join(r.repo, "m", "w.txt,v")), "the commit did not reach w.txt,v")
    check(os.access(os.path.join(wc, "n.txt"), os.W_OK), "n.txt read-only from the old directory default")
    rc, out = r.cvs(["watch", "on"], cwd=wc, expect_ok=False)
    check(rc != 0 and "Unknown command: `watch'" in out, "cvs watch is still a command:\n" + out)


@test("the server acks an old client's Notify and refuses watch requests")
def t_server_edit_watch_compat(r):
    r.import_tree("m", {"a.txt": "one\n"})
    root = r.repo.replace(os.sep, "/")
    notify = ["Directory .", root + "/m", "Notify a.txt", "E\tThu Jan  1 00:00:00 2026 GMT\thost\t/wc\tEUC"]
    out = server_session(r, ["Root " + root, "Valid-responses " + VALID_RESPONSES]
                         + notify + ["noop"] + notify + ["Argument a.txt", "watch-on"])[1]
    lines = out.split("\n")

    acks = [i for i, l in enumerate(lines) if l == "Notified ./"]
    if check_eq(len(acks), 2, "Notified acks (before noop, before watch-on):\n" + out):
        check(all(lines[a + 1].endswith("/m/a.txt") for a in acks), "Notified names the wrong file:\n" + out)
        check(lines[acks[0] + 2] == "ok", "noop did not end with ok:\n" + out)
    refusals = [l for l in lines if l.startswith("E ") and "edit and watch are not supported" in l]
    check_eq(len(refusals), 3, "edit/watch refusals (two Notify, watch-on):\n" + out)
    check(lines[-2:] == ["error  ", ""], "watch-on did not end with error:\n" + out)


@test("the server refuses an old client's removed commit and update options")
def t_server_removed_edit_options(r):
    root = r.repo.replace(os.sep, "/")
    for req, opt in (("ci", "-c"), ("ci", "-e"), ("update", "-c"), ("update", "-e")):
        out = server_session(r, ["Root " + root, "Valid-responses " + VALID_RESPONSES,
                                 "Argument " + opt, "Directory .", root + "/m", req])[1]
        check(out.endswith("error  \n") and "E Usage:" in out,
              "%s %s did not end with its usage and error:\n%s" % (req, opt, out))


@test("the server refuses every watch and editor request of an old client")
def t_server_watch_requests_refused(r):
    root = r.repo.replace(os.sep, "/")
    for req in ("watch-on", "watch-off", "watch-add", "watch-remove", "watchers", "editors", "editors-edit"):
        out = server_session(r, ["Root " + root, "Valid-responses " + VALID_RESPONSES,
                                 "Directory .", root + "/m", "Argument a.txt", req])[1]
        check(out.endswith("edit and watch are not supported by this server\nerror  \n"),
              "%s was not refused:\n%s" % (req, out))


@test("CVSROOT/config accepts the old Watcher key and ignores it")
def t_watcher_key_ignored(r):
    cfg = os.path.join(r.repo, "CVSROOT", "config")
    os.chmod(cfg, 0o644)
    write(cfg, read(cfg) + "Watcher=someone\n")
    rc, out = r.cvs(["ls"], expect_ok=False)
    check(rc == 0 and "Watcher" not in out, "ls with Watcher in the config:\n" + out)


@test("RCS files with the old reserved edit flags c and x check out writable")
def t_old_reserved_edit_kflags(r):
    r.import_tree("m", {"c.txt": "cee\n", "x.txt": "ex\n"})
    for name, flags in (("c.txt", "kvc"), ("x.txt", "kvx")):
        path = os.path.join(r.repo, "m", name + ",v")
        os.chmod(path, 0o644)
        write(path, read(path).replace("kopt   kv;", "kopt   %s;" % flags))
    wc = r.checkout("m")
    for name, text in (("c.txt", "cee\n"), ("x.txt", "ex\n")):
        check_eq(read(os.path.join(wc, name)), text, name + " content")
        check(os.access(os.path.join(wc, name), os.W_OK), name + " checked out read-only")


@test("a root with no method, or with a removed one, is refused")
def t_removed_methods_refused(r):
    for root in ("user@127.0.0.1:/nowhere", ":ssh:user@127.0.0.1:/nowhere", ":sspi:127.0.0.1:/nowhere"):
        rc, out = run(["-d", root, "ls"], cwd=r.root, expect_ok=False)
        check(rc != 0 and "access method is not available" in out,
              "%s was not refused:\n%s" % (root, out))


@test("a server with EncryptionLevel 3 or 4 refuses every session")
def t_encryption_level_refused(r):
    if os.name == "nt":
        # The server reads PServer from the registry there, not from CVSCONF.
        print("          (skipped: PServer settings come from the registry here)")
        return
    root = r.repo.replace(os.sep, "/")
    conf = os.path.join(r.root, "conf")
    # CVSCONF replaces the whole PServer file, LockServer included.
    cfg = os.path.join(r.repo, "CVSROOT", "config")
    os.chmod(cfg, 0o644)
    write(cfg, read(cfg) + "\nLockServer=none\n")
    for level, refused in ((2, False), (3, True), (4, True)):
        write(os.path.join(conf, "PServer"), "EncryptionLevel=%d\n" % level)
        out = server_session(r, ["Root " + root, "Valid-responses " + VALID_RESPONSES,
                                 "valid-requests", "version"], env={"CVSCONF": conf})[1]
        if refused:
            check(out.endswith("error  \n") and "EncryptionLevel=%d" % level in out,
                  "EncryptionLevel=%d did not refuse the session:\n%s" % (level, out))
        else:
            check(out.endswith("ok\n") and "\nM " in out,
                  "EncryptionLevel=%d refused the session:\n%s" % (level, out))


@test("repository operations append well-formed history records")
def t_history_records(r):
    # History logging is enabled by the presence of CVSROOT/history (a full
    # cvs init creates it; init -n does not, so create it the way an admin
    # enabling logging would).  checkout, commit and tag must each append
    # records, and every record must parse.
    hist = os.path.join(r.repo, "CVSROOT", "history")
    write(hist, "")
    files = dict(("f%02d.txt" % i, "content %d\n" % i) for i in range(12))
    r.import_tree("m", files)
    n0 = len(read(hist).splitlines())

    wc = r.checkout("m")
    n1 = len(read(hist).splitlines())
    check(n1 > n0, "checkout appended no history record (%d -> %d)" % (n0, n1))

    write(os.path.join(wc, "f00.txt"), "changed\n")
    r.cvs(["commit", "-m", "change"], cwd=wc)
    n2 = len(read(hist).splitlines())
    check(n2 > n1, "commit appended no history record (%d -> %d)" % (n1, n2))

    r.cvs(["tag", "HT1"], cwd=wc)
    n3 = len(read(hist).splitlines())
    check(n3 > n2, "tag appended no history record (%d -> %d)" % (n2, n3))

    for line in read(hist).splitlines():
        if not line.strip():
            continue
        check(re.match(r"^[A-Za-z][0-9a-f]{8,16}\|[^|]*\|", line) is not None,
              "malformed history record: %r" % line)

    _, out = r.cvs(["history", "-e", "-a"], cwd=wc)
    check("f00.txt" in out or "m" in out,
          "cvs history reports nothing for the recorded operations:\n" + out)


@test("an unwritable history file warns and the command still succeeds")
def t_history_unwritable(r):
    # history_write warns and continues when CVSROOT/history cannot be
    # opened or written; the old per-record code aborted.  Pin the new
    # semantics: a read-only history file costs one warning, not the
    # checkout.
    import stat
    r.import_tree("m", {"a.txt": "one" + chr(10)})
    hist = os.path.join(r.repo, "CVSROOT", "history")
    if not os.path.isfile(hist):
        write(hist, "")
    os.chmod(hist, stat.S_IREAD)
    try:
        rc, out = r.cvs(["checkout", "m"], expect_ok=False)
    finally:
        os.chmod(hist, stat.S_IREAD | stat.S_IWRITE)
    check_eq(rc, 0, "checkout failed with an unwritable history file:" + chr(10) + out)
    check("cannot write to history file" in out,
          "no warning about the history file")

@test("tag, rtag and update -r work with a read-only CVSROOT/val-tags and do not write it")
def t_val_tags_not_written(r):
    import stat
    r.import_tree("m", {"a.txt": "one" + chr(10)})
    wc = r.checkout("m")
    vt = os.path.join(r.repo, "CVSROOT", "val-tags")
    if os.path.isfile(vt):
        os.chmod(vt, stat.S_IREAD | stat.S_IWRITE)
    write(vt, "LEGACY y\n")
    os.chmod(vt, stat.S_IREAD)
    try:
        tag_result = r.cvs(["tag", "T1"], cwd=wc, expect_ok=False)
        rtag_result = r.cvs(["rtag", "R1", "m"], expect_ok=False)
        write(os.path.join(wc, "a.txt"), "one\ntwo\n")
        r.cvs(["commit", "-m", "second"], cwd=wc)
        update_result = r.cvs(["update", "-r", "T1"], cwd=wc, expect_ok=False)
    finally:
        os.chmod(vt, stat.S_IREAD | stat.S_IWRITE)

    for cmd, (rc, out) in (("tag", tag_result), ("rtag", rtag_result),
                           ("update", update_result)):
        check_eq(rc, 0, "%s failed with a read-only val-tags file:\n%s" % (cmd, out))
        check("val-tags" not in out, "%s mentioned val-tags:\n%s" % (cmd, out))
    check_eq(read(vt), "LEGACY y\n", "val-tags content")
    check_eq(read(os.path.join(wc, "a.txt")), "one" + chr(10), "content at T1")
    _, out = r.cvs(["status", "a.txt"], cwd=wc)
    check(re.search(r"Sticky Tag:\s+T1 \(revision: 1\.1\.1\.1\)", out) is not None
          and "Status: Up-to-date" in out,
          "a.txt is not up to date at T1 after update -r T1:\n" + out)

    _, out = r.cvs(["log", "a.txt"], cwd=wc)
    for tag in ("T1", "R1"):
        m = re.search(r"^\t%s:\s*(\S+)$" % tag, out, re.M)
        check(m is not None, "%s missing from symbolic names:\n%s" % (tag, out))

@test("a modules line ending in a separator parses (line2argv bounds)")
def t_modules_trailing_separator(r):
    # line2argv is what parses CVSROOT/modules (modules.cpp).  Its old
    # separator skip tested strchr(sepchars, *p), which matches the NUL
    # terminator, so a line whose last token is followed by a trailing
    # space walked past the end of the buffer.  Drive exactly that class
    # through a real modules file and check the alias resolves.
    r.import_tree("m", {"a.txt": "one" + chr(10)})
    # The runtime modules file is the checked-out copy inside the
    # repository; write it directly (CVSROOT checkout is ACL-gated).
    import stat
    mods = os.path.join(r.repo, "CVSROOT", "modules")
    os.chmod(mods, stat.S_IREAD | stat.S_IWRITE)  # cvs init leaves it read-only
    with open(mods, "a", newline=chr(10)) as f:
        f.write("ali -a m " + chr(10))
    wcroot = os.path.join(r.root, "wcali")
    os.makedirs(wcroot)
    rc, out = r.cvs(["checkout", "ali"], cwd=wcroot, expect_ok=False)
    check_eq(rc, 0, "checkout through the alias failed:" + chr(10) + out)
    check(os.path.isfile(os.path.join(wcroot, "m", "a.txt")),
          "alias checkout did not produce m/a.txt")

@test("a second checkout of the same module matches the first")
def t_second_checkout(r):
    r.import_tree("m", {"a.txt": "one\n", "sub/b.txt": "two\n"})
    wc1 = r.checkout("m")
    write(os.path.join(wc1, "a.txt"), "one\nedited\n")
    r.cvs(["commit", "-m", "edit"], cwd=wc1)

    wc2root = os.path.join(r.root, "wc2")
    os.makedirs(wc2root)
    r.cvs(["checkout", "m"], cwd=wc2root)
    for rel in ("a.txt", os.path.join("sub", "b.txt")):
        a = read(os.path.join(wc1, rel))
        b = read(os.path.join(wc2root, "m", rel))
        check_eq(b, a, "second checkout differs for " + rel)


# --------------------------------------------------------------------------- driver

@test("small -kB binary second revision checks out byte for byte")
def t_binary_small_second_commit(r):
    # Same shape as t_binary_second_commit, but a small payload.  Binary
    # content used to pass through the codepage encoder, which guessed an
    # encoding from the bytes; a wrong guess and a failed iconv wrote the
    # working file out empty, and only payloads the guesser left alone
    # (like the 1541-byte one above) survived.  Several sizes, so a lucky
    # guess on one of them cannot hide a regression.
    payload1 = bytes(range(256))
    imp = os.path.join(r.root, "impbin")
    os.makedirs(imp)
    with open(os.path.join(imp, "b.dat"), "wb") as f:
        f.write(payload1)
    r.cvs(["import", "-m", "bin", "-kb", "mb", "VENDOR", "REL0"], cwd=imp)
    wc = r.checkout("mb")
    # GuessEncoding keys on the leading bytes and on length parity, so the
    # cases vary both: no BOM at even and odd lengths, the UCS-2LE and
    # UCS-2BE guesses, a UTF-8 BOM, and the odd 1541-byte shape that used
    # to dodge the defect - each takes its own branch.
    base = bytes(range(256)) * 7
    cases = ((100, bytes()), (301, bytes()), (768, bytes([255, 254])),
             (1200, bytes([254, 255])), (1401, bytes([239, 187, 191])),
             (1541, bytes([255, 254])))
    for n, (size, prefix) in enumerate(cases):
        payload = (prefix + base)[:size]
        with open(os.path.join(wc, "b.dat"), "wb") as f:
            f.write(payload)
        r.cvs(["commit", "-m", "rev %d" % n], cwd=wc)
        fresh = os.path.join(r.root, "fresh%d" % n)
        os.makedirs(fresh)
        r.cvs(["checkout", "mb"], cwd=fresh)
        got = open(os.path.join(fresh, "mb", "b.dat"), "rb").read()
        check_eq(len(got), size,
                 "%d-byte binary revision came back as %d bytes" % (size, len(got)))
        check(got == payload, "%d-byte binary revision content differs" % size)

@test("an import -kB that cannot store its blob leaves no ,v behind")
def t_import_kB_blob_failure(r):
    # A plain file where the blob store directory belongs makes every blob
    # write fail, for root and on Windows too.  A truncated ,v left by the
    # failed import made every later import and checkout of the module abort.
    imp = os.path.join(r.root, "impfail")
    os.makedirs(imp)
    payload = bytes(range(256))
    with open(os.path.join(imp, "b.dat"), "wb") as f:
        f.write(payload)
    blobs = os.path.join(r.repo, "blobs")
    write(blobs, "")
    rc, out = r.cvs(["import", "-kB", "-m", "i", "mf", "VENDOR", "REL0"], cwd=imp,
                    expect_ok=False)
    os.remove(blobs)
    check(rc != 0, "import -kB with no usable blob store exited 0:" + chr(10) + out)
    check(not os.path.exists(os.path.join(r.repo, "mf", "b.dat,v")),
          "failed import -kB left b.dat,v behind")

    r.cvs(["import", "-kB", "-m", "i", "mf", "VENDOR", "REL1"], cwd=imp)
    wc = r.checkout("mf")
    check_eq(open(os.path.join(wc, "b.dat"), "rb").read(), payload,
             "re-imported b.dat content")

@test("a -kB checkout fails with an error when the blob is missing, empty or cut")
def t_blob_pull_failure_reported(r):
    payload = b"".join(hashlib.sha256(struct.pack("<I", i)).digest() for i in range(2048))
    imp = os.path.join(r.root, "imppull")
    os.makedirs(imp)
    with open(os.path.join(imp, "b.dat"), "wb") as f:
        f.write(payload)
    r.cvs(["import", "-kB", "-m", "i", "mp", "VENDOR", "REL0"], cwd=imp)

    blobs = os.path.join(r.repo, "blobs")
    files = [os.path.join(d, n) for d, _, names in os.walk(blobs) for n in names
             if os.path.isfile(os.path.join(d, n))]
    if not check_eq(len(files), 1, "blob files after the import"):
        return
    blob = files[0]
    with open(blob, "rb") as f:
        good = f.read()

    def co(name, expect_ok):
        wc = os.path.join(r.root, name)
        os.makedirs(wc)
        rc, out = r.cvs(["checkout", "mp"], cwd=wc, expect_ok=expect_ok)
        return rc, out, os.path.join(wc, "mp", "b.dat")

    rc, out, path = co("ok0", True)
    with open(path, "rb") as f:
        check(f.read() == payload, "initial checkout of b.dat differs from the payload")

    def put(data):
        import stat
        if os.path.exists(blob):
            os.chmod(blob, stat.S_IREAD | stat.S_IWRITE)
        if data is None:
            os.remove(blob)
        else:
            with open(blob, "wb") as f:
                f.write(data)

    for name, data in (("missing", None), ("empty", bytes()),
                       ("header", good[:4]), ("half", good[:len(good) // 2])):
        put(data)
        rc, out, path = co("bad_" + name, False)
        check_eq(rc, 1, "status of a checkout with a " + name + " blob (output:" + chr(10) + out + ")")
        check(re.search(r"received .* signal", out) is None, "the checkout with a " + name + " blob was stopped by a signal:" + chr(10) + out)
        check("cannot read blob " + os.path.basename(blob) in out, "no blob error with the hash for a " + name + " blob:" + chr(10) + out)
        check("internal error" not in out, "internal error in the output for a " + name + " blob:" + chr(10) + out)
        check(not os.path.exists(path), "checkout with a " + name + " blob made b.dat")

    put(good)
    rc, out, path = co("ok1", True)
    with open(path, "rb") as f:
        check(f.read() == payload, "checkout of b.dat after restoring the blob differs from the payload")

@test("an update of a locally modified -kB file fails and keeps the local file when the new blob is missing")
def t_blob_pull_failure_in_merge(r):
    import stat

    payload = b"".join(hashlib.sha256(struct.pack("<I", i)).digest() for i in range(2048))
    imp = os.path.join(r.root, "impmerge")
    os.makedirs(imp)
    with open(os.path.join(imp, "b.dat"), "wb") as f:
        f.write(payload)
    r.cvs(["import", "-kB", "-m", "i", "mm", "VENDOR", "REL0"], cwd=imp)

    def checkout(name):
        root = os.path.join(r.root, name)
        os.makedirs(root)
        r.cvs(["checkout", "mm"], cwd=root)
        return os.path.join(root, "mm")

    wc1 = checkout("wc1")
    wc2 = checkout("wc2")
    blobs = os.path.join(r.repo, "blobs")

    def blob_files():
        return {os.path.join(d, n) for d, _, names in os.walk(blobs) for n in names
                if os.path.isfile(os.path.join(d, n))}

    before = blob_files()
    with open(os.path.join(wc2, "b.dat"), "wb") as f:
        f.write(bytes([payload[0] ^ 1]) + payload[1:])
    r.cvs(["commit", "-m", "second"], cwd=wc2)
    added = blob_files() - before
    if not check_eq(len(added), 1, "new blob files after the commit"):
        return
    blob = added.pop()
    os.chmod(blob, stat.S_IREAD | stat.S_IWRITE)
    os.remove(blob)

    local = payload[:-1] + bytes([payload[-1] ^ 1])
    path = os.path.join(wc1, "b.dat")
    with open(path, "wb") as f:
        f.write(local)
    rc, out = r.cvs(["update"], cwd=wc1, expect_ok=False)
    check_eq(rc, 1, "status of an update with a missing blob (output:" + chr(10) + out + ")")
    check(re.search(r"received .* signal", out) is None, "the update with a missing blob was stopped by a signal:" + chr(10) + out)
    check("cannot read blob" in out, "no blob error during update:" + chr(10) + out)
    check("from repository is now in" not in out, "update reported a failed checkout as successful:" + chr(10) + out)
    with open(path, "rb") as f:
        check(f.read() == local, "failed update changed the local b.dat")

@test("update -j of a -kB file added on a branch fails with status 1 when its blob is missing")
def t_blob_pull_failure_in_join(r):
    import stat

    r.import_tree("m", {"a.txt": "one\n"})
    branch = r.checkout("m")
    r.cvs(["tag", "-b", "B"], cwd=branch)
    r.cvs(["update", "-r", "B"], cwd=branch)
    payload = b"".join(hashlib.sha256(struct.pack("<I", i)).digest() for i in range(2048))
    with open(os.path.join(branch, "b.dat"), "wb") as f:
        f.write(payload)
    r.cvs(["add", "-kB", "b.dat"], cwd=branch)
    blobs = os.path.join(r.repo, "blobs")

    def blob_files():
        return {os.path.join(d, n) for d, _, names in os.walk(blobs) for n in names
                if os.path.isfile(os.path.join(d, n))}

    before = blob_files()
    r.cvs(["commit", "-m", "add b.dat on B"], cwd=branch)
    added = blob_files() - before
    if not check(added, "no new blob files after the branch commit"):
        return
    for blob in added:
        os.chmod(blob, stat.S_IREAD | stat.S_IWRITE)
        os.remove(blob)

    trunk = _join_wc(r, "trunk")
    rc, out = r.cvs(["-f", "update", "-j", "B"], cwd=trunk, expect_ok=False)
    check_eq(rc, 1, "status of update -j B with a missing blob:\n" + out)
    check(re.search(r"received .* signal", out) is None, "update -j B caught a signal:\n" + out)
    check("cannot read blob" in out, "no blob error during update -j B:\n" + out)
    check("could not check out b.dat" in out, "no checkout error for b.dat:\n" + out)
    check("U b.dat" not in out.splitlines(), "update -j B reported success for b.dat:\n" + out)

    path = os.path.join(trunk, "c.dat")
    original = b"trunk" + payload
    with open(path, "wb") as f:
        f.write(original)
    r.cvs(["add", "-kB", "c.dat"], cwd=trunk)
    r.cvs(["commit", "-m", "add c.dat on trunk", "c.dat"], cwd=trunk)
    r.cvs(["tag", "-b", "B", "c.dat"], cwd=trunk)
    r.cvs(["update", "-r", "B", "c.dat"], cwd=branch)
    with open(os.path.join(branch, "c.dat"), "wb") as f:
        f.write(b"branch" + payload)
    before = blob_files()
    r.cvs(["commit", "-m", "change c.dat on B", "c.dat"], cwd=branch)
    added = blob_files() - before
    if not check(added, "no new blob files after changing c.dat on B"):
        return
    for blob in added:
        os.chmod(blob, stat.S_IREAD | stat.S_IWRITE)
        os.remove(blob)

    rc, out = r.cvs(["-f", "update", "-j", "B", "c.dat"], cwd=trunk, expect_ok=False)
    check_eq(rc, 1, "status of update -j B with a missing blob for c.dat:\n" + out)
    check(re.search(r"received .* signal", out) is None, "update -j B caught a signal for c.dat:\n" + out)
    check("cannot read blob" in out, "no blob error during update -j B for c.dat:\n" + out)
    check(re.search(r"could not merge revision .* of c\.dat$", out, re.M) is not None,
          "no merge error for c.dat:\n" + out)
    check("U c.dat" not in out.splitlines(), "update -j B reported success for c.dat:\n" + out)
    with open(path, "rb") as f:
        check(f.read() == original, "failed join changed the trunk c.dat")


@test("add of a removed -kB file fails with status 1 when its blob is missing")
def t_blob_pull_failure_in_resurrection(r):
    import stat

    payload = b"".join(hashlib.sha256(struct.pack("<I", i)).digest() for i in range(2048))
    imp = os.path.join(r.root, "impadd")
    os.makedirs(imp)
    with open(os.path.join(imp, "b.dat"), "wb") as f:
        f.write(payload)
    r.cvs(["import", "-kB", "-m", "i", "m", "VENDOR", "REL0"], cwd=imp)
    wc = r.checkout("m")
    with open(os.path.join(wc, "b.dat"), "wb") as f:
        f.write(bytes([payload[0] ^ 1]) + payload[1:])
    r.cvs(["commit", "-m", "second"], cwd=wc)
    r.cvs(["remove", "-f", "b.dat"], cwd=wc)
    r.cvs(["commit", "-m", "remove b.dat"], cwd=wc)

    blobs = os.path.join(r.repo, "blobs")
    files = [os.path.join(d, n) for d, _, names in os.walk(blobs) for n in names
             if os.path.isfile(os.path.join(d, n))]
    if not check(files, "no blob files after removing b.dat"):
        return
    for blob in files:
        os.chmod(blob, stat.S_IREAD | stat.S_IWRITE)
        os.remove(blob)

    rc, out = r.cvs(["-f", "add", "b.dat"], cwd=wc, expect_ok=False)
    check_eq(rc, 1, "status of add with a missing blob:\n" + out)
    check(re.search(r"received .* signal", out) is None, "add caught a signal:\n" + out)
    check("cannot read blob" in out, "no blob error during add:\n" + out)
    check("could not check out b.dat" in out, "no checkout error for b.dat:\n" + out)
    check("resurrected" not in out, "add reported b.dat as resurrected:\n" + out)


# The blob store lives inside the repository root as <root>/blobs; CVS must
# not treat it as a module directory.  A subdirectory called blobs further
# down (m/blobs here) is an ordinary directory and stays visible.

BLOB_DECOY = "decoy revision kept inside the blob store\n"


@contextlib.contextmanager
def _blob_store_repo(r):
    # Module m with its own blobs/k.txt, plus a hand-built <repo>/blobs: one
    # blob in the fan-out layout and a valid ,v (blobs/ab/decoy.txt,v) whose
    # name and content show up wherever a command descends into the store.
    # For a non-root POSIX user the fan-out directory is unreadable inside
    # the block, so a descent also aborts; the mode is restored on exit so
    # the scratch directory can be removed.
    r.import_tree("m", {"a.txt": "one\n", "blobs/k.txt": "module key\n"})
    r.import_tree("decoysrc", {"decoy.txt": BLOB_DECOY})
    fanout = os.path.join(r.repo, "blobs", "ab", "cd")
    write(os.path.join(fanout, "0123456789abcdef" * 4), "blob\n")
    os.replace(os.path.join(r.repo, "decoysrc", "decoy.txt,v"),
               os.path.join(r.repo, "blobs", "ab", "decoy.txt,v"))
    shutil.rmtree(os.path.join(r.repo, "decoysrc"))
    sealed = os.name != "nt" and os.geteuid() != 0
    if sealed:
        os.chmod(fanout, 0)
    try:
        yield
    finally:
        if sealed:
            os.chmod(fanout, 0o755)


def _blob_session(r, requests):
    # server_session after the Root / Valid-responses / UseUnchanged
    # preamble.  Returns the exit status and stdout followed by stderr.
    rc, out, err = server_session(r, ["Root " + r.repo.replace(os.sep, "/"),
                                      "Valid-responses " + VALID_RESPONSES,
                                      "UseUnchanged"] + requests)
    out += err
    if VERBOSE:
        print("      " + out.rstrip().replace("\n", "\n      "))
    return rc, out


def _plant_wc_dir(wcroot, rel, repos):
    # A working directory (rel, "/"-separated, below wcroot) whose
    # CVS/Repository holds repos, registered in its parent's Entries.  Its
    # parent must already be a working directory.
    parts = rel.split("/")
    adm = os.path.join(wcroot, *parts + ["CVS"])
    write(os.path.join(adm, "Root"), read(os.path.join(wcroot, "CVS", "Root")))
    write(os.path.join(adm, "Repository"), repos + "\n")
    write(os.path.join(adm, "Entries"), "")
    with open(os.path.join(wcroot, *parts[:-1] + ["CVS", "Entries"]), "a", newline="\n") as f:
        f.write("D/%s////\n" % parts[-1])


def _plant_blobs_wc_dir(wcroot, rel="blobs"):
    # A store directory in a root working copy, the way a checkout of "."
    # made before the store was hidden left it.
    _plant_wc_dir(wcroot, rel, rel)


def _decoys_in(top):
    return [os.path.join(d, f) for d, _, fs in os.walk(top) for f in fs if f == "decoy.txt"]


@test("the root blob store is invisible to recursion, locally and over the server protocol")
def t_blob_store_not_recursed(r):
    root = r.repo.replace(os.sep, "/")

    def not_listed(what, out):
        # The skip warning would mean the store was listed and only then dropped.
        check("reserved for the blob store" not in out,
              "%s listed the blob store before skipping it:\n%s" % (what, out))

    with _blob_store_repo(r):
        wcroot = os.path.join(r.root, "wcroot")
        os.makedirs(wcroot)
        rc, out = r.cvs(["checkout", "."], cwd=wcroot, expect_ok=False)
        check_eq(rc, 0, "checkout . exit status (output:\n%s)" % out)
        not_listed("checkout .", out)
        check(not os.path.exists(os.path.join(wcroot, "blobs")),
              "checkout . created blobs/ in the working copy:\n" + out)
        check(os.path.isfile(os.path.join(wcroot, "m", "blobs", "k.txt")),
              "checkout . lost the module's own m/blobs/k.txt:\n" + out)

        rc, out = r.cvs(["update", "-d"], cwd=wcroot, expect_ok=False)
        check_eq(rc, 0, "update -d exit status (output:\n%s)" % out)
        not_listed("update -d", out)
        check(not os.path.exists(os.path.join(wcroot, "blobs")),
              "update -d created blobs/ in the working copy:\n" + out)

        rc, out = r.cvs(["export", "-r", "HEAD", "-d", "exp", "."], cwd=r.root,
                        expect_ok=False)
        exp = os.path.join(r.root, "exp")
        check_eq(rc, 0, "export . exit status (output:\n%s)" % out)
        not_listed("export .", out)
        check(not os.path.exists(os.path.join(exp, "blobs")),
              "export . wrote a blobs/ directory:\n" + out)
        check(os.path.isfile(os.path.join(exp, "m", "blobs", "k.txt")),
              "export . lost m/blobs/k.txt:\n" + out)

        rc, out = r.cvs(["rlog", "."], cwd=r.root, expect_ok=False)
        check_eq(rc, 0, "rlog . exit status (output:\n%s)" % out)
        not_listed("rlog .", out)
        check("blobs/ab" not in out and "decoy" not in out,
              "rlog . reported files inside the blob store:\n" + out)
        check("m/blobs/k.txt,v" in out, "rlog . lost m/blobs/k.txt,v:\n" + out)

        rc, out = r.cvs(["ls"], cwd=r.root, expect_ok=False)
        not_listed("ls", out)
        listed = out.split("\n")
        check(rc == 0 and "m" in listed and "blobs" not in listed,
              "ls must list m and not the blob store (rc=%d):\n%s" % (rc, out))
        rc, out = r.cvs(["ls", "m"], cwd=r.root, expect_ok=False)
        check(rc == 0 and "blobs" in out.split("\n"),
              "ls m no longer lists the module's own blobs (rc=%d):\n%s" % (rc, out))

        rc, out = _blob_session(r, ["Argument .", "Directory .", root, "co",
                                   "Argument .", "rlog", "rls"])
        lines = out.split("\n")
        check_eq(rc, 0, "server exit status (output:\n%s)" % out)
        not_listed("the server session", out)
        check_eq(len([l for l in lines if l == "ok"]), 3,
                 "one ok per command (co, rlog, rls):\n" + out)
        check(not any(l.startswith("error") for l in lines),
              "server reported an error:\n" + out)
        check("blobs/ab" not in out and "decoy" not in out,
              "the server descended into the blob store:\n" + out)
        check("m/blobs/k.txt" in out, "the server lost m/blobs/k.txt:\n" + out)
        check("M m" in lines and "M blobs" not in lines,
              "rls must list m and not the blob store:\n" + out)


@test("module names inside the root blob store are not found, locally and over the server protocol")
def t_blob_store_not_a_module(r):
    import stat
    root = r.repo.replace(os.sep, "/")
    with _blob_store_repo(r):
        mods = os.path.join(r.repo, "CVSROOT", "modules")
        os.chmod(mods, stat.S_IREAD | stat.S_IWRITE)  # cvs init leaves it read-only
        with open(mods, "a", newline="\n") as f:
            f.write("bal -a blobs\n")
        cases = [(["checkout", n], n) for n in
                 ("blobs", "blobs/", "blobs/ab", "./blobs", "CVSROOT/../blobs",
                  "blobs/ab/decoy.txt")]
        cases += [(["rlog", "blobs"], "blobs"), (["ls", "blobs"], "blobs"),
                  (["checkout", "bal"], "blobs")]
        for i, (args, name) in enumerate(cases):
            wc = os.path.join(r.root, "wcmod%d" % i)
            os.makedirs(wc)
            rc, out = r.cvs(args, cwd=wc, expect_ok=False)
            what = " ".join(args)
            check(rc != 0, "%s exited 0:\n%s" % (what, out))
            check("cannot find module `%s' - ignored" % name in out,
                  "%s did not report an unknown module %s:\n%s" % (what, name, out))
            check(os.listdir(wc) == [],
                  "%s created %s:\n%s" % (what, os.listdir(wc), out))
            check(BLOB_DECOY.strip() not in out and "RCS file" not in out,
                  "%s reached the blob store:\n%s" % (what, out))

        wc = os.path.join(r.root, "wcmodctl")
        os.makedirs(wc)
        rc, out = r.cvs(["checkout", "m/blobs"], cwd=wc, expect_ok=False)
        check(rc == 0 and os.path.isfile(os.path.join(wc, "m", "blobs", "k.txt")),
              "checkout m/blobs no longer works (rc=%d):\n%s" % (rc, out))

        rc, out = _blob_session(r, ["Argument blobs", "Directory .", root, "co",
                                   "Argument blobs/ab", "rlog"])
        lines = out.split("\n")
        check_eq(out.count("cannot find module"), 2,
                 "co blobs and rlog blobs/ab must both be unknown modules:\n" + out)
        check_eq(len([l for l in lines if l.startswith("error")]), 2,
                 "one error per command (co, rlog):\n" + out)
        check("decoy" not in out, "the server reached the blob store:\n" + out)


@test("a Directory request inside the root blob store is a protocol error")
def t_blob_store_directory_refused(r):
    root = r.repo.replace(os.sep, "/")
    with _blob_store_repo(r):
        for i, (local, remote) in enumerate((
                ("blobs", root + "/blobs"),
                ("blobs/ab", root + "/blobs/ab"),
                ("x", root + "/m/../blobs"),
                ("x", root + "/./blobs/"))):
            rc, out = _blob_session(r, ["Directory " + local, remote, "noop"])
            check("reserved for the blob store" in out,
                  "Directory %s was not refused:\n%s" % (remote, out))
            check("ok" not in out.split("\n"),
                  "noop after Directory %s answered ok:\n%s" % (remote, out))
            check(rc not in (0, None),
                  "server exit status %r after Directory %s" % (rc, remote))

        rc, out = _blob_session(r, ["Directory m/blobs", root + "/m/blobs", "noop"])
        check(rc == 0 and "ok" in out.split("\n"),
              "Directory m/blobs was refused (rc=%r):\n%s" % (rc, out))


@test("an explicitly named root blob store directory or file is skipped with a warning")
def t_blob_store_named_skipped(r):
    import stat
    root = r.repo.replace(os.sep, "/")
    warning = "is reserved for the blob store)"
    with _blob_store_repo(r):
        wcroot = os.path.join(r.root, "wcroot")
        os.makedirs(wcroot)
        r.cvs(["checkout", "."], cwd=wcroot, expect_ok=False)

        rc, out = r.cvs(["update", "-d", "blobs"], cwd=wcroot, expect_ok=False)
        check("ignoring blobs (" in out and warning in out,
              "update -d blobs gave no blob store warning:\n" + out)
        check(not os.path.exists(os.path.join(wcroot, "blobs")),
              "update -d blobs created blobs/ in the working copy:\n" + out)

        mods = os.path.join(r.repo, "CVSROOT", "modules")
        os.chmod(mods, stat.S_IREAD | stat.S_IWRITE)  # cvs init leaves it read-only
        with open(mods, "a", newline="\n") as f:
            f.write("bref blobs\nall .\n")
        wc = os.path.join(r.root, "wcbref")
        os.makedirs(wc)
        rc, out = r.cvs(["checkout", "bref"], cwd=wc, expect_ok=False)
        check(warning in out, "checkout of a module entry naming blobs gave no warning:\n" + out)
        check(not _decoys_in(wc), "checkout bref fetched %s:\n%s" % (_decoys_in(wc), out))

        _plant_blobs_wc_dir(wcroot)
        rc, out = r.cvs(["update", "-d"], cwd=wcroot, expect_ok=False)
        check_eq(rc, 0, "update -d with a blobs/ in the working copy (output:\n%s)" % out)
        check("ignoring blobs (" in out and warning in out,
              "update -d did not skip the working copy's blobs/:\n" + out)
        check(not _decoys_in(wcroot), "update -d fetched %s:\n%s" % (_decoys_in(wcroot), out))

        # File arguments: these reach their directory without the directory walk.
        _plant_blobs_wc_dir(wcroot, "blobs/ab")
        wcab = os.path.join(wcroot, "blobs", "ab")
        store = os.path.join(r.repo, "blobs")

        def store_listing():
            return sorted(os.path.relpath(os.path.join(d, n), store)
                          for d, ds, fs in os.walk(store) for n in ds + fs)

        before = store_listing()
        with open(os.path.join(wcab, "x.bin"), "wb") as f:
            f.write(bytes(range(256)))
        r.cvs(["add", "-kB", "blobs/ab/x.bin"], cwd=wcroot, expect_ok=False)
        rc, out = r.cvs(["commit", "-m", "kb", "blobs/ab/x.bin"], cwd=wcroot, expect_ok=False)
        check("ignoring blobs/ab (" in out and warning in out,
              "commit blobs/ab/x.bin gave no blob store warning:\n" + out)
        check(not os.path.exists(os.path.join(store, "ab", "x.bin,v")),
              "commit blobs/ab/x.bin wrote x.bin,v into the blob store:\n" + out)
        check_eq(store_listing(), before, "the blob store's contents after commit blobs/ab/x.bin")

        rc, out = r.cvs(["update", "blobs/ab/decoy.txt"], cwd=wcroot, expect_ok=False)
        check(warning in out, "update blobs/ab/decoy.txt gave no blob store warning:\n" + out)
        check(not _decoys_in(wcab), "update blobs/ab/decoy.txt fetched the decoy:\n" + out)
        rc, out = r.cvs(["update", "decoy.txt"], cwd=wcab, expect_ok=False)
        check(warning in out, "update decoy.txt inside blobs/ab gave no blob store warning:\n" + out)
        check(not _decoys_in(wcab), "update decoy.txt inside blobs/ab fetched the decoy:\n" + out)

        wc = os.path.join(r.root, "wcall")
        os.makedirs(wc)
        rc, out = r.cvs(["checkout", "all/blobs/ab/decoy.txt"], cwd=wc, expect_ok=False)
        check(warning in out, "checkout all/blobs/ab/decoy.txt gave no blob store warning:\n" + out)
        check(not _decoys_in(wc), "checkout all/blobs/ab/decoy.txt fetched the decoy:\n" + out)
        rc, out = r.cvs(["rlog", "all/blobs/ab/decoy.txt"], cwd=wc, expect_ok=False)
        check(warning in out, "rlog all/blobs/ab/decoy.txt gave no blob store warning:\n" + out)
        check("decoy.txt,v" not in out, "rlog all/blobs/ab/decoy.txt logged the decoy:\n" + out)

        rc, out = _blob_session(r, ["Argument -d", "Argument blobs", "Directory .", root,
                                   "update",
                                   "Argument all/blobs/ab/decoy.txt", "Argument m/a.txt",
                                   "co"])
        lines = [l for l in out.split("\n") if l]
        check_eq(rc, 0, "server exit status (output:\n%s)" % out)
        check(any(l.startswith("E ") and "ignoring blobs (" in l and warning in l
                  for l in lines),
              "server update -d blobs gave no blob store warning:\n" + out)
        check(any(l.startswith("E ") and "ignoring all/blobs/ab (" in l and warning in l
                  for l in lines),
              "server co all/blobs/ab/decoy.txt gave no blob store warning:\n" + out)
        check("decoy" not in out, "the server reached the blob store:\n" + out)
        check("m/a.txt" in out and "one" in lines,
              "server co dropped m/a.txt next to the skipped argument:\n" + out)
        check_eq(len([l for l in lines if l == "ok"]), 2, "one ok per command (update, co):\n" + out)
        check(lines[-1:] == ["ok"], "the server session did not end in ok:\n" + out)


@test("a client skips an existing root blob store directory in its working copy")
def t_blob_store_wc_dir_client(r):
    # The client must skip the directory itself: the server refuses a
    # Directory request for the store with a fatal protocol error.  Same
    # PserverShim session as t_unicode_text_line_endings.
    with _blob_store_repo(r):
        shim = PserverShim(r.repo.replace(os.sep, "/"))
        wcroot = os.path.join(r.root, "pswc-blobs")
        os.makedirs(wcroot)
        try:
            # -l: only the top directory, so this step never reaches the store.
            rc, out = run(["-d", shim.root(), "checkout", "-l", "."], cwd=wcroot,
                          expect_ok=False)
            if not check_eq(rc, 0, "checkout -l . over :pserver: failed:\n" + out):
                return
            _plant_blobs_wc_dir(wcroot)
            rc, out = run(["update", "-d"], cwd=wcroot, expect_ok=False)
        finally:
            # The root's password was saved; remove it.
            run(["-d", shim.root(), "logout"], cwd=wcroot, expect_ok=False)
            shim.close()
        check_eq(rc, 0, "update -d over :pserver: exit status (output:\n%s)" % out)
        check("ignoring blobs (" in out and "is reserved for the blob store)" in out,
              "the client did not skip the working copy's blobs/:\n" + out)
        check("protocol error" not in out,
              "the client sent the blob store to the server:\n" + out)
        check(not _decoys_in(wcroot), "update -d fetched %s:\n%s" % (_decoys_in(wcroot), out))
        check(os.path.isfile(os.path.join(wcroot, "m", "blobs", "k.txt")),
              "update -d over :pserver: did not bring in m/blobs/k.txt:\n" + out)


def _root_mapped_repo(r):
    # Module proj with subdirectories, plus a second top-level module: a walk
    # of the root under a working directory creates proj, other and CVSROOT.
    r.import_tree("proj", {"top.txt": "top\n", "a/a.txt": "a\n",
                           "content.hq/f.txt": "f\n", "z/z.txt": "z\n"})
    r.import_tree("other", {"o.txt": "o\n"})


@contextlib.contextmanager
def _pserver_root(r):
    # A PserverShim for r.repo; yields its :pserver: root.
    shim = PserverShim(r.repo.replace(os.sep, "/"))
    try:
        yield shim.root()
    finally:
        # The root's password was saved; remove it.
        run(["-d", shim.root(), "logout"], cwd=r.root, expect_ok=False)
        shim.close()


def _append_cvsroot(r, name, text):
    # Append to the runtime copy of an administrative file; cvs init leaves
    # it read-only.  Returns the previous content.
    import stat
    path = os.path.join(r.repo, "CVSROOT", name)
    old = read(path) if os.path.exists(path) else ""
    if os.path.exists(path):
        os.chmod(path, stat.S_IREAD | stat.S_IWRITE)
    write(path, old + "\n" + text)
    return old


def _root_mapped_msg(d):
    return ("ignoring %s (its CVS/Repository maps it to the repository root; "
            "fix %s/CVS/Repository)" % (d, d))


def _root_walk_in(path):
    # Top-level repository directories a root walk created under path.
    return sorted(set(os.listdir(path)) & {"CVSROOT", "other", "proj"})


def _tagged_in(r, module, tag):
    # The ,v files under <repo>/module whose symbols carry tag.
    top = os.path.join(r.repo, module)
    return sorted(os.path.relpath(os.path.join(d, f), top) for d, _, fs in os.walk(top)
                  for f in fs if f.endswith(",v") and "\t%s:" % tag in read(os.path.join(d, f)))


def _commit_new_file(r, rel):
    # Commit proj/<rel> from a local working copy of its own.
    wc = os.path.join(r.wc, "proj")
    if not os.path.isdir(wc):
        r.checkout("proj")
    d, name = os.path.split(os.path.join(wc, *rel.split("/")))
    write(os.path.join(d, name), "new\n")
    r.cvs(["add", name], cwd=d)
    r.cvs(["commit", "-m", "new " + rel], cwd=d)


@test("update, diff, status and tag refuse a nested working directory mapped to the repository root")
def t_root_mapped_wc_dir_refused(r):
    # A directory inside a working copy whose CVS/Repository names the
    # root made every update walk the whole repository under it.
    # The server judges the directories a real client sends, so the
    # commands go through PserverShim.
    _root_mapped_repo(r)
    rootpath = r.repo.replace(os.sep, "/")
    summary1 = ("skipped 1 directory mapped to the repository root; "
                "fix CVS/Repository in the directory named above")
    summary2 = ("skipped 2 directories mapped to the repository root; "
                "fix CVS/Repository in the directories named above")

    def refused(what, args, cwd, skipped, summary=None):
        rc, out = run(args, cwd=cwd, expect_ok=False)
        check(rc != 0, "%s exited 0:\n%s" % (what, out))
        for d in skipped:
            check(_root_mapped_msg(d) in out, "%s did not skip %s:\n%s" % (what, d, out))
        if summary:
            check(out.rstrip("\n").split("\n")[-1].endswith(summary),
                  "%s did not end with %r:\n%s" % (what, summary, out))
        return out

    with _pserver_root(r) as root:
        top = os.path.join(r.root, "wcbroken")
        os.makedirs(top)
        run(["-d", root, "checkout", "proj"], cwd=top)
        wc = os.path.join(top, "proj")
        x = os.path.join(wc, "content.hq", "x")
        _plant_wc_dir(wc, "content.hq/x", ".")
        # z is walked after content.hq/x.
        _commit_new_file(r, "z/new.txt")

        out = refused("update -d from the top", ["update", "-d"], wc, ["content.hq/x"], summary1)
        check_eq(_root_walk_in(x), [], "root walk under content.hq/x after update -d")
        check(os.path.isfile(os.path.join(wc, "z", "new.txt")),
              "update -d stopped at the skipped directory, z/new.txt missing:\n" + out)

        _plant_wc_dir(wc, "a/y", rootpath)
        refused("update -d with a second, absolute root", ["update", "-d"], wc,
                ["content.hq/x", "a/y"], summary2)
        check_eq(_root_walk_in(os.path.join(wc, "a", "y")), [],
                 "root walk under a/y after update -d")
        refused("update -d from content.hq", ["update", "-d"],
                os.path.join(wc, "content.hq"), ["x"], summary1)
        check_eq(_root_walk_in(x), [], "root walk under content.hq/x after update -d in content.hq")

        # Clean trees: diff and status must not drop the error.
        refused("diff", ["diff"], wc, ["content.hq/x", "a/y"], summary2)
        refused("status", ["status"], wc, ["content.hq/x", "a/y"], summary2)

        out = refused("tag", ["tag", "T1"], wc, ["content.hq/x"])
        check("correct the above errors first!" in out, "tag did not abort:\n" + out)
        check_eq(_tagged_in(r, "proj", "T1"), [],
                 "files tagged T1 on a tree with a root-mapped directory")

        # checkout -d x . run inside a working copy leaves the same layout.
        top = os.path.join(r.root, "wcnested")
        os.makedirs(top)
        run(["-d", root, "checkout", "-l", "proj"], cwd=top)
        wc = os.path.join(top, "proj")
        run(["-d", root, "checkout", "-l", "-d", "x", "."], cwd=wc)
        refused("update -d around checkout -d x .", ["update", "-d"], wc, ["x"], summary1)
        check_eq(_root_walk_in(os.path.join(wc, "x")), [],
                 "root walk under x after update -d around checkout -d x .")


@test("a nested directory mapped to the root through modules2, or under an unreadable root, is refused")
def t_root_mapped_wc_dir_refused_config(r):
    # Same PserverShim sessions as t_root_mapped_wc_dir_refused.  The
    # modules2 alias reaches the root only after mapping.  A root the user
    # cannot read must not turn the refusal into a silent skip, nor let
    # tag's preflight pass.
    import getpass
    _root_mapped_repo(r)
    _append_cvsroot(r, "modules2", "[root_alias]\n/ = .\n")

    def refused(what, wc):
        for args in (["update", "-d"], ["tag", "T1"]):
            rc, out = run(args, cwd=wc, expect_ok=False)
            cmd = "%s (%s)" % (" ".join(args), what)
            check(rc != 0, "%s exited 0:\n%s" % (cmd, out))
            check(_root_mapped_msg("content.hq/x") in out,
                  "%s did not skip content.hq/x:\n%s" % (cmd, out))
        check("correct the above errors first!" in out, "tag (%s) did not abort:\n%s" % (what, out))
        check_eq(_tagged_in(r, "proj", "T1"), [], "files tagged T1 (%s)" % what)
        check_eq(_root_walk_in(os.path.join(wc, "content.hq", "x")), [],
                 "root walk under content.hq/x (%s)" % what)

    with _pserver_root(r) as root:
        wcs = []
        for repos in ("root_alias", "."):
            top = os.path.join(r.root, "wc%d" % len(wcs))
            os.makedirs(top)
            run(["-d", root, "checkout", "proj"], cwd=top)
            wcs.append(os.path.join(top, "proj"))
            _plant_wc_dir(wcs[-1], "content.hq/x", repos)

        refused("modules2 alias", wcs[0])

        write(os.path.join(r.repo, "CVSROOT", "admin"), getpass.getuser() + "\n")
        r.cvs(["rchacl", "-a", "none", "."], cwd=r.root)
        r.cvs(["rchacl", "-a", "all", "proj"], cwd=r.root)
        refused("root ACL none", wcs[1])


@test("the server skips a Directory mapped to the repository root below a module directory")
def t_root_mapped_directory_protocol(r):
    # The request stream of an update from a module working copy holding x,
    # with each spelling of the root that reaches the server unchanged.
    _root_mapped_repo(r)
    root = r.repo.replace(os.sep, "/")
    for repos in (root, root + "/", root + "/.", root + "/proj/.."):
        rc, out = _blob_session(r, ["Directory .", root + "/proj", "version",
                                    "Directory x", repos,
                                    "Directory .", root + "/proj",
                                    "Argument -d", "update", "version"])
        lines = out.split("\n")
        check(any(l.startswith("E ") and _root_mapped_msg("x") in l for l in lines),
              "Directory x -> %s was not skipped:\n%s" % (repos, out))
        # The trailing version must not inherit the update's skip count.
        check_eq([l.rstrip() for l in lines if l == "ok" or l.startswith("error")],
                 ["ok", "error", "ok"], "results of version, update and version with "
                 "Directory x -> %s (output:\n%s)" % (repos, out))
        walked = [l for l in lines if re.search(r"(^| )x/(CVSROOT|other|proj)\b", l)]
        check_eq(walked, [], "responses under x for Directory x -> %s" % repos)
        check("MT fname z/z.txt" in lines,
              "update with Directory x -> %s did not walk the rest of proj:\n%s" % (repos, out))


@test("whole-repository checkouts, checkout -d x . and container layouts still update")
def t_root_mapped_wc_dir_kept(r):
    # Layouts that legitimately map a working directory to the root: the
    # parent is the root or Emptydir, or the directory is a top-level
    # argument.  Same PserverShim sessions as t_root_mapped_wc_dir_refused.
    _root_mapped_repo(r)
    _append_cvsroot(r, "modules", "allx -d x .\nally -d y .\nworld2 -d group/x .\n")

    def kept(what, args, cwd, delivered=()):
        rc, out = run(args, cwd=cwd, expect_ok=False)
        check_eq(rc, 0, "%s exit status (output:\n%s)" % (what, out))
        check("maps it to the repository root" not in out,
              "%s skipped a directory:\n%s" % (what, out))
        for f in delivered:
            check(os.path.isfile(os.path.join(cwd, *f.split("/"))),
                  "%s did not deliver %s:\n%s" % (what, f, out))
        return out

    def mk(name):
        d = os.path.join(r.root, name)
        os.makedirs(d)
        return d

    with _pserver_root(r) as root:
        whole, plain, mods, arg, group, tla = (
            mk(n) for n in ("wcwhole", "wcplain", "wcmods", "wcarg", "wcgroup", "wctla"))
        run(["-d", root, "checkout", "."], cwd=whole)
        run(["-d", root, "checkout", "-d", "x", "."], cwd=plain)
        run(["-d", root, "checkout", "allx", "ally"], cwd=mods)
        run(["-d", root, "checkout", "proj"], cwd=arg)
        run(["-d", root, "checkout", "world2"], cwd=group)
        old = _append_cvsroot(r, "config", "TopLevelAdmin=yes\n")
        run(["-d", root, "checkout", "-d", "x", "."], cwd=tla)
        write(os.path.join(r.repo, "CVSROOT", "config"), old)
        _commit_new_file(r, "a/new.txt")

        kept("update -d in a checkout of .", ["update", "-d"], whole, ["proj/a/new.txt"])
        kept("update .. from proj of a checkout of .", ["update", ".."],
             os.path.join(whole, "proj"))

        kept("update -d above checkout -d x .", ["-d", root, "update", "-d"], plain,
             ["x/proj/a/new.txt"])
        kept("update -d x above checkout -d x .", ["-d", root, "update", "-d", "x"], plain)
        kept("update -d inside checkout -d x .", ["update", "-d"], os.path.join(plain, "x"))

        kept("checkout allx ally again", ["-d", root, "checkout", "allx", "ally"], mods,
             ["x/proj/a/new.txt", "y/proj/a/new.txt"])
        # -l: a recursive walk of x/../y descends x/.. without end.
        kept("update -l x x/../y", ["-d", root, "update", "-l", "x", "x/../y"], mods)

        kept("update in a TopLevelAdmin parent of checkout -d x .", ["update"], tla,
             ["x/proj/a/new.txt"])

        kept("update above a -d group/x . module", ["-d", root, "update"], group,
             ["group/x/proj/a/new.txt"])
        kept("update inside group", ["update"], os.path.join(group, "group"))

        # A named directory is walked, and commit sends explicit files only.
        wc = os.path.join(arg, "proj")
        _plant_wc_dir(wc, "content.hq/x", ".")
        write(os.path.join(wc, "top.txt"), "top\nchanged\n")
        out = kept("commit above a root-mapped directory", ["commit", "-m", "c"], wc)
        check("new revision: 1.2" in out, "commit did not write top.txt 1.2:\n" + out)
        kept("update -d naming the root-mapped directory", ["update", "-d", "content.hq/x"],
             wc, ["content.hq/x/proj/a/new.txt"])


# A modules2 translation joined with the rest of the client's path can climb
# out of the root: [root_alias] / = . maps root_alias/../outsider to
# <root>/./../outsider.  outsider is a real module moved beside the root.

OUTSIDER_SECRET = "OUTSIDER-SECRET"


def _outsider_repo(r):
    # _root_mapped_repo plus outsider beside the root, its content and log
    # message carrying OUTSIDER_SECRET, and modules2 aliases to climb through.
    _root_mapped_repo(r)
    imp = os.path.join(r.root, "impoutsider")
    write(os.path.join(imp, "secret.txt"), OUTSIDER_SECRET + " content\n")
    r.cvs(["import", "-m", OUTSIDER_SECRET + " log", "outsider", "VENDOR", "REL0"], cwd=imp)
    os.replace(os.path.join(r.repo, "outsider"), os.path.join(r.root, "outsider"))
    _append_cvsroot(r, "modules2", "[root_alias]\n/ = .\n[deep]\nsub = proj\n"
                                   "[a]\n/ = b\n[b]\n/ = .\n"
                                   "[palias]\n/ = proj\n[part]\na = proj/a\n")


def _outsider_state(r):
    # Every path below outsider with its bytes, None for a directory.
    top = os.path.join(r.root, "outsider")
    state = {}
    for d, ds, fs in os.walk(top):
        for n in ds:
            state[os.path.relpath(os.path.join(d, n), top)] = None
        for n in fs:
            with open(os.path.join(d, n), "rb") as f:
                state[os.path.relpath(os.path.join(d, n), top)] = f.read()
    return state


def _outsider_leaked(out, top):
    # Whether out, or a file below top, carries outsider content.
    if OUTSIDER_SECRET in out:
        return True
    for d, _, fs in os.walk(top):
        for n in fs:
            with open(os.path.join(d, n), "rb") as f:
                if OUTSIDER_SECRET.encode() in f.read():
                    return True
    return False


def _maps_outside_msg(rel):
    # The refusal names the requested path, <root>/rel.
    return "/%s' maps outside the repository root" % rel


@test("a modules2 path climbing out of the root is refused and reads nothing beside it")
def t_modules2_dotdot_read_refused(r):
    # checkout, rlog, rannotate, ls and update -d of a planted directory
    # read outsider; a root alias, a subdirectory key and chained aliases
    # each lead there.  PserverShim as in t_root_mapped_wc_dir_refused,
    # plus one local checkout.
    _outsider_repo(r)
    before = _outsider_state(r)
    rel = "root_alias/../outsider"

    def refused(what, args, cwd, rel=rel):
        os.makedirs(cwd, exist_ok=True)
        rc, out = run(args, cwd=cwd, expect_ok=False)
        check(rc != 0, "%s exited 0:\n%s" % (what, out))
        check(_maps_outside_msg(rel) in out, "%s was not refused:\n%s" % (what, out))
        check(not _outsider_leaked(out, cwd) and "secret.txt" not in out,
              "%s read outsider:\n%s" % (what, out))
        check_eq(_outsider_state(r), before, "outsider after " + what)

    with _pserver_root(r) as root:
        for i, path in enumerate((rel, "deep/sub/../../outsider", "a/../outsider")):
            refused("checkout " + path, ["-d", root, "checkout", path],
                    os.path.join(r.root, "wcco%d" % i), path)
        for cmd in ("rlog", "rannotate", "ls"):
            refused(cmd, ["-d", root, cmd, rel], os.path.join(r.root, "wc" + cmd))

        wcs = []
        for name in ("wcabove", "wcnamed"):
            top = os.path.join(r.root, name)
            os.makedirs(top)
            run(["-d", root, "checkout", "proj"], cwd=top)
            wcs.append(os.path.join(top, "proj"))
            _plant_wc_dir(wcs[-1], "zz", rel)
        # Refused-only: the unfixed server skips zz here as root-mapped.
        refused("update -d above zz", ["update", "-d"], wcs[0])
        refused("update -d zz", ["update", "-d", "zz"], wcs[1])

    refused("local checkout", ["-d", r.repo, "checkout", rel], os.path.join(r.root, "wclocal"))


@test("a modules2 module named ../outsider fails a root walk instead of walking beside the root")
def t_modules2_dotdot_module_name_refused(r):
    # The root listing includes every modules2 name, so a walk of the root
    # descended <root>/..: rlog and ls read outsider, rtag tagged it.
    _outsider_repo(r)
    _append_cvsroot(r, "modules2", "[../outsider]\n/ = proj\n")
    before = _outsider_state(r)
    with _pserver_root(r) as root:
        for args in (["rlog", "."], ["ls", "-R", "."], ["rtag", "T1", "."]):
            what = " ".join(args)
            rc, out = run(["-d", root] + args, cwd=r.wc, expect_ok=False)
            check(rc != 0, "%s exited 0:\n%s" % (what, out))
            check(_maps_outside_msg("..") in out, "%s was not refused:\n%s" % (what, out))
            check(OUTSIDER_SECRET not in out and "secret.txt" not in out,
                  "%s read outsider:\n%s" % (what, out))
            check_eq(_outsider_state(r), before, "outsider after " + what)


@test("commit, add, tag, rtag and import through a modules2 path climbing out of the root write nothing beside it")
def t_modules2_dotdot_write_refused(r):
    # A directory planted in a proj working copy with CVS/Repository
    # root_alias/../outsider; zz is walked after the valid directories.
    _outsider_repo(r)
    before = _outsider_state(r)
    rel = "root_alias/../outsider"

    def refused(what, args, cwd, rel=rel):
        rc, out = run(args, cwd=cwd, expect_ok=False)
        check(rc != 0, "%s exited 0:\n%s" % (what, out))
        check(_maps_outside_msg(rel) in out, "%s was not refused:\n%s" % (what, out))
        check_eq(_outsider_state(r), before, "outsider after " + what)
        return out

    def modify_secret(text):
        # A client edit of secret.txt; the hand-written entry stands in for
        # the update -d the server now refuses.
        write(os.path.join(zz, "secret.txt"), text)
        if "secret.txt" not in entries_of(zz):
            with open(os.path.join(zz, "CVS", "Entries"), "a", newline="\n") as f:
                f.write("/secret.txt/1.1.1.1/Thu Jan  1 00:00:00 1970//\n")

    with _pserver_root(r) as root:
        top = os.path.join(r.root, "wcw")
        os.makedirs(top)
        run(["-d", root, "checkout", "proj"], cwd=top)
        wc = os.path.join(top, "proj")
        zz = os.path.join(wc, "zz")
        _plant_wc_dir(wc, "zz", rel)

        # Valid directory first: no part of the commit may land.
        write(os.path.join(wc, "top.txt"), "top\nchanged\n")
        modify_secret("changed 1\n")
        refused("commit of the whole working copy", ["commit", "-m", "c1"], wc)
        _, out = r.cvs(["rlog", "-h", "proj/top.txt"], cwd=r.root)
        check("head: 1.1\n" in out, "commit wrote top.txt:\n" + out)
        # Refused-only: the unfixed server's tag preflight skips zz as root-mapped.
        refused("tag of the whole working copy", ["tag", "T1"], wc)
        check_eq(_tagged_in(r, "proj", "T1"), [], "files tagged T1")

        modify_secret("changed 2\n")
        refused("commit in zz", ["commit", "-m", "c2", "secret.txt"], zz)

        # Refused-only: the unfixed add just schedules; its commit wrote new.txt,v.
        write(os.path.join(zz, "new.txt"), "new\n")
        refused("add of a file", ["add", "new.txt"], zz, rel + "/new.txt")
        if "new.txt" not in entries_of(zz):
            with open(os.path.join(zz, "CVS", "Entries"), "a", newline="\n") as f:
                f.write("/new.txt/0/Initial new.txt//\n")
        refused("commit of an added file", ["commit", "-m", "c3", "new.txt"], zz)

        os.makedirs(os.path.join(zz, "nd"))
        refused("add of a directory", ["add", "nd"], zz, rel + "/nd")
        refused("tag in zz", ["tag", "T2"], zz)
        refused("rtag", ["-d", root, "rtag", "T3", rel], r.wc)

        # The first import writes inside the root; the second updates
        # the ,v files it maps to.
        imp = os.path.join(r.root, "imp2")
        write(os.path.join(imp, "secret.txt"), "imported\n")
        run(["-d", root, "import", "-m", "i1", rel, "V2", "R1"], cwd=imp, expect_ok=False)
        check_eq(_outsider_state(r), before, "outsider after the first import")
        refused("second import", ["-d", root, "import", "-m", "i2", rel, "V2", "R2"], imp,
                rel + "/secret.txt")


@test("modules2 aliases of the root and of a module, and a .. that stays inside the root, still work")
def t_modules2_alias_kept(r):
    # Same aliases as the refused tests; must pass on an unfixed server too.
    _outsider_repo(r)

    def kept(what, args, cwd, delivered=()):
        os.makedirs(cwd, exist_ok=True)
        rc, out = run(args, cwd=cwd, expect_ok=False)
        check_eq(rc, 0, "%s exit status (output:\n%s)" % (what, out))
        check("maps outside the repository root" not in out, "%s was refused:\n%s" % (what, out))
        check(not _outsider_leaked(out, cwd), "%s read outsider:\n%s" % (what, out))
        for f in delivered:
            check(os.path.isfile(os.path.join(cwd, *f.split("/"))),
                  "%s did not deliver %s:\n%s" % (what, f, out))
        return out

    with _pserver_root(r) as root:
        for i, (path, delivered) in enumerate((
                ("root_alias", ["root_alias/proj/top.txt", "root_alias/proj/a/a.txt",
                                "root_alias/other/o.txt"]),
                ("root_alias/proj", ["root_alias/proj/top.txt", "root_alias/proj/a/a.txt"]),
                ("palias", ["palias/top.txt", "palias/a/a.txt"]),
                ("part", ["part/a/a.txt"]))):
            top = os.path.join(r.root, "wck%d" % i)
            kept("checkout " + path, ["-d", root, "checkout", path], top, delivered)
            kept("update -d in " + path, ["update", "-d"], os.path.join(top, *path.split("/")))
        for cmd in ("rlog", "ls"):
            out = kept(cmd + " root_alias/proj/../other",
                       ["-d", root, cmd, "root_alias/proj/../other"], r.wc)
            check("o.txt" in out, "%s did not list o.txt:\n%s" % (cmd, out))


@test("a backslash climb in a Directory or Entry path reads and writes nothing beside the root")
def t_map_backslash_climb_refused(r):
    # Windows also splits on \, which pathname_levels does not; there every
    # form must be refused.  On POSIX the alias form is refused too, after
    # do_module rewrites \ to /, and proj/.. hits the old `..' guard; the tag
    # and Entry forms reach nothing of the fix there.
    _outsider_repo(r)
    before = _outsider_state(r)
    root = r.repo.replace(os.sep, "/")
    climb = "..\\..\\outsider"
    for what, everywhere, reqs in (
            ("update of root_alias/proj/" + climb, True,
             ["Directory .", root + "/root_alias/proj/" + climb, "update"]),
            ("update of proj/" + climb, False,
             ["Directory .", root + "/proj/" + climb, "update"]),
            ("tag of proj/" + climb, False,
             ["Argument T1", "Directory .", root + "/proj/" + climb, "tag"]),
            ("update of Entry %s\\secret.txt" % climb, False,
             ["Directory .", root + "/proj", "Entry /%s\\secret.txt/1.1///" % climb, "update"])):
        rc, out = _blob_session(r, reqs)
        if everywhere or os.name == "nt":
            check("maps outside the repository root" in out, "%s was not refused:\n%s" % (what, out))
        check(OUTSIDER_SECRET not in out, "%s read outsider:\n%s" % (what, out))
        check_eq(_outsider_state(r), before, "outsider after " + what)


@test("a refusal inside the per-file walk ends the session and leaves no lock behind")
def t_map_refusal_releases_locks(r):
    # Entry .. in a directory mapped to the root maps to <root>/.. after the
    # read lock is taken; file locks (LockServer=none) leave a stale lock
    # visible.  Not an escape: the unfixed server reported a conflict.
    # Windows keeps the default lock path: wnt_mkdir returns CreateDirectory's
    # BOOL, so file locks cannot be taken there.
    _root_mapped_repo(r)
    if os.name != "nt":
        _append_cvsroot(r, "config", "LockServer=none\n")
    rc, out = _blob_session(r, ["Directory .", r.repo.replace(os.sep, "/"),
                                "Entry /../1.1///", "update"])
    lines = out.split("\n")
    check(any(l.startswith("E ") and _maps_outside_msg("..") in l for l in lines),
          "Entry .. was not refused:\n" + out)
    check_eq([l.rstrip() for l in lines if l == "ok" or l.startswith("error")], ["error"],
             "session result (output:\n%s)" % out)
    locks = [os.path.join(d, n) for d, ds, fs in os.walk(r.repo) for n in ds + fs
             if n.startswith("#cvs.")]
    check_eq(locks, [], "lock files left after the refusal")


@test("a password in the root is removed from CVS/Root intact at any root length")
def t_root_password_removed(r):
    # On Rocky 8, password "s" exposed an overlapping strcpy at more heap placements than "shim".
    for pad in (16, 25, 34, 43):
        p = Repo(os.path.join(r.root, "d" * pad))
        p.import_tree("m", {"a.txt": "one\n"})
        with _pserver_root(p) as root:
            run(["-d", root.replace(":shim@", ":s@", 1), "checkout", "m"], cwd=p.wc)
            wc = os.path.join(p.wc, "m")
            # A garbled root can name a public address, so update must not use it.
            if check_eq(read(os.path.join(wc, "CVS", "Root")),
                        root.replace(":shim@", "@", 1) + "\n", "CVS/Root, %d path bytes more" % pad):
                run(["update"], cwd=wc)


@test("a -ku text file checks out with every line ending encoded")
def t_unicode_text_line_endings(r):
    # The line-ending branch of OutputAsEncoded reused the buffer left by
    # the preceding text conversion but told ConvertEncoding it had no room,
    # so after every non-empty line the raw CRLF went into the UTF-16 file.
    # Empty lines had no buffer to reuse and came out right, which is why
    # the lines below alternate.  A raw 0D 0A inside UTF-16 text decodes
    # as U+0A0D, so decoding and comparing the lines catches it.
    #
    # Only the client side writes through that path (update_entries), so
    # the checkout goes through a real client/server session over :pserver:
    # (PserverShim).  The source is UTF-8 with a BOM, which is what makes
    # the encoder convert at all.
    lines = ["first line, long enough to leave a conversion buffer behind",
             "", "third", "", "x", "last line"]
    imp = os.path.join(r.root, "impuni")
    os.makedirs(imp)
    with open(os.path.join(imp, "u.txt"), "wb") as f:
        f.write(b"\xef\xbb\xbf" + ("\n".join(lines) + "\n").encode("utf-8"))
    r.cvs(["import", "-m", "uni", "-kukv", "mu", "VENDOR", "REL0"], cwd=imp)

    shim = PserverShim(r.repo.replace(os.sep, "/"))
    wc = os.path.join(r.root, "pswc")
    os.makedirs(wc)
    try:
        rc, out = run(["-d", shim.root(), "checkout", "mu"], cwd=wc, expect_ok=False)
    finally:
        # The root's password was saved; remove it.
        run(["-d", shim.root(), "logout"], cwd=wc, expect_ok=False)
        shim.close()
    if not check_eq(rc, 0, "checkout over :pserver: failed:\n" + out):
        return
    raw = open(os.path.join(wc, "mu", "u.txt"), "rb").read()
    if not check(raw[:2] == b"\xff\xfe" and len(raw) % 2 == 0,
                 "-ku file is not BOM-led UTF-16LE: %s" % ascii(raw[:16])):
        return
    got = raw[2:].decode("utf-16-le").splitlines()
    check(got == lines, "-ku file lines after checkout: expected %s, got %s"
          % (ascii(lines), ascii(got)))


@test("add -b carries its bug id to the commit, and commit -b selects by it")
def t_add_bugid(r):
    r.import_tree("m", {"a.txt": "one\n"})
    shim = PserverShim(r.repo.replace(os.sep, "/"))
    try:
        for name, root in (("local", r.repo), ("pserver", shim.root())):
            wcroot = os.path.join(r.root, "wc-" + name)
            os.makedirs(wcroot)
            rc, out = run(["-d", root, "checkout", "m"], cwd=wcroot, expect_ok=False)
            if not check_eq(rc, 0, "%s checkout failed:\n%s" % (name, out)):
                continue
            wc = os.path.join(wcroot, "m")
            first, second = name + "-b.txt", name + "-c.txt"
            write(os.path.join(wc, first), "b\n")
            write(os.path.join(wc, second), "c\n")
            run(["add", "-b", "BUG7", first], cwd=wc)
            run(["add", "-b", "BUG8", second], cwd=wc)
            run(["commit", "-b", "BUG7", "-m", "fix"], cwd=wc)
            check(os.path.isfile(os.path.join(r.repo, "m", first + ",v")),
                  "%s: commit -b BUG7 did not commit %s, which has bug BUG7" % (name, first))
            check(not os.path.isfile(os.path.join(r.repo, "m", second + ",v")),
                  "%s: commit -b BUG7 committed %s, which has bug BUG8" % (name, second))
            run(["commit", "-m", "rest"], cwd=wc)
            for f, bug in ((first, "BUG7;"), (second, "BUG8;")):
                rcs = os.path.join(r.repo, "m", f + ",v")
                check(os.path.isfile(rcs) and ["bugid", bug] in [l.split() for l in read(rcs).splitlines()],
                      "%s: %s committed without bug %s" % (name, f, bug))
    finally:
        run(["-d", shim.root(), "logout"], cwd=r.root, expect_ok=False)
        shim.close()

@test("binary content is detected on add and import by content, not by name")
def t_add_binary_by_content(r):
    # Binary is decided by content: a NUL, in the first 8 KB or (when the
    # bytes look unusual but no NUL turned up) up to 64 KB more.  UTF-16
    # text (BOM) and a high-byte UTF-8 file are text; an explicit text -k
    # on binary content is refused.  Binary defaults to -kBz, or -kB when
    # the bytes will not compress.  import follows the same rules.
    r.import_tree("m", {"a.txt": "one" + chr(10)})
    wc = r.checkout("m")
    nul = bytes(range(256)) * 3                       # NUL, and compressible
    incomp = bytes([0]) + os.urandom(20000)           # NUL, but incompressible
    hitext = ("café — naïve — résumé" + chr(10)).encode("utf-8") * 400  # high bytes, no NUL
    # First 8 KB is all high/control bytes with no NUL (so the fast path cannot
    # settle it), and the first NUL lands past 8 KB - only the extended scan
    # catches this one.
    latenul = bytes(range(1, 256)) * 40 + bytes([0]) + b"tail"
    for name, data in (("blob1.txt", nul), ("incompdat", incomp), ("utext", hitext),
                       ("late.dat", latenul)):
        with open(os.path.join(wc, name), "wb") as f:
            f.write(data)
    # Wrappers may still opt a text file into -kB by name (*.bin is one);
    # content only ever adds binary-ness.  So the text case has no
    # extension at all.
    write(os.path.join(wc, "plain_text"), "just text" + chr(10))
    with open(os.path.join(wc, "u16.txt"), "wb") as f:
        f.write(bytes([255, 254]) + "hello".encode("utf-16-le"))
    _, out = r.cvs(["add", "blob1.txt", "incompdat", "utext", "late.dat", "plain_text", "u16.txt"], cwd=wc)
    ents = entries_of(wc)
    check("-kBz" in ents.get("blob1.txt", ""),
          "compressible binary blob1.txt not -kBz: " + ents.get("blob1.txt", "<absent>"))
    # incompdat has no wrapper extension, so the content detector runs: a NUL
    # makes it binary and the incompressible sample keeps it -kB, not -kBz.
    check("-kB" in ents.get("incompdat", "") and "-kBz" not in ents.get("incompdat", ""),
          "incompressible binary incompdat not -kB: " + ents.get("incompdat", "<absent>"))
    check("incompdat has binary content, adding it as -kB" in out,
          "incompressible content not content-detected as -kB:" + chr(10) + out)
    check("incompdat has binary content, adding it as -kBz" not in out,
          "incompressible content was noted as -kBz:" + chr(10) + out)
    check("-k" not in ents.get("utext", "/x/"),
          "high-byte UTF-8 text utext treated as binary: " + ents.get("utext", "<absent>"))
    check("-kB" in ents.get("late.dat", ""),
          "file whose first NUL is past 8 KB not caught as binary: " + ents.get("late.dat", "<absent>"))
    check("-k" not in ents.get("plain_text", "/x/"),
          "text plain_text got a kopt: " + ents.get("plain_text", "<absent>"))
    check("-kB" not in ents.get("u16.txt", ""),
          "UTF-16 text u16.txt treated as binary: " + ents.get("u16.txt", "<absent>"))
    check("blob1.txt has binary content" in out, "no note about the auto -kB:" + chr(10) + out)
    check("adding it as -kBz" in out, "note did not name -kBz for compressible content:" + chr(10) + out)
    # A file the wrappers already make binary (the built-in *.bin -kb) is
    # binary without a content read: text bytes in a .bin are still added
    # binary, with no content-detection note.
    write(os.path.join(wc, "wrap.bin"), "plain text, no NUL here" + chr(10))
    _, out = r.cvs(["add", "wrap.bin"], cwd=wc)
    check("B" in entries_of(wc).get("wrap.bin", "").split("/")[4],
          "wrapper-binary wrap.bin not added binary: " + entries_of(wc).get("wrap.bin", "<absent>"))
    check("wrap.bin has binary content" not in out,
          "wrapper-binary file was content-detected instead of taken from the wrapper:" + chr(10) + out)
    # But an explicit text -k on binary content is still refused, wrapper or
    # not - the content is read in that one case.
    with open(os.path.join(wc, "hard.bin"), "wb") as f:
        f.write(nul)
    rc, out = r.cvs(["add", "-kkv", "hard.bin"], cwd=wc, expect_ok=False)
    check(rc != 0, "add -kkv on a binary-content .bin exited 0:" + chr(10) + out)
    check("hard.bin" not in entries_of(wc), "add -kkv stored binary .bin content as text")

    with open(os.path.join(wc, "blob2.txt"), "wb") as f:
        f.write(nul)
    write(os.path.join(wc, "plain2"), "text too" + chr(10))
    rc, out = r.cvs(["add", "-kkv", "blob2.txt", "plain2"], cwd=wc, expect_ok=False)
    check(rc != 0, "add -kkv on binary content exited 0:" + chr(10) + out)
    # The refusal covers the whole command: nothing is registered, not even
    # the text file named alongside.
    check("blob2.txt" not in entries_of(wc), "add -kkv registered binary content as text")
    check("plain2" not in entries_of(wc), "add -kkv registered the text sibling of a refused file")
    # A +B delta already says binary and must be accepted as such.
    with open(os.path.join(wc, "blob4.txt"), "wb") as f:
        f.write(nul)
    rc, out = r.cvs(["add", "-k+B", "blob4.txt"], cwd=wc, expect_ok=False)
    check_eq(rc, 0, "add -k+B on binary content was refused:" + chr(10) + out)
    check("B" in entries_of(wc).get("blob4.txt", "").split("/")[4],
          "add -k+B did not register binary: " + entries_of(wc).get("blob4.txt", "<absent>"))
    # One add spanning two directories keeps each file's own verdict.
    os.makedirs(os.path.join(wc, "sub"))
    r.cvs(["add", "sub"], cwd=wc)
    with open(os.path.join(wc, "sub", "deep.txt"), "wb") as f:
        f.write(nul)
    write(os.path.join(wc, "top_text"), "top" + chr(10))
    r.cvs(["add", "top_text", os.path.join("sub", "deep.txt")], cwd=wc)
    check("-kB" in entries_of(os.path.join(wc, "sub")).get("deep.txt", ""),
          "binary file in a second directory lost its -kB: "
          + entries_of(os.path.join(wc, "sub")).get("deep.txt", "<absent>"))
    check("-k" not in entries_of(wc).get("top_text", "/x/"),
          "text file in the first directory got a kopt: " + entries_of(wc).get("top_text", "<absent>"))

    r.cvs(["commit", "-m", "bin"], cwd=wc)
    wcb = os.path.join(r.root, "wcBin")
    os.makedirs(wcb)
    r.cvs(["checkout", "m"], cwd=wcb)
    got = open(os.path.join(wcb, "m", "blob1.txt"), "rb").read()
    check_eq(got, nul, "auto -kB file did not round trip")

    imp = os.path.join(r.root, "impb")
    os.makedirs(imp)
    with open(os.path.join(imp, "blob.txt"), "wb") as f:
        f.write(nul)
    write(os.path.join(imp, "notes.dat"), "text" + chr(10))
    r.cvs(["import", "-m", "i", "mi", "VENDOR", "REL0"], cwd=imp)
    wci = r.checkout("mi")
    e = entries_of(wci)
    check("-kBz" in e.get("blob.txt", ""),
          "imported compressible blob.txt not -kBz: " + e.get("blob.txt", "<absent>"))
    check("-k" not in e.get("notes.dat", "/x/"),
          "imported text notes.dat got a kopt: " + e.get("notes.dat", "<absent>"))
    check_eq(open(os.path.join(wci, "blob.txt"), "rb").read(), nul, "imported blob.txt content")

    impk = os.path.join(r.root, "impk")
    os.makedirs(impk)
    with open(os.path.join(impk, "blobk.txt"), "wb") as f:
        f.write(nul)
    rc, out = r.cvs(["import", "-k", "kv", "-m", "i", "mk", "VENDOR", "REL0"], cwd=impk,
                    expect_ok=False)
    check(rc != 0, "import -k kv on binary content exited 0:" + chr(10) + out)
    check(not os.path.exists(os.path.join(r.repo, "mk", "blobk.txt,v")),
          "import -k kv stored binary content as text")

    # A tree holding a text file and a binary file under an explicit text -k:
    # the import aborts and the binary file is never stored as text (text files
    # earlier in the walk may already be imported - that is documented).
    impm = os.path.join(r.root, "impm")
    os.makedirs(impm)
    write(os.path.join(impm, "a_readme"), "plain" + chr(10))
    with open(os.path.join(impm, "z_blob.txt"), "wb") as f:
        f.write(nul)
    rc, out = r.cvs(["import", "-k", "kv", "-m", "i", "mm", "VENDOR", "REL0"], cwd=impm,
                    expect_ok=False)
    check(rc != 0, "multi-file import -k kv over binary content exited 0:" + chr(10) + out)
    check(not os.path.exists(os.path.join(r.repo, "mm", "z_blob.txt,v")),
          "import stored binary content as text under -k kv")

    # A normal multi-file text import under -k kv is not falsely refused, and
    # import -C (create CVS dirs) still works - the reverted pre-walk had
    # broken both.
    impc = os.path.join(r.root, "impc")
    os.makedirs(os.path.join(impc, "d"))
    write(os.path.join(impc, "one.txt"), "one" + chr(10))
    write(os.path.join(impc, "d", "two.txt"), "two" + chr(10))
    _, out = r.cvs(["import", "-C", "-k", "kv", "-m", "i", "mc", "VENDOR", "REL0"], cwd=impc)
    check(os.path.exists(os.path.join(r.repo, "mc", "one.txt,v")),
          "import -C -k kv did not store a text file:" + chr(10) + out)
    check(os.path.exists(os.path.join(r.repo, "mc", "d", "two.txt,v")),
          "import -C -k kv did not descend:" + chr(10) + out)
    # A re-import over an existing text ,v must not store binary content as
    # text: update_rcs_file runs the same content check.  First a text x.txt,
    # then the same name with binary bytes under -k kv is refused, and without
    # -k it is forced to -kB.
    impr = os.path.join(r.root, "impr")
    os.makedirs(impr)
    write(os.path.join(impr, "x.txt"), "text one" + chr(10))
    r.cvs(["import", "-k", "kv", "-m", "i", "mr", "VENDOR", "REL0"], cwd=impr)
    v0 = read(os.path.join(r.repo, "mr", "x.txt,v"))
    with open(os.path.join(impr, "x.txt"), "wb") as f:
        f.write(nul)
    rc, out = r.cvs(["import", "-k", "kv", "-m", "i2", "mr", "VENDOR", "REL1"], cwd=impr,
                    expect_ok=False)
    check(rc != 0, "re-import -k kv of binary over a text ,v exited 0:" + chr(10) + out)
    check_eq(read(os.path.join(r.repo, "mr", "x.txt,v")), v0,
             "re-import -k kv of binary changed the ,v")
    _, out = r.cvs(["import", "-m", "i3", "mr", "VENDOR", "REL2"], cwd=impr)
    check("x.txt has binary content" in out, "re-import without -k gave no auto -kB note:" + chr(10) + out)
    wcr = r.checkout("mr")
    check("-kB" in entries_of(wcr).get("x.txt", ""),
          "re-imported binary x.txt not -kB: " + entries_of(wcr).get("x.txt", "<absent>"))
    check_eq(open(os.path.join(wcr, "x.txt"), "rb").read(), nul, "re-imported binary x.txt content")

    # A symlink in a source tree is its own kind of skip, never a false binary
    # refusal (the reverted pre-walk had mapped any walk error to one).
    imps = os.path.join(r.root, "imps")
    os.makedirs(imps)
    write(os.path.join(imps, "real.txt"), "real" + chr(10))
    try:
        os.symlink(os.path.join(imps, "real.txt"), os.path.join(imps, "link.txt"))
    except OSError:
        print("          (symlink case skipped: not permitted here)")
    else:
        # import counts a symlink as a walk error (L) on POSIX and exits 1,
        # while Windows follows it; either way it must not be a binary
        # refusal, and the real file beside it is still imported.
        _, out = r.cvs(["import", "-k", "kv", "-m", "i", "ms", "VENDOR", "REL0"], cwd=imps,
                       expect_ok=False)
        check("binary content" not in out,
              "a symlink triggered a false binary refusal:" + chr(10) + out)
        check(os.path.exists(os.path.join(r.repo, "ms", "real.txt,v")),
              "the text file beside a symlink was not imported:" + chr(10) + out)


@test("cvs server refuses a re-import of binary content over a text ,v")
def t_import_binary_over_text_server(r):
    # The server-side half of the re-import content check: drive cvs server
    # with an import of binary bytes, under -k kv, of a file that already has a
    # text ,v.  The server must refuse and leave the ,v unchanged - an old or
    # non-cvsnt client that skips the client-side check relies on this.
    imp = os.path.join(r.root, "imp0")
    os.makedirs(imp)
    write(os.path.join(imp, "x.txt"), "text one" + chr(10))
    r.cvs(["import", "-k", "kv", "-m", "i", "msrv", "VENDOR", "REL0"], cwd=imp)
    vpath = os.path.join(r.repo, "msrv", "x.txt,v")
    v0 = open(vpath, "rb").read()
    root = r.repo.replace(os.sep, "/")
    nul = bytes(range(256)) * 3
    head = "".join(x + chr(10) for x in [
        "Root " + root,
        "Valid-responses " + VALID_RESPONSES,
        "valid-requests",
        "UseUnchanged",
        "Directory .",
        root,
    ])
    modhdr = "Modified x.txt" + chr(10) + "u=rw,g=rw,o=r" + chr(10) + str(len(nul)) + chr(10)
    tail = "".join(x + chr(10) for x in [
        "Argument -k", "Argument kv",
        "Argument -m", "Argument reimport",
        "Argument msrv", "Argument VENDOR", "Argument REL1",
        "import",
    ])
    _, out, err = server_session(r, head.encode() + modhdr.encode() + nul + tail.encode())
    out += err
    check("binary content" in out,
          "server did not refuse the binary re-import:" + chr(10) + out)
    check_eq(open(vpath, "rb").read(), v0,
             "server-side binary re-import changed the ,v")


@test("a per-file Kopt before Is-modified makes the server add that file as -kB")
def t_add_binary_kopt_protocol(r):
    # The client-side detector tags a binary file with "Kopt -kB" followed
    # by "Is-modified", which the server turns into a dummy entry carrying
    # the kopt, so one add can mix text and binary.  No remote method is
    # buildable here without admin rights, so this drives cvs server over
    # its protocol with the exact sequence the client emits and pins the
    # server half of that contract.
    r.import_tree("m", {"a.txt": "one" + chr(10), "sub/b.txt": "two" + chr(10)})
    root = r.repo.replace(os.sep, "/")
    rc, out, err = server_session(r, [
        "Root " + root,
        "Valid-responses " + VALID_RESPONSES,
        "valid-requests",
        "UseUnchanged",
        "Directory .",
        root + "/m",
        "Kopt -kB",
        "Is-modified blob1.txt",
        "Is-modified plain_text",
        "Directory sub",
        root + "/m/sub",
        "Kopt -kB",
        "Is-modified deep.txt",
        # A real client ends the walk back at the top; the server runs the
        # command from the last Directory it was given.
        "Directory .",
        root + "/m",
        "Argument --",
        "Argument blob1.txt",
        "Argument plain_text",
        "Argument sub/deep.txt",
        "add",
    ])
    out += err
    check_eq(rc, 0, "server exit status (output:" + chr(10) + out + ")")
    check(not any(l.startswith("error") for l in out.split(chr(10))),
          "server reported an error:" + chr(10) + out)
    # In server mode the entry carries no timestamp, and a client that has
    # not sent Valid-RcsOptions is answered with the compatibility spelling
    # -kb (the kflag table maps B to b for pre-cvsnt clients).
    check(re.search(r"/blob1\.txt/0/[^/]*/-k[bB]/", out) is not None,
          "Kopt -kB before Is-modified did not make the added entry binary:" + chr(10) + out)
    check(re.search(r"/plain_text/0/[^/]*//", out) is not None,
          "the file without a Kopt in the same add did not stay text:" + chr(10) + out)
    # The second directory's file keeps its own Kopt: one Is-modified per file,
    # sent inside its Directory, survives the flush a directory change causes.
    check(re.search(r"/deep\.txt/0/[^/]*/-k[bB]/", out) is not None,
          "the binary file in the second directory lost its Kopt:" + chr(10) + out)


@test("the server fails cleanly on a repository path longer than MAX_PATH")
def t_long_repository_path(r):
    # A repository path far longer than MAX_PATH reaches the module-lookup
    # code, which copies it into fixed-size buffers.  An over-long path must
    # be rejected without the server dying.
    root = r.repo.replace(os.sep, "/")
    # 39-char components, each under NAME_MAX and with no "..", joined to a
    # path well past MAX_PATH (4096 on Linux, 1024 here).
    comp = "a" * 39
    long_rel = "/".join([comp] * (20000 // (len(comp) + 1)))

    def check_clean(what, reqs, expect_msg=None):
        # A clean rejection: the server exits (no signal) and reports the
        # problem, rather than dying on the over-long path.
        rc, out, err = server_session(r, ["Root " + root,
                                          "Valid-responses " + VALID_RESPONSES,
                                          "UseUnchanged"] + reqs)
        out += err
        if not check(rc >= 0, "%s on an over-long repository path killed the server "
                              "(rc=%r)" % (what, rc)):
            return
        if expect_msg is not None:
            check(expect_msg in out, "%s did not report the over-long path (%r):\n%s"
                                     % (what, expect_msg, out))
        else:
            check(any(l.startswith("error") or l.startswith("E ") for l in out.split("\n")),
                  "%s on an over-long repository path did not report an error:\n%s"
                  % (what, out))

    # The repository path rides the second line of a Directory request while
    # the first line stays short.
    check_clean("update", ["Directory sub", root + "/" + long_rel,
                           "Argument sub", "update"])
    # The repository path rides the command argument; rlog reaches the
    # module-lookup guard, which names the over-long path.
    check_clean("rlog", ["Argument " + long_rel, "rlog"],
                expect_msg="Repository path too long for module lookup")


def _commit_revisions(r, module, name, count):
    r.import_tree(module, {name: "rev 1\n"})
    wc = r.checkout(module)
    for k in range(2, count + 1):
        write(os.path.join(wc, name), "rev %d\n" % k)
        r.cvs(["commit", "-m", "r%d" % k, name], cwd=wc)
    return wc


@test("update -r of an old revision sets a sticky tag and update -A clears it")
def t_old_sticky(r):
    wc = _commit_revisions(r, "m", "a.txt", 12)
    path = os.path.join(wc, "a.txt")
    _, out = r.cvs(["update", "-r", "1.5", "a.txt"], cwd=wc)
    check_eq(read(path), "rev 5\n", "content at 1.5:\n" + out)
    _, out = r.cvs(["-f", "status", "a.txt"], cwd=wc)
    check("   Sticky Tag:\t\t1.5" in out.splitlines(), "missing sticky tag 1.5:\n" + out)
    _, out = r.cvs(["update", "-A", "a.txt"], cwd=wc)
    check_eq(read(path), "rev 12\n", "content after update -A:\n" + out)
    _, out = r.cvs(["-f", "status", "a.txt"], cwd=wc)
    check("   Sticky Tag:\t\t(none)" in out.splitlines(), "sticky tag not cleared:\n" + out)


@test("update -D gets the revision of that date")
def t_update_date(r):
    r.import_tree("m", {"a.txt": "rev 1\n"})
    wc = r.checkout("m")
    path = os.path.join(wc, "a.txt")
    for k in range(2, 11):
        write(path, "rev %d\n" % k)
        r.cvs(["commit", "-m", "r%d" % k, "a.txt"], cwd=wc)
        if k == 4:
            time.sleep(1.1)
            date = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime()) + " UTC"
            time.sleep(1.1)
    _, out = r.cvs(["update", "-D", date, "a.txt"], cwd=wc)
    check_eq(read(path), "rev 4\n", "content at %s:\n%s" % (date, out))


@test("a branch of an old revision is checked out, committed to, and left")
def t_old_branch(r):
    wc = _commit_revisions(r, "m", "a.txt", 10)
    path = os.path.join(wc, "a.txt")
    r.cvs(["tag", "-b", "-r", "1.6", "BR", "a.txt"], cwd=wc)
    _, out = r.cvs(["update", "-r", "BR", "a.txt"], cwd=wc)
    check_eq(read(path), "rev 6\n", "content at branch point:\n" + out)
    write(path, "branch 1\n")
    r.cvs(["commit", "-m", "branch 1", "a.txt"], cwd=wc)
    _, out = r.cvs(["update", "-A", "a.txt"], cwd=wc)
    check_eq(read(path), "rev 10\n", "trunk content after branch commit:\n" + out)
    _, out = r.cvs(["update", "-r", "BR", "a.txt"], cwd=wc)
    check_eq(read(path), "branch 1\n", "content at BR head:\n" + out)


@test("a tag on an old revision is in the log and checks out that revision")
def t_old_tag(r):
    wc = _commit_revisions(r, "m", "a.txt", 10)
    r.cvs(["tag", "-r", "1.7", "T7", "a.txt"], cwd=wc)
    _, out = r.cvs(["-f", "log", "a.txt"], cwd=wc)
    check("\tT7: 1.7" in out.splitlines(), "T7 missing from log:\n" + out)
    _, out = r.cvs(["update", "-r", "T7", "a.txt"], cwd=wc)
    check_eq(read(os.path.join(wc, "a.txt")), "rev 7\n", "content at T7:\n" + out)


@test("a dead head removes the file and an old revision brings it back")
def t_dead_head(r):
    wc = _commit_revisions(r, "m", "a.txt", 6)
    _, out = r.cvs(["checkout", "-d", "second", "m"])
    second = os.path.join(r.wc, "second")
    path = os.path.join(second, "a.txt")
    check_eq(read(path), "rev 6\n", "second checkout before remove:\n" + out)
    os.remove(os.path.join(wc, "a.txt"))
    r.cvs(["remove", "a.txt"], cwd=wc)
    r.cvs(["commit", "-m", "remove", "a.txt"], cwd=wc)
    _, out = r.cvs(["update"], cwd=second)
    check(not os.path.exists(path), "update left a.txt at dead head:\n" + out)
    _, out = r.cvs(["update", "-r", "1.2", "a.txt"], cwd=second)
    check_eq(read(path), "rev 2\n", "content restored at 1.2:\n" + out)


def _snapshot_files(*paths):
    before = {}
    for path in paths:
        with open(path, "rb") as f:
            before[path] = f.read()
    return before


def _check_files_unchanged(before, command, out):
    for path, data in before.items():
        if check(os.path.isfile(path), "%s removed %s:\n%s" % (command, path, out)):
            with open(path, "rb") as f:
                check(f.read() == data, "%s changed %s:\n%s" % (command, path, out))


@test("a vendor branch with two imports is the default branch")
def t_vendor_branch(r):
    imp = os.path.join(r.root, "imp")
    write(os.path.join(imp, "a.txt"), "v1\n")
    r.cvs(["-f", "import", "-m", "initial", "m", "VENDOR", "REL0"], cwd=imp)
    write(os.path.join(imp, "a.txt"), "v2\n")
    r.cvs(["-f", "import", "-m", "second", "m", "VENDOR", "REL1"], cwd=imp)
    _, out = r.cvs(["-f", "checkout", "m"])
    wc = os.path.join(r.wc, "m")
    check_eq(read(os.path.join(wc, "a.txt")), "v2\n", "vendor checkout:\n" + out)
    before = _snapshot_files(os.path.join(wc, "a.txt"))
    entry = entries_of(wc).get("a.txt", "")
    fields = entry.split("/")
    if not check(len(fields) == 6 and fields[2] == "1.1.1.2" and fields[5] == "",
                 "expected a.txt at 1.1.1.2 with no sticky tag, got %r" % entry):
        return
    _, out = r.cvs(["-f", "-q", "update"], cwd=wc)
    _check_files_unchanged(before, "update", out)
    check_eq(entries_of(wc).get("a.txt"), entry, "a.txt entry after update:\n" + out)
    check("a.txt" not in out, "update reported unchanged a.txt:\n" + out)


@test("log counts revisions and selects a range")
def t_log_range(r):
    wc = _commit_revisions(r, "m", "a.txt", 9)
    _, out = r.cvs(["-f", "log", "a.txt"], cwd=wc)
    check("total revisions: 10;" in out, "wrong revision count:\n" + out)
    _, out = r.cvs(["-f", "log", "-r1.3:1.6", "a.txt"], cwd=wc)
    check("selected revisions: 4\n" in out, "wrong count for 1.3:1.6:\n" + out)
    revisions = re.findall(r"^revision (.*)$", out, re.M)
    check_eq(revisions, ["1.6", "1.5", "1.4", "1.3"], "revisions for 1.3:1.6")


@test("annotate names the revision of each line")
def t_annotate_lines(r):
    text = "a\n"
    r.import_tree("m", {"a.txt": text})
    wc = r.checkout("m")
    for k, letter in enumerate("bcdefgh", 2):
        text += letter + "\n"
        write(os.path.join(wc, "a.txt"), text)
        r.cvs(["commit", "-m", "r%d" % k, "a.txt"], cwd=wc)
    _, out = r.cvs(["-f", "annotate", "a.txt"], cwd=wc)
    lines = re.findall(r"^(\d+(?:\.\d+)+) +\(.*?\): (.*)$", out, re.M)
    expected = [("1.%d" % k, line) for k, line in enumerate(text.splitlines(), 1)]
    check_eq(lines, expected, "annotate lines:\n" + out)


@test("diff between two old revisions")
def t_old_diff(r):
    wc = _commit_revisions(r, "m", "a.txt", 10)
    rc, out = r.cvs(["-f", "diff", "-r", "1.2", "-r", "1.8", "a.txt"], cwd=wc, expect_ok=False)
    check_eq(rc, 1, "diff exit status:\n" + out)
    lines = out.splitlines()
    check("< rev 2" in lines and "> rev 8" in lines, "wrong diff for 1.2 and 1.8:\n" + out)


@test("an update with no change over the server, then a commit from another copy")
def t_server_update(r):
    wc = _commit_revisions(r, "m", "a.txt", 15)
    with _pserver_root(r) as root:
        remote = os.path.join(r.root, "remote")
        _, out = run(["-d", root, "checkout", "-d", "remote", "m"], cwd=r.root)
        path = os.path.join(remote, "a.txt")
        check_eq(read(path), "rev 15\n", "server checkout:\n" + out)
        before = _snapshot_files(path)
        entry = entries_of(remote)["a.txt"]
        _, out = run(["-f", "-d", root, "-q", "update"], cwd=remote)
        _check_files_unchanged(before, "server update", out)
        check_eq(entries_of(remote).get("a.txt"), entry, "a.txt entry after server update:\n" + out)
        check("a.txt" not in out, "server update reported unchanged a.txt:\n" + out)
        write(os.path.join(wc, "a.txt"), "rev 16\n")
        r.cvs(["commit", "-m", "r16", "a.txt"], cwd=wc)
        _, out = run(["-f", "-d", root, "update"], cwd=remote)
        check_eq(read(path), "rev 16\n", "server update after local commit:\n" + out)
        entry = entries_of(remote).get("a.txt", "")
        check(entry.startswith("/a.txt/1.16/"), "expected a.txt at 1.16, got %r" % entry)
        check("P a.txt" in out.splitlines(), "server update did not patch a.txt:\n" + out)
        check("client: refetching unpatchable files" not in out, "server update refetched a.txt:\n" + out)


@test("admin -s, -m and -o on old revisions")
def t_old_admin(r):
    def content(k):
        return "".join("line %d rev %d\n" % (i, i if i <= k else 0) for i in range(1, 9))

    r.import_tree("m", {"a.txt": content(1)})
    wc = r.checkout("m")
    for k in range(2, 9):
        write(os.path.join(wc, "a.txt"), content(k))
        r.cvs(["commit", "-m", "r%d" % k, "a.txt"], cwd=wc)
    _, out = r.cvs(["-f", "log", "a.txt"], cwd=wc)
    author = re.search(r"author: ([^;]+);", out)
    if not check(author is not None, "no author in log:\n" + out):
        return
    write(os.path.join(r.repo, "CVSROOT", "admin"), author.group(1) + "\n")
    r.cvs(["admin", "-sStable:1.3", "a.txt"], cwd=wc)
    _, out = r.cvs(["-f", "log", "a.txt"], cwd=wc)
    check(re.search(r"^revision 1\.3\ndate: .*;  state: Stable\b", out, re.M) is not None,
          "missing Stable state for 1.3:\n" + out)
    r.cvs(["admin", "-m1.4:new message", "a.txt"], cwd=wc)
    _, out = r.cvs(["-f", "log", "a.txt"], cwd=wc)
    check(re.search(r"^revision 1\.4\ndate: .*\nnew message$", out, re.M) is not None,
          "missing new message for 1.4:\n" + out)
    r.cvs(["admin", "-o1.5", "a.txt"], cwd=wc)
    _, out = r.cvs(["-f", "log", "a.txt"], cwd=wc)
    check("revision 1.5" not in out.splitlines(), "log still lists 1.5:\n" + out)
    revisions = re.findall(r"^revision (.*)$", out, re.M)
    check_eq(revisions, ["1.8", "1.7", "1.6", "1.4", "1.3", "1.2", "1.1", "1.1.1.1"],
             "revisions after admin -o1.5")
    check(re.search(r"^revision 1\.3\ndate: .*;  state: Stable\b", out, re.M) is not None,
          "lost Stable state for 1.3 after admin -o1.5:\n" + out)
    check(re.search(r"^revision 1\.4\ndate: .*\nnew message$", out, re.M) is not None,
          "lost new message for 1.4 after admin -o1.5:\n" + out)
    path = os.path.join(wc, "a.txt")
    _, out = r.cvs(["update", "-r", "1.4", "a.txt"], cwd=wc)
    check_eq(read(path), content(4), "content at 1.4 after admin -o1.5:\n" + out)
    _, out = r.cvs(["update", "-r", "1.2", "a.txt"], cwd=wc)
    check_eq(read(path), content(2), "content at 1.2 after admin -o1.5:\n" + out)
    _, out = r.cvs(["update", "-r", "1.6", "a.txt"], cwd=wc)
    check_eq(read(path), content(6), "content at 1.6 after admin -o1.5:\n" + out)


@test("a -k1 file resolves a missing tag to its single revision")
def t_single_revision(r):
    imp = tempfile.mkdtemp(dir=r.root)
    write(os.path.join(imp, "a.txt"), "rev 1\n")
    r.cvs(["import", "-n", "-k", "kv1", "-m", "i", "m", "VENDOR", "REL0"], cwd=imp)
    _, out = r.cvs(["-f", "rlog", "m/a.txt"])
    check("total revisions: 1;" in out, "expected one revision for a.txt:\n" + out)
    _, out = r.cvs(["checkout", "m"])
    wc = os.path.join(r.wc, "m")
    path = os.path.join(wc, "a.txt")
    check_eq(read(path), "rev 1\n", "single revision checkout:\n" + out)
    os.remove(path)
    _, out = r.cvs(["update", "-r", "NOSUCHTAG", "a.txt"], cwd=wc)
    if not check(os.path.isfile(path), "update did not restore a.txt:\n" + out):
        return
    check_eq(read(path), "rev 1\n", "content at NOSUCHTAG:\n" + out)
    _, out = r.cvs(["-f", "status", "a.txt"], cwd=wc)
    check("   Sticky Tag:\t\tNOSUCHTAG (revision: 1.1)" in out.splitlines(),
          "missing sticky tag NOSUCHTAG at 1.1:\n" + out)


def _damage_delta(path, rev):
    os.chmod(path, 0o644)
    text = read(path)
    node = text.index("\n%s\ndate" % rev)
    author = text.index("author", node)
    write(path, text[:author] + "X" + text[author + 1:])


def _check_damaged_failure(rc, out, command, filename, message="`author' not in the expected place"):
    check_eq(rc, 1, "%s exit status:\n%s" % (command, out))
    check(any(filename in line and message in line for line in out.splitlines()),
          "%s did not report '%s' for %s:\n%s" % (command, message, filename, out))


@test("an update that meets a damaged old delta node keeps the working file")
def t_damaged_update(r):
    wc = _commit_revisions(r, "m", "a.txt", 2)
    r.cvs(["checkout", "-d", "second", "m"])
    second = os.path.join(r.wc, "second")
    write(os.path.join(second, "a.txt"), "rev 3\n")
    r.cvs(["commit", "-m", "r3", "a.txt"], cwd=second)
    rcs = os.path.join(r.repo, "m", "a.txt,v")
    _damage_delta(rcs, "1.1")
    path = os.path.join(wc, "a.txt")
    backup = os.path.join(wc, "CVS", ",,a.txt")
    for attempt in (1, 2):
        entry = entries_of(wc).get("a.txt")
        check(entry is not None, "missing a.txt entry before update %d" % attempt)
        before = _snapshot_files(path, rcs)
        rc, out = r.cvs(["-f", "update"], cwd=wc, expect_ok=False)
        _check_damaged_failure(rc, out, "update %d" % attempt, "a.txt,v")
        check_eq(entries_of(wc).get("a.txt"), entry, "a.txt entry after update %d:\n%s" % (attempt, out))
        _check_files_unchanged(before, "update %d" % attempt, out)
        check(not os.path.exists(backup), "update %d left CVS/,,a.txt:\n%s" % (attempt, out))


@test("an update that meets a damaged file with a dead head keeps the working file")
def t_damaged_dead_head(r):
    imp = tempfile.mkdtemp(dir=r.root)
    write(os.path.join(imp, "a.txt"), "rev 1\n")
    r.cvs(["import", "-n", "-m", "i", "m", "VENDOR", "REL0"], cwd=imp)
    wc = r.checkout("m")
    r.cvs(["checkout", "-d", "second", "m"])
    second = os.path.join(r.wc, "second")
    os.remove(os.path.join(second, "a.txt"))
    r.cvs(["remove", "a.txt"], cwd=second)
    r.cvs(["commit", "-m", "remove", "a.txt"], cwd=second)
    attic = os.path.join(r.repo, "m", "Attic")
    rcs = os.path.join(attic, "a.txt,v")
    main_rcs = os.path.join(r.repo, "m", "a.txt,v")
    if not os.path.exists(rcs) and os.path.isfile(main_rcs):
        os.makedirs(attic, exist_ok=True)
        os.rename(main_rcs, rcs)
    if not check(os.path.isfile(rcs) and not os.path.exists(main_rcs), "expected a.txt,v only in the Attic"):
        return
    rc, out = r.cvs(["-f", "rlog", "m/a.txt"])
    if rc != 0:
        return
    if not check("head: 1.2" in out.splitlines(), "expected head 1.2:\n" + out):
        return
    states = dict(re.findall(r"^revision ([\d.]+)\ndate: .*;  state: ([^;\n]+);", out, re.M))
    if not check_eq(states.get("1.2"), "dead", "state of 1.2:\n" + out):
        return
    if not check_eq(states.get("1.1"), "Exp", "state of 1.1:\n" + out):
        return
    os.chmod(rcs, 0o644)
    text = read(rcs)
    date = text.index("\n1.1\ndate")
    write(rcs, text[:text.index(";", date) + 1])
    entry = entries_of(wc).get("a.txt")
    check(entry is not None, "missing a.txt entry before update")
    before = _snapshot_files(os.path.join(wc, "a.txt"), rcs)
    rc, out = r.cvs(["-f", "update"], cwd=wc, expect_ok=False)
    _check_damaged_failure(rc, out, "update", "a.txt,v", "unexpected end of file")
    _check_files_unchanged(before, "update", out)
    check_eq(entries_of(wc).get("a.txt"), entry, "a.txt entry after failed update:\n" + out)


def _check_damaged_pair(r, args):
    names = ("a.txt", "b.txt")
    r.import_tree("m", {name: "rev 1\n" for name in names})
    wc = r.checkout("m")
    for name in names:
        write(os.path.join(wc, name), "rev 2\n")
    r.cvs(["commit", "-m", "r2"], cwd=wc)
    _damage_delta(os.path.join(r.repo, "m", "b.txt,v"), "1.1")
    if args[0] == "commit":
        for name in names:
            write(os.path.join(wc, name), "rev 3\n")
    before = {}
    entries = entries_of(wc)
    for name in names:
        check(entries.get(name) is not None, "missing %s entry before %s" % (name, args[0]))
        before.update(_snapshot_files(os.path.join(wc, name), os.path.join(r.repo, "m", name + ",v")))
    rc, out = r.cvs(["-f"] + args, cwd=wc, expect_ok=False)
    _check_damaged_failure(rc, out, args[0], "b.txt,v")
    after = entries_of(wc)
    for name in names:
        check_eq(after.get(name), entries.get(name), "%s entry after %s:\n%s" % (name, args[0], out))
    _check_files_unchanged(before, args[0], out)


@test("a tag that meets a damaged old delta node changes no file")
def t_damaged_tag(r):
    _check_damaged_pair(r, ["tag", "T"])


@test("a commit that meets a damaged old delta node changes no file")
def t_damaged_commit(r):
    _check_damaged_pair(r, ["commit", "-m", "r3"])


@test("a remove -f that meets a damaged old delta node keeps the working file")
def t_damaged_remove(r):
    wc = _commit_revisions(r, "m", "a.txt", 2)
    rcs = os.path.join(r.repo, "m", "a.txt,v")
    _damage_delta(rcs, "1.1")
    entry = entries_of(wc).get("a.txt")
    check(entry is not None, "missing a.txt entry before remove -f")
    before = _snapshot_files(os.path.join(wc, "a.txt"), rcs)
    rc, out = r.cvs(["-f", "remove", "-f", "a.txt"], cwd=wc, expect_ok=False)
    _check_damaged_failure(rc, out, "remove -f", "a.txt,v")
    _check_files_unchanged(before, "remove -f", out)
    check_eq(entries_of(wc).get("a.txt"), entry, "a.txt entry after failed remove -f:\n" + out)


@test("an update -ks that meets a damaged old delta node keeps the working entry")
def t_damaged_update_ks(r):
    wc = _commit_revisions(r, "m", "a.txt", 2)
    r.cvs(["checkout", "-d", "second", "m"])
    second = os.path.join(r.wc, "second")
    write(os.path.join(second, "a.txt"), "rev 3\n")
    r.cvs(["commit", "-m", "r3", "a.txt"], cwd=second)
    path = os.path.join(wc, "a.txt")
    write(path, "local edit\n")
    rcs = os.path.join(r.repo, "m", "a.txt,v")
    _damage_delta(rcs, "1.1")
    entry = entries_of(wc).get("a.txt")
    check(entry is not None, "missing a.txt entry before update -ks")
    before = _snapshot_files(path, rcs)
    rc, out = r.cvs(["-f", "update", "-ks"], cwd=wc, expect_ok=False)
    _check_damaged_failure(rc, out, "update -ks", "a.txt,v")
    _check_files_unchanged(before, "update -ks", out)
    check_eq(entries_of(wc).get("a.txt"), entry, "a.txt entry after failed update -ks:\n" + out)


@test("a ,v file above 8 MiB keeps working")
def t_large_deltas(r):
    body = "".join("line %058d\n" % i for i in range(1, 150000))
    r.import_tree("m", {"big.txt": body + "rev 1\n"})
    wc = r.checkout("m")
    path = os.path.join(wc, "big.txt")
    for k in (2, 3):
        write(path, body + "rev %d\n" % k)
        _, out = r.cvs(["commit", "-m", "r%d" % k, "big.txt"], cwd=wc)
    size = os.path.getsize(os.path.join(r.repo, "m", "big.txt,v"))
    check(size > (8 << 20), "big.txt,v is only %d bytes:\n%s" % (size, out))
    _, out = r.cvs(["update", "-r", "1.1", "big.txt"], cwd=wc)
    content = read(path)
    check_eq(len(content), len(body) + len("rev 1\n"), "size at 1.1:\n" + out)
    check(content.endswith("\nrev 1\n"), "wrong last line at 1.1:\n" + out)
    check(content == body + "rev 1\n", "wrong content at 1.1")
    _, out = r.cvs(["-f", "log", "big.txt"], cwd=wc)
    check("total revisions: 4;" in out, "wrong revision count for big.txt:\n" + out)
    _, out = r.cvs(["update", "-A", "big.txt"], cwd=wc)
    check(read(path) == body + "rev 3\n", "wrong content after update -A:\n" + out)


def _write_long_rcs(path, count):
    from datetime import datetime, timedelta

    name = os.path.basename(path)[:-2]
    start = datetime(2001, 1, 1)
    with open(path, "wb") as f:
        f.write(b"head\t1.%d;\naccess;\nsymbols;\nlocks; strict;\ncomment\t@# @;\n\n" % count)
        for k in range(count, 0, -1):
            date = (start + timedelta(hours=k - 1)).strftime("%Y.%m.%d.%H.%M.%S")
            next_rev = "1.%d" % (k - 1) if k > 1 else ""
            node = ("\n1.%d\ndate\t%s;\tauthor test;\tstate Exp;\n"
                    "branches;\nnext\t%s;\ndeltatype\ttext;\nkopt\tkv;\n"
                    "permissions\t666;\ncommitid\t%016x;\nfilename\t%s;\n"
                    % (k, date, next_rev, 0x1000000000 + k, name))
            f.write(node.encode("ascii"))
        f.write(b"\n\ndesc\n@@\n")
        for k in range(count, 0, -1):
            delta = b"" if k == count else b"d1 1\na1 1\n"
            f.write(b"\n\n1.%d\nlog\n@r%d\n@\ntext\n@%srev %d\n@\n" % (k, k, delta, k))


@test("a no-change update reads only the head of a long delta tree")
def t_lazy_deltas(r):
    module = os.path.join(r.repo, "m")
    os.makedirs(module)
    _write_long_rcs(os.path.join(module, "big.txt,v"), 3000)
    r.cvs(["-f", "checkout", "m"])
    wc = os.path.join(r.wc, "m")
    if not check_eq(read(os.path.join(wc, "big.txt")), "rev 3000\n", "checkout of 3000 revisions"):
        return
    entry = entries_of(wc).get("big.txt", "")
    if not check(entry.startswith("/big.txt/1.3000/"), "expected big.txt at 1.3000, got %r" % entry):
        return

    before = _snapshot_files(os.path.join(wc, "big.txt"), os.path.join(module, "big.txt,v"))
    rc, out = r.cvs(["-f", "-ttt", "update", "big.txt"], cwd=wc, expect_ok=False)
    _check_files_unchanged(before, "traced update", out)
    lines = out.splitlines()
    trace = re.compile(r"\d\d:\d\d:\d\d:   -> rcsbuf_(open|fill)\((.*)\)")
    opened = None
    reading_big = False
    fills = 0
    for i, line in enumerate(lines):
        match = trace.fullmatch(line)
        if not match:
            continue
        if match.group(1) == "open":
            reading_big = re.search(r"(?:^|[/\\])big\.txt,v$", match.group(2)) is not None
            if reading_big and opened is None:
                opened = i
        elif reading_big:
            fills += 1

    start = opened or 0
    details = "%d rcsbuf_fill calls\n%s" % (fills, "\n".join(lines[start:start + 41]))
    check(rc == 0, "update exited with %d, %s" % (rc, details))
    check_eq(entries_of(wc).get("big.txt"), entry, "big.txt entry after traced update:\n" + details)
    if not check(opened is not None, "missing rcsbuf_open for big.txt,v, " + details):
        return
    check(fills >= 1, "expected at least one fill, " + details)
    check(fills <= 2, "expected at most two fills, " + details)

    r.cvs(["-f", "log", "big.txt"], cwd=wc)
    _damage_delta(os.path.join(module, "big.txt,v"), "1.1")
    before = _snapshot_files(os.path.join(wc, "big.txt"), os.path.join(module, "big.txt,v"))
    rc, out = r.cvs(["-f", "update", "big.txt"], cwd=wc, expect_ok=False)
    _check_files_unchanged(before, "update after damage to 1.1", out)
    check("not in the expected place" not in out and
          not any("big.txt,v" in line and "error" in line.lower() for line in out.splitlines()),
          "update reported an error after damage to 1.1:\n" + out)
    check(rc == 0, "update exited with %d after damage to 1.1:\n%s" % (rc, out))
    path = os.path.join(wc, "big.txt")
    if check(os.path.isfile(path), "update removed big.txt after damage to 1.1:\n" + out):
        check_eq(read(path), "rev 3000\n", "big.txt after update with damage to 1.1:\n" + out)
    check_eq(entries_of(wc).get("big.txt"), entry, "big.txt entry after update with damage to 1.1:\n" + out)
    rc, out = r.cvs(["-f", "log", "big.txt"], cwd=wc, expect_ok=False)
    _check_damaged_failure(rc, out, "log after damage to 1.1", "big.txt,v")
    _damage_delta(os.path.join(module, "big.txt,v"), "1.2999")
    before = _snapshot_files(path, os.path.join(module, "big.txt,v"))
    rc, out = r.cvs(["-f", "update", "big.txt"], cwd=wc, expect_ok=False)
    _check_files_unchanged(before, "update after damage to 1.1 and 1.2999", out)
    check("not in the expected place" not in out and
          not any("big.txt,v" in line and "error" in line.lower() for line in out.splitlines()),
          "update reported an error after damage to 1.1 and 1.2999:\n" + out)
    check(rc == 0, "update exited with %d after damage to 1.1 and 1.2999:\n%s" % (rc, out))
    if check(os.path.isfile(path), "update removed big.txt after damage to 1.1 and 1.2999:\n" + out):
        check_eq(read(path), "rev 3000\n", "big.txt after update with damage to 1.1 and 1.2999:\n" + out)
    check_eq(entries_of(wc).get("big.txt"), entry, "big.txt entry after update with damage to 1.1 and 1.2999:\n" + out)

    _damage_delta(os.path.join(module, "big.txt,v"), "1.3000")
    before = _snapshot_files(path, os.path.join(module, "big.txt,v"))
    rc, out = r.cvs(["-f", "update", "big.txt"], cwd=wc, expect_ok=False)
    _check_damaged_failure(rc, out, "update after damage to 1.3000", "big.txt,v")
    _check_files_unchanged(before, "update after damage to 1.3000", out)
    check_eq(entries_of(wc).get("big.txt"), entry, "big.txt entry after update with damage to 1.3000:\n" + out)


def _recv_exactly(sock, n):
    data = bytearray()
    while len(data) < n:
        part = sock.recv(n - len(data))
        if not part:
            raise EOFError("connection closed after %d of %d bytes" % (len(data), n))
        data += part
    return bytes(data)


def _child_rss_kb(parent_pid):
    """Resident set size, in kB, of the one child of parent_pid (Linux)."""
    children = []
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            with open("/proc/%s/stat" % name) as f:
                ppid = int(f.read().rsplit(")", 1)[1].split()[1])
        except (OSError, IndexError, ValueError):
            continue
        if ppid == parent_pid:
            children.append(name)
    if len(children) != 1:
        raise RuntimeError("expected one child of %d, found %r" % (parent_pid, children))
    with open("/proc/%s/status" % children[0]) as f:
        for line in f:
            if line.startswith("VmRSS:"):
                return int(line.split()[1])
    raise RuntimeError("no VmRSS for process %s" % children[0])


@test("a blob server starts sending a large blob without loading the whole file first")
def t_blob_server_sends_before_reading_all(r):
    if not sys.platform.startswith("linux"):
        print("          (skipped: reads /proc, Linux only)")
        return
    server_exe = os.path.join(os.path.dirname(CVS), "cafs_server")
    if not os.path.isfile(server_exe):
        print("          (skipped: no cafs_server next to cvs)")
        return

    size = 256 << 20
    head, tail = b"first bytes of the blob", b"last bytes of the blob"
    blob_hash = "ab" * 32
    blob_dir = os.path.join(r.root, "store", "blobs", blob_hash[:2], blob_hash[2:4])
    os.makedirs(blob_dir)
    # Sparse: the size is what matters, and the hole costs no disk space.
    with open(os.path.join(blob_dir, blob_hash), "wb") as f:
        f.write(head)
        f.seek(size - len(tail))
        f.write(tail)

    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()

    server = subprocess.Popen([server_exe, r.root, "on", str(port)],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    conn = None
    try:
        deadline = time.time() + 30
        while True:
            conn = socket.socket()
            # A small window, so that the server has to stop soon after we stop reading.
            conn.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 64 << 10)
            try:
                conn.connect(("127.0.0.1", port))
                break
            except OSError:
                conn.close()
                conn = None
                if server.poll() is not None or time.time() > deadline:
                    fail("cafs_server did not start listening on port %d" % port)
                    return
                time.sleep(0.1)
        conn.settimeout(120)

        check(_recv_exactly(conn, 20).startswith(b"BLOBPUSH_SERVER_V"), "no greeting from cafs_server")
        conn.sendall(b"VERS001")
        check_eq(_recv_exactly(conn, 4), b"NONE", "answer to the version of a local client")
        conn.sendall(bytes([len("store")]) + b"store")

        # the whole blob: size 0 from chunk 0
        conn.sendall(b"PULL" + b"blake3" + bytes.fromhex(blob_hash) + struct.pack("<QI", 0, 0))
        if not check_eq(_recv_exactly(conn, 4), b"TAKE", "answer to PULL"):
            return
        announced = struct.unpack("<Q", _recv_exactly(conn, 50)[38:46])[0]
        check_eq(announced, size, "blob size announced by the server")
        first = _recv_exactly(conn, 64 << 10)
        check_eq(first[:len(head)], head, "first bytes of the blob")

        # The server now waits for us to read on.  What it holds in memory is
        # what it took from the file so far.
        rss_kb = _child_rss_kb(server.pid)
        check(rss_kb < (size >> 10) // 4,
              "the server process holds %d MiB after the first 64 KiB of a %d MiB blob; "
              "it loaded the file before sending" % (rss_kb >> 10, size >> 20))

        left = size - len(first)
        last = first
        while left > 0:
            part = conn.recv(min(left, 1 << 20))
            if not part:
                break
            left -= len(part)
            last = (last + part)[-len(tail):]
        if check_eq(left, 0, "bytes of the blob that did not arrive"):
            check_eq(last, tail, "last bytes of the blob")
    finally:
        if conn is not None:
            conn.close()
        server.terminate()
        server.wait()


def main():
    global CVS, LIBDIR, VERBOSE, CURRENT, PASSED

    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--cvs", required=True, help="path to the cvs executable under test")
    ap.add_argument("--libdir", help="plugin directory, passed as the global -L option")
    ap.add_argument("--keep", action="store_true", help="do not delete the scratch directory")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    CVS = os.path.abspath(args.cvs)
    LIBDIR = os.path.abspath(args.libdir) if args.libdir else None
    VERBOSE = args.verbose

    if not os.path.exists(CVS):
        print("no such executable: " + CVS)
        return 2

    tests = [v for v in globals().values()
             if callable(v) and hasattr(v, "_test_name")]
    tests.sort(key=lambda f: f.__code__.co_firstlineno)

    scratch = tempfile.mkdtemp(prefix="cvsregress-")
    print("scratch: " + scratch)
    print()

    for fn in tests:
        CURRENT = fn._test_name
        before = len(FAILURES)
        root = os.path.join(scratch, "t%02d" % (tests.index(fn) + 1))
        os.makedirs(root)
        try:
            fn(Repo(root))
        except Exception as e:  # noqa: BLE001 - a crashing test is a failed test
            fail("raised %s: %s" % (type(e).__name__, e))
        failed_now = len(FAILURES) > before
        xreason = getattr(fn, "_xfail", None)
        if xreason:
            del FAILURES[before:]
            if failed_now:
                XFAILED.append(CURRENT)
                print("  xfail " + CURRENT)
            else:
                fail("XPASS: expected to fail but passed - remove the xfail marker (%s)" % xreason)
                print("  XPASS " + CURRENT)
        elif not failed_now:
            PASSED += 1
            print("  ok    " + CURRENT)
        else:
            print("  FAIL  " + CURRENT)
            for _, msg in FAILURES[before:]:
                # A message may quote file content the console cannot
                # encode; a failure report must never crash the run.
                text = "          " + msg.replace("\n", "\n          ")
                enc = sys.stdout.encoding or "utf-8"
                print(text.encode(enc, "backslashreplace").decode(enc))

    print()
    xf = len(XFAILED)
    print("%d passed, %d failed%s" % (
          PASSED, len(tests) - PASSED - xf,
          (", %d xfail" % xf) if xf else ""))

    if not args.keep:
        shutil.rmtree(scratch, ignore_errors=True)
    else:
        print("kept: " + scratch)

    return 0 if not FAILURES else 1


if __name__ == "__main__":
    sys.exit(main())
