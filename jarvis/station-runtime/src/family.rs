//! Persistent family-release transaction. No network access and no private data in errors.
use crate::{atomic, sync_dir};
use serde::{Deserialize, Serialize};
use std::{
    collections::{BTreeMap, BTreeSet},
    fs, io,
    path::Path,
};
pub const CONFIG: &str = "family-stable.json";
pub const STATE: &str = "family-stable-state.json";
pub const TRANSACTION: &str = "family-stable-transaction.json";
pub const SNAPSHOT: &str = "family-stable-previous";
pub const PACKAGES: &str = "family-stable-packages";
pub const ROLLBACK: &str = "family-stable-rollback";
pub const READY: &str = "family-stable-ready";
pub const CAPABILITY: &str = "family-supervisor-v1";
pub const PROBATION_SECS: u64 = 600;
const SAVED: &[&str] = &[
    "jarvisd",
    "settings.json",
    "secrets.key",
    "seed.json",
    "plugins.json",
    "plugins",
    "plugins-data",
    "family-stable-manifest.json",
    "speaker-group.json",
    "speaker-home.json",
    "timers.json",
    "timers-missed.json",
    "profile-memory",
];
#[derive(Default, Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct State {
    pub highest_release_id: u64,
    #[serde(default)]
    pub highest_payload_sha256: String,
    pub installed_release_id: u64,
    pub quarantined: BTreeSet<u64>,
    #[serde(default)]
    pub error: String,
}
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Transaction {
    pub release_id: u64,
    pub previous_release_id: u64,
    pub phase: String,
    #[serde(default)]
    pub crashes: u32,
}
pub fn read_state(dir: &Path) -> io::Result<State> {
    match fs::read(dir.join(STATE)) {
        Ok(b) => serde_json::from_slice(&b).map_err(|_| io::Error::other("Invalid family state")),
        Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(State::default()),
        Err(e) => Err(e),
    }
}
pub fn save_state(dir: &Path, state: &State) -> io::Result<()> {
    write_json(&dir.join(STATE), state)
}
pub fn transaction(dir: &Path) -> io::Result<Option<Transaction>> {
    match fs::read(dir.join(TRANSACTION)) {
        Ok(b) => serde_json::from_slice(&b)
            .map(Some)
            .map_err(|_| io::Error::other("Invalid family transaction")),
        Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(None),
        Err(e) => Err(e),
    }
}
pub fn save_transaction(dir: &Path, tx: &Transaction) -> io::Result<()> {
    write_json(&dir.join(TRANSACTION), tx)
}
pub fn write_json(path: &Path, value: &impl Serialize) -> io::Result<()> {
    atomic(path, &serde_json::to_vec(value).map_err(io::Error::other)?)
}
fn copy_private(src: &Path, dst: &Path) -> io::Result<()> {
    let meta = fs::symlink_metadata(src)?;
    if meta.file_type().is_symlink() {
        return Err(io::Error::other("Snapshot contains a symlink"));
    }
    if meta.is_dir() {
        fs::create_dir_all(dst)?;
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            fs::set_permissions(dst, fs::Permissions::from_mode(0o700))?;
        }
        for entry in fs::read_dir(src)? {
            let entry = entry?;
            copy_private(&entry.path(), &dst.join(entry.file_name()))?;
        }
        sync_dir(dst)
    } else if meta.is_file() {
        fs::copy(src, dst)?;
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let mode = if meta.permissions().mode() & 0o111 != 0 {
                0o700
            } else {
                0o600
            };
            fs::set_permissions(dst, fs::Permissions::from_mode(mode))?;
        }
        fs::File::open(dst)?.sync_all()
    } else {
        Err(io::Error::other("Unsupported snapshot file"))
    }
}
fn remove_path(p: &Path) -> io::Result<()> {
    match fs::symlink_metadata(p) {
        Ok(m) if m.is_dir() => fs::remove_dir_all(p),
        Ok(_) => fs::remove_file(p),
        Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(()),
        Err(e) => Err(e),
    }
}
#[derive(Serialize, Deserialize, PartialEq, Eq)]
struct Inventory {
    release_id: u64,
    files: BTreeMap<String, String>,
    directories: BTreeSet<String>,
    #[serde(default)]
    owner: Option<String>,
}
fn inventory(root: &Path, release_id: u64) -> io::Result<Inventory> {
    fn walk(root: &Path, dir: &Path, result: &mut Inventory) -> io::Result<()> {
        for entry in fs::read_dir(dir)? {
            let path = entry?.path();
            let rel = path
                .strip_prefix(root)
                .map_err(io::Error::other)?
                .to_str()
                .ok_or_else(|| io::Error::other("Invalid snapshot path"))?
                .to_owned();
            if rel == "snapshot.json" {
                continue;
            }
            let meta = fs::symlink_metadata(&path)?;
            if meta.is_dir() {
                result.directories.insert(rel);
                walk(root, &path, result)?;
            } else if meta.is_file() {
                result.files.insert(rel, crate::sha256(&path)?);
            } else {
                return Err(io::Error::other("Unsupported snapshot file"));
            }
        }
        Ok(())
    }
    let mut result = Inventory {
        release_id,
        files: BTreeMap::new(),
        directories: BTreeSet::new(),
        // Bind recovery to the public owner key / feed / model configuration.
        // No client credential is required or read for public GitHub releases.
        owner: root
            .parent()
            .map(|p| p.join(CONFIG))
            .filter(|p| p.exists())
            .map(|p| crate::sha256(&p))
            .transpose()?,
    };
    walk(root, root, &mut result)?;
    Ok(result)
}
pub fn snapshot(dir: &Path, release_id: u64) -> io::Result<()> {
    save_bundle(dir, release_id, SNAPSHOT)
}

pub fn before_manual_rollback(dir: &Path, release_id: u64) -> io::Result<()> {
    save_bundle(dir, release_id, "family-before-manual-rollback")
}

fn save_bundle(dir: &Path, release_id: u64, name: &str) -> io::Result<()> {
    let tmp = dir.join(format!("{name}.tmp"));
    remove_path(&tmp)?;
    fs::create_dir(&tmp)?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        fs::set_permissions(&tmp, fs::Permissions::from_mode(0o700))?;
    }
    for name in SAVED {
        if dir.join(name).exists() {
            copy_private(&dir.join(name), &tmp.join(name))?;
        }
    }
    write_json(&tmp.join("snapshot.json"), &inventory(&tmp, release_id)?)?;
    sync_dir(&tmp)?;
    remove_path(&dir.join(name))?;
    fs::rename(tmp, dir.join(name))?;
    sync_dir(dir)
}
pub fn check_snapshot(dir: &Path, release_id: u64) -> io::Result<()> {
    let root = dir.join(SNAPSHOT);
    let expected: Inventory =
        serde_json::from_slice(&fs::read(root.join("snapshot.json"))?).map_err(io::Error::other)?;
    if expected.release_id != release_id
        || !expected.files.contains_key("jarvisd")
        || inventory(&root, release_id)? != expected
    {
        return Err(io::Error::other("Family snapshot does not match"));
    }
    Ok(())
}

pub fn restore(dir: &Path, reason: &str) -> io::Result<()> {
    restore_with(dir, reason, |_| Ok(()))
}

fn restore_with(
    dir: &Path,
    reason: &str,
    mut after_file: impl FnMut(&str) -> io::Result<()>,
) -> io::Result<()> {
    let mut tx = transaction(dir)?.ok_or_else(|| io::Error::other("Family transaction missing"))?;
    check_snapshot(dir, tx.release_id)?;
    let mut state = read_state(dir)?;
    // Persist recovery intent before touching any live file. An automatic
    // probation rollback has no manual ROLLBACK marker to survive interruption.
    tx.phase = "restoring".into();
    save_transaction(dir, &tx)?;
    let src = dir.join(SNAPSHOT);
    // Keep the source intact so recovery can be retried after power loss.
    for name in SAVED {
        let staged = dir.join(format!("{name}.family-restore"));
        remove_path(&staged)?;
        if src.join(name).exists() {
            copy_private(&src.join(name), &staged)?;
        }
        remove_path(&dir.join(name))?;
        if staged.exists() {
            fs::rename(staged, dir.join(name))?;
        }
        after_file(name)?;
    }
    state.installed_release_id = tx.previous_release_id;
    state.quarantined.insert(tx.release_id);
    state.error = reason.into();
    save_state(dir, &state)?;
    for name in [crate::PENDING, crate::NEXT, crate::PREVIOUS, ROLLBACK] {
        remove_path(&dir.join(name))?;
    }
    tx.phase = "rolled_back".into();
    save_transaction(dir, &tx)?;
    sync_dir(dir)
}
pub fn commit(dir: &Path) -> io::Result<()> {
    let mut tx = transaction(dir)?.ok_or_else(|| io::Error::other("Family transaction missing"))?;
    let mut state = read_state(dir)?;
    state.installed_release_id = tx.release_id;
    state.error.clear();
    save_state(dir, &state)?;
    tx.phase = "committed".into();
    save_transaction(dir, &tx)
}
#[cfg(test)]
mod tests {
    use super::*;
    fn root() -> std::path::PathBuf {
        static NEXT: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);
        let p = std::env::temp_dir().join(format!(
            "family-{}-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos(),
            NEXT.fetch_add(1, std::sync::atomic::Ordering::Relaxed)
        ));
        fs::create_dir(&p).unwrap();
        p
    }
    #[test]
    fn restores_complete_bundle_and_quarantines_without_touching_other_data() {
        let p = root();
        fs::write(p.join("jarvisd"), b"old").unwrap();
        fs::write(p.join("settings.json"), b"old-settings").unwrap();
        fs::create_dir(p.join("plugins")).unwrap();
        fs::write(p.join("plugins/old"), b"old-plugin").unwrap();
        fs::write(p.join("unrelated"), b"keep").unwrap();
        snapshot(&p, 9).unwrap();
        save_transaction(
            &p,
            &Transaction {
                release_id: 9,
                previous_release_id: 8,
                phase: "applying".into(),
                crashes: 0,
            },
        )
        .unwrap();
        fs::write(p.join("jarvisd"), b"new").unwrap();
        fs::write(p.join("plugins/new"), b"new").unwrap();
        restore(&p, "startup failed").unwrap();
        assert_eq!(fs::read(p.join("jarvisd")).unwrap(), b"old");
        assert!(!p.join("plugins/new").exists());
        assert_eq!(fs::read(p.join("unrelated")).unwrap(), b"keep");
        assert!(read_state(&p).unwrap().quarantined.contains(&9));
        restore(&p, "retry").unwrap();
        fs::remove_dir_all(p).unwrap();
    }
    #[test]
    fn corrupt_state_is_an_error_and_legacy_pending_remains_readable() {
        let p = root();
        fs::write(p.join(STATE), b"invalid").unwrap();
        assert!(read_state(&p).is_err());
        let old: crate::Pending = serde_json::from_str(r#"{"version":"1","sha256":"a"}"#).unwrap();
        assert!(old.family_release_id.is_none());
        fs::remove_dir_all(p).unwrap();
    }
    #[test]
    fn corrupt_snapshot_cannot_modify_live_bundle() {
        let p = root();
        fs::write(p.join("jarvisd"), b"old").unwrap();
        fs::write(p.join("settings.json"), b"old").unwrap();
        snapshot(&p, 9).unwrap();
        save_transaction(
            &p,
            &Transaction {
                release_id: 9,
                previous_release_id: 8,
                phase: "applying".into(),
                crashes: 0,
            },
        )
        .unwrap();
        fs::write(p.join("jarvisd"), b"new").unwrap();
        fs::write(p.join(SNAPSHOT).join("settings.json"), b"corrupted").unwrap();
        assert!(restore(&p, "fail").is_err());
        assert_eq!(fs::read(p.join("jarvisd")).unwrap(), b"new");
        fs::remove_dir_all(p).unwrap();
    }
    #[test]
    fn commit_keeps_snapshot_and_allows_explicit_rollback() {
        let p = root();
        fs::write(p.join("jarvisd"), b"old").unwrap();
        snapshot(&p, 9).unwrap();
        save_transaction(
            &p,
            &Transaction {
                release_id: 9,
                previous_release_id: 8,
                phase: "probation".into(),
                crashes: 0,
            },
        )
        .unwrap();
        commit(&p).unwrap();
        assert_eq!(read_state(&p).unwrap().installed_release_id, 9);
        assert!(check_snapshot(&p, 9).is_ok());
        restore(&p, "manual").unwrap();
        assert_eq!(read_state(&p).unwrap().installed_release_id, 8);
        fs::remove_dir_all(p).unwrap();
    }
    #[test]
    fn snapshot_cannot_cross_households_or_replace_manual_rescue() {
        let p = std::env::temp_dir().join(format!("family-owner-{}", std::process::id()));
        fs::create_dir(&p).unwrap();
        fs::write(p.join("jarvisd"), b"old").unwrap();
        fs::write(p.join(CONFIG), b"first-public-owner-config").unwrap();
        snapshot(&p, 17).unwrap();
        fs::write(p.join("jarvisd"), b"new").unwrap();
        before_manual_rollback(&p, 17).unwrap();
        assert_eq!(
            fs::read(p.join("family-before-manual-rollback/jarvisd")).unwrap(),
            b"new"
        );
        check_snapshot(&p, 17).unwrap();
        fs::write(p.join("family-stable-client.pem"), b"ignored-legacy-identity").unwrap();
        check_snapshot(&p, 17).unwrap();
        fs::remove_file(p.join("family-stable-client.pem")).unwrap();
        check_snapshot(&p, 17).unwrap();
        fs::write(p.join(CONFIG), b"second-public-owner-config").unwrap();
        assert!(check_snapshot(&p, 17).is_err());
        assert_eq!(fs::read(p.join("jarvisd")).unwrap(), b"new");
        fs::remove_dir_all(p).unwrap();
    }

    #[test]
    fn interrupted_probation_rollback_is_journaled_and_can_resume() {
        let p = root();
        fs::write(p.join("jarvisd"), b"old-core").unwrap();
        fs::write(p.join("settings.json"), b"old-settings").unwrap();
        fs::create_dir(p.join("plugins")).unwrap();
        fs::write(p.join("plugins/old"), b"old-plugin").unwrap();
        snapshot(&p, 9).unwrap();
        save_transaction(&p, &Transaction {
            release_id: 9, previous_release_id: 8, phase: "probation".into(), crashes: 3,
        }).unwrap();
        fs::write(p.join("jarvisd"), b"new-core").unwrap();
        fs::write(p.join("settings.json"), b"new-settings").unwrap();
        fs::write(p.join("plugins/new"), b"new-plugin").unwrap();
        assert!(!p.join(ROLLBACK).exists());

        // Fail after replacing the first live entry, as a stopped supervisor or
        // an I/O failure would. This must remain recognizable on the next boot.
        let result = restore_with(&p, "crash recovery", |name| {
            assert_eq!(name, "jarvisd");
            assert_eq!(transaction(&p).unwrap().unwrap().phase, "restoring");
            Err(io::Error::other("synthetic interruption"))
        });
        assert!(result.is_err());
        assert_eq!(fs::read(p.join("jarvisd")).unwrap(), b"old-core");
        assert_eq!(fs::read(p.join("settings.json")).unwrap(), b"new-settings");
        assert_eq!(transaction(&p).unwrap().unwrap().phase, "restoring");
        check_snapshot(&p, 9).unwrap();

        restore(&p, "retry").unwrap();
        assert_eq!(fs::read(p.join("settings.json")).unwrap(), b"old-settings");
        assert!(!p.join("plugins/new").exists());
        assert_eq!(fs::read(p.join("plugins/old")).unwrap(), b"old-plugin");
        assert_eq!(transaction(&p).unwrap().unwrap().phase, "rolled_back");
        assert_eq!(read_state(&p).unwrap().installed_release_id, 8);
        assert!(read_state(&p).unwrap().quarantined.contains(&9));
        fs::remove_dir_all(p).unwrap();
    }
}
