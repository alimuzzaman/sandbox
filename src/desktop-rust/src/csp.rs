use std::collections::BTreeSet;
use std::sync::LazyLock;

use base64::{Engine, engine::general_purpose::STANDARD};
use scraper::{Html, Selector};
use sha2::{Digest, Sha256};

pub const RESTRICTED: &str =
    "default-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'";
const MAX_HTML_POLICY_BYTES: usize = 12 * 1024;

fn hash(value: &str) -> String {
    format!("'sha256-{}'", STANDARD.encode(Sha256::digest(value)))
}

pub fn dashboard(body: &[u8]) -> Option<String> {
    static ELEMENTS: LazyLock<Selector> = LazyLock::new(|| Selector::parse("*").unwrap());

    let document = Html::parse_document(std::str::from_utf8(body).ok()?);
    let (mut scripts, mut styles, mut handlers) =
        (BTreeSet::new(), BTreeSet::new(), BTreeSet::new());
    for element in document.select(&ELEMENTS) {
        match element.value().name() {
            "script" if element.attr("src").is_none() => {
                scripts.insert(hash(&element.text().collect::<String>()));
            }
            "style" => {
                styles.insert(hash(&element.text().collect::<String>()));
            }
            _ => {}
        }
        for (name, value) in element.value().attrs() {
            if name.strip_prefix("on").is_some_and(|name| {
                !name.is_empty() && name.bytes().all(|byte| byte.is_ascii_lowercase())
            }) {
                handlers.insert(hash(value));
            }
        }
    }
    let scripts = scripts.into_iter().collect::<Vec<_>>().join(" ");
    let styles = styles.into_iter().collect::<Vec<_>>().join(" ");
    let handlers = handlers.into_iter().collect::<Vec<_>>().join(" ");
    let policy = format!(
        "default-src 'none'; script-src 'self' {scripts}; script-src-elem 'self' {scripts}; \
         script-src-attr 'unsafe-hashes' {handlers}; style-src 'self' {styles}; \
         style-src-elem 'self' {styles}; style-src-attr 'unsafe-inline'; \
         img-src 'self' data:; font-src 'self' data:; connect-src 'self'; \
         frame-src 'none'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
    );
    (policy.len() <= MAX_HTML_POLICY_BYTES).then_some(policy)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn hashes_parsed_inline_markup_without_relaxing_script_execution() {
        let input = br#"<script nonce="fixture>value">run()</script>
          <style>div { color: red }</style>
          <button onclick="go(&quot;x&quot;)">Go</button>
          <script src="/bundle.js"></script>
          <!-- <script>ignored()</script> -->"#;
        let policy = dashboard(input).unwrap();
        assert!(policy.contains(&hash("run()")));
        assert!(policy.contains(&hash("div { color: red }")));
        assert!(policy.contains(&hash("go(\"x\")")));
        assert!(!policy.contains(&hash("ignored()")));
        assert!(!policy.contains("'unsafe-eval'"));
        assert!(policy.contains("script-src-attr 'unsafe-hashes'"));
        assert!(policy.contains("frame-src 'none'"));
        assert!(policy.contains("connect-src 'self'"));
    }

    #[test]
    fn refuses_unbounded_or_non_utf8_policies() {
        let html: String = (0..500)
            .map(|number| format!("<script>script{number}()</script>"))
            .collect();
        assert!(dashboard(html.as_bytes()).is_none());
        assert!(dashboard(&[0xff]).is_none());
    }
}
