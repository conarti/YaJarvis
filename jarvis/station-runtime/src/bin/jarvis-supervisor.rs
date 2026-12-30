use jarvis_station::{
    CORE, FAILURE, NEXT, PENDING, PREVIOUS, PROBATION, Pending, atomic, family, sha256, sync_dir,
};
use std::{
    env, fs, io,
    path::{Path, PathBuf},
    process::{Child, Command, Stdio},
    sync::atomic::{AtomicBool, Ordering},
    thread,
    time::{Duration, Instant},
};

static STOP: AtomicBool = AtomicBool::new(false);

#[cfg(unix)]
extern "C" fn signal(_: libc::c_int) {
    STOP.store(true, Ordering::Relaxed);
}

fn main() -> io::Result<()> {
    let mut args = env::args_os().skip(1);
    let data = args
        .next()
        .map(PathBuf::from)
        .unwrap_or_else(|| "/data/opt/jarvisd".into());
    let runtime = args
        .next()
        .map(PathBuf::from)
        .unwrap_or_else(|| "/tmp/jarvisd".into());
    fs::create_dir_all(&runtime)?;
    #[cfg(unix)]
    unsafe {
        libc::signal(libc::SIGTERM, signal as *const () as libc::sighandler_t);
        libc::signal(libc::SIGINT, signal as *const () as libc::sighandler_t);
    }
    jarvis_station::atomic(
        &runtime.join(family::CAPABILITY),
        std::process::id().to_string().as_bytes(),
    )?;
    loop {
        match supervise(&data, &runtime) {
            Ok(()) => return Ok(()),
            Err(error) => eprintln!("jarvis-supervisor: {error}, пробую снова"),
        }
        if STOP.load(Ordering::Relaxed) {
            return Ok(());
        }
        sleep_interruptible(Duration::from_secs(10));
        if STOP.load(Ordering::Relaxed) {
            return Ok(());
        }
    }
}

/// Сколько раз за включение перезапускаем ядро из-за памяти. Если ему и вправду нужно больше,
/// бесконечные перезапуски хуже.
const RSS_RESTARTS: u32 = 3;
const CRASHES_ON_PROBATION: u32 = 3;

const DEFAULT_MAX_RSS_KB: u64 = 98_304;
const RSS_CHECK_INTERVAL: Duration = Duration::from_secs(10);
const RSS_EXCEED_LIMIT: u32 = 3;
const FAST_CRASH_UPTIME: Duration = Duration::from_secs(15);
const STABLE_UPTIME: Duration = Duration::from_secs(30);
const BACKOFF_SECS: &[u64] = &[1, 2, 4, 8, 15];

#[derive(Default)]
struct Backoff {
    step: usize,
}

impl Backoff {
    fn next_delay(&mut self, ran_for: Duration) -> Duration {
        if ran_for >= STABLE_UPTIME {
            self.step = 0;
            return Duration::from_secs(BACKOFF_SECS[0]);
        }
        let delay = Duration::from_secs(BACKOFF_SECS[self.step.min(BACKOFF_SECS.len() - 1)]);
        if ran_for < FAST_CRASH_UPTIME && self.step + 1 < BACKOFF_SECS.len() {
            self.step += 1;
        }
        delay
    }
}

fn parse_vm_rss_kb(status: &str) -> Option<u64> {
    status
        .lines()
        .find_map(|line| line.strip_prefix("VmRSS:"))
        .and_then(|rest| rest.split_whitespace().next())
        .and_then(|num| num.parse::<u64>().ok())
}

fn max_rss_kb() -> Option<u64> {
    match env::var("JARVIS_MAX_RSS_KB") {
        Ok(val) => match val.trim().parse::<u64>() {
            Ok(0) => None,
            Ok(limit) => Some(limit),
            Err(_) => Some(DEFAULT_MAX_RSS_KB),
        },
        Err(_) => Some(DEFAULT_MAX_RSS_KB),
    }
}

fn read_vm_rss_kb(pid: u32) -> Option<u64> {
    let status = fs::read_to_string(format!("/proc/{pid}/status")).ok()?;
    parse_vm_rss_kb(&status)
}

fn sleep_interruptible(d: Duration) {
    let start = Instant::now();
    while !STOP.load(Ordering::Relaxed) && start.elapsed() < d {
        thread::sleep(Duration::from_millis(100));
    }
}

/// Любой сбой посреди присмотра останавливает и само ядро: иначе через 10 секунд запустилось бы второе.
struct Core(Child);

impl Drop for Core {
    fn drop(&mut self) {
        if !matches!(self.0.try_wait(), Ok(Some(_))) {
            terminate(&mut self.0);
        }
    }
}

fn supervise(data: &Path, runtime: &Path) -> io::Result<()> {
    let binary = data.join(CORE);
    let marker = data.join(PENDING);
    let next = data.join(NEXT);
    let previous = data.join(PREVIOUS);
    let ready = runtime.join("rust.ready");
    let port_file = runtime.join("port");
    let rss_limit = max_rss_kb();
    let mut backoff = Backoff::default();
    let mut family_started = Instant::now();
    let mut memory_restarts = 0;
    let mut probation: Option<(Instant, u32)> = None;
    while !STOP.load(Ordering::Relaxed) && !data.join("disabled").exists() {
        if let Some(tx) = family::transaction(data)? {
            if data.join(family::ROLLBACK).exists()
                || tx.phase == "applying"
                || tx.phase == "restoring"
                || (tx.phase == "staged" && !marker.exists())
            {
                family::restore(data, "Family release rolled back")?;
            }
        }
        let update = if marker.exists() {
            match prepare(data) {
                Ok(update) => {
                    if update.family_release_id.is_some() {
                        if let Some(mut tx) = family::transaction(data)? {
                            tx.phase = "applying".into();
                            family::save_transaction(data, &tx)?;
                        }
                    }
                    Some(update)
                }
                Err(error) => {
                    if family::transaction(data)?
                        .is_some_and(|t| t.phase == "staged" || t.phase == "applying")
                    {
                        family::restore(data, "Family release preparation failed")?;
                    } else if !data.join(family::CONFIG).exists()
                        && (!binary.exists() || !next.exists())
                    {
                        restore(data)?;
                    }
                    record_failure(data, &error.to_string());
                    remove(&marker)?;
                    remove(&next)?;
                    None
                }
            }
        } else {
            None
        };
        remove(&ready)?;
        remove(&runtime.join(family::READY))?;
        remove(&port_file)?;
        let log = runtime.join("jarvisd.log");
        if fs::metadata(&log).is_ok_and(|m| m.len() > 1 << 20) {
            let _ = fs::rename(&log, runtime.join("jarvisd.log.1"));
        }
        let output = fs::OpenOptions::new().create(true).append(true).open(log)?;
        let mut command = Command::new(&binary);
        command
            .arg("-data")
            .arg(data)
            .arg("-mic")
            .arg(runtime.join("mic.sock"))
            .env("JARVIS_READY_PATH", &ready)
            .env("JARVIS_FAMILY_SUPERVISOR", "1")
            .env_remove("JARVIS_INSTALL_MODULE")
            .stdout(Stdio::from(output.try_clone()?))
            .stderr(Stdio::from(output));
        if let Some(module) = update.as_ref().and_then(|p| p.module.as_deref()) {
            command.env("JARVIS_INSTALL_MODULE", module);
        }
        #[cfg(target_os = "linux")]
        unsafe {
            use std::os::unix::process::CommandExt;
            let parent_pid = std::process::id() as libc::pid_t;
            command.pre_exec(move || {
                if libc::prctl(libc::PR_SET_PDEATHSIG, libc::SIGTERM) != 0 {
                    return Err(io::Error::last_os_error());
                }
                if libc::getppid() != parent_pid {
                    libc::_exit(1);
                }
                Ok(())
            });
        }
        let child_started = Instant::now();
        let mut stopped_by_us = false;
        match command.spawn() {
            Ok(child) => {
                let mut core = Core(child);
                let child = &mut core.0;
                fs::write(runtime.join("jarvisd.pid"), child.id().to_string())?;
                if let Some(pending) = update {
                    if wait_ready(child, &ready, &pending.version, pending.family_release_id)? {
                        if pending.family_release_id.is_some() {
                            remove(&marker)?;
                            sync_dir(data)?;
                            let mut tx = family::transaction(data)?
                                .ok_or_else(|| io::Error::other("Family transaction missing"))?;
                            tx.phase = "probation".into();
                            family::save_transaction(data, &tx)?;
                            family_started = Instant::now();
                            probation = None;
                        } else {
                            if let Err(error) = remove(&marker).and_then(|()| sync_dir(data)) {
                                eprintln!("jarvis-supervisor: отметка обновления осталась ({error})");
                            }
                            probation = Some((Instant::now(), 0));
                        }
                    } else {
                        terminate(child);
                        rollback(data, "Новая сборка не прошла проверку запуска")?;
                        remove(&runtime.join("jarvisd.pid"))?;
                        remove(&port_file)?;
                        continue;
                    }
                }
                let mut last_rss_check = Instant::now();
                let mut high_rss_hits = 0u32;
                while child.try_wait()?.is_none() {
                    if STOP.load(Ordering::Relaxed) || data.join("disabled").exists() {
                        stopped_by_us = true;
                        terminate(child);
                        break;
                    }
                    if let Some(limit) = rss_limit.filter(|_| memory_restarts < RSS_RESTARTS)
                        && last_rss_check.elapsed() >= RSS_CHECK_INTERVAL
                    {
                        last_rss_check = Instant::now();
                        if read_vm_rss_kb(child.id()).is_some_and(|rss| {
                            if rss > limit {
                                high_rss_hits += 1;
                                if high_rss_hits >= RSS_EXCEED_LIMIT {
                                    eprintln!("jarvis-supervisor: VmRSS {rss} кБ > лимита {limit} кБ — мягкий перезапуск");
                                    return true;
                                }
                            } else {
                                high_rss_hits = 0;
                            }
                            false
                        }) {
                            memory_restarts += 1;
                            stopped_by_us = true;
                            terminate(child);
                            break;
                        }
                    }
                    if family_started.elapsed() >= Duration::from_secs(family::PROBATION_SECS)
                        && family::transaction(data)?.is_some_and(|t| t.phase == "probation")
                    {
                        family::commit(data)?;
                    }
                    thread::sleep(Duration::from_millis(200));
                }
                if !stopped_by_us && !child.wait()?.success() {
                    if let Some(mut tx) = family::transaction(data)? {
                        if tx.phase == "probation" {
                            tx.crashes += 1;
                            family::save_transaction(data, &tx)?;
                            if tx.crashes >= 3 {
                                family::restore(data, "Family release crashed repeatedly")?;
                            }
                        }
                    } else if let Some((_, crashes)) =
                        probation.as_mut().filter(|(since, _)| since.elapsed() < PROBATION)
                    {
                        *crashes += 1;
                        if *crashes >= CRASHES_ON_PROBATION && previous.is_file() && !marker.exists() {
                            eprintln!("jarvis-supervisor: новая сборка падает, возвращаю прежнюю");
                            rollback(data, "Новая сборка падала после запуска, вернул прежнюю")?;
                            probation = None;
                        }
                    }
                }
            }
            Err(error) if update.is_some() => {
                rollback(data, &format!("Новая сборка не запустилась: {error}"))?;
            }
            Err(error) => {
                if !binary.exists() && previous.exists() && !data.join(family::CONFIG).exists() {
                    restore(data)?;
                }
                eprintln!("jarvis: {error}");
            }
        }
        remove(&runtime.join("jarvisd.pid"))?;
        remove(&port_file)?;
        if STOP.load(Ordering::Relaxed) {
            break;
        }
        sleep_interruptible(backoff.next_delay(child_started.elapsed()));
    }
    Ok(())
}

fn remove(path: &Path) -> io::Result<()> {
    match fs::remove_file(path) {
        Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(()),
        result => result,
    }
}

fn prepare(dir: &Path) -> io::Result<Pending> {
    let update: Pending =
        serde_json::from_slice(&fs::read(dir.join(PENDING))?).map_err(io::Error::other)?;
    if dir.join(family::CONFIG).exists() && update.family_release_id.is_none() {
        return Err(io::Error::other(
            "Family station requires a Stable transaction",
        ));
    }
    let current = dir.join(CORE);
    let previous = dir.join(PREVIOUS);
    let next = dir.join(NEXT);
    let candidate = if next.exists() { &next } else { &current };
    if sha256(candidate)? != update.sha256 {
        return Err(io::Error::other("SHA-256 обновления не совпал"));
    }
    if let Some(id) = update.family_release_id {
        let tx = family::transaction(dir)?
            .ok_or_else(|| io::Error::other("Family transaction missing"))?;
        if tx.release_id != id || !matches!(tx.phase.as_str(), "staged" | "applying") {
            return Err(io::Error::other("Family transaction does not match"));
        }
        family::check_snapshot(dir, id)?;
        if previous.exists() {
            remove(&previous)?;
        }
    }
    if candidate == &next {
        if current.exists() {
            if previous.exists() {
                return Err(io::Error::other("Занят файл отката"));
            }
            fs::rename(&current, &previous)?;
            sync_dir(dir)?;
        }
        fs::rename(&next, &current)?;
        sync_dir(dir)?;
    }
    Ok(update)
}

fn restore(dir: &Path) -> io::Result<()> {
    let backup = dir.join(PREVIOUS);
    if backup.is_file() {
        fs::rename(backup, dir.join(CORE))?;
        sync_dir(dir)?;
    }
    Ok(())
}

fn record_failure(dir: &Path, text: &str) {
    let _ = atomic(&dir.join(FAILURE), text.as_bytes());
}

fn rollback(dir: &Path, text: &str) -> io::Result<()> {
    if family::transaction(dir)?
        .is_some_and(|t| matches!(t.phase.as_str(), "staged" | "applying" | "probation"))
    {
        family::restore(dir, "Family release startup failed")?;
    } else {
        restore(dir)?;
    }
    record_failure(dir, text);
    remove(&dir.join(PENDING))?;
    sync_dir(dir)
}

fn wait_ready(
    child: &mut Child,
    ready: &Path,
    version: &str,
    family_id: Option<u64>,
) -> io::Result<bool> {
    let deadline = Instant::now() + Duration::from_secs(if family_id.is_some() { 120 } else { 25 });
    let expected = format!("{} {version}", child.id());
    while Instant::now() < deadline && !STOP.load(Ordering::Relaxed) {
        if child.try_wait()?.is_some() {
            return Ok(false);
        }
        if fs::read_to_string(ready).is_ok_and(|s| s == expected)
            && family_id.is_none_or(|id| {
                ready.parent().is_some_and(|p| {
                    fs::read_to_string(p.join(family::READY)).is_ok_and(|s| s == id.to_string())
                })
            })
        {
            thread::sleep(Duration::from_secs(1));
            return Ok(child.try_wait()?.is_none());
        }
        thread::sleep(Duration::from_millis(200));
    }
    Ok(false)
}

fn terminate(child: &mut Child) {
    #[cfg(unix)]
    unsafe {
        libc::kill(child.id() as libc::pid_t, libc::SIGTERM);
    }
    // Плагины ядро останавливает по одному, на каждый уходит до двух секунд.
    for _ in 0..45 {
        if child.try_wait().is_ok_and(|status| status.is_some()) {
            return;
        }
        thread::sleep(Duration::from_millis(100));
    }
    let _ = child.kill();
    let _ = child.wait();
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_vm_rss_kb_from_proc_status() {
        let sample = "Name:\tjarvisd\nVmPeak:\t  120000 kB\nVmRSS:\t   45678 kB\nThreads:\t6\n";
        assert_eq!(parse_vm_rss_kb(sample), Some(45_678));
        assert_eq!(parse_vm_rss_kb("Name:\tjarvisd\n"), None);
    }

    #[test]
    fn backoff_scales_on_fast_crashes_and_resets_after_stability() {
        let mut b = Backoff::default();
        assert_eq!(b.next_delay(Duration::from_secs(2)), Duration::from_secs(1));
        assert_eq!(b.next_delay(Duration::from_secs(2)), Duration::from_secs(2));
        assert_eq!(b.next_delay(Duration::from_secs(2)), Duration::from_secs(4));
        assert_eq!(b.next_delay(Duration::from_secs(2)), Duration::from_secs(8));
        assert_eq!(
            b.next_delay(Duration::from_secs(2)),
            Duration::from_secs(15)
        );
        assert_eq!(
            b.next_delay(Duration::from_secs(2)),
            Duration::from_secs(15)
        );
        assert_eq!(
            b.next_delay(Duration::from_secs(30)),
            Duration::from_secs(1)
        );
        assert_eq!(b.next_delay(Duration::from_secs(1)), Duration::from_secs(1));
    }

    #[cfg(unix)]
    #[test]
    fn a_failure_does_not_leave_the_core_running() {
        let child = Command::new("sleep").arg("60").spawn().unwrap();
        let pid = child.id() as libc::pid_t;
        drop(Core(child));
        assert_eq!(unsafe { libc::kill(pid, 0) }, -1, "ядро осталось без присмотра");
    }

    #[test]
    fn remove_clears_existing_port_file_and_ignores_missing() {
        let dir = env::temp_dir().join(format!("jarvis-sup-test-{}", std::process::id()));
        fs::create_dir_all(&dir).unwrap();
        let port = dir.join("port");
        assert!(remove(&port).is_ok());
        fs::write(&port, b"8088").unwrap();
        assert!(port.exists());
        assert!(remove(&port).is_ok());
        assert!(!port.exists());
        let _ = fs::remove_dir_all(&dir);
    }
    #[cfg(unix)]
    fn family_fixture() -> (PathBuf, PathBuf) {
        use std::os::unix::fs::PermissionsExt;
        static NEXT: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);
        let data = env::temp_dir().join(format!(
            "family-sup-{}-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos(),
            NEXT.fetch_add(1, std::sync::atomic::Ordering::Relaxed)
        ));
        let runtime = data.join("runtime");
        fs::create_dir_all(&runtime).unwrap();
        fs::write(
            data.join(CORE),
            b"#!/bin/sh\ntouch \"$2/disabled\"\nexit 0\n",
        )
        .unwrap();
        fs::set_permissions(data.join(CORE), fs::Permissions::from_mode(0o700)).unwrap();
        fs::write(data.join("settings.json"), b"previous-settings").unwrap();
        family::snapshot(&data, 7).unwrap();
        family::save_transaction(
            &data,
            &family::Transaction {
                release_id: 7,
                previous_release_id: 6,
                phase: "staged".into(),
                crashes: 0,
            },
        )
        .unwrap();
        (data, runtime)
    }
    #[cfg(unix)]
    fn stage_script(data: &Path, script: &str) {
        use std::os::unix::fs::PermissionsExt;
        fs::write(data.join(NEXT), script).unwrap();
        fs::set_permissions(data.join(NEXT), fs::Permissions::from_mode(0o700)).unwrap();
        family::write_json(
            &data.join(PENDING),
            &Pending {
                version: "test".into(),
                sha256: sha256(&data.join(NEXT)).unwrap(),
                module: None,
                family_release_id: Some(7),
            },
        )
        .unwrap();
    }
    #[test]
    #[cfg(unix)]
    fn family_failed_start_restores_bundle_and_quarantines() {
        let (data, runtime) = family_fixture();
        stage_script(&data, "#!/bin/sh\nexit 1\n");
        fs::write(data.join("settings.json"), b"partial-new-settings").unwrap();
        supervise(&data, &runtime).unwrap();
        assert_eq!(
            fs::read(data.join("settings.json")).unwrap(),
            b"previous-settings"
        );
        let state = family::read_state(&data).unwrap();
        assert_eq!(state.installed_release_id, 6);
        assert!(state.quarantined.contains(&7));
        assert_eq!(
            family::transaction(&data).unwrap().unwrap().phase,
            "rolled_back"
        );
        fs::remove_dir_all(data).unwrap();
    }
    #[test]
    #[cfg(unix)]
    fn family_three_crashes_after_ready_restore_previous_bundle() {
        let (data, runtime) = family_fixture();
        let script = format!(
            "#!/bin/sh\necho \"$$ test\" > '{}/rust.ready'\necho 7 > '{}/{}'\nsleep 2\nexit 1\n",
            runtime.display(),
            runtime.display(),
            family::READY
        )
        .replace("echo 7 >", "printf 7 >")
        .replace("echo \"$$ test\"", "printf \"$$ test\"");
        stage_script(&data, &script);
        supervise(&data, &runtime).unwrap();
        assert!(family::read_state(&data).unwrap().quarantined.contains(&7));
        fs::remove_dir_all(data).unwrap();
    }
    #[test]
    #[cfg(unix)]
    fn family_manual_rollback_and_interrupted_staging_are_recoverable() {
        for phase in ["committed", "staged"] {
            let (data, runtime) = family_fixture();
            let mut tx = family::transaction(&data).unwrap().unwrap();
            tx.phase = phase.into();
            family::save_transaction(&data, &tx).unwrap();
            if phase == "committed" {
                fs::write(data.join(family::ROLLBACK), b"requested").unwrap();
            }
            fs::write(data.join("settings.json"), b"new").unwrap();
            supervise(&data, &runtime).unwrap();
            assert_eq!(
                fs::read(data.join("settings.json")).unwrap(),
                b"previous-settings"
            );
            assert!(family::read_state(&data).unwrap().quarantined.contains(&7));
            fs::remove_dir_all(data).unwrap();
        }
    }

    #[test]
    #[cfg(unix)]
    fn interrupted_rollback_restores_all_files_before_starting_previous_core() {
        use std::os::unix::fs::PermissionsExt;
        let (data, runtime) = family_fixture();
        fs::write(data.join(CORE), b"#!/bin/sh\ncat \"$2/settings.json\" > \"$2/launch-observed\"\nprintf '\\n' >> \"$2/launch-observed\"\ncat \"$2/plugins/old\" >> \"$2/launch-observed\"\ntouch \"$2/disabled\"\nexit 0\n").unwrap();
        fs::set_permissions(data.join(CORE), fs::Permissions::from_mode(0o700)).unwrap();
        fs::create_dir(data.join("plugins")).unwrap();
        fs::write(data.join("plugins/old"), b"previous-plugin").unwrap();
        family::snapshot(&data, 7).unwrap();
        let mut tx = family::transaction(&data).unwrap().unwrap();
        tx.phase = "restoring".into();
        tx.crashes = 3;
        family::save_transaction(&data, &tx).unwrap();
        // The core was already restored, but settings and plugins were not.
        fs::write(data.join("settings.json"), b"new-settings").unwrap();
        fs::remove_dir_all(data.join("plugins")).unwrap();
        fs::create_dir(data.join("plugins")).unwrap();
        fs::write(data.join("plugins/new"), b"new-plugin").unwrap();
        assert!(!data.join(PENDING).exists());
        assert!(!data.join(family::ROLLBACK).exists());

        supervise(&data, &runtime).unwrap();
        assert_eq!(fs::read(data.join("launch-observed")).unwrap(), b"previous-settings\nprevious-plugin");
        assert!(!data.join("plugins/new").exists());
        assert_eq!(family::transaction(&data).unwrap().unwrap().phase, "rolled_back");
        assert!(family::read_state(&data).unwrap().quarantined.contains(&7));
        fs::remove_dir_all(data).unwrap();
    }

    #[test]
    #[cfg(unix)]
    fn legacy_without_family_metadata_starts_unchanged() {
        let (data, runtime) = family_fixture();
        fs::remove_file(data.join(family::TRANSACTION)).unwrap();
        fs::remove_dir_all(data.join(family::SNAPSHOT)).unwrap();
        assert!(!data.join(family::CONFIG).exists());
        supervise(&data, &runtime).unwrap();
        assert!(data.join("disabled").exists());
        assert_eq!(fs::read(data.join("settings.json")).unwrap(), b"previous-settings");
        assert!(!data.join(family::TRANSACTION).exists());
        assert!(!data.join(family::STATE).exists());
        fs::remove_dir_all(data).unwrap();
    }
    #[test]
    #[cfg(unix)]
    fn bad_digest_preserves_current_and_previous_images() {
        let (data, _) = family_fixture();
        stage_script(&data, "#!/bin/sh\nexit 1\n");
        fs::write(data.join(PREVIOUS), b"keep").unwrap();
        fs::write(data.join(NEXT), b"corrupted").unwrap();
        assert!(prepare(&data).is_err());
        assert_eq!(fs::read(data.join(PREVIOUS)).unwrap(), b"keep");
        assert!(data.join(CORE).is_file());
        fs::remove_dir_all(data).unwrap();
    }
    #[test]
    #[cfg(unix)]
    fn bad_family_digest_cannot_revive_unrelated_legacy_previous() {
        let (data, runtime) = family_fixture();
        let wanted = sha256(&data.join(CORE)).unwrap();
        stage_script(&data, "#!/bin/sh\nexit 1\n");
        fs::copy(data.join(CORE), data.join(PREVIOUS)).unwrap();
        fs::write(
            data.join(PREVIOUS),
            b"#!/bin/sh\ntouch \"$2/disabled\"\nexit 0\n# stale",
        )
        .unwrap();
        fs::write(data.join(NEXT), b"corrupted").unwrap();
        supervise(&data, &runtime).unwrap();
        assert_eq!(sha256(&data.join(CORE)).unwrap(), wanted);
        fs::remove_dir_all(data).unwrap();
    }
    #[test]
    #[cfg(unix)]
    fn unsigned_legacy_marker_never_swaps_a_family_install() {
        let (data, _) = family_fixture();
        let before = sha256(&data.join(CORE)).unwrap();
        fs::write(data.join(family::CONFIG), b"{}").unwrap();
        fs::write(data.join(NEXT), b"unsigned").unwrap();
        family::write_json(
            &data.join(PENDING),
            &Pending {
                version: "legacy".into(),
                sha256: sha256(&data.join(NEXT)).unwrap(),
                module: None,
                family_release_id: None,
            },
        )
        .unwrap();
        assert!(prepare(&data).is_err());
        assert_eq!(sha256(&data.join(CORE)).unwrap(), before);
        fs::remove_dir_all(data).unwrap();
    }
}
