//! OAuth server, Gmail and credential store are all simulated: no real account is involved.

use std::fs::File;
use std::io::Write;
use std::sync::atomic::{AtomicUsize, Ordering};

use base64::{Engine, engine::general_purpose::{STANDARD, URL_SAFE_NO_PAD}};
use sha2::{Digest, Sha256};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{TcpListener, TcpStream};

use super::*;

const SENDER: &str = "reader@example.com";
const DEVICE: &str = "reader_42@kindle.com";
const TOKEN_OK: &str = r#"{"access_token":"access-1","expires_in":3600,"refresh_token":"refresh-1","scope":"https://www.googleapis.com/auth/gmail.send"}"#;
/// What Google answers when it also says who authorised.
fn token_for(claims: &str) -> String {
    TOKEN_OK.replacen('{', &format!(r#"{{"id_token":"e30.{}.sig","#, URL_SAFE_NO_PAD.encode(claims)), 1)
}
fn token_ok() -> String {
    token_for(&format!(r#"{{"email":"{SENDER}","email_verified":true}}"#))
}
const REFRESH_OK: &str = r#"{"access_token":"access-2","expires_in":3600}"#;

#[derive(Default)]
struct Memory(Mutex<Option<String>>);

impl Vault for Arc<Memory> {
    fn get(&self) -> Result<Option<String>, Failure> {
        Ok(self.0.lock().unwrap().clone())
    }
    fn set(&self, secret: &str) -> Result<(), Failure> {
        *self.0.lock().unwrap() = Some(secret.to_owned());
        Ok(())
    }
    fn delete(&self) -> Result<(), Failure> {
        *self.0.lock().unwrap() = None;
        Ok(())
    }
}

#[derive(Clone)]
struct Seen {
    path: String,
    head: String,
    body: Vec<u8>,
}

/// Status and body for each path; status 0 never answers.
struct Server {
    url: String,
    seen: Arc<Mutex<Vec<Seen>>>,
    replies: Arc<Mutex<HashMap<&'static str, Vec<(u16, String)>>>>,
}

impl Server {
    async fn start() -> Self {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let url = format!("http://{}", listener.local_addr().unwrap());
        let seen = Arc::new(Mutex::new(Vec::new()));
        let replies = Arc::new(Mutex::new(HashMap::from([
            ("/token", vec![(200, token_ok())]),
            ("/revoke", vec![(200, "{}".to_owned())]),
            ("/upload", vec![(200, r#"{"id":"m1"}"#.to_owned())]),
        ])));
        let (log, answers) = (seen.clone(), replies.clone());
        tokio::spawn(async move {
            while let Ok((stream, _)) = listener.accept().await {
                tokio::spawn(serve(stream, log.clone(), answers.clone()));
            }
        });
        Self { url, seen, replies }
    }

    /// Answers in order; the last one repeats.
    fn reply(&self, path: &'static str, answers: &[(u16, &str)]) {
        self.replies.lock().unwrap().insert(path, answers.iter().map(|(s, b)| (*s, b.to_string())).collect());
    }

    fn calls(&self, path: &str) -> Vec<Seen> {
        self.seen.lock().unwrap().iter().filter(|s| s.path.starts_with(path)).cloned().collect()
    }
}

async fn serve(mut stream: TcpStream, seen: Arc<Mutex<Vec<Seen>>>, replies: Arc<Mutex<HashMap<&'static str, Vec<(u16, String)>>>>) {
    let mut data = Vec::new();
    let mut chunk = vec![0; 65_536];
    loop {
        let split = data.windows(4).position(|w| w == b"\r\n\r\n");
        if let Some(at) = split {
            let head = String::from_utf8_lossy(&data[..at]).into_owned();
            let length: usize = head.lines()
                .find_map(|l| l.to_ascii_lowercase().strip_prefix("content-length:").map(|v| v.trim().parse().unwrap()))
                .unwrap_or(0);
            if data.len() >= at + 4 + length {
                let path = head.split(' ').nth(1).unwrap().to_owned();
                let answer = {
                    let mut all = replies.lock().unwrap();
                    let list = all.iter_mut().find(|(p, _)| path.starts_with(**p)).unwrap().1;
                    if list.len() > 1 { list.remove(0) } else { list[0].clone() }
                };
                seen.lock().unwrap().push(Seen { path, head, body: data[at + 4..at + 4 + length].to_vec() });
                if answer.0 == 0 {
                    tokio::time::sleep(Duration::from_secs(30)).await;
                }
                let _ = stream.write_all(format!("HTTP/1.1 {} X\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}", answer.0, answer.1.len(), answer.1).as_bytes()).await;
                return;
            }
        }
        match stream.read(&mut chunk).await {
            Ok(n) if n > 0 => data.extend_from_slice(&chunk[..n]),
            _ => return,
        }
    }
}

struct Lab {
    server: Server,
    kindle: Arc<Kindle>,
    vault: Arc<Memory>,
    dir: PathBuf,
}

impl Drop for Lab {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}

fn kindle(server: &Server, vault: &Arc<Memory>, dir: &Path) -> Arc<Kindle> {
    let hosts = [server.url.as_str(); 3];
    let gmail = Gmail::with("client".into(), "installed".into(), hosts, Duration::from_millis(1500), false);
    Arc::new(Kindle::with(Box::new(gmail), Box::new(vault.clone()), dir.join("data")))
}

impl Lab {
    async fn new() -> Self {
        let dir = std::env::temp_dir().join(format!("aibook-kindle-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir_all(&dir).unwrap();
        let (server, vault) = (Server::start().await, Arc::new(Memory::default()));
        let kindle = kindle(&server, &vault, &dir);
        kindle.configure(DEVICE).unwrap();
        Self { server, kindle, vault, dir }
    }

    async fn connected() -> Self {
        let lab = Self::new().await;
        lab.vault.set("refresh-1").unwrap();
        lab.kindle.remember(&Addresses { sender: SENDER.into(), destination: DEVICE.into() }).unwrap();
        lab.server.reply("/token", &[(200, REFRESH_OK)]);
        lab
    }

    fn epub(&self, name: &str) -> PathBuf {
        let path = self.dir.join(name);
        std::fs::write(&path, [b"PK\x03\x04".as_slice(), &[0; 26], b"mimetypeapplication/epub+zip", &[7; 5000]].concat()).unwrap();
        path
    }

    fn pdf(&self, size: u64) -> PathBuf {
        let path = self.dir.join(format!("{size}.pdf"));
        let mut file = File::create(&path).unwrap();
        file.write_all(b"%PDF-1.7\n").unwrap();
        file.set_len(size).unwrap(); // sparse: takes no space
        path
    }

    fn ticket(&self, path: &Path) -> Ticket {
        self.kindle.prepare(Request { path: path.to_owned(), edition: "translated".into(), revision: "3".into() }).unwrap()
    }
}

/// Plays the browser: follows the authorization URL back to the app.
fn browser(url: &str, answer: impl Fn(&str, &str) -> Vec<String> + Send + 'static) -> HashMap<String, String> {
    let asked: HashMap<String, String> = url::Url::parse(url).unwrap().query_pairs().into_owned().collect();
    let (back, state) = (asked["redirect_uri"].clone(), asked["state"].clone());
    tokio::spawn(async move {
        for path in answer(&back, &state) {
            let _ = reqwest::get(format!("{back}{path}")).await;
        }
    });
    asked
}

#[tokio::test]
async fn authorization_uses_pkce_one_state_and_the_minimum_scope() {
    let lab = Lab::new().await;
    let asked = Arc::new(Mutex::new(HashMap::new()));
    let saved = asked.clone();
    let status = lab.kindle.connect(Duration::from_secs(5), move |url| {
        *saved.lock().unwrap() = browser(url, |_, state| vec![format!("/?state={state}&code=the%2Fcode&scope=x")]);
        Ok(())
    }).await.unwrap();
    // Nobody typed the sender: it is the account that authorised.
    assert_eq!((status.connected, status.sender.as_str(), status.destination.as_str()), (true, SENDER, DEVICE));
    let asked = asked.lock().unwrap();
    assert_eq!(asked["scope"], "openid email https://www.googleapis.com/auth/gmail.send");
    assert!(!asked.contains_key("login_hint"));
    assert_eq!(asked["code_challenge_method"], "S256");
    assert!(asked["redirect_uri"].starts_with("http://127.0.0.1:"));
    let body = lab.server.calls("/token").remove(0).body;
    let sent: HashMap<String, String> = url::form_urlencoded::parse(&body).into_owned().collect();
    assert_eq!(sent["code"], "the/code");
    assert_eq!(URL_SAFE_NO_PAD.encode(Sha256::digest(sent["code_verifier"].as_bytes())), asked["code_challenge"]);
    assert_eq!(lab.vault.get().unwrap().as_deref(), Some("refresh-1"));
    // The port is gone: the same answer cannot be used again.
    assert!(reqwest::get(format!("{}/?state={}&code=x", asked["redirect_uri"], asked["state"])).await.is_err());
    // Nothing on disk but the two addresses.
    let saved = std::fs::read_to_string(lab.dir.join("data/kindle.json")).unwrap();
    assert!(!saved.contains("refresh-1") && !saved.contains("access-1"));
}

#[tokio::test]
async fn an_invalid_callback_is_refused_and_ignored() {
    let lab = Lab::new().await;
    let bad = |_: &str, state: &str| vec!["/?state=forged&code=evil".into(), "/favicon.ico".into(), format!("/?state={state}"),
        format!("/?state={state}&state=forged&code=evil"), format!("/other?state={state}&code=evil")];
    let result = lab.kindle.connect(Duration::from_millis(800), move |url| { browser(url, bad); Ok(()) }).await;
    assert_eq!(result.err().unwrap().code, "kindle_auth_timeout");
    assert!(lab.server.calls("/token").is_empty());
    assert!(lab.vault.get().unwrap().is_none());
}

#[tokio::test]
async fn declining_or_unticking_the_permission_connects_nothing() {
    let lab = Lab::new().await;
    let decline = |_: &str, state: &str| vec![format!("/?state={state}&error=access_denied")];
    let result = lab.kindle.connect(Duration::from_secs(5), move |url| { browser(url, decline); Ok(()) }).await;
    assert_eq!(result.err().unwrap().code, "kindle_denied");
    lab.server.reply("/token", &[(200, &TOKEN_OK.replace("gmail.send", "userinfo.email"))]);
    let accept = |_: &str, state: &str| vec![format!("/?state={state}&code=c")];
    let result = lab.kindle.connect(Duration::from_secs(5), move |url| { browser(url, accept); Ok(()) }).await;
    assert_eq!(result.err().unwrap().code, "kindle_scope");
    assert!(lab.vault.get().unwrap().is_none());
}

#[tokio::test]
async fn an_account_google_does_not_vouch_for_connects_nothing() {
    let lab = Lab::new().await;
    let unverified = token_for(&format!(r#"{{"email":"{SENDER}","email_verified":false}}"#));
    let forged = token_for(r#"{"email":"a@b.com\r\nBcc: x@y.com","email_verified":true}"#);
    for answer in [TOKEN_OK, unverified.as_str(), forged.as_str()] {
        lab.server.reply("/token", &[(200, answer)]);
        let accept = |_: &str, state: &str| vec![format!("/?state={state}&code=c")];
        let result = lab.kindle.connect(Duration::from_secs(5), move |url| { browser(url, accept); Ok(()) }).await;
        assert_eq!(result.err().unwrap().code, "kindle_account");
        assert!(lab.vault.get().unwrap().is_none() && lab.kindle.status().sender.is_empty());
    }
    assert_eq!(lab.server.calls("/revoke").len(), 3); // the access is given back
}

#[tokio::test]
async fn the_kindle_address_can_be_written_before_during_or_after_connecting() {
    let lab = Lab::new().await;
    lab.kindle.configure("").unwrap();
    let kindle = lab.kindle.clone();
    let status = lab.kindle.connect(Duration::from_secs(5), move |url| {
        kindle.configure(DEVICE).unwrap();
        browser(url, |_, state| vec![format!("/?state={state}&code=c")]);
        Ok(())
    }).await.unwrap();
    assert_eq!((status.sender.as_str(), status.destination.as_str()), (SENDER, DEVICE));
    let path = lab.epub("a.epub");
    assert_eq!(lab.ticket(&path).blocked, None);
    lab.kindle.configure("").unwrap();
    assert_eq!(lab.ticket(&path).blocked.as_deref(), Some("kindle_addresses"));
    assert_eq!(lab.kindle.status().sender, SENDER);
}

#[tokio::test]
async fn cancelling_stops_waiting() {
    let lab = Lab::new().await;
    let kindle = lab.kindle.clone();
    let waiting = tokio::spawn(async move { kindle.connect(Duration::from_secs(60), |_| Ok(())).await.err().unwrap().code });
    tokio::time::sleep(Duration::from_millis(100)).await;
    lab.kindle.cancel_connect();
    assert_eq!(waiting.await.unwrap(), "kindle_cancelled");
}

#[tokio::test]
async fn a_small_epub_travels_whole_as_an_attachment() {
    let lab = Lab::connected().await;
    let path = lab.epub("El niño — 本.epub");
    let ticket = lab.ticket(&path);
    assert_eq!((ticket.format, ticket.blocked.clone(), ticket.destination.as_str()), ("epub", None, DEVICE));
    let sent = lab.kindle.send(&ticket.id, false).await.unwrap();
    assert_eq!(sent.state, Outcome::Accepted);
    let call = lab.server.calls("/upload").remove(0);
    assert!(call.head.to_ascii_lowercase().contains("authorization: bearer access-2") && call.head.contains("message/rfc822"));
    let message = String::from_utf8(call.body.clone()).unwrap();
    assert_eq!(message.len() as u64, book::encoded_size(&ticket.book, SENDER, DEVICE));
    assert!(message.contains(&format!("From: {SENDER}\r\nTo: {DEVICE}\r\n")) && message.contains("filename*=UTF-8''El%20ni%C3%B1o"));
    assert!(message.lines().all(|l| l.len() < 998 && l.is_ascii()));
    let part = message.split("\r\n\r\n").nth(3).unwrap().split("\r\n--").next().unwrap().replace("\r\n", "");
    assert_eq!(STANDARD.decode(part).unwrap(), std::fs::read(&path).unwrap());
    // The note keeps neither the address nor any token.
    let note = std::fs::read_to_string(lab.dir.join("data/kindle-attempts.json")).unwrap();
    assert!(!note.contains("kindle.com") && !note.contains("access-2") && !note.contains(SENDER));
}

/// Books left by `engine/tests/test_journeys.py`, when AIBOOK_JOURNEY_DIR says where.
#[tokio::test]
async fn journey_books_made_by_the_engine_arrive_unchanged() {
    let Ok(folder) = std::env::var("AIBOOK_JOURNEY_DIR") else { return };
    let books: Vec<PathBuf> = std::fs::read_dir(folder).unwrap().map(|e| e.unwrap().path()).collect();
    assert!(!books.is_empty());
    for path in books {
        let lab = Lab::connected().await;
        let ticket = lab.ticket(&path);
        assert_eq!((ticket.format, ticket.blocked.clone()), ("epub", None));
        assert_eq!(lab.kindle.send(&ticket.id, false).await.unwrap().state, Outcome::Accepted);
        let message = String::from_utf8(lab.server.calls("/upload").remove(0).body).unwrap();
        let part = message.split("\r\n\r\n").nth(3).unwrap().split("\r\n--").next().unwrap().replace("\r\n", "");
        assert_eq!(STANDARD.decode(part).unwrap(), std::fs::read(&path).unwrap());
        println!("delivered {}", path.display());
    }
}

#[tokio::test]
async fn two_clicks_send_one_message() {
    let lab = Lab::connected().await;
    let path = lab.epub("a.epub");
    let (first, second) = (lab.ticket(&path), lab.ticket(&path));
    let (a, b, c) = tokio::join!(lab.kindle.send(&first.id, false), lab.kindle.send(&first.id, false), lab.kindle.send(&second.id, false));
    assert_eq!(a.unwrap().state, Outcome::Accepted);
    assert_eq!(b.unwrap_err().code, "kindle_ticket");
    assert_eq!(c.unwrap_err().code, "kindle_already_sending");
    let later = lab.ticket(&path);
    assert_eq!(later.previous.as_ref().unwrap().state, Outcome::Accepted);
    assert_eq!(lab.kindle.send(&later.id, false).await.unwrap_err().code, "kindle_already_sent");
    assert_eq!(lab.server.calls("/upload").len(), 1);
    let again = lab.ticket(&path);
    assert_eq!(lab.kindle.send(&again.id, true).await.unwrap().state, Outcome::Accepted);
    assert_eq!(lab.server.calls("/upload").len(), 2);
}

#[tokio::test]
async fn a_file_changed_after_confirming_is_not_sent() {
    let lab = Lab::connected().await;
    let path = lab.epub("a.epub");
    let ticket = lab.ticket(&path);
    let mut data = std::fs::read(&path).unwrap();
    *data.last_mut().unwrap() = 9;
    std::fs::write(&path, data).unwrap();
    assert_eq!(lab.kindle.send(&ticket.id, false).await.unwrap_err().code, "kindle_file_changed");
    let ticket = lab.ticket(&path);
    std::fs::remove_file(&path).unwrap();
    assert_eq!(lab.kindle.send(&ticket.id, false).await.unwrap_err().code, "kindle_file_missing");
    assert!(lab.server.calls("/upload").is_empty());
}

#[tokio::test]
async fn an_ambiguous_timeout_is_uncertain_and_never_repeated_alone() {
    let lab = Lab::connected().await;
    let path = lab.epub("a.epub");
    lab.server.reply("/upload", &[(0, ""), (503, "{}"), (200, "{}")]);
    let ticket = lab.ticket(&path);
    assert_eq!(lab.kindle.send(&ticket.id, false).await.unwrap().state, Outcome::Uncertain);
    let ticket = lab.ticket(&path);
    assert_eq!(ticket.previous.as_ref().unwrap().state, Outcome::Uncertain);
    assert_eq!(lab.kindle.send(&ticket.id, false).await.unwrap_err().code, "kindle_uncertain");
    assert_eq!(lab.server.calls("/upload").len(), 1);
    let ticket = lab.ticket(&path);
    assert_eq!(lab.kindle.send(&ticket.id, true).await.unwrap().state, Outcome::Uncertain); // 503 after sending it all
    // Closing the app mid-delivery leaves the same doubt.
    let note = lab.dir.join("data/kindle-attempts.json");
    std::fs::write(&note, std::fs::read_to_string(&note).unwrap().replace("uncertain", "sending")).unwrap();
    let reopened = kindle(&lab.server, &lab.vault, &lab.dir);
    assert!(reopened.attempts.lock().unwrap().iter().all(|a| a.state == Outcome::Uncertain));
}

#[tokio::test]
async fn being_offline_is_a_plain_failure_that_can_be_retried() {
    let lab = Lab::connected().await;
    let path = lab.epub("a.epub");
    lab.kindle.access().await.unwrap();
    let closed = TcpListener::bind("127.0.0.1:0").await.unwrap().local_addr().unwrap(); // dropped at once
    // Windows takes about 2 s to refuse a connection; as in the app, that has to come before the overall limit.
    let gmail = Gmail::with("client".into(), "".into(), [&format!("http://{closed}"); 3].map(|s| s.as_str()), Duration::from_secs(30), false);
    let offline = Kindle::with(Box::new(gmail), Box::new(lab.vault.clone()), lab.dir.join("data"));
    *offline.access.lock().unwrap() = Some(Access { token: "t".into(), until: Instant::now() + Duration::from_secs(900) });
    let request = || Request { path: path.clone(), edition: "original".into(), revision: String::new() };
    let first = offline.send(&offline.prepare(request()).unwrap().id, false).await.unwrap();
    assert_eq!((first.state, first.code.as_deref()), (Outcome::Failed, Some("kindle_offline")));
    assert!(offline.prepare(request()).unwrap().previous.is_none());
}

#[tokio::test]
async fn a_revoked_account_is_forgotten_and_can_reconnect() {
    let lab = Lab::connected().await;
    lab.server.reply("/token", &[(400, r#"{"error":"invalid_grant","error_description":"Token has been expired or revoked."}"#)]);
    let ticket = lab.ticket(&lab.epub("a.epub"));
    assert_eq!(lab.kindle.send(&ticket.id, false).await.unwrap_err().code, "kindle_revoked");
    assert!(lab.server.calls("/upload").is_empty() && !lab.kindle.status().connected);
    assert_eq!(lab.ticket(&lab.epub("a.epub")).blocked.as_deref(), Some("kindle_not_connected"));
}

#[tokio::test]
async fn an_expired_token_is_renewed_once() {
    let lab = Lab::connected().await;
    lab.server.reply("/upload", &[(401, "{}"), (200, "{}")]);
    let ticket = lab.ticket(&lab.epub("a.epub"));
    assert_eq!(lab.kindle.send(&ticket.id, false).await.unwrap().state, Outcome::Accepted);
    assert_eq!((lab.server.calls("/token").len(), lab.server.calls("/upload").len()), (2, 2));
}

#[tokio::test]
async fn refusals_say_why() {
    let lab = Lab::connected().await;
    for (status, body, code) in [
        (403, r#"{"error":{"errors":[{"reason":"insufficientPermissions"}]}}"#, "kindle_scope"),
        (403, r#"{"error":{"errors":[{"reason":"dailyLimitExceeded"}]}}"#, "kindle_rate"),
        (429, "{}", "kindle_rate"),
        (413, "nope", "kindle_too_large"),
        (400, r#"{"error":{"message":"Invalid To header"}}"#, "kindle_rejected"),
    ] {
        lab.server.reply("/upload", &[(status, body)]);
        let sent = lab.kindle.send(&lab.ticket(&lab.epub("a.epub")).id, false).await.unwrap();
        assert_eq!((sent.state, sent.code.as_deref()), (Outcome::Failed, Some(code)));
    }
}

/// Gmail accepts the message whatever Amazon thinks of the sender: we may only say what we know.
#[tokio::test]
async fn a_sender_amazon_has_not_approved_is_still_only_accepted_by_gmail() {
    let lab = Lab::connected().await;
    let sent = lab.kindle.send(&lab.ticket(&lab.epub("a.epub")).id, false).await.unwrap();
    assert_eq!((sent.state, sent.provider.as_str()), (Outcome::Accepted, "gmail"));
    assert!(!serde_json::to_string(&sent).unwrap().contains("deliver"));
}

#[tokio::test]
async fn size_limits_are_checked_one_by_one() {
    let lab = Lab::connected().await;
    let ok = |t: &Ticket| t.limits.iter().map(|l| l.ok).chain([t.web.ok]).collect::<Vec<_>>();
    let mega = 1024 * 1024;
    let ticket = lab.ticket(&lab.pdf(25 * mega));
    assert_eq!((ok(&ticket), ticket.blocked), (vec![true; 4], None));
    let ticket = lab.ticket(&lab.pdf(40 * mega)); // Amazon's 50 MB leave no room either, once encoded
    assert_eq!(ok(&ticket), [false, false, false, true]);
    assert_eq!(ticket.blocked.as_deref(), Some("kindle_too_large"));
    assert_eq!(lab.kindle.send(&ticket.id, false).await.unwrap_err().code, "kindle_too_large");
    assert_eq!(ok(&lab.ticket(&lab.pdf(201 * mega))), [false; 4]);
    assert!(lab.server.calls("/").is_empty());
}

#[tokio::test]
async fn only_real_books_and_real_kindle_addresses() {
    let lab = Lab::connected().await;
    let fake = lab.dir.join("fake.pdf");
    std::fs::write(&fake, "just text").unwrap();
    let renamed = lab.dir.join("renamed.pdf");
    std::fs::copy(lab.epub("a.epub"), &renamed).unwrap();
    for path in [&fake, &renamed, &lab.dir.join("data/kindle.json")] {
        let request = Request { path: path.clone(), edition: "original".into(), revision: String::new() };
        assert_eq!(lab.kindle.prepare(request).err().unwrap().code, "kindle_format");
    }
    for bad in ["reader@example.com", "a@kindle.com\r\nBcc: x@y.com", "a b@kindle.com", "a@b@kindle.com", "@kindle.com", "a@kindle.com.evil.org"] {
        assert_eq!(lab.kindle.configure(bad).err().unwrap().code, "kindle_destination");
    }
    // Changing the destination voids what was already confirmed.
    let ticket = lab.ticket(&lab.epub("a.epub"));
    lab.kindle.configure("someone@kindle.com").unwrap();
    assert_eq!(lab.kindle.send(&ticket.id, false).await.unwrap_err().code, "kindle_ticket");
}

#[tokio::test]
async fn disconnecting_revokes_and_forgets() {
    let lab = Lab::connected().await;
    assert!(lab.kindle.disconnect().await.unwrap());
    assert_eq!(lab.server.calls("/revoke")[0].body, b"token=refresh-1");
    assert!(lab.vault.get().unwrap().is_none());
    let status = lab.kindle.status();
    assert_eq!((status.sender.as_str(), status.destination.as_str()), ("", DEVICE)); // another account may follow
    lab.vault.set("refresh-1").unwrap();
    lab.server.reply("/revoke", &[(500, "")]);
    assert!(!lab.kindle.disconnect().await.unwrap()); // told to revoke by hand, but forgotten here
    assert!(lab.vault.get().unwrap().is_none());
}

#[tokio::test]
async fn a_token_that_cannot_be_stored_is_given_back() {
    struct Broken(AtomicUsize);
    impl Vault for Broken {
        fn get(&self) -> Result<Option<String>, Failure> { Ok(None) }
        fn set(&self, _: &str) -> Result<(), Failure> { self.0.fetch_add(1, Ordering::SeqCst); Err(Failure::code("kindle_vault")) }
        fn delete(&self) -> Result<(), Failure> { Ok(()) }
    }
    let lab = Lab::new().await;
    let gmail = Gmail::with("client".into(), "".into(), [lab.server.url.as_str(); 3], Duration::from_secs(2), false);
    let kindle = Kindle::with(Box::new(gmail), Box::new(Broken(AtomicUsize::new(0))), lab.dir.join("data"));
    let accept = |_: &str, state: &str| vec![format!("/?state={state}&code=c")];
    let result = kindle.connect(Duration::from_secs(5), move |url| { browser(url, accept); Ok(()) }).await;
    assert_eq!(result.err().unwrap().code, "kindle_vault");
    assert_eq!(lab.server.calls("/revoke").len(), 1);
}

/// Touches the real credential store with a throwaway entry: `cargo test -- --ignored system_vault`.
#[test]
#[ignore]
fn system_vault_keeps_and_forgets_a_secret() {
    let service = format!("com.sorodriguezz.aibook.test.{}", uuid::Uuid::new_v4());
    let vault = SystemVault { service: service.clone() };
    assert_eq!(vault.get().unwrap(), None);
    vault.set("synthetic").unwrap();
    assert_eq!(SystemVault { service }.get().unwrap().as_deref(), Some("synthetic"));
    vault.delete().unwrap();
    assert_eq!(vault.get().unwrap(), None);
}
