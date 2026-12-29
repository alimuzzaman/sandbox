use std::fmt::Write as _;
use std::path::PathBuf;
use std::process::Stdio;

use hyper::header::HeaderValue;
use serde::Deserialize;
use tokio::io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader};
use tokio::process::{Child, ChildStdin, Command};
use tokio::sync::watch;
use url::Url;

use crate::proxy::Backend;

const MAX_READY_BYTES: u64 = 256;

pub struct Installation {
    executable: PathBuf,
    state: PathBuf,
}

impl Installation {
    pub fn inspect(executable: PathBuf, state: PathBuf) -> Result<Self, &'static str> {
        if !cfg!(unix) {
            return Err("Start sb web in WSL and use external dashboard mode on Windows.");
        }
        if !executable.is_absolute() || !state.is_absolute() {
            return Err("Managed mode requires absolute installation and state paths.");
        }
        let executable = executable
            .canonicalize()
            .map_err(|_| "The managed Sandbox executable could not be found.")?;
        let metadata = executable
            .metadata()
            .map_err(|_| "The managed Sandbox executable could not be inspected.")?;
        if !metadata.is_file() {
            return Err("Managed mode requires a trusted Sandbox executable file.");
        }
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let mode = metadata.permissions().mode();
            if mode & 0o111 == 0 || mode & 0o022 != 0 {
                return Err(
                    "The managed Sandbox executable must be executable and writable only by its owner.",
                );
            }
        }
        Ok(Self { executable, state })
    }

    pub async fn start(&self) -> Result<ManagedBackend, &'static str> {
        let key = launch_key()?;
        let mut command = Command::new(&self.executable);
        // A terminal interrupt should close the owner pipe, not interrupt
        // the backend or any restore process it is waiting for.
        #[cfg(unix)]
        command.process_group(0);
        let child = command
            .arg("web")
            .arg("--desktop-managed")
            .current_dir(
                self.executable
                    .parent()
                    .expect("absolute executable has a parent"),
            )
            .env_clear()
            // This is the dependency search path used inside the installed sb
            // launcher. The launcher itself always uses its absolute path.
            .env(
                "PATH",
                "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
            )
            .env("SANDBOX_HOME", &self.state)
            .env("SANDBOX_RUNTIME", self.state.join("runtime"))
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .spawn()
            .map_err(|_| "The managed Sandbox process could not start.")?;
        let mut pending = StartingChild(Some(child));
        let mut stdin = pending.child().stdin.take().expect("piped managed stdin");
        stdin
            .write_all(format!("{key}\n").as_bytes())
            .await
            .map_err(|_| "The managed Sandbox process could not receive its session key.")?;
        let stdout = pending.child().stdout.take().expect("piped managed stdout");
        let mut bytes = Vec::new();
        BufReader::new(stdout.take(MAX_READY_BYTES + 1))
            .read_until(b'\n', &mut bytes)
            .await
            .map_err(|_| "The managed Sandbox process did not report readiness.")?;
        let port = ready_port(&bytes)?;
        let url =
            Url::parse(&format!("http://127.0.0.1:{port}")).expect("valid managed loopback origin");
        let mut header = HeaderValue::from_str(&key).expect("valid hexadecimal key");
        header.set_sensitive(true);
        let backend = Backend::new(url, Some(header))
            .map_err(|_| "The desktop network client could not be initialized.")?;
        backend.handshake().await?;
        let mut child = pending.admit();
        let (publish_exit, exited) = watch::channel(false);
        tauri::async_runtime::spawn(async move {
            let _ = child.wait().await;
            let _ = publish_exit.send(true);
        });
        Ok(ManagedBackend {
            backend,
            _stdin: stdin,
            exited,
        })
    }
}

struct StartingChild(Option<Child>);

impl StartingChild {
    fn child(&mut self) -> &mut Child {
        self.0.as_mut().expect("child is still starting")
    }

    fn admit(mut self) -> Child {
        self.0.take().expect("child is still starting")
    }
}

impl Drop for StartingChild {
    fn drop(&mut self) {
        if let Some(child) = &mut self.0 {
            let _ = child.start_kill();
        }
    }
}

pub struct ManagedBackend {
    pub backend: Backend,
    // Closing the pipe asks the admitted backend to stop accepting traffic
    // and drain active work, even if the desktop runtime has already exited.
    _stdin: ChildStdin,
    pub exited: watch::Receiver<bool>,
}

fn launch_key() -> Result<String, &'static str> {
    let mut bytes = [0; 32];
    getrandom::fill(&mut bytes).map_err(|_| "A managed dashboard session could not be created.")?;
    let mut key = String::with_capacity(64);
    for byte in bytes {
        write!(key, "{byte:02x}").expect("writing to String");
    }
    Ok(key)
}

fn ready_port(bytes: &[u8]) -> Result<u16, &'static str> {
    if bytes == b"{\"protocol\":1,\"error\":\"state_busy\"}\n" {
        return Err(
            "Another dashboard is running or finishing work in this state directory. Retry when it exits.",
        );
    }
    #[derive(Deserialize)]
    #[serde(deny_unknown_fields)]
    struct Ready {
        protocol: u8,
        host: String,
        port: u16,
    }
    const INVALID: &str =
        "The managed Sandbox installation did not provide a valid readiness response.";
    if bytes.len() as u64 > MAX_READY_BYTES || !bytes.ends_with(b"\n") {
        return Err(INVALID);
    }
    let ready: Ready = serde_json::from_slice(bytes).map_err(|_| INVALID)?;
    if ready.protocol != 1 || ready.host != "127.0.0.1" || ready.port == 0 {
        return Err(INVALID);
    }
    Ok(ready.port)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn requires_a_complete_versioned_readiness_line() {
        assert!(
            ready_port(b"{\"protocol\":1,\"error\":\"state_busy\"}\n")
                .unwrap_err()
                .contains("finishing work")
        );
        assert_eq!(
            ready_port(b"{\"protocol\":1,\"host\":\"127.0.0.1\",\"port\":43108}\n"),
            Ok(43108)
        );
        for malformed in [
            &b"{\"protocol\":2,\"host\":\"127.0.0.1\",\"port\":43108}\n"[..],
            &b"{\"protocol\":1,\"host\":\"0.0.0.0\",\"port\":43108}\n"[..],
            &b"{\"protocol\":1,\"host\":\"127.0.0.1\",\"port\":0}\n"[..],
            &b"{\"protocol\":1,\"host\":\"127.0.0.1\",\"port\":43108}"[..],
        ] {
            assert!(ready_port(malformed).is_err());
        }
        assert!(ready_port(&[b'\n'; MAX_READY_BYTES as usize + 1]).is_err());
    }

    #[test]
    fn creates_a_distinct_fixed_length_lowercase_hex_key() {
        let key = launch_key().unwrap();
        assert_eq!(key.len(), 64);
        assert!(
            key.bytes()
                .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
        );
        assert_ne!(key, launch_key().unwrap());
    }
}
