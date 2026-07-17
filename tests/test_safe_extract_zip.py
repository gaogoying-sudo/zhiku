import importlib.util
import io
import os
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = ROOT / 'deploy' / 'backend'
MAIN_PATH = BACKEND_DIR / 'main.py'

_IMPORT_CACHE = tempfile.TemporaryDirectory()
_previous_cache_dir = os.environ.get('CACHE_DIR')
os.environ['CACHE_DIR'] = _IMPORT_CACHE.name
sys.path.insert(0, str(BACKEND_DIR))
try:
    _spec = importlib.util.spec_from_file_location('zhiku_backend_main_for_zip_tests', MAIN_PATH)
    backend_main = importlib.util.module_from_spec(_spec)
    sys.modules[_spec.name] = backend_main
    _spec.loader.exec_module(backend_main)
finally:
    sys.path.remove(str(BACKEND_DIR))
    if _previous_cache_dir is None:
        os.environ.pop('CACHE_DIR', None)
    else:
        os.environ['CACHE_DIR'] = _previous_cache_dir


class _FakeZipFile:
    def __init__(self, info, payload):
        self.info = info
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        return False

    def infolist(self):
        return [self.info]

    def open(self, info):
        if info is not self.info:
            raise AssertionError('unexpected ZIP member')
        return io.BytesIO(self.payload)


class SafeExtractZipTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.archive = self.root / 'input.zip'
        self.destination = self.root / 'extracted'
        self.part_destination = self.root / 'extracted.part'

    def tearDown(self):
        self.temp_dir.cleanup()

    def write_zip(self, entries, compression=zipfile.ZIP_STORED):
        with zipfile.ZipFile(self.archive, 'w', compression=compression) as archive:
            for name, payload in entries:
                archive.writestr(name, payload)

    def assert_rejected_without_partial_output(self, expected_message):
        with self.assertRaises(zipfile.BadZipFile) as caught:
            backend_main.safe_extract_zip(self.archive, self.destination)
        self.assertEqual(str(caught.exception), expected_message)
        self.assertNotIn(str(self.root), str(caught.exception))
        self.assertFalse(self.destination.exists())
        self.assertFalse(self.part_destination.exists())

    def test_extracts_normal_zip_and_reports_detected_log_kinds(self):
        self.write_zip([
            ('/android.log', b'android event'),
            ('nested/temperature-1.log', b'25.0'),
        ])

        manifest = backend_main.safe_extract_zip(self.archive, self.destination)

        self.assertEqual((self.destination / 'android.log').read_bytes(), b'android event')
        self.assertEqual((self.destination / 'nested' / 'temperature-1.log').read_bytes(), b'25.0')
        self.assertEqual(manifest['file_count'], 2)
        self.assertEqual(manifest['detected_log_kinds'], ['android_app', 'temperature'])
        self.assertFalse(self.part_destination.exists())

    def test_rejects_member_count_over_limit(self):
        self.write_zip([
            ('one.log', b'1'),
            ('two.log', b'2'),
            ('three.log', b'3'),
        ])

        with mock.patch.object(backend_main, 'MAX_LOG_ZIP_MEMBERS', 2):
            self.assert_rejected_without_partial_output('ZIP member count limit exceeded')

    def test_rejects_declared_total_size_over_limit(self):
        self.write_zip([
            ('one.log', b'123'),
            ('two.log', b'456'),
        ])

        with mock.patch.multiple(
            backend_main,
            MAX_LOG_ZIP_MEMBER_BYTES=10,
            MAX_LOG_ZIP_TOTAL_BYTES=5,
            MAX_LOG_ZIP_COMPRESSION_RATIO=100,
        ):
            self.assert_rejected_without_partial_output('ZIP total size limit exceeded')

    def test_rejects_actual_total_size_over_limit(self):
        info = zipfile.ZipInfo('payload.log')
        info.file_size = 1
        info.compress_size = 1
        fake_archive = _FakeZipFile(info, b'123456')

        with mock.patch.object(backend_main.zipfile, 'ZipFile', return_value=fake_archive), mock.patch.multiple(
            backend_main,
            MAX_LOG_ZIP_MEMBER_BYTES=10,
            MAX_LOG_ZIP_TOTAL_BYTES=5,
            MAX_LOG_ZIP_COMPRESSION_RATIO=100,
        ):
            self.assert_rejected_without_partial_output('ZIP total size limit exceeded')

    def test_rejects_large_single_member(self):
        self.write_zip([('large.log', b'12345')])

        with mock.patch.multiple(
            backend_main,
            MAX_LOG_ZIP_MEMBER_BYTES=4,
            MAX_LOG_ZIP_TOTAL_BYTES=100,
            MAX_LOG_ZIP_COMPRESSION_RATIO=100,
        ):
            self.assert_rejected_without_partial_output('ZIP member size limit exceeded')

    def test_rejects_declared_abnormal_compression_ratio(self):
        self.write_zip([('compressed.log', b'0' * 4096)], compression=zipfile.ZIP_DEFLATED)

        with mock.patch.multiple(
            backend_main,
            MAX_LOG_ZIP_MEMBER_BYTES=8192,
            MAX_LOG_ZIP_TOTAL_BYTES=8192,
            MAX_LOG_ZIP_COMPRESSION_RATIO=5,
        ):
            self.assert_rejected_without_partial_output('ZIP compression ratio limit exceeded')

    def test_rechecks_compression_ratio_while_writing(self):
        info = zipfile.ZipInfo('payload.log')
        info.file_size = 1
        info.compress_size = 1
        fake_archive = _FakeZipFile(info, b'123456')

        with mock.patch.object(backend_main.zipfile, 'ZipFile', return_value=fake_archive), mock.patch.multiple(
            backend_main,
            MAX_LOG_ZIP_MEMBER_BYTES=100,
            MAX_LOG_ZIP_TOTAL_BYTES=100,
            MAX_LOG_ZIP_COMPRESSION_RATIO=4,
        ):
            self.assert_rejected_without_partial_output('ZIP compression ratio limit exceeded')

    def test_rejects_path_traversal_without_leaking_paths(self):
        self.write_zip([('../../escape.log', b'not allowed')])

        self.assert_rejected_without_partial_output('Unsafe ZIP member path')
        self.assertFalse((self.root / 'escape.log').exists())

    def test_corrupt_archive_uses_stable_path_free_error(self):
        self.archive.write_bytes(b'not a ZIP archive')

        self.assert_rejected_without_partial_output('Invalid ZIP archive')


if __name__ == '__main__':
    unittest.main()
