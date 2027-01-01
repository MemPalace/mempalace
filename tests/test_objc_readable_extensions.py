"""Objective-C and Objective-C++ sources are mined (#419).

``.swift`` and ``.h`` were already read, so a project mine filed the headers of
an Objective-C codebase but silently skipped the ``.m`` / ``.mm``
implementations.
"""

from mempalace.miner import READABLE_EXTENSIONS, scan_project

OBJC_SOURCE = """#import "Greeter.h"

@implementation Greeter
- (NSString *)greet:(NSString *)name {
    return [NSString stringWithFormat:@"Hello %@", name];
}
@end
"""


def _scanned(root):
    return sorted(p.relative_to(root).as_posix() for p in scan_project(str(root)))


def test_objc_sources_are_readable():
    assert {".m", ".mm"} <= READABLE_EXTENSIONS


def test_scan_project_includes_objc_sources_case_insensitively(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "Greeter.m").write_text(OBJC_SOURCE, encoding="utf-8")
    (tmp_path / "src" / "Bridge.mm").write_text(OBJC_SOURCE, encoding="utf-8")
    (tmp_path / "src" / "Upper.M").write_text(OBJC_SOURCE, encoding="utf-8")

    assert _scanned(tmp_path) == ["src/Bridge.mm", "src/Greeter.m", "src/Upper.M"]
