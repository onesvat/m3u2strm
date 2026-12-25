import json
import shutil

from .media import atomic_write, digest, safe_path


def output_files(root):
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        relative = path.relative_to(root)
        if relative.as_posix() in {"live.m3u", "guide.xml"} or (
            relative.parts[0] in {"series", "movies"} and path.suffix in {".strm", ".nfo"}
        ):
            safe_path(root, relative)
            yield relative


def compare(staging, current):
    result = {"add": [], "replace": [], "same": [], "current_only": []}
    written = set(output_files(staging))
    existing = set(output_files(current))
    for relative in sorted(written):
        label = "add"
        if relative in existing:
            label = "same" if digest((staging / relative).read_bytes()) == digest((current / relative).read_bytes()) else "replace"
        result[label].append(relative.as_posix())
    result["current_only"] = [path.as_posix() for path in sorted(existing - written)]
    return result


def backup(staging, current, target):
    report = compare(staging, current)
    target.mkdir(mode=0o700, parents=True, exist_ok=False)
    (target / "files").mkdir(mode=0o700)
    paths = sorted(set(report["replace"]) | (
        set(report["current_only"]) & {"live.m3u", "guide.xml"}
    ))
    for relative in paths:
        output = safe_path(target / "files", relative)
        output.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(safe_path(current, relative), output)
    staged_digests = {relative: digest(safe_path(staging, relative).read_bytes())
                      for relative in report["replace"] + report["add"]}
    manifest = {"restore": paths, "remove": report["add"], "staged_digests": staged_digests}
    path = target / "manifest.json"
    atomic_write(path, json.dumps(manifest, ensure_ascii=False, indent=2).encode())
    return manifest


def restore(target, current):
    manifest = json.loads((target / "manifest.json").read_text())
    skipped = []
    for relative in manifest["restore"]:
        content = safe_path(target / "files", relative).read_bytes()
        path = safe_path(current, relative)
        if path.exists() and (not path.is_file() or digest(path.read_bytes()) not in {
            digest(content), manifest["staged_digests"].get(relative)
        }):
            skipped.append(relative)
            continue
        atomic_write(path, content)
    for relative in manifest["remove"]:
        path = safe_path(current, relative)
        if path.is_file() and digest(path.read_bytes()) == manifest["staged_digests"].get(relative):
            path.unlink()
        elif path.exists():
            skipped.append(relative)
    return {**manifest, "review_required": skipped}
