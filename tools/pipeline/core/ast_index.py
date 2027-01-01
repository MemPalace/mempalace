"""Zero-token Python AST & Rust module symbol index, test-impact mapper, and surgical context packer.

Builds an in-memory graph of `mempalace/`, `tests/`, and `crates/` in under 1 second:
- Symbol table (functions, classes, methods, line ranges, signatures)
- Import and reverse-caller graph across repository modules
- Deterministic test-impact mapping (touched source files -> minimal pytest targets)
- Subsystem classification matching MemPalace's architecture
- Surgical context packer (packs 4K-15K token bundles for LLM / reviewer workers)
"""

from __future__ import annotations

import ast
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from tools.pipeline.core.models import ContextBundle, RiskTier

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent

# High-risk path prefixes that trigger elevated risk tiering / review audit
HIGH_RISK_PREFIXES = (
    "mempalace/backends/",
    "mempalace/repair.py",
    "mempalace/migrate.py",
    "mempalace/knowledge_graph.py",
    "mempalace/integrity",
    "crates/",
    ".github/workflows/",
    "mempalace/config.py",
)

LOW_RISK_PREFIXES = (
    "docs/",
    "website/",
    "landing/",
    "examples/",
    "assets/",
    "tests/",
    "README.md",
    "CHANGELOG.md",
    "CONTRIBUTING.md",
    "ROADMAP.md",
)


@dataclass
class SymbolInfo:
    name: str
    kind: str  # "function" | "async_function" | "class" | "method"
    file_path: str
    lineno: int
    end_lineno: int
    signature: str = ""


def classify_file_subsystem(path: str) -> str:
    """Map a single repository file path to a MemPalace subsystem domain."""
    p = path.replace("\\", "/")
    if p.startswith("mempalace/mcp_server") or p.startswith("tests/mcp"):
        return "mcp_server"
    if p.startswith("mempalace/cli") or p == "mempalace/hooks_cli.py":
        return "cli"
    if p.startswith("mempalace/searcher") or "search" in Path(p).name and p.startswith("tests/"):
        return "searcher"
    if p.startswith("mempalace/backends/chroma") or "chroma" in p or "hnsw" in p:
        return "backends_chroma"
    if p.startswith("mempalace/backends/sqlite") or "sqlite_exact" in p:
        return "backends_sqlite"
    if p.startswith("mempalace/backends/qdrant") or "qdrant" in p:
        return "backends_qdrant"
    if p.startswith("mempalace/backends/milvus") or "milvus" in p:
        return "backends_milvus"
    if p.startswith("mempalace/backends/"):
        return "backends_core"
    if p.startswith("crates/") or p in ("Cargo.toml", "Cargo.lock") or "rust" in Path(p).name:
        return "rust_native"
    if p.startswith("hooks/") or "hook" in Path(p).name:
        return "hooks"
    if (
        p.startswith("mempalace/miner")
        or p.startswith("mempalace/convo_miner")
        or p.startswith("mempalace/normalize")
        or p.startswith("mempalace/format_miner")
        or p.startswith("mempalace/split_mega_files")
    ):
        return "miner"
    if "knowledge_graph" in p or "kg_" in p or "entity_" in p or "palace_graph" in p:
        return "knowledge_graph"
    if (
        "repair" in p
        or "integrity" in p
        or "migrate" in p
        or "exporter" in p
        or p.startswith("mempalace/palace")
    ):
        return "palace_ops"
    if "logstream" in p or "sync" in p or "mesh" in p or "peer" in p:
        return "logstream_sync"
    if (
        p.startswith("integrations/")
        or p.startswith("plugins/")
        or p.startswith("skills/")
        or p.startswith(".claude-plugin/")
        or p.startswith(".codex-plugin/")
        or p.startswith(".cursor-plugin/")
        or p.startswith(".dsh-plugin/")
    ):
        return "integrations"
    if p.startswith(".github/") or p in (
        "pyproject.toml",
        "uv.lock",
        "Dockerfile",
        "Dockerfile.gpu",
        "docker-compose.yml",
        ".pre-commit-config.yaml",
    ):
        return "ci_deps"
    if p.startswith(("docs/", "website/", "landing/", "examples/")) or p.endswith(".md"):
        return "docs"
    if p.startswith("benchmarks/"):
        return "benchmarks"
    if p.startswith("tests/"):
        return "tests_only"
    if p.startswith("mempalace/"):
        return "core_misc"
    return "other"


def classify_files_subsystem(files: list[str]) -> str:
    """Choose the dominant subsystem for a PR/issue given its touched files."""
    if not files:
        return "other"
    # Prioritize production code files over tests/docs/changelogs
    prod_counts: Counter[str] = Counter()
    all_counts: Counter[str] = Counter()
    for f in files:
        sub = classify_file_subsystem(f)
        all_counts[sub] += 1
        if sub not in ("tests_only", "docs", "other"):
            prod_counts[sub] += 1
    if prod_counts:
        return prod_counts.most_common(1)[0][0]
    return all_counts.most_common(1)[0][0]


def classify_risk_tier(files: list[str], additions: int, deletions: int) -> RiskTier:
    """Deterministic risk tiering for PRs."""
    total_churn = additions + deletions
    if not files:
        return RiskTier.MEDIUM
    if all(f.replace("\\", "/").startswith(LOW_RISK_PREFIXES) for f in files):
        return RiskTier.LOW
    if total_churn > 300 or len(files) > 10:
        return RiskTier.HIGH
    if any(f.replace("\\", "/").startswith(HIGH_RISK_PREFIXES) for f in files):
        return RiskTier.HIGH
    if total_churn <= 80 and len(files) <= 4:
        return RiskTier.LOW
    return RiskTier.MEDIUM


class RepoASTIndex:
    """Static AST symbol graph, import/reverse-caller map, and context packer."""

    def __init__(self, repo_root: Path = REPO_ROOT):
        self.repo_root = Path(repo_root)
        self.module_to_file: dict[str, str] = {}
        self.file_to_module: dict[str, str] = {}
        self.file_symbols: dict[str, list[SymbolInfo]] = {}
        self.symbol_to_files: dict[str, list[str]] = {}
        self.imports: dict[str, set[str]] = {}
        self.reverse_importers: dict[str, set[str]] = {}
        self.test_files: list[str] = []
        self.rust_files: list[str] = []
        self._built = False

    def build(self) -> RepoASTIndex:
        """Scan production code, maintainer tools, tests, and Rust sources."""
        self.module_to_file.clear()
        self.file_to_module.clear()
        self.file_symbols.clear()
        self.symbol_to_files.clear()
        self.imports.clear()
        self.reverse_importers.clear()
        self.test_files.clear()
        self.rust_files.clear()

        py_files: list[Path] = []
        for top in ("mempalace", "tools/pipeline", "tests"):
            base = self.repo_root / top
            if not base.is_dir():
                continue
            for p in sorted(base.rglob("*.py")):
                if "__pycache__" in p.parts:
                    continue
                py_files.append(p)

        # First pass: map module names <-> relative paths
        test_short_aliases: list[tuple[str, str]] = []
        for p in py_files:
            rel = p.relative_to(self.repo_root).as_posix()
            mod = self._path_to_module(rel)
            if mod:
                self.module_to_file[mod] = rel
                self.file_to_module[rel] = mod
                if rel.startswith("tests/") and mod.startswith("tests."):
                    short_mod = mod[len("tests.") :]
                    if short_mod and short_mod != "conftest":
                        test_short_aliases.append((short_mod, rel))
            if (
                rel.startswith("tests/")
                and not rel.startswith("tests/benchmarks/")
                and Path(rel).name.startswith("test_")
            ):
                self.test_files.append(rel)

        # pytest puts tests/ on sys.path, so sibling tests import helpers as
        # `from test_foo import ...` or `from coverage_gate import ...`.
        # Never shadow a real top-level package module.
        for short_mod, rel in test_short_aliases:
            self.module_to_file.setdefault(short_mod, rel)

        # Second pass: parse AST for symbols and imports
        for p in py_files:
            self._index_python_file(p)

        # Index Rust files for subsystem / context lookup
        crates_dir = self.repo_root / "crates"
        if crates_dir.is_dir():
            for p in sorted(crates_dir.rglob("*.rs")):
                self.rust_files.append(p.relative_to(self.repo_root).as_posix())

        self._built = True
        return self

    def _index_python_file(self, p: Path) -> None:
        rel = p.relative_to(self.repo_root).as_posix()
        try:
            source = p.read_text(encoding="utf-8", errors="replace")
            tree = ast.parse(source, filename=rel)
        except SyntaxError:
            return

        symbols = self._extract_file_symbols(tree, rel)
        imported_files = self._extract_file_imports(
            tree, self.file_to_module.get(rel, ""), is_package=p.name == "__init__.py"
        )
        # Palace packages load declared fragments into the package namespace
        # instead of importing them. Record those edges without executing code.
        if p.name == "__init__.py":
            for node in tree.body:
                if not isinstance(node, ast.Assign) or not any(
                    isinstance(target, ast.Name) and target.id == "_FRAGMENTS"
                    for target in node.targets
                ):
                    continue
                try:
                    fragments = ast.literal_eval(node.value)
                except (ValueError, TypeError, SyntaxError):
                    continue
                if not isinstance(fragments, (tuple, list)):
                    continue
                for name in fragments:
                    if not isinstance(name, str) or Path(name).name != name:
                        continue
                    fragment = (Path(rel).parent / name).as_posix()
                    if fragment in self.file_to_module:
                        imported_files.add(fragment)
        self.file_symbols[rel] = symbols
        self.imports[rel] = imported_files
        for target in imported_files:
            self.reverse_importers.setdefault(target, set()).add(rel)

    def _extract_file_symbols(self, tree: ast.Module, rel: str) -> list[SymbolInfo]:
        symbols: list[SymbolInfo] = []
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                kind = "async_function" if isinstance(node, ast.AsyncFunctionDef) else "function"
                symbols.append(
                    SymbolInfo(
                        name=node.name,
                        kind=kind,
                        file_path=rel,
                        lineno=node.lineno,
                        end_lineno=getattr(node, "end_lineno", node.lineno) or node.lineno,
                        signature=self._format_signature(node),
                    )
                )
                self.symbol_to_files.setdefault(node.name, []).append(rel)
            elif isinstance(node, ast.ClassDef):
                symbols.append(
                    SymbolInfo(
                        name=node.name,
                        kind="class",
                        file_path=rel,
                        lineno=node.lineno,
                        end_lineno=getattr(node, "end_lineno", node.lineno) or node.lineno,
                        signature=f"class {node.name}",
                    )
                )
                self.symbol_to_files.setdefault(node.name, []).append(rel)
                for child in node.body:
                    if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        qname = f"{node.name}.{child.name}"
                        symbols.append(
                            SymbolInfo(
                                name=qname,
                                kind="method",
                                file_path=rel,
                                lineno=child.lineno,
                                end_lineno=getattr(child, "end_lineno", child.lineno)
                                or child.lineno,
                                signature=self._format_signature(child),
                            )
                        )
                        self.symbol_to_files.setdefault(qname, []).append(rel)
        return symbols

    def _extract_file_imports(
        self, tree: ast.Module, current_mod: str, *, is_package: bool = False
    ) -> set[str]:
        imported_files: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    resolved = self._resolve_module(alias.name)
                    if resolved:
                        imported_files.add(resolved)
            elif isinstance(node, ast.ImportFrom):
                mod_name = self._resolve_relative_import(
                    current_mod, node.module, node.level, is_package=is_package
                )
                if not mod_name:
                    continue
                resolved = self._resolve_module(mod_name)
                if resolved:
                    imported_files.add(resolved)
                for alias in node.names:
                    if alias.name == "*":
                        continue
                    sub_resolved = self._resolve_module(f"{mod_name}.{alias.name}")
                    if sub_resolved:
                        imported_files.add(sub_resolved)
        return imported_files

    def ensure_built(self) -> None:
        if not self._built:
            self.build()

    @staticmethod
    def _path_to_module(rel: str) -> str:
        if not rel.endswith(".py"):
            return ""
        stem = rel[:-3]
        if stem.endswith("/__init__"):
            stem = stem[: -len("/__init__")]
        return stem.replace("/", ".")

    @staticmethod
    def _format_signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
        args = [a.arg for a in node.args.args]
        prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
        return f"{prefix} {node.name}({', '.join(args[:8])})"

    def _resolve_module(self, mod_name: str) -> str:
        if mod_name in self.module_to_file:
            return self.module_to_file[mod_name]
        # Walk up dotted prefix (e.g. mempalace.config.MempalaceConfig -> mempalace.config)
        parts = mod_name.split(".")
        while len(parts) > 1:
            parts.pop()
            candidate = ".".join(parts)
            if candidate in self.module_to_file:
                return self.module_to_file[candidate]
        return ""

    @staticmethod
    def _resolve_relative_import(
        current_mod: str, module: str | None, level: int, *, is_package: bool = False
    ) -> str:
        if level == 0:
            return module or ""
        package = current_mod if is_package else current_mod.rpartition(".")[0]
        parts = package.split(".") if package else []
        if level > len(parts):
            return ""
        base = parts[: len(parts) - level + 1]
        if module:
            base.append(module)
        return ".".join(base)

    def impacted_tests_for_files(self, files: list[str], max_tests: int | None = None) -> list[str]:
        """Follow all known reverse dependencies; only explicit previews are capped.

        This is conservative static selection, not proof of complete runtime
        coverage. Dynamic imports outside declared Palace fragments need review.
        """
        self.ensure_built()
        selected: set[str] = set()

        for raw in files:
            f = raw.replace("\\", "/")
            if f.startswith("tests/benchmarks/"):
                continue
            if f.startswith("tests/") and Path(f).name.startswith("test_") and f.endswith(".py"):
                if (self.repo_root / f).is_file():
                    selected.add(f)
                # Still walk reverse_importers so sibling tests importing
                # helpers from this test module are included.
                pending = [f]
                visited = {f}
                while pending:
                    for imp in self.reverse_importers.get(pending.pop(), set()):
                        if imp in visited or imp.startswith("tests/benchmarks/"):
                            continue
                        visited.add(imp)
                        if imp in self.test_files:
                            selected.add(imp)
                        pending.append(imp)
                continue

            pending = [f]
            visited = {f}
            while pending:
                for imp in self.reverse_importers.get(pending.pop(), set()):
                    if imp in visited or imp.startswith("tests/benchmarks/"):
                        continue
                    visited.add(imp)
                    if imp in self.test_files:
                        selected.add(imp)
                    pending.append(imp)

            # Filename stem heuristic (e.g., mempalace/repair.py -> tests/test_repair.py)
            stem = Path(f).stem
            if stem and stem != "__init__":
                for tf in self.test_files:
                    tf_stem = Path(tf).stem
                    if tf_stem == f"test_{stem}" or f"_{stem}" in tf_stem:
                        selected.add(tf)

        result = sorted(selected)
        return result if max_tests is None else result[:max_tests]

    def extract_candidate_files_from_text(self, text: str, limit: int = 8) -> list[str]:
        """Zero-token extraction of repo file paths and known symbols mentioned in issue text."""
        self.ensure_built()
        found: list[str] = []
        seen: set[str] = set()

        # 1. Explicit file paths like mempalace/searcher/pipeline.py or crates/...
        for m in re.finditer(
            r"(?:mempalace|tests|crates|hooks|scripts|integrations)/[A-Za-z0-9_./\-]+\.(?:py|rs|sh|toml|md|yml)",
            text,
        ):
            cand = m.group(0)
            if cand not in seen and (self.repo_root / cand).is_file():
                seen.add(cand)
                found.append(cand)

        # 2. Backtick-quoted or CamelCase / snake_case identifiers matching indexed symbols
        tokens = set(re.findall(r"\b[A-Za-z_][A-Za-z0-9_]{3,}\b", text))
        for tok in tokens:
            if tok in self.symbol_to_files:
                for fp in self.symbol_to_files[tok]:
                    if fp.startswith("mempalace/") and fp not in seen:
                        seen.add(fp)
                        found.append(fp)

        return found[:limit]

    def compact_repo_map(self, max_files: int = 80) -> str:
        """Compact ~2-4K token architectural map for NInfer issue-to-file routing."""
        self.ensure_built()
        lines: list[str] = []
        prod_files = sorted(f for f in self.file_symbols if f.startswith("mempalace/"))
        for fp in prod_files[:max_files]:
            syms = [s.name for s in self.file_symbols[fp] if s.kind != "method"][:8]
            sub = classify_file_subsystem(fp)
            lines.append(f"{fp} [{sub}]: {', '.join(syms)}")
        for rf in self.rust_files[:20]:
            lines.append(f"{rf} [rust_native]")
        return "\n".join(lines)

    def pack_context_bundle(
        self,
        item_type: str,
        item_number: int,
        title: str,
        body: str,
        target_files: list[str],
        max_chars: int = 36000,
    ) -> ContextBundle:
        """Build a surgical AST context bundle (~4K-12K tokens) for patch compilation."""
        self.ensure_built()
        valid_files = [f.replace("\\", "/") for f in target_files if (self.repo_root / f).is_file()]
        subsystem = classify_files_subsystem(valid_files)
        # The prompt below has a short preview; execution keeps the full target list.
        test_files = self.impacted_tests_for_files(valid_files)

        callers: set[str] = set()
        for f in valid_files:
            for c in self.reverse_importers.get(f, set()):
                if c.startswith("mempalace/") and c not in valid_files:
                    callers.add(c)

        sections: list[str] = [
            f"# {item_type.upper()} #{item_number}: {title}",
            f"Subsystem: {subsystem}",
            "## Description",
            body[:4000],
        ]
        used_chars = sum(len(s) for s in sections)
        symbols_meta: list[dict[str, object]] = []

        for f in valid_files:
            if used_chars >= max_chars:
                break
            content = (self.repo_root / f).read_text(encoding="utf-8", errors="replace")
            syms = self.file_symbols.get(f, [])
            for s in syms[:20]:
                symbols_meta.append(
                    {
                        "file": f,
                        "name": s.name,
                        "kind": s.kind,
                        "lines": [s.lineno, s.end_lineno],
                    }
                )
            budget = min(
                len(content), max(2000, (max_chars - used_chars) // max(1, len(valid_files)))
            )
            snippet = content[:budget]
            if len(content) > budget:
                snippet += f"\n# ... truncated ({len(content) - budget} chars remaining) ..."
            block = f"\n## File: {f}\n```python\n{snippet}\n```"
            sections.append(block)
            used_chars += len(block)

        if callers and used_chars < max_chars:
            caller_lines = []
            for cf in sorted(callers)[:8]:
                sigs = [s.signature for s in self.file_symbols.get(cf, [])[:6]]
                caller_lines.append(f"- {cf}: {'; '.join(sigs)}")
            block = "\n## Direct Callers (Signatures)\n" + "\n".join(caller_lines)
            sections.append(block)
            used_chars += len(block)

        if test_files and used_chars < max_chars:
            test_lines = []
            for tf in test_files[:4]:
                sigs = [
                    s.name for s in self.file_symbols.get(tf, []) if s.name.startswith("test_")
                ][:12]
                test_lines.append(f"- {tf}: {', '.join(sigs)}")
            block = "\n## Impacted Tests\n" + "\n".join(test_lines)
            sections.append(block)
            used_chars += len(block)

        packed = "\n".join(sections)
        return ContextBundle(
            item_type=item_type,
            item_number=item_number,
            title=title,
            subsystem=subsystem,
            target_files=valid_files,
            symbols=symbols_meta,
            callers=sorted(callers)[:12],
            test_files=test_files,
            estimated_tokens=max(1, len(packed) // 4),
            packed_prompt=packed,
        )
