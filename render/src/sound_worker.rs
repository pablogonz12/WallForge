//! Isolated scene-audio process lifecycle. Never wait for this worker in the renderer.
use crate::sound_supervisor::{Event, Supervisor};
use std::process::Command;
use std::sync::{Arc, atomic::{AtomicU8, Ordering}};
use std::time::{Duration, Instant};

const PLAY: u8 = 0;
const PAUSE: u8 = 1;
const HIDE: u8 = 2;
const STOP: u8 = 3;
const DEADLINE: Duration = Duration::from_secs(2);
const PREPARATION_DEADLINE: Duration = Duration::from_secs(30);
const CONNECT_DEADLINE: Duration = Duration::from_secs(12);
const PROGRESS_DEADLINE: Duration = Duration::from_secs(15);

pub struct AudioWorker {
    desired: Arc<AtomicU8>,
    thread: std::thread::Thread,
    #[cfg(test)]
    finished: Arc<std::sync::atomic::AtomicBool>,
}

impl AudioWorker {
    pub fn start(mut command: Command) -> std::io::Result<Self> {
        Self::start_with_source(move |supervisor| supervisor.start(&mut command), Some(Box::new(|| {
            if crate::STOP.load(Ordering::SeqCst) { STOP }
            else if crate::HIDDEN.load(Ordering::SeqCst) { HIDE }
            else if crate::PAUSED.load(Ordering::SeqCst) { PAUSE }
            else { PLAY }
        })))
    }

    #[cfg(test)]
    fn start_with<F>(spawn: F) -> std::io::Result<Self>
    where F: FnOnce(&mut Supervisor) -> std::io::Result<()> + Send + 'static {
        Self::start_with_source(spawn, None)
    }

    fn start_with_source<F>(spawn: F, source: Option<Box<dyn Fn() -> u8 + Send>>) -> std::io::Result<Self>
    where F: FnOnce(&mut Supervisor) -> std::io::Result<()> + Send + 'static {
        let desired = Arc::new(AtomicU8::new(source.as_ref().map_or(PLAY, |read| read())));
        let state = desired.clone();
        #[cfg(test)]
        let finished = Arc::new(std::sync::atomic::AtomicBool::new(false));
        #[cfg(test)]
        let mark_finished = finished.clone();
        let handle = std::thread::Builder::new().name("scene-audio-supervisor".into())
            .spawn(move || {
                supervise(spawn, state, source);
                #[cfg(test)]
                mark_finished.store(true, Ordering::SeqCst);
            })?;
        Ok(Self { desired, thread: handle.thread().clone(), #[cfg(test)] finished })
    }

    pub fn set_state(&self, paused: bool, hidden: bool) {
        self.desired.store(if hidden { HIDE } else if paused { PAUSE } else { PLAY }, Ordering::SeqCst);
        self.thread.unpark();
    }
}

impl Drop for AudioWorker {
    fn drop(&mut self) {
        self.desired.store(STOP, Ordering::SeqCst);
        self.thread.unpark();
    }
}

fn connection_deadline(prepared: bool, applied: u8, streaming: bool, now: Instant) -> Option<Instant> {
    (prepared && applied == PLAY && !streaming).then_some(now + CONNECT_DEADLINE)
}

fn supervise<F>(spawn: F, desired: Arc<AtomicU8>, source: Option<Box<dyn Fn() -> u8 + Send>>)
where F: FnOnce(&mut Supervisor) -> std::io::Result<()> {
    let mut supervisor = Supervisor::new();
    if let Err(e) = spawn(&mut supervisor) {
        eprintln!("wallforge-render: note: scene audio helper launch failed: {e}");
        return;
    }
    // A helper starts paused. There is one outstanding command at most.
    let mut applied = PAUSE;
    let mut pending: Option<(u8, u8)> = None;
    let mut exit_by: Option<Instant> = None;
    let mut prepared_by = Some(Instant::now() + PREPARATION_DEADLINE);
    let mut connect_by: Option<Instant> = None;
    let mut streaming = false;
    let mut last_write: Option<Instant> = None;
    let mut terminating = false;
    loop {
        let now = Instant::now();
        match supervisor.poll(now) {
            Ok(Event::Exited(status)) => {
                if !status.success() && !terminating { eprintln!("wallforge-render: note: scene audio helper exited: {status}"); }
                return;
            }
            Ok(Event::TimedOut) => {
                eprintln!("wallforge-render: note: scene audio helper timed out; killed (queued device audio may remain)");
                terminating = true;
                pending = None;
            }
            Ok(Event::Ack(byte)) => {
                match pending.take() {
                    Some((command, target)) if byte == command => {
                        applied = target;
                        if target == STOP {
                            exit_by = Some(now + DEADLINE);
                        } else if target == PLAY {
                            connect_by = connection_deadline(prepared_by.is_none(), applied, streaming, now);
                            if streaming { last_write = Some(now); }
                        } else {
                            connect_by = None;
                            last_write = None; // paused/hidden: no progress required
                        }
                    }
                    _ => {
                        eprintln!("wallforge-render: note: scene audio helper control error");
                        let _ = supervisor.kill();
                        terminating = true;
                    }
                }
            }
            Ok(Event::Prepared) => {
                prepared_by = None;
                // A resume ACK can arrive before the helper finishes its
                // bounded decode phase. Start the Pulse connect budget only
                // after both preparation and resume have completed.
                connect_by = connection_deadline(true, applied, streaming, now);
            }
            Ok(Event::Streaming) => {
                prepared_by = None;
                connect_by = None;
                streaming = true;
                last_write = Some(now);
            }
            Ok(Event::Progress) => { last_write = Some(now); }
            Ok(Event::Finished) => {
                prepared_by = None;
                connect_by = None;
                terminating = true; // helper will exit after sending terminal status
                exit_by = Some(now + DEADLINE);
            }
            Ok(Event::Failed) => {
                eprintln!("wallforge-render: note: scene audio preparation/playback failed");
                let _ = supervisor.kill();
                terminating = true;
            }
            Ok(Event::Unexpected(byte)) => {
                eprintln!("wallforge-render: note: unexpected audio control byte {byte}");
                let _ = supervisor.kill();
                terminating = true;
            }
            Ok(Event::Idle) => {}
            Err(e) => {
                eprintln!("wallforge-render: note: scene audio helper control failed: {e}");
                let _ = supervisor.kill();
                terminating = true;
            }
        }
        if exit_by.is_some_and(|deadline| now >= deadline) {
            eprintln!("wallforge-render: note: scene audio helper teardown timed out; killing");
            let _ = supervisor.kill();
            terminating = true;
            exit_by = None;
        }
        if !terminating && (prepared_by.is_some_and(|deadline| now >= deadline)
            || connect_by.is_some_and(|deadline| now >= deadline)
            || (applied == PLAY && streaming
                && last_write.is_some_and(|last| now.duration_since(last) >= PROGRESS_DEADLINE))) {
            eprintln!("wallforge-render: note: scene audio startup or playback stalled; killing helper");
            let _ = supervisor.kill();
            terminating = true;
        }
        // Render-loop snapshots can already be stale by the time spawn returns.
        // Shutdown from Drop takes precedence over the live signal state.
        let local = desired.load(Ordering::SeqCst);
        let target = if local == STOP { STOP } else { source.as_ref().map_or(local, |read| read()) };
        if !terminating && pending.is_none() && exit_by.is_none() && target != applied {
            let byte = match target { PLAY => b'r', PAUSE => b'p', HIDE => b'h', _ => b'q' };
            match supervisor.request(byte, DEADLINE, now) {
                Ok(()) => pending = Some((byte, target)),
                Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => {}
                Err(e) => {
                    eprintln!("wallforge-render: note: scene audio helper request failed: {e}");
                    let _ = supervisor.kill();
                    terminating = true;
                }
            }
        }
        // Do not drop an unreaped child while this process remains alive.
        std::thread::park_timeout(Duration::from_millis(20));
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::{Read, Write};
    use std::os::fd::FromRawFd;
    use std::process::Stdio;

    #[test]
    #[ignore = "fake scene-audio subprocess"]
    fn fake_helper() {
        let path = std::env::var_os("WF_WORKER_LOG").unwrap();
        let mut stream = unsafe { std::os::unix::net::UnixStream::from_raw_fd(libc::dup(libc::STDIN_FILENO)) };
        let mut byte = [0];
        while stream.read_exact(&mut byte).is_ok() {
            let mut log = std::fs::OpenOptions::new().create(true).append(true).open(&path).unwrap();
            log.write_all(&byte).unwrap();
            if std::env::var_os("WF_WORKER_STALL").is_some_and(|s| s == std::ffi::OsStr::new(std::str::from_utf8(&byte).unwrap())) {
                loop { std::thread::park(); }
            }
            stream.write_all(&byte).unwrap();
            if byte[0] == b'q' { return; }
        }
    }

    fn command(path: &std::path::Path, stall: Option<&str>) -> Command {
        let mut c = Command::new(std::env::current_exe().unwrap());
        c.args(["--exact", "sound_worker::tests::fake_helper", "--ignored"])
            .env("WF_WORKER_LOG", path).stdout(Stdio::null()).stderr(Stdio::null());
        if let Some(stall) = stall { c.env("WF_WORKER_STALL", stall); }
        c
    }

    fn start_fake(mut command: Command) -> AudioWorker {
        AudioWorker::start_with(move |supervisor| supervisor.start(&mut command)).unwrap()
    }

    fn wait_for(path: &std::path::Path, needle: &[u8]) {
        let until = Instant::now() + Duration::from_secs(5);
        loop {
            if std::fs::read(path).is_ok_and(|b| b.windows(needle.len()).any(|x| x == needle)) { return; }
            assert!(Instant::now() < until, "missing command sequence {:?}", needle);
            std::thread::sleep(Duration::from_millis(5));
        }
    }

    #[test]
    fn connection_deadline_starts_only_after_preparation_and_resume() {
        let now = Instant::now();
        assert!(connection_deadline(false, PLAY, false, now).is_none());
        assert!(connection_deadline(true, PAUSE, false, now).is_none());
        assert!(connection_deadline(true, PLAY, true, now).is_none());
        assert_eq!(connection_deadline(true, PLAY, false, now), Some(now + CONNECT_DEADLINE));
    }

    #[test]
    fn hide_and_shutdown_are_serialized() {
        let path = std::env::temp_dir().join(format!("wf-worker-log-{}", std::process::id()));
        let worker = start_fake(command(&path, None));
        wait_for(&path, b"r");
        worker.set_state(false, true);
        wait_for(&path, b"rh");
        drop(worker);
        wait_for(&path, b"rhq");
        std::fs::remove_file(path).unwrap();
    }

    #[test]
    fn stalled_resume_does_not_send_stale_commands_or_block_drop() {
        let path = std::env::temp_dir().join(format!("wf-worker-stall-{}", std::process::id()));
        let worker = start_fake(command(&path, Some("r")));
        wait_for(&path, b"r");
        worker.set_state(false, true);
        let finished = worker.finished.clone();
        let now = Instant::now();
        drop(worker);
        assert!(now.elapsed() < Duration::from_millis(100));
        std::thread::sleep(DEADLINE + Duration::from_millis(200));
        assert_eq!(std::fs::read(&path).unwrap(), b"r");
        assert!(finished.load(Ordering::SeqCst), "worker did not reap killed child");
        std::fs::remove_file(path).unwrap();
    }

    #[test]
    fn stalled_hide_and_teardown_are_killed_and_reaped() {
        for stalled in ["h", "q"] {
            let path = std::env::temp_dir().join(format!("wf-worker-{stalled}-{}", std::process::id()));
            let worker = start_fake(command(&path, Some(stalled)));
            let finished = worker.finished.clone();
            wait_for(&path, b"r");
            if stalled == "h" {
                worker.set_state(false, true);
                wait_for(&path, b"rh");
            }
            drop(worker);
            if stalled == "q" { wait_for(&path, b"rq"); }
            let until = Instant::now() + Duration::from_secs(5);
            while !finished.load(Ordering::SeqCst) {
                assert!(Instant::now() < until, "stalled helper was not reaped");
                std::thread::sleep(Duration::from_millis(5));
            }
            std::fs::remove_file(path).unwrap();
        }
    }

    #[test]
    fn hide_or_shutdown_before_spawn_returns_never_sends_resume() {
        for hidden in [true, false] {
            let path = std::env::temp_dir().join(format!("wf-worker-spawn-{hidden}-{}", std::process::id()));
            let mut cmd = command(&path, None);
            let (spawned, spawned_rx) = std::sync::mpsc::sync_channel(1);
            let (release, release_rx) = std::sync::mpsc::sync_channel(1);
            let worker = AudioWorker::start_with(move |supervisor| {
                supervisor.start(&mut cmd)?;
                spawned.send(()).unwrap();
                release_rx.recv().unwrap();
                Ok(())
            }).unwrap();
            spawned_rx.recv_timeout(Duration::from_secs(3)).unwrap();
            let finished = worker.finished.clone();
            if hidden {
                worker.set_state(false, true);
                release.send(()).unwrap();
                wait_for(&path, b"h");
                assert!(!std::fs::read(&path).unwrap().contains(&b'r'));
                drop(worker);
            } else {
                drop(worker);
                release.send(()).unwrap();
            }
            wait_for(&path, b"q");
            let until = Instant::now() + Duration::from_secs(5);
            while !finished.load(Ordering::SeqCst) {
                assert!(Instant::now() < until, "helper was not reaped");
                std::thread::sleep(Duration::from_millis(5));
            }
            assert!(!std::fs::read(&path).unwrap().contains(&b'r'));
            std::fs::remove_file(path).unwrap();
        }
    }

    #[test]
    fn live_pause_after_render_sample_blocks_resume_through_spawn() {
        for before_start in [true, false] {
            let path = std::env::temp_dir().join(format!("wf-worker-live-{before_start}-{}", std::process::id()));
            let state = Arc::new(AtomicU8::new(PLAY));
            let sampled = state.load(Ordering::SeqCst);
            assert_eq!(sampled, PLAY); // Render sampled play before the pause arrived.
            if before_start { state.store(PAUSE, Ordering::SeqCst); }
            let (observed_tx, observed_rx) = std::sync::mpsc::sync_channel(8);
            let live = state.clone();
            let source = Box::new(move || {
                let value = live.load(Ordering::SeqCst);
                let _ = observed_tx.try_send(value);
                value
            });
            let (spawned, spawned_rx) = std::sync::mpsc::sync_channel(1);
            let (release, release_rx) = std::sync::mpsc::sync_channel(1);
            let mut cmd = command(&path, None);
            let worker = AudioWorker::start_with_source(move |supervisor| {
                supervisor.start(&mut cmd)?;
                spawned.send(()).unwrap();
                release_rx.recv().unwrap();
                Ok(())
            }, Some(source)).unwrap();
            spawned_rx.recv_timeout(Duration::from_secs(3)).unwrap();
            state.store(PAUSE, Ordering::SeqCst);
            worker.set_state(false, false); // Delayed delivery of the stale render sample.
            while observed_rx.try_recv().is_ok() {}
            release.send(()).unwrap();
            assert_eq!(observed_rx.recv_timeout(Duration::from_secs(3)).unwrap(), PAUSE);
            std::thread::sleep(Duration::from_millis(100));
            assert!(!std::fs::read(&path).unwrap_or_default().contains(&b'r'));
            state.store(PLAY, Ordering::SeqCst);
            wait_for(&path, b"r");
            let finished = worker.finished.clone();
            drop(worker);
            let until = Instant::now() + Duration::from_secs(5);
            while !finished.load(Ordering::SeqCst) {
                assert!(Instant::now() < until, "helper not reaped");
                std::thread::sleep(Duration::from_millis(5));
            }
            std::fs::remove_file(path).unwrap();
        }
    }
}
