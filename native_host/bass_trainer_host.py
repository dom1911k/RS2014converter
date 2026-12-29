"""Bass Trainer -> RS2014converter link (Chrome "native messaging" host).

The Bass Trainer browser extension sends a song folder (song.yaml, the chart and your audio
file); this program saves it in the converter's songs folder and runs make_cdlc on it, sending
the progress back. Chrome starts it (registered by setup.bat) only for the Bass Trainer
extension and talks to it over stdin/stdout: each message is 4 bytes of length (little endian)
followed by UTF-8 JSON.

    -> hello                              <- hello {version, songsDir, dlcFolder, wwise}
    -> begin {folder, files, audio}       <- ready
    -> chunk {data: base64} (repeated)    <- chunk-ok
    -> end                                <- saved {dir}
    -> build                              <- step / log ... then done {ok, psarc, outDir, checks, copiedTo, error}
    -> open {folder, what}                <- opened
    -> test {folder}                      <- test-chart {xml, title, audioName, size}, test-audio {data}
                                             (repeated), test-end: the finished chart + its audio,
                                             to try it on the Bass Trainer highway
    -> cancel                             (stops a running build)

Nothing is printed to stdout except messages (Chrome would drop the connection).
"""

from __future__ import annotations

import base64
import json
import os
import re
import struct
import subprocess
import sys
import threading
from pathlib import Path

VERSION = 2   # 2: "test"
TEST_CHUNK = 600_000   # bytes of audio per message (Chrome takes at most 1 MB from the host)
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_out_lock = threading.Lock()


def _binary_stdio() -> None:
    if sys.platform == "win32":
        import msvcrt

        msvcrt.setmode(sys.stdin.fileno(), os.O_BINARY)
        msvcrt.setmode(sys.stdout.fileno(), os.O_BINARY)


def read_message(stream=None) -> dict | None:
    stream = stream or sys.stdin.buffer
    head = stream.read(4)
    if len(head) < 4:
        return None
    (n,) = struct.unpack("<I", head)
    data = stream.read(n)
    if len(data) < n:
        return None
    return json.loads(data.decode("utf-8"))


def send(msg: dict, stream=None) -> None:
    stream = stream or sys.stdout.buffer
    data = json.dumps(msg).encode("utf-8")
    if len(data) > 1_000_000:  # Chrome's limit for messages from the host
        msg = {k: (v[:2000] if isinstance(v, str) else v) for k, v in msg.items()}
        data = json.dumps(msg).encode("utf-8")
    with _out_lock:
        stream.write(struct.pack("<I", len(data)) + data)
        stream.flush()


def safe_name(name: str) -> str:
    """A plain file / folder name: no folders, no drive letters, no '..'."""
    name = Path(str(name).replace("\\", "/")).name
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .")
    if not name or name in (".", ".."):
        raise ValueError("bad file name")
    return name[:120]


def load_cfg() -> dict:
    from rs2014conv import config as config_mod

    return config_mod.load(None)


def songs_dir(cfg: dict) -> Path:
    custom = ((cfg.get("bass_trainer") or {}).get("songs_folder") or "").strip()
    return Path(custom) if custom else ROOT / "songs"


def wwise_found(cfg: dict | None = None) -> bool | None:
    if sys.platform != "win32":
        return None
    from rs2014conv.desktop import find_wwise

    return find_wwise(cfg) is not None


def keep_song_edits(folder: Path, text: str) -> str:
    """A new song.yaml for a song that exists already: album, year, cover and tuning that were
    filled in with the CDLC Maker stay (the extension doesn't know them)."""
    import yaml

    try:
        old = yaml.safe_load((folder / "song.yaml").read_text(encoding="utf-8")) or {}
        new = yaml.safe_load(text) or {}
        keep = {k: old[k] for k in ("album", "year", "cover", "tuning") if old.get(k) and not new.get(k)}
    except (OSError, yaml.YAMLError, AttributeError):
        return text
    return text.rstrip("\n") + "\n" + yaml.safe_dump(keep, allow_unicode=True, sort_keys=False) if keep else text


class Host:
    def __init__(self, write=send, build_cmd=None):
        self.write = write
        self.cfg = load_cfg()
        self.dir: Path | None = None
        self.audio = None
        self.audio_path: Path | None = None
        self.audio_size = 0
        self.proc: subprocess.Popen | None = None
        self.cancelled = False
        self.builder: threading.Thread | None = None
        # The command that builds a song folder (tests replace it).
        self.build_cmd = build_cmd or [sys.executable, str(ROOT / "make_cdlc.py")]

    def reload_settings(self) -> None:
        """The CDLC Maker may have changed the dlc folder meanwhile."""
        self.cfg["packaging"] = load_cfg().get("packaging") or {}

    def handle(self, msg: dict) -> None:
        t = msg.get("type")
        if t == "hello":
            self.reload_settings()
            self.write({"type": "hello", "version": VERSION, "songsDir": str(songs_dir(self.cfg)),
                        "dlcFolder": (self.cfg.get("packaging") or {}).get("copy_to_folder") or "",
                        "wwise": wwise_found(self.cfg)})
        elif t == "begin":
            folder = songs_dir(self.cfg) / safe_name(msg["folder"])
            folder.mkdir(parents=True, exist_ok=True)
            for f in msg.get("files") or []:
                name = safe_name(f["name"])
                text = keep_song_edits(folder, f["text"]) if name == "song.yaml" else f["text"]
                (folder / name).write_text(text, encoding="utf-8", newline="\n")
            self.dir = folder
            audio = msg.get("audio")
            if audio:
                self.audio_path = folder / safe_name(audio["name"])
                self.audio_size = int(audio.get("size") or 0)
                self.audio = open(self.audio_path, "wb")
            self.write({"type": "ready", "dir": str(folder)})
        elif t == "chunk":
            if self.audio is None:
                raise ValueError("chunk without begin")
            self.audio.write(base64.b64decode(msg["data"]))
            self.write({"type": "chunk-ok"})
        elif t == "end":
            if self.audio is not None:
                self.audio.close()
                self.audio = None
                got = self.audio_path.stat().st_size
                if self.audio_size and got != self.audio_size:
                    raise ValueError(f"audio incomplete ({got} of {self.audio_size} bytes)")
            self.write({"type": "saved", "dir": str(self.dir)})
        elif t == "build":
            # In the background, so a "cancel" can still be read meanwhile.
            if self.builder and self.builder.is_alive():
                raise ValueError("a build is already running")
            self.cancelled = False
            self.builder = threading.Thread(target=self._build_safe, daemon=True)
            self.builder.start()
        elif t == "open":
            self.open_folder(msg)
        elif t == "test":
            self.send_test(msg)
        elif t == "cancel":
            from rs2014conv.desktop import stop_process

            self.cancelled = True
            stop_process(self.proc)

    def _build_safe(self) -> None:
        try:
            self.build()
        except Exception as e:  # noqa: BLE001
            self.write({"type": "done", "ok": False, "error": str(e)})

    def build(self) -> None:
        from rs2014conv import maker

        if self.dir is None:
            raise ValueError("nothing to build")
        env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
        self.proc = subprocess.Popen(self.build_cmd + [str(self.dir)], cwd=str(ROOT), stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, env=env,
                                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        last_error = ""
        for raw in self.proc.stdout:
            line = raw.decode("utf-8", errors="replace").rstrip()
            if not line:
                continue
            if line.startswith("== "):
                n, of, text = maker.step_info(line[3:])
                self.write({"type": "step", "text": text, "n": n, "of": of})
            if line.startswith("FAILED:") or "ERROR" in line:
                last_error = line
            self.write({"type": "log", "line": line})
        code = self.proc.wait()
        self.reload_settings()
        res = maker.latest_result(self.dir)
        dlc = maker.dlc_folder(self.cfg)
        ok = code == 0 and res is not None
        self.write({"type": "done", "ok": ok, "code": code, "cancelled": self.cancelled,
                    "outDir": str(res.out_dir) if res else "",
                    "psarc": str(res.psarc) if res and res.psarc else "",
                    "copiedTo": str(dlc) if maker.in_rocksmith(res, dlc) else "",
                    "checks": res.checks if res else [],
                    "error": "" if ok else (last_error or f"make_cdlc stopped (code {code})")})

    def song_folder(self, name: str) -> Path:
        """A song folder: a name in the songs folder, or the full path of a folder with song.yaml."""
        p = Path(str(name))
        if p.is_absolute():
            if not (p / "song.yaml").exists():
                raise ValueError(f"not a song folder: {p}")
            return p
        return songs_dir(self.cfg) / safe_name(name)

    def send_test(self, msg: dict) -> None:
        """The newest built chart (Rocksmith XML) of a song and the audio it is timed to."""
        base = self.song_folder(msg.get("folder", ""))
        projects = sorted((base / "output").glob("*/project/*.rs2dlc"), key=lambda p: p.stat().st_mtime)
        if not projects:
            raise ValueError("this song has no CDLC yet - make it first")
        rs2dlc = projects[-1]
        proj = json.loads(rs2dlc.read_text(encoding="utf-8"))
        arr = next(a["Fields"][0] for a in proj.get("Arrangements", []) if a.get("Case") == "Instrumental")
        xml = Path(arr["XML"]) if Path(arr["XML"]).is_absolute() else rs2dlc.parent / arr["XML"]
        audio = Path(proj["AudioFile"]["Path"])
        audio = audio if audio.is_absolute() else rs2dlc.parent / audio
        if not audio.exists():
            raise ValueError(f"the CDLC's audio is missing ({audio.name})")
        size = audio.stat().st_size
        self.write({"type": "test-chart", "xml": xml.read_text(encoding="utf-8"),
                    "title": f"{proj['ArtistName']['Value']} - {proj['Title']['Value']}",
                    "audioName": audio.name, "size": size})
        with open(audio, "rb") as f:
            while True:
                data = f.read(TEST_CHUNK)
                if not data:
                    break
                self.write({"type": "test-audio", "data": base64.b64encode(data).decode("ascii")})
        self.write({"type": "test-end"})

    def open_folder(self, msg: dict) -> None:
        if msg.get("what") == "dlc":
            target = Path((self.cfg.get("packaging") or {}).get("copy_to_folder") or "")
        else:
            base = songs_dir(self.cfg) / safe_name(msg.get("folder", ""))
            outs = sorted((base / "output").glob("*/"), key=lambda p: p.stat().st_mtime)
            target = outs[-1] if outs else base
        if target and target.exists() and sys.platform == "win32":
            os.startfile(str(target))  # noqa: S606 - opens Explorer at a folder we chose
        self.write({"type": "opened", "path": str(target)})


def main() -> int:
    _binary_stdio()
    host = Host()
    while True:
        try:
            msg = read_message()
        except Exception as e:  # noqa: BLE001
            send({"type": "done", "ok": False, "error": f"bad message: {e}"})
            return 1
        if msg is None:
            # The page was closed: let a running build finish if Chrome lets us (it shows up in
            # the CDLC Maker); there's nobody to report to any more.
            host.write = lambda _msg: None
            if host.builder:
                host.builder.join()
            return 0
        try:
            host.handle(msg)
        except Exception as e:  # noqa: BLE001
            send({"type": "done", "ok": False, "error": str(e)})


if __name__ == "__main__":
    sys.exit(main())
