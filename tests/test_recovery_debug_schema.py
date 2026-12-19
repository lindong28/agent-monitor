"""Test Apple CF types with synthetic property lists and no store notifications."""
import ctypes
import platform
import plistlib
import unittest
from types import SimpleNamespace
from unittest import mock

from proxy_runtime import system_changes
from agent_monitor.network import network_policy


class ObserverFailureTests(unittest.TestCase):
    def test_lost_observer_and_failed_event_delivery_disable_bridge(self):
        observer = system_changes.SystemChanges.__new__(system_changes.SystemChanges)
        observer.stopping = system_changes.threading.Event()
        observer.ready = system_changes.threading.Event()
        observer.failed = mock.Mock()
        with mock.patch.object(observer, '_mac'), mock.patch.object(observer, '_linux'):
            observer._run()
        observer.failed.assert_called_once()
        self.assertTrue(observer.error)
        runtime = network_policy._Runtime.__new__(network_policy._Runtime)
        with mock.patch.object(runtime, '_write', return_value=False), mock.patch.object(runtime, '_observer_failed') as stop:
            runtime._invalidate(debug_only=True)
        stop.assert_called_once()


@unittest.skipUnless(platform.system() == "Darwin", "uses native CoreFoundation")
class DebugSchemaTests(unittest.TestCase):
    def setUp(self):
        self.cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        ptr = ctypes.c_void_p
        self.cf.CFRelease.argtypes = [ptr]
        for name, args in (("CFDataCreate", [ptr, ptr, ctypes.c_long]),
                           ("CFStringCreateWithCString", [ptr, ctypes.c_char_p, ctypes.c_uint32]),
                           ("CFPropertyListCreateWithData", [ptr, ptr, ctypes.c_ulong, ptr, ptr])):
            method = getattr(self.cf, name)
            method.argtypes, method.restype = args, ptr
        self.owned = []
        self.addCleanup(lambda: [self.cf.CFRelease(item) for item in reversed(self.owned)])
        self.fields = dict(McastLogging=0, McastTracing=1, PacketLogging=0, VerboseLogging=1)
        self.key = "State:/Network/mDNSResponder/DebugState"
        self.reads = 0

        def string(data):
            item = self.cf.CFStringCreateWithCString(None, data, 0x08000100)
            self.owned.append(item)
            return item

        def copy_value(_store, _key):
            self.reads += 1
            if self.fields is None:
                return None
            return self.plist(self.fields)

        self.matches = system_changes._debug_state_checker(self.cf, SimpleNamespace(SCDynamicStoreCopyValue=copy_value), string)
        self.category = system_changes._network_category(self.cf, string)

    def plist(self, value):
        xml = plistlib.dumps(value, fmt=plistlib.FMT_BINARY)
        data = self.cf.CFDataCreate(None, xml, len(xml))
        try:
            return self.cf.CFPropertyListCreateWithData(None, data, 0, None, None)
        finally:
            self.cf.CFRelease(data)

    def check(self, value):
        keys = self.plist(value)
        try:
            return self.matches(None, keys)
        finally:
            self.cf.CFRelease(keys)

    def test_category_never_reads_a_value_or_names_a_service(self):
        for keys, expected in (([self.key], "mdns_debug"), (["State:/Network/Service/private/DNS"], "dns"),
                (["Setup:/Network/Global/Proxies"], "proxy"), (["State:/Network/Interface/private/Link"], "link"),
                (["State:/Network/Global/IPv4", "State:/Network/Global/IPv6"], "address"),
                ([self.key, "Setup:/Network/Global/DNS"], "mixed"), (["private"], "other"),
                ([], "unknown"), ([12], "unknown"), (self.key, "unknown")):
            value = self.plist(keys)
            try:
                self.assertEqual(self.category(value), expected)
            finally:
                self.cf.CFRelease(value)
        self.assertEqual(self.reads, 0)

    def test_only_exact_complete_batch_reads_single_dictionary(self):
        self.assertTrue(self.check([self.key]))
        self.assertEqual(self.reads, 1)
        for keys in ([], self.key, ["Setup:/Network/mDNSResponder/DebugState"],
                     [self.key, "State:/Network/Global/DNS"], [self.key, self.key],
                     ["State:/Network/Interface/en0/AirPort"], ["State:/Network/Global/Proxies"]):
            with self.subTest(keys=keys):
                self.assertFalse(self.check(keys))
        self.assertEqual(self.reads, 1)

    def test_missing_unexpected_and_wrong_typed_fields_invalidate(self):
        fields = self.fields
        for value in (None, [], {}, {**fields, "Extra": 0}, {**fields, "McastLogging": "1"},
                      {**fields, "VerboseLogging": False}, {**fields, "PacketLogging": 1.0},
                      {**fields, "McastTracing": 2}):
            with self.subTest(value=value):
                self.fields = value
                self.assertFalse(self.check([self.key]))
