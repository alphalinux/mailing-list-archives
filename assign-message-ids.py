#!/usr/bin/env python3
"""Give every message in the archives a Message-ID that is unique and stable.

public-inbox serves each message at /<inbox>/<Message-ID>/.  When a message
has no Message-ID, public-inbox makes one up from its Date and a hash of its
content, so fixing the date or body of such a message on a later reimport
changes its URL.  When several different messages share one Message-ID, which
of them answers to it depends on import order.  Either way, links into the
archive (such as the citations in the alphalinux.org wiki) break.

This script writes the IDs into the mbox files, once, so that public-inbox
never has to invent one:

  * A message without a Message-ID gets one.  Messages from marc.info carry
    an X-MARC-Message header, and their ID is derived from the MARC message
    number: <NNNN.LIST.marc@archive.invalid>.  Any other message gets an ID
    hashed from its envelope, headers and body.

  * A message whose Message-ID equals its In-Reply-To has been given its
    parent's ID by the archive it came from, and gets a synthetic one.

  * When the remaining copies of one Message-ID differ in sender, subject or
    date, the source archive assigned it to several messages and nothing
    records which of them it belongs to.  Every member of the group gets a
    synthetic ID, as html-to-mbox-alphant.py does.  Copies that agree on
    sender, subject and date are one message stored twice, and are left
    alone.

A replaced ID is kept in an X-Archive-Original-Message-ID header.  The
synthetic IDs are written into the files and never recomputed, so later
edits to a message do not change its ID, and running the script again
changes nothing.  Run it again after regenerating any mbox from its source.

The Debian, FreeBSD, Gentoo, NetBSD and OpenBSD lists are not imported into
public-inbox, since their archives are still available upstream, and are
left alone.
"""

import argparse
import hashlib
import re
import sys
from collections import defaultdict
from pathlib import Path

BASE = Path(__file__).parent

SKIP = {
    'debian-alpha-mbox', 'freebsd-alpha-mbox', 'gentoo-alpha-mbox',
    'netbsd-port-alpha-mbox', 'openbsd-alpha-mbox',
}

MSGID_RE = re.compile(rb'<([^<>\s]+)>')
MARC_RE = re.compile(rb'[?&]l=([^&\s]+)&m=(\d+)')


def inbox_of(path):
    """Name of the public-inbox the file is imported into."""
    if path.parent.name == 'axp-list-mbox' and path.name.startswith('axp-kernel-'):
        return 'axp-kernel-list'
    return path.parent.name.removesuffix('-mbox').replace('_', '-')


# The "From sender date" line PublicInbox::MboxReader splits on.
STRICT_FROM_RE = re.compile(
    rb'From \S+ +\S+ \S+ +\S+ [^\n:]+:[^\n:]+:[^\n:]+ [^\n:]+\n')
HEADER_RE = re.compile(rb'[!-9;-~]+:')


def split_mbox(data):
    """Split an mbox into messages, each a list of lines (with newlines).

    Splits where alphalinux-lists-import (alphalinux.org-server) does: on a
    strict From line, or on any other "From " line that follows a blank line
    and is followed by a header field, which the importer rewrites into a
    strict one.  Other "From " lines are unescaped body text.
    """
    lines = data.splitlines(keepends=True)
    messages = []
    for i, line in enumerate(lines):
        start = not messages or STRICT_FROM_RE.fullmatch(line) or (
            line.startswith(b'From ')
            and lines[i - 1] in (b'\n', b'\r\n')
            and i + 1 < len(lines) and HEADER_RE.match(lines[i + 1]))
        if start:
            messages.append([line])
        else:
            messages[-1].append(line)
    return messages


def is_message(chunk):
    """False for the blank lines some files start with, ahead of any message."""
    return chunk[0].startswith(b'From ')


def header_end(msg):
    for i, line in enumerate(msg):
        if i and not line.strip():
            return i
    return len(msg)


def header(msg, name):
    """Return (index, number of lines, value) of the first `name` header."""
    name = name.lower() + b':'
    end = header_end(msg)
    for i in range(1, end):
        if msg[i].lower().startswith(name):
            n = 1
            while i + n < end and msg[i + n][:1] in (b' ', b'\t'):
                n += 1
            value = b''.join(msg[i:i + n])[len(name):].strip()
            return i, n, value
    return None, 0, None


def msgid_of(value):
    if value is None:
        return None
    m = MSGID_RE.search(value)
    if m:
        return m.group(1)
    return value.strip() or None


def identity(msg):
    return tuple(header(msg, h)[2] for h in (b'from', b'subject', b'date'))


def newline_of(msg):
    return b'\r\n' if msg[0].endswith(b'\r\n') else b'\n'


class Assigner:
    def __init__(self):
        self.used = set()

    def unique(self, mid):
        base, n = mid, 1
        while mid in self.used:
            n += 1
            local, domain = base.split(b'@', 1)
            mid = local + b'-' + str(n).encode() + b'@' + domain
        self.used.add(mid)
        return mid

    def synthetic(self, msg, inbox):
        _, _, marc = header(msg, b'x-marc-message')
        m = MARC_RE.search(marc or b'')
        if m:
            local = m.group(2) + b'.' + m.group(1) + b'.marc'
        else:
            digest = hashlib.sha256(b''.join(msg)).hexdigest()[:32]
            local = digest.encode() + b'.' + inbox.encode()
        return self.unique(local + b'@archive.invalid')


def set_msgid(msg, mid, original):
    nl = newline_of(msg)
    new = [b'Message-ID: <' + mid + b'>' + nl]
    if original is not None:
        new.append(b'X-Archive-Original-Message-ID: <' + original + b'>' + nl)
    i, n, _ = header(msg, b'message-id')
    if i is None:
        msg[1:1] = new
    else:
        msg[i:i + n] = new


def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('--dry-run', action='store_true',
                    help='report what would change without writing')
    ap.add_argument('dirs', nargs='*', type=Path,
                    help='mbox directories (default: every *-mbox directory)')
    args = ap.parse_args()

    dirs = args.dirs or sorted(p for p in BASE.glob('*-mbox') if p.is_dir())
    dirs = [d for d in dirs if d.name not in SKIP]

    files = {}
    for d in dirs:
        for path in sorted(d.glob('*.mbox')):
            files[path] = split_mbox(path.read_bytes())

    assigner = Assigner()
    by_inbox = defaultdict(lambda: defaultdict(list))
    for path, messages in files.items():
        for msg in filter(is_message, messages):
            mid = msgid_of(header(msg, b'message-id')[2])
            if mid is not None:
                assigner.used.add(mid)
                by_inbox[inbox_of(path)][mid].append(msg)

    todo = []   # (path, msg, reason, original id)
    for path, messages in files.items():
        for msg in filter(is_message, messages):
            _, _, value = header(msg, b'message-id')
            mid = msgid_of(value)
            if mid is None:
                todo.append((path, msg, 'missing', None))
            elif mid == msgid_of(header(msg, b'in-reply-to')[2]):
                todo.append((path, msg, 'parent', mid))

    parent_copies = {id(t[1]) for t in todo if t[2] == 'parent'}
    for path, messages in files.items():
        inbox = inbox_of(path)
        for msg in filter(is_message, messages):
            if id(msg) in parent_copies:
                continue
            mid = msgid_of(header(msg, b'message-id')[2])
            if mid is None:
                continue
            group = [m for m in by_inbox[inbox][mid] if id(m) not in parent_copies]
            if len(group) > 1 and len({identity(m) for m in group}) > 1:
                todo.append((path, msg, 'shared', mid))

    counts = defaultdict(lambda: defaultdict(int))
    changed = set()
    for path, msg, reason, original in todo:
        mid = assigner.synthetic(msg, inbox_of(path))
        set_msgid(msg, mid, original)
        counts[path.parent.name][reason] += 1
        changed.add(path)

    for d in sorted(counts):
        c = counts[d]
        print(f"{d:30} missing={c['missing']:6} parent's={c['parent']:5} "
              f"shared={c['shared']:5}")
    print(f'{len(todo)} messages given IDs in {len(changed)} files')

    if args.dry_run:
        return
    for path in sorted(changed):
        path.write_bytes(b''.join(b''.join(m) for m in files[path]))


if __name__ == '__main__':
    sys.exit(main())
