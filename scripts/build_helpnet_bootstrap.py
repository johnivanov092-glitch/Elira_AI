"""Build the immutable common Helpnet EXE before release verification; never on HTTP requests."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys

RELATIVE = Path("integrations/helpnet/bootstrap")
INPUTS = ("HelpnetSetup.cs", "HelpnetSetup.manifest", "transport.json")
FILENAME = "Helpnet-Setup.exe"
MAXIMUM = 16 * 1024 * 1024
REFERENCES = ("System.dll", "System.Core.dll", "System.Security.dll", "System.Web.Extensions.dll",
              "System.Windows.Forms.dll", "System.Drawing.dll", "System.IO.Compression.dll", "System.IO.Compression.FileSystem.dll")


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def plain(path: Path) -> Path:
    for item in (path, *path.parents):
        if item.exists() and (item.is_symlink() or getattr(item.lstat(), "st_file_attributes", 0) & 0x400):
            raise ValueError("bootstrap_reparse_path")
    return path


def transport(folder: Path, public_config: Path | None = None) -> dict:
    raw = plain(folder / "transport.json").read_bytes()
    value = json.loads(raw)
    if (set(value) != {"protocol", "origin", "registrar_cert_sha256"} or type(value["protocol"]) is not int
            or value["protocol"] != 1 or value["origin"] != "https://10.203.77.2:8743"
            or not re.fullmatch(r"[A-Fa-f0-9]{64}", value["registrar_cert_sha256"])):
        raise ValueError("bootstrap_transport_invalid")
    if public_config is not None:
        actual = json.loads(plain(public_config).read_bytes())
        if (actual.get("registration_url") != value["origin"] + "/register"
                or actual.get("registrar_cert_sha256", "").lower() != value["registrar_cert_sha256"].lower()):
            raise ValueError("bootstrap_transport_changed")
    return value


def verify(root: Path) -> dict:
    folder = plain(root / RELATIVE)
    transport(folder)
    receipt = json.loads(plain(folder / "artifact.json").read_bytes())
    if (receipt.get("protocol") != 1 or type(receipt.get("protocol")) is not int
            or receipt.get("filename") != FILENAME or receipt.get("signing") != "unsigned"
            or set(receipt.get("inputs", {})) != set(INPUTS)):
        raise ValueError("bootstrap_artifact_invalid")
    for name in INPUTS:
        if sha(plain(folder / name).read_bytes()) != receipt["inputs"][name]:
            raise ValueError("bootstrap_source_changed")
    if receipt.get("builder_sha256") != sha(Path(__file__).read_bytes()):
        raise ValueError("bootstrap_builder_changed")
    content = plain(folder / FILENAME).read_bytes()
    if (not content.startswith(b"MZ") or not 1 <= len(content) <= MAXIMUM
            or type(receipt.get("size")) is not int or len(content) != receipt["size"]
            or sha(content) != receipt.get("sha256")):
        raise ValueError("bootstrap_executable_changed")
    return receipt


def build(root: Path, public_config: Path | None = None) -> dict:
    if os.name != "nt":
        raise ValueError("bootstrap_windows_required")
    folder = plain(root / RELATIVE)
    transport(folder, public_config)
    inputs = {name: sha(plain(folder / name).read_bytes()) for name in INPUTS}
    compiler = Path(os.environ["SystemRoot"]) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
    plain(compiler)
    temporary = folder / "Helpnet-Setup.build.exe"
    if temporary.exists():
        raise ValueError("bootstrap_build_already_pending")
    command = [str(compiler), "/nologo", "/utf8output", "/codepage:65001", "/warnaserror+", "/langversion:5", "/target:winexe", "/platform:x64", "/optimize+",
               "/main:Helpnet.Bootstrap.Program",
               "/out:" + str(temporary), "/win32manifest:" + str(folder / "HelpnetSetup.manifest"),
               "/resource:" + str(folder / "transport.json") + ",Helpnet.Transport",
               *("/reference:" + str(compiler.parent / name) for name in REFERENCES), str(folder / "HelpnetSetup.cs")]
    try:
        result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, timeout=60,
                                creationflags=subprocess.CREATE_NO_WINDOW, check=False)
        if result.returncode:
            raise ValueError("bootstrap_compile_failed: " + result.stdout.decode("utf-8", errors="replace")[:8000])
        if inputs != {name: sha(plain(folder / name).read_bytes()) for name in INPUTS}:
            raise ValueError("bootstrap_source_changed_during_build")
        content = temporary.read_bytes()
        if not content.startswith(b"MZ") or not 1 <= len(content) <= MAXIMUM:
            raise ValueError("bootstrap_compiler_output_invalid")
        receipt = {"protocol": 1, "filename": FILENAME, "size": len(content), "sha256": sha(content),
                   "signing": "unsigned", "inputs": inputs, "compiler_sha256": sha(compiler.read_bytes()), "builder_sha256": sha(Path(__file__).read_bytes())}
        os.replace(temporary, folder / FILENAME)
        encoded = (json.dumps(receipt, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
        receipt_temp = folder / "artifact.build.json"
        with receipt_temp.open("xb") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(receipt_temp, folder / "artifact.json")
        return verify(root)
    finally:
        if temporary.exists():
            temporary.unlink()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--public-config", type=Path)
    parser.add_argument("--verify", action="store_true")
    args = parser.parse_args()
    try:
        result = verify(args.root) if args.verify else build(args.root, args.public_config)
        print(json.dumps({key: result[key] for key in ("protocol", "filename", "size", "sha256", "signing")}, sort_keys=True))
        return 0
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
