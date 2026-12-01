//! Scene sound decoding, mixing and Pulse output.
#![allow(dead_code)]

/// Interleaved stereo PCM is shared between voices; each voice has its own cursor.
use std::sync::Arc;
use std::io::{Read, Write};
use ffmpeg_next as ff;
use std::sync::atomic::{AtomicBool, AtomicU8, AtomicU64, Ordering};
use std::thread::JoinHandle;

const MAX_VOICES: usize = 32;
const MAX_RANDOM_FILES: usize = 8;
const SAMPLE_RATE: u64 = 48_000;
const MAX_RANDOM_DELAY_SECS: f32 = 600.0;
const MAX_COMPRESSED: usize = 16 * 1024 * 1024;
const MAX_SAMPLES: usize = 60 * 48000 * 2;
const TOTAL_COMPRESSED: usize = 32 * 1024 * 1024;
const TOTAL_PCM_SAMPLES: usize = 32 * 1024 * 1024 / 2;

// Lifecycle status is reported separately from control acknowledgements.
// In particular, an echo of 'r' does not mean the audio server is connected.
const AUDIO_LOADING: u8 = 0;
const AUDIO_PREPARED: u8 = 1;
const AUDIO_STREAMING: u8 = 2;
const AUDIO_FINISHED: u8 = 3;
const AUDIO_FAILED: u8 = 4;

pub struct SoundPlan(Vec<PlannedSound>);

struct PlannedSound {
    files: Vec<String>,
    gain: f32,
    mode: Mode,
    min_time: f32,
    max_time: f32,
}

pub fn prepare(scene: &crate::scene::Scene) -> Option<SoundPlan> {
    let silent = scene.objects.iter().filter(|o| matches!(&o.kind, crate::scene::Kind::Sound(s) if s.start_silent)).count();
    if silent > 0 { eprintln!("wallforge-render: note: {silent} start-silent sound objects need SceneScript and remain silent"); }
    let mut voices = Vec::new();
    let mut unsupported = 0;
    for object in &scene.objects {
        let crate::scene::Kind::Sound(sound) = &object.kind else { continue };
        if sound.start_silent { continue; }
        let mode = match sound.playback_mode.as_str() {
            "loop" => Mode::Loop, "single" => Mode::Single, "random" => Mode::Random,
            _ => { unsupported += 1; continue }
        };
        let Some(path) = sound.files.first() else { continue };
        if voices.len() >= MAX_VOICES { eprintln!("wallforge-render: note: skipped sound {path}: voice limit reached"); continue; }
        if mode != Mode::Random && sound.files.len() > 1 {
            unsupported += 1;
            continue; // do not guess which file a multi-file single/loop layer should play
        }
        if mode == Mode::Random && sound.files.len() > MAX_RANDOM_FILES {
            eprintln!("wallforge-render: note: random sound {} has >{} alternatives; limiting playlist",
                      object.name, MAX_RANDOM_FILES);
        }
        voices.push(PlannedSound {
            files: sound.files.iter().take(MAX_RANDOM_FILES).cloned().collect(),
            gain: sound.volume,
            mode,
            min_time: sound.min_time.clamp(0.0, MAX_RANDOM_DELAY_SECS),
            max_time: sound.max_time.clamp(sound.min_time.clamp(0.0, MAX_RANDOM_DELAY_SECS), MAX_RANDOM_DELAY_SECS),
        });
    }
    if unsupported > 0 { eprintln!("wallforge-render: note: {unsupported} unsupported sound modes or nonrandom multi-file layers"); }
    if voices.is_empty() { None } else { Some(SoundPlan(voices)) }
}

#[repr(C)]
struct SampleSpec { format: libc::c_int, rate: u32, channels: u8 }
#[repr(C)]
struct BufferAttr { maxlength: u32, tlength: u32, prebuf: u32, minreq: u32, fragsize: u32 }
#[link(name = "pulse-simple")]
#[link(name = "pulse")]
extern "C" {
    fn pa_simple_new(server: *const libc::c_char, name: *const libc::c_char, dir: libc::c_int, dev: *const libc::c_char, stream: *const libc::c_char, ss: *const SampleSpec, map: *const libc::c_void, attr: *const BufferAttr, err: *mut libc::c_int) -> *mut libc::c_void;
    fn pa_simple_write(s: *mut libc::c_void, data: *const libc::c_void, bytes: usize, err: *mut libc::c_int) -> libc::c_int;
    fn pa_simple_flush(s: *mut libc::c_void, err: *mut libc::c_int) -> libc::c_int;
    fn pa_simple_drain(s: *mut libc::c_void, err: *mut libc::c_int) -> libc::c_int;
    fn pa_simple_free(s: *mut libc::c_void);
}
struct Pulse(*mut libc::c_void);
impl Pulse {
    fn open() -> Result<Self, String> {
        let name = std::ffi::CString::new("wallforge-render").unwrap();
        let stream = std::ffi::CString::new("scene sounds").unwrap();
        let ss = SampleSpec { format: 3, rate: 48000, channels: 2 };
        let attr = BufferAttr { maxlength: u32::MAX, tlength: 48000 * 4 / 5, prebuf: u32::MAX, minreq: 48000 * 4 / 20, fragsize: u32::MAX };
        let mut err = 0;
        let ptr = unsafe { pa_simple_new(std::ptr::null(), name.as_ptr(), 1, std::ptr::null(), stream.as_ptr(), &ss, std::ptr::null(), &attr, &mut err) };
        if ptr.is_null() { Err(format!("cannot connect to audio server (pa error {err})")) } else { Ok(Self(ptr)) }
    }
}
impl Drop for Pulse { fn drop(&mut self) { unsafe { pa_simple_free(self.0); } } }
impl PcmSink for Pulse {
    type Error = String;
    fn write(&mut self, samples: &[i16]) -> Result<(), String> {
        let mut e = 0;
        if unsafe { pa_simple_write(self.0, samples.as_ptr().cast(), samples.len() * 2, &mut e) } < 0 { Err(format!("audio write error {e}")) } else { Ok(()) }
    }
    fn flush(&mut self) -> Result<(), String> {
        let mut e = 0;
        if unsafe { pa_simple_flush(self.0, &mut e) } < 0 { Err(format!("audio flush error {e}")) } else { Ok(()) }
    }
    fn drain(&mut self) -> Result<(), String> {
        let mut e = 0;
        if unsafe { pa_simple_drain(self.0, &mut e) } < 0 { Err(format!("audio drain error {e}")) } else { Ok(()) }
    }
}

type PauseReply = std::sync::mpsc::SyncSender<Result<(), String>>;
pub struct Player {
    paused: Arc<AtomicBool>,
    stop: Arc<AtomicBool>,
    pauses: std::sync::mpsc::SyncSender<PauseReply>,
    startup: Arc<AtomicU8>,
    blocks: Arc<AtomicU64>,
    thread: Option<JoinHandle<()>>,
}
impl Player {
    pub fn start(plan: SoundPlan, vfs: crate::pkg::Vfs, volume: u32, initially_paused: bool) -> Option<Self> {
        let paused = Arc::new(AtomicBool::new(initially_paused));
        let stop = Arc::new(AtomicBool::new(false));
        let startup = Arc::new(AtomicU8::new(AUDIO_LOADING));
        let blocks = Arc::new(AtomicU64::new(0));
        let (p, s) = (paused.clone(), stop.clone());
        let (ready_state, activity) = (startup.clone(), blocks.clone());
        let (pauses, requests) = std::sync::mpsc::sync_channel::<PauseReply>(1);
        let thread = std::thread::Builder::new().name("scene-audio".into()).spawn(move || {
            let mut mixer = Mixer::new();
            let mut cache: std::collections::HashMap<String, Option<Arc<[i16]>>> = std::collections::HashMap::new();
            let mut compressed = 0usize;
            let mut samples = 0usize;
            for sound in plan.0 {
                if s.load(Ordering::SeqCst) { return; }
                let mut decoded = Vec::new();
                for path in sound.files {
                    if s.load(Ordering::SeqCst) { return; }
                    let pcm = cache.entry(path.clone()).or_insert_with(|| match vfs.read_bounded(&path, MAX_COMPRESSED.min(TOTAL_COMPRESSED - compressed)).and_then(|bytes| {
                        compressed += bytes.len();
                        decode_limited(&bytes, (TOTAL_PCM_SAMPLES - samples).min(MAX_SAMPLES), &s)
                    }) {
                        Ok(pcm) => { samples += pcm.len(); Some(pcm) },
                        Err(e) => { eprintln!("wallforge-render: note: skipped sound {path}: {e}"); None }
                    });
                    if let Some(pcm) = pcm { decoded.push(pcm.clone()); }
                }
                if decoded.is_empty() { continue; }
                if sound.mode == Mode::Random {
                    let min_frames = (sound.min_time * SAMPLE_RATE as f32).round() as u64;
                    let max_frames = (sound.max_time * SAMPLE_RATE as f32).round() as u64;
                    mixer.add_random(decoded, sound.gain, min_frames, max_frames);
                } else {
                    mixer.add(decoded.remove(0), sound.gain, sound.mode);
                }
            }
            if s.load(Ordering::SeqCst) { return; }
            if mixer.voices.is_empty() {
                ready_state.store(AUDIO_FAILED, Ordering::SeqCst);
                return;
            }
            ready_state.store(AUDIO_PREPARED, Ordering::SeqCst);
            while p.load(Ordering::SeqCst) && !s.load(Ordering::SeqCst) {
                // No Pulse stream exists yet, so there is nothing to flush.
                while let Ok(reply) = requests.try_recv() { let _ = reply.send(Ok(())); }
                std::thread::park_timeout(std::time::Duration::from_secs(2));
            }
            if s.load(Ordering::SeqCst) { return; }
            let mut run = || -> Result<(), String> {
                let mut sink = Pulse::open()?;
                ready_state.store(AUDIO_STREAMING, Ordering::SeqCst);
                let gain = (volume.min(100) as f32 / 100.0).powi(2);
                let start = std::time::Instant::now();
                while !s.load(Ordering::SeqCst) {
                    service_pauses(&requests, &mut mixer, start.elapsed().as_millis() as u64, &mut sink)?;
                    let is_paused = p.load(Ordering::SeqCst);
                    mixer.set_paused(is_paused, start.elapsed().as_millis() as u64, &mut sink)?;
                    if is_paused { std::thread::park_timeout(std::time::Duration::from_secs(2)); continue; }
                    if mixer.voices.is_empty() {
                        // Natural completion of the last one-shot sound: writing
                        // samples is not the same as the audio device playing
                        // them. Drain the queue; pause/quit paths never drain.
                        sink.drain()?;
                        ready_state.store(AUDIO_FINISHED, Ordering::SeqCst);
                        break;
                    }
                    mixer.render(4800, gain, &mut sink)?;
                    activity.fetch_add(1, Ordering::SeqCst);
                }
                Ok(())
            };
            if let Err(e) = run() {
                ready_state.store(AUDIO_FAILED, Ordering::SeqCst);
                eprintln!("wallforge-render: note: scene audio disabled: {e}");
            }
        }).ok()?;
        Some(Self { paused, stop, pauses, startup, blocks, thread: Some(thread) })
    }
    fn startup_status(&self) -> u8 { self.startup.load(Ordering::SeqCst) }
    fn blocks_written(&self) -> u64 { self.blocks.load(Ordering::SeqCst) }

    pub fn set_paused(&self, value: bool) {
        self.paused.store(value, Ordering::SeqCst);
        if let Some(t) = &self.thread { t.thread().unpark(); }
    }
    fn pause_and_wait(&self) -> Result<(), String> {
        self.paused.store(true, Ordering::SeqCst);
        let (reply, result) = std::sync::mpsc::sync_channel(1);
        self.pauses.send(reply).map_err(|_| "audio worker unavailable".to_string())?;
        if let Some(t) = &self.thread { t.thread().unpark(); }
        result.recv().map_err(|_| "audio worker stopped before flush".to_string())?
    }
}
impl Drop for Player {
    fn drop(&mut self) {
        self.stop.store(true, Ordering::SeqCst);
        if let Some(t) = self.thread.take() { t.thread().unpark(); let _ = t.join(); }
    }
}

/// Construct the internal helper command without reading scene files.
pub(crate) fn helper_command(args: &crate::Args) -> std::io::Result<std::process::Command> {
    let mut command = std::process::Command::new(std::env::current_exe()?);
    command.arg("--scene-audio-helper").arg("--bg").arg(&args.bg)
        .arg("--volume").arg(args.volume.to_string());
    if let Some(path) = &args.assets_dir { command.arg("--assets-dir").arg(path); }
    for (key, value) in &args.props {
        command.arg("--set-property").arg(format!("{key}={value}"));
    }
    Ok(command)
}

/// Pause/hide ACK means the Pulse flush succeeded, not that the device is silent.
/// The supervisor must kill a helper stuck in an audio operation.
pub(crate) fn helper_main(args: &crate::Args) {
    use std::os::fd::FromRawFd;
    let fd = unsafe { libc::dup(libc::STDIN_FILENO) };
    if fd < 0 { eprintln!("wallforge-render: note: scene audio helper has no control socket"); return; }
    let mut control = unsafe { std::os::unix::net::UnixStream::from_raw_fd(fd) };
    let (vfs, scene) = match crate::scene_run::load_audio_scene(&args.bg, args.assets_dir.clone(), &args.props) {
        Ok(scene) => scene,
        Err(e) => { eprintln!("wallforge-render: note: scene audio helper load failed: {e}"); return; }
    };
    let mut player = prepare(&scene).and_then(|plan| Player::start(plan, vfs, args.volume, true));
    if player.is_none() {
        let _ = control.write_all(b"e");
        return;
    }
    // Timed reads keep command handling interruptible while a different thread
    // decodes media or opens the audio server. Lifecycle bytes are unsolicited
    // status notifications; they never stand in for a command ACK.
    let _ = control.set_read_timeout(Some(std::time::Duration::from_millis(20)));
    let mut sent_prepared = false;
    let mut sent_streaming = false;
    let mut reported_blocks = 0u64;
    let mut last_progress = std::time::Instant::now();
    let mut command = [0u8; 1];
    loop {
        let status = player.as_ref().map_or(AUDIO_FAILED, Player::startup_status);
        if (AUDIO_PREPARED..=AUDIO_FINISHED).contains(&status) && !sent_prepared {
            if control.write_all(b"i").is_err() { break; }
            sent_prepared = true;
        }
        if (AUDIO_STREAMING..=AUDIO_FINISHED).contains(&status) && !sent_streaming {
            if control.write_all(b"s").is_err() { break; }
            sent_streaming = true;
        }
        if status == AUDIO_FAILED {
            let _ = control.write_all(b"e");
            break;
        }
        if status == AUDIO_FINISHED {
            if control.write_all(b"d").is_err() { break; }
            return;
        }
        let written = player.as_ref().map_or(0, Player::blocks_written);
        if written > reported_blocks && last_progress.elapsed() >= std::time::Duration::from_millis(350) {
            if control.write_all(b"t").is_err() { break; }
            reported_blocks = written;
            last_progress = std::time::Instant::now();
        }
        match control.read_exact(&mut command) {
            Ok(()) => {},
            Err(e) if matches!(e.kind(), std::io::ErrorKind::TimedOut | std::io::ErrorKind::WouldBlock) => continue,
            Err(_) => break,
        }
        match command[0] {
            b'p' | b'h' => {
                if let Err(e) = pause_player(player.as_ref()) {
                    eprintln!("wallforge-render: note: scene audio pause failed: {e}");
                    let _ = control.write_all(b"e");
                    break;
                }
            },
            b'r' => if let Some(player) = &player { player.set_paused(false); },
            b'q' => {
                // The supervisor enforces a deadline even if Pulse drain or
                // decode stalls while dropping the isolated helper player.
                drop(player.take());
                let _ = control.write_all(b"q");
                return;
            }
            _ => break,
        }
        if control.write_all(&command).is_err() { break; }
    }
}

fn pause_player(player: Option<&Player>) -> Result<(), String> {
    match player { Some(player) => player.pause_and_wait(), None => Ok(()) }
}

fn decode(bytes: &[u8]) -> Result<Arc<[i16]>, String> {
    decode_limited(bytes, MAX_SAMPLES, &AtomicBool::new(false))
}

fn anonymous_audio(bytes: &[u8]) -> Result<std::fs::File, String> {
    use std::os::fd::FromRawFd;
    let fd = unsafe { libc::memfd_create(c"wallforge-audio".as_ptr(), libc::MFD_CLOEXEC) };
    if fd < 0 { return Err(format!("anonymous sound file: {}", std::io::Error::last_os_error())); }
    let mut file = unsafe { std::fs::File::from_raw_fd(fd) };
    file.write_all(bytes).map_err(|e| e.to_string())?;
    Ok(file)
}

fn decode_limited(bytes: &[u8], limit: usize, stop: &AtomicBool) -> Result<Arc<[i16]>, String> {
    if stop.load(Ordering::SeqCst) { return Err("cancelled".into()); }
    if bytes.len() > MAX_COMPRESSED { return Err("compressed sound exceeds 16 MiB".into()); }
    ff::init().map_err(|e| e.to_string())?;
    // An anonymous file survives while FFmpeg opens it, but cannot be left behind
    // if a future supervised decoder process is killed during a blocking call.
    use std::os::fd::AsRawFd;
    let file = anonymous_audio(bytes)?;
    let path = std::path::PathBuf::from(format!("/proc/self/fd/{}", file.as_raw_fd()));
    // FFmpeg demuxers can recursively open URLs from a local playlist.
    // The bytes come from a Workshop package, so do not allow network,
    // pipes, nested resources or playlist demuxers. Real scene-library
    // sound assets use MP3 and Ogg; include ordinary stand-alone audio
    // containers without admitting HLS/DASH/concat.
    let mut options = ff::Dictionary::new();
    options.set("protocol_whitelist", "file");
    options.set("format_whitelist", "mp3,ogg,wav,flac,aac,aiff,asf,matroska,mov");
    let mut input = ff::format::input_with_dictionary(&path, options).map_err(|e| e.to_string())?;
    let stream = input.streams().best(ff::media::Type::Audio).ok_or("no audio stream")?;
    let idx = stream.index();
    let mut decoder = ff::codec::context::Context::from_parameters(stream.parameters()).map_err(|e| e.to_string())?.decoder().audio().map_err(|e| e.to_string())?;
    let mut resampler: Option<ff::software::resampling::Context> = None;
    let mut pcm = Vec::new();
    let mut frame = ff::frame::Audio::empty();
    let mut out;
    let mut eof_sent = false;
    loop {
        if stop.load(Ordering::SeqCst) { return Err("cancelled".into()); }
        match decoder.receive_frame(&mut frame) {
            Ok(()) => {
                if frame.rate() == 0 { return Err("invalid sample rate".into()); }
                let layout = if frame.channel_layout().is_empty() { ff::ChannelLayout::default(frame.channels() as i32) } else { frame.channel_layout() };
                if frame.channel_layout().is_empty() { frame.set_channel_layout(layout); }
                if resampler.is_none() {
                    resampler = Some(ff::software::resampling::Context::get(frame.format(), layout, frame.rate(), ff::format::Sample::I16(ff::format::sample::Type::Packed), ff::ChannelLayout::STEREO, 48000).map_err(|e| e.to_string())?);
                }
                let cap = frame.samples().saturating_mul(48000) / frame.rate() as usize + 64;
                if cap > MAX_SAMPLES / 2 { return Err("decoded sound exceeds 60 seconds".into()); }
                out = ff::frame::Audio::new(ff::format::Sample::I16(ff::format::sample::Type::Packed), cap, ff::ChannelLayout::STEREO);
                resampler.as_mut().unwrap().run(&frame, &mut out).map_err(|e| e.to_string())?;
                append_pcm(&mut pcm, &out, limit)?;
            }
            Err(ff::Error::Other { errno }) if errno == libc::EAGAIN && !eof_sent => {
                let mut packet = ff::Packet::empty();
                match packet.read(&mut input) {
                    Ok(()) => if packet.stream() == idx { decoder.send_packet(&packet).map_err(|e| e.to_string())?; },
                    Err(ff::Error::Eof) => { decoder.send_eof().map_err(|e| e.to_string())?; eof_sent = true; }
                    Err(e) => return Err(e.to_string()),
                }
            }
            Err(ff::Error::Eof) => break,
            Err(e) => return Err(e.to_string()),
        }
    }
    if let Some(sw) = resampler.as_mut() {
        loop {
            if stop.load(Ordering::SeqCst) { return Err("cancelled".into()); }
            let mut tail = ff::frame::Audio::new(ff::format::Sample::I16(ff::format::sample::Type::Packed), 8192, ff::ChannelLayout::STEREO);
            sw.flush(&mut tail).map_err(|e| e.to_string())?;
            if tail.samples() == 0 { break; }
            append_pcm(&mut pcm, &tail, limit)?;
        }
    }
    if pcm.is_empty() { return Err("sound has no decoded samples".into()); }
    Ok(pcm.into())
}

fn append_pcm(pcm: &mut Vec<i16>, frame: &ff::frame::Audio, limit: usize) -> Result<(), String> {
    let n = frame.samples().checked_mul(2).ok_or("sound too long")?;
    if n > limit.saturating_sub(pcm.len()) { return Err("decoded sound exceeds 60 seconds or aggregate PCM budget".into()); }
    pcm.extend(frame.data(0)[..n * 2].chunks_exact(2).map(|b| i16::from_le_bytes([b[0], b[1]])));
    Ok(())
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum Mode { Single, Loop, Random }

struct Voice {
    pcm: Arc<[i16]>,
    position: usize,
    gain: f32,
    mode: Mode,
    random: Option<RandomState>,
}

/// A bounded, predecoded set of random sound choices. One item is active at
/// a time; intervals are measured in *played* stereo frames, not wall time,
/// so hidden/preloaded/paused scenes do not consume the delay.
struct RandomState {
    options: Vec<Arc<[i16]>>,
    gap_min: u64,
    gap_max: u64,
    rng: u64,
    awaiting_next: bool,
    next_frame: u64,
}
impl RandomState {
    fn next(&mut self) -> u64 {
        // Xorshift64: reproducible with a fixed seed, no additional dependency.
        let mut x = self.rng.max(1);
        x ^= x << 13;
        x ^= x >> 7;
        x ^= x << 17;
        self.rng = x;
        x
    }
    fn next_gap(&mut self) -> u64 {
        self.gap_min + (self.next() % (self.gap_max - self.gap_min + 1))
    }
    fn choose(&mut self) -> Arc<[i16]> {
        let count = self.options.len() as u64;
        let index = (self.next() % count) as usize;
        self.options[index].clone()
    }
}

trait PcmSink {
    type Error;
    fn write(&mut self, samples: &[i16]) -> Result<(), Self::Error>;
    fn flush(&mut self) -> Result<(), Self::Error>;
    fn drain(&mut self) -> Result<(), Self::Error> { Ok(()) }
}

fn service_pauses<S: PcmSink<Error = String>>(
    requests: &std::sync::mpsc::Receiver<PauseReply>,
    mixer: &mut Mixer,
    now: u64,
    sink: &mut S,
) -> Result<(), String> {
    while let Ok(reply) = requests.try_recv() {
        let result = mixer.set_paused(true, now, sink);
        let _ = reply.send(result.clone());
        result?;
    }
    Ok(())
}

/// `now` is supplied by the caller, making pause accounting independent of wall-clock tests.
pub struct Mixer {
    voices: Vec<Voice>,
    paused: bool,
    paused_at: Option<u64>,
    paused_total: u64,
    accum: Vec<f32>,
    output: Vec<i16>,
    frames_written: u64,
}

impl Mixer {
    fn new() -> Self {
        Self { voices: Vec::new(), paused: true, paused_at: None, paused_total: 0,
               accum: Vec::new(), output: Vec::new(), frames_written: 0 }
    }

    fn add(&mut self, pcm: Arc<[i16]>, gain: f32, mode: Mode) -> bool {
        if mode == Mode::Random || self.voices.len() >= MAX_VOICES || pcm.is_empty()
            || pcm.len() % 2 != 0 || !gain.is_finite() { return false; }
        self.voices.push(Voice { pcm, position: 0, gain: gain.clamp(0.0, 1.0), mode, random: None });
        true
    }

    fn add_random(&mut self, mut options: Vec<Arc<[i16]>>, gain: f32, min: u64, max: u64) -> bool {
        if self.voices.len() >= MAX_VOICES || options.is_empty() || options.len() > MAX_RANDOM_FILES
            || options.iter().any(|pcm| pcm.is_empty() || pcm.len() % 2 != 0)
            || !gain.is_finite() || min > max || max > (MAX_RANDOM_DELAY_SECS as u64 * SAMPLE_RATE) {
            return false;
        }
        let clock = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH).map_or(1, |d| d.as_nanos() as u64).max(1);
        let mut random = RandomState { options, gap_min: min, gap_max: max,
            rng: clock ^ (self.voices.len() as u64 + 1), awaiting_next: false, next_frame: 0 };
        let first = random.choose();
        self.voices.push(Voice {
            pcm: first, position: 0, gain: gain.clamp(0.0, 1.0), mode: Mode::Random,
            random: Some(random),
        });
        true
    }

    fn set_paused<S: PcmSink>(&mut self, paused: bool, now: u64, sink: &mut S) -> Result<(), S::Error> {
        if paused == self.paused { return Ok(()); }
        if paused {
            // Stop future writes even if flushing the sink fails.
            self.paused = true;
            self.paused_at = Some(now);
            sink.flush()?;
        } else {
            if let Some(start) = self.paused_at.take() { self.paused_total = self.paused_total.saturating_add(now.saturating_sub(start)); }
            self.paused = false;
        }
        Ok(())
    }

    fn elapsed(&self, now: u64) -> u64 {
        self.paused_at.unwrap_or(now).saturating_sub(self.paused_total)
    }

    fn render<S: PcmSink>(&mut self, frames: usize, master_gain: f32, sink: &mut S) -> Result<(), S::Error> {
        if self.paused { return Ok(()); }
        let gain = if master_gain.is_finite() { master_gain.clamp(0.0, 1.0) } else { 0.0 };
        self.accum.resize(frames * 2, 0.0);
        self.accum.fill(0.0);
        let first_frame = self.frames_written;
        for voice in &mut self.voices {
            for (i, pair) in self.accum.chunks_exact_mut(2).enumerate() {
                if voice.position == voice.pcm.len() {
                    match voice.mode {
                        Mode::Single => break,
                        Mode::Loop => voice.position = 0,
                        Mode::Random => {
                            let random = voice.random.as_mut().expect("random voice has scheduler");
                            if !random.awaiting_next {
                                random.next_frame = first_frame.saturating_add(i as u64)
                                    .saturating_add(random.next_gap());
                                random.awaiting_next = true;
                            }
                            if first_frame.saturating_add(i as u64) < random.next_frame {
                                continue;
                            }
                            voice.pcm = random.choose();
                            voice.position = 0;
                            random.awaiting_next = false;
                        }
                    }
                }
                pair[0] += voice.pcm[voice.position] as f32 * voice.gain * gain;
                pair[1] += voice.pcm[voice.position + 1] as f32 * voice.gain * gain;
                voice.position += 2;
            }
        }
        self.frames_written = self.frames_written.saturating_add(frames as u64);
        self.voices.retain(|v| v.mode != Mode::Single || v.position < v.pcm.len());
        self.output.clear();
        self.output.extend(self.accum.iter().map(|v| v.round().clamp(i16::MIN as f32, i16::MAX as f32) as i16));
        sink.write(&self.output)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    struct FlushSink {
        error: bool,
        gate: Option<std::sync::mpsc::Receiver<()>>,
        entered: Option<std::sync::mpsc::SyncSender<()>>,
        flushes: usize,
    }
    impl PcmSink for FlushSink {
        type Error = String;
        fn write(&mut self, _: &[i16]) -> Result<(), String> { Ok(()) }
        fn flush(&mut self) -> Result<(), String> {
            self.flushes += 1;
            if let Some(entered) = self.entered.take() { entered.send(()).unwrap(); }
            if let Some(gate) = self.gate.take() { gate.recv().unwrap(); }
            if self.error { Err("fake flush failed".into()) } else { Ok(()) }
        }
    }

    #[test]
    fn pause_ack_follows_flush_and_propagates_failure() {
        assert!(pause_player(None).is_ok());
        for fail in [false, true] {
            let mut mixer = Mixer::new();
            let mut sink = FlushSink { error: fail, gate: None, entered: None, flushes: 0 };
            mixer.set_paused(false, 0, &mut sink).unwrap();
            let (tx, rx) = std::sync::mpsc::sync_channel(1);
            let (reply, result) = std::sync::mpsc::sync_channel(1);
            tx.send(reply).unwrap();
            assert_eq!(service_pauses(&rx, &mut mixer, 1, &mut sink).is_err(), fail);
            assert_eq!(result.recv().unwrap().is_err(), fail);
            assert_eq!(sink.flushes, 1);
            assert!(mixer.paused);
        }
    }

    #[test]
    fn stalled_flush_does_not_ack_until_released() {
        let (tx, rx) = std::sync::mpsc::sync_channel(1);
        let (reply, result) = std::sync::mpsc::sync_channel(1);
        let (gate, wait) = std::sync::mpsc::sync_channel(1);
        let (entered, entered_rx) = std::sync::mpsc::sync_channel(1);
        let thread = std::thread::spawn(move || {
            let mut mixer = Mixer::new();
            let mut sink = FlushSink { error: false, gate: Some(wait), entered: Some(entered), flushes: 0 };
            mixer.set_paused(false, 0, &mut sink).unwrap();
            service_pauses(&rx, &mut mixer, 1, &mut sink).unwrap();
        });
        tx.send(reply).unwrap();
        entered_rx.recv().unwrap();
        assert!(matches!(result.recv_timeout(std::time::Duration::from_millis(50)), Err(std::sync::mpsc::RecvTimeoutError::Timeout)));
        gate.send(()).unwrap();
        assert!(result.recv_timeout(std::time::Duration::from_secs(2)).unwrap().is_ok());
        thread.join().unwrap();
    }

    #[test]
    fn audio_backing_has_no_named_file() {
        use std::os::fd::AsRawFd;
        let file = anonymous_audio(b"sound").unwrap();
        let path = format!("/proc/self/fd/{}", file.as_raw_fd());
        let target = std::fs::read_link(&path).unwrap();
        assert!(target.to_string_lossy().starts_with("/memfd:wallforge-audio"));
        assert_eq!(std::fs::read(path).unwrap(), b"sound");
    }

    #[test]
    fn hidden_sounds_are_not_prepared() {
        let dir = std::env::temp_dir().join(format!("wf-sound-hidden-{}", std::process::id()));
        crate::testgen::make(&dir, true).unwrap();
        let props = crate::scene::Props::load(&serde_json::json!({"general":{"properties":{"show":{"value":false}}}}), &[]);
        let scene = crate::scene::parse(&serde_json::json!({"general":{"orthogonalprojection":{"width":1,"height":1}}, "objects":[
            {"id":1,"sound":["sounds/tone.wav"],"visible":false},
            {"id":2,"sound":["sounds/tone.wav"],"visible":{"user":"show","value":true}},
            {"id":3,"sound":["sounds/tone.wav"]}
        ]}), &props).unwrap();
        let plan = prepare(&scene).unwrap();
        assert_eq!(plan.0.len(), 1);
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn reloading_scene_applies_sound_visibility_overrides() {
        let dir = std::env::temp_dir().join(format!("wf-sound-reload-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::write(dir.join("project.json"), r#"{"file":"scene.json","general":{"properties":{"show":{"value":false}}}}"#).unwrap();
        std::fs::write(dir.join("scene.json"), r#"{"general":{"orthogonalprojection":{"width":1,"height":1}},"objects":[{"id":1,"sound":["missing.wav"],"visible":{"user":"show","value":false}}]}"#).unwrap();
        let (_, hidden) = crate::scene_run::load_scene(&dir, None, &[]).unwrap();
        assert!(prepare(&hidden).is_none());
        let (_, shown) = crate::scene_run::load_audio_scene(&dir, None, &[("show".into(), "true".into())]).unwrap();
        assert_eq!(prepare(&shown).unwrap().0.len(), 1);
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn decodes_generated_wav_and_rejects_oversized_input() {
        let samples: Vec<i16> = (0..4800).map(|i| if i % 20 < 10 { 10000 } else { -10000 }).collect();
        let len = (samples.len() * 2) as u32;
        let mut wav = Vec::new();
        wav.extend(b"RIFF"); wav.extend((36 + len).to_le_bytes()); wav.extend(b"WAVEfmt ");
        wav.extend(16u32.to_le_bytes()); wav.extend(1u16.to_le_bytes()); wav.extend(1u16.to_le_bytes());
        wav.extend(48000u32.to_le_bytes()); wav.extend(96000u32.to_le_bytes());
        wav.extend(2u16.to_le_bytes()); wav.extend(16u16.to_le_bytes());
        wav.extend(b"data"); wav.extend(len.to_le_bytes());
        for s in samples { wav.extend(s.to_le_bytes()); }
        let pcm = decode(&wav).unwrap();
        assert_eq!(pcm.len(), 9600);
        assert!(pcm.iter().any(|s| *s != 0));
        assert!(decode_limited(&wav, 100, &AtomicBool::new(false)).unwrap_err().contains("budget"));
        assert!(decode_limited(&wav, MAX_SAMPLES, &AtomicBool::new(true)).unwrap_err().contains("cancelled"));
        assert!(decode(&vec![0; MAX_COMPRESSED + 1]).unwrap_err().contains("16 MiB"));
        assert!(decode(b"not audio").is_err());
    }

    #[derive(Default)]
    struct Fake { writes: Vec<Vec<i16>>, flushes: usize }
    impl PcmSink for Fake {
        type Error = ();
        fn write(&mut self, samples: &[i16]) -> Result<(), ()> { self.writes.push(samples.to_vec()); Ok(()) }
        fn flush(&mut self) -> Result<(), ()> { self.flushes += 1; Ok(()) }
    }

    #[test]
    fn mix_single_and_loop_saturates_and_advances() {
        let mut m = Mixer::new(); let mut sink = Fake::default();
        assert!(m.add(Arc::from([30000, -30000]), 1.0, Mode::Loop));
        assert!(m.add(Arc::from([10000, -10000, 10000, -10000]), 1.0, Mode::Single));
        m.set_paused(false, 0, &mut sink).unwrap();
        m.render(3, 1.0, &mut sink).unwrap();
        assert_eq!(sink.writes[0], [32767, -32768, 32767, -32768, 30000, -30000]);
        assert_eq!(m.voices.len(), 1);
    }

    #[test]
    fn pause_freezes_clock_and_samples_and_flushes_once() {
        let mut m = Mixer::new(); let mut sink = Fake::default();
        m.add(Arc::from([100, 200, 300, 400]), 1.0, Mode::Single);
        m.render(1, 1.0, &mut sink).unwrap();
        assert!(sink.writes.is_empty());
        m.set_paused(false, 0, &mut sink).unwrap();
        m.render(1, 1.0, &mut sink).unwrap();
        m.set_paused(true, 10, &mut sink).unwrap();
        m.set_paused(true, 20, &mut sink).unwrap();
        m.render(1, 1.0, &mut sink).unwrap();
        assert_eq!(m.elapsed(100), 10);
        m.set_paused(false, 100, &mut sink).unwrap();
        assert_eq!(m.elapsed(105), 15);
        m.render(1, 1.0, &mut sink).unwrap();
        assert_eq!(sink.flushes, 1);
        assert_eq!(sink.writes, [vec![100, 200], vec![300, 400]]);
    }

    #[test]
    fn prepares_bounded_random_sound_with_multiple_files() {
        let scene = crate::scene::parse(&serde_json::json!({
            "general":{"orthogonalprojection":{"width":64,"height":64}},
            "objects":[
                {"id":1,"name":"random-audio","sound":["a.wav","b.wav","c.wav"],
                 "playbackmode":"random","mintime":0.25,"maxtime":0.75,
                 "volume":0.6},
                {"id":2,"sound":["z.wav"],"startsilent":true,"playbackmode":"random"}
            ]
        }), &crate::scene::Props::default()).unwrap();
        let plan = prepare(&scene).unwrap();
        assert_eq!(plan.0.len(), 1);
        assert_eq!(plan.0[0].files, ["a.wav","b.wav","c.wav"]);
        assert!(plan.0[0].mode == Mode::Random);
        assert_eq!(plan.0[0].gain, 0.6);
        assert_eq!(plan.0[0].min_time, 0.25);
        assert_eq!(plan.0[0].max_time, 0.75);
    }

    #[test]
    fn random_interval_is_in_played_frames_and_ignores_paused_time() {
        let mut m=Mixer::new();
        let mut sink=Fake::default();
        assert!(m.add_random(vec![Arc::from([1000,-1000])], 1.0, 2, 2));
        m.set_paused(false,0,&mut sink).unwrap();
        m.render(1,1.0,&mut sink).unwrap(); // one frame of audio
        m.set_paused(true,10,&mut sink).unwrap();
        m.render(1000,1.0,&mut sink).unwrap(); // no writes, no frame advance
        assert_eq!(m.frames_written,1);
        m.set_paused(false,1000,&mut sink).unwrap();
        m.render(5,1.0,&mut sink).unwrap(); // two silent frames, then sound
        assert_eq!(sink.writes[0], [1000,-1000]);
        assert_eq!(sink.writes[1],
                   [0,0, 0,0, 1000,-1000, 0,0, 0,0]);
        assert_eq!(m.frames_written,6);
        assert_eq!(sink.flushes,1);
        assert_eq!(m.voices.len(),1); // schedule is retained even while silent
    }

    #[test]
    fn random_alternatives_both_play_and_delay_is_bounded() {
        let mut r = RandomState {
            options: vec![Arc::from([100,100]),Arc::from([200,200])],
            gap_min:0,gap_max:8,rng:1,awaiting_next:false,next_frame:0
        };
        let mut gaps=std::collections::HashSet::new();
        for _ in 0..100 { gaps.insert(r.next_gap()); }
        assert!(gaps.len() > 2);
        assert!(gaps.iter().all(|&x| x <= 8));
        let mut m=Mixer::new();let mut sink=Fake::default();
        assert!(m.add_random(vec![Arc::from([100,100]),Arc::from([200,200])],1.0,0,0));
        m.voices[0].random.as_mut().unwrap().rng=1;
        m.set_paused(false,0,&mut sink).unwrap();
        m.render(100,1.0,&mut sink).unwrap();
        let samples=&sink.writes[0];
        assert!(samples.chunks_exact(2).any(|p| p==[100,100]));
        assert!(samples.chunks_exact(2).any(|p| p==[200,200]));
        assert_eq!(m.voices.len(),1);
    }

    #[test]
    fn random_voice_rejects_empty_invalid_or_excessive_alternatives() {
        let mut m=Mixer::new();
        assert!(!m.add_random(Vec::new(),1.0,0,10));
        assert!(!m.add_random(vec![Arc::from([1])],1.0,0,10));
        assert!(!m.add_random(vec![Arc::from([1,2])],1.0,8,7));
        assert!(!m.add_random(vec![Arc::from([1,2])],1.0,0,SAMPLE_RATE*601));
        assert!(!m.add_random(vec![Arc::from([1,2]);MAX_RANDOM_FILES+1],1.0,0,0));
        assert!(m.voices.is_empty());
    }

    #[test]
    fn bounds_and_gain() {
        let mut m = Mixer::new(); let mut sink = Fake::default();
        assert!(!m.add(Arc::from([]), 1.0, Mode::Loop));
        assert!(!m.add(Arc::from([1]), 1.0, Mode::Loop));
        for _ in 0..MAX_VOICES { assert!(m.add(Arc::from([100, -100]), 0.5, Mode::Loop)); }
        assert!(!m.add(Arc::from([1, 1]), 1.0, Mode::Loop));
        m.set_paused(false, 0, &mut sink).unwrap();
        m.render(1, 0.5, &mut sink).unwrap();
        assert_eq!(sink.writes[0], [800, -800]);
    }

    #[test]
    #[ignore = "requires an isolated environment with an unavailable Pulse server"]
    fn unavailable_pulse_server_fails_cleanly() {
        assert!(Pulse::open().is_err());
    }
}
