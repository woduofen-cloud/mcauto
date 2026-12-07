use std::{env, fs, path::PathBuf};

fn main() {
    let source = PathBuf::from(env::var_os("CARGO_MANIFEST_DIR").expect("Cargo manifest directory"))
        .join("../mcauto/__init__.py");
    println!("cargo:rerun-if-changed={}", source.display());
    let text = fs::read_to_string(source).expect("read mcauto package version");
    let version = text
        .lines()
        .find_map(|line| line.strip_prefix("__version__ = \"")?.strip_suffix('"'))
        .expect("mcauto/__init__.py must define __version__");
    let cargo_version = env::var("CARGO_PKG_VERSION").expect("Cargo package version");
    let matches = match version.split_once("rc") {
        Some((base, number)) => cargo_version == format!("{base}-rc.{number}"),
        None => cargo_version == version,
    };
    assert!(matches, "Cargo version {cargo_version} must match mcauto {version}");
    println!("cargo:rustc-env=MCAUTO_VERSION={version}");
}
