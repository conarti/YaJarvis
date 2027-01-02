//! Opt-in signed family releases. Signature covers decoded payload bytes verbatim.
use super::Updater;
use base64::{Engine, engine::general_purpose::STANDARD};
use jarvis_station::{Pending, family};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::{
    collections::{BTreeMap, BTreeSet},
    path::Path,
    time::Duration,
};
pub const CANDIDATE: &str = "family-stable-candidate.json";
pub const MANIFEST: &str = "family-stable-manifest.json";
const RELEASES_API: &str = "https://api.github.com/repos/conarti/YaJarvis/releases?per_page=30";
const RELEASE_PREFIX: &str = "https://github.com/conarti/YaJarvis/releases/download/";
#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Config {
    pub schema_version: u32,
    pub manifest_url: String,
    pub public_key: String,
    pub model: String,
}
#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Envelope {
    pub payload: String,
    pub signature: String,
}
#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Artifact {
    pub url: String,
    pub sha256: String,
    pub bytes: u64,
}
#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Plugin {
    pub id: String,
    pub version: String,
    pub repo: String,
    pub url: String,
    pub sha256: String,
    pub bytes: u64,
}
impl Plugin {
    fn artifact(&self) -> Artifact {
        Artifact {
            url: self.url.clone(),
            sha256: self.sha256.clone(),
            bytes: self.bytes,
        }
    }
}
#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Retained {
    pub id: String,
    pub version: String,
    #[serde(deserialize_with = "unique_files")]
    pub files: BTreeMap<String, String>,
}
fn unique_files<'de, D: serde::Deserializer<'de>>(
    d: D,
) -> Result<BTreeMap<String, String>, D::Error> {
    struct Files;
    impl<'de> serde::de::Visitor<'de> for Files {
        type Value = BTreeMap<String, String>;
        fn expecting(&self, f: &mut std::fmt::Formatter) -> std::fmt::Result {
            f.write_str("unique pinned files")
        }
        fn visit_map<A: serde::de::MapAccess<'de>>(
            self,
            mut access: A,
        ) -> Result<Self::Value, A::Error> {
            let mut files = BTreeMap::new();
            while let Some((name, hash)) = access.next_entry::<String, String>()? {
                if files.insert(name, hash).is_some() {
                    return Err(serde::de::Error::custom("duplicate pinned file"));
                }
            }
            Ok(files)
        }
    }
    d.deserialize_map(Files)
}
#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Manifest {
    pub schema_version: u32,
    pub release_id: u64,
    pub approved: bool,
    pub version: String,
    pub models: Vec<String>,
    pub arch: String,
    pub modules: Vec<String>,
    pub core: Artifact,
    pub plugins: Vec<Plugin>,
    #[serde(default)]
    pub retained: Vec<Retained>,
    #[serde(default)]
    pub notes: String,
}
fn err() -> String {
    "Некорректный подписанный выпуск Stable".into()
}
pub fn enabled(dir: &Path) -> bool {
    dir.join(family::CONFIG).exists()
}
pub fn config(dir: &Path) -> Result<Config, String> {
    let raw =
        std::fs::read(dir.join(family::CONFIG)).map_err(|_| "Конфигурация Stable недоступна")?;
    if raw.len() > 16 * 1024 {
        return Err(err());
    }
    let c: Config = serde_json::from_slice(&raw).map_err(|_| err())?;
    if !valid_config(&c) {
        return Err(err());
    }
    Ok(c)
}
fn valid_config(c: &Config) -> bool {
    c.schema_version == 1
        && c.model == "midi"
        && c.manifest_url == RELEASES_API
        && STANDARD.decode(&c.public_key).is_ok_and(|b| b.len() == 32)
}
fn https(s: &str) -> bool {
    reqwest::Url::parse(s).is_ok_and(|u| {
        u.scheme() == "https"
            && u.host_str().is_some()
            && u.username().is_empty()
            && u.password().is_none()
            && u.fragment().is_none()
            && u.port_or_known_default() == Some(443)
    })
}
fn asset_url(release_id: u64, name: &str) -> String {
    format!("{RELEASE_PREFIX}neon-family-{release_id}/{name}")
}
fn valid_hash(hash: &str) -> bool {
    hash.len() == 64
        && hash
            .bytes()
            .all(|c| c.is_ascii_digit() || (b'a'..=b'f').contains(&c))
}
fn valid_artifact(a: &Artifact, release_id: u64, name: &str, max: u64) -> bool {
    a.url == asset_url(release_id, name) && a.bytes > 0 && a.bytes <= max && valid_hash(&a.sha256)
}
fn allowed_id(id: &str) -> bool {
    crate::plugins::valid_id(id)
        && !matches!(id, "pc-control" | "wake-pc" | "pc-screen" | "web-browser")
}
fn valid_retained(pin: &Retained) -> bool {
    !pin.version.is_empty()
        && pin.version.len() <= 64
        && pin.files.contains_key("plugin.json")
        && ["main.lua", "plugin", "yandex-maps"]
            .iter()
            .any(|name| pin.files.contains_key(*name))
        && (pin.id != "vpn"
            || ["xray", "geoip.dat", "geosite.dat"]
                .iter()
                .all(|name| pin.files.contains_key(*name)))
        && pin.files.iter().all(|(name, hash)| {
            matches!(
                name.as_str(),
                "plugin.json"
                    | "main.lua"
                    | "plugin"
                    | "xray"
                    | "geoip.dat"
                    | "geosite.dat"
                    | "icon.svg"
                    | "README.md"
                    | "LICENSE"
                    | "yandex-maps"
            ) && valid_hash(hash)
        })
}
fn select_release(raw: &[u8]) -> Result<Option<u64>, String> {
    #[derive(Deserialize)]
    struct Release {
        tag_name: String,
        draft: bool,
        prerelease: bool,
    }
    let releases: Vec<Release> =
        serde_json::from_slice(raw).map_err(|_| "Некорректный список Stable")?;
    if releases.len() > 30 {
        return Err("Некорректный список Stable".into());
    }
    Ok(releases
        .into_iter()
        .filter(|r| !r.draft && !r.prerelease)
        .filter_map(|r| {
            let digits = r.tag_name.strip_prefix("neon-family-")?;
            let n = digits.parse::<u64>().ok()?;
            (n > 0 && digits == n.to_string()).then_some(n)
        })
        .max())
}
fn redirect_allowed(from: &reqwest::Url, to: &reqwest::Url) -> bool {
    https(from.as_str())
        && https(to.as_str())
        && from.host_str() == Some("github.com")
        && matches!(
            to.host_str(),
            Some("release-assets.githubusercontent.com" | "objects.githubusercontent.com")
        )
}
pub fn verify(c: &Config, raw: &[u8]) -> Result<(Manifest, String), String> {
    if !valid_config(c) || raw.len() > 256 * 1024 {
        return Err(err());
    }
    let e: Envelope = serde_json::from_slice(raw).map_err(|_| err())?;
    let payload = STANDARD.decode(&e.payload).map_err(|_| err())?;
    let signature = STANDARD.decode(&e.signature).map_err(|_| err())?;
    let key = STANDARD.decode(&c.public_key).map_err(|_| err())?;
    ring::signature::UnparsedPublicKey::new(&ring::signature::ED25519, key)
        .verify(&payload, &signature)
        .map_err(|_| "Подпись Stable не подтверждена")?;
    let m: Manifest = serde_json::from_slice(&payload).map_err(|_| err())?;
    let mut ids = BTreeSet::new();
    if m.schema_version != 1
        || m.release_id == 0
        || !m.approved
        || m.version.is_empty()
        || m.version.len() > 64
        || !m.models.contains(&c.model)
        || !valid_artifact(&m.core, m.release_id, "jarvisd", jarvis_station::MAX_BINARY)
        || m.plugins.len() + m.retained.len() > 64
        || m.notes.len() > 32000
        || m.plugins.iter().any(|p| {
            !allowed_id(&p.id)
                || !ids.insert(&p.id)
                || p.version.is_empty()
                || !crate::plugins::catalog::valid_repo(&p.repo)
                || !valid_artifact(
                    &p.artifact(),
                    m.release_id,
                    &format!("{}.zip", p.id),
                    crate::plugins::install::ZIP_MAX as u64,
                )
        })
        || m.retained
            .iter()
            .any(|p| !allowed_id(&p.id) || !ids.insert(&p.id) || !valid_retained(p))
    {
        return Err(err());
    }
    use sha2::{Digest, Sha256};
    Ok((m, hex::encode(Sha256::digest(&payload))))
}
fn verify_for_release(
    c: &Config,
    raw: &[u8],
    release_id: u64,
) -> Result<(Manifest, String), String> {
    let result = verify(c, raw)?;
    if result.0.release_id != release_id {
        return Err("Номер Stable не совпал с выбранным релизом".into());
    }
    Ok(result)
}
fn regular_tree(dir: &Path) -> Result<(), String> {
    if !std::fs::symlink_metadata(dir).is_ok_and(|m| m.is_dir()) { return Err(err()); }
    for entry in std::fs::read_dir(dir).map_err(|_| err())? {
        let entry = entry.map_err(|_| err())?;
        let kind = entry.file_type().map_err(|_| err())?;
        if kind.is_dir() { regular_tree(&entry.path())?; }
        else if !kind.is_file() { return Err(err()); }
    }
    Ok(())
}

// Startup runs before Host::load. Read provenance from the persisted state, not the UI list.
fn catalog_states(data: &Path) -> BTreeMap<String, crate::plugins::PluginState> {
    let path = data.join("plugins.json");
    if !std::fs::symlink_metadata(&path).is_ok_and(|m| m.is_file()) { return BTreeMap::new(); }
    crate::secrets::read_decrypted(data, &path)
        .and_then(|v| serde_json::from_value::<BTreeMap<String, Option<crate::plugins::PluginState>>>(v).ok())
        .unwrap_or_default().into_iter().filter_map(|(id, state)| {
            state.filter(|s| s.catalog_official() && allowed_id(&id)).map(|s| (id, s))
        }).collect()
}

fn catalog_version(dir: &Path, id: &str) -> Result<String, String> {
    let path = dir.join("plugin.json");
    if !std::fs::symlink_metadata(&path).is_ok_and(|m| m.is_file() && m.len() <= 256 * 1024) { return Err(err()); }
    let m: Value = serde_json::from_slice(&std::fs::read(path).map_err(|_| err())?).map_err(|_| err())?;
    let main = m["main"].as_str().ok_or_else(err)?;
    if m["id"] != id || !matches!(main, "plugin" | "main.lua") || !dir.join(main).is_file() { return Err(err()); }
    m["version"].as_str().filter(|v| !v.is_empty()).map(str::to_owned).ok_or_else(err)
}

// Effective retained versions exclude explicit official uninstall tombstones.
fn verify_retained(data: &Path, retained: &[Retained]) -> Result<BTreeMap<String, String>, String> {
    use sha2::{Digest, Sha256};
    use std::io::Read;
    let mut versions = BTreeMap::new();
    if retained.is_empty() { return Ok(versions); }
    let states = catalog_states(data);
    let plugins = data.join("plugins");
    if !std::fs::symlink_metadata(&plugins).is_ok_and(|m| m.is_dir()) {
        return Err("Каталог сохранённых плагинов недоступен".into());
    }
    for pin in retained {
        if !allowed_id(&pin.id) || !valid_retained(pin) {
            return Err(err());
        }
        let dir = plugins.join(&pin.id);
        let official = states.get(&pin.id);
        if official.is_some_and(|s| s.removed) && std::fs::symlink_metadata(&dir)
            .is_err_and(|e| e.kind() == std::io::ErrorKind::NotFound) { continue; }
        regular_tree(&dir)?;
        if official.is_some_and(|s| !s.removed) {
            let version = catalog_version(&dir, &pin.id)?;
            if crate::plugins::newer(&version, &pin.version) {
                versions.insert(pin.id.clone(), version);
                continue;
            }
        }
        versions.insert(pin.id.clone(), pin.version.clone());
        let mut bytes = Vec::new();
        for (name, expected) in &pin.files {
            let path = dir.join(name);
            if !std::fs::symlink_metadata(&path).is_ok_and(|m| m.is_file()) {
                return Err(err());
            }
            let mut options = std::fs::OpenOptions::new();
            options.read(true);
            #[cfg(unix)]
            {
                use std::os::unix::fs::OpenOptionsExt;
                options.custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK);
            }
            let mut file = options
                .open(&path)
                .map_err(|_| "Файл сохранённого плагина недоступен")?;
            if !file.metadata().map_err(|_| err())?.is_file() {
                return Err(err());
            }
            let mut hash = Sha256::new();
            let mut buffer = [0; 32768];
            loop {
                let n = file.read(&mut buffer).map_err(|_| err())?;
                if n == 0 {
                    break;
                }
                hash.update(&buffer[..n]);
                if name == "plugin.json" {
                    if bytes.len() + n > 256 * 1024 {
                        return Err(err());
                    }
                    bytes.extend_from_slice(&buffer[..n]);
                }
            }
            if hex::encode(hash.finalize()) != *expected {
                return Err("Сохранённый плагин отличается от проверенного комплекта".into());
            }
        }
        let manifest: Value = serde_json::from_slice(&bytes).map_err(|_| err())?;
        if manifest["id"] != pin.id
            || manifest["version"] != pin.version
            || !manifest["main"]
                .as_str()
                .is_some_and(|name| pin.files.contains_key(name))
        {
            return Err("Версия сохранённого плагина не совпала".into());
        }
    }
    Ok(versions)
}

fn verify_extra(data: &Path, p: &Value) -> Result<(), String> {
    let id = p["id"].as_str().ok_or_else(err)?;
    let root = data.join("plugins");
    if !catalog_states(data).get(id).is_some_and(|s| !s.removed)
        || !std::fs::symlink_metadata(&root).is_ok_and(|m| m.is_dir()) {
        return Err("Выпуск Stable не содержит установленный плагин".into());
    }
    let dir = root.join(id);
    regular_tree(&dir)?;
    if p["version"] != catalog_version(&dir, id)? { return Err(err()); }
    Ok(())
}
fn compatible(m: &Manifest, c: &Config) -> Result<(), String> {
    if c.model != crate::hardware::station_model().id
        || m.arch != jarvis_station::arch()
        || !super::same_modules(&m.modules, &crate::plugins::compiled_modules())
    {
        return Err("Выпуск Stable не подходит этой колонке".into());
    }
    Ok(())
}
fn feed_client() -> Result<reqwest::Client, String> {
    reqwest::Client::builder()
        .https_only(true)
        .user_agent("YaJarvis-Neon-Stable/1")
        .redirect(reqwest::redirect::Policy::custom(|attempt| {
            if attempt.previous().len() == 1
                && redirect_allowed(&attempt.previous()[0], attempt.url())
            {
                attempt.follow()
            } else {
                attempt.stop()
            }
        }))
        .no_proxy()
        .connect_timeout(Duration::from_secs(10))
        .timeout(Duration::from_secs(900))
        .build()
        .map_err(|_| "Stable HTTP недоступен".into())
}

async fn download(client: &reqwest::Client, url: &str, max: usize) -> Result<Vec<u8>, String> {
    if !https(url) {
        return Err(err());
    }
    let mut r = client
        .get(url)
        .send()
        .await
        .map_err(|_| "Не удалось скачать Stable")?
        .error_for_status()
        .map_err(|_| "Сервер Stable недоступен")?;
    if r.status() != reqwest::StatusCode::OK || r.content_length().is_some_and(|n| n > max as u64) {
        return Err(err());
    }
    let mut bytes = Vec::new();
    while let Some(chunk) = r.chunk().await.map_err(|_| "Загрузка Stable прервалась")?
    {
        if bytes.len() + chunk.len() > max {
            return Err(err());
        }
        bytes.extend_from_slice(&chunk);
    }
    Ok(bytes)
}
async fn artifact(client: &reqwest::Client, a: &Artifact, max: usize) -> Result<Vec<u8>, String> {
    let b = download(client, &a.url, max).await?;
    use sha2::{Digest, Sha256};
    if b.len() as u64 != a.bytes || hex::encode(Sha256::digest(&b)) != a.sha256 {
        return Err("Контрольная сумма Stable не совпала".into());
    }
    Ok(b)
}
fn accept(dir: &Path, m: &Manifest, digest: &str) -> Result<(), String> {
    let mut s = family::read_state(dir).map_err(|_| err())?;
    if s.quarantined.contains(&m.release_id)
        || m.release_id < s.highest_release_id
        || (m.release_id == s.highest_release_id
            && !s.highest_payload_sha256.is_empty()
            && s.highest_payload_sha256 != digest)
    {
        return Err("Stable отклонён: повторный, изменённый или изолированный выпуск".into());
    }
    s.highest_release_id = m.release_id;
    s.highest_payload_sha256 = digest.into();
    family::save_state(dir, &s).map_err(|_| "Не удалось сохранить состояние Stable".into())
}
struct Maintenance<'a> {
    flag: &'a std::sync::atomic::AtomicBool,
    keep: bool,
}
impl Drop for Maintenance<'_> {
    fn drop(&mut self) {
        if !self.keep {
            self.flag.store(false, std::sync::atomic::Ordering::Release);
        }
    }
}
impl Updater {
    pub fn family_mutating(&self) -> bool {
        self.family_mutating
            .load(std::sync::atomic::Ordering::Acquire)
    }
    fn maintenance(&self) -> Maintenance<'_> {
        self.family_mutating
            .store(true, std::sync::atomic::Ordering::Release);
        Maintenance {
            flag: &self.family_mutating,
            keep: false,
        }
    }

    pub fn family_enabled(&self) -> bool {
        enabled(&self.data)
    }
    pub fn family_status(&self) -> Value {
        if !self.family_enabled() {
            return json!({"enabled":false});
        }
        let state = family::read_state(&self.data);
        let tx = family::transaction(&self.data);
        let mut v = json!({"enabled":true,"config_valid":config(&self.data).is_ok(),"state":state.as_ref().ok(),"transaction":tx.as_ref().ok(),"can_rollback":self.data.join(family::SNAPSHOT).is_dir() && tx.as_ref().ok().and_then(|t|t.as_ref()).is_some_and(|t|matches!(t.phase.as_str(),"committed"|"probation")),"supervisor_ready":std::env::var_os("JARVIS_FAMILY_SUPERVISOR").is_some()});
        if state.is_err() || tx.is_err() {
            v["error"] = json!("Повреждено состояние Stable");
        }
        v
    }
    pub async fn check_family(&self) -> Result<(), String> {
        let _operation = self
            .operation
            .try_lock()
            .map_err(|_| "Обновление уже идёт")?;
        self.check_family_inner().await
    }
    async fn check_family_inner(&self) -> Result<(), String> {
        let c = config(&self.data)?;
        let client = feed_client()?;
        let releases = download(&client, RELEASES_API, 4 * 1024 * 1024).await?;
        let release_id = select_release(&releases)?.ok_or("пока нет одобренных выпусков")?;
        let raw = download(&client, &asset_url(release_id, "stable.json"), 256 * 1024).await?;
        let (m, digest) = verify_for_release(&c, &raw, release_id)?;
        compatible(&m, &c)?;
        accept(&self.data, &m, &digest)?;
        jarvis_station::atomic(&self.data.join(CANDIDATE), &raw)
            .map_err(|_| "Не удалось сохранить кандидата Stable")?;
        let mut s = self.status.lock().unwrap();
        s.checked = Some(std::time::Instant::now());
        s.error.clear();
        Ok(())
    }
    pub fn family_candidate(&self) -> Result<Manifest, String> {
        let c = config(&self.data)?;
        let raw =
            std::fs::read(self.data.join(CANDIDATE)).map_err(|_| "Проверьте обновления Stable")?;
        let (m, digest) = verify(&c, &raw)?;
        compatible(&m, &c)?;
        let s = family::read_state(&self.data).map_err(|_| err())?;
        if m.release_id != s.highest_release_id
            || digest != s.highest_payload_sha256
            || s.quarantined.contains(&m.release_id)
        {
            return Err("Кандидат Stable отозван или изолирован".into());
        }
        Ok(m)
    }
    pub async fn install_family(
        &self,
        selected: Option<u64>,
        can_apply: impl Fn() -> bool + Send + Sync,
    ) -> Result<(), String> {
        let _packages = crate::plugins::PACKAGE_CHANGE.try_lock()
            .map_err(|_| "Идёт изменение плагинов")?;
        let _operation = self
            .operation
            .try_lock()
            .map_err(|_| "Обновление уже идёт")?;
        if !self.legacy_run.join(family::CAPABILITY).exists()
            || std::env::var_os("JARVIS_FAMILY_SUPERVISOR").is_none()
        {
            return Err("Сначала установите семейный supervisor".into());
        }
        let tx = family::transaction(&self.data).map_err(|_| err())?;
        if tx.is_some_and(|t| !matches!(t.phase.as_str(), "committed" | "rolled_back")) {
            return Err("Предыдущее обновление ещё проверяется".into());
        }
        if !can_apply() {
            return Err("Колонка занята. Stable отложен".into());
        }
        self.check_family_inner().await?;
        let m = self.family_candidate()?;
        if selected.is_some_and(|id| id != m.release_id) {
            return Err(
                "Список Stable изменился. Проверьте номер выпуска и повторите выбор".into(),
            );
        }
        let state = family::read_state(&self.data).map_err(|_| err())?;
        if m.release_id <= state.installed_release_id {
            return Err("Обновлений Stable нет".into());
        }
        if m.plugins
            .iter()
            .any(|pin| crate::plugins::family_blocked(&pin.id, &self.data))
        {
            return Err("В семейный комплект нельзя включать управление компьютером".into());
        }
        verify_retained(&self.data, &m.retained)?;
        // Preflight every package before snapshot or mutation. Removal requires an explicit migration.
        for p in self.host.list().iter().filter(|p| {
            matches!(p["kind"].as_str(), Some("lua" | "rust"))
                && !crate::plugins::family_blocked(p["id"].as_str().unwrap_or(""), &self.data)
        }) {
            if !m
                .plugins
                .iter()
                .map(|pin| pin.id.as_str())
                .chain(m.retained.iter().map(|pin| pin.id.as_str()))
                .any(|id| Some(id) == p["id"].as_str())
            {
                verify_extra(&self.data, p)?;
            }
        }
        // The snapshot operation additionally checks each copy and never replaces
        // live files on failure. Leave space for NEXT while downloading the pins.
        let min_bytes =
            2 * m.core.bytes + m.plugins.iter().map(|p| p.bytes).sum::<u64>() + (16 << 20);
        if crate::plugins::install::free_mb(&self.data) < min_bytes.div_ceil(1 << 20) {
            return Err("Для подготовки Stable недостаточно места".into());
        }
        let client = feed_client()?;
        let core = artifact(&client, &m.core, jarvis_station::MAX_BINARY as usize).await?;
        let packages = self.data.join(family::PACKAGES);
        std::fs::create_dir_all(&packages).map_err(|_| err())?;
        let candidate = packages.join("core");
        jarvis_station::atomic(&candidate, &core).map_err(|_| err())?;
        drop(core);
        let image = super::identify(&candidate).await?;
        if image.version != m.version
            || image.arch != m.arch
            || !super::same_modules(&image.modules, &m.modules)
        {
            return Err("Образ отличается от манифеста Stable".into());
        }
        for pin in &m.plugins {
            let raw = artifact(&client, &pin.artifact(), crate::plugins::install::ZIP_MAX).await?;
            validate_zip(&raw, &pin.id, &pin.version)?;
            jarvis_station::atomic(&packages.join(format!("{}.zip", pin.id)), &raw)
                .map_err(|_| err())?;
        }
        // Snapshot only while idle. No live plugin/settings writers during the snapshot.
        if !can_apply() {
            return Err("Колонка занята. Stable отложен".into());
        }
        verify_retained(&self.data, &m.retained)?;
        let mut maintenance = self.maintenance();
        if tokio::time::timeout(Duration::from_secs(15), self.host.stop_all())
            .await
            .is_err()
        {
            self.host.load().await;
            return Err("Не удалось остановить плагины".into());
        }
        if !can_apply() {
            self.host.load().await;
            return Err("Колонка занята. Stable отложен".into());
        }
        let frozen = self.store.freeze_updates();
        if let Err(why) = verify_retained(&self.data, &m.retained) {
            drop(frozen);
            // A known mismatch must not restart that code while returning an
            // error. Keep the core/panel up, with background starts blocked.
            self.host.block_unverified_plugins();
            return Err(why);
        }
        if family::snapshot(&self.data, m.release_id).is_err() {
            drop(frozen);
            self.host.load().await;
            return Err("Не удалось сохранить комплект для отката".into());
        }
        let next = self.data.join(jarvis_station::NEXT);
        let stage = (|| -> Result<(), String> {
            std::fs::copy(&candidate, &next).map_err(|_| err())?;
            std::fs::File::open(&next)
                .and_then(|f| f.sync_all())
                .map_err(|_| err())?;
            if !can_apply() {
                return Err("Колонка занята. Stable отложен".into());
            }
            family::save_transaction(
                &self.data,
                &family::Transaction {
                    release_id: m.release_id,
                    previous_release_id: state.installed_release_id,
                    phase: "staged".into(),
                    crashes: 0,
                },
            )
            .map_err(|_| err())?;
            Ok(())
        })();
        if let Err(why) = stage {
            let _ = std::fs::remove_file(next);
            drop(frozen);
            self.host.load().await;
            return Err(why);
        }
        let result = (|| -> Result<(), String> {
            jarvis_station::atomic(
                &self.data.join(MANIFEST),
                &std::fs::read(self.data.join(CANDIDATE)).map_err(|_| err())?,
            )
            .map_err(|_| err())?;
            family::write_json(
                &self.data.join(jarvis_station::PENDING),
                &Pending {
                    version: m.version.clone(),
                    sha256: m.core.sha256.clone(),
                    module: None,
                    family_release_id: Some(m.release_id),
                },
            )
            .map_err(|_| err())?;
            Ok(())
        })();
        // A staged transaction without a pending marker is recovered by the supervisor
        // after this process has stopped. Never restore files under a running host.
        frozen.until_restart();
        maintenance.keep = true;
        self.restart_family();
        result
    }
    fn restart_family(&self) {
        // Both callers have stopped the plugins and rechecked activity.
        // Yield for the HTTP response, without another multi-second shutdown.
        tokio::spawn(async move {
            tokio::task::yield_now().await;
            crate::led::release_for_exit();
            std::process::exit(0);
        });
    }
    pub async fn prepare_family_startup(&self) -> Result<bool, String> {
        let Some(tx) = family::transaction(&self.data).map_err(|_| err())? else {
            return Ok(true);
        };
        if !matches!(tx.phase.as_str(), "applying" | "probation" | "committed") {
            return Ok(true);
        }
        let startup_check = (|| {
            let c = config(&self.data)?;
            let raw = std::fs::read(self.data.join(MANIFEST)).map_err(|_| err())?;
            let (m, _) = verify(&c, &raw)?;
            compatible(&m, &c)?;
            if m.plugins
                .iter()
                .any(|pin| crate::plugins::family_blocked(&pin.id, &self.data))
            {
                return Err("Неподдерживаемый плагин в семейном комплекте".into());
            }
            if m.release_id != tx.release_id || m.version != crate::version() {
                return Err("Версия запуска Stable не совпала".into());
            }
            verify_retained(&self.data, &m.retained)?;
            Ok(m)
        })();
        let m = match startup_check {
            Ok(m) => m,
            Err(why) if tx.phase == "committed" => {
                let mut state = family::read_state(&self.data).map_err(|_| err())?;
                state.error = why;
                family::save_state(&self.data, &state).map_err(|_| err())?;
                return Ok(false);
            }
            Err(why) => return Err(why),
        };
        if tx.phase != "applying" {
            return Ok(true);
        }
        for pin in &m.plugins {
            let raw = std::fs::read(
                self.data
                    .join(family::PACKAGES)
                    .join(format!("{}.zip", pin.id)),
            )
            .map_err(|_| err())?;
            use sha2::{Digest, Sha256};
            if hex::encode(Sha256::digest(&raw)) != pin.sha256 {
                return Err("Архив Stable изменился".into());
            }
            self.host
                .install_pinned(
                    &raw,
                    &pin.repo,
                    &pin.id,
                    &pin.version,
                    pin.repo == crate::DEFAULT_REPO,
                    || true,
                )
                .await?;
        }
        Ok(true)
    }
    /// Called after starting the complete pinned set and before the web readiness marker.
    pub fn verify_family_startup(&self) -> Result<(), String> {
        let Some(tx) = family::transaction(&self.data).map_err(|_| err())? else {
            return Ok(());
        };
        if tx.phase == "committed" {
            // Keep the panel available for repair after a later hard failure.
            if let Err(why) = self.verify_pins(tx.release_id, false) {
                log::error!("Stable: {why}");
                let mut state = family::read_state(&self.data).map_err(|_| err())?;
                state.error = why;
                let _ = family::save_state(&self.data, &state);
            }
            return Ok(());
        }
        if !matches!(tx.phase.as_str(), "applying" | "probation") {
            return Ok(());
        }
        self.verify_pins(tx.release_id, true)?;
        jarvis_station::atomic(
            &self.legacy_run.join(family::READY),
            tx.release_id.to_string().as_bytes(),
        )
        .map_err(|_| err())
    }

    fn verify_pins(&self, release_id: u64, require_running: bool) -> Result<(), String> {
        let c = config(&self.data)?;
        let (m, _) = verify(
            &c,
            &std::fs::read(self.data.join(MANIFEST)).map_err(|_| err())?,
        )?;
        compatible(&m, &c)?;
        if m.release_id != release_id || m.version != crate::version() {
            return Err("Версия запуска Stable не совпала".into());
        }
        let retained = verify_retained(&self.data, &m.retained)?;
        let installed = self.host.list();
        for (id, version) in m
            .plugins
            .iter()
            .map(|p| (&p.id, &p.version))
            .chain(retained.iter())
        {
            let p = installed
                .iter()
                .find(|p| p["id"] == *id)
                .ok_or("Плагин Stable не установлен")?;
            if p["version"] != *version
                || (require_running && p["enabled"] == true && p["running"] != true)
            {
                return Err(format!("Плагин Stable не запущен: {id}"));
            }
        }
        Ok(())
    }
    pub async fn rollback_family(&self, can_apply: impl Fn() -> bool) -> Result<(), String> {
        let _packages = crate::plugins::PACKAGE_CHANGE.try_lock()
            .map_err(|_| "Идёт изменение плагинов")?;
        let _op = self
            .operation
            .try_lock()
            .map_err(|_| "Обновление уже идёт")?;
        if !self.family_enabled() || std::env::var_os("JARVIS_FAMILY_SUPERVISOR").is_none() {
            return Err("Семейный откат недоступен".into());
        }
        let tx = family::transaction(&self.data)
            .map_err(|_| err())?
            .ok_or("Нет предыдущего комплекта")?;
        if !matches!(tx.phase.as_str(), "committed" | "probation")
            || !self.data.join(family::SNAPSHOT).is_dir()
        {
            return Err("Нет предыдущего комплекта".into());
        }
        family::check_snapshot(&self.data, tx.release_id)
            .map_err(|_| "Комплект отката повреждён")?;
        if !can_apply() {
            return Err("Колонка занята. Откат отложен".into());
        }
        let mut maintenance = self.maintenance();
        if tokio::time::timeout(Duration::from_secs(15), self.host.stop_all())
            .await
            .is_err()
        {
            self.host.load().await;
            return Err("Не удалось остановить плагины".into());
        }
        let frozen = self.store.freeze_updates();
        if !can_apply()
            || family::before_manual_rollback(&self.data, tx.release_id).is_err()
            || !can_apply()
            || jarvis_station::atomic(&self.data.join(family::ROLLBACK), b"requested").is_err()
        {
            drop(frozen);
            self.host.load().await;
            return Err("Откат отложен. Проверьте занятость колонки и свободное место".into());
        }
        frozen.until_restart();
        maintenance.keep = true;
        self.restart_family();
        Ok(())
    }
}
fn validate_zip(raw: &[u8], id: &str, version: &str) -> Result<(), String> {
    let mut zip = zip::ZipArchive::new(std::io::Cursor::new(raw)).map_err(|_| err())?;
    let f = zip.by_name("plugin.json").map_err(|_| err())?;
    if f.size() > 128 * 1024 {
        return Err(err());
    }
    let m: Value = serde_json::from_reader(f).map_err(|_| err())?;
    if m["reboot_on_update"] == true {
        return Err("Плагин Stable требует отдельной подготовки перезагрузки".into());
    }
    if m["id"] != id || m["version"] != version {
        return Err("Архив плагина отличается от Stable".into());
    }
    Ok(())
}
#[cfg(test)]
mod tests {
    use super::*;

    fn signed_payload(payload: &Value) -> Vec<u8> {
        let key = ring::signature::Ed25519KeyPair::from_seed_unchecked(&[7; 32]).unwrap();
        let bytes = serde_json::to_vec(payload).unwrap();
        serde_json::to_vec(&Envelope {
            payload: STANDARD.encode(&bytes),
            signature: STANDARD.encode(key.sign(&bytes).as_ref()),
        })
        .unwrap()
    }

    fn retained_fixture() -> (std::path::PathBuf, Retained) {
        use sha2::{Digest, Sha256};
        static NEXT: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);
        let root = std::env::temp_dir().join(format!(
            "retained-{}-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos(),
            NEXT.fetch_add(1, std::sync::atomic::Ordering::Relaxed)
        ));
        let dir = root.join("plugins/vpn");
        std::fs::create_dir_all(&dir).unwrap();
        let manifest = br#"{"id":"vpn","version":"1.0.0","main":"plugin"}"#;
        let mut files = BTreeMap::new();
        for (name, bytes) in [
            ("plugin.json", manifest.as_slice()),
            ("plugin", b"synthetic executable"),
            ("xray", b"synthetic core"),
            ("geoip.dat", b"synthetic geoip"),
            ("geosite.dat", b"synthetic geosite"),
        ] {
            std::fs::write(dir.join(name), bytes).unwrap();
            files.insert(name.into(), hex::encode(Sha256::digest(bytes)));
        }
        (
            root,
            Retained {
                id: "vpn".into(),
                version: "1.0.0".into(),
                files,
            },
        )
    }

    #[test]
    fn retained_accepts_newer_catalog_only_and_checks_extra_tree() {
        let (root, mut pin) = retained_fixture();
        pin.id = "training".into();
        let dir = root.join("plugins/training");
        std::fs::rename(root.join("plugins/vpn"), &dir).unwrap();
        let plugin = json!({"id":"training", "version":"1.5.0", "main":"plugin"});
        std::fs::write(dir.join("plugin.json"), plugin.to_string()).unwrap();
        let pins = std::slice::from_ref(&pin);
        for (official, source) in [(false, "file"), (true, "author/fork"), (true, crate::PLUGINS_REPO)] {
            let state = json!({"training":{"official":official,"source":source}});
            std::fs::write(root.join("plugins.json"), state.to_string()).unwrap();
            let allowed = source == crate::PLUGINS_REPO;
            assert_eq!(verify_extra(&root, &plugin).is_ok(), allowed);
            assert_eq!(verify_retained(&root, pins).is_ok(), allowed);
        }
        assert_eq!(verify_retained(&root, pins).unwrap()["training"], "1.5.0");
        #[cfg(unix)] {
            std::os::unix::fs::symlink("plugin", dir.join("link")).unwrap();
            assert!(verify_extra(&root, &plugin).is_err());
            assert!(verify_retained(&root, pins).is_err());
        }
        std::fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn retained_pins_reject_unknown_files_missing_vpn_files_and_duplicate_ids() {
        let (c, raw) = signed();
        let e: Envelope = serde_json::from_slice(&raw).unwrap();
        let mut payload: Value =
            serde_json::from_slice(&STANDARD.decode(e.payload).unwrap()).unwrap();
        let valid = json!({"id":"vpn","version":"1.0.0","files":{
            "plugin.json":"a".repeat(64), "plugin":"b".repeat(64), "xray":"c".repeat(64),
            "geoip.dat":"d".repeat(64),"geosite.dat":"e".repeat(64)}});
        payload["retained"] = json!([valid.clone()]);
        assert!(verify(&c, &signed_payload(&payload)).is_ok());
        for name in ["data.json", "settings.json", "../plugin", "data/token"] {
            let mut bad = payload.clone();
            bad["retained"][0]["files"][name] = json!("f".repeat(64));
            assert!(verify(&c, &signed_payload(&bad)).is_err());
        }
        let mut bad = payload.clone();
        bad["retained"][0]["files"]
            .as_object_mut()
            .unwrap()
            .remove("xray");
        assert!(verify(&c, &signed_payload(&bad)).is_err());
        bad = payload.clone();
        bad["retained"] = json!([valid.clone(), valid]);
        assert!(verify(&c, &signed_payload(&bad)).is_err());
        bad = payload.clone();
        bad["plugins"] = json!([{"id":"vpn","version":"1.0.0",
            "repo":"conarti/yajarvis-plugin-vpn","url":asset_url(24,"vpn.zip"),"sha256":"f".repeat(64),"bytes":100}]);
        assert!(verify(&c, &signed_payload(&bad)).is_err());
        bad = payload.clone();
        bad["retained"][0]["id"] = json!("pc-control");
        assert!(verify(&c, &signed_payload(&bad)).is_err());
        bad = payload.clone();
        bad["retained"] = json!(
            (0..65)
                .map(|n| json!({"id":format!("p{n}"),
            "version":"1", "files":{"plugin.json":"a".repeat(64),"main.lua":"b".repeat(64)}}))
                .collect::<Vec<_>>()
        );
        assert!(verify(&c, &signed_payload(&bad)).is_err());
        let duplicate = format!(
            r#"{{"id":"weather","version":"1","files":{{"plugin.json":"{}","plugin.json":"{}","main.lua":"{}"}}}}"#,
            "a".repeat(64),
            "b".repeat(64),
            "c".repeat(64)
        );
        assert!(serde_json::from_str::<Retained>(&duplicate).is_err());
    }

    #[test]
    fn retained_files_are_checked_without_reading_or_replacing_plugin_data() {
        let (root, pin) = retained_fixture();
        let secret = root.join("plugins/vpn/data.json");
        std::fs::write(&secret, b"synthetic private data outside the pin list").unwrap();
        assert!(verify_retained(&root, &[pin.clone()]).is_ok());
        assert_eq!(
            std::fs::read(&secret).unwrap(),
            b"synthetic private data outside the pin list"
        );
        let mut wrong = pin.clone();
        wrong.version = "2.0.0".into();
        assert!(verify_retained(&root, &[wrong]).is_err());
        std::fs::write(root.join("plugins/vpn/xray"), b"changed").unwrap();
        assert!(verify_retained(&root, &[pin]).is_err());
        std::fs::remove_dir_all(root).unwrap();
    }

    #[test]
    #[cfg(unix)]
    fn retained_rejects_file_and_directory_symlinks() {
        for part in ["file", "plugin-directory", "plugins-directory"] {
            let (root, pin) = retained_fixture();
            match part {
                "file" => {
                    std::fs::rename(root.join("plugins/vpn/plugin"), root.join("target")).unwrap();
                    std::os::unix::fs::symlink(
                        root.join("target"),
                        root.join("plugins/vpn/plugin"),
                    )
                    .unwrap();
                }
                "plugin-directory" => {
                    std::fs::rename(root.join("plugins/vpn"), root.join("target")).unwrap();
                    std::os::unix::fs::symlink(root.join("target"), root.join("plugins/vpn"))
                        .unwrap();
                }
                _ => {
                    std::fs::rename(root.join("plugins"), root.join("target")).unwrap();
                    std::os::unix::fs::symlink(root.join("target"), root.join("plugins")).unwrap();
                }
            }
            assert!(verify_retained(&root, &[pin]).is_err());
            std::fs::remove_dir_all(root).unwrap();
        }
    }

    #[test]
    fn public_releases_choose_highest_canonical_approved_tag() {
        let releases = br#"[
            {"tag_name":"neon-family-7","draft":false,"prerelease":false},
            {"tag_name":"neon-family-12","draft":false,"prerelease":false},
            {"tag_name":"neon-family-90","draft":true,"prerelease":false},
            {"tag_name":"neon-family-99","draft":false,"prerelease":true},
            {"tag_name":"neon-family-013","draft":false,"prerelease":false},
            {"tag_name":"neon-family-0","draft":false,"prerelease":false},
            {"tag_name":"neon-family-18446744073709551616","draft":false,"prerelease":false},
            {"tag_name":"v0.11.7-neon.999","draft":false,"prerelease":false}
        ]"#;
        assert_eq!(select_release(releases).unwrap(), Some(12));
        assert_eq!(select_release(b"[]").unwrap(), None);
        assert!(select_release(br#"[{"tag_name":"neon-family-7"}]"#).is_err());
        assert!(select_release(b"{}").is_err());
    }

    #[test]
    fn public_config_has_one_exact_api_and_needs_no_client_identity() {
        let (mut c, _) = signed();
        c.manifest_url = RELEASES_API.into();
        assert!(valid_config(&c));
        for url in [
            "https://api.github.com/repos/conarti/YaJarvis/releases/latest",
            "https://api.github.com/repos/conarti/YaJarvis/releases?per_page=30&page=2",
            "https://user@api.github.com/repos/conarti/YaJarvis/releases?per_page=30",
            "https://other.example/stable.json",
        ] {
            c.manifest_url = url.into();
            assert!(!valid_config(&c));
        }
        c.manifest_url = RELEASES_API.into();
        c.model = "mini3pro".into();
        assert!(!valid_config(&c));
        assert!(feed_client().is_ok());
    }

    #[test]
    fn asset_redirects_are_one_hop_to_allowed_https_cdn_only() {
        let github = reqwest::Url::parse(&asset_url(12, "stable.json")).unwrap();
        for host in [
            "release-assets.githubusercontent.com",
            "objects.githubusercontent.com",
        ] {
            let target =
                reqwest::Url::parse(&format!("https://{host}/asset?signature=synthetic")).unwrap();
            assert!(redirect_allowed(&github, &target));
            assert!(!redirect_allowed(&target, &github));
        }
        for target in [
            "http://release-assets.githubusercontent.com/asset",
            "https://release-assets.githubusercontent.com:444/asset",
            "https://user@release-assets.githubusercontent.com/asset",
            "https://release-assets.githubusercontent.com.evil.example/asset",
            "https://github.com/conarti/other",
            "https://other.example/asset",
        ] {
            assert!(!redirect_allowed(
                &github,
                &reqwest::Url::parse(target).unwrap()
            ));
        }
        assert!(!redirect_allowed(
            &reqwest::Url::parse(RELEASES_API).unwrap(),
            &reqwest::Url::parse("https://objects.githubusercontent.com/asset").unwrap()
        ));
    }

    #[test]
    fn signed_assets_and_selected_release_id_are_exactly_pinned() {
        let (c, raw) = signed();
        assert!(verify_for_release(&c, &raw, 24).is_ok());
        assert!(verify_for_release(&c, &raw, 25).is_err());
        let key = ring::signature::Ed25519KeyPair::from_seed_unchecked(&[7; 32]).unwrap();
        let envelope: Envelope = serde_json::from_slice(&raw).unwrap();
        let original: Value =
            serde_json::from_slice(&STANDARD.decode(envelope.payload).unwrap()).unwrap();
        for url in [
            asset_url(25, "jarvisd"),
            format!("{}?download=1", asset_url(24, "jarvisd")),
            "https://github.com/conarti/other/releases/download/neon-family-24/jarvisd".into(),
            "https://github.com/conarti/YaJarvis/releases/latest/download/jarvisd".into(),
        ] {
            let mut payload = original.clone();
            payload["core"]["url"] = url.into();
            let bytes = serde_json::to_vec(&payload).unwrap();
            let encoded = serde_json::to_vec(&Envelope {
                payload: STANDARD.encode(&bytes),
                signature: STANDARD.encode(key.sign(&bytes).as_ref()),
            })
            .unwrap();
            assert!(verify(&c, &encoded).is_err());
        }
    }
    fn signed() -> (Config, Vec<u8>) {
        use ring::signature::KeyPair;
        let key = ring::signature::Ed25519KeyPair::from_seed_unchecked(&[7; 32]).unwrap();
        let c = Config {
            schema_version: 1,
            manifest_url: "https://api.github.com/repos/conarti/YaJarvis/releases?per_page=30"
                .into(),
            public_key: STANDARD.encode(key.public_key().as_ref()),
            model: "midi".into(),
        };
        let payload=serde_json::to_vec(&json!({"schema_version":1,"release_id":24,"approved":true,"version":"0.11.7-neon.24","models":["midi"],"arch":"arm64","modules":[],"core":{"url":"https://github.com/conarti/YaJarvis/releases/download/neon-family-24/jarvisd","sha256":"a".repeat(64),"bytes":2000000},"plugins":[]})).unwrap();
        let e = Envelope {
            payload: STANDARD.encode(&payload),
            signature: STANDARD.encode(key.sign(&payload).as_ref()),
        };
        (c, serde_json::to_vec(&e).unwrap())
    }
    #[test]
    fn signature_verifies_exact_bytes_and_rejects_tampering() {
        let (c, raw) = signed();
        assert_eq!(verify(&c, &raw).unwrap().0.release_id, 24);
        let mut e: Envelope = serde_json::from_slice(&raw).unwrap();
        e.payload = STANDARD.encode(b"{}");
        assert!(verify(&c, &serde_json::to_vec(&e).unwrap()).is_err());
    }
    #[test]
    fn https_rejects_cleartext_and_credentials() {
        assert!(https("https://updates.example/file"));
        assert!(!https("http://updates.example/file"));
        assert!(!https("https://user:pass@updates.example/file"));
    }
    #[test]
    fn monotonic_ids_and_quarantine_survive_restart() {
        let (c, raw) = signed();
        let (m, digest) = verify(&c, &raw).unwrap();
        let dir =
            std::env::temp_dir().join(format!("stable-test-{}", crate::settings::rand_hex(6)));
        std::fs::create_dir(&dir).unwrap();
        accept(&dir, &m, &digest).unwrap();
        assert!(accept(&dir, &m, "different").is_err());
        let mut older = m.clone();
        older.release_id -= 1;
        assert!(accept(&dir, &older, &digest).is_err());
        let mut state = family::read_state(&dir).unwrap();
        state.quarantined.insert(m.release_id);
        family::save_state(&dir, &state).unwrap();
        assert!(accept(&dir, &m, &digest).is_err());
        std::fs::remove_dir_all(dir).unwrap();
    }
    #[test]
    fn family_status_and_maintenance_fail_closed_without_exposing_config() {
        let dir =
            std::env::temp_dir().join(format!("stable-status-{}", crate::settings::rand_hex(6)));
        std::fs::create_dir(&dir).unwrap();
        let store = crate::settings::Store::open(dir.join("settings.json")).unwrap();
        let host = crate::plugins::Host::new(dir.clone(), crate::plugins::Hooks::default());
        let updater = Updater::new(dir.clone(), store, host);
        assert_eq!(updater.family_status()["enabled"], false);
        std::fs::write(dir.join(family::CONFIG), b"broken").unwrap();
        assert!(updater.family_enabled());
        assert_eq!(updater.snapshot()["stable"]["config_valid"], false);
        let status = updater.snapshot().to_string();
        assert!(!status.contains("manifest_url"));
        assert!(!status.contains("public_key"));
        let (c, _) = signed();
        std::fs::write(dir.join(family::CONFIG), serde_json::to_vec(&c).unwrap()).unwrap();
        assert_eq!(updater.snapshot()["stable"]["config_valid"], true);
        assert!(!dir.join("family-stable-client.pem").exists());
        {
            let _guard = updater.maintenance();
            assert!(updater.family_mutating());
        }
        assert!(!updater.family_mutating());
        std::fs::write(dir.join(family::STATE), b"broken").unwrap();
        assert!(updater.family_status()["error"].is_string());
        std::fs::remove_dir_all(dir).unwrap();
    }
    #[test]
    fn signed_manifest_checks_approval_plugin_pins_and_model() {
        let (c, raw) = signed();
        let key = ring::signature::Ed25519KeyPair::from_seed_unchecked(&[7; 32]).unwrap();
        let e: Envelope = serde_json::from_slice(&raw).unwrap();
        let mut payload: Value =
            serde_json::from_slice(&STANDARD.decode(e.payload).unwrap()).unwrap();
        let encode = |v: &Value| {
            let bytes = serde_json::to_vec(v).unwrap();
            serde_json::to_vec(&Envelope {
                payload: STANDARD.encode(&bytes),
                signature: STANDARD.encode(key.sign(&bytes).as_ref()),
            })
            .unwrap()
        };
        payload["plugins"] = json!([{"id":"weather","version":"1.0.0","repo":"newfpv/YaJarvis","url":"https://github.com/conarti/YaJarvis/releases/download/neon-family-24/weather.zip","sha256":"b".repeat(64),"bytes":2048}]);
        assert!(verify(&c, &encode(&payload)).is_ok());
        payload["core"]["url"] = json!("https://other.example/core");
        assert!(verify(&c, &encode(&payload)).is_err());
        payload["core"]["url"] =
            json!("https://github.com/conarti/YaJarvis/releases/download/neon-family-24/jarvisd");
        payload["approved"] = json!(false);
        assert!(verify(&c, &encode(&payload)).is_err());
        payload["approved"] = json!(true);
        payload["models"] = json!(["mini3pro"]);
        assert!(verify(&c, &encode(&payload)).is_err());
        payload["models"] = json!(["midi"]);
        payload["plugins"][0]["url"] = json!("http://updates.example/weather.zip");
        assert!(verify(&c, &encode(&payload)).is_err());
    }
    #[tokio::test]
    async fn committed_startup_failure_keeps_panel_repair_path_but_applying_fails() {
        let dir =
            std::env::temp_dir().join(format!("stable-repair-{}", crate::settings::rand_hex(6)));
        std::fs::create_dir(&dir).unwrap();
        let store = crate::settings::Store::open(dir.join("settings.json")).unwrap();
        let host = crate::plugins::Host::new(dir.clone(), crate::plugins::Hooks::default());
        let updater = Updater::new(dir.clone(), store, host);
        std::fs::write(dir.join(family::CONFIG), b"invalid public config").unwrap();
        let mut tx = family::Transaction {
            release_id: 7,
            previous_release_id: 6,
            phase: "committed".into(),
            crashes: 0,
        };
        family::save_transaction(&dir, &tx).unwrap();
        assert!(!updater.prepare_family_startup().await.unwrap());
        assert!(!family::read_state(&dir).unwrap().error.is_empty());
        assert!(updater.verify_family_startup().is_ok());
        tx.phase = "applying".into();
        family::save_transaction(&dir, &tx).unwrap();
        assert!(updater.prepare_family_startup().await.is_err());
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[tokio::test]
    async fn family_upload_and_latest_bypasses_are_rejected_before_io() {
        let dir =
            std::env::temp_dir().join(format!("stable-gates-{}", crate::settings::rand_hex(6)));
        std::fs::create_dir(&dir).unwrap();
        let store = crate::settings::Store::open(dir.join("settings.json")).unwrap();
        let host = crate::plugins::Host::new(dir.clone(), crate::plugins::Hooks::default());
        let updater = Updater::new(dir.clone(), store, host);
        std::fs::write(dir.join(family::CONFIG), b"invalid").unwrap();
        assert!(
            updater
                .upload(axum::body::Bytes::from_static(b"invalid"), None)
                .await
                .unwrap_err()
                .contains("семейной")
        );
        assert!(
            updater
                .install_build(None)
                .await
                .unwrap_err()
                .contains("Stable")
        );
        assert!(!dir.join(jarvis_station::PENDING).exists());
        std::fs::remove_dir_all(dir).unwrap();
    }
}
