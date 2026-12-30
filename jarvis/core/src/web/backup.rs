//! Резервное копирование и восстановление настроек, памяти и данных плагинов.

mod transaction;
pub(crate) use transaction::recover;

use super::{App, bad, reply};
use crate::{hardware, plugins::install::free_mb};
use axum::{
    body::{Body, Bytes},
    extract::{Query, State},
    http::{StatusCode, header},
    response::Response,
};
use jarvis_station::{
    backup::{
        BackupFile, BackupManifest, BackupPlugin, DATA_PREFIX, FORMAT, MANIFEST_NAME, MAX_FILES,
        MAX_SINGLE_FILE, MAX_UNPACKED, MAX_ZIP, RESTORE_PLUGINS_FILE, SCHEMA_VERSION,
        allowed_backup_path, allowed_backup_path_mode, is_embedded_voice_id, is_secret_path,
        is_valid_plugin_id, pending_rust_plugins, sha256_bytes, validate_cross_migration,
        validate_manifest_mode, verify_and_prepare_file,
    },
    sync_dir,
};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::{
    collections::{BTreeMap, BTreeSet},
    fs,
    io::{Cursor, Read, Write},
    path::Path,
};

#[derive(Debug, Serialize)]
pub(crate) struct RestoreReport {
    pub schema_version: u32,
    pub app_version: String,
    pub files: usize,
    pub pending_plugins: Vec<String>,
}

#[derive(Default, Deserialize)]
pub struct BackupQuery {
    migrate: Option<String>,
}
impl BackupQuery {
    fn migration(&self) -> Result<bool, String> {
        match self.migrate.as_deref() {
            None => Ok(false),
            Some("1") => Ok(true),
            _ => Err("Поддерживается только migrate=1".into()),
        }
    }
}
const LOCAL_IDENTITY: &[&str] = &[
    "local_domain",
    "bt_name",
    "bt_devices",
    "bt_active_mac",
    "session_key",
    "password_hash",
];

fn preserve_target_identity(files: &mut [(String, Vec<u8>)], target: &Value) -> Result<(), String> {
    let (_, bytes) = files
        .iter_mut()
        .find(|f| f.0 == "settings.json")
        .ok_or("Нет настроек миграции")?;
    let mut source: Value =
        serde_json::from_slice(bytes).map_err(|_| "Некорректные настройки миграции")?;
    let source = source
        .as_object_mut()
        .ok_or("Некорректные настройки миграции")?;
    let target = target
        .as_object()
        .ok_or("Некорректная локальная идентичность")?;
    for name in LOCAL_IDENTITY {
        match target.get(*name) {
            Some(value) => {
                source.insert((*name).into(), value.clone());
            }
            None => {
                source.remove(*name);
            }
        }
    }
    *bytes = serde_json::to_vec_pretty(source).map_err(|_| "Не удалось подготовить миграцию")?;
    Ok(())
}

fn collect_root_files(data_dir: &Path, out: &mut BTreeSet<String>) {
    for name in [
        "settings.json",
        "plugins.json",
        "chatgpt-chat.json",
        "chatgpt-chat-archive.jsonl",
    ] {
        let path = data_dir.join(name);
        if fs::symlink_metadata(&path).is_ok_and(|m| m.file_type().is_file()) {
            out.insert(name.to_string());
        }
    }
    walk_dir(&data_dir.join("profile-memory"), "profile-memory", out);
    walk_dir(&data_dir.join("panel"), "panel", out);
    let pd = data_dir.join("plugins-data");
    if !fs::symlink_metadata(&pd).is_ok_and(|m| m.is_dir()) {
        return;
    }
    if let Ok(entries) = fs::read_dir(pd) {
        for entry in entries.flatten() {
            if !entry.file_type().is_ok_and(|t| t.is_file()) {
                continue;
            }
            let rel = format!("plugins-data/{}", entry.file_name().to_string_lossy());
            if allowed_backup_path(&rel) {
                out.insert(rel);
            }
        }
    }
}

fn walk_dir(dir: &Path, prefix: &str, out: &mut BTreeSet<String>) {
    walk_dir_mode(dir, prefix, out, false);
}

fn walk_dir_mode(dir: &Path, prefix: &str, out: &mut BTreeSet<String>, migration: bool) {
    if !fs::symlink_metadata(dir).is_ok_and(|m| m.is_dir()) {
        return;
    }
    let Ok(entries) = fs::read_dir(dir) else {
        return;
    };
    for entry in entries.flatten() {
        let Ok(ft) = entry.file_type() else {
            continue;
        };
        if ft.is_symlink() {
            continue;
        }
        let name = entry.file_name().to_string_lossy().to_string();
        if name.ends_with(".tmp") || name.ends_with(".old") || name.ends_with(".write") {
            continue;
        }
        let rel = format!("{prefix}/{name}");
        if ft.is_dir() {
            walk_dir_mode(&entry.path(), &rel, out, migration);
        } else if ft.is_file() && allowed_backup_path_mode(&rel, migration) {
            out.insert(rel);
        }
    }
}

fn collect_plugin_files(data_dir: &Path, out: &mut BTreeSet<String>) {
    if !fs::symlink_metadata(data_dir.join("plugins")).is_ok_and(|m| m.is_dir()) {
        return;
    }
    let Ok(entries) = fs::read_dir(data_dir.join("plugins")) else {
        return;
    };
    for entry in entries.flatten() {
        let Ok(ft) = entry.file_type() else {
            continue;
        };
        if ft.is_symlink() || !ft.is_dir() {
            continue;
        }
        let id = entry.file_name().to_string_lossy().to_string();
        if !is_valid_plugin_id(&id) || is_embedded_voice_id(&id) {
            continue;
        }
        let plugin_dir = entry.path();
        let is_lua = fs::read(plugin_dir.join("plugin.json"))
            .ok()
            .and_then(|b| serde_json::from_slice::<Value>(&b).ok())
            .is_some_and(|v| v["kind"] == "lua");
        let base = format!("plugins/{id}");
        if is_lua {
            walk_dir(&plugin_dir, &base, out);
        } else {
            let data_json = plugin_dir.join("data.json");
            if fs::symlink_metadata(&data_json).is_ok_and(|m| m.file_type().is_file()) {
                out.insert(format!("{base}/data.json"));
            }
            let data_sub = plugin_dir.join("data");
            if fs::symlink_metadata(&data_sub).is_ok_and(|m| m.file_type().is_dir()) {
                walk_dir(&data_sub, &format!("{base}/data"), out);
            }
        }
    }
}

/// Данные плагина, где лежат входы и ключи, но это не JSON: вычистить их нельзя, поэтому копия без ключей их пропускает.
fn is_plugin_payload(rel: &str) -> bool {
    rel.starts_with("plugins/") && !rel.ends_with(".json") && !rel.ends_with(".lua") && crate::secrets::is_secret_payload(rel)
}

/// Описание плагина: поле `key` в нём называет настройку, секретов там не бывает.
fn is_manifest(rel: &str) -> bool {
    rel.starts_with("plugins/") && rel.split('/').count() == 3 && rel.ends_with("/plugin.json")
}

/// JSON, которым владеет ядро и который на диске хранится зашифрованным.
fn is_core_secret_file(rel: &str) -> bool {
    matches!(rel, "settings.json" | "plugins.json")
        || (rel.starts_with("plugins-data/") && rel.ends_with(".json"))
}

fn is_sensitive_json(rel: &str) -> bool {
    is_core_secret_file(rel)
        || (rel.starts_with("plugins/") && rel.ends_with(".json"))
        || rel == "chatgpt-chat.json"
}

/// Подготовить файл для архива: плагинные не-JSON данные и нечитаемые чувствительные JSON
/// пропускаются, из остальных JSON вычищаются секреты.
fn redact_for_backup(rel: &str, bytes: Vec<u8>) -> Option<Vec<u8>> {
    if is_plugin_payload(rel) {
        log::info!("бэкап: {rel} пропущен: в нём ключи плагина");
        return None;
    }
    if !rel.ends_with(".json") || is_manifest(rel) {
        return Some(bytes);
    }
    let mut value: Value = match serde_json::from_slice(&bytes) {
        Ok(value) => value,
        Err(error) => {
            if is_sensitive_json(rel) {
                log::warn!("бэкап: {rel} пропущен: не JSON ({error})");
                return None;
            }
            return Some(bytes);
        }
    };
    crate::secrets::redact_json(&mut value);
    serde_json::to_vec(&value).ok()
}

/// Подготовить файл для архива с включённой галкой: секреты остаются открытым текстом
/// (как в старых копиях), а зашифрованные данные ядра расшифровываются.
fn include_for_backup(data_dir: &Path, rel: &str, bytes: Vec<u8>) -> Result<Option<Vec<u8>>, String> {
    if is_manifest(rel) || !rel.ends_with(".json") {
        return Ok(Some(bytes));
    }
    let mut value: Value = match serde_json::from_slice(&bytes) {
        Ok(value) => value,
        Err(error) => {
            if is_sensitive_json(rel) {
                log::warn!("бэкап: {rel} пропущен: не JSON ({error})");
                return Ok(None);
            }
            return Ok(Some(bytes));
        }
    };
    match crate::secrets::SecretBox::open_existing(data_dir).map_err(|e| e.to_string())? {
        Some(secrets) => {
            let failed = secrets.decrypt_json(&mut value);
            if failed > 0 {
                return Err(format!("Бэкап с ключами не создан: {failed} секретов в {rel} не расшифровано"));
            }
        }
        None if crate::secrets::has_encrypted(&value) => {
            return Err(format!("Бэкап с ключами не создан: нет secrets.key для {rel}"));
        }
        None => {}
    }
    serde_json::to_vec(&value).map(Some).map_err(|e| e.to_string())
}

/// Подготовить файл из архива к записи: если ключи в архив не включали, секреты из него
/// не импортируются, вместо них остаются значения с этой колонки; данные ядра снова шифруются.
fn prepare_restore_file(
    data_dir: &Path,
    rel: &str,
    bytes: &[u8],
    import_secrets: bool,
) -> Result<Option<Vec<u8>>, String> {
    if is_plugin_payload(rel) {
        return Ok(if import_secrets { Some(bytes.to_vec()) } else { None });
    }
    if !rel.ends_with(".json") || is_manifest(rel) {
        return Ok(Some(bytes.to_vec()));
    }
    let mut incoming: Value = match serde_json::from_slice(bytes) {
        Ok(value) => value,
        Err(_) if is_sensitive_json(rel) => {
            log::warn!("восстановление: {rel} пропущен: не JSON");
            return Ok(None);
        }
        Err(error) => return Err(format!("{rel}: {error}")),
    };
    let local = crate::secrets::read_decrypted(data_dir, &data_dir.join(rel)).unwrap_or(Value::Null);
    if import_secrets {
        crate::secrets::keep_local_when_secrets_empty(&local, &mut incoming);
    } else {
        crate::secrets::preserve_secrets(&local, &mut incoming);
    }
    if rel == "settings.json" {
        crate::secrets::keep_local_backup_setting(&local, &mut incoming);
    }
    if is_core_secret_file(rel) {
        let secrets = crate::secrets::SecretBox::open(data_dir).map_err(|e| e.to_string())?;
        if import_secrets {
            let failed = secrets.decrypt_json(&mut incoming);
            if failed > 0 {
                log::warn!("восстановление: {failed} чужих шифров в {rel} отброшено");
            }
        }
        secrets.encrypt_json(&mut incoming);
        return serde_json::to_vec_pretty(&incoming).map(Some).map_err(|e| e.to_string());
    }
    serde_json::to_vec_pretty(&incoming).map(Some).map_err(|e| e.to_string())
}

pub(crate) fn build_backup_archive(
    data_dir: &Path,
    plugins: Vec<BackupPlugin>,
    app_version: &str,
    model: &str,
    arch: &str,
    created_at: &str,
    include_secrets: bool,
) -> Result<Vec<u8>, String> {
    build_backup_archive_mode(
        data_dir,
        plugins,
        app_version,
        model,
        arch,
        created_at,
        include_secrets,
        false,
    )
}

fn build_backup_archive_mode(
    data_dir: &Path,
    plugins: Vec<BackupPlugin>,
    app_version: &str,
    model: &str,
    arch: &str,
    created_at: &str,
    include_secrets: bool,
    migration: bool,
) -> Result<Vec<u8>, String> {
    let result = build_backup_archive_inner(
        data_dir,
        plugins,
        app_version,
        model,
        arch,
        created_at,
        include_secrets,
        migration,
    );
    if migration {
        result.map_err(|_| "Не удалось подготовить миграционный архив".into())
    } else {
        result
    }
}

fn build_backup_archive_inner(
    data_dir: &Path,
    plugins: Vec<BackupPlugin>,
    app_version: &str,
    model: &str,
    arch: &str,
    created_at: &str,
    include_secrets: bool,
    migration: bool,
) -> Result<Vec<u8>, String> {
    if migration && (!matches!(model, "midi" | "mini3pro") || arch != "arm64") {
        return Err("Неподдерживаемая физическая модель или архитектура".into());
    }
    let mut paths = BTreeSet::new();
    collect_root_files(data_dir, &mut paths);
    collect_plugin_files(data_dir, &mut paths);
    if migration {
        for name in ["voiceprints.json", "speaker-volume"] {
            if fs::symlink_metadata(data_dir.join(name)).is_ok_and(|m| m.is_file()) {
                paths.insert(name.into());
            }
        }
        for name in ["voice-samples", "wake-replies"] {
            walk_dir_mode(&data_dir.join(name), name, &mut paths, true);
        }
    }
    if !paths.contains("settings.json") {
        return Err("Файл settings.json не найден на колонке".into());
    }
    if paths.len() > MAX_FILES {
        return Err("Слишком много файлов для резервной копии".into());
    }

    let mut manifest_files = Vec::new();
    let mut contents = Vec::new();
    let mut total = 0u64;
    for rel in paths {
        let full = data_dir.join(&rel);
        let meta = fs::symlink_metadata(&full).map_err(|e| format!("{rel}: {e}"))?;
        if !meta.is_file() {
            return Err("Недопустимый тип файла".into());
        }
        if meta.len() > MAX_SINGLE_FILE as u64 {
            return Err(format!("Файл {rel} слишком большой для бэкапа"));
        }
        let bytes = if migration {
            let mut options = fs::OpenOptions::new();
            options.read(true);
            #[cfg(unix)]
            {
                use std::os::unix::fs::OpenOptionsExt;
                options.custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK);
            }
            let file = options
                .open(&full)
                .map_err(|_| "Недопустимый файл миграции")?;
            if !file.metadata().map_err(|_| "Файл недоступен")?.is_file() {
                return Err("Недопустимый тип файла".into());
            }
            let mut bytes = Vec::new();
            file.take(MAX_SINGLE_FILE as u64 + 1)
                .read_to_end(&mut bytes)
                .map_err(|_| "Файл недоступен")?;
            bytes
        } else {
            fs::read(&full).map_err(|e| format!("{rel}: {e}"))?
        };
        if bytes.len() > MAX_SINGLE_FILE {
            return Err(format!("Файл {rel} слишком большой для бэкапа"));
        }
        let prepared = if include_secrets {
            include_for_backup(data_dir, &rel, bytes)?
        } else {
            redact_for_backup(&rel, bytes)
        };
        let Some(bytes) = prepared else { continue };
        total = total
            .checked_add(bytes.len() as u64)
            .ok_or_else(|| "Превышен размер бэкапа".to_string())?;
        if total > MAX_UNPACKED as u64 {
            return Err("Данные превышают допустимый размер бэкапа".into());
        }
        manifest_files.push(BackupFile {
            path: rel.clone(),
            sha256: sha256_bytes(&bytes),
            size: bytes.len() as u64,
        });
        contents.push((rel, bytes));
    }

    let manifest = BackupManifest {
        migration,
        format: FORMAT.into(),
        schema_version: SCHEMA_VERSION,
        app_version: app_version.into(),
        created_at: created_at.into(),
        model: model.into(),
        arch: arch.into(),
        files: manifest_files,
        plugins,
        secrets_included: include_secrets,
    };
    let manifest_bytes = serde_json::to_vec_pretty(&manifest).map_err(|e| e.to_string())?;

    let mut zip = zip::ZipWriter::new(Cursor::new(Vec::new()));
    let opts = zip::write::SimpleFileOptions::default()
        .compression_method(zip::CompressionMethod::Deflated);
    zip.start_file(MANIFEST_NAME, opts)
        .map_err(|e| e.to_string())?;
    zip.write_all(&manifest_bytes).map_err(|e| e.to_string())?;
    for (rel, bytes) in contents {
        zip.start_file(format!("{DATA_PREFIX}{rel}"), opts)
            .map_err(|e| e.to_string())?;
        zip.write_all(&bytes).map_err(|e| e.to_string())?;
    }
    let archive = zip.finish().map_err(|e| e.to_string())?.into_inner();
    if archive.len() > MAX_ZIP {
        return Err("Архив бэкапа превышает допустимый размер".into());
    }
    Ok(archive)
}

pub(crate) fn parse_and_verify_backup(
    raw: &[u8],
) -> Result<(BackupManifest, Vec<(String, Vec<u8>)>), String> {
    parse_and_verify_backup_mode(raw, false)
}

fn parse_and_verify_backup_mode(
    raw: &[u8],
    migration: bool,
) -> Result<(BackupManifest, Vec<(String, Vec<u8>)>), String> {
    let result = parse_and_verify_backup_inner(raw, migration);
    if migration {
        result.map_err(|_| "Миграционный архив не прошёл проверку".into())
    } else {
        result
    }
}

fn parse_and_verify_backup_inner(
    raw: &[u8],
    migration: bool,
) -> Result<(BackupManifest, Vec<(String, Vec<u8>)>), String> {
    if raw.len() > MAX_ZIP {
        return Err(format!("Архив бэкапа больше {} МБ", MAX_ZIP >> 20));
    }
    let mut zr = zip::ZipArchive::new(Cursor::new(raw))
        .map_err(|_| "Это не zip-архив бэкапа".to_string())?;

    let mut manifest_idx = None;
    let mut data_entries: BTreeMap<String, usize> = BTreeMap::new();
    for i in 0..zr.len() {
        let f = zr.by_index(i).map_err(|e| e.to_string())?;
        let name = f.name().replace('\\', "/");
        if f.is_dir() {
            continue;
        }
        if f.is_symlink() || !f.is_file() {
            return Err(format!("В бэкапе недопустимый файл: {name}"));
        }
        if name == MANIFEST_NAME {
            if manifest_idx.is_some() {
                return Err("В бэкапе несколько backup.json".into());
            }
            manifest_idx = Some(i);
            continue;
        }
        if let Some(rel) = name.strip_prefix(DATA_PREFIX)
            && data_entries.insert(rel.to_string(), i).is_some()
        {
            return Err(format!("Повторяющийся файл в архиве: {name}"));
        }
    }

    let manifest_idx =
        manifest_idx.ok_or_else(|| "В архиве отсутствует backup.json".to_string())?;
    let mut mf_bytes = Vec::new();
    {
        let mut mf = zr.by_index(manifest_idx).map_err(|e| e.to_string())?;
        mf.by_ref()
            .take((1 << 20) + 1)
            .read_to_end(&mut mf_bytes)
            .map_err(|e| e.to_string())?;
    }
    if mf_bytes.len() > (1 << 20) {
        return Err("Манифест бэкапа слишком большой".into());
    }
    let manifest: BackupManifest =
        serde_json::from_slice(&mf_bytes).map_err(|_| "Неверный формат backup.json".to_string())?;
    validate_manifest_mode(&manifest, migration)?;

    let mut total = 0usize;
    let mut verified = Vec::with_capacity(manifest.files.len());
    for entry in &manifest.files {
        let Some(&idx) = data_entries.get(&entry.path) else {
            return Err(format!("В архиве отсутствует файл {}", entry.path));
        };
        let mut raw_file = Vec::new();
        {
            let mut zf = zr.by_index(idx).map_err(|e| e.to_string())?;
            zf.by_ref()
                .take((MAX_SINGLE_FILE + 1) as u64)
                .read_to_end(&mut raw_file)
                .map_err(|e| e.to_string())?;
        }
        total = total
            .checked_add(raw_file.len())
            .ok_or_else(|| "Превышен размер распакованного бэкапа".to_string())?;
        if total > MAX_UNPACKED {
            return Err("Распакованный бэкап превышает допустимый размер".into());
        }
        let processed = verify_and_prepare_file(entry, &raw_file, &manifest)?;
        verified.push((entry.path.clone(), processed));
    }
    Ok((manifest, verified))
}

fn check_restore_space(data_dir: &Path, files: &[(String, Vec<u8>)]) -> Result<(), String> {
    let total_bytes: usize = files.iter().map(|(_, b)| b.len()).sum();
    let free = free_mb(data_dir);
    if free < ((total_bytes >> 20) + 2) as u64 {
        return Err(format!(
            "Мало места на колонке для восстановления: свободно {free} МБ"
        ));
    }
    Ok(())
}

pub(crate) fn apply_verified_backup(
    data_dir: &Path,
    manifest: &BackupManifest,
    files: &[(String, Vec<u8>)],
) -> Result<RestoreReport, String> {
    let pending: Vec<BackupPlugin> = pending_rust_plugins(manifest)
        .into_iter()
        .filter(|p| {
            !data_dir
                .join("plugins")
                .join(&p.id)
                .join("plugin.json")
                .is_file()
        })
        .collect();
    let marker = if pending.is_empty() {
        None
    } else {
        Some(serde_json::to_vec_pretty(&pending).map_err(|e| e.to_string())?)
    };
    let mut prepared: Vec<(String, Option<Vec<u8>>)> = Vec::new();
    for (name, data) in files {
        if let Some(bytes) = prepare_restore_file(data_dir, name, data, manifest.secrets_included)? {
            prepared.push((name.clone(), Some(bytes)));
        }
    }
    prepared.push((RESTORE_PLUGINS_FILE.to_string(), marker));
    let changes: Vec<(&str, Option<&[u8]>)> = prepared
        .iter()
        .map(|(name, data)| (name.as_str(), data.as_deref()))
        .collect();
    transaction::apply(data_dir, &changes).map_err(|e| e.to_string())?;

    Ok(RestoreReport {
        schema_version: manifest.schema_version,
        app_version: manifest.app_version.clone(),
        files: files.len(),
        pending_plugins: pending.into_iter().map(|p| p.id).collect(),
    })
}

#[cfg(test)]
pub(crate) fn apply_backup_archive(data_dir: &Path, raw: &[u8]) -> Result<RestoreReport, String> {
    let (manifest, files) = parse_and_verify_backup(raw)?;
    apply_verified_backup(data_dir, &manifest, &files)
}

pub async fn download(State(app): State<App>, Query(query): Query<BackupQuery>) -> Response {
    let migration = match query.migration() {
        Ok(v) => v,
        Err(e) => return bad(e),
    };
    let data_dir = app.data_dir.clone();
    let plugins = app.plugins.backup_plugins();
    let model = hardware::station_model().id.to_string();
    let arch = jarvis_station::arch().to_string();
    let created_at = jiff::Timestamp::now().to_string();
    let date = app.store.now().strftime("%Y-%m-%d").to_string();
    let include_secrets = migration || app.store.get().backup_include_sensitive;

    let result = tokio::task::spawn_blocking(move || {
        build_backup_archive_mode(
            &data_dir,
            plugins,
            crate::version(),
            &model,
            &arch,
            &created_at,
            include_secrets,
            migration,
        )
    })
    .await
    .map_err(|e| e.to_string())
    .and_then(|r| r);

    let bytes = match result {
        Ok(b) => b,
        Err(error) => {
            return bad(if migration {
                "Не удалось подготовить миграционный архив".into()
            } else {
                error
            });
        }
    };
    let len = bytes.len();
    let disp = format!("attachment; filename=yajarvis-backup-{date}.zip");
    Response::builder()
        .header(header::CONTENT_TYPE, "application/zip")
        .header(header::CONTENT_DISPOSITION, disp)
        .header(header::CACHE_CONTROL, "no-store")
        .header(header::CONTENT_LENGTH, len)
        .body(Body::from(bytes))
        .unwrap()
}

pub async fn restore(
    State(app): State<App>,
    Query(query): Query<BackupQuery>,
    body: Bytes,
) -> Response {
    if app.updater.family_enabled() {
        return bad("В семейном режиме используйте проверенный комплект отката Stable");
    }
    let migration = match query.migration() {
        Ok(v) => v,
        Err(e) => return bad(e),
    };
    if migration && !app.updater.can_self_update() {
        return bad("Для миграции нужен поддерживаемый автоматический перезапуск");
    }
    if app.engine.talking() || app.engine.music.playing() {
        return bad("Остановите разговор и музыку перед восстановлением бэкапа");
    }
    static RESTORING: tokio::sync::Mutex<()> = tokio::sync::Mutex::const_new(());
    let Ok(guard) = RESTORING.try_lock() else {
        return bad("Восстановление уже выполняется");
    };
    let parsed =
        tokio::task::spawn_blocking(move || parse_and_verify_backup_mode(&body, migration))
            .await
            .map_err(|e| e.to_string())
            .and_then(|r| r);
    let (manifest, files) = match parsed {
        Ok(v) => v,
        Err(error) => {
            return bad(if migration {
                "Миграционный архив не прошёл проверку".into()
            } else {
                error
            });
        }
    };
    if migration {
        if let Err(error) = validate_cross_migration(
            &manifest,
            hardware::station_model().id,
            jarvis_station::arch(),
        ) {
            return bad(error);
        }
    }

    if let Err(error) = check_restore_space(&app.data_dir, &files) {
        return bad(error);
    }
    if app.engine.talking() || app.engine.music.playing() {
        return bad("Остановите разговор и музыку перед восстановлением бэкапа");
    }
    // Complete the transaction even if the uploading client disconnects.
    tokio::spawn(async move {
        let running = app.plugins.running_ids();
        app.plugins.stop_all().await;

        let mut frozen = migration.then(|| app.store.freeze_updates());
        let target_identity = migration
            .then(|| serde_json::to_value(app.store.get()))
            .transpose();
        let target_identity = match target_identity {
            Ok(value) => value,
            Err(_) => {
                drop(frozen.take());
                for id in running {
                    app.plugins.start(&id).await;
                }
                return bad("Не удалось сохранить локальную идентичность");
            }
        };

        let data_dir = app.data_dir.clone();
        let report = tokio::task::spawn_blocking(move || {
            let mut files = files;
            if let Some(target) = target_identity {
                preserve_target_identity(&mut files, &target)?;
            }
            apply_verified_backup(&data_dir, &manifest, &files)
        })
        .await
        .map_err(|e| e.to_string())
        .and_then(|r| r);

        match report {
            Ok(report) => {
                log::info!(
                    "бэкап: восстановлено {} файлов (от версии {}, отложено плагинов: {})",
                    report.files,
                    report.app_version,
                    report.pending_plugins.len()
                );
                let will_restart = app.updater.can_self_update();
                if will_restart {
                    if let Some(frozen) = frozen.take() {
                        frozen.until_restart();
                    }
                    tokio::spawn(async move {
                        let _guard = guard;
                        tokio::time::sleep(std::time::Duration::from_millis(500)).await;
                        crate::led::release_for_exit();
                        std::process::exit(0);
                    });
                } else {
                    drop(frozen.take());
                    for id in running {
                        app.plugins.start(&id).await;
                    }
                }
                reply(
                    StatusCode::OK,
                    json!({
                        "ok": true,
                        "restarting": will_restart,
                        "schema_version": report.schema_version,
                        "app_version": report.app_version,
                        "files": report.files,
                        "pending_plugins": report.pending_plugins,
                    }),
                )
            }
            Err(error) => {
                drop(frozen.take());
                for id in running {
                    app.plugins.start(&id).await;
                }
                bad(if migration {
                    "Не удалось применить миграционный архив".into()
                } else {
                    error
                })
            }
        }
    })
    .await
    .unwrap_or_else(|e| bad(e.to_string()))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::settings::rand_hex;
    use jarvis_station::backup::BackupPlugin;

    #[test]
    fn migration_only_adds_requested_personal_files_and_preserves_target_identity() {
        let src = std::env::temp_dir().join(format!("migration-src-{}", rand_hex(6)));
        fs::create_dir_all(src.join("wake-replies")).unwrap();
        fs::create_dir_all(src.join("voice-samples")).unwrap();
        fs::write(src.join("settings.json"), br#"{"local_domain":"source","session_key":"source-session","password_hash":"source-password","bt_name":"source","bt_devices":[],"bt_active_mac":"source-mac","chatgpt":{"refresh":"synthetic-source-refresh"},"chatgpt_active":"source-active","chatgpt_accounts":[{"id":"source-active"}]}"#).unwrap();
        fs::write(src.join("voiceprints.json"), b"[]").unwrap();
        fs::write(src.join("wake-replies/recording.wav"), b"synthetic wav").unwrap();
        fs::write(src.join("voice-samples/cache.pcm"), b"synthetic pcm").unwrap();
        fs::write(src.join("speaker-volume"), b"3").unwrap();
        let ordinary = build_backup_archive(&src, vec![], "test", "midi", "arm64", "test", true).unwrap();
        let (normal, files) = parse_and_verify_backup(&ordinary).unwrap();
        assert!(!normal.migration);
        assert_eq!(files.len(), 1);
        let archive =
            build_backup_archive_mode(&src, vec![], "test", "midi", "arm64", "test", true, true).unwrap();
        assert!(parse_and_verify_backup(&archive).is_err());
        let (manifest, mut files) = parse_and_verify_backup_mode(&archive, true).unwrap();
        assert_eq!(files.len(), 5);
        let target = json!({"local_domain":"target","session_key":"target-session","password_hash":"target-password","bt_name":"target","bt_devices":[{"mac":"target-device"}],"bt_active_mac":"target-mac"});
        preserve_target_identity(&mut files, &target).unwrap();
        let settings: Value =
            serde_json::from_slice(&files.iter().find(|f| f.0 == "settings.json").unwrap().1)
                .unwrap();
        for name in LOCAL_IDENTITY {
            assert_eq!(settings[*name], target[*name]);
        }
        assert_eq!(settings["chatgpt"]["refresh"], "synthetic-source-refresh");
        assert_eq!(settings["chatgpt_active"], "source-active");
        assert_eq!(settings["chatgpt_accounts"][0]["id"], "source-active");
        let dst = std::env::temp_dir().join(format!("migration-dst-{}", rand_hex(6)));
        fs::create_dir(&dst).unwrap();
        apply_verified_backup(&dst, &manifest, &files).unwrap();
        assert_eq!(
            fs::read(dst.join("wake-replies/recording.wav")).unwrap(),
            b"synthetic wav"
        );
        let restored: Value =
            serde_json::from_slice(&fs::read(dst.join("settings.json")).unwrap()).unwrap();
        assert_eq!(restored["local_domain"], "target");
        assert_eq!(restored["chatgpt_active"], "source-active");
        fs::remove_dir_all(dst).unwrap();
        fs::remove_dir_all(src).unwrap();
    }

    #[test]
    #[cfg(unix)]
    fn migration_skips_source_symlinks_and_checks_extra_file_checksums() {
        let src = std::env::temp_dir().join(format!("migration-links-{}", rand_hex(6)));
        fs::create_dir_all(src.join("wake-replies")).unwrap();
        fs::write(src.join("settings.json"), b"{}").unwrap();
        fs::write(src.join("outside"), b"outside sentinel").unwrap();
        std::os::unix::fs::symlink(src.join("outside"), src.join("wake-replies/link.wav")).unwrap();
        std::os::unix::fs::symlink(src.join("wake-replies"), src.join("voice-samples")).unwrap();
        fs::write(src.join("wake-replies/recording.wav"), b"synthetic wav").unwrap();
        let archive =
            build_backup_archive_mode(&src, vec![], "test", "midi", "arm64", "test", true, true).unwrap();
        let (manifest, files) = parse_and_verify_backup_mode(&archive, true).unwrap();
        assert_eq!(files.len(), 2);
        let entry = manifest
            .files
            .iter()
            .find(|f| f.path.ends_with("recording.wav"))
            .unwrap();
        assert!(verify_and_prepare_file(entry, b"corrupt", &manifest).is_err());
        assert!(
            build_backup_archive_mode(&src, vec![], "test", "mini3pro", "arm64", "test", true, true)
                .is_ok()
        );
        assert!(
            build_backup_archive_mode(&src, vec![], "test", "midi", "arm", "test", true, true).is_err()
        );
        fs::remove_dir_all(src).unwrap();
    }

    #[test]
    fn backup_and_restore_roundtrip_filters_wav_and_tracks_pending_rust_plugins() {
        let src = std::env::temp_dir().join(format!("jarvis-bk-src-{}", rand_hex(6)));
        let dst = std::env::temp_dir().join(format!("jarvis-bk-dst-{}", rand_hex(6)));
        fs::create_dir_all(src.join("plugins-data")).unwrap();
        fs::create_dir_all(src.join("plugins/weather")).unwrap();
        fs::create_dir_all(src.join("plugins/youtube/data")).unwrap();
        fs::create_dir_all(src.join("plugins/training/data/wake-profiles")).unwrap();

        fs::write(
            src.join("settings.json"),
            r#"{"active":"default","city":"Москва","vol_scale":2,"place_moved":true,"openai_key":"sk-backup-secret"}"#,
        )
        .unwrap();
        fs::write(
            src.join("plugins.json"),
            r#"{"weather":{"enabled":true,"settings":{"token":"plugin-backup-secret"}},"youtube":{"enabled":true},"chatgpt":{"enabled":true}}"#,
        )
        .unwrap();
        fs::write(src.join("chatgpt-chat.json"), r#"{"profile":"Имя"}"#).unwrap();
        fs::write(
            src.join("chatgpt-chat-archive.jsonl"),
            "{\"user\":\"hi\",\"bot\":\"ok\"}\n",
        )
        .unwrap();
        fs::write(src.join("plugins-data/weather.json"), r#"{"last":"sunny","token":"lua-backup-secret"}"#).unwrap();
        fs::write(
            src.join("plugins/weather/plugin.json"),
            r#"{"id":"weather","name":"Погода","version":"1.1.0","kind":"lua","main":"main.lua","category":"info","settings":[{"key":"token","type":"secret"}]}"#,
        )
        .unwrap();
        fs::write(src.join("plugins/weather/main.lua"), "return {}").unwrap();
        fs::write(
            src.join("plugins/youtube/plugin.json"),
            r#"{"id":"youtube","name":"YouTube","version":"1.0.0","kind":"rust","main":"youtube","category":"media"}"#,
        )
        .unwrap();
        fs::write(src.join("plugins/youtube/youtube"), b"ELF-BINARY").unwrap();
        fs::write(src.join("plugins/youtube/data/cookies.txt"), "cookie=abc").unwrap();
        fs::write(
            src.join("plugins/youtube/data/account.json"),
            r#"{"name":"me","access_token":"yt-backup-secret"}"#,
        )
        .unwrap();
        fs::write(
            src.join("plugins/training/data/wake-profiles/abc.bin"),
            b"MODEL",
        )
        .unwrap();
        fs::write(src.join("plugins/training/data/pos_001.wav"), b"RIFF-AUDIO").unwrap();

        let archive = build_backup_archive(
            &src,
            vec![
                BackupPlugin {
                    id: "weather".into(),
                    kind: "lua".into(),
                    source: "newfpv/YaJarvis".into(),
                    official: true,
                    version: "1.1.0".into(),
                    enabled: true,
                    access: None,
                },
                BackupPlugin {
                    id: "youtube".into(),
                    kind: "rust".into(),
                    source: "newfpv/YaJarvis".into(),
                    official: true,
                    version: "1.0.0".into(),
                    enabled: true,
                    access: None,
                },
            ],
            "0.10.15",
            "lite",
            "arm64",
            "2026-11-22T12:00:00Z",
            false,
        )
        .unwrap();

        // В архиве нет открытых секретов ни из настроек, ни из плагинов.
        let (manifest, verified) = parse_and_verify_backup(&archive).unwrap();
        assert!(!manifest.secrets_included);
        let unpacked: String = verified
            .iter()
            .map(|(name, bytes)| format!("{name}:{}", String::from_utf8_lossy(bytes)))
            .collect();
        for secret in [
            "sk-backup-secret",
            "plugin-backup-secret",
            "lua-backup-secret",
            "yt-backup-secret",
            "cookie=abc",
        ] {
            assert!(!unpacked.contains(secret), "секрет попал в архив: {secret}");
        }

        // На колонке уже есть свои секреты: после восстановления остаются они.
        fs::create_dir_all(dst.join("plugins-data")).unwrap();
        fs::create_dir_all(dst.join("plugins/youtube/data")).unwrap();
        fs::write(dst.join("plugins/youtube/data/cookies.txt"), "local-cookie=1").unwrap();
        fs::write(
            dst.join("settings.json"),
            r#"{"city":"Старый","openai_key":"local-key","session_key":"local-session","backup_include_sensitive":true}"#,
        )
        .unwrap();
        fs::write(
            dst.join("plugins.json"),
            r#"{"weather":{"enabled":true,"settings":{"token":"local-plugin-secret"}}}"#,
        )
        .unwrap();
        fs::write(dst.join("plugins-data/weather.json"), r#"{"token":"local-lua-secret"}"#).unwrap();
        let report = apply_backup_archive(&dst, &archive).unwrap();
        assert_eq!(report.app_version, "0.10.15");
        assert_eq!(report.pending_plugins, vec!["youtube".to_string()]);
        assert!(dst.join("settings.json").is_file());
        assert!(dst.join("chatgpt-chat.json").is_file());
        assert!(dst.join("plugins/weather/main.lua").is_file());
        assert!(dst.join("plugins-data/weather.json").is_file());
        assert!(dst.join("plugins/youtube/data/account.json").is_file());
        // ELF, аудио и cookies в бэкап не попали, а локальные cookies остались.
        assert_eq!(fs::read_to_string(dst.join("plugins/youtube/data/cookies.txt")).unwrap(), "local-cookie=1");
        // Обученные слова в копии есть всегда, а описание плагина не портится.
        assert!(unpacked.contains("MODEL"));
        assert!(
            dst.join("plugins/training/data/wake-profiles/abc.bin")
                .is_file()
        );
        let weather_manifest = fs::read_to_string(dst.join("plugins/weather/plugin.json")).unwrap();
        assert!(weather_manifest.contains(r#""key":"token""#), "{weather_manifest}");
        assert!(!dst.join("plugins/youtube/youtube").exists());
        assert!(!dst.join("plugins/training/data/pos_001.wav").exists());
        // Настройки на диске зашифрованы, секреты — локальные, остальное — из бэкапа.
        let settings = crate::secrets::read_decrypted(&dst, &dst.join("settings.json")).unwrap();
        assert_eq!(settings["city"], "Москва");
        assert_eq!(settings["openai_key"], "local-key");
        assert_eq!(settings["session_key"], "local-session");
        assert_eq!(settings["backup_include_sensitive"], true);
        let raw_settings = fs::read_to_string(dst.join("settings.json")).unwrap();
        assert!(!raw_settings.contains("local-key") && !raw_settings.contains("local-session"));
        let pjson = crate::secrets::read_decrypted(&dst, &dst.join("plugins.json")).unwrap();
        // Embedded chatgpt state stripped from plugins.json.
        assert!(pjson.get("chatgpt").is_none());
        assert_eq!(pjson["youtube"]["enabled"], true);
        assert_eq!(pjson["weather"]["settings"]["token"], "local-plugin-secret");
        let raw_plugins = fs::read_to_string(dst.join("plugins.json")).unwrap();
        assert!(!raw_plugins.contains("local-plugin-secret"));
        let weather = crate::secrets::read_decrypted(&dst, &dst.join("plugins-data/weather.json")).unwrap();
        assert_eq!(weather["last"], "sunny");
        assert_eq!(weather["token"], "local-lua-secret");
        let raw_weather = fs::read_to_string(dst.join("plugins-data/weather.json")).unwrap();
        assert!(!raw_weather.contains("local-lua-secret"));
        let account: Value = serde_json::from_slice(&fs::read(dst.join("plugins/youtube/data/account.json")).unwrap()).unwrap();
        assert_eq!(account["name"], "me");
        assert_eq!(account["access_token"], "");

        let _ = fs::remove_dir_all(src);
        let _ = fs::remove_dir_all(dst);
    }

    #[test]
    fn backup_with_secrets_includes_keys_and_restores_them_encrypted() {
        let src = std::env::temp_dir().join(format!("jarvis-bk-sec-src-{}", rand_hex(6)));
        let dst = std::env::temp_dir().join(format!("jarvis-bk-sec-dst-{}", rand_hex(6)));
        fs::create_dir_all(src.join("plugins-data")).unwrap();
        fs::create_dir_all(src.join("plugins/youtube/data")).unwrap();
        // Исходные данные лежат на диске зашифрованными, как в рабочей колонке.
        crate::secrets::write_encrypted(
            &src,
            &src.join("settings.json"),
            &serde_json::json!({"active":"default","city":"Москва","openai_key":"sk-include-secret","backup_include_sensitive":false}),
            false,
        )
        .unwrap();
        crate::secrets::write_encrypted(
            &src,
            &src.join("plugins.json"),
            &serde_json::json!({"youtube":{"enabled":true,"settings":{"token":"plugin-include-secret"}}}),
            false,
        )
        .unwrap();
        crate::secrets::write_encrypted(
            &src,
            &src.join("plugins-data/weather.json"),
            &serde_json::json!({"last":"sunny","token":"lua-include-secret"}),
            true,
        )
        .unwrap();
        fs::write(
            src.join("plugins/youtube/plugin.json"),
            r#"{"id":"youtube","name":"YouTube","version":"1.0.0","kind":"rust","main":"youtube","category":"media"}"#,
        )
        .unwrap();
        fs::write(
            src.join("plugins/youtube/data/account.json"),
            r#"{"name":"me","access_token":"yt-include-secret"}"#,
        )
        .unwrap();
        fs::write(src.join("plugins/youtube/data/cookies.txt"), "cookie=abc").unwrap();

        let archive = build_backup_archive(
            &src,
            vec![],
            "0.10.15",
            "lite",
            "arm64",
            "2026-11-22T12:00:00Z",
            true,
        )
        .unwrap();
        let (manifest, verified) = parse_and_verify_backup(&archive).unwrap();
        assert!(manifest.secrets_included);
        let unpacked: String = verified
            .iter()
            .map(|(name, bytes)| format!("{name}:{}", String::from_utf8_lossy(bytes)))
            .collect();
        for secret in [
            "sk-include-secret",
            "plugin-include-secret",
            "lua-include-secret",
            "yt-include-secret",
            "cookie=abc",
        ] {
            assert!(unpacked.contains(secret), "секрета нет в архиве с включённой опцией: {secret}");
        }

        // Восстанавливаем на колонку с другим secrets.key и своими секретами:
        // ключи приходят из архива и шифруются ключом этой колонки.
        fs::create_dir_all(dst.join("plugins-data")).unwrap();
        crate::secrets::write_encrypted(
            &dst,
            &dst.join("settings.json"),
            &serde_json::json!({"city":"Старый","openai_key":"local-key","backup_include_sensitive":true}),
            false,
        )
        .unwrap();
        crate::secrets::write_encrypted(
            &dst,
            &dst.join("plugins.json"),
            &serde_json::json!({"youtube":{"settings":{"token":"local-plugin-secret"}}}),
            false,
        )
        .unwrap();
        crate::secrets::write_encrypted(
            &dst,
            &dst.join("plugins-data/weather.json"),
            &serde_json::json!({"token":"local-lua-secret"}),
            true,
        )
        .unwrap();
        apply_backup_archive(&dst, &archive).unwrap();
        let settings = crate::secrets::read_decrypted(&dst, &dst.join("settings.json")).unwrap();
        assert_eq!(settings["city"], "Москва");
        assert_eq!(settings["openai_key"], "sk-include-secret");
        assert_eq!(settings["backup_include_sensitive"], true);
        let raw_settings = fs::read_to_string(dst.join("settings.json")).unwrap();
        assert!(!raw_settings.contains("sk-include-secret"));
        let pjson = crate::secrets::read_decrypted(&dst, &dst.join("plugins.json")).unwrap();
        assert_eq!(pjson["youtube"]["settings"]["token"], "plugin-include-secret");
        let raw_plugins = fs::read_to_string(dst.join("plugins.json")).unwrap();
        assert!(!raw_plugins.contains("plugin-include-secret"));
        let weather = crate::secrets::read_decrypted(&dst, &dst.join("plugins-data/weather.json")).unwrap();
        assert_eq!(weather["token"], "lua-include-secret");
        let raw_weather = fs::read_to_string(dst.join("plugins-data/weather.json")).unwrap();
        assert!(!raw_weather.contains("lua-include-secret"));
        let account: Value = serde_json::from_slice(&fs::read(dst.join("plugins/youtube/data/account.json")).unwrap()).unwrap();
        assert_eq!(account["access_token"], "yt-include-secret");
        assert_eq!(fs::read_to_string(dst.join("plugins/youtube/data/cookies.txt")).unwrap(), "cookie=abc");

        let _ = fs::remove_dir_all(src);
        let _ = fs::remove_dir_all(dst);
    }

    #[test]
    fn backup_with_secrets_aborts_when_ciphertext_cannot_be_decrypted() {
        let src = std::env::temp_dir().join(format!("jarvis-bk-badkey-{}", rand_hex(6)));
        fs::create_dir_all(&src).unwrap();
        crate::secrets::write_encrypted(
            &src,
            &src.join("settings.json"),
            &serde_json::json!({"openai_key":"sk-secret"}),
            false,
        )
        .unwrap();
        // Подменяем ключ на другой валидный: шифр в settings.json больше не читается.
        fs::write(src.join("secrets.key"), "11".repeat(32)).unwrap();
        let error = build_backup_archive(
            &src,
            vec![],
            "0.10.15",
            "lite",
            "arm64",
            "2026-11-22T12:00:00Z",
            true,
        )
        .unwrap_err();
        assert!(error.contains("не расшифровано"), "неожиданная ошибка: {error}");
        let _ = fs::remove_dir_all(src);
    }

    #[test]
    fn restore_rejects_corrupt_checksum_and_traversal() {
        let src = std::env::temp_dir().join(format!("jarvis-bk-bad-{}", rand_hex(6)));
        fs::create_dir_all(&src).unwrap();
        fs::write(src.join("settings.json"), r#"{"active":"default"}"#).unwrap();
        let mut archive = build_backup_archive(
            &src,
            vec![],
            "0.10.15",
            "lite",
            "arm64",
            "2026-11-22T12:00:00Z",
            false,
        )
        .unwrap();
        // Flip one byte inside compressed zip stream -> parse/crc/sha must fail cleanly.
        let mid = archive.len() / 2;
        archive[mid] ^= 0xff;
        assert!(parse_and_verify_backup(&archive).is_err());

        // Reject manifest pointing outside allowlist.
        let mut bad_zip = zip::ZipWriter::new(Cursor::new(Vec::new()));
        let opts = zip::write::SimpleFileOptions::default();
        let payload = b"evil";
        let manifest = BackupManifest {
            migration: false,
            format: FORMAT.into(),
            schema_version: 1,
            app_version: "0.10.15".into(),
            created_at: "2026-11-22T12:00:00Z".into(),
            model: "lite".into(),
            arch: "arm64".into(),
            files: vec![BackupFile {
                path: "../evil".into(),
                sha256: sha256_bytes(payload),
                size: payload.len() as u64,
            }],
            plugins: vec![],
            secrets_included: false,
        };
        bad_zip.start_file(MANIFEST_NAME, opts).unwrap();
        bad_zip
            .write_all(&serde_json::to_vec(&manifest).unwrap())
            .unwrap();
        bad_zip.start_file("data/../evil", opts).unwrap();
        bad_zip.write_all(payload).unwrap();
        let raw = bad_zip.finish().unwrap().into_inner();
        assert!(parse_and_verify_backup(&raw).is_err());

        let _ = fs::remove_dir_all(src);
    }
}
