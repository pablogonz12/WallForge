//! Scene sound decoding, mixing and Pulse output.
#![allow(dead_code)]

/// Interleaved stereo PCM is shared between voices; each voice has its own cursor.
use std::sync::Arc;
use std::io::Write;
use ffmpeg_next as ff;
use std::sync::atomic::{AtomicBool, Ordering};
use std::thread::JoinHandle;

const MAX_VOICES: usize = 32;
const MAX_COMPRESSED: usize = 16 * 1024 * 1024;
const MAX_SAMPLES: usize = 60 * 48000 * 2;

pub struct SoundPlan(Vec<(String, Arc<[u8]>, f32, Mode)>);

pub fn prepare(vfs: &crate::pkg::Vfs, scene: &crate::scene::Scene) -> Option<SoundPlan> {
    let silent = scene.objects.iter().filter(|o| matches!(&o.kind, crate::scene::Kind::Sound(s) if s.start_silent)).count();
    if silent > 0 { eprintln!("wallforge-render: note: {silent} start-silent sound objects need SceneScript and remain silent"); }
    let mut voices = Vec::new();
    let mut cache: std::collections::HashMap<String, Option<Arc<[u8]>>> = std::collections::HashMap::new();
    let mut unsupported = 0;
    for object in &scene.objects {
        let crate::scene::Kind::Sound(sound) = &object.kind else { continue };
        if sound.start_silent { continue; }
        let mode = match sound.playback_mode.as_str() { "loop" => Mode::Loop, "single" => Mode::Single, _ => { unsupported += 1; continue } };
        if sound.files.len() > 1 { unsupported += 1; continue; }
        let Some(path) = sound.files.first() else { continue };
        if voices.len() >= MAX_VOICES { eprintln!("wallforge-render: note: skipped sound {path}: voice limit reached"); continue; }
        let value = cache.entry(path.clone()).or_insert_with(|| {
            match vfs.read(path).ok_or_else(|| "file not found".to_string()).and_then(|bytes| if bytes.len() > MAX_COMPRESSED { Err("compressed sound exceeds 16 MiB".into()) } else { Ok(bytes) }) {
                Ok(bytes) => Some(bytes.into()),
                Err(err) => { eprintln!("wallforge-render: note: skipped sound {path}: {err}"); None }
            }
        });
        if let Some(bytes) = value { voices.push((path.clone(), bytes.clone(), sound.volume, mode)); }
    }
    if unsupported > 0 { eprintln!("wallforge-render: note: {unsupported} random or multi-file sound objects are unsupported"); }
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
}

pub struct Player { paused: Arc<AtomicBool>, stop: Arc<AtomicBool>, thread: Option<JoinHandle<()>> }
impl Player {
    pub fn start(plan: SoundPlan, volume: u32) -> Option<Self> {
        let paused = Arc::new(AtomicBool::new(false));
        let stop = Arc::new(AtomicBool::new(false));
        let (p, s) = (paused.clone(), stop.clone());
        let thread = std::thread::Builder::new().name("scene-audio".into()).spawn(move || {
            let mut mixer = Mixer::new();
            let mut cache: std::collections::HashMap<String, Option<Arc<[i16]>>> = std::collections::HashMap::new();
            for (path, bytes, gain, mode) in plan.0 {
                if s.load(Ordering::SeqCst) { return; }
                let decoded = cache.entry(path.clone()).or_insert_with(|| match decode(&bytes) {
                    Ok(pcm) => Some(pcm),
                    Err(e) => { eprintln!("wallforge-render: note: skipped sound {path}: {e}"); None }
                });
                if let Some(pcm) = decoded { mixer.add(pcm.clone(), gain, mode); }
            }
            if mixer.voices.is_empty() || s.load(Ordering::SeqCst) { return; }
            while p.load(Ordering::SeqCst) && !s.load(Ordering::SeqCst) { std::thread::park_timeout(std::time::Duration::from_secs(2)); }
            if s.load(Ordering::SeqCst) { return; }
            let mut run = || -> Result<(), String> {
                let mut sink = Pulse::open()?;
                let gain = (volume.min(100) as f32 / 100.0).powi(2);
                let start = std::time::Instant::now();
                while !s.load(Ordering::SeqCst) {
                    let is_paused = p.load(Ordering::SeqCst);
                    mixer.set_paused(is_paused, start.elapsed().as_millis() as u64, &mut sink)?;
                    if is_paused { std::thread::park_timeout(std::time::Duration::from_secs(2)); continue; }
                    if mixer.voices.is_empty() { break; }
                    mixer.render(4800, gain, &mut sink)?;
                }
                Ok(())
            };
            if let Err(e) = run() { eprintln!("wallforge-render: note: scene audio disabled: {e}"); }
        }).ok()?;
        Some(Self { paused, stop, thread: Some(thread) })
    }
    pub fn set_paused(&self, value: bool) {
        self.paused.store(value, Ordering::SeqCst);
        if let Some(t) = &self.thread { t.thread().unpark(); }
    }
}
impl Drop for Player {
    fn drop(&mut self) {
        self.stop.store(true, Ordering::SeqCst);
        if let Some(t) = self.thread.take() { t.thread().unpark(); let _ = t.join(); }
    }
}

/// Private, unique temporary file; removed on every return path, including decode errors.
struct TempAudio(std::path::PathBuf);
impl Drop for TempAudio {
    fn drop(&mut self) { let _ = std::fs::remove_file(&self.0); }
}

fn decode(bytes: &[u8]) -> Result<Arc<[i16]>, String> {
    if bytes.len() > MAX_COMPRESSED { return Err("compressed sound exceeds 16 MiB".into()); }
    ff::init().map_err(|e| e.to_string())?;
    let dir = std::env::var_os("XDG_RUNTIME_DIR").map(std::path::PathBuf::from).unwrap_or_else(std::env::temp_dir);
    use std::os::unix::ffi::OsStrExt;
    use std::os::fd::FromRawFd;
    let template = dir.join("wallforge-audio-XXXXXX");
    let mut name = std::ffi::CString::new(template.as_os_str().as_bytes()).map_err(|e| e.to_string())?.into_bytes_with_nul();
    let fd = unsafe { libc::mkstemp(name.as_mut_ptr().cast()) };
    if fd < 0 { return Err(format!("temporary sound file: {}", std::io::Error::last_os_error())); }
    let path = std::path::PathBuf::from(std::ffi::OsStr::from_bytes(&name[..name.len() - 1]));
    let tmp = TempAudio(path);
    let mut file = unsafe { std::fs::File::from_raw_fd(fd) };
    file.write_all(bytes).map_err(|e| e.to_string())?;
    drop(file);
    let mut input = ff::format::input(&tmp.0).map_err(|e| e.to_string())?;
    let stream = input.streams().best(ff::media::Type::Audio).ok_or("no audio stream")?;
    let idx = stream.index();
    let mut decoder = ff::codec::context::Context::from_parameters(stream.parameters()).map_err(|e| e.to_string())?.decoder().audio().map_err(|e| e.to_string())?;
    let mut resampler: Option<ff::software::resampling::Context> = None;
    let mut pcm = Vec::new();
    let mut frame = ff::frame::Audio::empty();
    let mut out;
    let mut eof_sent = false;
    loop {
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
                append_pcm(&mut pcm, &out)?;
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
            let mut tail = ff::frame::Audio::new(ff::format::Sample::I16(ff::format::sample::Type::Packed), 8192, ff::ChannelLayout::STEREO);
            sw.flush(&mut tail).map_err(|e| e.to_string())?;
            if tail.samples() == 0 { break; }
            append_pcm(&mut pcm, &tail)?;
        }
    }
    if pcm.is_empty() { return Err("sound has no decoded samples".into()); }
    Ok(pcm.into())
}

fn append_pcm(pcm: &mut Vec<i16>, frame: &ff::frame::Audio) -> Result<(), String> {
    let n = frame.samples().checked_mul(2).ok_or("sound too long")?;
    if n > MAX_SAMPLES.saturating_sub(pcm.len()) { return Err("decoded sound exceeds 60 seconds".into()); }
    pcm.extend(frame.data(0)[..n * 2].chunks_exact(2).map(|b| i16::from_le_bytes([b[0], b[1]])));
    Ok(())
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum Mode { Single, Loop }

struct Voice {
    pcm: Arc<[i16]>,
    position: usize,
    gain: f32,
    mode: Mode,
}

trait PcmSink {
    type Error;
    fn write(&mut self, samples: &[i16]) -> Result<(), Self::Error>;
    fn flush(&mut self) -> Result<(), Self::Error>;
}

/// `now` is supplied by the caller, making pause accounting independent of wall-clock tests.
pub struct Mixer {
    voices: Vec<Voice>,
    paused: bool,
    paused_at: Option<u64>,
    paused_total: u64,
}

impl Mixer {
    fn new() -> Self { Self { voices: Vec::new(), paused: true, paused_at: None, paused_total: 0 } }

    fn add(&mut self, pcm: Arc<[i16]>, gain: f32, mode: Mode) -> bool {
        if self.voices.len() >= MAX_VOICES || pcm.is_empty() || pcm.len() % 2 != 0 || !gain.is_finite() { return false; }
        self.voices.push(Voice { pcm, position: 0, gain: gain.clamp(0.0, 1.0), mode });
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
        let mut accum = vec![0.0f32; frames * 2];
        for voice in &mut self.voices {
            for sample in &mut accum {
                if voice.position == voice.pcm.len() {
                    if voice.mode == Mode::Single { break; }
                    voice.position = 0;
                }
                *sample += voice.pcm[voice.position] as f32 * voice.gain * gain;
                voice.position += 1;
            }
        }
        self.voices.retain(|v| v.mode == Mode::Loop || v.position < v.pcm.len());
        let output: Vec<i16> = accum.iter().map(|v| v.round().clamp(i16::MIN as f32, i16::MAX as f32) as i16).collect();
        sink.write(&output)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn hidden_sounds_are_not_prepared() {
        let dir = std::env::temp_dir().join(format!("wf-sound-hidden-{}", std::process::id()));
        crate::testgen::make(&dir, true).unwrap();
        let vfs = crate::pkg::Vfs::open(&dir, Some(dir.join("no-assets"))).unwrap();
        let props = crate::scene::Props::load(&serde_json::json!({"general":{"properties":{"show":{"value":false}}}}), &[]);
        let scene = crate::scene::parse(&serde_json::json!({"general":{"orthogonalprojection":{"width":1,"height":1}}, "objects":[
            {"id":1,"sound":["sounds/tone.wav"],"visible":false},
            {"id":2,"sound":["sounds/tone.wav"],"visible":{"user":"show","value":true}},
            {"id":3,"sound":["sounds/tone.wav"]}
        ]}), &props).unwrap();
        let plan = prepare(&vfs, &scene).unwrap();
        assert_eq!(plan.0.len(), 1);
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
}
