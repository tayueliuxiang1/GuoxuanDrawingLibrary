from concurrent.futures import ThreadPoolExecutor
import os
from shutil import copyfile
from time import sleep, time
from types import SimpleNamespace

import pytest

from core.hashing import sha256_file
from core.security import SafetyGuard
from modules import autocad_bridge, section_dxf_cache
from modules.section_dimensions import read_native_dimensions
from tests.unit.test_section_dimensions import native_file


@pytest.fixture
def review(tmp_path, monkeypatch):
    dxf, doc = native_file(tmp_path)
    source = tmp_path / "drawing.dwg"
    source.write_bytes(b"test-source")
    cache = tmp_path / ".section_dxf_cache"
    state = SimpleNamespace(exports=0, version="A", xrefs=[], fail=False, delay=0)

    class Runner:
        config = SimpleNamespace(timeout_seconds=2)

        def __init__(self, config):
            pass

        def is_available(self):
            return True

        def inspect_and_export_dxf(self, copy, output, *, record_dimension_provenance):
            assert copy != source and record_dimension_provenance
            state.exports += 1
            sleep(state.delay)
            if state.fail:
                return autocad_bridge.DwgDiagnostic(ok=False)
            copyfile(dxf, output)
            return autocad_bridge.DwgDiagnostic(
                ok=True, xrefs=state.xrefs, dxf_exported=True,
                dimension_export_provenance={
                    "kind": "DWG_EXPORT",
                    "dwg_sha256": sha256_file(copy),
                    "dxf_sha256": sha256_file(output),
                    "autocad_version": state.version,
                    "export_parameters_version": autocad_bridge.DIMENSION_EXPORT_VERSION,
                    "entity_identity": "DXF_HANDLE",
                },
            )

    monkeypatch.setattr(autocad_bridge, "AcCoreConsoleRunner", Runner)
    monkeypatch.setattr(section_dxf_cache, "cache_identity", lambda digest, runner: {
        "source_sha256": digest,
        "console_version": state.version,
        "export_parameters_version": autocad_bridge.DIMENSION_EXPORT_VERSION,
    })

    def read(path=source, digest=None, guard=None):
        digest = digest or sha256_file(path)
        row = {"file_format": "dwg", "source_file_path": str(path), "source_sha256": digest}
        region = {"source_sha256": digest, "cad_to_crop": [[1, 0, 0], [0, -1, 0], [0, 0, 1]]}
        return read_native_dimensions(row, region, None, tmp_path, guard or SafetyGuard([]))

    return SimpleNamespace(read=read, state=state, cache=cache, source=source, dxf=dxf, doc=doc)


def test_hit_preserves_native_evidence_and_uses_content_identity(review):
    first = review.read()
    duplicate = review.source.with_name("copy.dwg")
    copyfile(review.source, duplicate)
    assert len(first[0]) == 2 and first[1] is None
    assert review.read(duplicate) == first
    assert review.state.exports == 1


def test_corrupt_entry_reexports_once(review):
    first = review.read()
    next(review.cache.glob("*.zip")).write_bytes(b"broken")
    assert review.read() == first == review.read()
    assert review.state.exports == 2


def test_changed_source_or_exporter_version_invalidates_cache(review):
    review.read()
    old_digest = sha256_file(review.source)
    review.source.write_bytes(b"new source")
    assert review.read(digest=old_digest) == ([], "STALE_EVIDENCE")
    assert review.read()[1] is None
    review.state.version = "B"
    assert review.read()[0][0]["provenance"]["autocad_version"] == "B"
    assert review.state.exports == 3


@pytest.mark.parametrize("external", ["diagnostic", "block"])
def test_external_dependencies_bypass_cache(review, external):
    if external == "diagnostic":
        review.state.xrefs = [{"path": "external.dwg"}]
    else:
        block = review.doc.blocks.new("external")
        block.block.dxf.flags = 4
        review.doc.saveas(review.dxf)
    assert review.read()[1] is None and review.read()[1] is None
    assert review.state.exports == 2
    assert not list(review.cache.glob("*.zip"))


def test_concurrent_reads_share_one_export(review):
    review.state.delay = 0.2
    with ThreadPoolExecutor(max_workers=3) as executor:
        futures = [executor.submit(review.read) for _ in range(3)]
        outcomes = [future.result(timeout=8) for future in futures]
    assert outcomes[0] == outcomes[1] == outcomes[2]
    assert outcomes[0][1] is None and review.state.exports == 1


def test_failed_export_and_unwritable_cache_are_not_reused(review):
    review.state.fail = True
    assert review.read() == ([], "SOURCE_PARSE_FAILED")
    review.state.fail = False
    guard = SafetyGuard([review.cache])
    assert review.read(guard=guard)[1] is None
    assert not list(review.cache.glob("*.zip"))
    assert review.read()[1] is None
    assert review.state.exports == 3


def test_expired_entry_is_replaced_without_touching_unmanaged_files(review, monkeypatch):
    first = review.read()
    entry = next(review.cache.glob("*.zip"))
    expired_at = time() - section_dxf_cache.TTL_SECONDS - 60
    os.utime(entry, (expired_at, expired_at))
    other = review.cache / "notes.zip"
    other.write_bytes(b"keep")
    os.utime(other, (expired_at, expired_at))
    monkeypatch.setattr(section_dxf_cache, "MAX_CACHE_BYTES", 1)

    assert review.read() == first
    assert review.state.exports == 2
    assert entry.stat().st_mtime > expired_at
    assert other.read_bytes() == b"keep"


def test_cache_write_error_does_not_hide_native_evidence(review, monkeypatch):
    def fail_write(*args):
        raise OSError("disk unavailable")

    monkeypatch.setattr(section_dxf_cache, "_publish", fail_write)
    result = review.read()
    assert result[1] is None and len(result[0]) == 2
    assert not list(review.cache.glob("*.zip"))
    assert review.read() == result and review.state.exports == 2
