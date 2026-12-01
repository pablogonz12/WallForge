//! Wayland + EGL host loop for scene wallpapers (mirrors the video path in main.rs, without a decoder).
use crate::egl::*;
use crate::engine::Engine;
use crate::pkg::Vfs;
use crate::scene::{self, Props, Scene};
use crate::{fatal, set_opaque, App, Args, SIG_PIPE_W, STOP};
use std::ffi::c_void;
use std::path::Path;
use std::sync::atomic::Ordering;
use std::time::{Duration, Instant};
use wayland_client::globals::registry_queue_init;
use wayland_client::protocol::{wl_compositor, wl_output};
use wayland_client::{Connection, Proxy};
use wayland_protocols::wp::fractional_scale::v1::client::wp_fractional_scale_manager_v1;
use wayland_protocols::wp::viewporter::client::wp_viewporter;
use wayland_protocols_wlr::layer_shell::v1::client::zwlr_layer_surface_v1;

struct DrawRetry { due: Option<Instant>, delay: Duration }
impl DrawRetry {
    fn new() -> Self { Self { due: None, delay: Duration::from_millis(100) } }
    fn ready(&self, now: Instant) -> bool { self.due.map_or(true, |due| now >= due) }
    fn record(&mut self, result: Result<(), &'static str>, now: Instant) -> bool {
        match result {
            Ok(()) => { self.due = None; self.delay = Duration::from_millis(100); true }
            Err(e) => {
                if self.due.is_none() { eprintln!("wallforge-render: {e}; retrying"); }
                self.due = Some(now + self.delay);
                self.delay = (self.delay * 2).min(Duration::from_secs(5));
                false
            }
        }
    }
}

#[cfg(test)]
mod retry_tests {
    use super::*;
    #[test]
    fn failed_frame_is_not_presented_and_retries_are_bounded() {
        let mut retry = DrawRetry::new();
        let now = Instant::now();
        let (mut swaps, mut ready) = (0, false);
        if retry.record(Err("test"), now) { swaps += 1; ready = true; }
        assert_eq!((swaps, ready), (0, false));
        assert!(!retry.ready(now + Duration::from_millis(99)));
        assert!(retry.ready(now + Duration::from_millis(100)));
        for _ in 0..20 { assert!(!retry.record(Err("test"), now)); }
        assert_eq!(retry.delay, Duration::from_secs(5));
        if retry.record(Ok(()), now) { swaps += 1; ready = true; }
        assert_eq!((swaps, ready), (1, true));
        assert!(retry.ready(now));
        assert_eq!(retry.delay, Duration::from_millis(100));
    }
}

/// Is `bg` a directory whose project.json says type "scene"?
pub fn is_scene(bg: &Path) -> bool {
    if !bg.is_dir() { return false; }
    let Ok(t) = std::fs::read_to_string(bg.join("project.json")) else { return false };
    crate::pkg::parse_json(&t).map(|j| j["type"].as_str().map(|s| s.eq_ignore_ascii_case("scene")).unwrap_or(false)).unwrap_or(false)
}

pub fn load(args: &Args) -> Result<(Vfs, Scene), String> {
    let (vfs, mut scene) = load_scene(&args.bg, args.assets_dir.clone(), &args.props)?;
    if args.disable_bloom { scene.bloom = None; }
    Ok((vfs, scene))
}

#[cfg(test)]
#[test]
fn audio_metadata_parsing_rejects_oversized_project_and_scene() {
    let root = std::env::temp_dir().join(format!("wf-audio-json-{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(&root).unwrap();
    let proj = root.join("project.json");
    std::fs::write(&proj, vec![b'x'; 4 * 1024 * 1024 + 1]).unwrap();
    assert!(load_audio_scene(&root, None, &[]).err().unwrap().contains("byte limit"));
    std::fs::write(&proj, br#"{"type":"scene","file":"scene.json"}"#).unwrap();
    std::fs::write(root.join("scene.json"), vec![b'x'; 16 * 1024 * 1024 + 1]).unwrap();
    assert!(load_audio_scene(&root, None, &[]).err().unwrap().contains("budget"));
    std::fs::remove_dir_all(root).unwrap();
}

/// Shared scene loading path for the renderer.
pub(crate) fn load_scene(dir: &Path, assets: Option<std::path::PathBuf>, overrides: &[(String, String)]) -> Result<(Vfs, Scene), String> {
    load_scene_inner(dir, assets, overrides, false)
}

/// The helper may retain a second package copy, limited to 128 MiB of archive bytes.
pub(crate) fn load_audio_scene(dir: &Path, assets: Option<std::path::PathBuf>, overrides: &[(String, String)]) -> Result<(Vfs, Scene), String> {
    load_scene_inner(dir, assets, overrides, true)
}

fn load_scene_inner(dir: &Path, assets: Option<std::path::PathBuf>, overrides: &[(String, String)], audio: bool) -> Result<(Vfs, Scene), String> {
    // The interactive renderer preserves its established loading behavior.
    // The isolated audio helper has a second independent parse of attacker-
    // supplied scene metadata, so enforce byte caps and no-follow here.
    const PROJECT_LIMIT: usize = 4 * 1024 * 1024;
    const SCENE_LIMIT: usize = 16 * 1024 * 1024;
    let project = if audio {
        let data = Vfs::read_loose_bounded(dir, "project.json", PROJECT_LIMIT)?;
        let txt = std::str::from_utf8(&data).map_err(|_| "project.json: invalid UTF-8")?;
        crate::pkg::parse_json(txt)
    } else {
        let txt = std::fs::read_to_string(dir.join("project.json")).map_err(|e| format!("project.json: {e}"))?;
        crate::pkg::parse_json(&txt)
    };
    let proj: serde_json::Value = project.ok_or("project.json: invalid JSON")?;
    let props = Props::load(&proj, overrides);
    let vfs = if audio { Vfs::open_audio(dir, assets, 128 * 1024 * 1024)? } else { Vfs::open(dir, assets)? };
    let file = proj["file"].as_str().unwrap_or("scene.json").to_string();
    let j = if audio {
        let bounded = |name: &str| -> Result<serde_json::Value, String> {
            let data = vfs.read_bounded(name, SCENE_LIMIT)
                .map_err(|e| format!("scene JSON {name}: {e}"))?;
            let txt = std::str::from_utf8(&data).map_err(|_| format!("scene JSON {name}: invalid UTF-8"))?;
            crate::pkg::parse_json(txt).ok_or_else(|| format!("scene JSON {name}: invalid JSON"))
        };
        bounded(&file).or_else(|_| bounded("scene.json"))?
    } else {
        vfs.read_json(&file).or_else(|| vfs.read_json("scene.json"))
            .ok_or_else(|| format!("{file} not found in the wallpaper"))?
    };
    let s = scene::parse(&j, &props)?;
    Ok((vfs, s))
}

/// `--check` for a scene directory: one JSON line. Exit code 3 when the scene cannot be rendered.
pub fn check(args: &Args) -> ! {
    match load(args) {
        Ok((vfs, s)) => {
            let r = scene::report(&vfs, &s);
            println!("{r}");
            std::process::exit(if s.fatal.is_empty() { 0 } else { 3 })
        }
        Err(e) => { println!("{}", serde_json::json!({"ok": false, "error": e})); std::process::exit(1) }
    }
}

pub fn run(args: Args) {
    let (vfs, scn) = load(&args).unwrap_or_else(|e| fatal(&e));
    if !scn.fatal.is_empty() {
        eprintln!("wallforge-render: unsupported scene: {}", scn.fatal.join("; "));
        std::process::exit(3);
    }
    for w in &scn.warnings { eprintln!("wallforge-render: note: {w}"); }

    if let Some(path) = args.screenshot.clone() { return screenshot(&args, vfs, scn, &path); }

    let mut sig_pipe = [-1i32; 2];
    let wake_pipe_ok = unsafe { libc::pipe2(sig_pipe.as_mut_ptr(), libc::O_NONBLOCK | libc::O_CLOEXEC) == 0 };
    unsafe {
        if wake_pipe_ok { SIG_PIPE_W.store(sig_pipe[1], Ordering::SeqCst); }
        else { eprintln!("wallforge-render: note: signal wake pipe unavailable; using timed fallback"); }
        let mut sa: libc::sigaction = std::mem::zeroed();
        sa.sa_sigaction = crate::on_signal as *const () as usize;
        libc::sigaction(libc::SIGTERM, &sa, std::ptr::null_mut());
        libc::sigaction(libc::SIGINT, &sa, std::ptr::null_mut());
        if args.hidden { crate::HIDDEN.store(true, Ordering::SeqCst); }
        let mut su: libc::sigaction = std::mem::zeroed(); su.sa_sigaction = crate::on_usr1 as *const () as usize; libc::sigaction(libc::SIGUSR1, &su, std::ptr::null_mut());
        su.sa_sigaction = crate::on_usr2 as *const () as usize; libc::sigaction(libc::SIGUSR2, &su, std::ptr::null_mut());
    }

    let ready_file = args.ready_file.clone();
    let conn = Connection::connect_to_env().unwrap_or_else(|e| { eprintln!("wayland connect: {e}"); std::process::exit(1) });
    let (globals, mut queue) = registry_queue_init::<App>(&conn).expect("registry");
    let qh = queue.handle();
    let mut app = App { outputs: vec![], configured: false, closed: false, size: (0, 0), resized: false, cb_ready: true, ready_file, fb: (0, 0), pend: (0, 0), frac: 0 };
    let compositor: wl_compositor::WlCompositor = globals.bind(&qh, 4..=6, ()).expect("wl_compositor");
    let shell = crate::bind_shell(&globals, &qh, args.window);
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
    let fs = match (&fsm, &viewport) { (Some(m), Some(_)) => Some(m.get_fractional_scale(&surface, &qh, ())), _ => None };
    if fs.is_none() && scale > 1 { surface.set_buffer_scale(scale); }
    surface.commit();
    while !app.configured && !app.closed { queue.blocking_dispatch(&mut app).unwrap(); }
    if app.closed { eprintln!("layer surface closed"); return; }
    if fs.is_some() { let _ = queue.roundtrip(&mut app); }
    app.resized = false;

    let phys = |logical: (i32, i32), frac: u32| -> (i32, i32) {
        if fs.is_some() && frac > 0 {
            (((logical.0 as i64 * frac as i64 + 60) / 120) as i32, ((logical.1 as i64 * frac as i64 + 60) / 120) as i32)
        } else { (logical.0 * scale, logical.1 * scale) }
    };
    let apply_viewport = |frac: u32, logical: (i32, i32)| {
        if let Some(v) = &viewport {
            v.set_source(-1.0, -1.0, -1.0, -1.0);
            if fs.is_some() && frac > 0 { v.set_destination(logical.0, logical.1); } else { v.set_destination(-1, -1); }
        }
    };
    apply_viewport(app.frac, app.size);
    let (bw, bh) = phys(app.size, app.frac);
    // internal render size: the layer surface is `bw`x`bh`, we draw at `scale`% of it and upscale
    let internal = |screen: (i32, i32)| -> (i32, i32) {
        (((screen.0 as f64 * args.scale as f64 / 100.0).round().max(1.0)) as i32,
         ((screen.1 as f64 * args.scale as f64 / 100.0).round().max(1.0)) as i32)
    };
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
        let w = wayland_egl::WlEglSurface::new(surface.id(), bw, bh).expect("wl_egl_window");
        esurf = eglCreatePlatformWindowSurface(dpy, cfg, w.ptr() as *mut c_void, std::ptr::null());
        win = w;
        assert!(!esurf.is_null(), "eglCreateWindowSurface");
        assert!(eglMakeCurrent(dpy, esurf, esurf, ctx) != 0, "eglMakeCurrent");
        eglSwapInterval(dpy, 0);
    }
    gl::load_with(|n| proc_addr(n) as *const _);
    set_opaque(&compositor, &surface, &qh, app.size);
    // Explicit opt-in only. The GUI/daemon never request this until audio
    // semantics, resource limits, and device lifecycle are fully accepted.
    let scene_audio_enabled = args.scene_audio;
    // Do not inspect untrusted sound paths or produce per-sound logs when
    // experimental scene sound has not explicitly been requested.
    let has_sound = scene_audio_enabled && !args.silent && args.volume != 0
        && crate::scene_sound::prepare(&scn).is_some();
    let mut audio: Option<crate::sound_worker::AudioWorker> = None;
    let mut audio_started = false;
    let mut engine = Engine::new(vfs, scn, internal((bw, bh)), args.scaling).unwrap_or_else(|e| fatal(&e));
    engine.set_screen((bw, bh));

    let period = Duration::from_secs_f64(1.0 / args.fps);
    let start = Instant::now();
    let mut next_due = Instant::now();
    let mut dirty = true;
    let mut shown = 0u64;
    let mut was_hidden = false;
    let mut was_paused = false;
    let mut retry = DrawRetry::new();
    while !STOP.load(Ordering::SeqCst) && !app.closed {
        if let Some(d) = args.duration { if start.elapsed().as_secs_f64() >= d { break; } }
        if let Err(e) = queue.dispatch_pending(&mut app) { eprintln!("wallforge-render: wayland error ({e}); exiting"); break; }
        if app.resized {
            app.resized = false;
            apply_viewport(app.frac, app.size);
            let (w, h) = phys(app.size, app.frac);
            win.resize(w, h, 0, 0);
            set_opaque(&compositor, &surface, &qh, app.size);
            engine.resize(internal((w, h)));
            engine.set_screen((w, h));
            eprintln!("wallforge-render: surface {}x{} logical -> {}x{} physical", app.size.0, app.size.1, w, h);
            dirty = true;
        }
        engine.poll_audio();
        if engine.text_tick() { dirty = true; }
        if was_hidden && !crate::HIDDEN.load(Ordering::SeqCst) { was_hidden = false; app.cb_ready = true; dirty = true; }
        let paused = crate::PAUSED.load(Ordering::SeqCst);
        let hidden = crate::HIDDEN.load(Ordering::SeqCst);
        engine.set_paused(paused || hidden);
        if let Some(audio) = &audio { audio.set_state(paused, hidden); }
        if paused { app.cb_ready = false; was_paused = true; }
        else if was_paused { was_paused = false; app.cb_ready = true; dirty = true; next_due = Instant::now(); }
        let now = Instant::now();
        if !paused && app.cb_ready && retry.ready(now) && (dirty || ((engine.animated || engine.audio_dirty) && now >= next_due)) {
            engine.tick();
            let hid = crate::HIDDEN.load(Ordering::SeqCst);
            let result = engine.draw();
            if retry.record(result, Instant::now()) {
                if !hid {
                    surface.frame(&qh, ());
                    if unsafe { eglSwapBuffers(dpy, esurf) } == 0 {
                        eprintln!("wallforge-render: EGL swap failed; exiting"); break;
                    }
                    if scene_audio_enabled && has_sound && !audio_started {
                        audio_started = true;
                        match crate::scene_sound::helper_command(&args).and_then(crate::sound_worker::AudioWorker::start) {
                            Ok(worker) => audio = Some(worker),
                            Err(e) => eprintln!("wallforge-render: note: scene audio launch failed: {e}"),
                        }
                    }
                    shown += 1;
                    if shown == 1 { if let Some(r) = &app.ready_file { let _ = std::fs::write(r, "1"); } }
                } else { was_hidden = true; }
                app.cb_ready = false;
                dirty = false;
                engine.audio_dirty = false;
                next_due = if next_due + period < now { now + period } else { next_due + period };
            } else { dirty = true; }
        }
        if let Err(e) = conn.flush() { eprintln!("wallforge-render: lost connection to the compositor ({e}); exiting"); break; }
        if let Some(guard) = queue.prepare_read() {
            let mut fds = [libc::pollfd { fd: std::os::fd::AsRawFd::as_raw_fd(&guard.connection_fd()), events: libc::POLLIN, revents: 0 },
                           libc::pollfd { fd: sig_pipe[0], events: libc::POLLIN, revents: 0 },
                           libc::pollfd { fd: if paused || hidden { -1 } else { engine.audio_fd() }, events: libc::POLLIN, revents: 0 }];
            let now = Instant::now();
            let mut deadline: Option<Instant> = None;
            if !paused && app.cb_ready {
                if let Some(d) = retry.due { deadline = Some(d); }
                else if engine.animated || engine.audio_dirty { deadline = Some(next_due); }
            }
            if let Some(d) = engine.text_deadline() { deadline = Some(deadline.map_or(d, |x| x.min(d))); }
            if let Some(d) = args.duration {
                let e = start + Duration::from_secs_f64(d);
                deadline = Some(deadline.map_or(e, |x| x.min(e)));
            }
            let timeout_ms: i32 = match deadline {
                None => -1,
                Some(d) => { let r = d.saturating_duration_since(now); (r.as_micros().div_ceil(1000) as i32).clamp(if r.is_zero() { 0 } else { 1 }, 3_600_000) }
            };
            let timeout_ms = crate::poll_timeout(timeout_ms, wake_pipe_ok);
            let r = unsafe { libc::poll(fds.as_mut_ptr(), fds.len() as libc::nfds_t, timeout_ms) };
            if r > 0 && fds[1].revents != 0 { let mut junk = [0u8; 16]; unsafe { libc::read(sig_pipe[0], junk.as_mut_ptr() as *mut _, 16); } } // USR1/USR2 wake-ups: drain, or poll() spins
            if r > 0 && fds[0].revents != 0 {
                if let Err(e) = guard.read() {
                    if !matches!(&e, wayland_client::backend::WaylandError::Io(io) if io.kind() == std::io::ErrorKind::WouldBlock) {
                        eprintln!("wallforge-render: lost connection to the compositor ({e}); exiting"); break;
                    }
                }
            } else { drop(guard); }
        }
    }
    drop(engine);
    unsafe {
        eglMakeCurrent(dpy, std::ptr::null_mut(), std::ptr::null_mut(), std::ptr::null_mut());
        eglDestroySurface(dpy, esurf);
    }
    drop(win);
    layer.destroy();
    surface.destroy();
    let _ = conn.flush();
    eprintln!("wallforge-render: exit (presented {shown} frames)");
}

#[allow(dead_code)]
fn _unused(_: zwlr_layer_surface_v1::Anchor) {}

/// Headless render: EGL pbuffer (surfaceless Mesa platform, else default display), N frames, PNG dump, no window.
fn screenshot(args: &Args, vfs: Vfs, scn: Scene, path: &Path) {
    let (w, h) = args.shot_size;
    let (dpy, ctx, surf);
    unsafe {
        let mut d = eglGetPlatformDisplay(EGL_PLATFORM_SURFACELESS_MESA, std::ptr::null_mut(), std::ptr::null());
        let (mut ma, mut mi) = (0, 0);
        if d.is_null() || eglInitialize(d, &mut ma, &mut mi) == 0 {
            d = eglGetDisplay(std::ptr::null_mut());
            if d.is_null() || eglInitialize(d, &mut ma, &mut mi) == 0 { fatal("EGL init failed (headless)"); }
        }
        dpy = d;
        eglBindAPI(EGL_OPENGL_ES_API);
        let ca = [EGL_SURFACE_TYPE, EGL_PBUFFER_BIT, EGL_RENDERABLE_TYPE, EGL_OPENGL_ES3_BIT,
                  EGL_RED_SIZE, 8, EGL_GREEN_SIZE, 8, EGL_BLUE_SIZE, 8, EGL_ALPHA_SIZE, 8, EGL_NONE];
        let mut cfg: EGLConfig = std::ptr::null_mut(); let mut n = 0;
        if eglChooseConfig(dpy, ca.as_ptr(), &mut cfg, 1, &mut n) == 0 || n == 0 { fatal("no EGL pbuffer config"); }
        let cx = [EGL_CONTEXT_CLIENT_VERSION, 3, EGL_NONE];
        ctx = eglCreateContext(dpy, cfg, std::ptr::null_mut(), cx.as_ptr());
        if ctx.is_null() { fatal("eglCreateContext"); }
        let pa = [EGL_WIDTH, w, EGL_HEIGHT, h, EGL_NONE];
        surf = eglCreatePbufferSurface(dpy, cfg, pa.as_ptr());
        if surf.is_null() || eglMakeCurrent(dpy, surf, surf, ctx) == 0 { fatal("pbuffer surface / eglMakeCurrent"); }
    }
    gl::load_with(|n| proc_addr(n) as *const _);
    let (iw, ih) = (((w as f64 * args.scale as f64 / 100.0).round().max(1.0)) as i32,
                    ((h as f64 * args.scale as f64 / 100.0).round().max(1.0)) as i32);
    let mut engine = Engine::new(vfs, scn, (iw, ih), args.scaling).unwrap_or_else(|e| fatal(&e));
    engine.set_screen((w, h));
    engine.wait_audio(std::time::Duration::from_millis(900));
    // two warm-up frames at t-ε so ping-pong/time-dependent state settles, last frame at the requested time
    let t = args.shot_time;
    for i in 0..3 {
        engine.set_time(Some(if i < 2 { (t - 0.05 * (2 - i) as f32).max(0.0) } else { t }));
        engine.tick();
        if let Err(e) = engine.draw() { fatal(&format!("screenshot: {e}")); }
    }
    let mut px = vec![0u8; (w * h * 4) as usize];
    unsafe {
        gl::BindFramebuffer(gl::FRAMEBUFFER, 0);
        gl::Finish();
        gl::ReadPixels(0, 0, w, h, gl::RGBA, gl::UNSIGNED_BYTE, px.as_mut_ptr() as *mut _);
    }
    let row = (w * 4) as usize;
    let mut flipped = Vec::with_capacity(px.len());
    for y in (0..h as usize).rev() { flipped.extend_from_slice(&px[y * row..(y + 1) * row]); }
    for p in flipped.chunks_mut(4) { p[3] = 255; }
    match image::save_buffer(path, &flipped, w as u32, h as u32, image::ColorType::Rgba8) {
        Ok(()) => eprintln!("wallforge-render: screenshot {} ({}x{}, t={:.2}s)", path.display(), w, h, t),
        Err(e) => fatal(&format!("writing {}: {e}", path.display())),
    }
    drop(engine);
    unsafe { eglMakeCurrent(dpy, std::ptr::null_mut(), std::ptr::null_mut(), std::ptr::null_mut()); eglDestroySurface(dpy, surf); }
}
