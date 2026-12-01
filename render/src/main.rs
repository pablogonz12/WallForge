mod audio;
mod audiocap;
mod check;
mod egl;
mod engine;
mod gfx;
mod particles;
mod pkg;
mod scene;
mod scene_run;
mod scene_sound;
mod sound_supervisor;
mod sound_worker;
mod text;
mod clock;
mod scriptvis;
mod shader;
mod tex;
mod testgen;
mod video;

use egl::*;
use gfx::{Gfx, Scaling};
use std::collections::VecDeque;
use std::ffi::c_void;
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant};
use wayland_client::globals::{registry_queue_init, GlobalListContents};
use wayland_client::protocol::{wl_callback, wl_compositor, wl_output, wl_region, wl_registry, wl_surface};
use wayland_client::{Connection, Dispatch, Proxy, QueueHandle};
use wayland_protocols::wp::fractional_scale::v1::client::{wp_fractional_scale_manager_v1, wp_fractional_scale_v1};
use wayland_protocols::wp::viewporter::client::{wp_viewport, wp_viewporter};
use wayland_protocols::xdg::shell::client::{xdg_surface, xdg_toplevel, xdg_wm_base};
use wayland_protocols_wlr::layer_shell::v1::client::{zwlr_layer_shell_v1, zwlr_layer_surface_v1};

static STOP: AtomicBool = AtomicBool::new(false);
/// A `--hidden` spare draws (warm GL, textures, decoder) but never presents, so the compositor has nothing to show
/// or sample, until SIGUSR1 clears this.
pub static HIDDEN: AtomicBool = AtomicBool::new(false);
/// SIGUSR2 pauses all work (no decode, no draw, no timers: the loop blocks until a signal or compositor event);
/// SIGUSR1 resumes. The daemon sends these while a fullscreen window covers this output.
pub static PAUSED: AtomicBool = AtomicBool::new(false);
extern "C" fn on_usr2(_: i32) {
    PAUSED.store(true, Ordering::SeqCst);
    wake_signal_pipe();
}
extern "C" fn on_usr1(_: i32) {
    HIDDEN.store(false, Ordering::SeqCst);
    PAUSED.store(false, Ordering::SeqCst);
    wake_signal_pipe();
}
static SIG_PIPE_W: std::sync::atomic::AtomicI32 = std::sync::atomic::AtomicI32::new(-1);

// A wake pipe is preferable because hidden/paused renderers can sleep
// indefinitely. If FD allocation fails, preserve availability by checking
// signal state at a bounded rate instead of terminating the renderer.
fn poll_timeout(computed: i32, pipe_ok: bool) -> i32 {
    if pipe_ok { computed } else if computed < 0 { 250 } else { computed.min(250) }
}

#[cfg(test)]
#[test]
fn pipe_failure_retains_bounded_signal_poll() {
    assert_eq!(poll_timeout(-1, true), -1);
    assert_eq!(poll_timeout(600, true), 600);
    assert_eq!(poll_timeout(-1, false), 250);
    assert_eq!(poll_timeout(600, false), 250);
    assert_eq!(poll_timeout(30, false), 30);
}
// Both pipe ends remain open until process exit. A full nonblocking pipe already
// contains a wakeup; preserve errno because this can interrupt arbitrary code.
fn wake_signal_pipe() {
    unsafe {
        let errno = libc::__errno_location();
        let saved = *errno;
        let fd = SIG_PIPE_W.load(Ordering::SeqCst);
        if fd >= 0 {
            loop {
                let rc = libc::write(fd, [1u8].as_ptr().cast(), 1);
                if rc >= 0 || *errno != libc::EINTR { break; }
            }
        }
        *errno = saved;
    }
}

#[cfg(test)]
mod signal_wake_tests {
    use super::*;
    use std::sync::Barrier;

    #[test]
    #[ignore = "runs with process-wide signal handlers in a subprocess"]
    fn signal_child() {
        let mut pipe = [-1; 2];
        unsafe {
            assert_eq!(libc::pipe2(pipe.as_mut_ptr(), libc::O_NONBLOCK | libc::O_CLOEXEC), 0);
            SIG_PIPE_W.store(pipe[1], Ordering::SeqCst);
            let mut action: libc::sigaction = std::mem::zeroed();
            action.sa_sigaction = on_usr2 as *const () as usize;
            libc::sigemptyset(&mut action.sa_mask);
            assert_eq!(libc::sigaction(libc::SIGUSR2, &action, std::ptr::null_mut()), 0);
        }
        PAUSED.store(false, Ordering::SeqCst);
        let barrier = std::sync::Arc::new(Barrier::new(2));
        let other = barrier.clone();
        let thread = std::thread::spawn(move || {
            unsafe {
                let mut set: libc::sigset_t = std::mem::zeroed();
                libc::sigemptyset(&mut set);
                libc::sigaddset(&mut set, libc::SIGUSR2);
                assert_eq!(libc::pthread_sigmask(libc::SIG_UNBLOCK, &set, std::ptr::null_mut()), 0);
            }
            other.wait();
            std::thread::sleep(Duration::from_millis(50));
            assert_eq!(unsafe { libc::pthread_kill(libc::pthread_self(), libc::SIGUSR2) }, 0);
        });
        barrier.wait();
        let start = Instant::now();
        let mut fd = libc::pollfd { fd: pipe[0], events: libc::POLLIN, revents: 0 };
        assert_eq!(unsafe { libc::poll(&mut fd, 1, 1000) }, 1);
        assert_ne!(fd.revents & libc::POLLIN, 0);
        assert!(PAUSED.load(Ordering::SeqCst));
        assert!(start.elapsed() < Duration::from_millis(900));
        thread.join().unwrap();

        // A full pipe must not block the signal handler, and remains readable.
        let bytes = [1u8; 4096];
        while unsafe { libc::write(pipe[1], bytes.as_ptr().cast(), bytes.len()) } > 0 {}
        on_usr2(libc::SIGUSR2);
        assert_eq!(unsafe { libc::poll(&mut fd, 1, 0) }, 1);
    }

    #[test]
    fn signal_on_other_thread_wakes_poll() {
        let status = std::process::Command::new(std::env::current_exe().unwrap())
            .args(["--exact", "signal_wake_tests::signal_child", "--ignored"])
            .status().unwrap();
        assert!(status.success());
    }
}

extern "C" fn on_signal(_: i32) {
    STOP.store(true, Ordering::SeqCst);
    wake_signal_pipe();
}

/// Watchdog: ffmpeg (frame threads) and VAAPI can block forever on corrupt streams / GPU faults.
/// The main thread marks when it enters the decoder; a helper checks every 2 s and aborts if one call took > 6 s.
static DECODING_SINCE_MS: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);
fn now_ms(base: &Instant) -> u64 { base.elapsed().as_millis() as u64 + 1 }
fn spawn_watchdog(base: Instant) {
    let _ = std::thread::Builder::new().name("watchdog".into()).spawn(move || loop {
        std::thread::sleep(Duration::from_secs(2));
        let since = DECODING_SINCE_MS.load(Ordering::Relaxed);
        if since != 0 && now_ms(&base).saturating_sub(since) > 6000 {
            eprintln!("wallforge-render: decoder stalled for more than 6 s (corrupt file or GPU fault); exiting");
            unsafe { libc::_exit(1) };
        }
    });
}

fn fatal(msg: &str) -> ! { eprintln!("wallforge-render: {msg}"); std::process::exit(1) }

struct Args {
    audio_helper: bool,
    scene_audio: bool,
    output: String,
    bg: PathBuf,
    scaling: Scaling,
    fps: f64,
    layer: zwlr_layer_shell_v1::Layer,
    window: bool,
    duration: Option<f64>,
    force_sw: bool,
    disable_bloom: bool,
    volume: u32,
    silent: bool,
    check: bool,
    assets_dir: Option<PathBuf>,
    props: Vec<(String, String)>,
    make_test: Option<PathBuf>,
    with_tone: bool,
    screenshot: Option<PathBuf>,
    shot_size: (i32, i32),
    shot_time: f32,
    scale: u32,
    ready_file: Option<String>,
    hidden: bool,
}

fn usage() -> ! {
    eprintln!("usage: wallforge-render --output NAME --bg <dir|video> [--scaling fill|fit|stretch] [--fps N] \
               [--scale 25..100] [--hidden] [--layer background|bottom|top|overlay] [--window] [--silent] [--experimental-scene-sound] [--no-audio-processing] [--volume N] [--duration SECS] [--software] [--disable-particles] [--disable-bloom] [--assets-dir DIR] [--set-property key=value]...\n       wallforge-render --check <dir|video>   (probe, print one JSON line, no window)");
    std::process::exit(2)
}

fn parse_args() -> Args {
    let mut a = Args { audio_helper: false, scene_audio: false, output: String::new(), bg: PathBuf::new(), scaling: Scaling::Fill, fps: 30.0,
        layer: zwlr_layer_shell_v1::Layer::Background, window: false, duration: None, force_sw: false, disable_bloom: false, volume: 100, silent: false, check: false, assets_dir: None, props: vec![], make_test: None, with_tone: false, screenshot: None, ready_file: None, hidden: false, shot_size: (1920, 1080), shot_time: 0.0, scale: 100 };
    let mut it = std::env::args().skip(1);
    while let Some(k) = it.next() {
        let mut val = || it.next().unwrap_or_else(|| usage());
        match k.as_str() {
            "--scene-audio-helper" => a.audio_helper = true,
            "--experimental-scene-sound" => a.scene_audio = true,
            "--output" => a.output = val(),
            "--bg" => a.bg = PathBuf::from(val()),
            "--scaling" => a.scaling = match val().as_str() { "fill" => Scaling::Fill, "fit" => Scaling::Fit, "stretch" => Scaling::Stretch, _ => usage() },
            "--fps" => a.fps = val().parse().unwrap_or_else(|_| usage()),
            "--scale" => a.scale = val().parse::<u32>().unwrap_or_else(|_| usage()).clamp(25, 100),
            "--layer" => a.layer = match val().as_str() {
                "background" => zwlr_layer_shell_v1::Layer::Background, "bottom" => zwlr_layer_shell_v1::Layer::Bottom,
                "top" => zwlr_layer_shell_v1::Layer::Top, "overlay" => zwlr_layer_shell_v1::Layer::Overlay, _ => usage() },
            "--duration" => a.duration = Some(val().parse().unwrap_or_else(|_| usage())),
            "--volume" => a.volume = val().parse::<u32>().unwrap_or_else(|_| usage()).min(100),
            "--silent" => a.silent = true,
            "--no-audio-processing" => audiocap::DISABLED.store(true, Ordering::Relaxed),
            "--software" => a.force_sw = true,
            "--disable-particles" => particles::DISABLED.store(true, Ordering::Relaxed),
            "--disable-bloom" => a.disable_bloom = true,
            "--assets-dir" => a.assets_dir = Some(PathBuf::from(val())),
            "--window" => a.window = true,
            "--ready-file" => a.ready_file = Some(val()),
            "--hidden" => a.hidden = true,
            "--set-property" => { let v = val(); match v.split_once('=') { Some((k, x)) => a.props.push((k.to_string(), x.to_string())), None => usage() } }
            "--screenshot" => a.screenshot = Some(PathBuf::from(val())),
            "--screenshot-size" => { let v = val(); match v.split_once('x').and_then(|(w, h)| Some((w.parse().ok()?, h.parse().ok()?))) { Some(s) => a.shot_size = s, None => usage() } }
            "--screenshot-time" => a.shot_time = val().parse().unwrap_or_else(|_| usage()),
            "--make-test-scene" => { a.make_test = Some(PathBuf::from(val())); }
            "--with-tone" => a.with_tone = true,
            "--check" => { a.check = true; a.bg = PathBuf::from(val()); }
            _ => usage(),
        }
    }
    if a.with_tone && a.make_test.is_none() { usage(); }
    if a.audio_helper {
        if a.bg.as_os_str().is_empty() { usage(); }
        return a;
    }
    if a.check || a.make_test.is_some() { return a; }
    if (a.output.is_empty() && a.screenshot.is_none()) || a.bg.as_os_str().is_empty() || a.fps <= 0.0 { usage() }
    a
}

fn resolve_video(bg: &PathBuf) -> Result<String, String> {
    if bg.is_dir() {
        let txt = std::fs::read_to_string(bg.join("project.json")).map_err(|e| format!("project.json: {e}"))?;
        let j: serde_json::Value = crate::pkg::parse_json(&txt).ok_or("project.json: invalid JSON")?;
        let ty = j["type"].as_str().unwrap_or("").to_lowercase();
        if ty != "video" { return Err(format!("unsupported wallpaper type '{ty}' (only video)")); }
        let f = j["file"].as_str().ok_or("project.json has no \"file\"")?;
        Ok(bg.join(f).to_string_lossy().into_owned())
    } else { Ok(bg.to_string_lossy().into_owned()) }
}

struct App {
    outputs: Vec<(wl_output::WlOutput, Option<String>, i32, (i32, i32))>,
    configured: bool,
    closed: bool,
    size: (i32, i32),
    resized: bool,
    cb_ready: bool,
    ready_file: Option<String>,
    fb: (i32, i32), // --window: logical size of the target output, used when the toplevel configure says 0x0
    pend: (i32, i32), // --window: size from the last xdg_toplevel configure
    frac: u32, // preferred fractional scale in 1/120 (0 = unknown)
}

impl Dispatch<wl_registry::WlRegistry, GlobalListContents> for App {
    fn event(_: &mut Self, _: &wl_registry::WlRegistry, _: wl_registry::Event, _: &GlobalListContents, _: &Connection, _: &QueueHandle<Self>) {}
}
impl Dispatch<wp_viewporter::WpViewporter, ()> for App {
    fn event(_: &mut Self, _: &wp_viewporter::WpViewporter, _: wp_viewporter::Event, _: &(), _: &Connection, _: &QueueHandle<Self>) {}
}
impl Dispatch<wp_viewport::WpViewport, ()> for App {
    fn event(_: &mut Self, _: &wp_viewport::WpViewport, _: wp_viewport::Event, _: &(), _: &Connection, _: &QueueHandle<Self>) {}
}
impl Dispatch<wp_fractional_scale_manager_v1::WpFractionalScaleManagerV1, ()> for App {
    fn event(_: &mut Self, _: &wp_fractional_scale_manager_v1::WpFractionalScaleManagerV1, _: wp_fractional_scale_manager_v1::Event, _: &(), _: &Connection, _: &QueueHandle<Self>) {}
}
impl Dispatch<wp_fractional_scale_v1::WpFractionalScaleV1, ()> for App {
    fn event(s: &mut Self, _: &wp_fractional_scale_v1::WpFractionalScaleV1, e: wp_fractional_scale_v1::Event, _: &(), _: &Connection, _: &QueueHandle<Self>) {
        if let wp_fractional_scale_v1::Event::PreferredScale { scale } = e { if scale != s.frac { s.frac = scale; s.resized = true; } }
    }
}
impl Dispatch<wl_compositor::WlCompositor, ()> for App {
    fn event(_: &mut Self, _: &wl_compositor::WlCompositor, _: wl_compositor::Event, _: &(), _: &Connection, _: &QueueHandle<Self>) {}
}
impl Dispatch<wl_region::WlRegion, ()> for App {
    fn event(_: &mut Self, _: &wl_region::WlRegion, _: wl_region::Event, _: &(), _: &Connection, _: &QueueHandle<Self>) {}
}
impl Dispatch<wl_surface::WlSurface, ()> for App {
    fn event(_: &mut Self, _: &wl_surface::WlSurface, _: wl_surface::Event, _: &(), _: &Connection, _: &QueueHandle<Self>) {}
}
impl Dispatch<zwlr_layer_shell_v1::ZwlrLayerShellV1, ()> for App {
    fn event(_: &mut Self, _: &zwlr_layer_shell_v1::ZwlrLayerShellV1, _: zwlr_layer_shell_v1::Event, _: &(), _: &Connection, _: &QueueHandle<Self>) {}
}
impl Dispatch<xdg_wm_base::XdgWmBase, ()> for App {
    fn event(_: &mut Self, b: &xdg_wm_base::XdgWmBase, e: xdg_wm_base::Event, _: &(), _: &Connection, _: &QueueHandle<Self>) {
        if let xdg_wm_base::Event::Ping { serial } = e { b.pong(serial); }
    }
}
impl Dispatch<xdg_surface::XdgSurface, ()> for App {
    fn event(s: &mut Self, x: &xdg_surface::XdgSurface, e: xdg_surface::Event, _: &(), _: &Connection, _: &QueueHandle<Self>) {
        if let xdg_surface::Event::Configure { serial } = e {
            x.ack_configure(serial);
            // Window mode: the compositor sizes the window to its work area (e.g. 1920x1048), but the wallpaper has to cover the
            // whole output, so the output size wins and the configure size is only a fallback.
            let sz = if s.fb.0 > 0 && s.fb.1 > 0 { s.fb } else { s.pend };
            if sz != s.size { s.size = sz; s.resized = true; }
            s.configured = true;
        }
    }
}
impl Dispatch<xdg_toplevel::XdgToplevel, ()> for App {
    fn event(s: &mut Self, _: &xdg_toplevel::XdgToplevel, e: xdg_toplevel::Event, _: &(), _: &Connection, _: &QueueHandle<Self>) {
        match e {
            xdg_toplevel::Event::Configure { width, height, .. } => s.pend = (width, height),
            xdg_toplevel::Event::Close => s.closed = true,
            _ => {}
        }
    }
}

/// Where the wallpaper surface lives: a wlr layer surface, or with `--window` a plain xdg toplevel titled
/// `@wallforge!<output>` that a compositor-side helper (GNOME Shell extension) pins behind all windows.
pub enum Shell { Layer(zwlr_layer_shell_v1::ZwlrLayerShellV1), Window(xdg_wm_base::XdgWmBase) }
pub enum Role { Layer(zwlr_layer_surface_v1::ZwlrLayerSurfaceV1), Window(xdg_toplevel::XdgToplevel, xdg_surface::XdgSurface) }
pub fn bind_shell(globals: &wayland_client::globals::GlobalList, qh: &QueueHandle<App>, window: bool) -> Shell {
    if window {
        return Shell::Window(globals.bind(qh, 1..=6, ()).unwrap_or_else(|_| { eprintln!("wallforge-render: this compositor does not implement xdg-shell"); std::process::exit(2) }));
    }
    // Layer-shell is how a wallpaper gets attached behind every window. GNOME Shell does not implement it,
    // so say what is wrong and what to do instead of dying with a protocol bind error.
    match globals.bind(qh, 1..=4, ()) {
        Ok(s) => Shell::Layer(s),
        Err(_) => {
            eprintln!("wallforge-render: this compositor does not implement wlr-layer-shell, so a wallpaper cannot be \
                       placed behind your windows.");
            eprintln!("  Supported: niri, Hyprland, Sway, river, Wayfire, labwc, KDE Plasma 6.7+.");
            eprintln!("  GNOME Shell does not implement it: run with --window plus the WallForge GNOME Shell extension, which pins the window behind all others.");
            std::process::exit(2);
        }
    }
}
impl Shell {
    pub fn attach(&self, qh: &QueueHandle<App>, surface: &wl_surface::WlSurface, out: &wl_output::WlOutput, args: &Args) -> Role {
        match self {
            Shell::Layer(shell) => {
                let layer = shell.get_layer_surface(surface, Some(out), args.layer, "wallforge".into(), qh, ());
                layer.set_anchor(zwlr_layer_surface_v1::Anchor::Top | zwlr_layer_surface_v1::Anchor::Bottom | zwlr_layer_surface_v1::Anchor::Left | zwlr_layer_surface_v1::Anchor::Right);
                layer.set_exclusive_zone(-1);
                layer.set_size(0, 0);
                layer.set_keyboard_interactivity(zwlr_layer_surface_v1::KeyboardInteractivity::None);
                Role::Layer(layer)
            }
            Shell::Window(wm) => {
                let xs = wm.get_xdg_surface(surface, qh, ());
                let top = xs.get_toplevel(qh, ());
                top.set_title(format!("@wallforge!{}", args.output));
                top.set_app_id("dev.wallforge.Renderer".into());
                Role::Window(top, xs)
            }
        }
    }
}
impl Role {
    pub fn destroy(&self) { match self { Role::Layer(l) => l.destroy(), Role::Window(t, x) => { t.destroy(); x.destroy(); } } }
}

impl Dispatch<wl_callback::WlCallback, ()> for App {
    fn event(s: &mut Self, _: &wl_callback::WlCallback, e: wl_callback::Event, _: &(), _: &Connection, _: &QueueHandle<Self>) {
        if let wl_callback::Event::Done { .. } = e { s.cb_ready = true; }
    }
}
impl Dispatch<wl_output::WlOutput, ()> for App {
    fn event(s: &mut Self, o: &wl_output::WlOutput, e: wl_output::Event, _: &(), _: &Connection, _: &QueueHandle<Self>) {
        let Some(ent) = s.outputs.iter_mut().find(|x| &x.0 == o) else { return };
        match e {
            wl_output::Event::Name { name } => ent.1 = Some(name),
            wl_output::Event::Scale { factor } => ent.2 = factor,
            wl_output::Event::Mode { flags, width, height, .. } => if flags.into_result().map_or(false, |f| f.contains(wl_output::Mode::Current)) { ent.3 = (width, height) },
            _ => {}
        }
    }
}
impl Dispatch<zwlr_layer_surface_v1::ZwlrLayerSurfaceV1, ()> for App {
    fn event(s: &mut Self, l: &zwlr_layer_surface_v1::ZwlrLayerSurfaceV1, e: zwlr_layer_surface_v1::Event, _: &(), _: &Connection, _: &QueueHandle<Self>) {
        match e {
            zwlr_layer_surface_v1::Event::Configure { serial, width, height } => {
                l.ack_configure(serial);
                let sz = (width as i32, height as i32);
                if sz != s.size { s.size = sz; s.resized = true; }
                s.configured = true;
            }
            zwlr_layer_surface_v1::Event::Closed => s.closed = true,
            _ => {}
        }
    }
}

fn main() {
    let t_proc = Instant::now();
    std::panic::set_hook(Box::new(|info| {
        let m = info.payload().downcast_ref::<&str>().map(|s| s.to_string())
            .or_else(|| info.payload().downcast_ref::<String>().cloned()).unwrap_or_else(|| "panic".into());
        let th = std::thread::current();
        let loc = info.location().map(|l| format!(" ({}:{})", l.file().rsplit('/').next().unwrap_or(""), l.line())).unwrap_or_default();
        let line = m.lines().next().unwrap_or("panic");
        if th.name() == Some("audio") {
            eprintln!("wallforge-render: audio thread failed: {line}{loc}; continuing without audio");
        } else {
            eprintln!("wallforge-render: fatal: {line}{loc}");
            std::process::exit(1);
        }
    }));
    let args = parse_args();
    if args.audio_helper {
        scene_sound::helper_main(&args);
        return;
    }
    if let Some(d) = &args.make_test {
        testgen::make(d, args.with_tone).unwrap_or_else(|e| fatal(&e));
        println!("{}", d.display());
        return;
    }
    if scene_run::is_scene(&args.bg) {
        if args.check { scene_run::check(&args); }
        scene_run::run(args);
        return;
    }
    let video_path = resolve_video(&args.bg).unwrap_or_else(|e| {
        if args.check { println!("{}", serde_json::json!({"ok": false, "error": e})); }
        fatal(&e)
    });
    if args.check {
        let b = Instant::now();
        spawn_watchdog(b);
        DECODING_SINCE_MS.store(now_ms(&b), Ordering::Relaxed);
        match check::probe(&video_path) {
            Ok(v) => { println!("{v}"); return; }
            Err(e) => { println!("{}", serde_json::json!({"ok": false, "error": e})); fatal(&e) }
        }
    }
    // open the decoder first: bad files fail fast, before any Wayland / EGL work
    let mut dec = video::Decoder::open(&video_path, !args.force_sw, args.fps).unwrap_or_else(|e| fatal(&e));
    if std::env::var_os("WALLFORGE_FFMPEG_LOG").is_none() { unsafe { ffmpeg_sys_next::av_log_set_level(ffmpeg_sys_next::AV_LOG_QUIET) }; }
    let wd_base = Instant::now();
    spawn_watchdog(wd_base);
    let mut sig_pipe = [-1i32; 2];
    let wake_pipe_ok = unsafe { libc::pipe2(sig_pipe.as_mut_ptr(), libc::O_NONBLOCK | libc::O_CLOEXEC) == 0 };
    if wake_pipe_ok {
        SIG_PIPE_W.store(sig_pipe[1], Ordering::SeqCst);
    } else {
        eprintln!("wallforge-render: note: signal wake pipe unavailable; using timed fallback");
    }
    unsafe {
        let mut sa: libc::sigaction = std::mem::zeroed();
        sa.sa_sigaction = on_signal as *const () as usize;
        libc::sigaction(libc::SIGTERM, &sa, std::ptr::null_mut());
        libc::sigaction(libc::SIGINT, &sa, std::ptr::null_mut());
        if args.hidden { HIDDEN.store(true, Ordering::SeqCst); }
        let mut su: libc::sigaction = std::mem::zeroed(); su.sa_sigaction = on_usr1 as *const () as usize; libc::sigaction(libc::SIGUSR1, &su, std::ptr::null_mut());
        su.sa_sigaction = on_usr2 as *const () as usize; libc::sigaction(libc::SIGUSR2, &su, std::ptr::null_mut());
    }

    let conn = Connection::connect_to_env().unwrap_or_else(|e| { eprintln!("wayland connect: {e}"); std::process::exit(1) });
    let (globals, mut queue) = registry_queue_init::<App>(&conn).expect("registry");
    let qh = queue.handle();
    let mut app = App { outputs: vec![], configured: false, closed: false, size: (0, 0), resized: false, cb_ready: true, ready_file: args.ready_file.clone(), fb: (0, 0), pend: (0, 0), frac: 0 };
    let compositor: wl_compositor::WlCompositor = globals.bind(&qh, 4..=6, ()).expect("wl_compositor");
    let shell = bind_shell(&globals, &qh, args.window);
    let outs: Vec<(u32, u32)> = globals.contents().with_list(|l| l.iter().filter(|g| g.interface == "wl_output").map(|g| (g.name, g.version)).collect());
    for (name, ver) in outs {
        let o = globals.registry().bind::<wl_output::WlOutput, _, _>(name, ver.min(4), &qh, ());
        app.outputs.push((o, None, 1, (0, 0)));
    }
    queue.roundtrip(&mut app).unwrap();
    queue.roundtrip(&mut app).unwrap();
    let Some((out, _, scale, mode)) = app.outputs.iter().find(|o| o.1.as_deref() == Some(args.output.as_str())).cloned() else {
        let names: Vec<_> = app.outputs.iter().filter_map(|o| o.1.clone()).collect();
        eprintln!("wallforge-render: output {} not found (have: {})", args.output, names.join(", "));
        std::process::exit(1)
    };

    app.fb = (mode.0 / scale.max(1), mode.1 / scale.max(1));
    let surface = compositor.create_surface(&qh, ());
    let empty = compositor.create_region(&qh, ());
    surface.set_input_region(Some(&empty));
    empty.destroy();
    let layer = shell.attach(&qh, &surface, &out, &args);
    let vpr: Option<wp_viewporter::WpViewporter> = globals.bind(&qh, 1..=1, ()).ok();
    let fsm: Option<wp_fractional_scale_manager_v1::WpFractionalScaleManagerV1> = globals.bind(&qh, 1..=1, ()).ok();
    let viewport = vpr.as_ref().map(|v| v.get_viewport(&surface, &qh, ()));
    let _fs = match (&fsm, &viewport) { (Some(m), Some(_)) => Some(m.get_fractional_scale(&surface, &qh, ())), _ => None };
    if _fs.is_none() && scale > 1 { surface.set_buffer_scale(scale); }
    surface.commit();
    while !app.configured && !app.closed {
        queue.blocking_dispatch(&mut app).unwrap();
    }
    if app.closed { eprintln!("layer surface closed"); return; }

    // ---- EGL ----
    if _fs.is_some() { let _ = queue.roundtrip(&mut app); }
    app.resized = false;
    eprintln!("wallforge-render: fractional-scale={} viewporter={} preferred={}", fsm.is_some(), vpr.is_some(), app.frac as f64 / 120.0);
    // buffer size in physical pixels: fractional scale (wp-viewporter) or integer output scale
    let phys = |logical: (i32, i32), frac: u32| -> (i32, i32) {
        if _fs.is_some() && frac > 0 {
            (((logical.0 as i64 * frac as i64 + 60) / 120) as i32, ((logical.1 as i64 * frac as i64 + 60) / 120) as i32)
        } else { (logical.0 * scale, logical.1 * scale) }
    };
    let native = std::env::var("WF_NATIVE").map(|v| v != "0").unwrap_or(false);
    let ((mut bw, mut bh), mut is_native) = layout(&viewport, _fs.is_some(), app.frac, app.size, phys(app.size, app.frac), (dec.width, dec.height), native, args.scaling);
    let wl_display = conn.backend().display_ptr() as *mut c_void;
    let (dpy, ctx, esurf, win);
    unsafe {
        dpy = eglGetPlatformDisplay(EGL_PLATFORM_WAYLAND_KHR, wl_display, std::ptr::null());
        let (mut ma, mut mi) = (0, 0);
        assert!(eglInitialize(dpy, &mut ma, &mut mi) != 0, "eglInitialize");
        eglBindAPI(EGL_OPENGL_ES_API);
        let ca = [EGL_SURFACE_TYPE, EGL_WINDOW_BIT, EGL_RENDERABLE_TYPE, EGL_OPENGL_ES3_BIT,
                  EGL_RED_SIZE, 8, EGL_GREEN_SIZE, 8, EGL_BLUE_SIZE, 8, EGL_ALPHA_SIZE, 0, EGL_NONE];
        let mut cfg: EGLConfig = std::ptr::null_mut(); let mut n = 0;
        assert!(eglChooseConfig(dpy, ca.as_ptr(), &mut cfg, 1, &mut n) != 0 && n > 0, "no EGL config");
        let cx = [EGL_CONTEXT_CLIENT_VERSION, 3, EGL_NONE];
        ctx = eglCreateContext(dpy, cfg, std::ptr::null_mut(), cx.as_ptr());
        assert!(!ctx.is_null(), "eglCreateContext");
        win = wayland_egl::WlEglSurface::new(surface.id(), bw, bh).expect("wl_egl_window");
        esurf = eglCreatePlatformWindowSurface(dpy, cfg, win.ptr() as *mut c_void, std::ptr::null());
        assert!(!esurf.is_null(), "eglCreateWindowSurface");
        assert!(eglMakeCurrent(dpy, esurf, esurf, ctx) != 0, "eglMakeCurrent");
        eglSwapInterval(dpy, 0);
    }
    set_opaque(&compositor, &surface, &qh, app.size);
    let mut gfx = Gfx::new(dpy, args.scaling);
    eprintln!("wallforge-render: {}x{} @{:.2}fps decode={} dmabuf={} -> {}x{} @{} cap",
        dec.width, dec.height, dec.fps, if dec.hw { "vaapi" } else { "software" }, gfx.can_dmabuf, bw, bh, args.fps);

    let audio = if args.silent { None } else { audio::Audio::start(&video_path, args.volume) };
    if audio.is_some() { eprintln!("wallforge-render: audio on (volume {})", args.volume); }
    let mut a_paused = true;
    let test_pause = std::env::var_os("WALLFORGE_TEST_PAUSE").is_some();
    let dbg = std::env::var_os("WALLFORGE_DEBUG").is_some();
    let mut held_cb = false;
    let period = Duration::from_secs_f64(1.0 / args.fps);
    let start = Instant::now();
    let (mut base_wall, mut base_pts, mut last_render) = (Instant::now(), 0.0f64, Instant::now());
    let mut next_slot = Instant::now(); // fps-cap pacing grid
    let mut next_due = Instant::now();  // earliest wall time something new can be shown
    let mut ring: VecDeque<video::Frame> = VecDeque::new();
    let mut shown = 0u64;
    let mut first = true;
    let mut dirty = true;
    let mut no_frame_polls = 0;
    let mut exit_code = 0;
    let mut last_present = Instant::now();
    let (mut st_to, mut st_ev, mut st_t) = (0u64, 0u64, Instant::now());

    let sw_fallback = |why: &str, dec: &mut video::Decoder| -> bool {
        eprintln!("wallforge-render: {why}, falling back to software decode");
        match video::Decoder::open(&video_path, false, args.fps) { Ok(d) => { *dec = d; true } Err(e) => { eprintln!("wallforge-render: software reopen failed: {e}"); false } }
    };

    let mut was_hidden = false;
    let mut was_paused = false;
    while !STOP.load(Ordering::SeqCst) && !app.closed {
        if let Some(d) = args.duration { if start.elapsed().as_secs_f64() >= d { break; } }
        if dbg && st_t.elapsed() >= Duration::from_secs(2) { eprintln!("wallforge-render: sleeps {} blocking polls {} shown {} in 2s", st_to, st_ev, shown); st_to = 0; st_ev = 0; st_t = Instant::now(); }
        if let Err(e) = queue.dispatch_pending(&mut app) { eprintln!("wallforge-render: wayland error ({e}); exiting"); break; }
        if test_pause {
            // test hook: pretend the compositor sends no frame callbacks between 3 s and 7 s
            let t = start.elapsed().as_secs_f64();
            if t >= 3.0 && t < 7.0 { if app.cb_ready { app.cb_ready = false; held_cb = true; } }
            else if held_cb { app.cb_ready = true; held_cb = false; }
        }
        let paused = PAUSED.load(Ordering::SeqCst);
        if paused { app.cb_ready = false; was_paused = true; }
        else if was_paused { was_paused = false; app.cb_ready = true; dirty = true; }
        if app.resized {
            app.resized = false;
            ((bw, bh), is_native) = layout(&viewport, _fs.is_some(), app.frac, app.size, phys(app.size, app.frac), (dec.width, dec.height), native, args.scaling);
            win.resize(bw, bh, 0, 0);
            set_opaque(&compositor, &surface, &qh, app.size);
            eprintln!("wallforge-render: surface {}x{} logical -> {}x{} physical (scale {})", app.size.0, app.size.1, bw, bh, if app.frac > 0 { app.frac as f64 / 120.0 } else { scale as f64 });
            dirty = true;
        }
        if was_hidden && !HIDDEN.load(Ordering::SeqCst) { was_hidden = false; app.cb_ready = true; dirty = true; first = false; last_render = Instant::now(); base_wall = last_render; base_pts = ring.back().map(|f| f.pts).unwrap_or(0.0); next_slot = base_wall; }
        let now = Instant::now();
        if !paused && ((app.cb_ready && now >= next_due) || (dirty && !first)) {
            if now.duration_since(last_render) > Duration::from_millis(500) && !first {
                base_wall = now; // woke from pause: continue where we stopped, do not fast-forward
                base_pts = ring.back().map(|f| f.pts).unwrap_or(0.0);
                next_slot = now;
            }
            last_render = now;
            let target = base_pts + now.duration_since(base_wall).as_secs_f64();
            let t0 = Instant::now();
            DECODING_SINCE_MS.store(now_ms(&wd_base), Ordering::Relaxed);
            let mut newf = dec.advance(if first { 0.0 } else { target });
            DECODING_SINCE_MS.store(0, Ordering::Relaxed);
            if dbg && t0.elapsed() > Duration::from_millis(8) { eprintln!("wallforge-render: slow advance {:.1} ms at media {:.2}s", t0.elapsed().as_secs_f64() * 1e3, target); }
            if newf.is_none() && dec.hw && shown == 0 && (dec.failed || { no_frame_polls += 1; no_frame_polls > 3 }) {
                if !sw_fallback("VAAPI produced no frames", &mut dec) { exit_code = 1; break; }
                base_wall = Instant::now(); base_pts = 0.0; no_frame_polls = 0;
                newf = dec.advance(0.0);
            } else if newf.is_none() && dec.hw && dec.map_fails > 3 {
                if !sw_fallback("VAAPI frame export failed", &mut dec) { exit_code = 1; break; }
                base_wall = Instant::now(); base_pts = 0.0; ring.clear(); dec.map_fails = 0;
                newf = dec.advance(0.0);
            }
            if dec.failed && newf.is_none() {
                eprintln!("wallforge-render: video cannot be decoded (corrupt or unsupported); exiting");
                exit_code = 1; break;
            }
            let mut changed = false;
            if let Some(mut f) = newf.take() {
                if let Err(e) = gfx.upload(&f) {
                    if !sw_fallback(&format!("hardware import failed ({e})"), &mut dec) { exit_code = 1; break; }
                    base_wall = Instant::now(); base_pts = 0.0; ring.clear();
                    match dec.advance(0.0) {
                        Some(f2) => f = f2,
                        None => { eprintln!("wallforge-render: software decode produced no frame; exiting"); exit_code = 1; break; }
                    }
                    if let Err(e) = gfx.upload(&f) { eprintln!("wallforge-render: upload failed ({e}); exiting"); exit_code = 1; break; }
                }
                let f_pos = f.pos;
                ring.push_back(f);
                while ring.len() > 1 { ring.pop_front(); }
                if let Some(a) = &audio { a.set_video_pos(f_pos); }
                changed = true; shown += 1;
            }
            if changed || dirty {
                let hid = HIDDEN.load(Ordering::SeqCst);
                if !hid && app.cb_ready { surface.frame(&qh, ()); app.cb_ready = false; }
                gfx.draw(bw, bh, is_native);
                if !hid { unsafe { eglSwapBuffers(dpy, esurf); } } else { app.cb_ready = false; was_hidden = true; } // warm only: stay unmapped
                dirty = false;
                if dbg && changed { let g = last_present.elapsed(); if g > period * 2 { eprintln!("wallforge-render: present gap {:.1} ms", g.as_secs_f64() * 1e3); } }
                last_present = Instant::now();
                if first { first = false; if let Some(r) = &app.ready_file { let _ = std::fs::write(r, "1"); } if dbg { eprintln!("wallforge-render: first frame {:.0} ms after start", t_proc.elapsed().as_secs_f64() * 1e3); } base_wall = Instant::now(); base_pts = ring.back().map(|f| f.pts).unwrap_or(0.0); next_slot = base_wall; }
            }
            // next wake: the cap grid, but no earlier than the next video frame is actually due
            next_slot += period;
            if next_slot < now { next_slot = now; }
            next_due = next_slot;
            if let Some(p) = dec.next_pts() {
                let due = base_wall + Duration::from_secs_f64((p - dec.frame_dur() * 0.5 - base_pts).max(0.0));
                if due > next_due { next_due = due; }
            }
            if dec.single && !first { next_due = now + Duration::from_secs(3600); } // still image: nothing to wake for
        }
        if let Some(a) = &audio {
            let want = !first && !app.cb_ready && last_render.elapsed() > Duration::from_millis(400);
            let want = want || first;
            if want != a_paused { a_paused = want; a.set_paused(want); }
        }
        if let Err(e) = conn.flush() { eprintln!("wallforge-render: lost connection to the compositor ({e}); exiting"); break; }
        if let Some(guard) = queue.prepare_read() {
            let mut fds = [libc::pollfd { fd: std::os::fd::AsRawFd::as_raw_fd(&guard.connection_fd()), events: libc::POLLIN, revents: 0 },
                           libc::pollfd { fd: sig_pipe[0], events: libc::POLLIN, revents: 0 }];
            // Sleep until the earliest real deadline; with nothing pending (hidden / paused) block with no timer at all.
            let now = Instant::now();
            let mut deadline: Option<Instant> = None;
            let mut upd = |d: Instant| deadline = Some(deadline.map_or(d, |x| x.min(d)));
            if app.cb_ready { upd(next_due); }
            else if audio.is_some() && !a_paused { upd(last_render + Duration::from_millis(400)); }
            if let Some(d) = args.duration { upd(start + Duration::from_secs_f64(d)); }
            if test_pause {
                let t = start.elapsed().as_secs_f64();
                if t < 3.0 { upd(start + Duration::from_secs(3)); } else if t < 7.0 { upd(start + Duration::from_secs(7)); }
            }
            let timeout_ms: i32 = match deadline {
                None => -1,
                Some(d) => { let r = d.saturating_duration_since(now); (r.as_micros().div_ceil(1000) as i32).clamp(if r.is_zero() { 0 } else { 1 }, 3_600_000) }
            };
            // Frame just presented and the next one is not due yet: the compositor's events (frame done, buffer
            // release) would each wake us. Sleep on the signal pipe only until the frame is due, then read them all at once.
            let sleep_only = wake_pipe_ok && !app.cb_ready && !first && next_due > now && last_render.elapsed() < period * 3;
            let timeout_ms = if sleep_only { let r = next_due - now; let t = r.as_micros().div_ceil(1000).clamp(1, 3_600_000) as i32; if timeout_ms >= 0 { t.min(timeout_ms) } else { t } } else { timeout_ms };
            let timeout_ms = poll_timeout(timeout_ms, wake_pipe_ok);
            let r = unsafe { libc::poll(fds.as_mut_ptr().add(sleep_only as usize), 2 - sleep_only as libc::nfds_t, timeout_ms) };
            if r > 0 && fds[1].revents != 0 { let mut junk = [0u8; 16]; unsafe { libc::read(sig_pipe[0], junk.as_mut_ptr() as *mut _, 16); } } // USR1/USR2 wake-ups: drain, or poll() spins
            if dbg { if sleep_only { st_to += 1 } else { st_ev += 1 } }
            if sleep_only && r >= 0 { fds[0].revents = libc::POLLIN; }
            if (r > 0 || sleep_only) && fds[0].revents != 0 {
                if let Err(e) = guard.read() {
                    if !matches!(&e, wayland_client::backend::WaylandError::Io(io) if io.kind() == std::io::ErrorKind::WouldBlock) {
                        eprintln!("wallforge-render: lost connection to the compositor ({e}); exiting"); break;
                    }
                }
            } else { drop(guard); }
        }
    }
    drop(audio);
    unsafe {
        eglMakeCurrent(dpy, std::ptr::null_mut(), std::ptr::null_mut(), std::ptr::null_mut());
        eglDestroySurface(dpy, esurf);
    }
    drop(win);
    layer.destroy();
    surface.destroy();
    let _ = conn.flush();
    eprintln!("wallforge-render: exit (presented {shown} frames)");
    if exit_code != 0 { std::process::exit(exit_code); }
}

fn set_opaque(c: &wl_compositor::WlCompositor, s: &wl_surface::WlSurface, qh: &QueueHandle<App>, size: (i32, i32)) {
    let r = c.create_region(qh, ());
    r.add(0, 0, size.0.max(1), size.1.max(1));
    s.set_opaque_region(Some(&r));
    r.destroy();
}

/// Buffer size + viewport setup. In "native" mode the buffer has the video's own size (when smaller than the
/// physical output) and the compositor scales/crops through wp_viewport, so the shader draws fewer pixels.
fn layout(viewport: &Option<wp_viewport::WpViewport>, fs_ok: bool, frac: u32, logical: (i32, i32), phys: (i32, i32),
          video: (u32, u32), native: bool, scaling: Scaling) -> ((i32, i32), bool) {
    let Some(v) = viewport else { return (phys, false) };
    if native && scaling == Scaling::Fill && (video.0 as i64 * video.1 as i64) < (phys.0 as i64 * phys.1 as i64) && logical.0 > 0 && logical.1 > 0 {
        let (vw, vh) = (video.0 as f64, video.1 as f64);
        let oa = logical.0 as f64 / logical.1 as f64;
        let (cw, ch) = if vw / vh > oa { (vh * oa, vh) } else { (vw, vw / oa) };
        v.set_source((vw - cw) / 2.0, (vh - ch) / 2.0, cw, ch);
        v.set_destination(logical.0, logical.1);
        return ((video.0 as i32, video.1 as i32), true);
    }
    v.set_source(-1.0, -1.0, -1.0, -1.0);
    if fs_ok && frac > 0 { v.set_destination(logical.0, logical.1); } else { v.set_destination(-1, -1); }
    (phys, false)
}
