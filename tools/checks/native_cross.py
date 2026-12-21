"""Cross-link two emitted C programs for macOS and Windows without executing them."""
import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


ROOT = Path(__file__).resolve().parents[2]
TOOLS = ("clang", "llvm-ar", "ld64.lld", "llvm-readobj", "zig")
EXAMPLES = ("borrowed-lookup", "buffers")
TARGETS = ("aarch64-macos", "x86_64-macos", "aarch64-windows-gnu", "x86_64-windows-gnu")


def verify_header(target, header):
    """Check the linked executable, independently of the compiler's exit status."""
    arch, system = target.split("-", 1)
    lines = {line.strip() for line in header.splitlines()}
    required = {"Arch: " + arch, "AddressSize: 64bit"}
    if system == "macos":
        required.update(("MachHeader {", "FileType: Executable (0x2)"))
    else:
        required.update(("Magic: MZ", "Magic: 0x20B", "IMAGE_FILE_EXECUTABLE_IMAGE (0x2)",
                         "Subsystem: IMAGE_SUBSYSTEM_WINDOWS_CUI (0x3)"))
        if any(line.startswith("IMAGE_FILE_DLL ") for line in lines):
            raise ValueError(f"{target}: got a DLL instead of a console program")
    missing = required - lines
    if missing:
        raise ValueError(f"{target}: unexpected executable header, missing {sorted(missing)}")


def cross_link(directory):
    for example in EXAMPLES:
        module = directory / example
        subprocess.run([sys.executable, ROOT / "crank", "build", f"examples/{example}.crk",
                        "--target", "native", "--emit", "c", "-o", module],
                       cwd=ROOT, check=True, stdout=subprocess.DEVNULL, timeout=120)
        for target in TARGETS:
            binary = module / (target + (".exe" if "windows" in target else ""))
            subprocess.run(["zig", "cc", "-target", target, "-O2", "-std=c11",
                            "-Iruntime/c", module / "module.c", "-o", binary],
                           cwd=ROOT, check=True, timeout=600)
            header = subprocess.run(["llvm-readobj", "--file-headers", binary],
                                    check=True, stdout=subprocess.PIPE, text=True, timeout=30)
            verify_header(target, header.stdout)
            print(f"PASS {example} {target} ({binary.stat().st_size} bytes)", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    missing = [name for name in TOOLS if not shutil.which(name)]
    if missing:
        parser.error("missing required tools on PATH: " + ", ".join(missing))
    try:
        version = subprocess.run(["zig", "version"], check=True, text=True,
                                 stdout=subprocess.PIPE, timeout=30).stdout.strip()
        print(f"Zig {version}", flush=True)
        env = os.environ.copy()
        env["PYTHONPATH"] = os.pathsep.join(map(str, (ROOT, ROOT / "tests")))
        subprocess.run([sys.executable, "-m", "unittest", "-v", "test_macho_objects",
                        "test_bindgen_macos", "test_macos_link_library"],
                       cwd=ROOT, env=env, check=True, timeout=900)
        with tempfile.TemporaryDirectory(prefix="crank-cross-") as directory:
            cross_link(Path(directory))
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(1, f"native cross-link preflight failed: {error}\n")


if __name__ == "__main__":
    main()
