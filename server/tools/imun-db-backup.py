#!/usr/bin/env python3
"""Daily imun DB backup via SQLite backup API (WAL-safe).

Keeps the newest 7 imun-auto-*.db in /opt/imun/data/backups.
Only files matching that exact pattern are rotated; manual
backups (imun-YYYYMMDD-HHMM.db) are never touched.

Hardened 2026-12-28 (deep-dig round 3): write to a temp file,
scrub admin sessions/activation like the admin manual backup,
integrity-check, and only then atomically rename into place --
a crash mid-backup used to leave a half file that counted
toward the 7 kept and could evict a good backup. Rotation
runs only after a verified backup lands. -wal/-shm siblings
are removed (root-owned leftovers blocked the app uid from
opening the backup later).

Round 4: flock so overlapping cron/manual runs cannot race the
same temp/rotation, and VACUUM after the scrub -- DELETE alone
leaves the scrubbed session rows recoverable in free pages of
the backup file.

Round 5: after the verified local backup lands, copy it to the
NAS archive (/mnt/nas-music/imun-backups, newest 7 kept there
too) -- local-only backups die with the server disk. A NAS
copy failure never fails the local backup; it prints and the
next run retries with its own file.
"""
import fcntl
import glob
import os
import shutil
import sqlite3
import time

SRC = '/opt/imun/data/imun.db'
DST_DIR = '/opt/imun/data/backups'
NAS_DIR = '/mnt/nas-music/imun-backups'
KEEP = 7


def main():
    os.makedirs(DST_DIR, exist_ok=True)
    # One backup at a time: a manual run overlapping the cron
    # run raced the temp file and rotation (each could rotate
    # away the other's just-landed backup).
    lock_handle = open(os.path.join(DST_DIR, '.backup.lock'), 'a+')
    try:
        fcntl.flock(lock_handle.fileno(),
                    fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print('another backup is running; skipping')
        return
    try:
        _backup()
    finally:
        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)
        lock_handle.close()


def _backup():
    stamp = time.strftime('%Y%m%d-%H%M%S')
    dst = os.path.join(DST_DIR, f'imun-auto-{stamp}.db')
    tmp = dst + '.tmp'
    for suffix in ('', '-wal', '-shm'):
        try:
            os.remove(tmp + suffix)
        except FileNotFoundError:
            pass
    src = sqlite3.connect(f'file:{SRC}?mode=ro', uri=True)
    try:
        out = sqlite3.connect(tmp)
        try:
            src.backup(out)
            # Same scrub as the admin manual backup: a backup
            # must not resurrect live admin sessions.
            for statement in (
                    'DELETE FROM imun_admin_sessions',
                    "UPDATE imun_operator SET "
                    "activation_digest='', valid_until=0"):
                try:
                    out.execute(statement)
                except sqlite3.OperationalError:
                    pass
            out.commit()
            # Purge the scrubbed rows from free pages: without
            # VACUUM the deleted session/activation bytes stay
            # recoverable in the backup file.
            out.execute('VACUUM')
            verdict = out.execute(
                'PRAGMA integrity_check').fetchone()[0]
            if verdict != 'ok':
                raise SystemExit(f'integrity_check failed: {verdict}')
            out.execute('PRAGMA journal_mode=DELETE')
        finally:
            out.close()
    finally:
        src.close()
    for suffix in ('-wal', '-shm'):
        try:
            os.remove(tmp + suffix)
        except FileNotFoundError:
            pass
    os.chmod(tmp, 0o600)
    os.chown(tmp, 10001, 996)
    os.replace(tmp, dst)
    autos = sorted(glob.glob(os.path.join(DST_DIR, 'imun-auto-*.db')))
    for old in autos[:-KEEP]:
        for suffix in ('', '-wal', '-shm'):
            try:
                os.remove(old + suffix)
            except FileNotFoundError:
                pass
    print(dst, os.path.getsize(dst))
    _copy_to_nas(dst)


def _copy_to_nas(dst):
    try:
        if not os.path.isdir('/mnt/nas-music'):
            print('nas archive not mounted; skipping NAS copy')
            return
        os.makedirs(NAS_DIR, exist_ok=True)
        nas_dst = os.path.join(NAS_DIR, os.path.basename(dst))
        nas_tmp = nas_dst + '.tmp'
        shutil.copyfile(dst, nas_tmp)
        os.chmod(nas_tmp, 0o600)
        # Verify size before the atomic rename: a truncated
        # CIFS copy must not count toward the 7 kept.
        if os.path.getsize(nas_tmp) != os.path.getsize(dst):
            os.remove(nas_tmp)
            print('nas copy size mismatch; discarded')
            return
        os.replace(nas_tmp, nas_dst)
        # CIFS mounts can ignore chmod (forceuid/file_mode):
        # verify the landed mode and warn loudly instead of
        # assuming 0600 held on the archive (dig round 8).
        # A warning, not a failure: the local backup is the
        # primary, and the copy still beats no copy.
        mode = os.stat(nas_dst).st_mode & 0o777
        if mode != 0o600:
            print(f'WARNING nas backup mode is {mode:04o}, '
                  f'expected 0600: {nas_dst}')
        autos = sorted(glob.glob(
            os.path.join(NAS_DIR, 'imun-auto-*.db')))
        for old in autos[:-KEEP]:
            try:
                os.remove(old)
            except FileNotFoundError:
                pass
        print(nas_dst, os.path.getsize(nas_dst))
    except OSError as exc:
        print(f'nas copy failed (local backup ok): {exc}')


if __name__ == '__main__':
    main()
