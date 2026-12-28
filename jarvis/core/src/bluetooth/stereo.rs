//! Ретрансляция входящего Bluetooth A2DP-потока в стереопару или группу колонок.

use crate::mp3_stream::{Aplay, Eq as MusicEq, mini1_helper, output_command};
use std::path::{Path, PathBuf};
use std::process::Stdio;
use std::sync::Weak;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant};
use tokio::io::AsyncReadExt;

const LOW_LATENCY_BUF_US: i64 = 90_000;
const STABLE_BUF_US: i64 = 260_000;
const CHUNK_BYTES: usize = 3840;

static RELAY_ACTIVE: AtomicBool = AtomicBool::new(false);

pub(crate) fn is_relay_active() -> bool {
    RELAY_ACTIVE.load(Ordering::Acquire)
}

#[cfg(unix)]
fn pcm0p_status() -> String {
    std::fs::read_to_string("/proc/asound/card0/pcm0p/sub0/status").unwrap_or_default()
}

#[cfg(unix)]
fn clear_stale_dmix_ipc_if_closed() {
    if pcm0p_status().trim() == "closed" {
        let _ = std::process::Command::new("ipcrm")
            .args(["-M", "0x00000400", "-M", "0x00000401", "-S", "0x00000400"])
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status();
    }
}

#[cfg(unix)]
fn prime_bluetooth_dmix_period() {
    use std::io::Write;
    let aplay = if Path::new("/usr/bin/aplay").exists() { "/usr/bin/aplay" } else { "aplay" };
    /* Один период нулей (1920 байт = 10 мс) переводит slave-таймер Amlogic dmix в RUNNING до старта bluealsa-aplay. */
    if let Ok(mut child) = std::process::Command::new(aplay)
        .args(["-q", "-D", "bluetooth", "-t", "raw", "-f", "S16_LE", "-c", "2", "-r", "48000"])
        .stdin(Stdio::piped())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
    {
        if let Some(mut stdin) = child.stdin.take() {
            let _ = stdin.write_all(&[0u8; 7680]);
        }
        let deadline = Instant::now() + Duration::from_millis(600);
        loop {
            if let Ok(Some(_)) = child.try_wait() {
                break;
            }
            if Instant::now() >= deadline {
                unsafe { libc::kill(child.id() as libc::pid_t, libc::SIGINT) };
                std::thread::sleep(Duration::from_millis(80));
                let _ = child.kill();
                let _ = child.wait();
                break;
            }
            std::thread::sleep(Duration::from_millis(20));
        }
    }
}

#[cfg(unix)]
fn stop_bluealsa_aplay_clean() {
    let _ = std::process::Command::new("killall")
        .args(["-q", "-INT", "bluealsa-aplay"])
        .output();
    for _ in 0..8 {
        std::thread::sleep(Duration::from_millis(25));
        if !super::has_running_comm(&["bluealsa-aplay"]) {
            break;
        }
    }
    if super::has_running_comm(&["bluealsa-aplay"]) {
        let _ = std::process::Command::new("killall")
            .args(["-q", "-TERM", "bluealsa-aplay"])
            .output();
        std::thread::sleep(Duration::from_millis(50));
    }
    clear_stale_dmix_ipc_if_closed();
}

#[cfg(unix)]
fn stop_system_bluealsa_aplay() {
    RELAY_ACTIVE.store(true, Ordering::Release);
    stop_bluealsa_aplay_clean();
}

#[cfg(unix)]
pub(crate) fn restore_system_bluealsa_aplay(bt_vol: i64) {
    RELAY_ACTIVE.store(false, Ordering::Release);
    if super::is_source_mode() {
        return;
    }
    clear_stale_dmix_ipc_if_closed();
    if pcm0p_status().trim() == "closed" {
        prime_bluetooth_dmix_period();
    }
    /* Запускаем демон напрямую через start-stop-daemon, минуя S53bluealsa-aplay с его бесконечным aplay /dev/zero. */
    if Path::new("/usr/bin/bluealsa-aplay").exists() && !super::has_running_comm(&["bluealsa-aplay"]) {
        let _ = std::process::Command::new("start-stop-daemon")
            .args([
                "-S",
                "-b",
                "-x",
                "/usr/bin/bluealsa-aplay",
                "-n",
                "bluealsa-aplay",
                "--",
                "-D",
                "bluetooth",
                "-M",
                "disable",
                "-S",
            ])
            .output();
        crate::speakervol::apply_bluetooth_volume(bt_vol);
    }
}

#[cfg(unix)]
pub(crate) fn heal_dmix_on_boot(bt_vol: i64) {
    let st = pcm0p_status();
    let wedged_prepared = st.contains("state: PREPARED") && st.contains("trigger_time: 0.000000000");
    if wedged_prepared || st.trim() == "closed" {
        if wedged_prepared {
            log::warn!("аудиовыход: обнаружен застрявший в PREPARED буфер dmix, перезапускаю");
        }
        stop_bluealsa_aplay_clean();
        let _ = std::process::Command::new("killall")
            .args(["-q", "-INT", "aplay"])
            .output();
        std::thread::sleep(Duration::from_millis(80));
        clear_stale_dmix_ipc_if_closed();
        restore_system_bluealsa_aplay(bt_vol);
    }
}

#[cfg(unix)]
struct SystemAplayGuard {
    active: bool,
    store: crate::settings::Store,
}

#[cfg(unix)]
impl SystemAplayGuard {
    async fn acquire(store: crate::settings::Store) -> Self {
        let _ = tokio::task::spawn_blocking(stop_system_bluealsa_aplay).await;
        tokio::time::sleep(Duration::from_millis(120)).await;
        Self { active: true, store }
    }

    async fn release(&mut self) {
        if !self.active {
            return;
        }
        self.active = false;
        let bt_vol = self.store.with(|s| s.bt_volume);
        let _ = tokio::task::spawn_blocking(move || restore_system_bluealsa_aplay(bt_vol)).await;
    }
}

#[cfg(unix)]
impl Drop for SystemAplayGuard {
    fn drop(&mut self) {
        if self.active {
            self.active = false;
            let bt_vol = self.store.with(|s| s.bt_volume);
            std::thread::spawn(move || restore_system_bluealsa_aplay(bt_vol));
        }
    }
}

fn should_relay(e: &crate::engine::Engine) -> bool {
    !super::is_source_mode()
        && e.store.with(|s| s.bt_stereo_enabled)
        && crate::multiroom::can_route_bt()
        && e.music.phone.audio_streaming()
        && !e.music.local_playing()
        && !crate::multiroom::house::in_call()
}

fn apply_gain_and_duck(pcm: &mut [u8], base_gain: f32, target_duck: f32, cur_duck: &mut f32) {
    let alpha = if target_duck < *cur_duck { 0.0025 } else { 0.0006 };
    for frame in pcm.chunks_exact_mut(4) {
        *cur_duck += (target_duck - *cur_duck) * alpha;
        let g = base_gain * *cur_duck;
        if (g - 1.0).abs() < 0.002 {
            continue;
        }
        let l = i16::from_le_bytes([frame[0], frame[1]]) as f32;
        let r = i16::from_le_bytes([frame[2], frame[3]]) as f32;
        let ls = (l * g).round().clamp(-32767.0, 32767.0) as i16;
        let rs = (r * g).round().clamp(-32767.0, 32767.0) as i16;
        frame[0..2].copy_from_slice(&ls.to_le_bytes());
        frame[2..4].copy_from_slice(&rs.to_le_bytes());
    }
}

#[cfg(unix)]
fn spawn_bluealsa_capture(mac: Option<&str>) -> std::io::Result<tokio::process::Child> {
    let arecord = if Path::new("/usr/bin/arecord").exists() {
        "/usr/bin/arecord"
    } else {
        "arecord"
    };
    let dev = match mac {
        Some(m) if !m.is_empty() => format!("bluealsa:DEV={m},PROFILE=a2dp"),
        _ => "bluealsa:PROFILE=a2dp".to_string(),
    };
    let mut cmd = tokio::process::Command::new(arecord);
    cmd.args([
        "-q",
        "-D",
        &dev,
        "-t",
        "raw",
        "-f",
        "S16_LE",
        "-r",
        "48000",
        "-c",
        "2",
        "--buffer-time=80000",
        "--period-time=20000",
    ])
    .stdin(Stdio::null())
    .stdout(Stdio::piped())
    .stderr(Stdio::null())
    .kill_on_drop(true);
    cmd.spawn()
}

pub(crate) async fn watch(engine: Weak<crate::engine::Engine>, data_dir: PathBuf) {
    #[cfg(not(unix))]
    {
        let _ = (engine, data_dir);
    }
    #[cfg(unix)]
    {
        let helper = mini1_helper(&data_dir);
        loop {
            tokio::time::sleep(Duration::from_millis(250)).await;
            let Some(e) = engine.upgrade() else { break };
            if !should_relay(&e) {
                continue;
            }
            let store = e.store.clone();
            drop(e);

            /* Освобождаем PCM-поток bluealsa от системного bluealsa-aplay, чтобы раздавать оба канала синхронно через multiroom::Lead. */
            let mut guard = SystemAplayGuard::acquire(store.clone()).await;
            log::info!("Bluetooth стереопара: запущена трансляция на две колонки");

            while let Some(e) = engine.upgrade() {
                if !should_relay(&e) {
                    break;
                }
                let mac = super::media::active_sink_mac();
                let mut capture = match spawn_bluealsa_capture(mac.as_deref()) {
                    Ok(c) => c,
                    Err(err) => {
                        log::warn!("Bluetooth стереопара: не удалось открыть захват bluealsa ({err})");
                        break;
                    }
                };
                let Some(mut reader) = capture.stdout.take() else {
                    break;
                };
                drop(e);

                let mut aplay_guard: Option<Aplay> = None;
                let mut aplay_stdin: Option<tokio::process::ChildStdin> = None;
                let mut lead: Option<crate::multiroom::Lead> = None;
                let mut eq = MusicEq::new();
                let mut cur_duck = 1.0_f32;
                let mut low_lat_cur = store.with(|s| s.bt_stereo_low_latency);
                let mut carry = Vec::<u8>::with_capacity(CHUNK_BYTES + 4);
                let mut read_buf = [0u8; CHUNK_BYTES];
                let mut idle_since: Option<Instant> = None;

                loop {
                    let Some(e) = engine.upgrade() else { break };
                    if !should_relay(&e) {
                        break;
                    }
                    let (low_lat, bt_vol, duck_on, duck_db) = e.store.with(|s| {
                        (s.bt_stereo_low_latency, s.bt_volume, s.alice_duck, s.alice_duck_db)
                    });
                    let want_duck = duck_on && e.ducks_music();
                    drop(e);

                    if low_lat != low_lat_cur || lead.as_ref().is_some_and(crate::multiroom::Lead::stale) {
                        if let (Some(mut l), Some(w)) = (lead.take(), aplay_stdin.as_mut()) {
                            let _ = l.finish(w).await;
                        }
                        low_lat_cur = low_lat;
                    }

                    match tokio::time::timeout(Duration::from_millis(160), reader.read(&mut read_buf)).await {
                        Ok(Ok(0)) | Ok(Err(_)) => {
                            if let (Some(mut l), Some(w)) = (lead.take(), aplay_stdin.as_mut()) {
                                let _ = l.finish(w).await;
                            }
                            break;
                        }
                        Err(_) => {
                            /* Источник временно не шлёт RTP-пакеты: доигрываем хвост очереди без накопления задержки. */
                            if let (Some(mut l), Some(w)) = (lead.take(), aplay_stdin.as_mut()) {
                                let _ = l.finish(w).await;
                            }
                            let since = *idle_since.get_or_insert_with(Instant::now);
                            if since.elapsed() >= Duration::from_millis(400) {
                                aplay_stdin = None;
                                aplay_guard = None;
                            }
                            continue;
                        }
                        Ok(Ok(n)) => {
                            idle_since = None;
                            carry.extend_from_slice(&read_buf[..n]);
                            let aligned = carry.len() & !3;
                            if aligned == 0 {
                                continue;
                            }
                            if lead.is_none() {
                                let buf_us = if low_lat_cur { LOW_LATENCY_BUF_US } else { STABLE_BUF_US };
                                lead = crate::multiroom::Lead::connected_with_buffer(buf_us);
                                if lead.is_none() {
                                    break;
                                }
                            }
                            if aplay_stdin.is_none() {
                                match output_command(helper.as_deref())
                                    .stdin(Stdio::piped())
                                    .stdout(Stdio::null())
                                    .stderr(Stdio::null())
                                    .spawn()
                                {
                                    Ok(mut child) => {
                                        aplay_stdin = child.stdin.take();
                                        aplay_guard = Some(Aplay(Some(child)));
                                    }
                                    Err(err) => {
                                        log::warn!("Bluetooth стереопара: ошибка запуска aplay ({err})");
                                        break;
                                    }
                                }
                            }
                            let base_gain = (bt_vol.clamp(10, 100) as f32) / 100.0;
                            let target_duck = if want_duck {
                                10.0_f32.powf(-(duck_db.clamp(6, 30) as f32) / 20.0)
                            } else {
                                1.0
                            };
                            apply_gain_and_duck(&mut carry[..aligned], base_gain, target_duck, &mut cur_duck);

                            let mono = helper.is_some();
                            let mut write_failed = false;
                            if let (Some(l), Some(w)) = (lead.as_mut(), aplay_stdin.as_mut())
                                && l.push(&carry[..aligned], &mut eq, mono, w).await.is_err()
                            {
                                write_failed = true;
                            }
                            carry.drain(..aligned);
                            if write_failed {
                                lead = None;
                                aplay_stdin = None;
                                aplay_guard = None;
                            }
                        }
                    }
                }

                drop(aplay_stdin);
                drop(aplay_guard);
                let _ = capture.kill().await;
                tokio::time::sleep(Duration::from_millis(120)).await;
                if engine.upgrade().is_some_and(|e| should_relay(&e)) {
                    tokio::time::sleep(Duration::from_millis(250)).await;
                }
            }

            guard.release().await;
            log::info!("Bluetooth стереопара: возврат на прямой локальный вывод");
        }
    }
}
