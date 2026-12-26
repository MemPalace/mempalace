"""C/C++ sources must not be silently skipped by the project miner.

Same failure class as test_miner_jsonl_visibility.py: scan_project keeps
only files whose suffix is in READABLE_EXTENSIONS, so a missing suffix
drops the file. The entity detector keeps its own list, and without the
C/C++ suffixes there ``init`` has nothing to sample in a C-only repo.
"""

import tempfile
from pathlib import Path

from mempalace import entity_detector
from mempalace.miner import READABLE_EXTENSIONS, scan_project

C_CPP_EXTENSIONS = {".c", ".h", ".cpp", ".hpp", ".cc", ".hh"}


class TestCAndCppNotSilentlySkipped:
    def test_c_cpp_in_readable_extensions(self):
        missing = C_CPP_EXTENSIONS - READABLE_EXTENSIONS
        assert not missing, (
            f"READABLE_EXTENSIONS is missing C/C++ suffixes {sorted(missing)}; "
            "every such file in a mined project is silently skipped."
        )

    def test_scan_project_picks_up_c_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmpdir = Path(tmp)
            c_path = tmpdir / "probe.c"
            c_path.write_text(
                '#include <stdio.h>\nint main(void) { printf("hello\\n"); return 0; }\n'
            )
            found = [p.name for p in scan_project(str(tmpdir))]
            assert "probe.c" in found, f"scan_project silently dropped probe.c. Returned: {found}"

    def test_scan_project_picks_up_hh_file(self, tmp_path):
        (tmp_path / "probe.hh").write_text("class Probe {};\n", encoding="utf-8")
        assert [p.name for p in scan_project(str(tmp_path))] == ["probe.hh"]

    def test_entity_detector_samples_the_same_suffixes(self, tmp_path):
        suffixes = C_CPP_EXTENSIONS | {".cxx", ".inl"}
        for suffix in suffixes:
            (tmp_path / f"probe{suffix}").write_text("int probe;\n", encoding="utf-8")
        found = {p.suffix for p in entity_detector.scan_for_detection(str(tmp_path))}
        assert found == suffixes
