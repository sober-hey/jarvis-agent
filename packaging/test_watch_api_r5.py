"""R5: fixed internal signing volume and observable/recoverable cleanup."""
from __future__ import annotations
import contextlib
import io
import os
from pathlib import Path
import shutil
import stat
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock
import shortcut_studio as ss


class SigningSafetyTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="r5-tests-"))
        self.addCleanup(shutil.rmtree, self.root)

    def studio(self, signer=None):
        return ss.ShortcutStudio(self.root / "store", signer=signer or self.signer)

    @staticmethod
    def signer(unsigned, signed):
        Path(signed).write_bytes(b"signed")

    def test_environment_cannot_override_private_tmp(self):
        seen = []
        def signer(u, s):
            seen.append(Path(u).parent)
            self.assertEqual(Path(u).parent.parent, Path('/private/tmp'))
            self.assertEqual(Path(u).parent.stat().st_dev, os.stat('/private/tmp').st_dev)
            self.assertEqual(stat.S_IMODE(Path(u).stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(Path(u).parent.stat().st_mode), 0o700)
            self.signer(u, s)
        with mock.patch.dict(os.environ, {'TMPDIR': str(self.root), 'JARVIS_SHORTCUT_SIGN_TMP':str(self.root/'override')}):
            self.assertEqual(self.studio(signer)._sign_bytes(b'plist'), b'signed')
        self.assertTrue(seen)
        self.assertFalse(seen[0].exists())

    def test_wrong_device_fails_closed_before_signer(self):
        studio=self.studio(); signer=mock.Mock(); studio._signer=signer
        original=os.stat
        def fake_stat(path, *a, **kw):
            result=original(path,*a,**kw)
            if Path(path).name.startswith('jarvis-shortcut-'):
                values=list(result);values[2]=result.st_dev+1;return os.stat_result(values)
            return result
        with mock.patch.object(ss.os,'stat',side_effect=fake_stat):
            with self.assertRaises(ss.StudioError) as caught: studio._sign_bytes(b'plist')
        self.assertEqual(caught.exception.code,'sign_unavailable');signer.assert_not_called()

    def test_symlink_fails_closed(self):
        target=self.root/'target';target.mkdir();link=self.root/'link';link.symlink_to(target, target_is_directory=True)
        studio=self.studio();signer=mock.Mock();studio._signer=signer
        with mock.patch.object(ss.tempfile,'mkdtemp',return_value=str(link)):
            with self.assertRaises(ss.StudioError) as caught:studio._sign_bytes(b'plist')
        self.assertEqual(caught.exception.code,'sign_unavailable');signer.assert_not_called()
        self.assertTrue(target.exists())

    def test_directory_stat_failure_is_sign_unavailable(self):
        studio=self.studio()
        with mock.patch.object(ss.tempfile,'mkdtemp',side_effect=PermissionError('SECRET')):
            with self.assertRaises(ss.StudioError) as caught:studio._sign_bytes(b'plist')
        self.assertEqual(caught.exception.code,'sign_unavailable')

    def test_cleanup_callback_is_observable_but_signed_result_delivered(self):
        studio=self.studio();seen=[];log=io.StringIO()
        def fail(path, **kw):
            seen.append(Path(path));self.assertFalse(kw.get('ignore_errors',False))
            callback=kw.get('onerror');self.assertIsNotNone(callback)
            callback(os.unlink,str(path)+'/SECRET',(PermissionError,PermissionError('SECRET'),None))
        with mock.patch.object(ss.shutil,'rmtree',side_effect=fail),contextlib.redirect_stderr(log):
            self.assertEqual(studio._sign_bytes(b'plist'),b'signed')
            health=studio.health()
        self.assertTrue(health['sign']);self.assertEqual(health['sign_error'],'cleanup_failed')
        self.assertGreaterEqual(health['cleanup_failures'],1)
        self.assertIn('PermissionError',log.getvalue());self.assertNotIn('SECRET',log.getvalue())
        for p in seen:shutil.rmtree(p)

    def test_cleanup_raised_error_preserves_result(self):
        studio=self.studio();seen=[]
        def fail(p, **kw):seen.append(p);raise OSError('SECRET')
        with mock.patch.object(ss.shutil,'rmtree',side_effect=fail):
            self.assertEqual(studio._sign_bytes(b'plist'),b'signed')
        self.assertEqual(studio._cleanup_failures,1)
        for p in seen:shutil.rmtree(p)

    def test_signer_error_still_removes_directory(self):
        seen=[]
        def fail(u,s):seen.append(Path(u).parent);raise RuntimeError('signer')
        with self.assertRaises(RuntimeError):self.studio(fail)._sign_bytes(b'plist')
        self.assertFalse(seen[0].exists())

    def test_startup_does_not_traverse_or_delete_private_tmp_directories(self):
        stale=self.root/'jarvis-shortcut-stale';stale.mkdir();old=time.time()-3700;os.utime(stale,(old,old))
        (stale/'unsigned.shortcut').write_bytes(b'private')
        with mock.patch.object(ss.os,'stat',wraps=os.stat) as stat_call, \
             mock.patch.object(ss.os,'open',wraps=os.open) as open_call, \
             mock.patch.object(ss.os,'scandir',wraps=os.scandir) as scandir_call, \
             mock.patch.object(ss.shutil,'rmtree',wraps=shutil.rmtree) as rmtree_call:
            studio=self.studio()
        for call in (stat_call,open_call):
            self.assertFalse(any(args and str(args[0]) == '/private/tmp' for args,kwargs in call.call_args_list))
        scandir_call.assert_not_called();rmtree_call.assert_not_called()
        self.assertTrue(stale.exists());self.assertEqual(studio._cleanup_failures,0)


if __name__ == '__main__':unittest.main()
