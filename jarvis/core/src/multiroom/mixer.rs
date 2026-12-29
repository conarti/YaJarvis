//! Bounded program-audio inputs feeding one local output and one stereo stream.

use crate::mp3_stream::{Aplay, Eq as MusicEq, mini1_helper, output_command};
use std::{
    collections::VecDeque,
    io,
    path::{Path, PathBuf},
    process::Stdio,
    sync::{
        Arc, Mutex, Weak,
        atomic::{AtomicBool, Ordering},
    },
    time::{Duration, Instant},
};
use tokio::{io::AsyncWriteExt, sync::Notify};

const BLOCK_FRAMES: usize = 960;
const MUSIC_FRAMES: usize = 9_600;
const LIVE_FRAMES: usize = 3_840;
const MAX_INPUTS: usize = 8;
const TICK: Duration = Duration::from_millis(20);

#[derive(Clone, Copy, PartialEq)]
enum Source {
    Music,
    Bluetooth,
}

struct Queue {
    id: u64,
    source: Source,
    samples: VecDeque<[i16; 2]>,
}

struct Queues {
    inputs: Vec<Queue>,
    next_id: u64,
    limiter: f32,
}

impl Default for Queues {
    fn default() -> Self {
        Self {
            inputs: Vec::new(),
            next_id: 0,
            limiter: 1.0,
        }
    }
}

impl Queues {
    fn register(&mut self, source: Source) -> Result<u64, String> {
        if self.inputs.len() >= MAX_INPUTS {
            return Err("Слишком много аудиоисточников".into());
        }
        self.next_id = self.next_id.wrapping_add(1);
        let id = self.next_id;
        self.inputs.push(Queue {
            id,
            source,
            samples: VecDeque::new(),
        });
        Ok(id)
    }

    fn remove(&mut self, id: u64) {
        self.inputs.retain(|q| q.id != id);
    }

    fn clear(&mut self) {
        for input in &mut self.inputs {
            input.samples.clear();
        }
        self.limiter = 1.0;
    }

    fn queued(&self, id: u64) -> usize {
        self.inputs
            .iter()
            .find(|q| q.id == id)
            .map_or(0, |q| q.samples.len())
    }

    fn push(&mut self, id: u64, bytes: &[u8]) -> Result<bool, String> {
        if bytes.len() % 4 != 0 {
            return Err("Нужен стереозвук PCM 48 кГц S16LE".into());
        }
        let Some(q) = self.inputs.iter_mut().find(|q| q.id == id) else {
            return Err("Аудиоисточник закрыт".into());
        };
        let frames = bytes.len() / 4;
        let capacity = if q.source == Source::Bluetooth {
            LIVE_FRAMES
        } else {
            MUSIC_FRAMES
        };
        if frames > capacity {
            return Err("Слишком большой блок PCM".into());
        }
        if q.samples.len() + frames > capacity {
            if q.source == Source::Music {
                return Ok(false);
            }
            // A live source cannot wait for an old video frame to be played.
            q.samples.drain(..q.samples.len() + frames - capacity);
        }
        q.samples.extend(bytes.chunks_exact(4).map(|p| {
            [
                i16::from_le_bytes([p[0], p[1]]),
                i16::from_le_bytes([p[2], p[3]]),
            ]
        }));
        Ok(true)
    }

    fn render(&mut self, bluetooth_gain: f32) -> Option<Vec<u8>> {
        if self.inputs.iter().all(|q| q.samples.is_empty()) {
            return None;
        }
        let mut sum = vec![[0.0_f32; 2]; BLOCK_FRAMES];
        for input in &mut self.inputs {
            let gain = if input.source == Source::Bluetooth {
                bluetooth_gain
            } else {
                1.0
            };
            for frame in &mut sum {
                let Some(sample) = input.samples.pop_front() else {
                    break;
                };
                frame[0] += f32::from(sample[0]) * gain;
                frame[1] += f32::from(sample[1]) * gain;
            }
        }
        let peak = sum
            .iter()
            .flatten()
            .map(|s| s.abs())
            .fold(1.0_f32, f32::max);
        let ceiling = (32767.0 / peak).min(1.0);
        // Immediate attack prevents clipping. A gentle release avoids pumping
        // when a source pauses. One coefficient preserves the stereo image.
        self.limiter = ceiling.min(self.limiter + (1.0 - self.limiter) * 0.08);
        let mut output = Vec::with_capacity(BLOCK_FRAMES * 4);
        for sample in sum.into_iter().flatten() {
            output.extend_from_slice(
                &(sample
                    .mul_add(self.limiter, 0.0)
                    .round()
                    .clamp(-32767.0, 32767.0) as i16)
                    .to_le_bytes(),
            );
        }
        Some(output)
    }
}

struct Bus {
    engine: Weak<crate::engine::Engine>,
    data_dir: PathBuf,
    queues: Mutex<Queues>,
    changed: Notify,
    stopped: AtomicBool,
}

static BUS: Mutex<Option<Arc<Bus>>> = Mutex::new(None);

fn enabled_for(engine: &crate::engine::Engine) -> bool {
    super::mix_enabled(&engine.store)
        && !crate::bluetooth::is_source_mode()
        && !super::house::in_call()
        && !engine.timers.is_ringing()
        && !engine.is_alarm_streaming()
        && !engine.is_alarm_previewing()
        && !super::current().is_some_and(|g| g.cfg.host.is_some() && !g.is_detached())
}

fn active_bus() -> Option<Arc<Bus>> {
    if super::CHANNEL_CHECK.try_with(|_| ()).is_ok() {
        return None;
    }
    let bus = BUS.lock().unwrap().clone()?;
    (!bus.stopped.load(Ordering::Acquire) && bus.engine.upgrade().is_some_and(|e| enabled_for(&e)))
        .then_some(bus)
}

pub(crate) fn enabled() -> bool {
    active_bus().is_some()
}

pub(crate) fn init(engine: Weak<crate::engine::Engine>, data_dir: PathBuf) {
    let bus = Arc::new(Bus {
        engine,
        data_dir,
        queues: Mutex::new(Queues::default()),
        changed: Notify::new(),
        stopped: AtomicBool::new(false),
    });
    if let Some(old) = BUS.lock().unwrap().replace(bus.clone()) {
        old.stopped.store(true, Ordering::Release);
        old.changed.notify_waiters();
    }
    tokio::spawn(run(bus));
}

/// A producer owns its queue. Dropping it discards cancelled audio only from
/// that producer. Normal EOF drains queued samples before releasing the slot.
pub(crate) struct Input {
    bus: Arc<Bus>,
    id: u64,
}

impl Input {
    fn open(source: Source) -> Result<Option<Self>, String> {
        let Some(bus) = active_bus() else {
            return Ok(None);
        };
        let id = bus.queues.lock().unwrap().register(source)?;
        Ok(Some(Self { bus, id }))
    }

    pub(crate) fn music() -> Result<Option<Self>, String> {
        Self::open(Source::Music)
    }
    pub(crate) fn bluetooth() -> Result<Option<Self>, String> {
        Self::open(Source::Bluetooth)
    }

    pub(crate) fn clear(&self) {
        if let Some(input) = self
            .bus
            .queues
            .lock()
            .unwrap()
            .inputs
            .iter_mut()
            .find(|q| q.id == self.id)
        {
            input.samples.clear();
        }
        self.bus.changed.notify_waiters();
    }

    pub(crate) async fn write(&self, bytes: &[u8]) -> Result<bool, String> {
        let deadline = tokio::time::Instant::now() + Duration::from_secs(3);
        loop {
            let changed = self.bus.changed.notified();
            if self.bus.stopped.load(Ordering::Acquire)
                || !self.bus.engine.upgrade().is_some_and(|e| enabled_for(&e))
            {
                return Ok(false);
            }
            if self.bus.queues.lock().unwrap().push(self.id, bytes)? {
                self.bus.changed.notify_waiters();
                return Ok(true);
            }
            tokio::time::timeout_at(deadline, changed)
                .await
                .map_err(|_| "Микшер не принимает звук".to_string())?;
        }
    }

    pub(crate) async fn finish(&self) {
        let deadline = tokio::time::Instant::now() + Duration::from_secs(1);
        loop {
            let changed = self.bus.changed.notified();
            if self.bus.queues.lock().unwrap().queued(self.id) == 0 {
                break;
            }
            if tokio::time::timeout_at(deadline, changed).await.is_err() {
                break;
            }
        }
    }
}

impl Drop for Input {
    fn drop(&mut self) {
        self.bus.queues.lock().unwrap().remove(self.id);
        self.bus.changed.notify_waiters();
    }
}

struct Output {
    _process: Aplay,
    writer: tokio::process::ChildStdin,
    lead: Option<super::Lead>,
    eq: MusicEq,
    mono: bool,
    route: Option<String>,
}

impl Output {
    fn open(data_dir: &Path) -> io::Result<Self> {
        let helper = mini1_helper(data_dir);
        let route = crate::bluetooth::output_pcm_for(crate::bluetooth::AudioRole::Music);
        let mut process = output_command(helper.as_deref())
            .stdin(Stdio::piped())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .kill_on_drop(true)
            .spawn()?;
        let writer = process
            .stdin
            .take()
            .ok_or_else(|| io::Error::other("Нет входа микшера"))?;
        Ok(Self {
            _process: Aplay(Some(process)),
            writer,
            lead: super::Lead::connected_live(super::BUFFER),
            eq: MusicEq::new(),
            mono: helper.is_some() && route.is_none(),
            route,
        })
    }

    fn stale(&self) -> bool {
        self.route != crate::bluetooth::output_pcm_for(crate::bluetooth::AudioRole::Music)
            || self.lead.as_ref().is_some_and(super::Lead::stale)
            || (self.lead.is_none() && super::current().is_some_and(|g| g.routes_music()))
    }

    fn tail_duration(&self) -> Duration {
        self.lead
            .as_ref()
            .map_or(Duration::from_millis(320), |lead| {
                Duration::from_micros(
                    (lead.buf + lead.group.delay_us().abs() + 40_000).max(320_000) as u64,
                )
            })
    }

    async fn write(&mut self, mut bytes: Vec<u8>) -> io::Result<()> {
        if let Some(lead) = self.lead.as_mut() {
            lead.push(&bytes, &mut self.eq, self.mono, &mut self.writer)
                .await
        } else {
            self.eq.process_s16le(&mut bytes);
            if self.mono {
                bytes = bytes
                    .chunks_exact(4)
                    .flat_map(|p| {
                        let l = i16::from_le_bytes([p[0], p[1]]) as i32;
                        let r = i16::from_le_bytes([p[2], p[3]]) as i32;
                        (((l + r) / 2) as i16).to_le_bytes()
                    })
                    .collect();
            } else if self.route.is_none() {
                crate::audio::send_vqe_ref_stereo_48k(&bytes);
            }
            tokio::time::timeout(Duration::from_millis(800), self.writer.write_all(&bytes)).await?
        }
    }
}

async fn run(bus: Arc<Bus>) {
    let mut output: Option<Output> = None;
    let mut idle = Instant::now();
    let mut next = tokio::time::Instant::now();
    let mut bluetooth_gain = None;
    loop {
        if bus.stopped.load(Ordering::Acquire) {
            break;
        }
        let Some(engine) = bus.engine.upgrade() else {
            break;
        };
        if !enabled_for(&engine) {
            bus.queues.lock().unwrap().clear();
            bus.changed.notify_waiters();
            output = None;
            drop(engine);
            tokio::time::sleep(TICK).await;
            next = tokio::time::Instant::now();
            continue;
        }
        let target = engine.store.with(|s| {
            let duck = if s.alice_duck && engine.ducks_music() {
                10.0_f32.powf(-(s.alice_duck_db.clamp(6, 30) as f32) / 20.0)
            } else {
                1.0
            };
            s.bt_volume.clamp(0, 100) as f32 / 100.0 * duck
        });
        drop(engine);
        let gain = bluetooth_gain.map_or(target, |previous| {
            if target == 0.0 {
                0.0
            } else {
                previous + (target - previous) * if target < previous { 0.6 } else { 0.12 }
            }
        });
        bluetooth_gain = Some(gain);
        let pcm = bus.queues.lock().unwrap().render(gain);
        bus.changed.notify_waiters();
        if pcm.is_some() {
            idle = Instant::now();
        }
        // Continue advancing the common clock until buffered program audio
        // reached both outputs. Only the remaining silence is discarded.
        let pcm = pcm.or_else(|| {
            (output
                .as_ref()
                .is_some_and(|o| idle.elapsed() < o.tail_duration()))
            .then(|| vec![0; BLOCK_FRAMES * 4])
        });
        let Some(pcm) = pcm else {
            output = None;
            tokio::time::sleep(TICK).await;
            next = tokio::time::Instant::now();
            continue;
        };
        if output.as_ref().is_some_and(Output::stale) {
            output = None;
        }
        let result = async {
            if output.is_none() {
                output = Some(Output::open(&bus.data_dir)?);
            }
            output.as_mut().unwrap().write(pcm).await
        }
        .await;
        if let Err(error) = result {
            log::warn!("Микшер: перезапускаю аудиовыход ({error})");
            output = None;
            // Drop old video samples while retaining backpressured music.
            for input in &mut bus.queues.lock().unwrap().inputs {
                if input.source == Source::Bluetooth {
                    input.samples.clear();
                }
            }
            tokio::time::sleep(Duration::from_millis(100)).await;
            next = tokio::time::Instant::now();
        } else {
            next = (next + TICK).max(tokio::time::Instant::now());
            tokio::time::sleep_until(next).await;
        }
    }
    bus.queues.lock().unwrap().clear();
    bus.changed.notify_waiters();
}

#[cfg(test)]
mod tests {
    use super::*;

    fn pcm(left: i16, right: i16, frames: usize) -> Vec<u8> {
        [left.to_le_bytes(), right.to_le_bytes()]
            .concat()
            .repeat(frames)
    }

    fn samples(bytes: &[u8]) -> Vec<i16> {
        bytes
            .chunks_exact(2)
            .map(|p| i16::from_le_bytes([p[0], p[1]]))
            .collect()
    }

    #[test]
    fn mix_preserves_both_channels_and_bluetooth_has_its_own_level() {
        let mut queues = Queues::default();
        let music = queues.register(Source::Music).unwrap();
        let bluetooth = queues.register(Source::Bluetooth).unwrap();
        assert!(queues.push(music, &pcm(1000, -2000, BLOCK_FRAMES)).unwrap());
        assert!(
            queues
                .push(bluetooth, &pcm(4000, 6000, BLOCK_FRAMES))
                .unwrap()
        );
        let output = queues.render(0.5).unwrap();
        assert_eq!(&samples(&output)[..4], &[3000, 1000, 3000, 1000]);
    }

    #[test]
    fn stopping_one_input_preserves_the_other_and_never_replays_old_audio() {
        let mut queues = Queues::default();
        let music = queues.register(Source::Music).unwrap();
        let bluetooth = queues.register(Source::Bluetooth).unwrap();
        queues.push(music, &pcm(700, -700, BLOCK_FRAMES)).unwrap();
        queues
            .push(bluetooth, &pcm(900, 1000, BLOCK_FRAMES))
            .unwrap();
        queues.remove(bluetooth);
        assert_eq!(&samples(&queues.render(1.0).unwrap())[..2], &[700, -700]);
        assert!(queues.render(1.0).is_none());
        queues.push(music, &pcm(300, 400, BLOCK_FRAMES)).unwrap();
        assert_eq!(&samples(&queues.render(1.0).unwrap())[..2], &[300, 400]);
    }

    #[test]
    fn music_backpressure_and_live_overflow_keep_memory_and_latency_bounded() {
        let mut queues = Queues::default();
        let music = queues.register(Source::Music).unwrap();
        let bluetooth = queues.register(Source::Bluetooth).unwrap();
        queues.push(music, &pcm(1, 2, MUSIC_FRAMES)).unwrap();
        assert!(!queues.push(music, &pcm(3, 4, 1)).unwrap());
        queues.push(bluetooth, &pcm(10, 20, LIVE_FRAMES)).unwrap();
        queues.push(bluetooth, &pcm(30, 40, LIVE_FRAMES)).unwrap();
        assert_eq!(queues.queued(music), MUSIC_FRAMES);
        assert_eq!(queues.queued(bluetooth), LIVE_FRAMES);
        queues.remove(music);
        assert_eq!(&samples(&queues.render(1.0).unwrap())[..2], &[30, 40]);
    }

    #[test]
    fn sum_limits_peak_without_wrapping_or_changing_stereo_balance() {
        let mut queues = Queues::default();
        for _ in 0..2 {
            let id = queues.register(Source::Music).unwrap();
            queues.push(id, &pcm(30000, -15000, BLOCK_FRAMES)).unwrap();
        }
        let result = samples(&queues.render(1.0).unwrap());
        assert_eq!(result[0], i16::MAX);
        assert!((i32::from(result[0]) + 2 * i32::from(result[1])).abs() <= 2);
    }

    #[test]
    fn muting_bluetooth_consumes_its_queue_without_muting_music() {
        let mut queues = Queues::default();
        let music = queues.register(Source::Music).unwrap();
        let bluetooth = queues.register(Source::Bluetooth).unwrap();
        queues.push(music, &pcm(123, -456, BLOCK_FRAMES)).unwrap();
        queues
            .push(bluetooth, &pcm(30000, 30000, BLOCK_FRAMES))
            .unwrap();
        assert_eq!(&samples(&queues.render(0.0).unwrap())[..2], &[123, -456]);
        assert_eq!(queues.queued(bluetooth), 0);
        assert!(queues.render(1.0).is_none());
    }

    #[test]
    fn malformed_pcm_and_excess_inputs_are_rejected() {
        let mut queues = Queues::default();
        let id = queues.register(Source::Music).unwrap();
        assert!(queues.push(id, &[1, 2, 3]).is_err());
        for _ in 1..MAX_INPUTS {
            queues.register(Source::Music).unwrap();
        }
        assert!(queues.register(Source::Music).is_err());
        queues.clear();
        assert_eq!(queues.queued(id), 0);
        assert!(queues.render(1.0).is_none());
    }
}
