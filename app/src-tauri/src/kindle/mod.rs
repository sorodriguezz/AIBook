//! Send to Kindle by email, from the person's own account.
//!
//! Everything sensitive stays here: the interface only sees which file is about to be sent, from
//! whom and to whom. Tokens live in the system's credential store and nowhere else.

mod book;
mod gmail;
mod oauth;
#[cfg(test)]
mod tests;

use std::collections::{HashMap, HashSet};
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use serde::{Deserialize, Serialize};
use tauri::{AppHandle, State};
use tauri_plugin_opener::OpenerExt;
use tokio::sync::Notify;

use gmail::{Access, Gmail, MailProvider};

/// help/node/G5WYD9SAF7PGXRNA and G7NECT4B4ZWHQ8WV, December 2026.
const AMAZON_MAIL: u64 = 50 * 1024 * 1024;
const AMAZON_WEB: u64 = 200 * 1024 * 1024;
const KEEP_ATTEMPTS: usize = 200;

#[derive(Serialize, Clone, Debug, PartialEq)]
pub struct Failure {
    pub code: String,
    pub detail: String,
}

impl Failure {
    fn new(code: &str, detail: impl std::fmt::Display) -> Self {
        Self { code: code.to_owned(), detail: detail.to_string() }
    }
    fn code(code: &str) -> Self {
        Self::new(code, "")
    }
}

/// Where the long-lived token is kept.
pub trait Vault: Send + Sync {
    fn get(&self) -> Result<Option<String>, Failure>;
    fn set(&self, secret: &str) -> Result<(), Failure>;
    fn delete(&self) -> Result<(), Failure>;
}

/// Keychain on macOS, Credential Manager on Windows.
struct SystemVault {
    service: String,
}

impl SystemVault {
    fn entry(&self) -> Result<keyring::v1::Entry, Failure> {
        keyring::v1::Entry::new(&self.service, "gmail").map_err(Self::failed)
    }
    fn failed(e: keyring::v1::Error) -> Failure {
        Failure::new("kindle_vault", e)
    }
}

impl Vault for SystemVault {
    fn get(&self) -> Result<Option<String>, Failure> {
        match self.entry()?.get_password() {
            Ok(secret) => Ok(Some(secret)),
            Err(keyring::v1::Error::NoEntry) => Ok(None),
            Err(e) => Err(Self::failed(e)),
        }
    }
    fn set(&self, secret: &str) -> Result<(), Failure> {
        self.entry()?.set_password(secret).map_err(Self::failed)
    }
    fn delete(&self) -> Result<(), Failure> {
        match self.entry()?.delete_credential() {
            Ok(()) | Err(keyring::v1::Error::NoEntry) => Ok(()),
            Err(e) => Err(Self::failed(e)),
        }
    }
}

#[derive(Serialize, Deserialize, Default, Clone)]
struct Addresses {
    sender: String,
    destination: String,
}

#[derive(Serialize, Deserialize, Clone, Copy, Debug, PartialEq)]
#[serde(rename_all = "lowercase")]
pub enum Outcome {
    Sending,
    Accepted,
    Uncertain,
    Failed,
}

/// What is remembered of a delivery. Neither the address nor the content.
#[derive(Serialize, Deserialize, Clone, Debug)]
pub struct Attempt {
    id: String,
    key: String, // hash of file + revision + destination
    file_name: String,
    size: u64,
    edition: String,
    provider: String,
    state: Outcome,
    code: Option<String>,
    at: u64,
}

#[derive(Serialize)]
pub struct Status {
    provider: &'static str,
    configured: bool,
    connected: bool,
    sender: String,
    destination: String,
}

#[derive(Deserialize)]
pub struct Request {
    path: PathBuf,
    /// original | translated | converted | partial | optimized
    edition: String,
    /// The book's edit revision, so a corrected book is a different delivery.
    #[serde(default)]
    revision: String,
}

#[derive(Serialize, Clone)]
pub struct Limit {
    name: &'static str,
    limit: u64,
    actual: u64,
    ok: bool,
}

/// What the person confirms. Sending takes only its `id`, so it cannot be anything else.
#[derive(Serialize, Clone)]
pub struct Ticket {
    id: String,
    path: PathBuf,
    file_name: String,
    format: &'static str,
    size: u64,
    modified: u64,
    edition: String,
    sender: String,
    destination: String,
    provider: &'static str,
    limits: Vec<Limit>,
    web: Limit,
    /// Why it cannot be sent by email, if it cannot.
    blocked: Option<String>,
    previous: Option<Attempt>,
    #[serde(skip)]
    book: book::Book,
    #[serde(skip)]
    digest: String,
    #[serde(skip)]
    key: String,
}

pub struct Kindle {
    provider: Box<dyn MailProvider>,
    vault: Box<dyn Vault>,
    dir: PathBuf,
    access: Mutex<Option<Access>>,
    tickets: Mutex<HashMap<String, Ticket>>,
    sending: Mutex<HashSet<String>>,
    attempts: Mutex<Vec<Attempt>>,
    connecting: Mutex<Option<Arc<Notify>>>,
}

fn now() -> u64 {
    SystemTime::now().duration_since(UNIX_EPOCH).map_or(0, |d| d.as_secs())
}

fn write_json(path: &Path, value: &impl Serialize) -> Result<(), Failure> {
    let failed = |e: std::io::Error| Failure::new("kindle_internal", e.kind());
    std::fs::create_dir_all(path.parent().unwrap_or(Path::new("."))).map_err(failed)?;
    let draft = path.with_extension("tmp");
    std::fs::write(&draft, serde_json::to_vec_pretty(value).map_err(|e| Failure::new("kindle_internal", e))?).map_err(failed)?;
    std::fs::rename(&draft, path).map_err(failed)
}

fn read_json<T: serde::de::DeserializeOwned + Default>(path: &Path) -> T {
    std::fs::read(path).ok().and_then(|data| serde_json::from_slice(&data).ok()).unwrap_or_default()
}

impl Kindle {
    pub fn system(dir: PathBuf, identifier: &str) -> Self {
        Self::with(Box::new(Gmail::new()), Box::new(SystemVault { service: format!("{identifier}.mail") }), dir)
    }

    fn with(provider: Box<dyn MailProvider>, vault: Box<dyn Vault>, dir: PathBuf) -> Self {
        let mut attempts: Vec<Attempt> = read_json(&dir.join("kindle-attempts.json"));
        for a in attempts.iter_mut().filter(|a| a.state == Outcome::Sending) {
            a.state = Outcome::Uncertain; // the app closed halfway: nobody knows
        }
        Self {
            provider,
            vault,
            dir,
            access: Mutex::default(),
            tickets: Mutex::default(),
            sending: Mutex::default(),
            attempts: Mutex::new(attempts),
            connecting: Mutex::default(),
        }
    }

    fn addresses(&self) -> Addresses {
        read_json(&self.dir.join("kindle.json"))
    }

    pub fn status(&self) -> Status {
        let Addresses { sender, destination } = self.addresses();
        Status {
            provider: self.provider.id(),
            configured: self.provider.configured(),
            // Without an address nobody ever connected: do not touch the credential store for nothing.
            connected: self.provider.configured() && !sender.is_empty() && self.vault.get().is_ok_and(|s| s.is_some()),
            sender,
            destination,
        }
    }

    /// Only the Kindle address is typed; the sender is whoever authorised Gmail.
    pub fn configure(&self, destination: &str) -> Result<Status, Failure> {
        let next = Addresses { destination: destination.trim().to_owned(), ..self.addresses() };
        if !next.destination.is_empty() && !book::kindle_address(&next.destination) {
            return Err(Failure::code("kindle_destination"));
        }
        self.remember(&next)?;
        Ok(self.status())
    }

    fn remember(&self, addresses: &Addresses) -> Result<(), Failure> {
        write_json(&self.dir.join("kindle.json"), addresses)?;
        self.tickets.lock().unwrap().clear(); // they showed other addresses
        Ok(())
    }

    pub async fn connect(&self, limit: Duration, open: impl FnOnce(&str) -> Result<(), String>) -> Result<Status, Failure> {
        if !self.provider.configured() {
            return Err(Failure::code("kindle_not_configured"));
        }
        let stop = Arc::new(Notify::new());
        if let Some(previous) = self.connecting.lock().unwrap().replace(stop.clone()) {
            previous.notify_one(); // a new attempt replaces an abandoned one
        }
        let attempt = oauth::Attempt::start().await?;
        let (redirect, verifier) = (attempt.redirect.clone(), attempt.verifier.clone());
        let url = self.provider.authorize_url(&redirect, &attempt.state, &attempt.challenge(), &self.addresses().sender)?;
        open(url.as_str()).map_err(|e| Failure::new("kindle_browser", e))?;
        let code = tokio::select! {
            code = attempt.code(limit) => code?,
            _ = stop.notified() => return Err(Failure::code("kindle_cancelled")),
        };
        let grant = self.provider.exchange(&code, &verifier, &redirect).await?;
        let saved = if book::valid_address(&grant.email) {
            self.vault.set(&grant.refresh).and_then(|()| {
                // Read again: the Kindle address may have been written while the browser was open.
                self.remember(&Addresses { sender: grant.email, ..self.addresses() }).inspect_err(|_| {
                    let _ = self.vault.delete();
                })
            })
        } else {
            Err(Failure::code("kindle_account"))
        };
        if let Err(e) = saved {
            let _ = self.provider.revoke(&grant.refresh).await; // never leave access we cannot take back
            return Err(e);
        }
        *self.access.lock().unwrap() = Some(grant.access);
        Ok(self.status())
    }

    pub fn cancel_connect(&self) {
        if let Some(stop) = self.connecting.lock().unwrap().take() {
            stop.notify_one();
        }
    }

    /// Forgets the account here in any case. Ok(false): Google could not be told.
    pub async fn disconnect(&self) -> Result<bool, Failure> {
        *self.access.lock().unwrap() = None;
        let token = self.vault.get()?;
        self.vault.delete()?;
        let _ = self.remember(&Addresses { sender: String::new(), ..self.addresses() }); // the next one may be another account
        Ok(match token {
            Some(token) => self.provider.revoke(&token).await.is_ok(),
            None => true,
        })
    }

    async fn access(&self) -> Result<String, Failure> {
        if let Some(a) = self.access.lock().unwrap().as_ref()
            && a.until > Instant::now() + Duration::from_secs(60)
        {
            return Ok(a.token.clone());
        }
        let refresh = self.vault.get()?.ok_or(Failure::code("kindle_not_connected"))?;
        match self.provider.refresh(&refresh).await {
            Ok(fresh) => {
                let token = fresh.token.clone();
                *self.access.lock().unwrap() = Some(fresh);
                Ok(token)
            }
            Err(e) => {
                if e.code == "kindle_revoked" {
                    self.vault.delete()?; // useless from now on
                    *self.access.lock().unwrap() = None;
                }
                Err(e)
            }
        }
    }

    pub fn prepare(&self, request: Request) -> Result<Ticket, Failure> {
        if !["original", "translated", "converted", "partial", "optimized"].contains(&request.edition.as_str()) {
            return Err(Failure::code("kindle_internal"));
        }
        let book = book::inspect(&request.path)?;
        let status = self.status();
        let most = self.provider.limits();
        let encoded = book::encoded_size(&book, &status.sender, &status.destination);
        let limit = |name, limit, actual| Limit { name, limit, actual, ok: actual <= limit };
        let limits = vec![
            limit("attachment", most.attachment, book.size),
            limit("message", most.message, encoded),
            limit("amazon_mail", AMAZON_MAIL, encoded),
        ];
        let blocked = if !status.configured {
            Some("kindle_not_configured")
        } else if !status.connected {
            Some("kindle_not_connected")
        } else if status.destination.is_empty() {
            Some("kindle_addresses")
        } else if limits.iter().any(|l| !l.ok) {
            Some("kindle_too_large")
        } else {
            None
        };
        let (mut digest, mut key, mut previous) = (String::new(), String::new(), None);
        if blocked.is_none() {
            digest = book::digest(&std::fs::read(&book.path).map_err(|e| Failure::new("kindle_file_missing", e.kind()))?);
            key = book::digest(format!("{digest}\n{}\n{}", request.revision, status.destination.to_ascii_lowercase()).as_bytes());
            previous = self.attempts.lock().unwrap().iter().rev()
                .find(|a| a.key == key && a.state != Outcome::Failed).cloned();
        }
        let ticket = Ticket {
            id: uuid::Uuid::new_v4().simple().to_string(),
            path: book.path.clone(),
            file_name: book.name.clone(),
            format: book.format,
            size: book.size,
            modified: book.modified,
            edition: request.edition,
            sender: status.sender,
            destination: status.destination,
            provider: self.provider.id(),
            limits,
            web: limit("amazon_web", AMAZON_WEB, book.size),
            blocked: blocked.map(str::to_owned),
            previous,
            book,
            digest,
            key,
        };
        let mut tickets = self.tickets.lock().unwrap();
        if tickets.len() > 20 {
            tickets.clear();
        }
        tickets.insert(ticket.id.clone(), ticket.clone());
        Ok(ticket)
    }

    fn note(&self, attempt: Attempt) -> Result<(), Failure> {
        let mut all = self.attempts.lock().unwrap();
        match all.iter_mut().find(|a| a.id == attempt.id) {
            Some(known) => *known = attempt,
            None => all.push(attempt),
        }
        let extra = all.len().saturating_sub(KEEP_ATTEMPTS);
        all.drain(..extra);
        write_json(&self.dir.join("kindle-attempts.json"), &*all)
    }

    /// `again`: the person knows it was sent before, or may have been, and wants another copy.
    pub async fn send(&self, ticket: &str, again: bool) -> Result<Attempt, Failure> {
        // A ticket works once: a second click finds nothing to send.
        let ticket = self.tickets.lock().unwrap().remove(ticket).ok_or(Failure::code("kindle_ticket"))?;
        if let Some(code) = &ticket.blocked {
            return Err(Failure::code(code));
        }
        let _guard = Sending::start(self, &ticket.key)?;
        if !again {
            let known = self.attempts.lock().unwrap().iter().rev().find(|a| a.key == ticket.key && a.state != Outcome::Failed).map(|a| a.state);
            if let Some(state) = known {
                return Err(Failure::code(if state == Outcome::Accepted { "kindle_already_sent" } else { "kindle_uncertain" }));
            }
        }
        // The bytes that are checked are the bytes that travel.
        let data = tokio::fs::read(&ticket.path).await.map_err(|e| Failure::new("kindle_file_missing", e.kind()))?;
        if data.len() as u64 != ticket.size || book::digest(&data) != ticket.digest {
            return Err(Failure::code("kindle_file_changed"));
        }
        let Addresses { sender, destination } = self.addresses();
        if sender != ticket.sender || destination != ticket.destination {
            return Err(Failure::code("kindle_ticket"));
        }
        let mut token = self.access().await?;
        let message = book::mime(&ticket.book, &data, &sender, &destination);
        if message.len() as u64 > self.provider.limits().message {
            return Err(Failure::code("kindle_too_large"));
        }
        let mut attempt = Attempt {
            id: ticket.id,
            key: ticket.key,
            file_name: ticket.file_name,
            size: ticket.size,
            edition: ticket.edition,
            provider: self.provider.id().to_owned(),
            state: Outcome::Sending,
            code: None,
            at: now(),
        };
        self.note(attempt.clone())?; // written first, so a crash cannot hide a delivery
        let mut result = self.provider.send(&token, message.clone()).await;
        if result.as_ref().is_err_and(|e| e.failure.code == "kindle_unauthorized") {
            // Refused before being accepted, so trying once more with a new token cannot duplicate it.
            *self.access.lock().unwrap() = None;
            match self.access().await {
                Ok(fresh) => {
                    token = fresh;
                    result = self.provider.send(&token, message).await;
                }
                Err(e) => result = Err(gmail::SendFailure { failure: e, uncertain: false }),
            }
        }
        match result {
            Ok(_) => attempt.state = Outcome::Accepted,
            Err(e) => {
                attempt.state = if e.uncertain { Outcome::Uncertain } else { Outcome::Failed };
                attempt.code = Some(e.failure.code);
            }
        }
        attempt.at = now();
        let _ = self.note(attempt.clone()); // the answer matters more than the note
        Ok(attempt)
    }
}

/// Marks a delivery as in progress for as long as it lives.
struct Sending<'a>(&'a Kindle, String);

impl<'a> Sending<'a> {
    fn start(kindle: &'a Kindle, key: &str) -> Result<Self, Failure> {
        if !kindle.sending.lock().unwrap().insert(key.to_owned()) {
            return Err(Failure::code("kindle_already_sending"));
        }
        Ok(Self(kindle, key.to_owned()))
    }
}

impl Drop for Sending<'_> {
    fn drop(&mut self) {
        self.0.sending.lock().unwrap().remove(&self.1);
    }
}

// ---- commands ----------------------------------------------------------------------

type Shared<'a> = State<'a, Arc<Kindle>>;

/// The credential store may ask the person something, and hashing takes a while: not on the UI thread.
async fn blocking<T: Send + 'static>(work: impl FnOnce() -> T + Send + 'static) -> Result<T, Failure> {
    tauri::async_runtime::spawn_blocking(work).await.map_err(|e| Failure::new("kindle_internal", e))
}

#[tauri::command]
pub async fn kindle_status(kindle: Shared<'_>) -> Result<Status, Failure> {
    let kindle = kindle.inner().clone();
    blocking(move || kindle.status()).await
}

#[tauri::command]
pub async fn kindle_configure(kindle: Shared<'_>, destination: String) -> Result<Status, Failure> {
    let kindle = kindle.inner().clone();
    blocking(move || kindle.configure(&destination)).await?
}

#[tauri::command]
pub async fn kindle_connect(app: AppHandle, kindle: Shared<'_>) -> Result<Status, Failure> {
    let open = |url: &str| app.opener().open_url(url, None::<&str>).map_err(|e| e.to_string());
    kindle.connect(Duration::from_secs(300), open).await
}

#[tauri::command]
pub async fn kindle_cancel_connect(kindle: Shared<'_>) -> Result<(), Failure> {
    kindle.cancel_connect();
    Ok(())
}

#[tauri::command]
pub async fn kindle_disconnect(kindle: Shared<'_>) -> Result<bool, Failure> {
    kindle.disconnect().await
}

#[tauri::command]
pub async fn kindle_prepare(kindle: Shared<'_>, request: Request) -> Result<Ticket, Failure> {
    let kindle = kindle.inner().clone();
    blocking(move || kindle.prepare(request)).await?
}

#[tauri::command]
pub async fn kindle_send(kindle: Shared<'_>, ticket: String, again: bool) -> Result<Attempt, Failure> {
    // Detached from the window: closing the dialog must not cut a message in half.
    let kindle = kindle.inner().clone();
    tauri::async_runtime::spawn(async move { kindle.send(&ticket, again).await })
        .await
        .map_err(|e| Failure::new("kindle_internal", e))?
}

#[tauri::command]
pub async fn kindle_attempts(kindle: Shared<'_>) -> Result<Vec<Attempt>, Failure> {
    Ok(kindle.attempts.lock().unwrap().iter().rev().take(20).cloned().collect())
}
