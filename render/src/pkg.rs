//! scene.pkg parser + virtual file system (pkg -> wallpaper dir -> Wallpaper Engine assets dir).
//! Format (public docs: RePKG): u32 len + "PKGV000x", u32 count, count * (u32 len + name, u32 offset, u32 size),
//! file data follows the header; offsets are relative to the end of the header.
use std::collections::HashMap;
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
        if count > 1_000_000 { return Err("pkg: implausible entry count".into()); }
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
        let pkg = match std::fs::read(dir.join("scene.pkg")).or_else(|_| std::fs::read(dir.join("gifscene.pkg"))) {
            Ok(d) => Some(std::sync::Arc::new(Pkg::parse(d)?)),
            Err(_) => None,
        };
        Ok(Vfs { pkg, dir: dir.to_path_buf(), assets: assets.or_else(detect_assets_dir) })
    }
    /// Audio helper only: do not duplicate arbitrarily large package archives.
    /// PKGV entries are raw slices; this parser does not decompress the archive.
    pub fn open_audio(dir: &Path, assets: Option<PathBuf>, limit: usize) -> Result<Vfs, String> {
        use std::io::Read;
        use std::os::unix::fs::OpenOptionsExt;
        let mut pkg = None;
        for name in ["scene.pkg", "gifscene.pkg"] {
            let file = match std::fs::OpenOptions::new().read(true).custom_flags(libc::O_NONBLOCK).open(dir.join(name)) {
                Ok(file) => file,
                Err(e) if e.kind() == std::io::ErrorKind::NotFound => continue,
                Err(e) => return Err(format!("audio package {name}: {e}")),
            };
            let meta = file.metadata().map_err(|e| format!("audio package {name}: {e}"))?;
            if !meta.is_file() { return Err(format!("audio package {name}: not a regular file")); }
            if meta.len() > limit as u64 { return Err(format!("audio package {name} exceeds {limit} byte limit")); }
            let mut data = Vec::new();
            file.take(limit as u64 + 1).read_to_end(&mut data).map_err(|e| format!("audio package {name}: {e}"))?;
            if data.len() > limit { return Err(format!("audio package {name} exceeds {limit} byte limit")); }
            pkg = Some(std::sync::Arc::new(Pkg::parse(data)?));
            break;
        }
        Ok(Vfs { pkg, dir: dir.to_path_buf(), assets: assets.or_else(detect_assets_dir) })
    }
    fn from_disk(root: &Path, name: &str) -> Option<Vec<u8>> {
        let rel = name.replace('\\', "/");
        let rel = rel.trim_start_matches('/');
        if rel.split('/').any(|c| c == "..") { return None; }
        if let Ok(d) = std::fs::read(root.join(rel)) { return Some(d); }
        // case-insensitive walk (pkg names are lowercase-insensitive, Linux disks are not)
        let mut cur = root.to_path_buf();
        for comp in rel.split('/') {
            let want = comp.to_lowercase();
            let ent = std::fs::read_dir(&cur).ok()?.flatten().find(|e| e.file_name().to_string_lossy().to_lowercase() == want)?;
            cur = ent.path();
        }
        std::fs::read(cur).ok()
    }
    pub fn read(&self, name: &str) -> Option<Vec<u8>> {
        if let Some(p) = &self.pkg { if let Some(d) = p.get(name) { return Some(d.to_vec()); } }
        if let Some(d) = Self::from_disk(&self.dir, name) { return Some(d); }
        if let Some(a) = &self.assets { if let Some(d) = Self::from_disk(a, name) { return Some(d); } }
        None
    }
    /// Read at most `limit` bytes, preserving package/directory/assets precedence.
    pub fn read_bounded(&self, name: &str, limit: usize) -> Result<Vec<u8>, String> {
        use std::io::Read;
        use std::os::unix::fs::OpenOptionsExt;
        if let Some(data) = self.pkg.as_ref().and_then(|p| p.get(name)) {
            return if data.len() > limit { Err("sound byte budget exceeded".into()) } else { Ok(data.to_vec()) };
        }
        let rel = name.replace('\\', "/");
        let rel = rel.trim_start_matches('/');
        if rel.split('/').any(|c| c == "..") { return Err("invalid path".into()); }
        for root in std::iter::once(&self.dir).chain(self.assets.iter()) {
            let direct = root.join(rel);
            let path = if direct.exists() { Some(direct) } else {
                let mut cur = root.clone();
                let mut found = true;
                for comp in rel.split('/') {
                    let entry = std::fs::read_dir(&cur).ok().and_then(|it| it.flatten().find(|e| e.file_name().to_string_lossy().to_lowercase() == comp.to_lowercase()));
                    if let Some(entry) = entry { cur = entry.path(); } else { found = false; break; }
                }
                found.then_some(cur)
            };
            if let Some(path) = path {
                let metadata = std::fs::metadata(&path).map_err(|e| e.to_string())?;
                if !metadata.is_file() { return Err("not a regular file".into()); }
                if metadata.len() > limit as u64 { return Err("sound byte budget exceeded".into()); }
                let file = std::fs::OpenOptions::new().read(true).custom_flags(libc::O_NONBLOCK).open(path).map_err(|e| e.to_string())?;
                if !file.metadata().map_err(|e| e.to_string())?.is_file() { return Err("not a regular file".into()); }
                let mut data = Vec::new();
                file.take(limit as u64 + 1).read_to_end(&mut data).map_err(|e| e.to_string())?;
                return if data.len() > limit { Err("sound byte budget exceeded".into()) } else { Ok(data) };
            }
        }
        Err("file not found".into())
    }
    pub fn read_str(&self, name: &str) -> Option<String> { self.read(name).map(|d| String::from_utf8_lossy(&d).into_owned()) }
    pub fn read_json(&self, name: &str) -> Option<serde_json::Value> {
        let s = self.read_str(name)?;
        parse_json(&s)
    }
    pub fn exists(&self, name: &str) -> bool {
        self.pkg.as_ref().map_or(false, |p| p.get(name).is_some()) || self.read(name).is_some()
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
