import contextlib
import io
import json
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_monitor.accounting import rollup, rollup_identity
from agent_monitor.ingestion.project_identity import (
    ProjectIdentityStore, PROJECT_IDENTITY_SCHEMA, PROJECT_IDENTITY_BLOCKER_SCHEMA,
)
from agent_monitor.ingestion.project_recovery import blocker_evidence


class ProjectRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = ProjectIdentityStore(self.root / 'project_identity.db')
        self.paths = ['/work/mixed', '/work/unique']
        with contextlib.closing(sqlite3.connect(self.store.path)) as conn, conn:
            conn.execute(PROJECT_IDENTITY_SCHEMA)
            conn.execute(PROJECT_IDENTITY_BLOCKER_SCHEMA)
            for path in self.paths:
                conn.execute('INSERT INTO project_identity_blocker VALUES (?,?,?,?,?,?,?)',
                             (path, 'unreconciled_remote', 'github.com/upstream/repo', None,
                              '2026-09-29T00:00:00+00:00', '2026-12-09T00:00:00+00:00', 'active'))
        with contextlib.closing(sqlite3.connect(self.root / 'rollup.db')) as conn, conn:
            conn.executescript(rollup.SCHEMA)
            conn.execute("INSERT INTO rollup_meta VALUES ('bucket_timezone', ?)", (rollup.BUCKET_TIMEZONE_NAME,))
        with rollup.rollup_lock(self.root / 'rollup.db'):
            pass
        self.archive = self.root / 'usage_archive.sqlite3'
        with contextlib.closing(sqlite3.connect(self.archive)) as conn, conn:
            conn.executescript('''CREATE TABLE usage_events(dedup_key TEXT PRIMARY KEY,entry TEXT);
                CREATE TABLE prepared_usage(dedup_key TEXT PRIMARY KEY,entry TEXT,attributed INTEGER);
                CREATE TABLE archive_meta(key TEXT PRIMARY KEY,value TEXT);
                CREATE TABLE source_files_v2(file_id INTEGER PRIMARY KEY,path TEXT);
                CREATE TABLE file_observations_v2(file_id INTEGER,position INTEGER,dedup_key TEXT,entry TEXT);''')
            conn.execute("INSERT INTO archive_meta VALUES ('history_authoritative_from','2026-09-10')")
            for n, (path, remote) in enumerate([(self.paths[0], 'git@github.com:upstream/repo.git'),
                                               (self.paths[0], 'https://user:SECRET@github.com/personal/repo.git?secret=SECRET'),
                                               (self.paths[1], 'git@github.com:personal/unique.git')]):
                key = str(n)
                raw = dict(project=path, timestamp='2026-09-29T01:00:00+00:00',
                           input_tokens=10, output_tokens=2, cache_creation_tokens=0,
                           cache_read_tokens=3, cost_usd=None)
                conn.execute('INSERT INTO usage_events VALUES (?,?)', (key, json.dumps(raw)))
                conn.execute('INSERT INTO prepared_usage VALUES (?,?,0)',
                             (key, json.dumps({'b': ['2026-09-29', 'codex', 'model', path],
                                               'v': [10, 2, 0, 3, 1, None if n == 1 else 1.25], 'o': {}})))
                source = self.root / ('source-%d.jsonl' % n)
                source.write_text(json.dumps({'type': 'session_meta', 'payload': {
                    'cwd': path, 'git': {'repository_url': remote}}}) + '\nSECRET TRANSCRIPT\n')
                conn.execute('INSERT INTO source_files_v2 VALUES (?,?)', (n, str(source)))
                conn.execute('INSERT INTO file_observations_v2 VALUES (?,0,?,?)', (n, key, json.dumps(raw)))
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(rollup_identity.ingestion, 'IDENTITY_STORE', self.store).start()
        mock.patch.object(self.store, 'resolve_project', return_value=('github.com/personal/repo', 'remote')).start()

    def cli(self, args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = rollup_identity.main(args)
        return code, out.getvalue(), err.getvalue()

    def isolated_cli(self, args):
        # Keep stderr scoped to the command, including warnings from its dependencies.
        bootstrap = (
            "import sys\n"
            "from agent_monitor.accounting import rollup_identity\n"
            "from agent_monitor.ingestion.project_identity import ProjectIdentityStore\n"
            "rollup_identity.ingestion.IDENTITY_STORE = ProjectIdentityStore(sys.argv[1])\n"
            "sys.exit(rollup_identity.main(sys.argv[2:]))\n"
        )
        result = subprocess.run(
            [sys.executable, '-W', 'default::ResourceWarning', '-c', bootstrap, str(self.store.path), *args],
            cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=30,
        )
        return result.returncode, result.stdout, result.stderr

    def test_blockers_explains_both_sources_and_unknown_price_without_transcript(self):
        code, out, err = self.cli(['blockers', '--path', self.paths[0]])
        out += self.cli(['blockers', '--path', self.paths[1]])[1]
        self.assertEqual(code, 1)
        self.assertIn('2 entries', out)
        self.assertIn('30 tokens', out)
        self.assertIn('1 unpriced', out)
        self.assertIn('github.com/upstream/repo', out)
        self.assertIn('github.com/personal/repo', out)
        self.assertIn('Multiple recorded repository origins', out)
        self.assertIn('github.com/personal/unique', out)
        self.assertNotIn('SECRET', out + err)

    def test_direct_preview_apply_keeps_other_blocker_and_history(self):
        before = {p: p.read_bytes() for p in (self.archive, self.root / 'rollup.db')}
        args = ['recover-reviewed', '--path', self.paths[0], '--project', 'github.com/personal/repo']
        code, out, err = self.isolated_cli(args)
        self.assertEqual((code, err), (0, ''))
        command = next(line.strip() for line in out.splitlines() if line.strip().startswith('agent-monitor rollup recover-reviewed'))
        self.assertIn('--expected-blocker', command)
        self.assertIsNone(self.store.stored_identity(self.paths[0]))
        code, out, err = self.isolated_cli(shlex.split(command)[2:])
        self.assertEqual((code, err), (0, ''))
        self.assertEqual(self.store.stored_identity(self.paths[0]), 'github.com/personal/repo')
        self.assertEqual([b['source_path'] for b in self.store.list_blockers()], [self.paths[1]])
        self.assertEqual({p: p.read_bytes() for p in before}, before)

    def test_apply_without_preview_and_changed_blocker_are_refused(self):
        args = ['recover-reviewed', '--path', self.paths[0], '--project', 'github.com/personal/repo']
        code, _, err = self.isolated_cli(args + ['--apply'])
        self.assertEqual(code, 2)
        self.assertIn('RECOVERY REFUSED:', err)
        code, out, err = self.cli(args)
        command = next(line.strip() for line in out.splitlines() if line.strip().startswith('agent-monitor rollup recover-reviewed'))
        with contextlib.closing(sqlite3.connect(self.store.path)) as conn, conn:
            conn.execute("UPDATE project_identity_blocker SET resolved_candidate='github.com/changed/repo' WHERE source_path=?", (self.paths[0],))
        self.assertEqual(self.cli(shlex.split(command)[2:])[0], 2)
        self.assertIsNone(self.store.stored_identity(self.paths[0]))

    def test_missing_archive_and_source_are_unknown_not_zero(self):
        (self.root / 'source-0.jsonl').unlink()
        code, out, _ = self.cli(['blockers', '--path', self.paths[0]])
        self.assertIn('1 source header(s) unavailable', out)
        self.archive.unlink()
        code, out, _ = self.cli(['blockers', '--path', self.paths[0]])
        self.assertEqual(code, 1)
        self.assertIn('Retained usage: unavailable', out)
        self.assertNotIn('0 entries', out)

    def test_single_path_limits_evidence_to_selected_blocker(self):
        code, out, _ = self.cli(['blockers', '--path', self.paths[1]])
        self.assertEqual(code, 1)
        self.assertIn(self.paths[1], out)
        self.assertNotIn(self.paths[0], out)

    def test_default_listing_does_not_read_source_evidence(self):
        with mock.patch.object(rollup_identity, 'blocker_evidence', side_effect=AssertionError('source read')):
            self.assertEqual(self.cli(['blockers'])[0], 1)

    def test_matching_old_false_blocker_recovers_once_without_rewriting_history(self):
        path, project = self.paths[1], 'github.com/personal/unique'
        with contextlib.closing(sqlite3.connect(self.store.path)) as conn, conn:
            conn.execute('UPDATE project_identity_blocker SET resolved_candidate=? WHERE source_path=?', (project, path))
        before = {p: p.read_bytes() for p in (self.archive, self.root / 'rollup.db')}
        with mock.patch.object(self.store, 'resolve_project', return_value=(project, 'remote')):
            self.store.reconsider_legacy_blocker(path)
            self.assertEqual(self.store.identify_project(path, {}), project)
            with mock.patch('agent_monitor.ingestion.project_recovery.blocker_evidence', side_effect=AssertionError('repeat read')):
                self.assertEqual(self.store.identify_project(path, {}), project)
        self.assertEqual({p: p.read_bytes() for p in before}, before)
        self.assertEqual([b['source_path'] for b in self.store.list_blockers()], [self.paths[0]])

    def test_mixed_or_missing_old_evidence_requires_review_without_repeat_reads(self):
        for missing in (False, True):
            with self.subTest(missing=missing):
                with contextlib.closing(sqlite3.connect(self.store.path)) as conn, conn:
                    conn.execute("UPDATE project_identity_blocker SET reason='unreconciled_remote', resolved_candidate='github.com/personal/repo'")
                if missing:
                    (self.root / 'source-0.jsonl').unlink()
                self.store.reconsider_legacy_blocker(self.paths[0])
                self.assertEqual(self.store.list_blockers()[0]['reason'], 'historical_identity_review_required')
                with mock.patch('agent_monitor.ingestion.project_recovery.blocker_evidence', side_effect=AssertionError('repeat read')):
                    self.store.reconsider_legacy_blocker(self.paths[0])
                    with self.assertRaisesRegex(Exception, 'explicit recovery'):
                        self.store.identify_project(self.paths[0], {})

    def test_read_only_resolution_never_reconsiders_or_writes_old_blocker(self):
        before = self.store.path.read_bytes()
        with mock.patch('agent_monitor.ingestion.project_recovery.blocker_evidence', side_effect=AssertionError('source read')):
            with self.assertRaisesRegex(Exception, 'explicit recovery'):
                self.store.resolve(self.paths[0], {}, persist=False)
        self.assertEqual(self.store.path.read_bytes(), before)

    def test_changed_candidate_and_direct_history_conflict_require_explicit_review(self):
        path, project = self.paths[1], 'github.com/personal/unique'
        with mock.patch.object(self.store, 'resolve_project', return_value=(project, 'remote')):
            with mock.patch('agent_monitor.ingestion.project_recovery.blocker_evidence', side_effect=AssertionError('changed candidate')):
                self.store.reconsider_legacy_blocker(path)
            self.assertIsNone(self.store.stored_identity(path))
            with contextlib.closing(sqlite3.connect(self.store.path)) as conn, conn:
                conn.execute("UPDATE project_identity_blocker SET reason='unreconciled_remote',resolved_candidate=? WHERE source_path=?", (project, path))
            with contextlib.closing(sqlite3.connect(self.root / 'rollup.db')) as conn, conn:
                for key in (path, project):
                    conn.execute("INSERT INTO daily_rollup(date,agent_id,project,model) VALUES ('2026-06-13','codex',?,'unknown')", (key,))
            with mock.patch('agent_monitor.ingestion.project_recovery.blocker_evidence', side_effect=AssertionError('direct conflict')):
                self.store.reconsider_legacy_blocker(path)
            self.assertIsNone(self.store.stored_identity(path))
            self.assertEqual(next(b for b in self.store.list_blockers() if b['source_path'] == path)['reason'], 'historical_identity_review_required')

    def test_existing_choice_is_never_replaced_by_legacy_recheck(self):
        with contextlib.closing(sqlite3.connect(self.store.path)) as conn, conn:
            conn.execute('INSERT INTO project_identity VALUES (?,?,?)', (self.paths[0], 'chosen-work-project', 'legacy'))
        self.store.reconsider_legacy_blocker(self.paths[0])
        self.assertEqual(self.store.stored_identity(self.paths[0]), 'chosen-work-project')

    def test_limit_and_invalid_headers_stay_incomplete(self):
        evidence = blocker_evidence(self.store, self.paths[0], source_limit=1)
        self.assertEqual(evidence['source_omitted'], 1)
        self.assertEqual(sum(evidence['origins'].values()), 1)
        (self.root / 'source-0.jsonl').write_text('x' * 65537 + '\n')
        (self.root / 'source-1.jsonl').write_text(json.dumps({'type': 'session_meta', 'payload': {
            'cwd': '/different', 'git': {'repository_url': 'git@github.com:wrong/repo.git'}}}))
        evidence = blocker_evidence(self.store, self.paths[0])
        self.assertEqual(evidence['source_unavailable'], 2)
        self.assertEqual(evidence['origins'], {})

    def test_project_selection_is_bound_but_last_seen_does_not_expire_preview(self):
        args = ['recover-reviewed', '--path', self.paths[0], '--project', 'github.com/personal/repo']
        _, out, _ = self.cli(args)
        command = shlex.split(next(line.strip() for line in out.splitlines()
                                  if line.strip().startswith('agent-monitor rollup recover-reviewed')))[2:]
        changed = command.copy()
        changed[changed.index('--project') + 1] = 'github.com/other/repo'
        self.assertEqual(self.cli(changed)[0], 2)
        with contextlib.closing(sqlite3.connect(self.store.path)) as conn, conn:
            conn.execute("UPDATE project_identity_blocker SET last_seen='later'")
        self.assertEqual(self.cli(command)[0], 0)

    def test_legacy_prepared_amount_and_read_only_evidence(self):
        with contextlib.closing(sqlite3.connect(self.archive)) as conn, conn:
            conn.execute('UPDATE prepared_usage SET entry=? WHERE dedup_key=?',
                         (json.dumps({'cost_usd': 2.5}), '0'))
        before = {p: p.read_bytes() for p in (self.store.path, self.archive, self.root / 'rollup.db')}
        evidence = blocker_evidence(self.store, self.paths[0])
        self.assertEqual(evidence['usage']['known_cost'], 2.5)
        self.assertEqual(evidence['usage']['priced'], 1)
        self.assertEqual({p: p.read_bytes() for p in before}, before)

    def test_non_ascii_path_uses_sqlite_json_spelling(self):
        path = '/work/项目'
        with contextlib.closing(sqlite3.connect(self.archive)) as conn, conn:
            row = json.loads(conn.execute("SELECT entry FROM usage_events WHERE dedup_key='0'").fetchone()[0])
            row['project'] = path
            conn.execute("UPDATE usage_events SET entry=? WHERE dedup_key='0'", (json.dumps(row),))
        self.assertEqual(blocker_evidence(self.store, path)['usage']['entries'], 1)


if __name__ == '__main__':
    unittest.main()
