import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import UUID

from parsers import codex_fork_evidence as evidence


PARENT, CHILD, TURN, OWN, OTHER = [str(UUID(int=n)) for n in range(1, 6)]


def session(owner):
    header = {"id": owner}
    if owner != PARENT:
        header.update(
            cli_version="0.147.0", history_mode="legacy", thread_source="subagent",
            parent_thread_id=PARENT, forked_from_id=PARENT,
            source={"subagent": {"thread_spawn": {"parent_thread_id": PARENT}}},
        )
    return ("session_meta", header)


def context(turn):
    return ("turn_context", {"turn_id": turn, "model": "test-model"})


def count(n, *, rate="subscription-a"):
    value = {"input_tokens": n, "output_tokens": 1}
    return ("event_msg", {"type": "token_count", "rate_limits": {"limit_id": rate},
                          "info": {"total_token_usage": value, "last_token_usage": value}})


class LegacyForkEvidenceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.resolver = evidence.CopiedUsageResolver()
        self.marker = ("inter_agent_communication_metadata", {})

    def write(self, owner, rows):
        path = self.root / f"rollout-test-{owner}.jsonl"
        stamp = "2026-01-04T00:00:00Z" if owner == PARENT else "2026-01-05T00:00:00Z"
        with path.open("w", encoding="utf-8") as fh:
            for kind, data in rows:
                fh.write(json.dumps({"timestamp": stamp, "type": kind, "payload": data}) + "\n")
        return path

    def files(self, original, copied, *, header=None, own=OWN):
        parent = self.write(PARENT, [session(PARENT), *original])
        child = self.write(CHILD, [header or session(CHILD), *copied, context(own),
                                   self.marker, count(99)])
        return parent, child

    def test_physical_lines_prefix_and_new_child_work(self):
        started = ("event_msg", {"type": "task_started", "turn_id": TURN})
        p, c = self.files([context(OTHER), count(2), started, count(9), count(9), count(15)],
                          [started, count(9), count(9), count(15)])
        self.assertEqual(self.resolver.pairs(c, [p]), {
            f"codex:{c.stem}:token-count:3": f"codex:{p.stem}:token-count:5",
            f"codex:{c.stem}:token-count:5": f"codex:{p.stem}:token-count:7",
        })

    def test_missing_multiple_or_different_lineage_sources(self):
        p, c = self.files([context(TURN), count(9)], [context(TURN), count(9)])
        for parents in ([], [p, p], [c]):
            with self.subTest(parents=parents):
                self.assertEqual(self.resolver.pairs(c, parents), {})
        with self.assertRaises(OSError):
            self.resolver.pairs(c, [self.root / "missing"])
        wrong = self.write(OTHER, [("session_meta", {"id": OTHER}), context(TURN), count(9)])
        self.assertEqual(self.resolver.pairs(c, [wrong]), {})

    def test_only_confirmed_versions_and_lineage_form(self):
        for version in ("0.144.3", "0.144.4", "0.144.6", "0.147.0"):
            h = dict(session(CHILD)[1], cli_version=version)
            self.assertEqual(evidence.legacy_parent(h), PARENT)
        for modification in ({"cli_version": "0.148.0"}, {"history_mode": "paginated"},
                             {"thread_source": "cli"}, {"source": "cli"},
                             {"forked_from_id": CHILD}, {"id": PARENT}, {"parent_thread_id": None},
                             {"history_base": {}}, {"subagent_history_start_ordinal": 0},
                             {"forked_from_ordinal_exclusive": 1}):
            with self.subTest(modification=modification):
                self.assertIsNone(evidence.legacy_parent(dict(session(CHILD)[1], **modification)))

    def test_ambiguous_changed_or_unattributed_counters_are_retained(self):
        t, x = context(TURN), count(9)
        for original, copied in [
            ([t, x, count(4), x], [t, x]),                 # two original charged rows
            ([t, x, x], [t, x]),                           # identical charged and snapshot rows
            ([t, x, count(11), count(15)], [t, x, count(15)]),  # interior missing counter
            ([t, x], [context(OTHER), x]),                 # different persisted turn
            ([t, x], [x]),                                # truncated turn evidence
            ([t, x], [t, count(9, rate="changed")]),       # equal counts, different payload
            ([t, x], [t, x, count(20)]),                  # child work precedes marker
            ([t, x, context(OWN)], [t, x]),               # marker turn already in parent
        ]:
            with self.subTest(original=original, copied=copied):
                p, c = self.files(original, copied)
                self.assertEqual(self.resolver.pairs(c, [p]), {})

    def test_earlier_child_only_records_limit_the_prefix(self):
        t, first, second = context(TURN), count(9), count(15)
        assistant = {"type": "message", "role": "assistant", "content": [], "phase": "commentary"}
        for stop in (("inter_agent_communication", {}), ("response_item", {"type": "function_call"}),
                     ("response_item", assistant), ("new_record", {}), session(OTHER)):
            with self.subTest(kind=stop):
                p, c = self.files([t, first, second], [t, first, stop, second])
                self.assertEqual(self.resolver.pairs(c, [p]), {})
        answer = ("response_item", dict(assistant, phase="final_answer"))
        for original in (("response_item", {"type": "message", "role": "user", "content": []}),
                         answer, ("response_item", dict(answer[1], internal_chat_message_metadata_passthrough={"id": 1}))):
            p, c = self.files([t, first, second], [t, first, original, second])
            self.assertEqual(len(self.resolver.pairs(c, [p])), 2)

    def test_inherited_root_header_and_rate_only_snapshots(self):
        t, first, second = context(TURN), count(9), count(15)
        rate = ("event_msg", {"type": "token_count", "info": None, "rate_limits": {"limit_id": "x"}})
        history = [t, first, rate, second]
        p, c = self.files(history, [session(PARENT), *history])
        self.assertEqual(len(self.resolver.pairs(c, [p])), 2)
        for copied in ([session(PARENT), t, first, second],
                       [("session_meta", {"id": PARENT, "forked_from_id": OTHER}), *history],
                       [t, first, session(PARENT), rate, second]):
            p, c = self.files(history, copied)
            self.assertEqual(self.resolver.pairs(c, [p]), {})

    def test_marker_requires_immediately_preceding_child_context(self):
        t, x = context(TURN), count(9)
        p = self.write(PARENT, [session(PARENT), t, x])
        for tail in ([], [self.marker], [context(OWN), ("event_msg", {}), self.marker]):
            c = self.write(CHILD, [session(CHILD), t, x, *tail])
            self.assertEqual(self.resolver.pairs(c, [p]), {})

    def test_source_changes_and_transient_read_failures_invalidate(self):
        p, c = self.files([context(TURN), count(9)], [context(TURN), count(9)])
        old = evidence.source_signature(c, [p])
        self.assertTrue(self.resolver.pairs(c, [p]))
        self.write(PARENT, [session(PARENT), context(OTHER), count(9)])
        self.assertNotEqual(old, evidence.source_signature(c, [p]))
        self.assertNotEqual(old, evidence.source_signature(c, []))
        self.assertEqual(self.resolver.pairs(c, [p]), {})
        with patch.object(evidence, "_read", side_effect=OSError("unavailable")):
            with self.assertRaises(OSError):
                self.resolver.pairs(c, [p])

        read = evidence._read
        def changing(path, *, child):
            result = read(path, child=child)
            if child:
                with path.open("ab") as fh:
                    fh.write(b"\n")
            return result
        with patch.object(evidence, "_read", side_effect=changing):
            with self.assertRaisesRegex(OSError, "changed"):
                self.resolver.pairs(c, [p])

    def test_partial_parent_is_unknown_then_recovers_or_refutes(self):
        original = [context(TURN), count(9)]
        p, c = self.files(original, original)
        expected = self.resolver.pairs(c, [p])
        self.assertEqual(len(expected), 1)
        good = p.read_bytes()
        for damaged in (b'{"timestamp":', b'{"type":"event_msg","payload":{"type":"token_count",',
                        b'{"type":"turn_context","payload":{},"payload":null}\n',
                        b'{"type":"response_item","payload":{"type":"message","content":[x]}}\n'):
            with self.subTest(damaged=damaged):
                p.write_bytes(good + damaged)
                with self.assertRaises(OSError):
                    self.resolver.pairs(c, [p])
                p.write_bytes(good)
                self.assertEqual(self.resolver.pairs(c, [p]), expected)
        p.write_bytes(b"")
        with self.assertRaises(OSError):
            self.resolver.pairs(c, [p])
        self.write(PARENT, [context(OTHER), count(9)])
        self.assertEqual(self.resolver.pairs(c, [p]), {})
