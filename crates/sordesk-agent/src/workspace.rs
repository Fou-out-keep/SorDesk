use std::collections::HashSet;
use std::path::{Path, PathBuf};
use walkdir::WalkDir;

/// Fast (<10ms) universal project/workspace folder indexer.
/// Automatically discovers user project roots & IDE recent folders without hardcoded personal paths.
#[derive(Debug, Clone, Default)]
pub struct WorkspaceIndex {
    pub projects: Vec<(String, PathBuf)>,
    pub hotwords: Vec<String>,
}

impl WorkspaceIndex {
    pub fn build(extra_roots: &str) -> Self {
        let mut roots: Vec<PathBuf> = Vec::new();
        for seg in extra_roots.split(&[',', ';', ':'][..]) {
            let trimmed = seg.trim();
            if !trimmed.is_empty() {
                let p = expand_tilde(trimmed);
                if p.is_dir() {
                    roots.push(p);
                }
            }
        }

        if let Some(home) = home_dir() {
            for candidate in [
                "WorkSpace",
                "Workspace",
                "workspace",
                "Projects",
                "projects",
                "Code",
                "code",
                "Desktop",
                "Documents",
            ] {
                let p = home.join(candidate);
                if p.is_dir() && !roots.contains(&p) {
                    roots.push(p);
                }
            }
        }

        let mut projects = Vec::new();
        let mut seen_paths = HashSet::new();
        let mut hotword_set = HashSet::new();

        for root in roots {
            for entry in WalkDir::new(&root)
                .min_depth(1)
                .max_depth(3)
                .follow_links(false)
                .into_iter()
                .filter_entry(|e| {
                    if !e.file_type().is_dir() {
                        return false;
                    }
                    let name = e.file_name().to_string_lossy();
                    !name.starts_with('.')
                        && !matches!(
                            name.as_ref(),
                            "node_modules" | "target" | "dist" | "build" | "__pycache__" | "venv" | ".venv"
                        )
                })
                .flatten()
            {
                let path = entry.path().to_path_buf();
                if projects.len() >= 180 {
                    break;
                }
                if seen_paths.insert(path.clone()) {
                    let name = entry.file_name().to_string_lossy().to_string();
                    if is_project_dir(&path) || entry.depth() <= 2 {
                        if name.len() >= 2 && name.len() <= 36 {
                            hotword_set.insert(name.clone());
                        }
                        projects.push((name, path));
                    }
                }
            }
        }

        // Prioritize real project roots (`.git`/`Cargo.toml`/etc.) & shallower depth first so
        // prompt context & ASR hotwords always highlight real active repositories instead of random folders!
        projects.sort_by(|a, b| {
            let pa = is_project_dir(&a.1);
            let pb = is_project_dir(&b.1);
            pb.cmp(&pa)
                .then_with(|| a.1.components().count().cmp(&b.1.components().count()))
                .then_with(|| a.0.to_lowercase().cmp(&b.0.to_lowercase()))
        });

        let mut hotwords: Vec<String> = Vec::new();
        for (name, _) in &projects {
            if hotword_set.remove(name) {
                hotwords.push(name.clone());
                if hotwords.len() >= 60 {
                    break;
                }
            }
        }
        let mut rest: Vec<String> = hotword_set.into_iter().collect();
        rest.sort();
        for r in rest {
            if hotwords.len() >= 60 {
                break;
            }
            hotwords.push(r);
        }

        Self { projects, hotwords }
    }

    /// Resolve a fuzzy spoken folder/project name (e.g. "recommend", "llama cpp") to an absolute path.
    pub fn resolve_project(&self, query: &str) -> Option<PathBuf> {
        let q = normalize_token(query);
        if q.is_empty() {
            return None;
        }
        // 1. Exact normalized match
        if let Some((_, p)) = self.projects.iter().find(|(n, _)| normalize_token(n) == q) {
            return Some(p.clone());
        }
        // 2. Substring match favoring shortest folder name
        let mut best: Option<(usize, PathBuf)> = None;
        for (name, path) in &self.projects {
            let norm = normalize_token(name);
            if norm.contains(&q) || q.contains(&norm) {
                let score = norm.len().abs_diff(q.len());
                if best.as_ref().map(|(s, _)| score < *s).unwrap_or(true) {
                    best = Some((score, path.clone()));
                }
            }
        }
        best.map(|(_, p)| p)
    }

    pub fn hotwords_prompt_hint(&self) -> String {
        if self.hotwords.is_empty() {
            return String::new();
        }
        self.hotwords
            .iter()
            .take(30)
            .cloned()
            .collect::<Vec<_>>()
            .join(", ")
    }
}

fn is_project_dir(p: &Path) -> bool {
    [".git", "Cargo.toml", "package.json", "pyproject.toml", "CMakeLists.txt", "pubspec.yaml"]
        .iter()
        .any(|marker| p.join(marker).exists())
}

fn normalize_token(s: &str) -> String {
    s.chars()
        .filter(|c| c.is_alphanumeric() || *c >= '\u{4e00}')
        .flat_map(|c| c.to_lowercase())
        .collect()
}

fn home_dir() -> Option<PathBuf> {
    std::env::var_os("HOME")
        .or_else(|| std::env::var_os("USERPROFILE"))
        .map(PathBuf::from)
}

fn expand_tilde(s: &str) -> PathBuf {
    if let Some(rest) = s.strip_prefix("~/") {
        if let Some(h) = home_dir() {
            return h.join(rest);
        }
    }
    PathBuf::from(s)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_fuzzy_project_resolution() {
        let idx = WorkspaceIndex {
            projects: vec![
                ("recommend".into(), PathBuf::from("/tmp/ws/recommend")),
                ("llamcpp".into(), PathBuf::from("/tmp/ws/llamcpp")),
            ],
            hotwords: vec!["recommend".into(), "llamcpp".into()],
        };
        assert_eq!(
            idx.resolve_project("Recommend"),
            Some(PathBuf::from("/tmp/ws/recommend"))
        );
        assert_eq!(
            idx.resolve_project("llam-cpp"),
            Some(PathBuf::from("/tmp/ws/llamcpp"))
        );
    }
}
