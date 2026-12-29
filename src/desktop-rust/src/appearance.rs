use std::fs::{self, File, OpenOptions};
use std::io::{self, Read};
use std::path::{Path, PathBuf};
use std::sync::Mutex;

use serde::{Deserialize, Serialize};

const FILE_NAME: &str = "appearance.json";
const MAX_BYTES: u64 = 256;

#[derive(Clone, Copy, Default, Deserialize, Serialize, PartialEq, Eq, Debug)]
#[serde(rename_all = "lowercase")]
pub enum Layout {
    #[default]
    Workspace,
    Infrastructure,
    Native,
}

#[derive(Clone, Copy, Default, Deserialize, Serialize, PartialEq, Eq, Debug)]
#[serde(rename_all = "lowercase")]
pub enum Color {
    #[default]
    Auto,
    Light,
    Dark,
}

#[derive(Clone, Copy, Default, Deserialize, Serialize, PartialEq, Eq, Debug)]
#[serde(deny_unknown_fields)]
pub struct Preferences {
    layout: Layout,
    color: Color,
}

#[derive(Deserialize)]
#[serde(
    tag = "name",
    content = "value",
    rename_all = "lowercase",
    deny_unknown_fields
)]
pub enum Change {
    Layout(Layout),
    Color(Color),
}

pub struct Store {
    directory: Option<PathBuf>,
    current: Mutex<Preferences>,
}

impl Store {
    pub fn new(directory: Option<PathBuf>) -> Self {
        let current = directory
            .as_ref()
            .and_then(|dir| load(&dir.join(FILE_NAME)))
            .unwrap_or_default();
        Self {
            directory,
            current: Mutex::new(current),
        }
    }

    pub fn get(&self) -> Preferences {
        *self.current.lock().expect("desktop appearance lock")
    }

    pub fn set(&self, change: Change) -> io::Result<Preferences> {
        let mut current = self.current.lock().expect("desktop appearance lock");
        match change {
            Change::Layout(layout) => current.layout = layout,
            Change::Color(color) => current.color = color,
        }
        let directory = self
            .directory
            .as_ref()
            .ok_or_else(|| io::Error::other("Desktop app data directory unavailable"))?;
        save(directory, &current)?;
        Ok(*current)
    }
}

fn load(path: &Path) -> Option<Preferences> {
    // Only load a small regular file. Never follow a link at the preference path.
    let metadata = fs::symlink_metadata(path).ok()?;
    if !metadata.is_file() || metadata.len() > MAX_BYTES {
        return None;
    }
    let mut bytes = Vec::new();
    File::open(path)
        .ok()?
        .take(MAX_BYTES + 1)
        .read_to_end(&mut bytes)
        .ok()?;
    if bytes.len() as u64 > MAX_BYTES {
        return None;
    }
    serde_json::from_slice(&bytes).ok()
}

fn save(directory: &Path, preferences: &Preferences) -> io::Result<()> {
    fs::create_dir_all(directory)?;
    // Write beside the destination so rename can atomically replace it.
    let suffix = crate::policy::new_token().map_err(io::Error::other)?;
    let temporary = directory.join(format!(".{FILE_NAME}.{suffix}.tmp"));
    let mut options = OpenOptions::new();
    options.write(true).create_new(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.mode(0o600);
    }
    let mut file = options.open(&temporary)?;
    let written = serde_json::to_writer(&mut file, preferences)
        .map_err(io::Error::from)
        .and_then(|()| file.sync_all());
    drop(file);
    let result = written.and_then(|()| fs::rename(&temporary, directory.join(FILE_NAME)));
    if result.is_err() {
        let _ = fs::remove_file(temporary);
    }
    result
}

#[cfg(test)]
mod tests {
    use super::*;

    struct TestDirectory(PathBuf);

    impl TestDirectory {
        fn new() -> Self {
            let name = format!("sandbox-appearance-{}", crate::policy::new_token().unwrap());
            let path = std::env::temp_dir().join(name);
            fs::create_dir(&path).unwrap();
            Self(path)
        }
    }

    impl Drop for TestDirectory {
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.0);
        }
    }

    #[test]
    fn changes_survive_a_new_store_and_preserve_the_other_preference() {
        let directory = TestDirectory::new();
        let store = Store::new(Some(directory.0.clone()));
        assert_eq!(store.get(), Preferences::default());
        store.set(Change::Layout(Layout::Infrastructure)).unwrap();
        store.set(Change::Color(Color::Dark)).unwrap();
        drop(store);

        let reloaded = Store::new(Some(directory.0.clone()));
        assert_eq!(
            reloaded.get(),
            Preferences {
                layout: Layout::Infrastructure,
                color: Color::Dark
            }
        );
        assert_eq!(
            fs::read_to_string(directory.0.join(FILE_NAME)).unwrap(),
            r#"{"layout":"infrastructure","color":"dark"}"#
        );
    }

    #[test]
    fn malformed_oversized_and_non_preference_files_fall_back_to_defaults() {
        let directory = TestDirectory::new();
        let path = directory.0.join(FILE_NAME);
        let valid = r#"{"layout":"infrastructure","color":"dark"}"#;
        for bad in [
            "{".to_owned(),
            r#"{"layout":"infrastructure","color":"dark","path":"any"}"#.to_owned(),
            format!("{valid}{}", " ".repeat(MAX_BYTES as usize)),
            r#"{"layout":"native","color":"purple"}"#.to_owned(),
        ] {
            fs::write(&path, bad).unwrap();
            assert_eq!(
                Store::new(Some(directory.0.clone())).get(),
                Preferences::default()
            );
        }
        Store::new(Some(directory.0.clone()))
            .set(Change::Color(Color::Light))
            .unwrap();
        assert_eq!(
            Store::new(Some(directory.0.clone())).get().color,
            Color::Light
        );
    }

    #[test]
    fn ipc_deserializes_only_one_known_preference_value() {
        assert!(matches!(
            serde_json::from_str::<Change>(r#"{"name":"layout","value":"native"}"#),
            Ok(Change::Layout(Layout::Native))
        ));
        for invalid in [
            r#"{"name":"layout","value":"dark"}"#,
            r#"{"name":"color","value":"DARK"}"#,
            r#"{"name":"token","value":"auto"}"#,
            r#"{"name":"layout","value":"native","other":true}"#,
            r#"{"name":"layout","value":{"layout":"workspace"}}"#,
            r#"{"name":"layout","value":"native","value":"workspace"}"#,
        ] {
            assert!(
                serde_json::from_str::<Change>(invalid).is_err(),
                "{invalid}"
            );
        }
    }
}
