#!/usr/bin/env python3
"""Read the plist from a locally signed .shortcut (macOS system libraries only).

Not signature validation: this is a post-sign preservation acceptance tool.
AEA1 signed archives carry an LZFSE stream. Decode bounded buffers with Apple's
libcompression; ask aa to emit ONLY Shortcut.wflow in a private scratch folder.
"""
import argparse
import ctypes
import json
import pathlib
import plistlib
import subprocess
import tempfile


def read_signed(path, scratch):
    blob=pathlib.Path(path).read_bytes()
    if not blob.startswith(b'AEA1') or len(blob)>8*1024*1024:raise ValueError('invalid signed container')
    offsets=sorted({i for m in (b'bvx2',b'bvxn',b'bvx-') for i in range(len(blob)) if blob.startswith(m,i)})
    lib=ctypes.CDLL('/usr/lib/libcompression.dylib');decode=lib.compression_decode_buffer
    decode.restype=ctypes.c_size_t
    decode.argtypes=[ctypes.c_void_p,ctypes.c_size_t,ctypes.c_void_p,ctypes.c_size_t,ctypes.c_void_p,ctypes.c_int]
    for offset in offsets:
        src=ctypes.create_string_buffer(blob[offset:]);dst=ctypes.create_string_buffer(16*1024*1024)
        size=decode(dst,len(dst),src,len(blob)-offset,None,0x801)
        if not size or not dst.raw.startswith(b'AA01'):continue
        with tempfile.TemporaryDirectory(prefix='shortcut-readback-',dir=scratch) as temp:
            root=pathlib.Path(temp);archive=root/'payload.aar';archive.write_bytes(dst.raw[:size]);out=root/'out';out.mkdir(mode=0o700)
            p=subprocess.run(['/usr/bin/aa','extract','-i',str(archive),'-d',str(out),'-include-regex','^Shortcut[.]wflow$'],capture_output=True,timeout=20)
            if p.returncode:continue
            file=out/'Shortcut.wflow'
            if file.is_file() and not file.is_symlink():return plistlib.loads(file.read_bytes())
    raise ValueError('no workflow plist')


if __name__=='__main__':
    a=argparse.ArgumentParser();a.add_argument('signed');a.add_argument('--scratch',required=True);a.add_argument('--output',required=True);args=a.parse_args()
    payload=read_signed(args.signed,args.scratch);pathlib.Path(args.output).write_bytes(plistlib.dumps(payload,fmt=plistlib.FMT_XML))
    print(json.dumps({'client_version':payload['WFWorkflowClientVersion'],'actions':len(payload['WFWorkflowActions']),'triggers':len(payload.get('WFWorkflowTriggers',[])),'import_questions':payload.get('WFWorkflowImportQuestions',[])},ensure_ascii=False))
