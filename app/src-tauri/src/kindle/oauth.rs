//! OAuth for desktop apps: system browser, PKCE S256 and a one-time loopback return.

use std::time::Duration;

use base64::{Engine, engine::general_purpose::URL_SAFE_NO_PAD};
use sha2::{Digest, Sha256};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{TcpListener, TcpStream};
use tokio::time::{Instant, timeout, timeout_at};

use super::Failure;

const MAX_REQUEST: usize = 16 * 1024;
const MAX_VISITS: usize = 50;

fn random() -> Result<String, Failure> {
    let mut bytes = [0u8; 32];
    getrandom::fill(&mut bytes).map_err(|e| Failure::new("kindle_internal", e))?;
    Ok(URL_SAFE_NO_PAD.encode(bytes))
}

/// One authorization attempt. Dropping it closes the port, so nothing can be used twice.
pub struct Attempt {
    listener: TcpListener,
    pub redirect: String,
    pub state: String,
    pub verifier: String,
}

impl Attempt {
    pub async fn start() -> Result<Self, Failure> {
        let listener = TcpListener::bind(("127.0.0.1", 0)).await.map_err(|e| Failure::new("kindle_callback", e))?;
        let port = listener.local_addr().map_err(|e| Failure::new("kindle_callback", e))?.port();
        Ok(Self { listener, redirect: format!("http://127.0.0.1:{port}"), state: random()?, verifier: random()? })
    }

    pub fn challenge(&self) -> String {
        URL_SAFE_NO_PAD.encode(Sha256::digest(self.verifier.as_bytes()))
    }

    /// Waits for the browser to come back with our `state` and returns the authorization code.
    /// Anything else that reaches the port is refused and ignored.
    pub async fn code(self, limit: Duration) -> Result<String, Failure> {
        let deadline = Instant::now() + limit;
        for _ in 0..MAX_VISITS {
            let (mut stream, _) = timeout_at(deadline, self.listener.accept())
                .await
                .map_err(|_| Failure::code("kindle_auth_timeout"))?
                .map_err(|e| Failure::new("kindle_callback", e))?;
            let Ok(Some(head)) = timeout(Duration::from_secs(5), read_head(&mut stream)).await else {
                continue;
            };
            let answer = self.check(&head);
            let (status, text) = match &answer {
                Some(Ok(_)) => ("200 OK", "AIBook · Listo, puedes cerrar esta pestaña. / Done, you can close this tab."),
                Some(Err(_)) => ("200 OK", "AIBook · No se autorizó el envío. / Sending was not authorised."),
                None => ("400 Bad Request", "AIBook · Solicitud no válida. / Invalid request."),
            };
            let body = format!("<!doctype html><meta charset=utf-8><title>AIBook</title><p>{text}");
            let _ = stream
                .write_all(format!(
                    "HTTP/1.1 {status}\r\nContent-Type: text/html; charset=utf-8\r\nContent-Length: {}\r\nCache-Control: no-store\r\n\
                     Referrer-Policy: no-referrer\r\nContent-Security-Policy: default-src 'none'\r\nConnection: close\r\n\r\n{body}",
                    body.len()
                ).as_bytes())
                .await;
            let _ = stream.shutdown().await;
            if let Some(answer) = answer {
                return answer;
            }
        }
        Err(Failure::code("kindle_callback"))
    }

    /// None: not our answer. Some(Err): Google says the person declined.
    fn check(&self, head: &str) -> Option<Result<String, Failure>> {
        let mut lines = head.lines();
        let target = lines.next()?.strip_prefix("GET ")?.split(' ').next()?;
        let host = lines.find_map(|l| l.to_ascii_lowercase().strip_prefix("host:").map(|h| h.trim().to_owned()))?;
        if format!("http://{host}") != self.redirect {
            return None;
        }
        let query = target.strip_prefix("/?")?;
        let get = |name: &str| {
            let mut found = url::form_urlencoded::parse(query.as_bytes()).filter(|(k, _)| k == name);
            let value = found.next()?.1.into_owned();
            found.next().is_none().then_some(value)
        };
        if get("state")? != self.state {
            return None;
        }
        if let Some(error) = get("error") {
            return Some(Err(Failure::new("kindle_denied", error.chars().take(80).collect::<String>())));
        }
        get("code").filter(|c| !c.is_empty()).map(Ok)
    }
}

async fn read_head(stream: &mut TcpStream) -> Option<String> {
    let mut data = Vec::new();
    let mut chunk = [0u8; 2048];
    while !data.windows(4).any(|w| w == b"\r\n\r\n") {
        let n = stream.read(&mut chunk).await.ok()?;
        if n == 0 || data.len() + n > MAX_REQUEST {
            return None;
        }
        data.extend_from_slice(&chunk[..n]);
    }
    String::from_utf8(data).ok()
}
