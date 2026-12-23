//! Mail providers. Gmail is the first; another one only has to implement `MailProvider`.

use std::time::{Duration, Instant};

use base64::{Engine, engine::general_purpose::URL_SAFE_NO_PAD};
use futures_util::future::BoxFuture;
use serde_json::Value;
use url::{Url, form_urlencoded};

use super::Failure;

const SCOPE: &str = "https://www.googleapis.com/auth/gmail.send";
/// Which account was chosen, so nobody has to type it. It gives no access to the mailbox.
const WHO: &str = "openid email";

pub struct Access {
    pub token: String,
    pub until: Instant,
}

pub struct Grant {
    pub access: Access,
    pub refresh: String,
    /// The account that authorised. Empty if the provider did not say.
    pub email: String,
}

/// `uncertain`: the message may have been accepted even though we never heard so.
pub struct SendFailure {
    pub failure: Failure,
    pub uncertain: bool,
}

pub struct Limits {
    /// The attached file, as the provider documents it for a personal account.
    pub attachment: u64,
    /// The whole encoded message, as the endpoint enforces it.
    pub message: u64,
}

pub trait MailProvider: Send + Sync {
    fn id(&self) -> &'static str;
    fn configured(&self) -> bool;
    fn limits(&self) -> Limits;
    fn authorize_url(&self, redirect: &str, state: &str, challenge: &str, hint: &str) -> Result<Url, Failure>;
    fn exchange<'a>(&'a self, code: &'a str, verifier: &'a str, redirect: &'a str) -> BoxFuture<'a, Result<Grant, Failure>>;
    fn refresh<'a>(&'a self, token: &'a str) -> BoxFuture<'a, Result<Access, Failure>>;
    fn revoke<'a>(&'a self, token: &'a str) -> BoxFuture<'a, Result<(), Failure>>;
    fn send<'a>(&'a self, access: &'a str, message: Vec<u8>) -> BoxFuture<'a, Result<Option<String>, SendFailure>>;
}

pub struct Gmail {
    http: reqwest::Client,
    client_id: String,
    client_secret: String, // Google issues one to desktop clients; it identifies the app, it is not confidential
    accounts: String,
    oauth: String,
    api: String,
}

impl Gmail {
    pub fn new() -> Self {
        // Development builds may take test credentials from the environment; releases only what was built in.
        let setting = |name: &str, built: Option<&str>| {
            cfg!(debug_assertions).then(|| std::env::var(name).ok()).flatten().or(built.map(str::to_owned)).unwrap_or_default()
        };
        Self::with(
            setting("AIBOOK_GOOGLE_CLIENT_ID", option_env!("AIBOOK_GOOGLE_CLIENT_ID")),
            setting("AIBOOK_GOOGLE_CLIENT_SECRET", option_env!("AIBOOK_GOOGLE_CLIENT_SECRET")),
            ["https://accounts.google.com", "https://oauth2.googleapis.com", "https://gmail.googleapis.com"],
            Duration::from_secs(600),
            true,
        )
    }

    pub(super) fn with(client_id: String, client_secret: String, hosts: [&str; 3], limit: Duration, https_only: bool) -> Self {
        let http = reqwest::Client::builder()
            .https_only(https_only)
            .redirect(reqwest::redirect::Policy::none()) // a redirect must never carry the token elsewhere
            .retry(reqwest::retry::never()) // sending twice is worse than failing
            .connect_timeout(Duration::from_secs(20))
            .timeout(limit)
            .build()
            .expect("HTTP client");
        let [accounts, oauth, api] = hosts.map(str::to_owned);
        Self { http, client_id, client_secret, accounts, oauth, api }
    }

    fn form(&self, fields: &[(&str, &str)]) -> String {
        let mut form = form_urlencoded::Serializer::new(String::new());
        form.append_pair("client_id", &self.client_id);
        if !self.client_secret.is_empty() {
            form.append_pair("client_secret", &self.client_secret);
        }
        form.extend_pairs(fields).finish()
    }

    async fn token(&self, fields: &[(&str, &str)]) -> Result<Value, Failure> {
        let response = self
            .http
            .post(format!("{}/token", self.oauth))
            .header("content-type", "application/x-www-form-urlencoded")
            .timeout(Duration::from_secs(60))
            .body(self.form(fields))
            .send()
            .await
            .map_err(offline)?;
        let ok = response.status().is_success();
        let body: Value = serde_json::from_slice(&response.bytes().await.map_err(offline)?).unwrap_or_default();
        if ok {
            return Ok(body);
        }
        // Only the error code: descriptions may repeat what was sent.
        let error = body["error"].as_str().unwrap_or("unknown").to_owned();
        Err(Failure::new(if error == "invalid_grant" { "kindle_revoked" } else { "kindle_auth" }, error))
    }
}

fn offline(e: reqwest::Error) -> Failure {
    Failure::new("kindle_offline", e.without_url())
}

fn access(body: &Value) -> Result<Access, Failure> {
    let token = body["access_token"].as_str().filter(|t| !t.is_empty()).ok_or(Failure::code("kindle_auth"))?;
    let seconds = body["expires_in"].as_u64().unwrap_or(0).min(86_400);
    Ok(Access { token: token.to_owned(), until: Instant::now() + Duration::from_secs(seconds) })
}

/// The token comes straight from Google over TLS, so its signature adds nothing here (OpenID Connect Core, 3.1.3.7).
fn email(body: &Value) -> Option<String> {
    let claims = URL_SAFE_NO_PAD.decode(body["id_token"].as_str()?.split('.').nth(1)?).ok()?;
    let claims: Value = serde_json::from_slice(&claims).ok()?;
    claims["email_verified"].as_bool().filter(|ok| *ok)?;
    claims["email"].as_str().map(str::to_owned)
}

impl MailProvider for Gmail {
    fn id(&self) -> &'static str {
        "gmail"
    }

    fn configured(&self) -> bool {
        !self.client_id.is_empty()
    }

    fn limits(&self) -> Limits {
        // support.google.com/mail/answer/6584 and the `mediaUpload.maxSize` of the Gmail discovery document.
        Limits { attachment: 25 * 1024 * 1024, message: 36_700_160 }
    }

    fn authorize_url(&self, redirect: &str, state: &str, challenge: &str, hint: &str) -> Result<Url, Failure> {
        let scope = format!("{WHO} {SCOPE}");
        let mut url = Url::parse_with_params(&format!("{}/o/oauth2/v2/auth", self.accounts), [
            ("client_id", self.client_id.as_str()),
            ("redirect_uri", redirect),
            ("response_type", "code"),
            ("scope", scope.as_str()),
            ("code_challenge", challenge),
            ("code_challenge_method", "S256"),
            ("state", state),
        ])
        .map_err(|e| Failure::new("kindle_internal", e))?;
        if !hint.is_empty() {
            url.query_pairs_mut().append_pair("login_hint", hint);
        }
        Ok(url)
    }

    fn exchange<'a>(&'a self, code: &'a str, verifier: &'a str, redirect: &'a str) -> BoxFuture<'a, Result<Grant, Failure>> {
        Box::pin(async move {
            let body = self
                .token(&[("grant_type", "authorization_code"), ("code", code), ("code_verifier", verifier), ("redirect_uri", redirect)])
                .await?;
            // Google lets people untick permissions.
            if !body["scope"].as_str().unwrap_or_default().split(' ').any(|s| s == SCOPE) {
                return Err(Failure::code("kindle_scope"));
            }
            let refresh = body["refresh_token"].as_str().filter(|t| !t.is_empty()).ok_or(Failure::code("kindle_auth"))?;
            Ok(Grant { access: access(&body)?, refresh: refresh.to_owned(), email: email(&body).unwrap_or_default() })
        })
    }

    fn refresh<'a>(&'a self, token: &'a str) -> BoxFuture<'a, Result<Access, Failure>> {
        Box::pin(async move { access(&self.token(&[("grant_type", "refresh_token"), ("refresh_token", token)]).await?) })
    }

    fn revoke<'a>(&'a self, token: &'a str) -> BoxFuture<'a, Result<(), Failure>> {
        Box::pin(async move {
            let body = form_urlencoded::Serializer::new(String::new()).append_pair("token", token).finish();
            let response = self
                .http
                .post(format!("{}/revoke", self.oauth))
                .header("content-type", "application/x-www-form-urlencoded")
                .timeout(Duration::from_secs(30))
                .body(body)
                .send()
                .await
                .map_err(offline)?;
            // 400: the token was no longer valid, which is what we wanted.
            if response.status().is_success() || response.status() == 400 { Ok(()) } else { Err(Failure::code("kindle_revoke")) }
        })
    }

    fn send<'a>(&'a self, access: &'a str, message: Vec<u8>) -> BoxFuture<'a, Result<Option<String>, SendFailure>> {
        Box::pin(async move {
            let response = self
                .http
                .post(format!("{}/upload/gmail/v1/users/me/messages/send?uploadType=media", self.api))
                .bearer_auth(access)
                .header("content-type", "message/rfc822")
                .body(message)
                .send()
                .await
                .map_err(|e| SendFailure { uncertain: !e.is_connect(), failure: offline(e) })?;
            let status = response.status();
            let body: Value = match response.bytes().await {
                Ok(bytes) => serde_json::from_slice(&bytes).unwrap_or_default(),
                Err(_) => Value::Null, // the status line already told us what happened
            };
            if status.is_success() {
                return Ok(body["id"].as_str().map(str::to_owned));
            }
            let reason = body["error"]["errors"][0]["reason"].as_str().or(body["error"]["status"].as_str()).unwrap_or_default();
            let text = body["error"]["message"].as_str().unwrap_or_default().to_ascii_lowercase();
            let code = match status.as_u16() {
                401 => "kindle_unauthorized",
                413 => "kindle_too_large",
                429 => "kindle_rate",
                403 if reason.to_ascii_lowercase().contains("limit") => "kindle_rate",
                403 => "kindle_scope",
                400 if text.contains("too large") || text.contains("size") => "kindle_too_large",
                400..=499 => "kindle_rejected",
                _ => "kindle_provider",
            };
            let detail = format!("HTTP {} {}", status.as_u16(), reason.chars().take(60).collect::<String>());
            Err(SendFailure { failure: Failure::new(code, detail), uncertain: !status.is_client_error() })
        })
    }
}
