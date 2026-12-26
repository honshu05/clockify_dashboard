use std::path::PathBuf;
use std::process::Command;

fn main() {
    println!("cargo:rerun-if-changed=touchid_helper.swift");

    // Compile tiny native macOS Touch ID / LocalAuthentication helper when on macOS
    #[cfg(target_os = "macos")]
    {
        let swift_src = PathBuf::from("touchid_helper.swift");
        if swift_src.exists() {
            let out_dir = PathBuf::from(std::env::var("OUT_DIR").unwrap());
            // Place alongside target/{debug,release}/terranix-touchid
            if let Some(profile_dir) = out_dir.ancestors().nth(4) {
                let bin_out = profile_dir.join("terranix-touchid");
                let status = Command::new("swiftc")
                    .args([
                        "-O",
                        swift_src.to_str().unwrap(),
                        "-o",
                        bin_out.to_str().unwrap(),
                        "-framework",
                        "LocalAuthentication",
                        "-framework",
                        "Foundation",
                    ])
                    .status();
                match status {
                    Ok(st) if st.success() => {
                        println!("cargo:warning=Compiled native Touch ID helper at {}", bin_out.display());
                    }
                    _ => {
                        println!("cargo:warning=Could not compile touchid_helper.swift; Touch ID will report unavailable.");
                    }
                }
            }
        }
    }

    tauri_build::build()
}
