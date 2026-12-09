"""Upgrade legacy identity blockers through the normal committed collection path."""
import json
import sqlite3
import unittest
from contextlib import closing
from datetime import datetime, timezone
from unittest import mock

from agent_monitor.accounting import rollup
from agent_monitor.ingestion.project_identity import PROJECT_IDENTITY_SCHEMA, PROJECT_IDENTITY_BLOCKER_SCHEMA
from agent_monitor.ingestion.usage_archive import UsageArchive
from agent_monitor.ingestion import usage_loader
from tests import test_managed_codex_profiles as fixtures
from tests.test_metric_accounting import meta, count


class ProjectAttributionUpgradeTests(unittest.TestCase):
    def setUp(self):
        fixtures.ManagedCodexTests.setUp(self)  # Includes an exercised real-source access guard.
        self.sessions = self.default / 'sessions'
        self.sessions.mkdir(parents=True)
        self.path = '/work/new-repo'
        self.project = 'github.com/owner/new-repo'
        self.db = self.root / 'rollup.db'
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.executescript(rollup.SCHEMA)
            conn.execute("INSERT INTO rollup_meta VALUES ('bucket_timezone',?)", (rollup.BUCKET_TIMEZONE_NAME,))
            conn.execute("INSERT INTO rollup_meta VALUES ('usage_rollup_schema',?)", (str(rollup.USAGE_ROLLUP_SCHEMA_VERSION),))
            conn.execute('INSERT INTO rollup_meta VALUES (?,?)', (rollup.USAGE_ROLLUP_AUTHORITY_FLOOR_KEY, '2026-06-13'))
            conn.execute("INSERT INTO daily_rollup(date,agent_id,project,model,input_tokens) VALUES ('2026-06-13','codex','old-unrelated','unknown',100)")
            conn.execute("INSERT INTO daily_usage_rollup(date,agent_id,model,input_tokens) VALUES ('2026-06-13','codex','unknown',100)")
        with closing(sqlite3.connect(self.loader.identity_store.path)) as conn, conn:
            conn.execute(PROJECT_IDENTITY_SCHEMA)
            conn.execute(PROJECT_IDENTITY_BLOCKER_SCHEMA)
            conn.execute('INSERT INTO project_identity_blocker VALUES (?,?,?,?,?,?,?)',
                         (self.path, 'unreconciled_remote', self.project, None, 'first', 'last', 'active'))
        archive = UsageArchive(self.root / 'usage_archive.sqlite3')
        archive.collect([], None, None, [], usage_loader.USAGE_TIMEZONE,
                        now=datetime(2026, 9, 8, tzinfo=timezone.utc))
        self.stack.enter_context(mock.patch.object(self.loader.identity_store, 'resolve_project', return_value=(self.project, 'remote')))
        self.stack.enter_context(mock.patch('agent_monitor.accounting.pricing_fetcher.get_pricing', return_value={}))

    def source(self, name, origin=None, date='2026-10-09'):
        header, event = meta(name), count(100)
        header['payload'].update(cwd=self.path, git={'repository_url': 'https://' + (origin or self.project) + '.git'})
        event['timestamp'] = date + 'T12:00:00Z'
        (self.sessions / (name + '.jsonl')).write_text(json.dumps(header) + '\n' + json.dumps(event) + '\n')

    def collect_rollup(self):
        return rollup.run(db_path=self.db, entries_loader=self.loader.load_rollup_entries,
                          now=lambda: datetime(2026, 12, 9, tzinfo=timezone.utc))

    def test_committed_unique_origins_recover_on_next_warm_cycle_and_freeze_old_rows(self):
        self.source('old', date='2026-06-13')
        self.source('new')
        self.collect_rollup()
        self.assertEqual(self.loader.identity_store.stored_identity(self.path), self.project)
        with mock.patch.object(self.loader, 'parse_usage_file', side_effect=AssertionError('warm reparse')), \
                mock.patch('agent_monitor.ingestion.project_recovery.blocker_evidence', side_effect=AssertionError('repeat evidence')):
            self.collect_rollup()
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute("SELECT project,input_tokens FROM daily_rollup WHERE date='2026-06-13'").fetchall(), [('old-unrelated', 100)])
            self.assertEqual(conn.execute("SELECT input_tokens FROM daily_usage_rollup WHERE date='2026-06-13'").fetchall(), [(100,)])
            self.assertEqual(conn.execute("SELECT project FROM daily_rollup WHERE date='2026-10-09'").fetchall(), [(self.project,)])

    def test_newly_committed_mixed_origin_is_not_missed_and_never_reinspected(self):
        self.source('one')
        self.source('two', origin='github.com/upstream/new-repo')
        self.collect_rollup()
        self.assertIsNone(self.loader.identity_store.stored_identity(self.path))
        self.assertEqual(self.loader.identity_store.list_blockers()[0]['reason'], 'historical_identity_review_required')
        with mock.patch('agent_monitor.ingestion.project_recovery.blocker_evidence', side_effect=AssertionError('repeat evidence')):
            self.collect_rollup()

    def test_unrelated_parse_error_does_not_veto_committed_path_recovery(self):
        self.source('one')
        header = meta('unrelated')
        header['payload']['cwd'] = '/work/unrelated'
        (self.sessions / 'unrelated.jsonl').write_text(json.dumps(header) + '\n{malformed\n')
        self.collect_rollup()
        self.assertEqual(self.loader.identity_store.stored_identity(self.path), self.project)
        with mock.patch('agent_monitor.ingestion.project_recovery.blocker_evidence', side_effect=AssertionError('repeat evidence')):
            self.collect_rollup()
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute("SELECT project FROM daily_rollup WHERE date='2026-10-09'").fetchall(), [(self.project,)])

    def test_zero_blockers_never_inspects_repository_headers(self):
        with closing(sqlite3.connect(self.loader.identity_store.path)) as conn, conn:
            conn.execute('DELETE FROM project_identity_blocker')
        self.source('new')
        with mock.patch('agent_monitor.ingestion.project_recovery.blocker_evidence', side_effect=AssertionError('no legacy blocker')):
            self.collect_rollup()
        self.assertEqual(self.loader.identity_store.stored_identity(self.path), self.project)

    def test_proven_new_source_passes_read_only_and_write_amid_many_legacy_names(self):
        with closing(sqlite3.connect(self.loader.identity_store.path)) as conn, conn:
            conn.execute('DELETE FROM project_identity_blocker')
        with closing(sqlite3.connect(self.db)) as conn, conn:
            for n in range(18):
                conn.execute("INSERT INTO daily_rollup(date,agent_id,project,model) VALUES ('2026-06-13','codex',?,'unknown')", ('unrelated-%d' % n,))
        self.source('new')
        before = self.loader.identity_store.path.read_bytes()
        checked = self.loader.load_all_entries(read_only=True, diagnostic=True)
        self.assertEqual(checked.blocked_sources, [])
        self.assertEqual({entry.project for entry in checked}, {self.project})
        self.assertEqual(self.loader.identity_store.path.read_bytes(), before)
        self.collect_rollup()
        self.assertEqual(self.loader.identity_store.stored_identity(self.path), self.project)

    def test_retained_assignment_prevents_relabel_after_identity_loss_and_header_change(self):
        self.assert_retained_assignment_prevents_relabel(False)

    def test_existing_destination_name_does_not_override_retained_path_assignment(self):
        self.assert_retained_assignment_prevents_relabel(True)

    def assert_retained_assignment_prevents_relabel(self, existing_destination):
        with closing(sqlite3.connect(self.loader.identity_store.path)) as conn, conn:
            conn.execute('DELETE FROM project_identity_blocker')
        self.source('one')
        self.collect_rollup()
        changed = 'github.com/owner/changed'
        if existing_destination:
            with closing(sqlite3.connect(self.db)) as conn, conn:
                conn.execute("INSERT INTO daily_rollup(date,agent_id,project,model,input_tokens) VALUES ('2026-06-13','codex',?,'unknown',1)", (changed,))
        self.source('one', origin=changed)
        with closing(sqlite3.connect(self.loader.identity_store.path)) as conn, conn:
            conn.execute('DELETE FROM project_identity')
            conn.execute('INSERT INTO project_identity VALUES (?,?,?)', ('/another/checkout', self.project, 'remote'))
            conn.execute('INSERT INTO project_identity VALUES (?,?,?)', ('/historical/checkout', 'old-unrelated', 'remote'))
        self.loader.identity_store.project_cache.clear()
        with mock.patch.object(self.loader.identity_store, 'resolve_project', return_value=(changed, 'remote')):
            self.collect_rollup()
            self.collect_rollup()
        self.assertIsNone(self.loader.identity_store.stored_identity(self.path))
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute("SELECT project FROM daily_rollup WHERE date='2026-10-09'").fetchall(), [(self.project,)])

    def test_missing_retained_source_is_not_covered_by_one_new_matching_header(self):
        with closing(sqlite3.connect(self.loader.identity_store.path)) as conn, conn:
            conn.execute('DELETE FROM project_identity_blocker')
        self.source('old')
        self.collect_rollup()
        (self.sessions / 'old.jsonl').unlink()
        self.source('new', origin='github.com/owner/changed')
        with closing(sqlite3.connect(self.loader.identity_store.path)) as conn, conn:
            conn.execute('DELETE FROM project_identity')
        self.loader.identity_store.project_cache.clear()
        with mock.patch.object(self.loader.identity_store, 'resolve_project', return_value=('github.com/owner/changed', 'remote')):
            self.collect_rollup()
        self.assertIsNone(self.loader.identity_store.stored_identity(self.path))

    def test_explicit_archive_supplies_its_own_prior_assignment(self):
        with closing(sqlite3.connect(self.loader.identity_store.path)) as conn, conn:
            conn.execute('DELETE FROM project_identity_blocker')
        custom = self.root / 'custom-archive.sqlite3'
        self.source('one')
        self.loader.load_all_entries(archive_path=custom)
        changed = 'github.com/owner/changed'
        self.source('one', origin=changed)
        with closing(sqlite3.connect(self.loader.identity_store.path)) as conn, conn:
            conn.execute('DELETE FROM project_identity')
        self.loader.identity_store.project_cache.clear()
        with mock.patch.object(self.loader.identity_store, 'resolve_project', return_value=(changed, 'remote')):
            checked = self.loader.load_all_entries(archive_path=custom, read_only=True, diagnostic=True)
            self.assertEqual(checked.blocked_sources[0]['pin_candidate'], self.project)
            loaded = self.loader.load_all_entries(archive_path=custom)
            self.assertEqual(loaded.blocked_sources[0]['pin_candidate'], self.project)
        self.assertIsNone(self.loader.identity_store.stored_identity(self.path))

    def test_explicit_archive_recovery_does_not_borrow_complete_sibling_sources(self):
        with closing(sqlite3.connect(self.loader.identity_store.path)) as conn, conn:
            conn.execute('DELETE FROM project_identity_blocker')
        custom = self.root / 'custom-archive.sqlite3'
        self.source('old')
        self.loader.load_all_entries(archive_path=custom)
        (self.sessions / 'old.jsonl').unlink()
        self.source('new')
        self.loader.load_all_entries()
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("INSERT INTO daily_rollup(date,agent_id,project,model) VALUES ('2026-06-13','codex','another-old','unknown')")
        with closing(sqlite3.connect(custom)) as conn, conn:
            conn.execute("DELETE FROM archive_meta WHERE key='usage_projection_context'")
        with closing(sqlite3.connect(self.loader.identity_store.path)) as conn, conn:
            conn.execute('DELETE FROM project_identity')
        self.loader.identity_store.project_cache.clear()
        self.loader.load_all_entries(archive_path=custom)
        self.assertIsNone(self.loader.identity_store.stored_identity(self.path))
        self.assertEqual(self.loader.identity_store.list_blockers()[0]['reason'], 'historical_identity_review_required')
