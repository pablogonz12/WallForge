"""Optional isolated Sway + PulseAudio null-sink scene-audio lifecycle regression.

Requires sway, pulseaudio (already running on an isolated XDG_RUNTIME_DIR),
parec, Python 3.11+, the built renderer and a null sink named wf_null.
The runner should not export the production WAYLAND_DISPLAY.
"""
import array
import math
import os
import select
import signal
import subprocess
import tempfile
import threading
import time
from pathlib import Path

BIN=os.environ.get("WALLFORGE_RENDER_BIN", str(Path(__file__).resolve().parents[1] / "target/release/wallforge-render"))
logs=Path(os.environ.get("WALLFORGE_AUDIO_SMOKE_LOG_DIR", "/tmp/wallforge-scene-audio-acceptance"))
logs.mkdir(exist_ok=True)
with tempfile.TemporaryDirectory(prefix="wf-sound-wayland-") as t:
    root=Path(t)
    cfg=root/"sway.conf"
    cfg.write_text("xwayland disable\noutput HEADLESS-1 resolution 640x480\nseat seat0 fallback true\n")
    os.environ.update({"WLR_BACKENDS":"headless","WLR_RENDERER":"pixman","WLR_HEADLESS_OUTPUTS":"1",
                       "WLR_LIBINPUT_NO_DEVICES":"1","LIBGL_ALWAYS_SOFTWARE":"1","XDG_CURRENT_DESKTOP":"sway",
                       "XDG_SESSION_TYPE":"wayland"})
    for name in ("WAYLAND_DISPLAY","DISPLAY","SWAYSOCK","NIRI_SOCKET"):
        os.environ.pop(name,None)
    log=open(logs/"sway.log","wb")
    sway=subprocess.Popen(["sway","--unsupported-gpu","-c",str(cfg)],stdout=log,stderr=log)
    renderer=None
    recorder=None
    reader=None
    events=[]
    exit_monitor=threading.Event()
    try:
        deadline=time.monotonic()+12
        while time.monotonic()<deadline:
            sockets=list(Path(os.environ["XDG_RUNTIME_DIR"]).glob("wayland-*"))
            sockets=[p for p in sockets if p.is_socket()]
            if sockets:
                os.environ["WAYLAND_DISPLAY"]=sockets[0].name
                break
            if sway.poll() is not None:raise RuntimeError("Sway exited")
            time.sleep(.1)
        else:raise RuntimeError("No Wayland socket")
        print("SWAY_WAYLAND_SOCKET",os.environ["WAYLAND_DISPLAY"],flush=True)
        scene=root/"scene"
        subprocess.run([BIN,"--make-test-scene",str(scene),"--with-tone"],stdout=subprocess.DEVNULL,check=True)
        recorder=subprocess.Popen(["parec","--device=wf_null.monitor","--format=s16le","--rate=48000","--channels=2"],stdout=subprocess.PIPE,stderr=subprocess.PIPE,bufsize=0)
        def record():
            while not exit_monitor.is_set():
                if not select.select([recorder.stdout],[],[],.05)[0]:continue
                data=os.read(recorder.stdout.fileno(),48000)
                if data:
                    xs=array.array("h");xs.frombytes(data[:len(data)//2*2])
                    if xs:
                        rms=math.sqrt(sum(x*x for x in xs)/len(xs))
                        events.append((time.monotonic(),round(rms,1)))
        reader=threading.Thread(target=record,daemon=True)
        reader.start()
        phases=[]
        def stage(name, duration):
            start=time.monotonic()
            time.sleep(duration)
            end=time.monotonic()
            rs=[r for t,r in events if start+.5<t<end-.15]
            phases.append((name,round(max(rs,default=0),1),len(rs)))
            print("STAGE",name,"max_rms",max(rs,default=0),"blocks",len(rs),flush=True)
        def start_renderer(*args, experimental=True):
            ready=root/"presented"
            ready.unlink(missing_ok=True)
            renderlog=open(logs/"renderer.log","ab")
            cmd=[BIN,"--output","HEADLESS-1","--bg",str(scene),"--fps","30","--layer","background","--software"]
            if experimental:
                cmd.append("--experimental-scene-sound")
            cmd.extend(["--ready-file",str(ready),*args])
            p=subprocess.Popen(cmd,stdout=renderlog,stderr=subprocess.STDOUT)
            renderlog.close()
            return p,ready
        renderer,ready=start_renderer()
        deadline=time.monotonic()+14
        while not ready.exists():
            if time.monotonic()>deadline:raise RuntimeError("renderer did not present")
            if renderer.poll() is not None:raise RuntimeError(f"renderer exited {renderer.poll()}")
            time.sleep(.05)
        print("PRESENTED_FRAME",renderer.pid,flush=True)
        stage("playing",2.5)
        renderer.send_signal(signal.SIGUSR2)
        stage("paused",1.5)
        renderer.send_signal(signal.SIGUSR1)
        stage("resumed",1.5)
        renderer.terminate()
        renderer.wait(timeout=5)
        stage("stopped",.6)
        assert renderer.returncode==0,renderer.returncode
        assert phases[0][1]>1000 and phases[2][1]>1000,phases
        assert phases[1][1]<100 and phases[3][1]<100,phases
        print("RENDER_SURFACE_AUDIO_PAUSE_RESUME_PASSED",flush=True)
        # A hidden renderer must remain silent until the first presented frame.
        renderer,ready=start_renderer("--hidden")
        stage("initial_hidden",1.3)
        assert not ready.exists(),"hidden renderer presented prematurely"
        renderer.send_signal(signal.SIGUSR1)
        deadline=time.monotonic()+12
        while not ready.exists():
            if time.monotonic()>deadline:raise RuntimeError("hidden renderer did not present on resume")
            if renderer.poll() is not None:raise RuntimeError("hidden renderer exited")
            time.sleep(.05)
        stage("unhidden",2)
        renderer.terminate()
        renderer.wait(timeout=5)
        assert phases[-2][1]<100 and phases[-1][1]>1000,phases
        print("HIDDEN_SCENE_SOUND_PROMOTION_PASSED",flush=True)
        # Native --silent must suppress helper even with experimental flag.
        renderer,ready=start_renderer("--silent")
        deadline=time.monotonic()+12
        while not ready.exists():
            if time.monotonic()>deadline:raise RuntimeError("silent renderer did not present")
            if renderer.poll() is not None:raise RuntimeError("silent renderer exited")
            time.sleep(.05)
        stage("silent",1.6)
        renderer.terminate();renderer.wait(timeout=5)
        assert phases[-1][1]<100,phases
        print("SILENT_SCENE_SOUND_PASSED",flush=True)
        # The installed app never opts into experimental sound.
        renderer,ready=start_renderer(experimental=False)
        deadline=time.monotonic()+12
        while not ready.exists():
            if time.monotonic()>deadline:raise RuntimeError("default renderer did not present")
            if renderer.poll() is not None:raise RuntimeError("default renderer exited")
            time.sleep(.05)
        stage("default_disabled",1.6)
        renderer.terminate();renderer.wait(timeout=5)
        assert phases[-1][1]<100,phases
        print("DEFAULT_AUDIO_OFF_PASSED",flush=True)
        assert not any("scene-audio-helper" in Path(f"/proc/{p}/cmdline").read_bytes().decode(errors="ignore")
                       for p in os.listdir("/proc") if p.isdigit() and Path(f"/proc/{p}/cmdline").exists()
                       and p not in (str(os.getpid()),)),"orphan scene audio helper"
        print("NO_ORPHAN_AUDIO_HELPER_PASSED",flush=True)
    finally:
        exit_monitor.set()
        if renderer is not None and renderer.poll() is None:
            renderer.kill();renderer.wait()
        if reader is not None:reader.join(timeout=2)
        if recorder is not None:
            recorder.terminate();recorder.wait(timeout=5)
        if sway.poll() is None:sway.terminate()
        try:sway.wait(timeout=5)
        except subprocess.TimeoutExpired:
            sway.kill();sway.wait()
        log.close()
