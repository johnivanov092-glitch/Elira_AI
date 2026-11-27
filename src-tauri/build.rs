fn main() {
    if !tauri_build::is_dev() {
        // Cargo owns frontend invalidation too, so a backend-only edit has no UI build.
        for path in ["src", "index.html", "package.json", "package-lock.json", "vite.config.ts",
                     "postcss.config.js", "tsconfig.json"] {
            println!("cargo:rerun-if-changed=../frontend/{path}");
        }
        if std::path::Path::new("../frontend/public").is_dir() {
            println!("cargo:rerun-if-changed=../frontend/public");
        }
        let npm = if cfg!(windows) { "npm.cmd" } else { "npm" };
        let status = std::process::Command::new(npm).current_dir("../frontend")
            .args(["run", "build"]).status().expect("could not start the frontend build");
        assert!(status.success(), "frontend build failed: {status}");
    }
    tauri_build::build()
}
