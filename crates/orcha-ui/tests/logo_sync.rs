//! Regression test: every copy of the Orcha logo must stay byte-identical to
//! the single source `/orcha.svg` in the repository root (#6).
//!
//! Copies checked:
//! - `python_version/orcha/orcha.svg`
//! - the `rel="icon"` and `class="brand"` data URIs in `python_version/orcha/ui/index.html`
//! - `const ORCHA_ICON` in `python_version/orcha/ui/js/13_orcha_canvas.js`

use std::fs;
use std::path::PathBuf;

const DATA_URI_PREFIX: &str = "data:image/svg+xml;base64,";
const INDEX_HTML: &str = "python_version/orcha/ui/index.html";
const CANVAS_JS: &str = "python_version/orcha/ui/js/13_orcha_canvas.js";

fn repo_root() -> PathBuf {
    PathBuf::from(concat!(env!("CARGO_MANIFEST_DIR"), "/../.."))
}

fn read_bytes(rel: &str) -> Vec<u8> {
    let path = repo_root().join(rel);
    fs::read(&path).unwrap_or_else(|e| panic!("cannot read {}: {e}", path.display()))
}

fn read_text(rel: &str) -> String {
    String::from_utf8(read_bytes(rel)).unwrap_or_else(|e| panic!("{rel} is not UTF-8: {e}"))
}

/// Standard (RFC 4648) base64 decoder with `=` padding; ignores ASCII whitespace.
fn decode_base64(input: &str) -> Result<Vec<u8>, String> {
    fn value(c: u8) -> Option<u32> {
        match c {
            b'A'..=b'Z' => Some(u32::from(c - b'A')),
            b'a'..=b'z' => Some(u32::from(c - b'a') + 26),
            b'0'..=b'9' => Some(u32::from(c - b'0') + 52),
            b'+' => Some(62),
            b'/' => Some(63),
            _ => None,
        }
    }

    let clean: Vec<u8> = input.bytes().filter(|b| !b.is_ascii_whitespace()).collect();
    if !clean.len().is_multiple_of(4) {
        return Err(format!("length {} is not a multiple of 4", clean.len()));
    }
    let mut out = Vec::with_capacity(clean.len() / 4 * 3);
    let chunks = clean.chunks(4).count();
    for (i, chunk) in clean.chunks(4).enumerate() {
        let pad = chunk.iter().rev().take_while(|&&b| b == b'=').count();
        if pad > 2 || (pad > 0 && i + 1 != chunks) {
            return Err("misplaced '=' padding".to_string());
        }
        let mut acc = 0u32;
        for &c in &chunk[..4 - pad] {
            let v = value(c).ok_or_else(|| format!("invalid character {:?}", c as char))?;
            acc = (acc << 6) | v;
        }
        acc <<= 6 * pad as u32;
        let bytes = [(acc >> 16) as u8, (acc >> 8) as u8, acc as u8];
        out.extend_from_slice(&bytes[..3 - pad]);
    }
    Ok(out)
}

/// Returns the base64 payload of the first `data:image/svg+xml;base64,` URI in `text`.
fn svg_data_uri_payload(text: &str) -> Option<&str> {
    let start = text.find(DATA_URI_PREFIX)? + DATA_URI_PREFIX.len();
    let rest = &text[start..];
    let end = rest
        .find(|c: char| !(c.is_ascii_alphanumeric() || matches!(c, '+' | '/' | '=')))
        .unwrap_or(rest.len());
    Some(&rest[..end])
}

fn assert_same_as_source(source: &[u8], copy: &[u8], what: &str) {
    assert!(
        copy == source,
        "logo drift: {what} is not byte-identical to /orcha.svg \
         ({} bytes vs {} bytes in /orcha.svg). Re-copy or re-embed /orcha.svg there.",
        copy.len(),
        source.len()
    );
}

fn decode_payload(payload: &str, what: &str) -> Vec<u8> {
    decode_base64(payload).unwrap_or_else(|e| panic!("{what}: invalid base64 ({e})"))
}

#[test]
fn base64_decoder_handles_padding() {
    assert_eq!(decode_base64("").unwrap(), b"");
    assert_eq!(decode_base64("Zg==").unwrap(), b"f");
    assert_eq!(decode_base64("Zm8=").unwrap(), b"fo");
    assert_eq!(decode_base64("Zm9v").unwrap(), b"foo");
    assert_eq!(decode_base64("Zm9vYmFy").unwrap(), b"foobar");
    assert!(decode_base64("Zm9").is_err());
    assert!(decode_base64("Zg==Zm9v").is_err());
    assert!(decode_base64("Zm9*").is_err());
}

#[test]
fn python_logo_file_matches_root_logo() {
    let source = read_bytes("orcha.svg");
    let copy = read_bytes("python_version/orcha/orcha.svg");
    assert_same_as_source(&source, &copy, "python_version/orcha/orcha.svg");
}

#[test]
fn index_html_logo_uris_match_root_logo() {
    let source = read_bytes("orcha.svg");
    let html = read_text(INDEX_HTML);

    let mut found_icon = false;
    let mut found_brand = false;
    for (n, line) in html.lines().enumerate() {
        let kind = if line.contains(r#"rel="icon""#) {
            "rel=\"icon\" link"
        } else if line.contains(r#"class="brand""#) {
            "class=\"brand\" img"
        } else {
            continue;
        };
        // The status favicon (`<link id="favicon" rel="icon" href="data:," />`) has no SVG URI.
        let Some(payload) = svg_data_uri_payload(line) else {
            continue;
        };
        let what = format!("{INDEX_HTML}:{} ({kind})", n + 1);
        let decoded = decode_payload(payload, &what);
        assert_same_as_source(&source, &decoded, &what);
        if kind.starts_with("rel") {
            found_icon = true;
        } else {
            found_brand = true;
        }
    }
    assert!(
        found_icon,
        "{INDEX_HTML}: no rel=\"icon\" line with a {DATA_URI_PREFIX} URI found"
    );
    assert!(
        found_brand,
        "{INDEX_HTML}: no class=\"brand\" line with a {DATA_URI_PREFIX} URI found"
    );
}

#[test]
fn canvas_js_orcha_icon_matches_root_logo() {
    let source = read_bytes("orcha.svg");
    let js = read_text(CANVAS_JS);

    let line = js
        .lines()
        .find(|l| l.contains("const ORCHA_ICON"))
        .unwrap_or_else(|| panic!("{CANVAS_JS}: `const ORCHA_ICON` not found"));
    let payload = svg_data_uri_payload(line).unwrap_or_else(|| {
        panic!("{CANVAS_JS}: `const ORCHA_ICON` is not a {DATA_URI_PREFIX} URI")
    });
    let what = format!("{CANVAS_JS} (const ORCHA_ICON)");
    let decoded = decode_payload(payload, &what);
    assert_same_as_source(&source, &decoded, &what);
}
