use clap::{Parser, Subcommand};
use mempalace_core::VectorIndex;
use std::ffi::OsString;
use std::io;
use std::path::{Path, PathBuf};
use std::time::Instant;

#[derive(Parser)]
#[command(name = "mempalace-native")]
#[command(about = "MemPalace Native High-Performance Engine (Rust)", long_about = None)]
struct Cli {
    #[command(subcommand)]
    command: Commands,
}

#[derive(Subcommand)]
enum Commands {
    /// Show statistics and taxonomy for a palace database
    Stats {
        /// Database path; defaults to the configured palace's SQLite database.
        #[arg(short, long)]
        db: Option<String>,

        #[arg(short, long)]
        collection: Option<String>,
    },
    /// Benchmark query latency and memory usage on live data
    Bench {
        /// Database path; defaults to the configured palace's SQLite database.
        #[arg(short, long)]
        db: Option<String>,

        #[arg(short, long)]
        collection: Option<String>,

        #[arg(short, long, default_value_t = 10)]
        k: usize,

        #[arg(short, long, default_value_t = 25)]
        iterations: usize,
    },
    /// Search palace using an input vector
    Search {
        /// JSON array of embedding floats, or '-' to read the array from stdin
        #[arg(long)]
        vector: String,
        /// Database path; defaults to the configured palace's SQLite database.
        #[arg(short, long)]
        db: Option<String>,

        #[arg(short, long)]
        collection: Option<String>,

        #[arg(short, long, default_value_t = 10)]
        k: usize,

        #[arg(short, long)]
        wing: Option<String>,
    },
}

fn expand_user(path: PathBuf, home: Option<&Path>) -> io::Result<PathBuf> {
    if let Ok(suffix) = path.strip_prefix("~") {
        return home.map(|base| base.join(suffix)).ok_or_else(|| {
            io::Error::new(
                io::ErrorKind::NotFound,
                "home is unavailable; pass --db explicitly",
            )
        });
    }
    if path.as_os_str().as_encoded_bytes().starts_with(b"~") {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "named-user home expansion is unsupported; use an absolute path (--db for a database)",
        ));
    }
    Ok(path)
}

fn dirs_or_home() -> Option<PathBuf> {
    let home = if cfg!(windows) {
        std::env::var_os("USERPROFILE").or_else(|| {
            let drive = std::env::var_os("HOMEDRIVE")?;
            let mut path = drive;
            path.push(std::env::var_os("HOMEPATH")?);
            Some(path)
        })
    } else {
        std::env::var_os("HOME")
    };
    home.filter(|value| !value.is_empty()).map(PathBuf::from)
}

fn absolute_lexical(path: PathBuf) -> io::Result<PathBuf> {
    // Match Python abspath, not canonicalize: collapse .. before the OS
    // follows symlinks, without requiring the destination to exist.
    // Python removes redundant/trailing separators before GetFullPathNameW.
    // Otherwise a separator can shield a terminal ASCII space on Windows.
    #[cfg(windows)]
    let path = path.components().as_path();
    let absolute = std::path::absolute(path)?;
    let mut normalized = PathBuf::new();
    for part in absolute.components() {
        match part {
            std::path::Component::CurDir => {}
            std::path::Component::ParentDir => {
                normalized.pop();
            }
            other => normalized.push(other.as_os_str()),
        }
    }
    Ok(normalized)
}

fn default_database<F>(env: F, home: Option<&Path>) -> io::Result<PathBuf>
where
    F: Fn(&str) -> Option<OsString>,
{
    // Match mempalace.paths/config precedence without importing Python or
    // opening a database. Never create or migrate a palace while resolving it.
    for key in [
        "MEMPALACE_PALACE_PATH",
        "MEMPALACE_PALACE",
        "MEMPAL_PALACE_PATH",
    ] {
        if let Some(value) = env(key).filter(|value| !value.is_empty()) {
            return Ok(absolute_lexical(expand_user(PathBuf::from(value), home)?)?
                .join("sqlite_exact.sqlite3"));
        }
    }
    let nonblank = |key: &str| env(key).filter(|value| !value.to_string_lossy().trim().is_empty());
    let legacy = home.map(|base| base.join(".mempalace"));
    let installed_legacy = legacy.filter(|base| {
        base.is_dir()
            && (["config.json", "people_map.json"]
                .iter()
                .any(|marker| base.join(marker).is_file())
                || base.join("palace/chroma.sqlite3").is_file())
    });
    let config_dir = if let Some(value) = nonblank("MEMPALACE_CONFIG_DIR") {
        expand_user(PathBuf::from(value), home)?
    } else if let Some(legacy) = installed_legacy {
        legacy
    } else if let Some(xdg) = nonblank("XDG_CONFIG_HOME") {
        let path = expand_user(PathBuf::from(xdg), home)?;
        if path.is_absolute() {
            path.join("mempalace")
        } else {
            home.ok_or_else(|| {
                io::Error::new(
                    io::ErrorKind::NotFound,
                    "home is unavailable; pass --db explicitly",
                )
            })?
            .join(".config/mempalace")
        }
    } else {
        home.ok_or_else(|| {
            io::Error::new(
                io::ErrorKind::NotFound,
                "home is unavailable; pass --db explicitly",
            )
        })?
        .join(".config/mempalace")
    };
    let config = match std::fs::read(config_dir.join("config.json")) {
        Ok(bytes) => {
            let bytes = bytes.strip_prefix(&[0xef, 0xbb, 0xbf]).unwrap_or(&bytes);
            let value: serde_json::Value = serde_json::from_slice(bytes)
                .map_err(|err| io::Error::new(io::ErrorKind::InvalidData, err))?;
            if !value.is_object() {
                return Err(io::Error::new(
                    io::ErrorKind::InvalidData,
                    "config must be an object",
                ));
            }
            Some(value)
        }
        Err(err) if err.kind() == io::ErrorKind::NotFound => None,
        Err(err) => return Err(err),
    };
    let palace = match config.as_ref().and_then(|value| value.get("palace_path")) {
        Some(serde_json::Value::String(path)) if !path.is_empty() => {
            let path = expand_user(PathBuf::from(path), home)?;
            // A relative path starts at the folder of config.json, not at the
            // current one. has_root: "/palace" is not absolute on Windows.
            if path.is_absolute() || path.has_root() {
                path
            } else {
                absolute_lexical(config_dir.join(path))?
            }
        }
        None | Some(serde_json::Value::Null | serde_json::Value::String(_)) => {
            config_dir.join("palace")
        }
        Some(_) => {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "configured palace_path must be a string; pass --db explicitly",
            ))
        }
    };
    Ok(palace.join("sqlite_exact.sqlite3"))
}

fn resolve_database(explicit: Option<&str>) -> io::Result<PathBuf> {
    let home = dirs_or_home();
    if let Some(path) = explicit {
        return expand_user(PathBuf::from(path), home.as_deref());
    }
    default_database(|key| std::env::var_os(key), home.as_deref())
}

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let cli = Cli::parse();

    match cli.command {
        Commands::Stats { db, collection } => {
            let path = resolve_database(db.as_deref())?;
            println!("Opening MemPalace database: {}", path.display());
            let t0 = Instant::now();
            let index = VectorIndex::load_from_sqlite(&path, collection.as_deref())?;
            let load_dur = t0.elapsed();

            println!("Loaded {} documents in {:?}", index.len(), load_dur);
            println!("Embedding dimension: {}", index.dim());

            let wings = index.wing_counts();
            println!("\nTaxonomy by Wing ({} total wings):", wings.len());
            let mut sorted_wings: Vec<_> = wings.into_iter().collect();
            sorted_wings.sort_by_key(|wing| std::cmp::Reverse(wing.1));
            for (wing, count) in sorted_wings.iter().take(15) {
                println!("  - {:<30} : {:>6} docs", wing, count);
            }
            if sorted_wings.len() > 15 {
                println!("  ... and {} more wings", sorted_wings.len() - 15);
            }
        }
        Commands::Bench {
            db,
            collection,
            k,
            iterations,
        } => {
            if k == 0 || iterations == 0 {
                return Err("bench requires k > 0 and iterations > 0".into());
            }
            let path = resolve_database(db.as_deref())?;
            println!("==================================================");
            println!(" MemPalace Native Rust Benchmark");
            println!(" Database: {}", path.display());
            println!(" Target k: {}, Iterations: {}", k, iterations);
            println!("==================================================");

            let t0 = Instant::now();
            let index = VectorIndex::load_from_sqlite(&path, collection.as_deref())?;
            let load_ms = t0.elapsed().as_secs_f64() * 1000.0;
            println!("Loaded {} rows in {:.2} ms", index.len(), load_ms);

            if index.is_empty() {
                println!("Database is empty, nothing to benchmark.");
                return Ok(());
            }

            // Create test query vector
            let mut q = vec![0.0f32; index.dim()];
            q[0] = 1.0;

            // Cold query
            let t_cold = Instant::now();
            let hits = index.query(&q, k, None)?;
            let cold_ms = t_cold.elapsed().as_secs_f64() * 1000.0;
            println!(
                "Cold 1st Query: {:.2} ms (top hit: {} dist: {:.6})",
                cold_ms, hits[0].id, hits[0].distance
            );

            // Warm single-thread queries
            let mut warm_times = Vec::with_capacity(iterations);
            for _ in 0..iterations {
                let t = Instant::now();
                let _ = index.query(&q, k, None)?;
                warm_times.push(t.elapsed().as_secs_f64() * 1000.0);
            }
            warm_times.sort_by(|a, b| a.partial_cmp(b).unwrap());
            let p50 = warm_times[warm_times.len() / 2];
            let p95 = warm_times[(warm_times.len() as f64 * 0.95) as usize];
            let p99 = warm_times[(warm_times.len() as f64 * 0.99) as usize];
            println!(
                "Warm Query (Single-thread): p50={:.2} ms, p95={:.2} ms, p99={:.2} ms",
                p50, p95, p99
            );

            // Warm multi-thread (parallel) queries
            let mut par_times = Vec::with_capacity(iterations);
            for _ in 0..iterations {
                let t = Instant::now();
                let _ = index.query_parallel(&q, k, None)?;
                par_times.push(t.elapsed().as_secs_f64() * 1000.0);
            }
            par_times.sort_by(|a, b| a.partial_cmp(b).unwrap());
            let par_p50 = par_times[par_times.len() / 2];
            let par_p95 = par_times[(par_times.len() as f64 * 0.95) as usize];
            println!(
                "Warm Query (Multi-thread):   p50={:.2} ms, p95={:.2} ms",
                par_p50, par_p95
            );
            println!("==================================================");
        }
        Commands::Search {
            db,
            collection,
            k,
            wing,
            vector,
        } => {
            let path = resolve_database(db.as_deref())?;
            let index = VectorIndex::load_from_sqlite(&path, collection.as_deref())?;
            let input = if vector == "-" {
                std::io::read_to_string(std::io::stdin())?
            } else {
                vector
            };
            let q: Vec<f32> = serde_json::from_str(&input)?;
            let hits = index.query_parallel(&q, k, wing.as_deref())?;
            let json = serde_json::to_string_pretty(&hits)?;
            println!("{}", json);
        }
    }

    Ok(())
}

#[cfg(test)]
mod path_tests {
    use super::*;
    use std::collections::HashMap;

    fn resolve(vars: &[(&str, &Path)], home: Option<&Path>) -> io::Result<PathBuf> {
        let vars: HashMap<_, _> = vars
            .iter()
            .map(|(key, value)| (*key, value.as_os_str().to_owned()))
            .collect();
        default_database(|key| vars.get(key).cloned(), home)
    }

    #[test]
    fn fresh_install_uses_xdg_or_home_config_not_an_empty_legacy_dir() {
        let temp = tempfile::tempdir().unwrap();
        let home = temp.path().join("home");
        std::fs::create_dir_all(home.join(".mempalace/palace")).unwrap();
        assert_eq!(
            resolve(&[], Some(&home)).unwrap(),
            home.join(".config/mempalace/palace/sqlite_exact.sqlite3")
        );
        let xdg = temp.path().join("xdg spaces");
        assert_eq!(
            resolve(&[("XDG_CONFIG_HOME", &xdg)], Some(&home)).unwrap(),
            xdg.join("mempalace/palace/sqlite_exact.sqlite3")
        );
        assert_eq!(
            resolve(&[("XDG_CONFIG_HOME", &xdg)], None).unwrap(),
            xdg.join("mempalace/palace/sqlite_exact.sqlite3")
        );
        assert!(!xdg.exists(), "resolution must not create a palace");
    }

    #[test]
    fn real_legacy_install_wins_over_xdg_but_not_explicit_config_dir() {
        for marker in ["config.json", "people_map.json", "palace/chroma.sqlite3"] {
            let temp = tempfile::tempdir().unwrap();
            let home = temp.path().join("home");
            let legacy = home.join(".mempalace");
            let file = legacy.join(marker);
            std::fs::create_dir_all(file.parent().unwrap()).unwrap();
            std::fs::write(file, b"{}").unwrap();
            let xdg = temp.path().join("xdg");
            assert_eq!(
                resolve(&[("XDG_CONFIG_HOME", &xdg)], Some(&home)).unwrap(),
                legacy.join("palace/sqlite_exact.sqlite3")
            );
            let explicit = temp.path().join("explicit");
            assert_eq!(
                resolve(
                    &[
                        ("MEMPALACE_CONFIG_DIR", &explicit),
                        ("XDG_CONFIG_HOME", &xdg)
                    ],
                    Some(&home)
                )
                .unwrap(),
                explicit.join("palace/sqlite_exact.sqlite3")
            );
        }
    }

    #[test]
    fn environment_palace_precedence_preserves_path_whitespace_without_home() {
        let temp = tempfile::tempdir().unwrap();
        let first = Path::new(" primary ");
        // Ordinary Windows paths normalize terminal ASCII spaces. Keep the
        // leading space; use a relative path so this also detects trim_start.
        let expected_first = std::env::current_dir().unwrap().join(if cfg!(windows) {
            " primary"
        } else {
            " primary "
        });
        let alias = temp.path().join("alias");
        let old_alias = temp.path().join("old");
        assert_eq!(
            resolve(
                &[
                    ("MEMPALACE_PALACE_PATH", first),
                    ("MEMPALACE_PALACE", &alias),
                    ("MEMPAL_PALACE_PATH", &old_alias)
                ],
                None
            )
            .unwrap(),
            expected_first.join("sqlite_exact.sqlite3")
        );
        assert_eq!(
            resolve(
                &[
                    ("MEMPALACE_PALACE", &alias),
                    ("MEMPAL_PALACE_PATH", &old_alias)
                ],
                None
            )
            .unwrap(),
            alias.join("sqlite_exact.sqlite3")
        );
        assert_eq!(
            resolve(&[("MEMPAL_PALACE_PATH", &old_alias)], None).unwrap(),
            old_alias.join("sqlite_exact.sqlite3")
        );
    }

    #[test]
    fn all_palace_aliases_preserve_relative_leading_and_unicode_whitespace() {
        let cwd = std::env::current_dir().unwrap();
        for key in [
            "MEMPALACE_PALACE_PATH",
            "MEMPALACE_PALACE",
            "MEMPAL_PALACE_PATH",
        ] {
            for spelling in [" leading", "trailing\u{a0}"] {
                assert_eq!(
                    resolve(&[(key, Path::new(spelling))], None).unwrap(),
                    cwd.join(spelling).join("sqlite_exact.sqlite3"),
                    "{key}: {spelling:?}"
                );
            }
        }
    }

    #[test]
    fn palace_terminal_separators_are_normalized_before_platform_abspath() {
        let cwd = std::env::current_dir().unwrap();
        let expected = cwd
            .join(if cfg!(windows) {
                " primary"
            } else {
                " primary "
            })
            .join("sqlite_exact.sqlite3");
        for key in [
            "MEMPALACE_PALACE_PATH",
            "MEMPALACE_PALACE",
            "MEMPAL_PALACE_PATH",
        ] {
            for spelling in [" primary /", " primary /./"] {
                assert_eq!(
                    resolve(&[(key, Path::new(spelling))], None).unwrap(),
                    expected,
                    "{key}: {spelling:?}"
                );
            }
        }
    }

    #[cfg(windows)]
    #[test]
    fn normal_component_must_not_be_reinterpreted_as_a_drive_prefix() {
        // Keep this one literal: joining the middle segment would itself
        // reinterpret it as a drive prefix before the resolver sees it.
        let input = Path::new(r"C:\kept\C:tmp\..\palace");
        for key in [
            "MEMPALACE_PALACE_PATH",
            "MEMPALACE_PALACE",
            "MEMPAL_PALACE_PATH",
        ] {
            assert_eq!(
                resolve(&[(key, input)], None).unwrap(),
                Path::new(r"C:\kept\palace\sqlite_exact.sqlite3")
            );
        }
    }

    #[test]
    fn relative_xdg_is_ignored_and_configured_palace_is_honoured() {
        let temp = tempfile::tempdir().unwrap();
        let home = temp.path().join("home");
        assert_eq!(
            resolve(&[("XDG_CONFIG_HOME", Path::new("relative"))], Some(&home)).unwrap(),
            home.join(".config/mempalace/palace/sqlite_exact.sqlite3")
        );
        let config = temp.path().join("config");
        std::fs::create_dir(&config).unwrap();
        std::fs::write(
            config.join("config.json"),
            b"{\"palace_path\":\"~/stored palace\"}",
        )
        .unwrap();
        assert_eq!(
            resolve(&[("MEMPALACE_CONFIG_DIR", &config)], Some(&home)).unwrap(),
            home.join("stored palace/sqlite_exact.sqlite3")
        );
        std::fs::write(config.join("config.json"), b"{\"palace_path\":42}").unwrap();
        assert!(resolve(&[("MEMPALACE_CONFIG_DIR", &config)], Some(&home)).is_err());
        std::fs::write(config.join("config.json"), b"{broken").unwrap();
        assert!(resolve(&[("MEMPALACE_CONFIG_DIR", &config)], Some(&home)).is_err());
    }

    #[test]
    fn configured_relative_palace_starts_at_the_config_folder() {
        // Same rule as MempalaceConfig.palace_path in mempalace/config.py.
        let temp = tempfile::tempdir().unwrap();
        let config = temp.path().join("config");
        std::fs::create_dir(&config).unwrap();
        let absolute = temp.path().join("absolute");
        for (value, palace) in [
            (serde_json::json!("mypalace"), config.join("mypalace")),
            (serde_json::json!("../shared"), temp.path().join("shared")),
            (serde_json::json!(absolute), absolute.clone()),
            (serde_json::json!(""), config.join("palace")),
            (serde_json::json!(null), config.join("palace")),
        ] {
            let body = serde_json::json!({ "palace_path": value }).to_string();
            std::fs::write(config.join("config.json"), body).unwrap();
            assert_eq!(
                resolve(&[("MEMPALACE_CONFIG_DIR", &config)], None).unwrap(),
                palace.join("sqlite_exact.sqlite3"),
                "{value}"
            );
        }
    }

    #[test]
    fn explicit_database_and_tilde_are_preserved_and_missing_home_is_clear() {
        assert_eq!(
            expand_user(PathBuf::from("relative.db"), None).unwrap(),
            PathBuf::from("relative.db")
        );
        assert!(expand_user(PathBuf::from("~/test.db"), None).is_err());
        assert_eq!(
            expand_user(PathBuf::from("~/test.db"), Some(Path::new("home"))).unwrap(),
            PathBuf::from("home/test.db")
        );
        assert!(resolve(&[], None).is_err());
        for args in [
            vec!["native", "stats"],
            vec!["native", "bench"],
            vec!["native", "search", "--vector", "[1]"],
        ] {
            let cli = Cli::try_parse_from(args).unwrap();
            match cli.command {
                Commands::Stats { db, .. }
                | Commands::Bench { db, .. }
                | Commands::Search { db, .. } => assert!(db.is_none()),
            }
        }
        let cli = Cli::try_parse_from(["native", "stats", "--db", "my exact.db"]).unwrap();
        match cli.command {
            Commands::Stats { db, .. } => assert_eq!(db.as_deref(), Some("my exact.db")),
            _ => panic!("wrong command"),
        }
    }
    #[test]
    fn environment_paths_are_absolute_and_lexically_normalized() {
        for key in [
            "MEMPALACE_PALACE_PATH",
            "MEMPALACE_PALACE",
            "MEMPAL_PALACE_PATH",
        ] {
            let actual = resolve(&[(key, Path::new("discard/../palace"))], None).unwrap();
            assert_eq!(
                actual,
                std::env::current_dir()
                    .unwrap()
                    .join("palace/sqlite_exact.sqlite3")
            );
        }
    }

    #[cfg(unix)]
    #[test]
    fn environment_parent_components_do_not_follow_symlink_targets() {
        let temp = tempfile::tempdir().unwrap();
        let other = temp.path().join("other");
        std::fs::create_dir_all(other.join("target")).unwrap();
        std::os::unix::fs::symlink(other.join("target"), temp.path().join("link")).unwrap();
        let value = temp.path().join("link/../palace");
        assert_eq!(
            resolve(&[("MEMPALACE_PALACE_PATH", &value)], None).unwrap(),
            temp.path().join("palace/sqlite_exact.sqlite3")
        );
    }

    #[test]
    fn named_user_tilde_is_rejected_before_becoming_a_relative_path() {
        for value in [
            "~alice",
            "~alice/config",
            "~unknown-user/database.sqlite3",
            "~名/palace",
        ] {
            for home in [None, Some(Path::new("current-home"))] {
                let error = expand_user(PathBuf::from(value), home).unwrap_err();
                assert_eq!(error.kind(), io::ErrorKind::InvalidInput);
                assert!(error.to_string().contains("absolute path"));
                assert!(error.to_string().contains("--db"));
            }
        }
        for literal in ["relative/~alice/database", "./~alice/database"] {
            assert_eq!(
                expand_user(PathBuf::from(literal), None).unwrap(),
                PathBuf::from(literal)
            );
        }
        assert_eq!(
            expand_user(PathBuf::from("~"), Some(Path::new("current-home"))).unwrap(),
            PathBuf::from("current-home")
        );
    }

    #[test]
    fn named_home_is_rejected_in_environment_and_config_without_creating_database() {
        let temp = tempfile::tempdir().unwrap();
        let home = temp.path().join("home");
        for key in [
            "MEMPALACE_PALACE_PATH",
            "MEMPALACE_PALACE",
            "MEMPAL_PALACE_PATH",
            "MEMPALACE_CONFIG_DIR",
            "XDG_CONFIG_HOME",
        ] {
            let error = resolve(&[(key, Path::new("~alice/palace"))], Some(&home)).unwrap_err();
            assert_eq!(error.kind(), io::ErrorKind::InvalidInput);
        }
        assert!(!home.exists());
        let config = temp.path().join("config");
        std::fs::create_dir(&config).unwrap();
        let body = b"{\"palace_path\":\"~alice/palace\"}";
        std::fs::write(config.join("config.json"), body).unwrap();
        let error = resolve(&[("MEMPALACE_CONFIG_DIR", &config)], Some(&home)).unwrap_err();
        assert_eq!(error.kind(), io::ErrorKind::InvalidInput);
        assert_eq!(std::fs::read(config.join("config.json")).unwrap(), body);
        assert_eq!(std::fs::read_dir(&config).unwrap().count(), 1);
    }

    #[test]
    fn every_command_rejects_named_home_in_explicit_database() {
        for args in [
            vec!["native", "stats", "--db", "~alice/db.sqlite3"],
            vec!["native", "bench", "--db", "~alice/db.sqlite3"],
            vec![
                "native",
                "search",
                "--db",
                "~alice/db.sqlite3",
                "--vector",
                "[1]",
            ],
        ] {
            let cli = Cli::try_parse_from(args).unwrap();
            let db = match cli.command {
                Commands::Stats { db, .. }
                | Commands::Bench { db, .. }
                | Commands::Search { db, .. } => db,
            };
            let error = resolve_database(db.as_deref()).unwrap_err();
            assert_eq!(error.kind(), io::ErrorKind::InvalidInput);
        }
    }
}
