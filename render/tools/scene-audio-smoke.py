"""Optional isolated Sway + PulseAudio null-sink scene-audio lifecycle regression.

Requires sway, pulseaudio (already running on an isolated XDG_RUNTIME_DIR),
parec, Python 3.11+, the built renderer and a null sink named wf_null.
The runner should not export the production WAYLAND_DISPLAY.
"""
import array
import json
import math
import struct
import wave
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
    helpers_started_by_this_test = {}
    def track_own_helpers():
        if renderer is None or renderer.poll() is not None:
            return
        for pid in os.listdir("/proc"):
            if not pid.isdigit():
                continue
            try:
                proc=Path("/proc") / pid
                cmd=(proc / "cmdline").read_bytes()
                if b"--scene-audio-helper" not in cmd or b"wallforge-render" not in cmd:
                    continue
                stat=(proc / "stat").read_text().rsplit(")",1)[1].split()
                if int(stat[1]) == renderer.pid:
                    helpers_started_by_this_test[pid]=stat[19]  # kernel PID birth time
            except (OSError, ValueError, IndexError):
                continue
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
                        events.append((time.monotonic(),round(rms,1),len(xs)))
        reader=threading.Thread(target=record,daemon=True)
        reader.start()
        phases=[]
        def stage(name, duration):
            start=time.monotonic()
            until=start+duration
            while time.monotonic()<until:
                track_own_helpers()
                time.sleep(min(.05,max(.001,until-time.monotonic())))
            end=time.monotonic()
            rs=[r for t,r,_ in events if start+.35<t<end-.1]
            # Some paused null sinks do not emit zeros; an empty period is
            # valid for pause, but not for sustained playback or stop/reap.
            phases.append((name,round(max(rs,default=0),1),len(rs),round(end-start,2)))
            print("STAGE",name,"max_rms",max(rs,default=0),"blocks",len(rs),flush=True)
        def start_renderer(*args, experimental=True, bg=None):
            ready=root/"presented"
            ready.unlink(missing_ok=True)
            renderlog=open(logs/"renderer.log","ab")
            cmd=[BIN,"--output","HEADLESS-1","--bg",str(bg or scene),"--fps","30","--layer","background","--software"]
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
        stage("stopped",1.4)
        assert renderer.returncode==0,renderer.returncode
        assert phases[0][1]>1000 and phases[2][1]>1000,phases
        assert phases[1][1]<100 and phases[3][1]<100,phases
        # Pulse's monitor can produce zero *blocks* when the sink has no
        # inputs. Verify that this was a real elapsed sampling interval, and
        # that the disconnected helper left no active Pulse stream.
        assert phases[3][3] >= 1.25, "stopped observation was too short"
        inputs = subprocess.run(["pactl", "list", "short", "sink-inputs"],
                                check=True, capture_output=True, text=True).stdout.strip()
        assert not inputs, f"audio stream survived renderer teardown: {inputs}"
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

        # One-shot sound must not disappear when its last PCM block is only
        # queued rather than fully played. Natural completion drains Pulse.
        single=root/"single"
        (single/"sounds").mkdir(parents=True)
        (single/"project.json").write_text(json.dumps({"type":"scene","file":"scene.json"}))
        (single/"scene.json").write_text(json.dumps({
            "general":{"orthogonalprojection":{"width":640,"height":480}},
            "objects":[{"id":7,"name":"one-shot","sound":["sounds/tone.wav"],"playbackmode":"single"}]
        }))
        with wave.open(str(single/"sounds/tone.wav"),"wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(48000)
            pcm = [int(12000*math.sin(2*math.pi*440*i/48000)) for i in range(48000)]
            wav.writeframes(struct.pack("<"+"h"*len(pcm),*pcm))
        started=time.monotonic()
        renderer,ready=start_renderer(bg=single)
        deadline=time.monotonic()+12
        while not ready.exists():
            if time.monotonic()>deadline:raise RuntimeError("single sound renderer did not present")
            if renderer.poll() is not None:raise RuntimeError("single sound renderer exited")
            time.sleep(.05)
        time.sleep(2.6)
        played=sum(n/2/48000 for t,r,n in events if t>=started and r>500)
        print("SINGLE_PLAYED_SECONDS",round(played,3),flush=True)
        assert .75<played<1.35,"single sound dropped or replayed queued audio"
        assert renderer.poll() is None,"single sound ended its renderer"
        inputs=subprocess.run(["pactl","list","short","sink-inputs"],check=True,
                              capture_output=True,text=True).stdout.strip()
        assert not inputs,f"single-sound stream did not finish naturally: {inputs}"
        renderer.terminate();renderer.wait(timeout=5)
        print("SINGLE_SOUND_DRAIN_PASSED",flush=True)

        # Random sound playlists must restart after bounded silence periods
        # and must not terminate the helper when the first clip ends.
        random_scene = root/"random"
        (random_scene/"sounds").mkdir(parents=True)
        (random_scene/"project.json").write_text(json.dumps({"type":"scene","file":"scene.json"}))
        (random_scene/"scene.json").write_text(json.dumps({
            "general":{"orthogonalprojection":{"width":640,"height":480}},
            "objects":[{"id":8,"name":"random-playlist",
                        "sound":["sounds/a.wav","sounds/b.wav"],
                        "playbackmode":"random","mintime":0.35,"maxtime":0.35}]
        }))
        for name, freq in (("a",330),("b",660)):
            with wave.open(str(random_scene/"sounds"/(name+".wav")),"wb") as wav:
                wav.setnchannels(1)
                wav.setsampwidth(2)
                wav.setframerate(48000)
                count=7200
                wav.writeframes(struct.pack("<"+"h"*count,*(
                    int(13000*math.sin(2*math.pi*freq*i/48000)) for i in range(count))))
        renderer,ready=start_renderer(bg=random_scene)
        deadline=time.monotonic()+12
        while not ready.exists():
            if time.monotonic()>deadline:raise RuntimeError("random renderer did not present")
            if renderer.poll() is not None:raise RuntimeError("random renderer exited")
            time.sleep(.05)
        random_start=time.monotonic()
        stage("random_playlist",4)
        values=[r for t,r,n in events if random_start+.35<t<time.monotonic()-.1]
        print("RANDOM_PLAYLIST_RMS",{"blocks":len(values),
              "min":min(values,default=None),"max":max(values,default=None)},flush=True)
        assert renderer.poll() is None,"random sound ended renderer after first clip"
        assert values and max(values)>1000,"random playlist never played"
        assert any(r<250 for r in values),"random intervals never produced silence"
        renderer.terminate()
        renderer.wait(timeout=5)
        print("RANDOM_SOUND_PLAYLIST_PASSED",flush=True)

        def lingering_helper():
            # Only verify helpers proven to be children of the renderers this
            # test launched. A different user's unrelated scene-audio helper
            # cannot be mistaken for an orphan. PID birth time prevents reuse.
            for pid,started in helpers_started_by_this_test.items():
                try:
                    stat=(Path("/proc") / pid / "stat").read_text().rsplit(")",1)[1].split()
                except (OSError, IndexError):
                    continue
                if stat[19] == started and stat[0] != "Z":
                    return pid
            return None

        assert helpers_started_by_this_test, "the test never observed its own audio helper"
        assert lingering_helper() is None, "orphan scene audio helper"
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
