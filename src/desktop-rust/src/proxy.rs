use std::net::{Ipv4Addr, TcpListener};
use std::sync::{Arc, Mutex, RwLock};
use std::time::Duration;

use bytes::{Bytes, BytesMut};
use http_body_util::{BodyExt, Full};
use hyper::body::Incoming;
use hyper::header::{
    ACCEPT, ACCEPT_ENCODING, CACHE_CONTROL, CONNECTION, CONTENT_ENCODING, CONTENT_LENGTH,
    CONTENT_SECURITY_POLICY, CONTENT_TYPE, COOKIE, HOST, HeaderMap, HeaderName, HeaderValue,
    ORIGIN, REFERER, SET_COOKIE, USER_AGENT,
};
use hyper::server::conn::http1;
use hyper::service::service_fn;
use hyper::{Method, Request, Response, StatusCode};
use hyper_util::rt::{TokioIo, TokioTimer};
use serde::Deserialize;
use tokio::sync::Semaphore;
use tokio::time::timeout;
use url::Url;

use crate::{csp, policy};

const MAX_REQUEST_BYTES: usize = 4 * 1024 * 1024;
// An oversized upload is read and thrown away up to this size, so the client
// can finish sending and see the 413 instead of a connection reset.
const MAX_DISCARDED_BYTES: usize = 4 * MAX_REQUEST_BYTES;
const MAX_RESPONSE_BYTES: usize = 32 * 1024 * 1024;
const MAX_HTML_BYTES: usize = 4 * 1024 * 1024;
const MAX_CONNECTIONS: usize = 12;
const MAX_HEADER_BYTES: usize = 24 * 1024;
const HEADER_TIMEOUT: Duration = Duration::from_secs(5);
const REQUEST_TIMEOUT: Duration = Duration::from_secs(10);
const HANDSHAKE_TIMEOUT: Duration = Duration::from_secs(15);
const UPSTREAM_TIMEOUT: Duration = Duration::from_secs(30);
const CONNECTION_TIMEOUT: Duration = Duration::from_secs(50);
const COOKIE_NAME: &str = "sandbox_desktop_rust";
pub const BOOTSTRAP_COOKIE: &str = "sandbox_desktop_bootstrap";
pub const BOOTSTRAP_PATH: &str = "/__sandbox_desktop/connect";
const BOOTSTRAP_PAGE: &str =
    r#"<!doctype html><title>Sandbox</title><script>location.replace("/")</script>"#;
const USER_AGENT_VALUE: &str = "SandboxDesktop/1";
const MANAGED_KEY: &str = "x-sandbox-desktop-key";

type Body = Full<Bytes>;
type ProxyResponse = Response<Body>;
type Failure = (StatusCode, &'static str);
const UPSTREAM_FAILURE: Failure = (StatusCode::BAD_GATEWAY, "backend_unavailable");

#[derive(Clone)]
pub struct Backend {
    origin: Url,
    client: reqwest::Client,
    managed_key: Option<HeaderValue>,
}

impl Backend {
    pub fn new(origin: Url, managed_key: Option<HeaderValue>) -> Result<Self, reqwest::Error> {
        let client = reqwest::Client::builder()
            .http1_only()
            .no_proxy()
            .redirect(reqwest::redirect::Policy::none())
            .retry(reqwest::retry::never())
            .build()?;
        Ok(Self {
            origin,
            client,
            managed_key,
        })
    }

    pub fn origin(&self) -> &Url {
        &self.origin
    }

    fn request(&self, method: Method, path: &str) -> reqwest::RequestBuilder {
        // Concatenate the validated origin-form target. A relative URL join
        // could interpret a target beginning with // as a new authority.
        let url = format!("{}{}", self.origin.origin().ascii_serialization(), path);
        let request = self.client.request(method, url);
        if let Some(key) = &self.managed_key {
            request.header(MANAGED_KEY, key.clone())
        } else {
            request
        }
    }

    pub async fn handshake(&self) -> Result<(), &'static str> {
        #[derive(Deserialize)]
        struct Inventory {
            #[serde(rename = "instances")]
            _instances: Vec<serde::de::IgnoredAny>,
            #[serde(rename = "remotes")]
            _remotes: Vec<serde::de::IgnoredAny>,
        }

        let request = self
            .request(Method::GET, "/api/instances")
            .header(ACCEPT, "application/json")
            .header(ACCEPT_ENCODING, "identity")
            .header(USER_AGENT, USER_AGENT_VALUE)
            .timeout(HANDSHAKE_TIMEOUT);
        let mut response = request
            .send()
            .await
            .map_err(|_| "The Sandbox dashboard did not respond.")?;
        if response.status() != StatusCode::OK
            || !has_mime(response.headers(), "application/json")
            || !is_identity(response.headers())
        {
            return Err("The endpoint did not return a Sandbox dashboard response.");
        }
        let body = bounded_upstream(&mut response, MAX_RESPONSE_BYTES)
            .await
            .map_err(|_| "The dashboard readiness response could not be read.")?;
        serde_json::from_slice::<Inventory>(&body)
            .map_err(|_| "The endpoint did not return Sandbox instance and remote lists.")?;
        Ok(())
    }
}

pub struct Proxy {
    origin: Url,
    task: tauri::async_runtime::JoinHandle<()>,
    context: Arc<Context>,
}

impl Proxy {
    pub fn start() -> std::io::Result<Self> {
        let listener = TcpListener::bind((Ipv4Addr::LOCALHOST, 0))?;
        listener.set_nonblocking(true)?;
        let authority = listener.local_addr()?.to_string();
        let serialized = format!("http://{authority}");
        let origin = Url::parse(&serialized).expect("the bound IPv4 address forms a URL");
        let cookie = policy::new_token().map_err(std::io::Error::other)?;
        let context = Arc::new(Context {
            backend: RwLock::new(None),
            authority,
            origin: serialized,
            cookie,
            bootstrap: Mutex::new(None),
        });
        let task = tauri::async_runtime::spawn(serve(listener, Arc::clone(&context)));
        Ok(Self {
            origin,
            task,
            context,
        })
    }

    pub fn origin(&self) -> &Url {
        &self.origin
    }

    pub fn begin_navigation(&self) -> Result<(Url, String), getrandom::Error> {
        let token = policy::new_token()?;
        *self.context.bootstrap.lock().expect("proxy bootstrap lock") = Some(token.clone());
        let mut landing = self.origin.clone();
        landing.set_path(BOOTSTRAP_PATH);
        Ok((landing, token))
    }

    pub fn set_backend(&self, backend: Option<Backend>) {
        *self.context.backend.write().expect("proxy backend lock") = backend;
    }
}

impl Drop for Proxy {
    fn drop(&mut self) {
        self.task.abort();
    }
}

struct Context {
    backend: RwLock<Option<Backend>>,
    authority: String,
    origin: String,
    cookie: String,
    bootstrap: Mutex<Option<String>>,
}

async fn serve(listener: TcpListener, context: Arc<Context>) {
    let Ok(listener) = tokio::net::TcpListener::from_std(listener) else {
        return;
    };
    let slots = Arc::new(Semaphore::new(MAX_CONNECTIONS));
    loop {
        let permit = Arc::clone(&slots)
            .acquire_owned()
            .await
            .expect("proxy slots remain open");
        let Ok((stream, _)) = listener.accept().await else {
            break;
        };
        let context = Arc::clone(&context);
        tokio::spawn(async move {
            let service = service_fn(move |request| {
                let context = Arc::clone(&context);
                async move {
                    let response = if request.uri().path() == BOOTSTRAP_PATH {
                        bootstrap(&request, &context)
                    } else {
                        forward(request, &context).await
                    }
                    .unwrap_or_else(error_response);
                    Ok::<_, std::convert::Infallible>(response)
                }
            });
            let connection = http1::Builder::new()
                .timer(TokioTimer::new())
                .max_buf_size(MAX_HEADER_BYTES)
                .header_read_timeout(HEADER_TIMEOUT)
                .keep_alive(false)
                .serve_connection(TokioIo::new(stream), service);
            let _ = timeout(CONNECTION_TIMEOUT, connection).await;
            drop(permit);
        });
    }
}

fn one_header<K: hyper::header::AsHeaderName>(headers: &HeaderMap, key: K) -> Option<&str> {
    let all = headers.get_all(key);
    let mut values = all.iter();
    let value = values.next()?.to_str().ok()?;
    values.next().is_none().then_some(value)
}

fn cookie_authorized(headers: &HeaderMap, cookie_name: &str, expected: &str) -> bool {
    let mut values = headers
        .get_all(COOKIE)
        .iter()
        .filter_map(|value| value.to_str().ok())
        .flat_map(|line| line.split(';'))
        .filter_map(|part| part.trim().split_once('='))
        .filter_map(|(name, value)| (name == cookie_name).then_some(value));
    values
        .next()
        .is_some_and(|value| policy::matches_token(value, expected))
        && values.next().is_none()
}

fn validate_target(request: &Request<Incoming>, context: &Context) -> Result<(), Failure> {
    let headers = request.headers();
    let uri = request.uri();
    if one_header(headers, HOST) != Some(&context.authority)
        || uri.scheme().is_some()
        || uri.authority().is_some()
        || !uri.path().starts_with('/')
        || uri.path().starts_with("//")
        || uri.path().contains('\\')
    {
        return Err((StatusCode::BAD_REQUEST, "invalid_request"));
    }
    Ok(())
}

fn bootstrap(request: &Request<Incoming>, context: &Context) -> Result<ProxyResponse, Failure> {
    validate_target(request, context)?;
    let headers = request.headers();
    if request.method() != Method::GET
        || request.uri().query().is_some()
        || headers.contains_key(ORIGIN)
        || (headers.contains_key("sec-fetch-dest")
            && one_header(headers, "sec-fetch-dest") != Some("document"))
    {
        return Err((StatusCode::FORBIDDEN, "invalid_session_navigation"));
    }
    let mut pending = context.bootstrap.lock().expect("proxy bootstrap lock");
    if !pending
        .as_ref()
        .is_some_and(|expected| cookie_authorized(headers, BOOTSTRAP_COOKIE, expected))
    {
        return Err((StatusCode::UNAUTHORIZED, "unauthorized"));
    }
    pending.take();
    let mut response = Response::new(Full::new(Bytes::from_static(BOOTSTRAP_PAGE.as_bytes())));
    let headers = response.headers_mut();
    headers.insert(CONTENT_TYPE, "text/html; charset=utf-8".parse().unwrap());
    headers.append(
        SET_COOKIE,
        format!(
            "{COOKIE_NAME}={}; Path=/; HttpOnly; SameSite=Strict",
            context.cookie
        )
        .parse()
        .unwrap(),
    );
    headers.append(
        SET_COOKIE,
        format!("{BOOTSTRAP_COOKIE}=; Path={BOOTSTRAP_PATH}; HttpOnly; SameSite=Lax; Max-Age=0")
            .parse()
            .unwrap(),
    );
    let policy = csp::dashboard(BOOTSTRAP_PAGE.as_bytes()).expect("valid bootstrap page CSP");
    secure_headers(headers, &policy);
    Ok(response)
}

fn validate(request: &Request<Incoming>, context: &Context) -> Result<(), Failure> {
    validate_target(request, context)?;
    let headers = request.headers();
    if !cookie_authorized(headers, COOKIE_NAME, &context.cookie) {
        return Err((StatusCode::UNAUTHORIZED, "unauthorized"));
    }
    if !matches!(
        *request.method(),
        Method::GET | Method::HEAD | Method::POST | Method::DELETE
    ) {
        return Err((StatusCode::METHOD_NOT_ALLOWED, "unsupported_method"));
    }
    let origin_matches = one_header(headers, ORIGIN) == Some(&context.origin);
    let needs_origin = !matches!(*request.method(), Method::GET | Method::HEAD);
    if (!origin_matches && (headers.contains_key(ORIGIN) || needs_origin))
        || (headers.contains_key("sec-fetch-site")
            && !matches!(
                one_header(headers, "sec-fetch-site"),
                Some("same-origin" | "none")
            ))
        || headers.contains_key("service-worker")
        || matches!(
            one_header(headers, "sec-fetch-dest"),
            Some("serviceworker" | "iframe" | "frame" | "object" | "embed")
        )
    {
        return Err((StatusCode::FORBIDDEN, "forbidden_origin_or_destination"));
    }
    Ok(())
}

async fn forward(request: Request<Incoming>, context: &Context) -> Result<ProxyResponse, Failure> {
    validate(&request, context)?;
    let (parts, body) = request.into_parts();
    let declared = parts
        .headers
        .get(CONTENT_LENGTH)
        .and_then(|n| n.to_str().ok())
        .and_then(|n| n.parse::<usize>().ok())
        .unwrap_or(0);
    let body = bounded_request(body, declared).await?;
    let mut headers = end_to_end(&parts.headers);
    for name in [HOST, CONTENT_LENGTH, ACCEPT_ENCODING, REFERER] {
        headers.remove(name);
    }
    headers.insert(ACCEPT_ENCODING, "identity".parse().unwrap());
    let path = parts
        .uri
        .path_and_query()
        .expect("validated origin-form request");
    let backend = context
        .backend
        .read()
        .expect("proxy backend lock")
        .clone()
        .ok_or(UPSTREAM_FAILURE)?;
    if parts.headers.contains_key(ORIGIN) {
        // validate() already required the exact renderer origin. Upstream
        // dashboard routes compare Origin with their own pinned Host.
        headers.insert(
            ORIGIN,
            backend
                .origin()
                .origin()
                .ascii_serialization()
                .parse()
                .unwrap(),
        );
    }
    let mut upstream = backend
        .request(parts.method, path.as_str())
        .headers(headers)
        .body(body)
        .timeout(UPSTREAM_TIMEOUT)
        .send()
        .await
        .map_err(|_| UPSTREAM_FAILURE)?;
    let status = upstream.status();
    let html = has_mime(upstream.headers(), "text/html");
    // We hash the actual UTF-8 HTML that reaches the browser. A response
    // encoded despite Accept-Encoding: identity cannot safely be hashed.
    if html && !is_identity(upstream.headers()) {
        return Err((StatusCode::BAD_GATEWAY, "unsupported_html_encoding"));
    }
    let maximum = if html {
        MAX_HTML_BYTES
    } else {
        MAX_RESPONSE_BYTES
    };
    let body = bounded_upstream(&mut upstream, maximum).await?;
    let policy = if html {
        csp::dashboard(&body).ok_or((StatusCode::BAD_GATEWAY, "invalid_dashboard_html"))?
    } else {
        csp::RESTRICTED.to_owned()
    };
    let mut headers = end_to_end(upstream.headers());
    headers.remove(CONTENT_LENGTH);
    for name in [
        "clear-site-data",
        "refresh",
        "content-security-policy-report-only",
        "service-worker-allowed",
        "access-control-allow-origin",
        "access-control-allow-credentials",
        "access-control-allow-headers",
        "access-control-allow-methods",
        "access-control-expose-headers",
        "access-control-max-age",
    ] {
        headers.remove(name);
    }
    let mut response = Response::new(Full::new(body));
    *response.status_mut() = status;
    *response.headers_mut() = headers;
    secure_headers(response.headers_mut(), &policy);
    Ok(response)
}

async fn bounded_request(mut body: Incoming, declared: usize) -> Result<Bytes, Failure> {
    let too_large = (StatusCode::PAYLOAD_TOO_LARGE, "request_too_large");
    if declared > MAX_DISCARDED_BYTES {
        return Err(too_large);
    }
    let mut oversized = declared > MAX_REQUEST_BYTES;
    let mut received = 0;
    let mut kept = BytesMut::new();
    let read = async {
        while let Some(frame) = body.frame().await {
            let frame = frame.map_err(|_| (StatusCode::BAD_REQUEST, "invalid_body"))?;
            let Some(data) = frame.data_ref() else {
                continue;
            };
            received += data.len();
            oversized |= received > MAX_REQUEST_BYTES;
            if !oversized {
                kept.extend_from_slice(data);
            } else if received > MAX_DISCARDED_BYTES {
                break;
            } else {
                kept = BytesMut::new();
            }
        }
        Ok(())
    };
    let result = timeout(REQUEST_TIMEOUT, read).await;
    if oversized {
        return Err(too_large);
    }
    result.map_err(|_| (StatusCode::REQUEST_TIMEOUT, "request_timeout"))??;
    Ok(kept.freeze())
}

async fn bounded_upstream(
    response: &mut reqwest::Response,
    maximum: usize,
) -> Result<Bytes, Failure> {
    let oversized = (StatusCode::BAD_GATEWAY, "response_too_large");
    if response
        .content_length()
        .is_some_and(|n| n > maximum as u64)
    {
        return Err(oversized);
    }
    let mut body = BytesMut::new();
    while let Some(chunk) = response.chunk().await.map_err(|_| UPSTREAM_FAILURE)? {
        if chunk.len() > maximum - body.len() {
            return Err(oversized);
        }
        body.extend_from_slice(&chunk);
    }
    Ok(body.freeze())
}

fn has_mime(headers: &HeaderMap, mime: &str) -> bool {
    one_header(headers, CONTENT_TYPE).is_some_and(|value| {
        value
            .split(';')
            .next()
            .unwrap_or("")
            .trim()
            .eq_ignore_ascii_case(mime)
    })
}

fn is_identity(headers: &HeaderMap) -> bool {
    !headers.contains_key(CONTENT_ENCODING)
        || one_header(headers, CONTENT_ENCODING)
            .is_some_and(|value| value.eq_ignore_ascii_case("identity"))
}

fn end_to_end(headers: &HeaderMap) -> HeaderMap {
    let named_hop_headers: Vec<_> = headers
        .get_all(CONNECTION)
        .iter()
        .filter_map(|value| value.to_str().ok())
        .flat_map(|line| line.split(','))
        .filter_map(|name| HeaderName::from_bytes(name.trim().as_bytes()).ok())
        .collect();
    let mut output = HeaderMap::new();
    for (name, value) in headers {
        if !named_hop_headers.contains(name)
            && !matches!(
                name.as_str(),
                "connection"
                    | "keep-alive"
                    | "proxy-connection"
                    | "proxy-authenticate"
                    | "proxy-authorization"
                    | "te"
                    | "trailer"
                    | "transfer-encoding"
                    | "upgrade"
                    | "cookie"
                    | "set-cookie"
                    | MANAGED_KEY
            )
        {
            output.append(name, value.clone());
        }
    }
    output
}

fn secure_headers(headers: &mut HeaderMap, policy: &str) {
    headers.insert(
        CONTENT_SECURITY_POLICY,
        policy.parse().expect("valid CSP header"),
    );
    headers.insert(CACHE_CONTROL, "no-store".parse().unwrap());
    headers.insert("x-content-type-options", "nosniff".parse().unwrap());
    headers.insert("referrer-policy", "no-referrer".parse().unwrap());
    headers.insert("x-frame-options", "DENY".parse().unwrap());
    headers.insert(
        "cross-origin-resource-policy",
        "same-origin".parse().unwrap(),
    );
    headers.insert(
        "permissions-policy",
        "camera=(), microphone=(), geolocation=(), display-capture=(), payment=(), usb=()"
            .parse()
            .unwrap(),
    );
}

fn error_response((status, error): Failure) -> ProxyResponse {
    let mut response = Response::new(Full::new(Bytes::from(format!("{{\"error\":\"{error}\"}}"))));
    *response.status_mut() = status;
    response
        .headers_mut()
        .insert(CONTENT_TYPE, "application/json".parse().unwrap());
    secure_headers(response.headers_mut(), csp::RESTRICTED);
    response
}

#[cfg(test)]
mod tests {
    use std::sync::atomic::{AtomicUsize, Ordering};
    use std::time::Instant;

    use tokio::io::{AsyncReadExt, AsyncWriteExt};
    use tokio::net::TcpStream;

    use super::*;

    async fn upstream() -> (Url, tokio::task::JoinHandle<()>) {
        let listener = tokio::net::TcpListener::bind((Ipv4Addr::LOCALHOST, 0))
            .await
            .unwrap();
        let url = Url::parse(&format!("http://{}", listener.local_addr().unwrap())).unwrap();
        let task = tokio::spawn(async move {
            while let Ok((socket, _)) = listener.accept().await {
                let service = service_fn(|request: Request<Incoming>| async move {
                    let headers = request.headers();
                    let managed = headers
                        .get(MANAGED_KEY)
                        .is_some_and(|value| value == "fixture-managed-key");
                    let (status, content_type, body) = match request.uri().path() {
                        "/api/instances" if managed => (
                            StatusCode::OK,
                            "application/json",
                            Bytes::from_static(br#"{"instances":[],"remotes":[]}"#),
                        ),
                        "/api/instances" => {
                            (StatusCode::FORBIDDEN, "application/json", Bytes::new())
                        }
                        "/oversized" => (
                            StatusCode::OK,
                            "text/html",
                            Bytes::from(vec![b'a'; MAX_HTML_BYTES + 1]),
                        ),
                        "/redirect" => (StatusCode::FOUND, "text/plain", Bytes::new()),
                        _ => {
                            assert!(managed);
                            assert!(!headers.contains_key(COOKIE));
                            assert!(!headers.contains_key("x-remove-me"));
                            if request.method() == Method::POST {
                                let authority = headers[HOST].to_str().unwrap();
                                assert_eq!(headers[ORIGIN], format!("http://{authority}"));
                            }
                            (
                                StatusCode::OK,
                                "text/html",
                                Bytes::from_static(b"<script>ready()</script>"),
                            )
                        }
                    };
                    Ok::<_, std::convert::Infallible>(
                        Response::builder()
                            .status(status)
                            .header(CONTENT_TYPE, content_type)
                            .header("Set-Cookie", "upstream=fixture")
                            .header(MANAGED_KEY, "fixture-managed-key")
                            .header("Location", "/")
                            .header(CONNECTION, "x-hop")
                            .header("X-Hop", "test")
                            .header("Access-Control-Allow-Origin", "*")
                            .body(Full::new(body))
                            .unwrap(),
                    )
                });
                tokio::spawn(http1::Builder::new().serve_connection(TokioIo::new(socket), service));
            }
        });
        (url, task)
    }

    #[tokio::test]
    async fn only_top_level_navigation_can_exchange_the_one_use_bootstrap_cookie() {
        let proxy = Proxy::start().unwrap();
        let (landing, token) = proxy.begin_navigation().unwrap();
        let cookie = format!("{BOOTSTRAP_COOKIE}={token}");
        let client = reqwest::Client::builder().no_proxy().build().unwrap();
        let anonymous = client.get(landing.clone()).send().await.unwrap();
        assert_eq!(anonymous.status(), StatusCode::UNAUTHORIZED);
        let wrong_path = client
            .get(proxy.origin().clone())
            .header(COOKIE, &cookie)
            .send()
            .await
            .unwrap();
        assert_eq!(wrong_path.status(), StatusCode::UNAUTHORIZED);
        let framed = client
            .get(landing.clone())
            .header(COOKIE, &cookie)
            .header("sec-fetch-dest", "iframe")
            .send()
            .await
            .unwrap();
        assert_eq!(framed.status(), StatusCode::FORBIDDEN);
        let document = client
            .get(landing.clone())
            .header(COOKIE, &cookie)
            .header("sec-fetch-dest", "document")
            .send()
            .await
            .unwrap();
        assert_eq!(document.status(), StatusCode::OK);
        let session = document
            .headers()
            .get_all(SET_COOKIE)
            .iter()
            .next()
            .unwrap()
            .to_str()
            .unwrap();
        assert!(session.starts_with(COOKIE_NAME));
        assert!(session.contains("HttpOnly") && session.contains("SameSite=Strict"));
        let replay = client
            .get(landing)
            .header(COOKIE, &cookie)
            .send()
            .await
            .unwrap();
        assert_eq!(replay.status(), StatusCode::UNAUTHORIZED);
    }

    #[tokio::test]
    async fn authenticates_and_filters_requests_at_the_real_proxy_listener() {
        let (url, upstream_task) = upstream().await;
        assert!(
            Backend::new(url.clone(), None)
                .unwrap()
                .handshake()
                .await
                .is_err()
        );
        let backend = Backend::new(url, Some("fixture-managed-key".parse().unwrap())).unwrap();
        backend.handshake().await.unwrap();

        let proxy = Proxy::start().unwrap();
        proxy.set_backend(Some(backend));
        let client = reqwest::Client::builder()
            .no_proxy()
            .redirect(reqwest::redirect::Policy::none())
            .build()
            .unwrap();
        let origin = proxy.origin().origin().ascii_serialization();
        let url = proxy.origin().clone();
        let cookie = format!("{COOKIE_NAME}={}", proxy.context.cookie);

        let anonymous = client.get(url.clone()).send().await.unwrap();
        assert_eq!(anonymous.status(), StatusCode::UNAUTHORIZED);
        let cross_origin = client
            .get(url.clone())
            .header(COOKIE, &cookie)
            .header(ORIGIN, "http://127.0.0.1:1")
            .send()
            .await
            .unwrap();
        assert_eq!(cross_origin.status(), StatusCode::FORBIDDEN);
        let duplicate = client
            .get(url.clone())
            .header(COOKIE, format!("{cookie}; {cookie}"))
            .send()
            .await
            .unwrap();
        assert_eq!(duplicate.status(), StatusCode::UNAUTHORIZED);

        let response = client
            .post(url.clone())
            .header(COOKIE, &cookie)
            .header(ORIGIN, &origin)
            .header(MANAGED_KEY, "spoofed")
            .header(CONNECTION, "x-remove-me")
            .header("x-remove-me", "fixture")
            .body("{}")
            .send()
            .await
            .unwrap();
        assert_eq!(response.status(), StatusCode::OK);
        let headers = response.headers();
        assert!(
            headers[CONTENT_SECURITY_POLICY]
                .to_str()
                .unwrap()
                .contains("sha256-")
        );
        for name in [
            "set-cookie",
            "access-control-allow-origin",
            "x-hop",
            MANAGED_KEY,
        ] {
            assert!(!headers.contains_key(name), "{name}");
        }

        let large_post = client
            .post(url.clone())
            .header(COOKIE, &cookie)
            .header(ORIGIN, &origin)
            .body(vec![0; MAX_REQUEST_BYTES + 1])
            .send()
            .await
            .unwrap();
        assert_eq!(large_post.status(), StatusCode::PAYLOAD_TOO_LARGE);
        let large_html = client
            .get(url.join("oversized").unwrap())
            .header(COOKIE, &cookie)
            .send()
            .await
            .unwrap();
        assert_eq!(large_html.status(), StatusCode::BAD_GATEWAY);
        let redirect = client
            .get(url.join("redirect").unwrap())
            .header(COOKIE, &cookie)
            .send()
            .await
            .unwrap();
        assert_eq!(redirect.status(), StatusCode::FOUND);
        upstream_task.abort();
    }

    /// Starts a chunked POST without Content-Length and sends `size` decoded
    /// bytes. The body is left open: the terminating chunk is not sent.
    async fn open_chunked_post(proxy: &Proxy, cookie: &str, size: usize) -> TcpStream {
        let authority = &proxy.context.authority;
        let mut stream = TcpStream::connect(authority).await.unwrap();
        let head = format!(
            "POST / HTTP/1.1\r\nHost: {authority}\r\nOrigin: http://{authority}\r\n\
             Cookie: {cookie}\r\nTransfer-Encoding: chunked\r\n\r\n"
        );
        stream.write_all(head.as_bytes()).await.unwrap();
        let block = vec![b'a'; 64 * 1024];
        let mut left = size;
        while left > 0 {
            let length = left.min(block.len());
            let prefix = format!("{length:x}\r\n");
            stream.write_all(prefix.as_bytes()).await.unwrap();
            stream.write_all(&block[..length]).await.unwrap();
            stream.write_all(b"\r\n").await.unwrap();
            left -= length;
        }
        stream
    }

    async fn status_line(stream: &mut TcpStream) -> String {
        let mut status = [0; 12];
        stream.read_exact(&mut status).await.unwrap();
        String::from_utf8(status.to_vec()).unwrap()
    }

    #[tokio::test]
    async fn test_chunked_oversize_is_never_forwarded() {
        let connections = Arc::new(AtomicUsize::new(0));
        let listener = tokio::net::TcpListener::bind((Ipv4Addr::LOCALHOST, 0))
            .await
            .unwrap();
        let url = Url::parse(&format!("http://{}", listener.local_addr().unwrap())).unwrap();
        let seen = Arc::clone(&connections);
        let upstream_task = tokio::spawn(async move {
            while let Ok((socket, _)) = listener.accept().await {
                seen.fetch_add(1, Ordering::SeqCst);
                let service = service_fn(|request: Request<Incoming>| async move {
                    let body = request.into_body().collect().await?.to_bytes();
                    assert_eq!(body.len(), 2);
                    Ok::<_, hyper::Error>(Response::new(Full::new(Bytes::new())))
                });
                tokio::spawn(http1::Builder::new().serve_connection(TokioIo::new(socket), service));
            }
        });
        let proxy = Proxy::start().unwrap();
        proxy.set_backend(Some(Backend::new(url, None).unwrap()));
        let cookie = format!("{COOKIE_NAME}={}", proxy.context.cookie);
        let prompt = REQUEST_TIMEOUT / 2;

        // Authentication answers while the body is still open.
        let mut anonymous = open_chunked_post(&proxy, "other=1", 1).await;
        let status = timeout(prompt, status_line(&mut anonymous)).await.unwrap();
        assert_eq!(status, "HTTP/1.1 401");

        let complete = async {
            let mut stream = open_chunked_post(&proxy, &cookie, MAX_REQUEST_BYTES + 1).await;
            stream.write_all(b"0\r\n\r\n").await.unwrap();
            let status = timeout(prompt, status_line(&mut stream)).await.unwrap();
            assert_eq!(status, "HTTP/1.1 413");
        };
        // One byte past the discard limit ends the request at once.
        let size_bound = async {
            let mut stream = open_chunked_post(&proxy, &cookie, MAX_DISCARDED_BYTES).await;
            let early = timeout(Duration::from_millis(500), stream.readable()).await;
            assert!(early.is_err(), "answered before the discard limit");
            stream.write_all(b"1\r\na").await.unwrap();
            let status = timeout(prompt, status_line(&mut stream)).await.unwrap();
            assert_eq!(status, "HTTP/1.1 413");
        };
        // A stalled body below the discard limit ends at the time limit.
        let time_bound = async {
            let started = Instant::now();
            let mut stream = open_chunked_post(&proxy, &cookie, MAX_REQUEST_BYTES + 1).await;
            let status = timeout(REQUEST_TIMEOUT + prompt, status_line(&mut stream))
                .await
                .unwrap();
            assert_eq!(status, "HTTP/1.1 413");
            assert!(started.elapsed() >= REQUEST_TIMEOUT);
        };
        tokio::join!(complete, size_bound, time_bound);
        assert_eq!(connections.load(Ordering::SeqCst), 0);

        // The same kind of request within the limit does reach the upstream.
        let mut small = open_chunked_post(&proxy, &cookie, 2).await;
        small.write_all(b"0\r\n\r\n").await.unwrap();
        let status = timeout(prompt, status_line(&mut small)).await.unwrap();
        assert_eq!(status, "HTTP/1.1 200");
        assert_eq!(connections.load(Ordering::SeqCst), 1);
        upstream_task.abort();
    }
}
