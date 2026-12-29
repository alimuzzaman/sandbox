use std::net::Ipv4Addr;

use base64::{Engine, engine::general_purpose::URL_SAFE_NO_PAD};
use subtle::ConstantTimeEq;
use url::{Host, Url};

const DEFAULT_BACKEND: &str = "http://127.0.0.1:8765";

pub fn configured_backend() -> Result<Url, &'static str> {
    for name in ["SANDBOX_DESKTOP_DEV_URL", "SANDBOX_DESKTOP_URL"] {
        if let Some(value) = std::env::var_os(name).filter(|value| !value.is_empty()) {
            return parse_backend(
                value
                    .to_str()
                    .ok_or("The dashboard origin must be UTF-8.")?,
            );
        }
    }
    parse_backend(DEFAULT_BACKEND)
}

pub fn parse_backend(raw: &str) -> Result<Url, &'static str> {
    let suffix = raw
        .strip_prefix("http://")
        .ok_or("Sandbox Desktop requires a loopback HTTP origin.")?;
    let authority = suffix.strip_suffix('/').unwrap_or(suffix);
    if authority.is_empty()
        || authority.contains(['@', '/', '?', '#', '\\', '%'])
        || authority.bytes().any(|byte| byte.is_ascii_whitespace())
    {
        return Err("Configure a dashboard origin without a path, query, fragment or credentials.");
    }
    let mut url = Url::parse(raw).map_err(|_| "The dashboard origin is invalid.")?;
    // Require the literal host spelling as well as the parsed address. WHATWG
    // URL parsing canonicalizes abbreviated, hexadecimal and octal IPv4 forms.
    let host = if authority.starts_with('[') {
        authority
            .split_once(']')
            .map(|(host, _)| host)
            .unwrap_or("")
    } else {
        authority.split(':').next().unwrap_or("")
    };
    match (host, url.host()) {
        ("127.0.0.1", Some(Host::Ipv4(address))) if address == Ipv4Addr::LOCALHOST => {}
        ("[::1", Some(Host::Ipv6(address))) if address.is_loopback() => {}
        (host, Some(Host::Domain("localhost"))) if host.eq_ignore_ascii_case("localhost") => {
            // Avoid the OS resolver and any system proxy. The sb web default
            // listener is IPv4; use an explicit [::1] for an IPv6-only backend.
            url.set_host(Some("127.0.0.1"))
                .map_err(|_| "The dashboard origin is invalid.")?;
        }
        _ => return Err("Sandbox Desktop requires a loopback HTTP origin."),
    }
    if url.port() == Some(0) || authority.ends_with(':') {
        return Err("The dashboard port is invalid.");
    }
    Ok(url)
}

pub fn allow_external(url: &Url) -> bool {
    url.as_str().len() <= 2048
        && matches!(url.scheme(), "http" | "https")
        && url.host().is_some()
        && url.username().is_empty()
        && url.password().is_none()
}

pub fn same_origin(candidate: &Url, expected: &Url) -> bool {
    candidate.origin() == expected.origin()
        && candidate.username().is_empty()
        && candidate.password().is_none()
}

pub fn recovery_url() -> Url {
    let origin = if cfg!(target_os = "windows") {
        "https://tauri.localhost"
    } else {
        "tauri://localhost"
    };
    Url::parse(&format!("{origin}/recovery.html")).expect("valid packaged recovery URL")
}

pub fn is_recovery(url: &Url) -> bool {
    // The custom scheme has an opaque URL origin. Compare its components.
    let expected = recovery_url();
    url.scheme() == expected.scheme()
        && url.host() == expected.host()
        && url.port() == expected.port()
        && url.username().is_empty()
        && url.password().is_none()
        && url.path() == expected.path()
}

pub fn new_token() -> Result<String, getrandom::Error> {
    let mut bytes = [0; 32];
    getrandom::fill(&mut bytes)?;
    Ok(URL_SAFE_NO_PAD.encode(bytes))
}

pub fn matches_token(candidate: &str, expected: &str) -> bool {
    bool::from(candidate.as_bytes().ct_eq(expected.as_bytes()))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn accepts_only_explicit_loopback_http_origins() {
        for origin in [
            "http://127.0.0.1:8765",
            "http://localhost",
            "http://[::1]:8765/",
        ] {
            assert!(parse_backend(origin).is_ok(), "{origin}");
        }
        for origin in [
            "https://127.0.0.1:8765",
            "http://127.0.0.1:0",
            "http://127.1",
            "http://0x7f000001",
            "http://127.0.0.2",
            "http://localhost/dashboard",
            "http://localhost/?",
            "http://localhost/#",
            "http://@localhost",
            "http://host.invalid",
            "http://localhost\\other",
        ] {
            assert!(parse_backend(origin).is_err(), "{origin}");
        }
        assert_eq!(
            parse_backend("http://localhost:8765/").unwrap().as_str(),
            "http://127.0.0.1:8765/"
        );
    }

    #[test]
    fn limits_system_links_and_packaged_navigation() {
        assert!(allow_external(
            &Url::parse("https://example.com/path").unwrap()
        ));
        for url in [
            "file:///tmp/file",
            "javascript:alert(1)",
            "https://name:pwd@example.com/",
        ] {
            assert!(!allow_external(&Url::parse(url).unwrap()));
        }
        let mut recovery = recovery_url();
        recovery.set_query(Some("reason=unavailable"));
        assert!(is_recovery(&recovery));
        recovery.set_path("/icon.svg");
        assert!(!is_recovery(&recovery));
        assert!(!is_recovery(
            &Url::parse("http://127.0.0.1/recovery.html").unwrap()
        ));
    }
}
