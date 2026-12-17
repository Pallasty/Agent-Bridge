"""Short fixture/receipt checks; never build or invoke an Agent-Bridge binary."""
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts/eval'
sys.path.insert(0, str(SCRIPTS))
import cli_fixture_paths as paths
import dream_identity_cli_parity as identity


class FixtureReceiptTests(unittest.TestCase):
    def setUp(self):
        fixture_base = os.environ.get('AGENT_BRIDGE_CLI_FIXTURE_ROOT')
        if not fixture_base:
            fixture_base = str(Path.home() / '.cache' / 'ab-cli-fixtures')
        Path(fixture_base).mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=fixture_base)
        self.addCleanup(self.tmp.cleanup)
        self.parent = Path(self.tmp.name).resolve()
        env = patch.dict(os.environ, {'AGENT_BRIDGE_CLI_FIXTURE_ROOT': str(self.parent)})
        env.start(); self.addCleanup(env.stop)
        self.binary = self.parent / 'fake-cli'
        self.binary.write_text('#!/usr/bin/python3\nimport sys\nsys.stdout.buffer.write(b"out\\x00\\xff")\nsys.stderr.buffer.write(b"err\\x00\\xfe")\nsys.exit(7)\n')
        self.binary.chmod(0o700)
        report_parent = os.environ.get('AB_CLI_TOOL_TEST_EVIDENCE')
        self.report = (Path(report_parent) if report_parent else self.parent / 'reports') / self.id().split('.')[-1]
        self.report.mkdir(parents=True)
        self.output = self.report / 'identity.json'

    def invoke(self, run=None, error=None):
        with paths.fixture_directory('receipt-test-') as temporary:
            root = Path(temporary)
            with patch.object(identity, 'invoke', side_effect=error,
                              return_value=(run, 1.0, 2.0)), contextlib.redirect_stdout(io.StringIO()):
                return identity.initialize_baseline(self.binary, root, {}, self.output)

    def receipt(self):
        receipts = list(self.report.glob('*-initialization-*/receipt.json'))
        self.assertEqual(len(receipts), 1)
        path = receipts[0]
        data = json.loads(path.read_text())
        for stream in ['stdout', 'stderr']:
            raw = (path.parent / data[stream]['path']).read_bytes()
            self.assertEqual(data[stream]['bytes'], len(raw))
            self.assertEqual(data[stream]['sha256'], identity.digest(raw))
        return path, data

    def test_fixture_uses_native_private_parent_and_cleans_only_its_child(self):
        with paths.fixture_directory('native-test-') as temporary:
            root = Path(temporary)
            self.assertEqual(root.parent, self.parent)
            info = paths.fixture_metadata(root)
            self.assertEqual(info['uid'], os.getuid())
            self.assertEqual(info['mode'], 0o700)
            (root / 'marker').write_text('fixture')
        self.assertFalse(root.exists())
        self.assertTrue(self.binary.exists())
        self.assertTrue(self.report.exists())

    def test_non_native_volumes_rejected_before_creating_child(self):
        for filesystem in ['fuseblk', 'tmpfs', 'nfs', 'overlayfs']:
            with self.subTest(filesystem=filesystem), patch.object(paths.sys, 'platform', 'linux'), \
                    patch.object(paths, 'fixture_metadata', return_value={'path': str(self.parent), 'filesystem': filesystem}), \
                    patch.object(paths.tempfile, 'TemporaryDirectory') as create:
                with self.assertRaisesRegex(ValueError, 'native disk'):
                    with paths.fixture_directory('reject-'):
                        self.fail('invalid volume admitted')
                create.assert_not_called()

    def test_wrong_owner_rejected_and_child_removed(self):
        owner = os.getuid()
        before = set(self.parent.iterdir())
        with patch.object(paths.os, 'getuid', return_value=owner + 1):
            with self.assertRaisesRegex(ValueError, 'owned by the current user'):
                with paths.fixture_directory('wrong-owner-'):
                    self.fail('wrong owner admitted')
        self.assertEqual(set(self.parent.iterdir()), before)

    def test_complete_real_child_outputs_survive_failed_assertion_and_fixture_cleanup(self):
        with paths.fixture_directory('real-child-') as temporary:
            root = Path(temporary)
            with self.assertRaisesRegex(AssertionError, 'baseline empty database initialization failed'), \
                    contextlib.redirect_stdout(io.StringIO()):
                identity.initialize_baseline(self.binary, root, {'PATH': '/usr/bin:/bin'}, self.output)
        self.assertFalse(root.exists())
        path, receipt = self.receipt()
        self.assertEqual(receipt['exit_code'], 7)
        self.assertTrue(receipt['output_complete'])
        self.assertFalse(receipt['timed_out'])
        self.assertEqual(receipt['fixture']['path'], str(root))
        self.assertEqual(receipt['fixture']['uid'], os.getuid())
        self.assertEqual((path.parent / 'stdout.bin').read_bytes(), b'out\x00\xff')
        self.assertEqual((path.parent / 'stderr.bin').read_bytes(), b'err\x00\xfe')
        self.assertEqual(receipt['binary_sha256'], identity.digest(self.binary.read_bytes()))

    def test_zero_exit_with_stderr_still_fails(self):
        run = subprocess.CompletedProcess([], 0, b'output', b'warning')
        with self.assertRaisesRegex(AssertionError, 'baseline empty database initialization failed'):
            self.invoke(run)
        self.assertEqual(self.receipt()[1]['exit_code'], 0)

    def test_nonzero_exit_without_stderr_still_fails(self):
        run = subprocess.CompletedProcess([], 3, b'output', b'')
        with self.assertRaisesRegex(AssertionError, 'baseline empty database initialization failed'):
            self.invoke(run)
        self.assertEqual(self.receipt()[1]['exit_code'], 3)

    def test_success_returns_unchanged_run_and_clock(self):
        run = subprocess.CompletedProcess([], 0, b'original json bytes', b'')
        result = self.invoke(run)
        self.assertIs(result[0], run)
        self.assertEqual(result[1:], (1.0, 2.0))
        self.assertTrue(self.receipt()[1]['output_complete'])

    def test_timeout_preserves_partial_bytes_and_raises_original_error(self):
        error = subprocess.TimeoutExpired(['fake-cli'], 30, output=b'partial\xff', stderr=b'partial error')
        with self.assertRaises(subprocess.TimeoutExpired) as raised:
            self.invoke(error=error)
        self.assertIs(raised.exception, error)
        path, receipt = self.receipt()
        self.assertIsNone(receipt['exit_code'])
        self.assertTrue(receipt['timed_out'])
        self.assertFalse(receipt['output_complete'])
        self.assertEqual((path.parent / 'stdout.bin').read_bytes(), b'partial\xff')

    def test_launch_error_is_not_fabricated_exit_code(self):
        with self.assertRaises(FileNotFoundError):
            self.invoke(error=FileNotFoundError('missing test executable'))
        receipt = self.receipt()[1]
        self.assertIsNone(receipt['exit_code'])
        self.assertFalse(receipt['output_complete'])
        self.assertIn('missing test executable', receipt['launch_error'])

    def test_new_receipt_does_not_overwrite_prior_failure(self):
        run = subprocess.CompletedProcess([], 2, b'first', b'error')
        for _ in range(2):
            with self.assertRaises(AssertionError):
                self.invoke(run)
        receipts = list(self.report.glob('*-initialization-*/receipt.json'))
        self.assertEqual(len(receipts), 2)
        self.assertTrue(all((p.parent / 'stdout.bin').read_bytes() == b'first' for p in receipts))


if __name__ == '__main__':
    unittest.main()
