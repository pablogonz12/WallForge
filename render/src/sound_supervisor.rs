//! Nonblocking supervision primitive for a future scene-audio helper.
//! The caller must keep polling until the child is reaped, including after kill.
#![allow(dead_code)]

use std::io::{self, Read, Write};
use std::os::unix::net::UnixStream;
use std::os::unix::process::CommandExt;
use std::process::{Child, Command, ExitStatus, Stdio};
use std::time::{Duration, Instant};

pub struct Supervisor {
    child: Option<Child>,
    control: Option<UnixStream>,
    deadline: Option<Instant>,
    killing: bool,
}

#[derive(Debug)]
pub enum Event {
    Idle,
    Ack(u8),
    /// Lifecycle events are separate from request ACKs and do not clear the
    /// outstanding command deadline.
    Prepared,
    Streaming,
    Progress,
    Finished,
    Failed,
    Unexpected(u8),
    TimedOut,
    Exited(ExitStatus),
}

// Called only after fork, before exec; uses async-signal-safe operations.
unsafe fn protect_parent(expected: libc::pid_t) -> io::Result<()> {
    // A setuid binary or file capability must not elevate this helper.
    // This is hardening, not a filesystem/network sandbox: the decoder still
    // has the desktop user's ordinary access until a dedicated sandbox exists.
    if libc::prctl(libc::PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0 {
        return Err(io::Error::last_os_error());
    }
    if libc::prctl(libc::PR_SET_PDEATHSIG, libc::SIGKILL) != 0 {
        return Err(io::Error::last_os_error());
    }
    if libc::getppid() != expected {
        return Err(io::Error::from_raw_os_error(libc::ESRCH));
    }
    Ok(())
}

impl Supervisor {
    pub fn new() -> Self {
        Self { child: None, control: None, deadline: None, killing: false }
    }

    /// Call from the long-lived renderer thread: Linux parent-death signals are
    /// tied to the creating thread, not just the process.
    pub fn start(&mut self, command: &mut Command) -> io::Result<()> {
        if self.child.is_some() {
            return Err(io::Error::new(io::ErrorKind::AlreadyExists, "helper not reaped"));
        }
        let (parent, child) = UnixStream::pair()?;
        parent.set_nonblocking(true)?;
        let parent_pid = unsafe { libc::getpid() };
        command.stdin(Stdio::from(std::os::fd::OwnedFd::from(child)));
        // Only async-signal-safe syscalls may be used in pre_exec.
        unsafe {
            command.pre_exec(move || protect_parent(parent_pid));
        }
        let child = command.spawn()?;
        self.child = Some(child);
        self.control = Some(parent);
        self.killing = false;
        Ok(())
    }

    /// One byte request, one byte acknowledgement; callers may retry WouldBlock.
    pub fn request(&mut self, byte: u8, timeout: Duration, now: Instant) -> io::Result<()> {
        if self.killing || self.deadline.is_some() {
            return Err(io::Error::new(io::ErrorKind::WouldBlock, "helper busy"));
        }
        let control = self.control.as_mut().ok_or_else(|| io::Error::new(io::ErrorKind::NotConnected, "no helper"))?;
        match control.write(&[byte])? {
            1 => { self.deadline = Some(now + timeout); Ok(()) }
            _ => Err(io::Error::new(io::ErrorKind::WriteZero, "helper control closed")),
        }
    }

    /// Sends SIGKILL only; reaping is always deferred to poll().
    pub fn kill(&mut self) -> io::Result<()> {
        if let Some(child) = self.child.as_mut() {
            if !self.killing {
                child.kill()?;
                self.killing = true;
                self.deadline = None;
                self.control = None;
            }
        }
        Ok(())
    }

    pub fn poll(&mut self, now: Instant) -> io::Result<Event> {
        if let Some(child) = self.child.as_mut() {
            if let Some(status) = child.try_wait()? {
                self.child = None;
                self.control = None;
                self.deadline = None;
                self.killing = false;
                return Ok(Event::Exited(status));
            }
        }
        if self.deadline.is_some_and(|d| now >= d) {
            self.kill()?;
            return Ok(Event::TimedOut);
        }
        if let Some(control) = self.control.as_mut() {
            let mut byte = [0];
            match control.read(&mut byte) {
                Ok(1) => return Ok(match byte[0] {
                    b'i' => Event::Prepared,
                    b's' => Event::Streaming,
                    b't' => Event::Progress,
                    b'd' => Event::Finished,
                    b'e' => Event::Failed,
                    ack if self.deadline.take().is_some() => Event::Ack(ack),
                    unknown => Event::Unexpected(unknown),
                }),
                Ok(0) => return Err(io::Error::new(io::ErrorKind::UnexpectedEof, "helper control closed")),
                Ok(_) => unreachable!(),
                Err(e) if e.kind() == io::ErrorKind::WouldBlock => {},
                Err(e) => return Err(e),
            }
        }
        Ok(Event::Idle)
    }
}

impl Drop for Supervisor {
    fn drop(&mut self) {
        // Never block the renderer. Integration must poll until reaped before
        // dropping; this is only a last-resort termination, not a reaper.
        let _ = self.kill();
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    #[ignore = "fake helper subprocess"]
    fn fake_child() {
        let mut input = std::io::stdin().lock();
        let mut stream = unsafe { UnixStream::from_raw_fd(libc::dup(libc::STDIN_FILENO)) };
        if std::env::var_os("WF_FAKE_STATUS").is_some() {
            stream.write_all(b"i").unwrap();
        }
        let mut byte = [0];
        input.read_exact(&mut byte).unwrap();
        if byte[0] == b'a' { stream.write_all(b"y").unwrap(); }
        if let Some(path) = std::env::var_os("WF_TEST_STALL_FILE") {
            std::fs::write(path, byte).unwrap();
        }
        loop { std::thread::park(); }
    }

    use std::os::fd::FromRawFd;

    fn child_command() -> Command {
        let mut cmd = Command::new(std::env::current_exe().unwrap());
        cmd.args(["--exact", "sound_supervisor::tests::fake_child", "--ignored"])
            .stdout(Stdio::null()).stderr(Stdio::null());
        cmd
    }

    #[test]
    fn parent_race_check_rejects_changed_parent() {
        let mut command = child_command();
        unsafe { command.pre_exec(|| protect_parent(-1)); }
        assert_eq!(command.spawn().unwrap_err().raw_os_error(), Some(libc::ESRCH));
    }

    fn reap(s: &mut Supervisor) {
        let until = Instant::now() + Duration::from_secs(3);
        loop {
            if matches!(s.poll(Instant::now()).unwrap(), Event::Exited(_)) { return; }
            assert!(Instant::now() < until, "child not reaped");
            std::thread::yield_now();
        }
    }

    #[test]
    fn unsolicited_preparation_event_does_not_ack_a_pending_command() {
        let mut s = Supervisor::new();
        let mut cmd = child_command();
        cmd.env("WF_FAKE_STATUS", "1");
        s.start(&mut cmd).unwrap();
        let now = Instant::now();
        s.request(b'a', Duration::from_secs(3), now).unwrap();
        let mut prepared = false;
        let mut acked = false;
        while !acked {
            match s.poll(Instant::now()).unwrap() {
                Event::Prepared => {
                    assert!(!prepared);
                    prepared = true;
                    assert!(s.deadline.is_some(), "startup readiness must not finish command ACK");
                },
                Event::Ack(b'y') => {
                    assert!(prepared);
                    acked = true;
                },
                Event::Idle => {},
                event => panic!("unexpected status: {event:?}"),
            }
            assert!(now.elapsed() < Duration::from_secs(3));
            std::thread::yield_now();
        }
        s.kill().unwrap();
        reap(&mut s);
    }

    #[test]
    fn timeout_kills_and_prevents_replacement_until_reaped() {
        // Distinct protocol operations all have the same deadline machinery.
        for operation in [b'o', b'w', b'f', b't'] {
            let mut s = Supervisor::new();
            let path = std::env::temp_dir().join(format!("wf-stall-{}-{operation}", std::process::id()));
            let mut command = child_command();
            command.env("WF_TEST_STALL_FILE", &path);
            s.start(&mut command).unwrap();
            let now = Instant::now();
            s.request(operation, Duration::from_secs(3), now).unwrap();
            let start = Instant::now();
            loop {
                if std::fs::read(&path).is_ok_and(|bytes| bytes == [operation]) { break; }
                assert!(start.elapsed() < Duration::from_secs(3), "fake child did not reach stall");
                std::thread::yield_now();
            }
            assert!(matches!(s.poll(now).unwrap(), Event::Idle));
            let check = Instant::now();
            assert!(matches!(s.poll(now + Duration::from_secs(4)).unwrap(), Event::TimedOut));
            assert!(check.elapsed() < Duration::from_secs(1), "control blocked");
            assert_eq!(s.start(&mut child_command()).unwrap_err().kind(), io::ErrorKind::AlreadyExists);
            reap(&mut s);
            std::fs::remove_file(path).unwrap();
            s.start(&mut child_command()).unwrap();
            s.kill().unwrap();
            reap(&mut s);
        }
    }

    #[test]
    fn acknowledges_without_blocking_and_can_be_killed() {
        let mut s = Supervisor::new();
        s.start(&mut child_command()).unwrap();
        let now = Instant::now();
        s.request(b'a', Duration::from_secs(3), now).unwrap();
        loop {
            match s.poll(Instant::now()).unwrap() {
                Event::Ack(b'y') => break,
                Event::Idle => {},
                e => panic!("unexpected {e:?}"),
            }
            assert!(now.elapsed() < Duration::from_secs(3));
            std::thread::yield_now();
        }
        s.kill().unwrap();
        reap(&mut s);
    }

    #[test]
    #[ignore = "parent-death subprocess"]
    fn fake_parent() {
        let path = std::env::var_os("WF_TEST_PID_FILE").unwrap();
        let mut s = Supervisor::new();
        s.start(&mut child_command()).unwrap();
        std::fs::write(path, s.child.as_ref().unwrap().id().to_string()).unwrap();
        loop { std::thread::park(); }
    }

    #[test]
    fn helper_dies_when_parent_is_killed() {
        let path = std::env::temp_dir().join(format!("wf-parent-test-{}", std::process::id()));
        let _ = std::fs::remove_file(&path);
        let mut parent = Command::new(std::env::current_exe().unwrap())
            .args(["--exact", "sound_supervisor::tests::fake_parent", "--ignored"])
            .env("WF_TEST_PID_FILE", &path)
            .stdout(Stdio::null()).stderr(Stdio::null()).spawn().unwrap();
        let until = Instant::now() + Duration::from_secs(3);
        let pid: i32 = loop {
            if let Ok(text) = std::fs::read_to_string(&path) {
                if let Ok(pid) = text.parse() { break pid; }
            }
            if Instant::now() >= until {
                let _ = parent.kill();
                let _ = parent.wait();
                panic!("fake parent did not start helper");
            }
            std::thread::yield_now();
        };
        parent.kill().unwrap();
        parent.wait().unwrap();
        let until = Instant::now() + Duration::from_secs(3);
        loop {
            let stat = std::fs::read_to_string(format!("/proc/{pid}/stat"));
            // A zombie is dead, although the system's init may not have reaped it yet.
            if stat.as_ref().map_or(true, |s| s.rsplit_once(") ").is_some_and(|(_, tail)| tail.starts_with('Z'))) { break; }
            if Instant::now() >= until {
                unsafe { libc::kill(pid, libc::SIGKILL); }
                panic!("helper survived parent death");
            }
            std::thread::yield_now();
        }
        std::fs::remove_file(path).unwrap();
    }
}
