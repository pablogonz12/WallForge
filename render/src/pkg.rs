//! scene.pkg parser + virtual file system (pkg -> wallpaper dir -> Wallpaper Engine assets dir).
//! Format (public docs: RePKG): u32 len + "PKGV000x", u32 count, count * (u32 len + name, u32 offset, u32 size),
//! file data follows the header; offsets are relative to the end of the header.
use std::collections::HashMap;
use std::ffi::CString;
use std::fs::File;
use std::io::Read;
use std::os::fd::{AsRawFd, FromRawFd};
use std::path::{Path, PathBuf};

pub struct Pkg {
    data: Vec<u8>,
    entries: HashMap<String, (usize, usize)>, // lowercase name -> (abs offset, size)
    pub names: Vec<String>,
}

struct Rd<'a> { b: &'a [u8], p: usize }
impl<'a> Rd<'a> {
    fn u32(&mut self) -> Result<u32, String> {
        let s = self.b.get(self.p..self.p + 4).ok_or("pkg: truncated header")?;
        self.p += 4;
        Ok(u32::from_le_bytes([s[0], s[1], s[2], s[3]]))
    }
    fn str(&mut self) -> Result<String, String> {
        let n = self.u32()? as usize;
        if n > 4096 { return Err("pkg: implausible string length".into()); }
        let s = self.b.get(self.p..self.p + n).ok_or("pkg: truncated string")?;
        self.p += n;
        Ok(String::from_utf8_lossy(s).into_owned())
    }
}

impl Pkg {
    pub fn parse(data: Vec<u8>) -> Result<Pkg, String> {
        let mut r = Rd { b: &data, p: 0 };
        let magic = r.str()?;
        if !magic.starts_with("PKGV") { return Err(format!("not a scene.pkg (magic '{magic}')")); }
        let count = r.u32()? as usize;
        if count > 1_000_000 || count > data.len().saturating_sub(r.p) / 12 {
            // Even a zero-length name costs 12 bytes of header. Reject a claimed
            // million-entry archive before allocating a large table for tiny input.
            return Err("pkg: implausible or truncated entry table".into());
        }
        let mut raw = Vec::with_capacity(count);
        for _ in 0..count {
            let name = r.str()?;
            let off = r.u32()? as usize;
            let size = r.u32()? as usize;
            raw.push((name, off, size));
        }
        let base = r.p;
        let mut entries = HashMap::new();
        let mut names = Vec::new();
        for (name, off, size) in raw {
            let abs = base.checked_add(off).ok_or("pkg: bad offset")?;
            if abs.checked_add(size).map_or(true, |e| e > data.len()) { return Err(format!("pkg: entry '{name}' outside file")); }
            names.push(name.clone());
            entries.insert(name.to_lowercase(), (abs, size));
        }
        Ok(Pkg { data, entries, names })
    }
    pub fn get(&self, name: &str) -> Option<&[u8]> {
        let (o, s) = *self.entries.get(&norm(name))?;
        Some(&self.data[o..o + s])
    }
}

fn norm(n: &str) -> String { n.replace('\\', "/").trim_start_matches('/').to_lowercase() }

/// Layered lookup. Names are case-insensitive inside the pkg (WE content is Windows-authored).
#[derive(Clone)]
pub struct Vfs {
    pub pkg: Option<std::sync::Arc<Pkg>>,
    pub dir: PathBuf,
    pub assets: Option<PathBuf>,
}

pub fn detect_assets_dir() -> Option<PathBuf> {
    let home = PathBuf::from(std::env::var_os("HOME")?);
    [".local/share/Steam/steamapps/common/wallpaper_engine/assets", ".steam/steam/steamapps/common/wallpaper_engine/assets",
     ".var/app/com.valvesoftware.Steam/.local/share/Steam/steamapps/common/wallpaper_engine/assets", ".local/share/wallforge/assets"]
        .iter().map(|p| home.join(p)).find(|p| p.is_dir())
}

impl Vfs {
    pub fn open(dir: &Path, assets: Option<PathBuf>) -> Result<Vfs, String> {
        // The archive is an asset too: do not follow a wallpaper-controlled symlink
        // to an unrelated file (or block on a FIFO masquerading as scene.pkg).
        let pkg = match Self::from_disk(dir, "scene.pkg").or_else(|| Self::from_disk(dir, "gifscene.pkg")) {
            Some(data) => Some(std::sync::Arc::new(Pkg::parse(data)?)),
            None => None,
        };
        Ok(Vfs { pkg, dir: dir.to_path_buf(), assets: assets.or_else(detect_assets_dir) })
    }
    /// The audio helper never duplicates an unbounded scene package or follows
    /// wallpaper-provided symlinks. A configured root symlink is still permitted.
    pub fn open_audio(dir: &Path, assets: Option<PathBuf>, limit: usize) -> Result<Vfs, String> {
        let mut pkg = None;
        for name in ["scene.pkg", "gifscene.pkg"] {
            let Some(mut file) = Self::disk_file(dir, name) else { continue; };
            let size = file.metadata().map_err(|e| format!("audio package {name}: {e}"))?.len();
            if size > limit as u64 { return Err(format!("audio package {name} exceeds {limit} byte limit")); }
            let mut data = Vec::new();
            file.take(limit as u64 + 1).read_to_end(&mut data).map_err(|e| format!("audio package {name}: {e}"))?;
            if data.len() > limit { return Err(format!("audio package {name} exceeds {limit} byte limit")); }
            pkg = Some(std::sync::Arc::new(Pkg::parse(data)?));
            break;
        }
        Ok(Vfs { pkg, dir: dir.to_path_buf(), assets: assets.or_else(detect_assets_dir) })
    }
    /// Open a regular asset strictly beneath a configured root. Every component is
    /// resolved relative to an already-open directory with O_NOFOLLOW. A packaged
    /// wallpaper cannot trick the renderer into reading an external file through a
    /// symlink, including when a case-insensitive fallback lookup is required.
    fn disk_file(root: &Path, name: &str) -> Option<File> {
        let normalized = name.replace('\\', "/");
        let components: Vec<&str> = normalized.split('/')
            .filter(|part| !part.is_empty() && *part != ".").collect();
        if components.is_empty() || components.iter().any(|part| *part == "..") {
            return None;
        }
        // Following a symlink for the configured root is intentional; following
        // any symlink supplied inside the wallpaper or asset tree is not.
        let mut dir = File::open(root).ok()?;
        if !dir.metadata().ok()?.is_dir() { return None; }
        let mut visible = root.to_path_buf();  // used for case-insensitive enumeration only
        for (index, component) in components.iter().enumerate() {
            let last = index + 1 == components.len();
            let flags = libc::O_RDONLY | libc::O_CLOEXEC | libc::O_NOFOLLOW
                | libc::O_NONBLOCK | if last { 0 } else { libc::O_DIRECTORY };
            let open = |part: &str| -> Option<File> {
                let c = CString::new(part).ok()?;
                let fd = unsafe { libc::openat(dir.as_raw_fd(), c.as_ptr(), flags) };
                if fd < 0 { None } else { Some(unsafe { File::from_raw_fd(fd) }) }
            };
            // Try the exact spelling first so ordinary lookups need no directory scan.
            let exact = open(component);
            let (next, actual) = if let Some(file) = exact {
                (file, (*component).to_owned())
            } else {
                let desired = component.to_lowercase();
                let entry = std::fs::read_dir(&visible).ok()?.flatten()
                    .find(|entry| entry.file_name().to_string_lossy().to_lowercase() == desired)?;
                let actual = entry.file_name().to_string_lossy().into_owned();
                // Enumeration never authorizes a path on its own: the matching
                // entry must still pass the descriptor-relative no-follow open.
                (open(&actual)?, actual)
            };
            if last {
                return next.metadata().ok()?.is_file().then_some(next);
            }
            visible.push(actual);
            dir = next;
        }
        None
    }
    fn from_disk(root: &Path, name: &str) -> Option<Vec<u8>> {
        let mut file = Self::disk_file(root, name)?;
        let mut bytes = Vec::new();
        file.read_to_end(&mut bytes).ok()?;
        Some(bytes)
    }
    pub fn read(&self, name: &str) -> Option<Vec<u8>> {
        if let Some(p) = &self.pkg { if let Some(d) = p.get(name) { return Some(d.to_vec()); } }
        if let Some(d) = Self::from_disk(&self.dir, name) { return Some(d); }
        if let Some(a) = &self.assets { if let Some(d) = Self::from_disk(a, name) { return Some(d); } }
        None
    }
    /// A metadata file that must come from the wallpaper root (never from
    /// scene.pkg or the shared assets directory). Descriptor-relative open,
    /// regular-file check and byte limit are enforced before parsing JSON.
    pub(crate) fn read_loose_bounded(root: &Path, name: &str, limit: usize) -> Result<Vec<u8>, String> {
        let mut file = Self::disk_file(root, name)
            .ok_or_else(|| format!("{name} is missing, a symlink or not a regular contained file"))?;
        if file.metadata().map_err(|e| e.to_string())?.len() > limit as u64 {
            return Err(format!("{name} exceeds {limit} byte limit"));
        }
        let mut bytes = Vec::new();
        file.take(limit as u64 + 1).read_to_end(&mut bytes).map_err(|e| e.to_string())?;
        if bytes.len() > limit { return Err(format!("{name} exceeds {limit} byte limit")); }
        Ok(bytes)
    }
    /// Audio helper reads exactly the same trusted regular files as the renderer.
    /// Bound memory before allocation and never follow a symlink in either root.
    pub fn read_bounded(&self, name: &str, limit: usize) -> Result<Vec<u8>, String> {
        if let Some(data) = self.pkg.as_ref().and_then(|pkg| pkg.get(name)) {
            return if data.len() > limit { Err("sound byte budget exceeded".into()) } else { Ok(data.to_vec()) };
        }
        for root in std::iter::once(&self.dir).chain(self.assets.iter()) {
            if let Some(mut file) = Self::disk_file(root, name) {
                if file.metadata().map_err(|e| e.to_string())?.len() > limit as u64 {
                    return Err("sound byte budget exceeded".into());
                }
                let mut bytes = Vec::new();
                file.take(limit as u64 + 1).read_to_end(&mut bytes).map_err(|e| e.to_string())?;
                return if bytes.len() > limit { Err("sound byte budget exceeded".into()) } else { Ok(bytes) };
            }
        }
        Err("sound file not found or not a regular contained file".into())
    }
    pub fn read_str(&self, name: &str) -> Option<String> { self.read(name).map(|d| String::from_utf8_lossy(&d).into_owned()) }
    pub fn read_json(&self, name: &str) -> Option<serde_json::Value> {
        let s = self.read_str(name)?;
        parse_json(&s)
    }
    pub fn exists(&self, name: &str) -> bool {
        self.pkg.as_ref().map_or(false, |p| p.get(name).is_some())
            || Self::disk_file(&self.dir, name).is_some()
            || self.assets.as_ref().is_some_and(|root| Self::disk_file(root, name).is_some())
    }
}

/// Build a PKGV0001 archive (used by tests and `--make-test-scene`).
pub fn build(files: &[(&str, Vec<u8>)]) -> Vec<u8> {
    let mut hdr = Vec::new();
    let put_s = |v: &mut Vec<u8>, s: &str| { v.extend((s.len() as u32).to_le_bytes()); v.extend(s.as_bytes()); };
    put_s(&mut hdr, "PKGV0001");
    hdr.extend((files.len() as u32).to_le_bytes());
    let mut off = 0u32;
    for (n, d) in files { put_s(&mut hdr, n); hdr.extend(off.to_le_bytes()); hdr.extend((d.len() as u32).to_le_bytes()); off += d.len() as u32; }
    for (_, d) in files { hdr.extend(d); }
    hdr
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn roundtrip() {
        let p = Pkg::parse(build(&[("scene.json", b"{}".to_vec()), ("Materials/A.tex", vec![1, 2, 3])])).unwrap();
        assert_eq!(p.get("scene.json").unwrap(), b"{}");
        assert_eq!(p.get("materials\\a.tex").unwrap(), &[1, 2, 3]);
        assert!(p.get("nope").is_none());
        assert_eq!(p.names.len(), 2);
    }
    #[test]
    fn case_insensitive_assets_still_work_and_existence_does_not_read() {
        let root = std::env::temp_dir().join(format!("wallforge-vfs-case-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&root);
        std::fs::create_dir_all(root.join("MaTeRiAlS")).unwrap();
        std::fs::write(root.join("MaTeRiAlS/TeXtUrE.TEX"), b"safe").unwrap();
        let vfs = Vfs { pkg: None, dir: root.clone(), assets: None };
        assert_eq!(vfs.read("materials/texture.tex").unwrap(), b"safe");
        assert!(vfs.exists("MATERIALS/TEXTURE.TEX"));
        assert!(vfs.read("materials/missing.tex").is_none());
        assert!(!vfs.exists("materials/missing.tex"));
        std::fs::remove_dir_all(root).unwrap();
    }

    #[cfg(unix)]
    #[test]
    fn external_symlinks_are_not_read_even_with_case_insensitive_lookup() {
        use std::os::unix::fs::symlink;
        let root = std::env::temp_dir().join(format!("wallforge-vfs-link-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&root);
        let content = root.join("wallpaper");
        let outside = root.join("outside");
        std::fs::create_dir_all(content.join("Materials")).unwrap();
        std::fs::create_dir_all(&outside).unwrap();
        std::fs::write(outside.join("secret.txt"), b"private").unwrap();
        symlink(outside.join("secret.txt"), content.join("Materials/direct.txt")).unwrap();
        symlink(&outside, content.join("Materials/Linked")).unwrap();
        std::fs::write(content.join("Materials/good.txt"), b"good").unwrap();
        symlink(content.join("Materials/good.txt"), content.join("Materials/internal.txt")).unwrap();
        let vfs = Vfs { pkg: None, dir: content.clone(), assets: None };
        for name in ["Materials/direct.txt", "materials/DIRECT.txt",
                     "Materials/Linked/secret.txt", "materials/linked/SECRET.TXT",
                     "../outside/secret.txt", "Materials/../../outside/secret.txt"] {
            assert!(vfs.read(name).is_none(), "escaped using {name}");
            assert!(!vfs.exists(name), "stat escaped using {name}");
        }
        assert!(vfs.read("Materials/internal.txt").is_none(),
                "even internal symlinks are rejected to avoid races");
        for name in ["Materials/direct.txt", "materials/DIRECT.txt", "Materials/Linked/secret.txt",
                     "materials/linked/SECRET.TXT", "Materials/internal.txt", "../outside/secret.txt"] {
            assert!(vfs.read_bounded(name, 1024).is_err(), "audio lookup followed link: {name}");
        }
        assert_eq!(vfs.read_bounded("materials/GOOD.txt", 4).unwrap(), b"good");
        assert!(vfs.read_bounded("materials/GOOD.txt", 3).is_err());
        // A configured root may itself be a symlink (Steam library location).
        let alias = root.join("location");
        symlink(&content, &alias).unwrap();
        assert!(Vfs::from_disk(&alias, "Materials/direct.txt").is_none());
        assert_eq!(Vfs::from_disk(&alias, "materials/GOOD.txt").unwrap(), b"good");
        std::fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn assets_fallback_uses_case_insensitive_regular_files() {
        let root = std::env::temp_dir().join(format!("wallforge-vfs-assets-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&root);
        std::fs::create_dir_all(root.join("wallpaper")).unwrap();
        std::fs::create_dir_all(root.join("assets/ShAdErS")).unwrap();
        std::fs::write(root.join("assets/ShAdErS/effect.frag"), b"shader").unwrap();
        let vfs = Vfs { pkg: None, dir: root.join("wallpaper"), assets: Some(root.join("assets")) };
        assert_eq!(vfs.read("shaders/EFFECT.FRAG").unwrap(), b"shader");
        assert!(vfs.exists("SHADERS/EFFECT.frag"));
        std::fs::remove_dir_all(root).unwrap();
    }

    #[cfg(unix)]
    #[test]
    fn symlink_archive_is_not_loaded_and_fifo_does_not_block() {
        use std::os::unix::fs::symlink;
        let root = std::env::temp_dir().join(format!("wallforge-vfs-archive-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&root);
        std::fs::create_dir_all(root.join("scene")).unwrap();
        let archive = root.join("valid.pkg");
        std::fs::write(&archive, build(&[("scene.json", b"{}".to_vec())])).unwrap();
        symlink(&archive, root.join("scene/scene.pkg")).unwrap();
        let vfs = Vfs::open(&root.join("scene"), Some(root.join("assets"))).unwrap();
        assert!(vfs.pkg.is_none(), "a symlinked archive must not be followed");
        assert!(Vfs::open_audio(&root.join("scene"), Some(root.join("assets")), 1024).unwrap().pkg.is_none(),
                "the audio helper must not follow a symlinked scene package");
        let fifo = root.join("scene/gifscene.pkg");
        let c = CString::new(std::os::unix::ffi::OsStrExt::as_bytes(fifo.as_os_str())).unwrap();
        assert_eq!(unsafe { libc::mkfifo(c.as_ptr(), 0o600) }, 0);
        let vfs = Vfs::open(&root.join("scene"), Some(root.join("assets"))).unwrap();
        assert!(vfs.pkg.is_none());
        assert!(!vfs.exists("gifscene.pkg"), "FIFOs must not be treated as assets");
        assert!(vfs.read("gifscene.pkg").is_none());
        std::fs::remove_dir_all(root).unwrap();
    }

    #[cfg(unix)]
    #[test]
    fn loose_metadata_uses_bounded_nofollow_opens() {
        use std::os::unix::fs::symlink;
        let root = std::env::temp_dir().join(format!("wf-loose-metadata-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&root);
        std::fs::create_dir_all(root.join("wallpaper")).unwrap();
        let project = root.join("wallpaper/project.json");
        std::fs::write(&project, b"{\"type\":\"scene\"}").unwrap();
        assert_eq!(Vfs::read_loose_bounded(&root.join("wallpaper"), "project.json", 64).unwrap(),
                   b"{\"type\":\"scene\"}");
        assert!(Vfs::read_loose_bounded(&root.join("wallpaper"), "project.json", 5)
                .unwrap_err().contains("exceeds"));
        std::fs::rename(&project, root.join("outside.json")).unwrap();
        symlink(root.join("outside.json"), &project).unwrap();
        assert!(Vfs::read_loose_bounded(&root.join("wallpaper"), "project.json", 64).is_err());
        std::fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn huge_declared_entry_count_in_tiny_archive_is_rejected() {
        let mut archive = build(&[]);
        archive[12..16].copy_from_slice(&900_000u32.to_le_bytes());
        assert!(matches!(Pkg::parse(archive), Err(e) if e.contains("entry table")));
    }

    #[test]
    fn rejects_garbage() {
        assert!(Pkg::parse(vec![1, 2, 3]).is_err());
        let mut d = build(&[("a", vec![0; 8])]);
        d.truncate(d.len() - 4);
        assert!(Pkg::parse(d).is_err());
        assert!(Pkg::parse(vec![4, 0, 0, 0, b'X', b'X', b'X', b'X', 0, 0, 0, 0]).is_err());
    }
    #[test]
    fn bounded_reads_respect_layers_and_limits() {
        let dir = std::env::temp_dir().join(format!("wf-bounded-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::write(dir.join("Disk.WAV"), [1, 2, 3, 4]).unwrap();
        let vfs = Vfs { pkg: Some(std::sync::Arc::new(Pkg::parse(build(&[("pkg.wav", vec![5; 5])])).unwrap())), dir: dir.clone(), assets: None };
        assert_eq!(vfs.read_bounded("disk.wav", 4).unwrap(), [1, 2, 3, 4]);
        assert!(vfs.read_bounded("disk.wav", 3).is_err());
        assert!(vfs.read_bounded("pkg.wav", 4).is_err());
        assert_eq!(vfs.read_bounded("pkg.wav", 5).unwrap().len(), 5);
        assert!(vfs.read_bounded("../disk.wav", 10).is_err());
        std::fs::remove_dir_all(dir).unwrap();
    }
    #[test]
    fn audio_package_limit_rejects_oversized_and_sparse_files() {
        let dir = std::env::temp_dir().join(format!("wf-audio-pkg-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("scene.pkg");
        let archive = build(&[("scene.json", vec![b'x'; 256])]);
        std::fs::write(&path, &archive).unwrap();
        assert!(Vfs::open_audio(&dir, None, 128).err().unwrap().contains("exceeds"));
        assert!(Vfs::open(&dir, None).unwrap().pkg.is_some());
        assert!(Vfs::open_audio(&dir, None, archive.len()).unwrap().pkg.is_some());
        let file = std::fs::OpenOptions::new().write(true).open(&path).unwrap();
        file.set_len(128 * 1024 * 1024 + 1).unwrap();
        drop(file);
        assert!(Vfs::open_audio(&dir, None, 128 * 1024 * 1024).err().unwrap().contains("exceeds"));
        std::fs::remove_dir_all(dir).unwrap();
    }
}

/// Wallpaper Engine's own JSON writer leaves trailing commas (and sometimes comments) in its files;
/// `serde_json` rejects both, which used to make whole effect chains look missing.
pub fn parse_json(text: &str) -> Option<serde_json::Value> {
    let text = text.trim_start_matches('\u{feff}');
    if let Ok(v) = serde_json::from_str(text) { return Some(v); }
    let cleaned = strip_json_noise(text);
    serde_json::from_str(&cleaned).ok()
}

fn strip_json_noise(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    let bytes: Vec<char> = text.chars().collect();
    let mut i = 0;
    let (mut in_str, mut escaped) = (false, false);
    while i < bytes.len() {
        let c = bytes[i];
        if in_str {
            out.push(c);
            if escaped { escaped = false } else if c == '\\' { escaped = true } else if c == '"' { in_str = false }
            i += 1;
            continue;
        }
        if c == '"' { in_str = true; out.push(c); i += 1; continue }
        if c == '/' && i + 1 < bytes.len() && bytes[i + 1] == '/' {
            while i < bytes.len() && bytes[i] != '\n' { i += 1 }
            continue;
        }
        if c == '/' && i + 1 < bytes.len() && bytes[i + 1] == '*' {
            i += 2;
            while i + 1 < bytes.len() && !(bytes[i] == '*' && bytes[i + 1] == '/') { i += 1 }
            i = (i + 2).min(bytes.len());
            continue;
        }
        if c == ',' {
            let mut j = i + 1;
            while j < bytes.len() && bytes[j].is_whitespace() { j += 1 }
            if j < bytes.len() && (bytes[j] == '}' || bytes[j] == ']') { i += 1; continue }
        }
        out.push(c);
        i += 1;
    }
    out
}

#[cfg(test)]
mod json_tests {
    use super::*;
    #[test]
    fn tolerates_trailing_commas_and_comments() {
        let v = parse_json(r#"{ "a": [1, 2, 3,], "b": { "c": "x,y", // note
            "d": true, }, }"#).expect("parsed");
        assert_eq!(v["a"].as_array().unwrap().len(), 3);
        assert_eq!(v["b"]["c"], "x,y");
        assert_eq!(v["b"]["d"], true);
    }
    #[test]
    fn keeps_valid_json_valid() {
        assert_eq!(parse_json(r#"{"a": "b,c"}"#).unwrap()["a"], "b,c");
        assert!(parse_json("not json").is_none());
    }
}
