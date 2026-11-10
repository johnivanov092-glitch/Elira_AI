"""Focused immutable artifact and inert native process checks; no registered machine is contacted."""
from __future__ import annotations

import ctypes
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import xml.etree.ElementTree as ET

import pytest

ROOT = Path(__file__).resolve().parents[2]
FOLDER = ROOT / "integrations/helpnet/bootstrap"
SPEC = importlib.util.spec_from_file_location("helpnet_bootstrap_builder_test", ROOT / "scripts/build_helpnet_bootstrap.py")
BUILDER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(BUILDER)


def test_frozen_artifact_matches_inputs_and_bytes():
    receipt = BUILDER.verify(ROOT)
    assert receipt["filename"] == "Helpnet-Setup.exe"
    assert receipt["signing"] == "unsigned"
    assert receipt["size"] < 16 * 1024 * 1024
    tree = ET.parse(FOLDER / "HelpnetSetup.manifest")
    level = tree.find(".//{urn:schemas-microsoft-com:asm.v3}requestedExecutionLevel")
    assert level.attrib == {"level": "requireAdministrator", "uiAccess": "false"}


@pytest.mark.skipif(os.name != "nt", reason="Windows PE resources")
def test_executable_contains_administrator_manifest():
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.LoadLibraryExW.argtypes = [ctypes.c_wchar_p, ctypes.c_void_p, ctypes.c_uint32]
    kernel.LoadLibraryExW.restype = ctypes.c_void_p
    kernel.FindResourceW.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
    kernel.FindResourceW.restype = ctypes.c_void_p
    kernel.LoadResource.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    kernel.LoadResource.restype = ctypes.c_void_p
    kernel.LockResource.argtypes = [ctypes.c_void_p]
    kernel.LockResource.restype = ctypes.c_void_p
    kernel.SizeofResource.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    kernel.SizeofResource.restype = ctypes.c_uint32
    kernel.FreeLibrary.argtypes = [ctypes.c_void_p]
    handle = kernel.LoadLibraryExW(str(FOLDER / "Helpnet-Setup.exe"), None, 2)
    assert handle
    try:
        resource = kernel.FindResourceW(handle, ctypes.c_void_p(1), ctypes.c_void_p(24))
        assert resource
        raw = ctypes.string_at(kernel.LockResource(kernel.LoadResource(handle, resource)), kernel.SizeofResource(handle, resource))
        assert b'level="requireAdministrator"' in raw
        assert b'uiAccess="false"' in raw
    finally:
        kernel.FreeLibrary(handle)


@pytest.mark.skipif(os.name != "nt", reason="Windows native inert fixtures")
def test_native_protocol_package_and_once_guards(tmp_path):
    compiler = Path(os.environ["SystemRoot"]) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
    executable = tmp_path / "bootstrap-native-tests.exe"
    command = [str(compiler), "/nologo", "/utf8output", "/codepage:65001", "/warnaserror+", "/langversion:5", "/target:exe", "/platform:x64",
               "/main:Helpnet.Bootstrap.NativeTests", "/out:" + str(executable),
               "/resource:" + str(FOLDER / "transport.json") + ",Helpnet.Transport",
               *("/reference:" + str(compiler.parent / name) for name in BUILDER.REFERENCES),
               str(FOLDER / "HelpnetSetup.cs"), str(FOLDER / "HelpnetSetup.Tests.cs")]
    compiled = subprocess.run(command, capture_output=True, timeout=60, creationflags=subprocess.CREATE_NO_WINDOW)
    assert compiled.returncode == 0, compiled.stdout.decode("utf-8", errors="replace")
    # Framework's legacy path limit also counts the atomic-file suffix. Keep
    # inert fixtures short; production uses the fixed ProgramData anchor.
    with tempfile.TemporaryDirectory(prefix="hnb-") as fixture:
        result = subprocess.run([str(executable), str(Path(fixture) / "private")], capture_output=True, timeout=90, creationflags=subprocess.CREATE_NO_WINDOW)
        assert result.returncode == 0, result.stdout.decode("utf-8", errors="replace") + result.stderr.decode("utf-8", errors="replace")
        assert b"native assertions=" in result.stdout
