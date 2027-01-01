import hashlib
import io
import json
import tarfile
import tempfile
import unittest
from pathlib import Path

from wsl_resource_guard.build_info import compare_stamps, source_revision
from scripts import release


class ReleaseMetadataTests(unittest.TestCase):
    def fixture(self, root):
        content = '[project]\nname="wsl-resource-guard"\nversion="0.1.0"\n'
        (root / 'pyproject.toml').write_text(content)
        manifest = {'schema': 1, 'version': '0.1.0', 'commit': 'a' * 40,
                    'files': {'pyproject.toml': hashlib.sha256(content.encode()).hexdigest()}}
        (root / 'SOURCE.json').write_text(json.dumps(manifest))

    def test_archive_revision_survives_without_git(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            self.fixture(root)
            self.assertEqual(source_revision(root), {'commit': 'a' * 40, 'dirty': False,
                                                    'version': '0.1.0'})

    def test_corrupt_archive_is_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            self.fixture(root)
            (root / 'pyproject.toml').write_text('changed')
            with self.assertRaises(ValueError):
                source_revision(root)

    def test_manifest_escape_is_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            self.fixture(root)
            data = json.loads((root / 'SOURCE.json').read_text())
            data['files']['../escape'] = 'b' * 64
            (root / 'SOURCE.json').write_text(json.dumps(data))
            with self.assertRaises(ValueError):
                source_revision(root)

    def test_unlisted_installable_file_is_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            self.fixture(root)
            (root / 'wsl_resource_guard').mkdir()
            (root / 'wsl_resource_guard/extra.py').write_text('print("extra")')
            with self.assertRaises(ValueError):
                source_revision(root)

    def test_two_unknown_copies_are_not_confirmed_equal(self):
        unknown = {'commit': 'unknown', 'dirty': False}
        self.assertEqual(compare_stamps(unknown, unknown, True)[0], 'WARN')
        self.assertEqual(compare_stamps(unknown, None, False)[0], 'WARN')


class ReleaseDocumentationTests(unittest.TestCase):
    def archive(self, folder, files, *, source=None):
        files = {'pyproject.toml': '[project]\nname="wsl-resource-guard"\nversion="0.1.0"\n',
                 'bin/wrg': 'print("fixture CLI")\n', **files}
        manifest = {'schema': 1, 'version': '0.1.0', 'commit': 'a' * 40,
                    'files': {name: hashlib.sha256(text.encode()).hexdigest() for name, text in files.items()}}
        files['SOURCE.json'] = json.dumps(manifest)
        path = Path(folder)/'release.tar.gz'
        with tarfile.open(path, 'w:gz') as tar:
            for name, text in files.items():
                payload = text.encode()
                if source is not None:
                    (source / name).parent.mkdir(parents=True, exist_ok=True)
                    (source / name).write_bytes(payload)
                member = tarfile.TarInfo('wsl-resource-guard-0.1.0/' + name)
                member.size = len(payload)
                tar.addfile(member, io.BytesIO(payload))
        return path

    def test_allowlist_includes_linked_documents_and_no_dated_records(self):
        for name in ('docs/paseo.md', 'docs/roadmap.md', 'docs/data-formats.md'):
            with self.subTest(name=name):
                self.assertIn(name, release.ROOT_FILES | release.DOCS)
        self.assertFalse([name for name in release.ROOT_FILES | release.DOCS if name.startswith('workthrough/')])

    def test_archive_links_resolve_inside_the_artifact(self):
        with tempfile.TemporaryDirectory() as folder:
            archive = self.archive(folder, {
                'README.md': '[Paseo](docs/paseo.md#setup) [spaced](<docs/a b.md>)\n'
                             '[external](https://example.com/docs) [anchor](#here)\n'
                             '[ref]: docs/paseo.md "title"\n',
                'docs/paseo.md': '[home](../README.md) [encoded](a%20b.md?download=1)\n',
                'docs/a b.md': '# Here\n'})
            release.verify(archive)

    def dashboard(self):
        return {
            'frontend/package.json': '{}',
            release.DIST + 'index.html': '<script src="/assets/app-1.js"></script><link href="/assets/index-2.css">',
            release.DIST + 'app-1.js': 'console.log(1)',
            release.DIST + 'index-2.css': 'body {}',
        }

    def test_packaged_dashboard_is_installable_without_modifying_the_source(self):
        from wsl_resource_guard.service_install import package_payload
        with tempfile.TemporaryDirectory() as folder:
            files = self.dashboard()
            source = Path(folder) / 'unpacked'
            release.verify(self.archive(folder, files, source=source))
            web = package_payload(source, include_web=True)
            self.assertEqual(web['web/dist/app-1.js'], files[release.DIST + 'app-1.js'].encode())
            self.assertEqual(json.loads(web['BUILD.json'])['commit'], 'a' * 40)
            self.assertNotIn('web/dist/index.html', package_payload(source))
            (source / release.DIST / 'app-1.js').write_text('changed')
            with self.assertRaisesRegex(ValueError, 'checksum mismatch'):
                package_payload(source, include_web=True)

    def test_manifest_alone_cannot_hide_missing_or_unexpected_dashboard_files(self):
        for name in ('index.html', 'app-1.js', 'index-2.css', 'local.env'):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as folder:
                files = self.dashboard()
                if name == 'local.env':
                    files[release.DIST + name] = 'unexpected'
                else:
                    del files[release.DIST + name]
                with self.assertRaisesRegex(ValueError, '(?i)dashboard'):
                    release.verify(self.archive(folder, files))
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaisesRegex(ValueError, 'Missing dashboard'):
                release.verify(self.archive(folder, {'frontend/package.json': '{}'}))

    def test_manifest_valid_archive_with_missing_relative_target_is_rejected(self):
        for link in ('[Paseo](docs/paseo.md)', '[Paseo][guide]\n[guide]: docs/paseo.md',
                     '[escape](../outside.md)'):
            with self.subTest(link=link), tempfile.TemporaryDirectory() as folder:
                archive = self.archive(folder, {'README.md': link})
                with self.assertRaisesRegex(ValueError, 'documentation target'):
                    release.verify(archive)


if __name__ == '__main__':
    unittest.main()
