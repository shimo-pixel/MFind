"""Build Windows x64 offline media from Linux using the Windows CPython 3.15 distribution.

Run from the repository root with --python-home and --system32 pointing at
the Windows installation. Uses LLVM's Windows COFF assembler and GNU ld.
The usual Windows build (build.ps1) uses PyInstaller for both executables.
"""
import argparse
import ctypes as c
import ctypes.util
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
from zipfile import ZipFile, ZIP_DEFLATED

PYTHON_FILES = ('pythonw.exe', 'python315.dll', 'python3.dll', 'vcruntime140.dll',
                'vcruntime140_1.dll', 'LICENSE.txt')
RUNTIME_PACKAGES = {
    'anyio', 'certifi', 'et_xmlfile', 'h11', 'httpcore', 'httpx', 'idna', 'lxml',
    'numpy', 'openpyxl', 'pillow', 'pypdf', 'pypdfium2', 'python_docx', 'python_pptx',
    'typing_extensions', 'xlsxwriter', 'mistune', 'latex2mathml', 'ziafont', 'ziamath', 'resvg_py',
}
MANIFEST = Path(__file__).with_name("MFind.manifest").read_bytes()


def prepare_runtime(root, dst):
    for name in PYTHON_FILES:
        shutil.copyfile(root / name, dst / name)
    for path in (root / 'DLLs').iterdir():
        if path.suffix in {'.dll', '.pyd'}:
            shutil.copyfile(path, dst / path.name)
    lib = root / 'Lib'
    with ZipFile(dst / 'python315.zip', 'w') as archive:
        for path in sorted(lib.glob('*.py')):
            archive.write(path, path.name)
        for sub in sorted(lib.iterdir()):
            if not sub.is_dir() or sub.name in {'site-packages', '__pycache__', 'idlelib',
                                                'ensurepip', 'venv', 'turtledemo', 'test'}:
                continue
            for path in sorted(sub.rglob('*.py')):
                if 'test' not in path.parts:
                    archive.write(path, path.relative_to(lib).as_posix())


def assemble(source, out):
    lib = c.CDLL(ctypes.util.find_library("LLVM-20") or "libLLVM.so.20.1")
    ptr, string, integer = c.c_void_p, c.c_char_p, c.c_int

    def fn(name, result, *args):
        f = getattr(lib, "LLVM" + name)
        f.restype = result
        f.argtypes = args
        return f

    for part in ["TargetInfo", "Target", "TargetMC", "AsmParser", "AsmPrinter"]:
        fn("InitializeX86" + part, None)()
    triple = b'x86_64-pc-windows-msvc'
    target, error = ptr(), string()
    if fn('GetTargetFromTriple', integer, string, ptr, ptr)(triple, c.byref(target), c.byref(error)):
        raise ValueError(error.value)
    machine = fn('CreateTargetMachine', ptr, ptr, string, string, string, integer, integer, integer)(
        target, triple, b'generic', b'', 2, 0, 0)
    module = fn('ModuleCreateWithName', ptr, string)(b'MFind')
    fn('SetTarget', None, ptr, string)(module, triple)
    data = source.encode()
    fn('SetModuleInlineAsm2', None, ptr, string, c.c_size_t)(module, data, len(data))
    if fn('TargetMachineEmitToFile', integer, ptr, ptr, string, integer, ptr)(
            machine, module, str(out).encode(), 1, c.byref(error)):
        raise ValueError(error.value)
    fn('DisposeModule', None, ptr)(module)
    fn('DisposeTargetMachine', None, ptr)(machine)


def bytes_asm(data):
    return '.byte ' + ','.join(map(str, data)) + '\n'


def resources(ico):
    # Sorted type / integer ID / neutral language resource tree.
    count = struct.unpack_from('<H', ico, 4)[0]
    group = bytearray(ico[:6])
    icons = {}
    for i in range(count):
        entry = ico[6+i*16:22+i*16]
        size, offset = struct.unpack_from('<II', entry, 8)
        icons[i+1] = ico[offset:offset+size]
        group.extend(entry[:12] + struct.pack('<H', i+1))
    tree = {3: icons, 14: {1: group}, 24: {1: MANIFEST}}
    out = ['.section .rsrc,"dr"', 'resources:']
    def directory(entries):
        out.append(f'.long 0,0,0,{len(entries)<<16}')
        for key, label in entries:
            out.append(f'.long {key},0x80000000+{label}-resources')
    directory([(t, f'type_{t}') for t in tree])
    for t, items in tree.items():
        out.append(f'type_{t}:')
        directory([(num, f'lang_{t}_{num}') for num in items])
        for num, data in items.items():
            label = f'item_{t}_{num}'
            out.extend([f'lang_{t}_{num}:', '.long 0,0,0,65536,0', f'.long entry_{label}-resources',
                        f'entry_{label}:', f'.rva {label}', f'.long {len(data)},0,0',
                        f'{label}:', bytes_asm(data), '.p2align 2'])
    return '\n'.join(out) + '\n'


def link(name, system, work, out, literals, extra, package=None):
    code = Path('installer', name + '.s').read_text()
    code += '\n.data\n'
    for label, text in literals.items():
        code += label + ': ' + bytes_asm((text + '\0').encode('utf-16-le'))
    if package:
        code = code.replace('PACKAGE_SIZE', str(package.stat().st_size))
        code += f'\n.section .rdata,"dr"\npackage_data: .incbin "{package}"\n'
    code += resources(Path('find_app/MFind.ico').read_bytes())
    obj = work / (name + '.obj')
    assemble(code, obj)
    subprocess.run(['ld', '-mi386pep', '-s', '--no-insert-timestamp', '--dynamicbase',
                    '--nxcompat', '--high-entropy-va', '--entry', 'start', '--subsystem', 'windows',
                    '-o', out, obj, system / 'kernel32.dll', system / 'shell32.dll', extra], check=True)


def add_packages(archive):
    missing = RUNTIME_PACKAGES.copy()
    for path in sorted(Path("wheelhouse/win-amd64-py3.15").glob('*.whl')):
        package = path.name.split('-')[0].lower()
        if package not in missing:
            continue
        with ZipFile(path) as wheel:
            for info in wheel.infolist():
                parts = Path(info.filename).parts
                if info.is_dir() or parts[0].endswith('.data') or {'tests','test'} & set(parts):
                    continue
                if '..' in parts or info.filename.startswith('/'):
                    raise ValueError("Unexpected wheel path")
                archive.writestr('payload/packages/' + info.filename, wheel.read(info))
        missing.remove(package)
    if missing:
        raise RuntimeError(f"Missing wheels: {missing}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--python-home', type=Path, required=True)
    parser.add_argument('--system32', type=Path, required=True)
    args = parser.parse_args()
    out = Path('dist/MFindSetup.exe')
    out.parent.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory() as name:
        work = Path(name)
        runtime = work / 'runtime'
        runtime.mkdir()
        prepare_runtime(args.python_home, runtime)
        link('app', args.system32, work, runtime/'MFind.exe', {
            'isolate': '-I', 'no_pyc': '-B', 'module_flag': '-m', 'module_name': 'find_main',
        }, runtime/'python315.dll')
        package = work / 'package.zip'
        with ZipFile(package, 'w', ZIP_DEFLATED, compresslevel=6) as archive:
            for path in sorted(runtime.iterdir()):
                archive.write(path, 'payload/' + path.name)
            archive.writestr('payload/python315._pth', 'python315.zip\r\n.\r\napp\r\npackages\r\n')
            archive.write('installer/wizard.py', 'wizard.py')
            archive.write('find_app/MFind.ico', 'payload/app/find_app/MFind.ico')
            archive.write('main.py', 'payload/app/find_main.py')
            for path in sorted(Path('find_app').glob('*.py')):
                archive.write(path, 'payload/app/find_app/' + path.name)
            for path in sorted(Path('vendor/everything').iterdir()):
                if path.is_file():
                    archive.write(path, 'payload/app/vendor/everything/' + path.name)
            add_packages(archive)
        link('setup', args.system32, work, work/'MFindSetup.exe', {
            'prefix': 'Fnd', 'archive_suffix': r'\package.zip', 'tar_suffix': r'\tar.exe',
            'wizard_suffix': r'\payload\pythonw.exe', 'extract_command': 'tar.exe -xf package.zip',
            'wizard_command': 'pythonw.exe -I -B wizard.py', 'title': 'MFind',
            'error_text': '未能打开安装向导。请检查临时目录空间以及系统自带的 tar.exe，或在 Windows 下运行 build-offline.bat。',
        }, args.system32/'user32.dll', package)
        shutil.copyfile(work/'MFindSetup.exe', out)
        print(f'Built {out}, {out.stat().st_size:,} bytes')


if __name__ == '__main__':
    main()
