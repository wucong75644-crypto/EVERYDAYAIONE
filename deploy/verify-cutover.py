"""Verify the incompatible writer migration batch, using only catalog and ledger reads."""
import hashlib
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path('/var/www/everydayai')
BATCH = 'd2256002677ca1be9493c9189bbd533cb033bf98c6e57ecfa8c92d759f05c494'
PROBE = '1bf037732ad1ed1577e66d42661f87ae352096e3393123623748c3ba076d49f9'
SOURCE = (
    ('public.transition_change_set(uuid,uuid,text,text,text,text,text,jsonb)',
     '764d0894cbd8090120206b8b4630cc32e13d7bcabce7683443b190db3152262a'),
    ('public.commit_scheduled_task_changeset(uuid,uuid,uuid,uuid,text,bigint,jsonb,text)',
     '3601f3707b2b6d1c2e582ec1007cdaae3a4c356e4dec248a944d74593427a9cf'),
)


def require(value, message):
    if not value:
        raise ValueError(message)


def batch(root, paths):
    require(len(paths) == len(set(paths)) == 14, 'migration count')
    checks = {}
    for name in paths:
        require(re.fullmatch(r'backend/migrations/[0-9]{3}_[a-z0-9_]+\.sql', name), 'migration path')
        file = root / name
        require(not file.is_symlink() and file.is_file(), 'migration file')
        checks[name] = hashlib.sha256(file.read_bytes()).hexdigest()
    manifest = ''.join(f'{sha}  {name}\n' for name, sha in checks.items())
    require(hashlib.sha256(manifest.encode()).hexdigest() == BATCH, 'migration order or checksum')
    return checks


def ledger(database, paths):
    # The app role need not have SELECT on the deployment ledger.
    names = ','.join("'" + name + "'" for name in paths)
    result = subprocess.run(
        ['sudo', '-n', '-u', 'postgres', 'psql', '-XAtq', '-v', 'ON_ERROR_STOP=1',
         '-d', database, '-c', 'BEGIN READ ONLY; SELECT migration_path,checksum FROM '
         f'public.deployment_schema_migrations WHERE migration_path IN ({names}); COMMIT;'],
        check=True, text=True, capture_output=True, timeout=15)
    return dict(line.split('|') for line in result.stdout.splitlines())


def verify(phase, digest, paths):
    import psycopg
    from dotenv import dotenv_values

    require(phase in ('before', 'synced', 'resume', 'after') and digest == BATCH, 'batch identity')
    require(len(set(paths)) == len(paths) == 14 and all(
        re.fullmatch(r'backend/migrations/[0-9]{3}_[a-z0-9_]+\.sql', name) for name in paths
    ), 'migration list')
    if phase == 'synced':
        batch(ROOT, paths)
        probe = ROOT / 'backend/core/release_probe.sql'
        meta = probe.lstat()
        require(probe.is_file() and not probe.is_symlink() and meta.st_nlink == 1
                and not meta.st_mode & 0o022 and meta.st_uid == probe.with_name('release_pool.py').stat().st_uid
                and hashlib.sha256(probe.read_bytes()).hexdigest() == PROBE, 'probe identity')
        return
    config = dotenv_values(ROOT / 'backend/.env')
    with psycopg.connect(config['DATABASE_URL'], connect_timeout=10) as connection:
        connection.execute('SET TRANSACTION READ ONLY')
        connection.execute("SET LOCAL statement_timeout = '10s'")
        database, role_ok = connection.execute("""
            SELECT current_database(), current_user=session_user AND current_user='everydayai'
                AND NOT rolsuper AND NOT rolbypassrls FROM pg_roles WHERE rolname=current_user
        """).fetchone()
        require(role_ok, 'app role')
        applied = ledger(database, paths)
        if phase in ('before', 'resume'):
            privileges, = connection.execute("""
                SELECT has_schema_privilege(current_user,'public','CREATE')
                    AND has_table_privilege(current_user,'public.deployment_schema_migrations','SELECT')
                    AND has_function_privilege(current_user,'pg_catalog.gen_random_uuid()','EXECUTE')
                    AND NOT pg_has_role(current_user,'everydayai_owner','MEMBER')
                    AND (SELECT count(*)=4 FROM pg_roles WHERE rolname IN
                         ('everydayai_worker','everydayai_runtime','everydayai_wecom_runtime','everydayai_sync'))
            """).fetchone()
            require(privileges, 'missing deployment or application privileges')
        if phase == 'resume' and applied:
            checks = batch(ROOT, paths)
            require(applied == {name: checks[name] for name in paths[:len(applied)]}, 'ledger gap')
        if phase in ('before', 'resume') and (not applied or phase == 'resume' and len(applied) < len(paths)):
            for signature, digest in SOURCE:
                valid, = connection.execute("""
                    SELECT proowner IN ('everydayai'::regrole,'everydayai_owner'::regrole)
                        AND has_schema_privilege(proowner,'public','CREATE')
                        AND NOT prosecdef AND proacl IS NOT NULL
                        AND has_function_privilege(current_user,oid,'EXECUTE')
                        AND NOT EXISTS (SELECT FROM aclexplode(proacl)
                            WHERE grantee NOT IN (proowner,'everydayai'::regrole)
                               OR grantor <> proowner OR is_grantable)
                        AND encode(sha256(convert_to(pg_get_functiondef(oid),'UTF8')),'hex')=%s
                    FROM pg_proc WHERE oid=%s::regprocedure
                """, (digest, signature)).fetchone()
                require(valid, '410 source or ACL')
            return
        require(applied == batch(ROOT, paths), 'incomplete or changed ledger')
        probe = (ROOT / 'backend/core/release_probe.sql').read_bytes()
        require(hashlib.sha256(probe).hexdigest() == PROBE, 'probe identity')
        result, = connection.execute(probe.decode()).fetchone()
        require(result['ok'] is True, 'application RPC or permission mismatch')


if __name__ == '__main__':
    try:
        if sys.argv[1] == 'manifest':
            batch(Path.cwd(), sys.argv[2:])
            print(BATCH)
        else:
            verify(sys.argv[1], sys.argv[2], sys.argv[3:])
            print('Migration checks passed:', sys.argv[1])
    except Exception as exc:
        raise SystemExit('Migration verification failed: ' + type(exc).__name__) from None
