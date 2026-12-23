//! The file being sent: what it really is, and how it travels in an email.

use std::fs::File;
use std::io::{Read, Seek, SeekFrom};
use std::path::{Path, PathBuf};
use std::time::UNIX_EPOCH;

use base64::{Engine, engine::general_purpose::STANDARD};
use sha2::{Digest, Sha256};

use super::Failure;

const LINE: usize = 57; // bytes per 76-character base64 line

#[derive(Clone, PartialEq, Debug)]
pub struct Book {
    pub path: PathBuf,
    pub name: String,
    pub format: &'static str,
    pub size: u64,
    pub modified: u64,
}

fn contains(data: &[u8], text: &[u8]) -> bool {
    data.windows(text.len()).any(|w| w == text)
}

/// Looks at the file itself: the extension alone proves nothing.
pub fn inspect(path: &Path) -> Result<Book, Failure> {
    let missing = |e: std::io::Error| Failure::new("kindle_file_missing", e.kind());
    let path = std::fs::canonicalize(path).map_err(missing)?;
    let mut file = File::open(&path).map_err(missing)?;
    let meta = file.metadata().map_err(missing)?;
    if !meta.is_file() || meta.len() == 0 {
        return Err(Failure::code("kindle_file_missing"));
    }
    let mut head = vec![0; meta.len().min(65_536) as usize];
    file.read_exact(&mut head).map_err(missing)?;
    file.seek(SeekFrom::Start(meta.len() - head.len() as u64)).map_err(missing)?;
    let mut tail = vec![0; head.len()];
    file.read_exact(&mut tail).map_err(missing)?;
    let extension = path.extension().and_then(|e| e.to_str()).unwrap_or_default().to_ascii_lowercase();
    let format = match extension.as_str() {
        "pdf" if contains(&head[..head.len().min(1024)], b"%PDF-") => "pdf",
        "epub" if head.starts_with(b"PK\x03\x04")
            && (contains(&head, b"application/epub+zip") || contains(&tail, b"META-INF/container.xml")) => "epub",
        _ => return Err(Failure::code("kindle_format")),
    };
    Ok(Book {
        name: path.file_name().and_then(|n| n.to_str()).ok_or(Failure::code("kindle_format"))?.to_owned(),
        format,
        size: meta.len(),
        modified: meta.modified().ok().and_then(|t| t.duration_since(UNIX_EPOCH).ok()).map_or(0, |d| d.as_secs()),
        path,
    })
}

pub fn digest(data: &[u8]) -> String {
    hex::encode(Sha256::digest(data))
}

/// Conservative on purpose: letters, digits and the usual punctuation, one `@`, no header tricks.
pub fn valid_address(address: &str) -> bool {
    let Some((user, domain)) = address.split_once('@') else { return false };
    let dotted = |s: &str| !s.starts_with('.') && !s.ends_with('.') && !s.contains("..");
    (1..=64).contains(&user.len())
        && domain.len() <= 190
        && domain.contains('.')
        && dotted(user)
        && dotted(domain)
        && user.bytes().all(|b| b.is_ascii_alphanumeric() || b"._%+-".contains(&b))
        && domain.bytes().all(|b| b.is_ascii_alphanumeric() || b".-".contains(&b))
}

pub fn kindle_address(address: &str) -> bool {
    valid_address(address) && address.to_ascii_lowercase().ends_with("@kindle.com")
}

fn header_name(name: &str) -> (String, String) {
    let plain = name.chars().map(|c| if c.is_ascii_alphanumeric() || " .-_()".contains(c) { c } else { '_' }).collect();
    let encoded = name.bytes().map(|b| match b {
        b'a'..=b'z' | b'A'..=b'Z' | b'0'..=b'9' | b'.' | b'-' | b'_' => (b as char).to_string(),
        _ => format!("%{b:02X}"),
    }).collect();
    (plain, encoded)
}

fn frame(book: &Book, sender: &str, destination: &str, boundary: &str) -> (String, String) {
    let (plain, encoded) = header_name(&book.name);
    let kind = if book.format == "pdf" { "application/pdf" } else { "application/epub+zip" };
    (
        format!(
            "From: {sender}\r\nTo: {destination}\r\nSubject: AIBook\r\nMIME-Version: 1.0\r\n\
             Content-Type: multipart/mixed; boundary=\"{boundary}\"\r\n\r\n\
             --{boundary}\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nAIBook\r\n\
             --{boundary}\r\nContent-Type: {kind}\r\nContent-Transfer-Encoding: base64\r\n\
             Content-Disposition: attachment; filename=\"{plain}\"; filename*=UTF-8''{encoded}\r\n\r\n"
        ),
        format!("\r\n--{boundary}--\r\n"),
    )
}

/// Size of the message `mime` would build, without building it.
pub fn encoded_size(book: &Book, sender: &str, destination: &str) -> u64 {
    let (start, end) = frame(book, sender, destination, &"0".repeat(36));
    let lines = book.size.div_ceil(LINE as u64);
    (start.len() + end.len()) as u64 + book.size.div_ceil(3) * 4 + lines.saturating_sub(1) * 2
}

pub fn mime(book: &Book, data: &[u8], sender: &str, destination: &str) -> Vec<u8> {
    let boundary = format!("aibook{}", &uuid::Uuid::new_v4().simple().to_string()[..30]);
    let (start, end) = frame(book, sender, destination, &boundary);
    let mut out = String::with_capacity(encoded_size(book, sender, destination) as usize);
    out.push_str(&start);
    for (n, line) in data.chunks(LINE).enumerate() {
        if n > 0 {
            out.push_str("\r\n");
        }
        STANDARD.encode_string(line, &mut out);
    }
    out.push_str(&end);
    out.into_bytes()
}
