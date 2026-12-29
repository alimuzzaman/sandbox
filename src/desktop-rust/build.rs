fn main() {
    tauri_build::try_build(tauri_build::Attributes::new().app_manifest(
        tauri_build::AppManifest::new().commands(&[
            "choose_project_directory",
            "desktop_appearance",
            "retry_backend",
        ]),
    ))
    .expect("build the Sandbox Desktop application manifest");
}
