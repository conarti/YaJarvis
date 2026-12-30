use crate::{plugins::Host, settings::Store};
use base64::{Engine as _, engine::general_purpose::STANDARD as B64};
use serde_json::{Value, json};
use std::{
    net::IpAddr,
    sync::{Arc, LazyLock, Mutex},
    time::Duration,
};
use tokio::sync::watch;

pub mod recipients;
use std::{collections::HashMap, path::PathBuf, time::Instant};
struct RecipientTicket {
    chat: String,
    directory: PathBuf,
    created: Instant,
}
static RECIPIENT_TICKETS: LazyLock<Mutex<HashMap<String, RecipientTicket>>> =
    LazyLock::new(|| Mutex::new(HashMap::new()));
tokio::task_local! {pub(crate) static ORIGIN_CHAT: Option<String>;}
pub fn recipients(host: &Host) -> recipients::Recipients {
    recipients::Recipients::parse(
        host.settings("telegram")
            .get("allowed_users")
            .and_then(Value::as_str)
            .unwrap_or(""),
    )
}
fn last_chat(host: &Host) -> Option<String> {
    let raw = std::fs::read(host.data_dir.join("plugins-data/telegram.json")).ok()?;
    let v: Value = serde_json::from_slice(&raw).ok()?;
    v["last_chat_id"]
        .as_str()
        .filter(|s| !s.is_empty())
        .map(str::to_owned)
}
pub fn origin_chat(host: &Host) -> Option<String> {
    let id = last_chat(host)?;
    let r = recipients(host);
    (r.ids.is_empty() || r.ids.contains(&id)).then_some(id)
}
pub fn issue_ticket(host: &Host, chat: String) -> String {
    let token = crate::settings::rand_hex(32);
    let mut tickets = RECIPIENT_TICKETS.lock().unwrap();
    tickets.retain(|_, t| t.created.elapsed() < Duration::from_secs(60));
    tickets.insert(
        token.clone(),
        RecipientTicket {
            chat,
            directory: host.data_dir.clone(),
            created: Instant::now(),
        },
    );
    token
}
pub fn target_for_call(host: &Host, args: &Value) -> Result<String, String> {
    if let Some(ticket) = args["__jarvis_recipient"].as_str() {
        let t = RECIPIENT_TICKETS
            .lock()
            .unwrap()
            .remove(ticket)
            .ok_or("Получатель не подтверждён")?;
        let allowed = recipients(host);
        if t.directory != host.data_dir
            || t.created.elapsed() > Duration::from_secs(60)
            || (!allowed.ids.is_empty() && !allowed.ids.contains(&t.chat))
        {
            return Err("Получатель не подтверждён".into());
        }
        return Ok(t.chat);
    }
    let allowed = recipients(host);
    if crate::updates::stable::enabled(&host.data_dir) && allowed.ids.is_empty() {
        return Err("Настройте разрешённых получателей Telegram".into());
    }
    if allowed.ids.len() == 1 {
        if args["chat_id"]
            .as_str()
            .is_some_and(|id| id != allowed.ids[0])
        {
            return Err("Получатель не подтверждён".into());
        }
        return Ok(allowed.ids[0].clone());
    }
    if allowed.ids.is_empty() {
        return last_chat(host).ok_or_else(|| "Настройте получателя Telegram".into());
    }
    Err("Кому отправить?".into())
}
pub fn sanitize_result(host: &Host, mut text: String) -> String {
    if let Some(token) = host
        .settings("telegram")
        .get("bot_token")
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty())
    {
        text = text.replace(token, "[скрыто]");
    }
    let mut ids = recipients(host).ids;
    if let Some(last) = last_chat(host) {
        ids.push(last);
    }
    for id in ids {
        if id.len() > 2 {
            text = text.replace(&id, "[скрыто]");
        }
    }
    text
}
pub fn messaging_tool(name: &str) -> bool {
    name.ends_with("telegram_send")
        || name.ends_with("telegram_remind")
        || matches!(name, "telegram_send_image" | "telegram_send_pc_capture")
}
pub fn safe_definition(def: Value) -> Value {
    safe_definition_for(None, def)
}
pub fn safe_definition_for(host: Option<&Host>, mut def: Value) -> Value {
    if def["name"].as_str().is_some_and(messaging_tool) {
        let multi = host.is_some_and(|h| recipients(h).ids.len() > 1);
        if let Some(p) = def["parameters"]["properties"].as_object_mut() {
            p.remove("chat_id");
            if multi {
                p.insert(
                    "recipient".into(),
                    json!({
                        "type": "string",
                        "description": "Имя адресата, прямо названное пользователем. Если имя не названо, спроси кому отправить. Числовые ID не принимаются."
                    }),
                );
            } else {
                p.remove("recipient");
            }
        }
        if let Some(r) = def["parameters"]["required"].as_array_mut() {
            r.retain(|v| v != "chat_id" && (multi || v != "recipient"));
        }
        if multi {
            const SUFFIX: &str = " Доступно несколько получателей: передай recipient с названным именем, а если адресат не назван - спроси, кому отправить.";
            let base = def["description"].as_str().unwrap_or("").trim();
            if !base.contains("Доступно несколько получателей") {
                def["description"] = json!(format!("{base}{SUFFIX}"));
            }
        }
    }
    def
}

static ACTIVE_UPLOAD: LazyLock<Mutex<Option<watch::Receiver<Option<Result<(), String>>>>>> =
    LazyLock::new(|| Mutex::new(None));

const IMAGE_MODELS: &[&str] = &[
    "gemini-3.1-flash-image-preview",
    "gemini-3.1-flash-image",
    "gemini-2.5-flash-image",
];

struct Multipart {
    boundary: String,
    body: Vec<u8>,
}

impl Multipart {
    fn new() -> Self {
        Self {
            boundary: format!("jarvistg{}", crate::settings::rand_hex(12)),
            body: Vec::new(),
        }
    }

    fn field(mut self, name: &str, value: &str) -> Self {
        self.body.extend_from_slice(b"--");
        self.body.extend_from_slice(self.boundary.as_bytes());
        self.body.extend_from_slice(
            format!("\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n").as_bytes(),
        );
        self.body.extend_from_slice(value.as_bytes());
        self.body.extend_from_slice(b"\r\n");
        self
    }

    fn file(mut self, field: &str, filename: &str, mime: &str, data: &[u8]) -> Self {
        self.body.extend_from_slice(b"--");
        self.body.extend_from_slice(self.boundary.as_bytes());
        self.body.extend_from_slice(
            format!(
                "\r\nContent-Disposition: form-data; name=\"{field}\"; filename=\"{filename}\"\r\nContent-Type: {mime}\r\n\r\n"
            )
            .as_bytes(),
        );
        self.body.extend_from_slice(data);
        self.body.extend_from_slice(b"\r\n");
        self
    }

    fn finish(mut self) -> (String, Vec<u8>) {
        self.body.extend_from_slice(b"--");
        self.body.extend_from_slice(self.boundary.as_bytes());
        self.body.extend_from_slice(b"--\r\n");
        (
            format!("multipart/form-data; boundary={}", self.boundary),
            self.body,
        )
    }
}

fn tg_credentials(host: &Host, args: &Value) -> Result<(String, String), String> {
    let cfg = host.settings("telegram");
    let token = cfg
        .get("bot_token")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .ok_or("Не настроен Telegram")?
        .to_owned();
    Ok((token, target_for_call(host, args)?))
}

fn pc_credentials(host: &Host) -> Result<(String, u16, String), String> {
    let cfg = host.settings("pc-control");
    let pc_token = cfg
        .get("token")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .ok_or("Плагин управления ПК не настроен.")?
        .to_owned();
    let pc_host = cfg
        .get("host")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .unwrap_or("192.168.0.56")
        .to_owned();
    let pc_port = cfg
        .get("port")
        .and_then(Value::as_u64)
        .filter(|&p| (1..=65535).contains(&p))
        .unwrap_or(8765) as u16;
    Ok((pc_host, pc_port, pc_token))
}

pub fn is_configured(host: &Host) -> bool {
    host.settings("telegram")
        .get("bot_token")
        .and_then(Value::as_str)
        .is_some_and(|s| !s.trim().is_empty())
}

pub fn pc_configured(host: &Host) -> bool {
    is_configured(host) && pc_credentials(host).is_ok()
}

fn lan_client(timeout_secs: u64) -> Result<reqwest::Client, String> {
    reqwest::Client::builder()
        .no_proxy()
        .connect_timeout(Duration::from_secs(4))
        .timeout(Duration::from_secs(timeout_secs))
        .build()
        .map_err(|e| e.to_string())
}

fn net_client(host: &Host, timeout_secs: u64) -> Result<reqwest::Client, String> {
    let route = (host.hooks.network)("telegram");
    if let Some(err) = route["error"].as_str().filter(|s| !s.is_empty()) {
        return Err(err.to_owned());
    }
    let mut builder = reqwest::Client::builder()
        .no_proxy()
        .connect_timeout(Duration::from_secs(8))
        .timeout(Duration::from_secs(timeout_secs));
    if let Some(socks) = route["socks"].as_str() {
        let user = route["user"].as_str().unwrap_or("");
        let pass = route["pass"].as_str().unwrap_or("");
        let proxy = reqwest::Proxy::all(format!("socks5h://{socks}"))
            .map_err(|e| e.to_string())?
            .basic_auth(user, pass);
        builder = builder.proxy(proxy);
    }
    builder.build().map_err(|e| e.to_string())
}

fn is_public_url(raw: &str) -> Result<reqwest::Url, String> {
    let url = reqwest::Url::parse(raw).map_err(|_| "Некорректный URL изображения.".to_owned())?;
    if !matches!(url.scheme(), "http" | "https") {
        return Err("Поддерживаются только http и https ссылки.".into());
    }
    let host = url.host_str().ok_or("В ссылке отсутствует хост.")?;
    if host.eq_ignore_ascii_case("localhost") || host.ends_with(".local") {
        return Err("Локальные адреса в image_url запрещены.".into());
    }
    if let Ok(ip) = host.trim_matches(['[', ']']).parse::<IpAddr>() {
        let blocked = match ip {
            IpAddr::V4(v4) => {
                v4.is_private() || v4.is_loopback() || v4.is_link_local() || v4.is_unspecified()
            }
            IpAddr::V6(v6) => {
                v6.is_loopback()
                    || v6.is_unspecified()
                    || v6.is_unique_local()
                    || v6.is_unicast_link_local()
            }
        };
        if blocked {
            return Err("Локальные IP-адреса в image_url запрещены.".into());
        }
    }
    Ok(url)
}

async fn tg_upload(
    client: &reqwest::Client,
    bot_token: &str,
    method: &str,
    fields: &[(&str, &str)],
    file_field: &str,
    filename: &str,
    mime: &str,
    bytes: &[u8],
) -> Result<(), String> {
    let mut mp = Multipart::new();
    for &(k, v) in fields {
        if !v.is_empty() {
            mp = mp.field(k, v);
        }
    }
    let (content_type, body) = mp.file(file_field, filename, mime, bytes).finish();
    let url = format!("https://api.telegram.org/bot{bot_token}/{method}");
    let resp = client
        .post(&url)
        .header("Content-Type", content_type)
        .body(body)
        .send()
        .await
        .map_err(|_| "Не удалось подключиться к Telegram API.".to_owned())?;
    let val: Value = resp
        .json()
        .await
        .map_err(|_| "Некорректный ответ от Telegram API.".to_owned())?;
    if val["ok"].as_bool() != Some(true) {
        let desc = val["description"].as_str().unwrap_or("ошибка Telegram API");
        return Err(format!("Telegram отклонил отправку: {desc}"));
    }
    Ok(())
}

async fn tg_notify_error(client: &reqwest::Client, bot_token: &str, chat_id: &str, text: &str) {
    let url = format!("https://api.telegram.org/bot{bot_token}/sendMessage");
    let _ = client
        .post(&url)
        .json(&json!({"chat_id": chat_id, "text": text}))
        .send()
        .await;
}

async fn download_public_image(
    client: &reqwest::Client,
    raw_url: &str,
) -> Result<(Vec<u8>, String, String), String> {
    let url = is_public_url(raw_url)?;
    let resp = client
        .get(url)
        .header("User-Agent", "Mozilla/5.0 (compatible; YaJarvis/1.0)")
        .send()
        .await
        .map_err(|_| "Не удалось скачать изображение по ссылке.".to_owned())?;
    if !resp.status().is_success() {
        return Err(format!(
            "Сервер изображения вернул HTTP {}.",
            resp.status().as_u16()
        ));
    }
    let ct = resp
        .headers()
        .get(reqwest::header::CONTENT_TYPE)
        .and_then(|v| v.to_str().ok())
        .unwrap_or("image/jpeg")
        .split(';')
        .next()
        .unwrap_or("image/jpeg")
        .trim()
        .to_ascii_lowercase();
    if !ct.starts_with("image/") {
        return Err(format!("По ссылке не изображение ({ct})."));
    }
    let bytes = resp
        .bytes()
        .await
        .map_err(|_| "Ошибка чтения байтов изображения.".to_owned())?;
    if bytes.is_empty() || bytes.len() > 20 * 1024 * 1024 {
        return Err("Размер изображения пуст или превышает 20 МБ.".into());
    }
    let (ext, mime) = match ct.as_str() {
        "image/png" => ("png", "image/png"),
        "image/webp" => ("webp", "image/webp"),
        "image/gif" => ("gif", "image/gif"),
        _ => ("jpg", "image/jpeg"),
    };
    Ok((bytes.to_vec(), format!("image.{ext}"), mime.to_owned()))
}

async fn generate_image_bytes(
    host: &Host,
    store: &Store,
    prompt: &str,
) -> Result<(Vec<u8>, String, String), String> {
    let keys = store.with(|s| crate::gemini_pool::effective_keys(&s.gemini_keys, &s.gemini_key));
    let key = keys
        .first()
        .filter(|k| !k.trim().is_empty())
        .ok_or("Не подключён ключ генерации изображений в настройках колонки.")?;
    let provider = host.provider("gemini")?;
    let body = json!({
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {"responseModalities": ["TEXT", "IMAGE"]}
    });
    let mut last_err = String::from("Модель не вернула изображение.");
    for &model in IMAGE_MODELS {
        let res = provider
            .request(
                "gemini",
                json!({"op": "text", "key": key, "model": model, "body": body}),
                Duration::from_secs(38),
            )
            .await;
        match res {
            Ok(val) => {
                if let Some(parts) = val["candidates"][0]["content"]["parts"].as_array() {
                    for part in parts {
                        let inline = part.get("inlineData").or_else(|| part.get("inline_data"));
                        if let Some(b64) = inline.and_then(|i| i["data"].as_str()) {
                            let mime = inline
                                .and_then(|i| i.get("mimeType").or_else(|| i.get("mime_type")))
                                .and_then(Value::as_str)
                                .unwrap_or("image/png");
                            if let Ok(raw) = B64.decode(b64)
                                && !raw.is_empty()
                            {
                                let ext = if mime.contains("jpeg") { "jpg" } else { "png" };
                                return Ok((raw, format!("generated.{ext}"), mime.to_owned()));
                            }
                        }
                    }
                }
            }
            Err(e) => {
                last_err = e;
            }
        }
    }
    Err(format!(
        "Не удалось сгенерировать изображение: {}",
        crate::plugins::clip(&last_err, 140)
    ))
}

pub async fn send_image(host: &Arc<Host>, store: &Store, args: &Value) -> String {
    let (bot_token, chat_id) = match tg_credentials(host, args) {
        Ok(v) => v,
        Err(e) => return e,
    };
    let image_url = args
        .get("image_url")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim();
    let prompt = args
        .get("prompt")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim();
    let caption = args
        .get("caption")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim();
    let caption_clipped: String = caption.chars().take(900).collect();

    if image_url.is_empty() && prompt.is_empty() {
        return "Укажи image_url (прямую ссылку на картинку) или prompt (описание для генерации изображения).".into();
    }
    let client = match net_client(host, 35) {
        Ok(c) => c,
        Err(e) => return format!("Ошибка сети: {e}"),
    };

    if !image_url.is_empty() {
        match download_public_image(&client, image_url).await {
            Ok((bytes, filename, mime)) => {
                let (method, field) = if mime == "image/gif" {
                    ("sendAnimation", "animation")
                } else {
                    ("sendPhoto", "photo")
                };
                match tg_upload(
                    &client,
                    &bot_token,
                    method,
                    &[("chat_id", &chat_id), ("caption", &caption_clipped)],
                    field,
                    &filename,
                    &mime,
                    &bytes,
                )
                .await
                {
                    Ok(()) => return "Картинка отправлена в Telegram.".into(),
                    Err(e) => return e,
                }
            }
            Err(dl_err) => {
                if is_public_url(image_url).is_ok() {
                    let url = format!("https://api.telegram.org/bot{bot_token}/sendPhoto");
                    let mut payload = json!({"chat_id": chat_id, "photo": image_url});
                    if !caption_clipped.is_empty() {
                        payload["caption"] = Value::String(caption_clipped);
                    }
                    if let Ok(resp) = client.post(&url).json(&payload).send().await
                        && let Ok(val) = resp.json::<Value>().await
                        && val["ok"].as_bool() == Some(true)
                    {
                        return "Картинка по ссылке отправлена в Telegram.".into();
                    }
                }
                return dl_err;
            }
        }
    }

    match generate_image_bytes(host, store, prompt).await {
        Ok((bytes, filename, mime)) => match tg_upload(
            &client,
            &bot_token,
            "sendPhoto",
            &[("chat_id", &chat_id), ("caption", &caption_clipped)],
            "photo",
            &filename,
            &mime,
            &bytes,
        )
        .await
        {
            Ok(()) => "Изображение сгенерировано и отправлено в Telegram.".into(),
            Err(e) => e,
        },
        Err(e) => e,
    }
}

async fn run_screencast_upload(
    host: Arc<Host>,
    pc_host: String,
    pc_port: u16,
    pc_token: String,
    bot_token: String,
    chat_id: String,
    duration_sec: u64,
    caption: String,
) -> Result<(), String> {
    let lan = lan_client(duration_sec + 40)?;
    let url = format!("http://{pc_host}:{pc_port}/screencast");
    let resp = lan
        .post(&url)
        .bearer_auth(&pc_token)
        .json(&json!({"duration_sec": duration_sec, "fps": 15}))
        .send()
        .await
        .map_err(|_| "Связь с компьютером прервалась во время записи скринкаста.".to_owned())?;
    if !resp.status().is_success() {
        let status = resp.status().as_u16();
        let msg = resp
            .json::<Value>()
            .await
            .ok()
            .and_then(|v| v["error"].as_str().map(str::to_owned))
            .unwrap_or_else(|| format!("ПК вернул HTTP {}", status));
        return Err(msg);
    }
    let width = resp
        .headers()
        .get("X-Video-Width")
        .and_then(|v| v.to_str().ok())
        .unwrap_or("1920")
        .to_owned();
    let height = resp
        .headers()
        .get("X-Video-Height")
        .and_then(|v| v.to_str().ok())
        .unwrap_or("1080")
        .to_owned();
    let dur_hdr = resp
        .headers()
        .get("X-Video-Duration")
        .and_then(|v| v.to_str().ok())
        .unwrap_or("10")
        .to_owned();
    let video_bytes = resp
        .bytes()
        .await
        .map_err(|_| "Не удалось прочитать видеопоток с ПК.".to_owned())?;
    if video_bytes.is_empty() {
        return Err("ПК вернул пустой видеофайл.".into());
    }
    let tg_client = net_client(&host, 90)?;
    tg_upload(
        &tg_client,
        &bot_token,
        "sendVideo",
        &[
            ("chat_id", &chat_id),
            ("caption", &caption),
            ("supports_streaming", "true"),
            ("width", &width),
            ("height", &height),
            ("duration", &dur_hdr),
        ],
        "video",
        "pc-screencast.mp4",
        "video/mp4",
        &video_bytes,
    )
    .await
}

pub async fn send_pc_capture(host: &Arc<Host>, args: &Value) -> String {
    let (bot_token, chat_id) = match tg_credentials(host, args) {
        Ok(v) => v,
        Err(e) => return e,
    };
    let (pc_host, pc_port, pc_token) = match pc_credentials(host) {
        Ok(v) => v,
        Err(e) => return e,
    };
    let mode = args
        .get("mode")
        .and_then(Value::as_str)
        .unwrap_or("screenshot");
    let scope = if args.get("scope").and_then(Value::as_str) == Some("window") {
        "window"
    } else {
        "monitor"
    };
    let original_quality = args
        .get("original_quality")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let caption: String = args
        .get("caption")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .chars()
        .take(900)
        .collect();

    if mode == "stop_screencast" {
        let lan = match lan_client(15) {
            Ok(c) => c,
            Err(e) => return e,
        };
        let stop_url = format!("http://{pc_host}:{pc_port}/screencast/stop");
        let resp = match lan
            .post(&stop_url)
            .bearer_auth(&pc_token)
            .json(&json!({"tail_delay_sec": 0.8}))
            .send()
            .await
        {
            Ok(r) => r,
            Err(_) => return "Компьютер недоступен по локальной сети.".into(),
        };
        let val = resp.json::<Value>().await.unwrap_or_else(|_| json!({}));
        let rx_opt = ACTIVE_UPLOAD.lock().unwrap().clone();
        if let Some(mut rx) = rx_opt {
            let wait_res = tokio::time::timeout(Duration::from_secs(30), async {
                loop {
                    if let Some(done) = rx.borrow().clone() {
                        return done;
                    }
                    if rx.changed().await.is_err() {
                        return rx.borrow().clone().unwrap_or(Ok(()));
                    }
                }
            })
            .await;
            if let Ok(outcome) = wait_res {
                return match outcome {
                    Ok(()) => {
                        "Запись скринкаста завершена, готовое видео отправлено в Telegram.".into()
                    }
                    Err(e) => e,
                };
            }
        }
        if let Some(msg) = val.get("result").and_then(Value::as_str) {
            return msg.to_owned();
        }
        return "Запись скринкаста остановлена, видео отправляется в Telegram.".into();
    }

    if mode == "screencast" {
        let max_dur = crate::settings::runtime_screencast_max_s();
        let duration_sec = args
            .get("duration_sec")
            .and_then(Value::as_u64)
            .unwrap_or(30)
            .clamp(2, max_dur);
        let lan = match lan_client(5) {
            Ok(c) => c,
            Err(e) => return e,
        };
        let health_url = format!("http://{pc_host}:{pc_port}/health");
        let health_val = match lan.get(&health_url).bearer_auth(&pc_token).send().await {
            Ok(r) if r.status().is_success() => r.json::<Value>().await.ok(),
            _ => None,
        };
        let Some(health_val) = health_val else {
            return "Компьютер сейчас недоступен по локальной сети. Проверь, включён ли ПК.".into();
        };
        if health_val.get("recording").and_then(Value::as_bool) == Some(true) {
            return "Запись скринкаста уже идёт в фоне. Можешь сразу выполнять действия на ПК или вызвать telegram_send_pc_capture с mode=\"stop_screencast\", чтобы завершить запись и отправить видео.".into();
        }
        let (tx, rx) = watch::channel::<Option<Result<(), String>>>(None);
        *ACTIVE_UPLOAD.lock().unwrap() = Some(rx);
        let host_bg = host.clone();
        tokio::spawn(async move {
            let outcome = run_screencast_upload(
                host_bg.clone(),
                pc_host,
                pc_port,
                pc_token.clone(),
                bot_token.clone(),
                chat_id.clone(),
                duration_sec,
                caption,
            )
            .await;
            match &outcome {
                Err(err) => {
                    log::warn!("скринкаст ПК -> Telegram: {err}");
                    if let Ok(tg_client) = net_client(&host_bg, 15) {
                        tg_notify_error(
                            &tg_client,
                            &bot_token,
                            &chat_id,
                            &format!("Не удалось записать или отправить скринкаст: {err}"),
                        )
                        .await;
                    }
                }
                Ok(()) => {
                    log::info!("скринкаст ПК (лимит {duration_sec} с) отправлен в Telegram");
                }
            }
            let _ = tx.send(Some(outcome));
        });
        tokio::time::sleep(Duration::from_millis(450)).await;
        return format!(
            "Запись скринкаста запущена в фоне (до {duration_sec} сек.). Если нужно показать действия на ПК, выполняй их прямо сейчас через quick_pc_action / pc_ui_action - экран уже пишется. Когда закончишь действия, вызови telegram_send_pc_capture с mode=\"stop_screencast\", чтобы сразу завершить запись и отправить ролик в Telegram (либо не вызывай stop_screencast, и запись сама завершится через {duration_sec} сек.)."
        );
    }

    let lan = match lan_client(12) {
        Ok(c) => c,
        Err(e) => return e,
    };
    let fmt = if original_quality { "png" } else { "jpeg" };
    let cap_url = format!("http://{pc_host}:{pc_port}/capture_raw");
    let resp = match lan
        .post(&cap_url)
        .bearer_auth(&pc_token)
        .json(&json!({"scope": scope, "format": fmt}))
        .send()
        .await
    {
        Ok(r) => r,
        Err(_) => return "Компьютер недоступен по локальной сети. Проверь, включён ли ПК.".into(),
    };
    if !resp.status().is_success() {
        let status = resp.status().as_u16();
        let msg = resp
            .json::<Value>()
            .await
            .ok()
            .and_then(|v| v["error"].as_str().map(str::to_owned))
            .unwrap_or_else(|| format!("Сервис ПК вернул HTTP {}", status));
        return msg;
    }
    let img_bytes = match resp.bytes().await {
        Ok(b) if !b.is_empty() => b,
        _ => return "Не удалось получить изображение экрана с ПК.".into(),
    };
    let tg_client = match net_client(host, 40) {
        Ok(c) => c,
        Err(e) => return format!("Ошибка сети: {e}"),
    };
    let (method, field, filename, mime) = if original_quality {
        ("sendDocument", "document", "pc-screen.png", "image/png")
    } else {
        ("sendPhoto", "photo", "pc-screen.jpg", "image/jpeg")
    };
    match tg_upload(
        &tg_client,
        &bot_token,
        method,
        &[("chat_id", &chat_id), ("caption", &caption)],
        field,
        filename,
        mime,
        &img_bytes,
    )
    .await
    {
        Ok(()) => "Скриншот экрана ПК отправлен в Telegram.".into(),
        Err(e) => e,
    }
}
