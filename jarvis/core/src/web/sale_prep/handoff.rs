//! One-time, local, owner-signed migration receipt. Never reachable from the sale UI.
//! Run before starting any engine, network sync, plugin, history writer or timer.
#[cfg(test)]
mod tests {
    use super::*;
    use ring::signature::{Ed25519KeyPair, KeyPair};

    #[test]
    fn only_a_signed_receipt_after_unlink_can_split_the_profile() {
        let d = std::env::temp_dir().join(format!("handoff-{}", crate::settings::rand_hex(8)));
        let prep = d.join("neon-prep");
        fs::create_dir_all(&prep).unwrap();
        let kp = Ed25519KeyPair::from_seed_unchecked(&[12; 32]).unwrap();
        let s = Store::open(d.join("settings.json")).unwrap();
        s.update(|p| {
            p.password_hash = "preserved-hash".into();
            p.speaker_room = "private".into();
            p.vless = "synthetic".into();
            Ok::<_, io::Error>(())
        })
        .unwrap();
        let session = s.get().session_key;
        for sub in [
            "plugins/pc-screen",
            "plugins/telegram/data",
            "plugins/vpn",
            "plugins-data",
            "profile-memory",
        ] {
            fs::create_dir_all(d.join(sub)).unwrap();
        }
        for file in [
            "voiceprints.json",
            "profile-memory/private.json",
            "plugins/pc-screen/main.lua",
            "plugins-data/telegram.json",
            "plugins-data/yandex-music.json",
            "plugins/telegram/data/private",
            "plugins/vpn/xray",
        ] {
            fs::write(d.join(file), "fixture").unwrap();
        }
        fs::write(d.join("plugins.json"), br#"{"telegram":{"settings":{"secret":"private"}},"pc-screen":{},"vpn":{"enabled":true}}"#).unwrap();
        fs::write(d.join("speaker-home.json"), br#"{"left":false,"key":null}"#).unwrap();
        apply(&d, &s, "midi").unwrap();
        assert_eq!(s.get().speaker_room, "private");
        let text = format!("{PREFIX}{}", "a".repeat(64));
        fs::write(prep.join("family-stable.json"), serde_json::to_vec(&json!({
            "schema_version":1,"model":"midi", "manifest_url":"https://api.github.com/repos/conarti/YaJarvis/releases?per_page=30",
            "public_key": STANDARD.encode(kp.public_key().as_ref())
        })).unwrap()).unwrap();
        let sign = |msg: &str| {
            fs::write(prep.join(RECEIPT), serde_json::to_vec(&json!({
            "payload": STANDARD.encode(text.as_bytes()), "signature":STANDARD.encode(kp.sign(msg.as_bytes()).as_ref())
        })).unwrap()).unwrap()
        };
        sign("not the signed action");
        assert!(apply(&d, &s, "midi").is_err());
        sign(&text);
        assert!(apply(&d, &s, "midi").is_err());
        fs::write(d.join("speaker-home.json"), br#"{"left":true,"key":null}"#).unwrap();
        assert!(apply(&d, &s, "mini3pro").is_err());
        fs::create_dir(d.join("family-stable-previous")).unwrap();
        assert!(apply(&d, &s, "midi").is_err());
        assert_eq!(s.get().session_key, session);
        assert!(d.join("plugins-data/telegram.json").exists());
        fs::remove_dir(d.join("family-stable-previous")).unwrap();
        apply(&d, &s, "midi").unwrap();
        assert_ne!(s.get().session_key, session);
        assert_eq!(s.get().vless, "synthetic");
        assert_eq!(s.get().password_hash, "preserved-hash");
        assert!(!s.get().update_auto && s.get().speaker_room.is_empty());
        for sub in [
            "plugins/pc-screen",
            "voiceprints.json",
            "plugins-data/telegram.json",
            "profile-memory",
            "plugins/telegram/data",
        ] {
            assert!(!d.join(sub).exists());
        }
        assert!(
            d.join("plugins/vpn/xray").exists()
                && d.join("plugins-data/yandex-music.json").exists()
        );
        let meta = fs::read_to_string(d.join("plugins.json")).unwrap();
        assert!(!meta.contains("private") && !meta.contains("pc-screen"));
        let session2 = s.get().session_key;
        apply(&d, &s, "midi").unwrap();
        assert_eq!(s.get().session_key, session2);
        sign(&text);
        assert!(apply(&d, &s, "midi").is_err());
        fs::remove_dir_all(d).unwrap();
    }
}
use super::{SENSITIVE_PLUGIN_KEYS, WIPE_JARVIS_ITEMS, WIPE_PLUGIN_USER_ITEMS};
use crate::{
    settings::{Store, write_atomic},
    updates::stable,
};
use base64::{Engine, engine::general_purpose::STANDARD};
use serde_json::{Value, json};
use std::{fs, io, path::Path};

const RECEIPT: &str = "move-confirmed-v1.json";
const DONE: &str = "move-complete-v1.json";
const PREFIX: &str = "neon:verified-mini3pro:split-midi:keep-ai-vpn-yandex:v1:";
const PERSONAL: &[&str] = &["pc-screen", "pc-control", "web-browser", "wake-pc"];

fn invalid() -> io::Error {
    io::Error::other("invalid family migration state")
}

fn remove(path: &Path) -> io::Result<()> {
    match fs::symlink_metadata(path) {
        Ok(m) if m.is_dir() => fs::remove_dir_all(path),
        Ok(_) => fs::remove_file(path),
        Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(()),
        Err(e) => Err(e),
    }
}

fn require_dir(path: &Path) -> io::Result<()> {
    if !fs::symlink_metadata(path)?.is_dir() {
        return Err(invalid());
    }
    Ok(())
}

pub(crate) fn apply(dir: &Path, store: &Store, model: &str) -> io::Result<()> {
    let prep = dir.join("neon-prep");
    let path = prep.join(RECEIPT);
    if !path.try_exists()? {
        return Ok(());
    }
    require_dir(&prep)?;
    let meta = fs::symlink_metadata(&path)?;
    if model != "midi" || !meta.is_file() || meta.len() > 4096 || prep.join(DONE).try_exists()? {
        return Err(invalid());
    }
    let cfg = stable::config(&prep).map_err(|_| invalid())?;
    let request: stable::Envelope = serde_json::from_slice(&fs::read(&path)?)?;
    let decode = |s: &str| STANDARD.decode(s).map_err(|_| invalid());
    let payload = decode(&request.payload)?;
    ring::signature::UnparsedPublicKey::new(&ring::signature::ED25519, decode(&cfg.public_key)?)
        .verify(&payload, &decode(&request.signature)?)
        .map_err(|_| invalid())?;
    let digest = payload
        .strip_prefix(PREFIX.as_bytes())
        .ok_or_else(invalid)?;
    if digest.len() != 64
        || !digest.iter().all(u8::is_ascii_hexdigit)
        || digest.iter().all(|c| *c == b'0')
    {
        return Err(invalid());
    }
    for blocked in [
        "speaker-group.json",
        "family-stable.json",
        "family-stable-previous",
        "family-before-manual-rollback",
        "family-stable-transaction.json",
        "family-stable-rollback",
        "family-stable-state.json",
        "family-stable-packages",
        "family-stable-manifest.json",
        "family-stable-candidate.json",
        "update-rust.json",
        "jarvisd.next-rust",
        "seed.json",
        ".restore-transaction",
    ] {
        if dir.join(blocked).try_exists()? {
            return Err(invalid());
        }
    }
    let home: Value = serde_json::from_slice(&fs::read(dir.join("speaker-home.json"))?)?;
    if home.get("left") != Some(&Value::Bool(true))
        || home.get("key") != Some(&Value::Null)
        || store.with(|v| v.password_hash.is_empty())
    {
        return Err(invalid());
    }
    let plugins = dir.join("plugins");
    require_dir(&plugins)?;
    let data = dir.join("plugins-data");
    if data.try_exists()? {
        require_dir(&data)?;
    }
    let state = dir.join("plugins.json");
    if !fs::symlink_metadata(&state)?.is_file() {
        return Err(invalid());
    }
    let mut entries: serde_json::Map<String, Value> = serde_json::from_slice(&fs::read(&state)?)?;
    for id in PERSONAL {
        entries.remove(*id);
    }
    for (id, item) in &mut entries {
        let item = item.as_object_mut().ok_or_else(invalid)?;
        if id == "yandex-music" {
            continue;
        }
        for k in SENSITIVE_PLUGIN_KEYS {
            item.remove(*k);
        }
        if id == "telegram" {
            item.insert("enabled".into(), false.into());
        }
    }
    // No writers have started yet. After an interrupted pass the same signed receipt
    // remains pending. Retrying only touches the original allowlisted data categories.
    for file in WIPE_JARVIS_ITEMS {
        if matches!(
            *file,
            "settings.json"
                | "secrets.key"
                | "panel-tls.crt"
                | "panel-tls.key"
                | "panel-tls.json"
                | "speaker-home.json"
                | "adb.lan-closed"
                | "ssh.lan-closed"
                | "mic-muted"
                | "mic-adc-cut"
        ) {
            continue;
        }
        remove(&dir.join(file))?;
    }
    for file in [
        "plugins.json.tmp",
        "plugins.json.bak",
        "chatgpt-chat.json.tmp",
        "chatgpt-chat-archive.jsonl.tmp",
        "speaker-home.json.tmp",
        "speaker-group.json.tmp",
    ] {
        remove(&dir.join(file))?
    }
    if data.try_exists()? {
        for entry in fs::read_dir(&data)? {
            let entry = entry?;
            if entry.file_name() != "yandex-music.json" {
                remove(&entry.path())?;
            }
        }
        jarvis_station::sync_dir(&data)?;
    }
    for entry in fs::read_dir(&plugins)? {
        let entry = entry?;
        let name = entry.file_name();
        let name = name.to_str().ok_or_else(invalid)?;
        if PERSONAL.contains(&name)
            || name.ends_with(".old")
            || name.ends_with(".tmp")
            || name.ends_with(".dl.zip")
        {
            remove(&entry.path())?;
        } else if name != "yandex-music" && entry.file_type()?.is_dir() {
            for item in WIPE_PLUGIN_USER_ITEMS {
                remove(&entry.path().join(item))?;
            }
            jarvis_station::sync_dir(&entry.path())?;
        }
    }
    jarvis_station::sync_dir(&plugins)?;
    write_atomic(&state, &serde_json::to_vec_pretty(&entries)?, 0o600)?;
    let home = json!({"name":"Миди","id":crate::settings::rand_hex(16),"left":true,"key":null});
    write_atomic(
        &dir.join("speaker-home.json"),
        &serde_json::to_vec(&home)?,
        0o600,
    )?;
    store.update(|old| {
        let mut clean = crate::family_profile::family_profile(old);
        clean.password_hash = old.password_hash.clone();
        clean.onboarded = true;
        clean.update_check = false;
        clean.update_auto = false;
        clean.local_domain = old.local_domain.clone();
        clean.lan_only = old.lan_only;
        *old = clean;
        Ok::<(), io::Error>(())
    })?;
    jarvis_station::sync_dir(dir)?;
    fs::rename(path, prep.join(DONE))?;
    jarvis_station::sync_dir(&prep)
}
