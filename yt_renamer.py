#!/usr/bin/env python3
"""Rename <youtube_id>.ext and <youtube_id>__tags.ext files to their video titles.

  python yt_renamer.py                  prompt for a folder, preview, then ask
  python yt_renamer.py FOLDER           dry-run preview (default)
  python yt_renamer.py FOLDER --apply   rename
  python yt_renamer.py FOLDER --undo    revert (add --dry-run to preview)
"""
import argparse, json, os, re, shutil, subprocess, sys, time, unicodedata
import urllib.error, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor
from importlib.util import find_spec

# Relaxed capture: 9-12 ID characters, ignoring stray spaces/quotes around them
NAME = re.compile(r"""^[\s'"]*([A-Za-z0-9_-]{9,12})[\s'"]*(__.+|\.[^.]+)$""")
TOKEN = re.compile(r"(?<![A-Za-z0-9_-])[A-Za-z0-9_-]{11}(?![A-Za-z0-9_-])")
# A real 11-character ID can only end in one of these, so '-' or '_' is never a lost last character
LAST_CHARS = "AEIMQUYcgkosw048"
PARTIAL = (".part", ".ytdl", ".tmp", ".temp", ".crdownload")
CACHE, MANIFEST = ".yt_title_cache.json", "rename_manifest.jsonl"
RESERVED = {"CON", "PRN", "AUX", "NUL"} | {f"{p}{i}" for p in ("COM", "LPT") for i in range(1, 10)}


def parse(name):
    if name.lower().endswith(PARTIAL):
        return None
    m = NAME.match(name)
    return m.groups() if m else None


def lookup(vid):
    """Return (title, None) or (None, reason)."""
    watch = f"https://www.youtube.com/watch?v={vid}"
    url = "https://www.youtube.com/oembed?" + urllib.parse.urlencode({"url": watch, "format": "json"})
    try:
        with urllib.request.urlopen(url, timeout=15) as r:
            return json.load(r)["title"], None
    except Exception as e:
        reason = f"oEmbed: {e}"
    if find_spec("yt_dlp"):
        cmd = [sys.executable, "-m", "yt_dlp"]
    elif shutil.which("yt-dlp"):
        cmd = [shutil.which("yt-dlp")]
    else:
        return None, reason + " (yt-dlp not installed)"
    try:
        p = subprocess.run(cmd + ["--dump-json", "--no-download", "--no-playlist", "--", watch],
                           capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=90, env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        if p.returncode == 0:
            return json.loads(p.stdout)["title"], None
        lines = p.stderr.strip().splitlines()
        return None, lines[-1] if lines else reason
    except Exception as e:
        return None, f"yt-dlp: {e}"


def probe(vid):
    """oEmbed only: ('ok', title), ('none', None) or ('unknown', reason)."""
    watch = f"https://www.youtube.com/watch?v={vid}"
    url = "https://www.youtube.com/oembed?" + urllib.parse.urlencode({"url": watch, "format": "json"})
    try:
        with urllib.request.urlopen(url, timeout=15) as r:
            return "ok", json.load(r)["title"]
    except urllib.error.HTTPError as e:
        if e.code in (400, 404):
            return "none", None
        return "unknown", f"HTTP {e.code}"
    except Exception as e:
        return "unknown", str(e)


def local_ids(folder, names):
    """11-char IDs seen in filenames, archive.txt, logs and state.json."""
    ids = set()
    for name in names:
        parsed = parse(name)
        if parsed and len(parsed[0]) == 11:
            ids.add(parsed[0])
        ids.update(re.findall(r"\[([A-Za-z0-9_-]{11})\]", name))
        low = name.lower()
        if low in ("archive.txt", "state.json") or low.endswith(".log"):
            try:
                with open(os.path.join(folder, name), encoding="utf-8", errors="replace") as f:
                    for line in f:
                        ids.update(TOKEN.findall(line))
            except OSError:
                pass
    return ids


def repair(raw, known, workers):
    """Return (id, title, None) or (None, None, reason). Never guesses between candidates."""
    size = len(raw)
    why = f"len={size}, " + (f"missing {11 - size} char(s)" if size < 11 else f"{size - 11} extra char(s)")
    matches = sorted(i for i in known if (raw in i if size < 11 else i in raw))
    if len(matches) > 1:
        return None, None, f"{why}; {len(matches)} local matches: {', '.join(matches)}"
    if matches:
        title, err = lookup(matches[0])
        if title:
            return matches[0], title, None
        return None, None, f"{why}; local match {matches[0]} not verified ({err})"
    if size != 10:
        return None, None, f"{why}; no local match"
    candidates = ["-" + raw, "_" + raw] + [raw + c for c in LAST_CHARS]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(zip(candidates, pool.map(probe, candidates)))
    hits = [(c, value) for c, (state, value) in results if state == "ok"]
    unsure = [c for c, (state, _) in results if state == "unknown"]
    if len(hits) == 1 and not unsure:
        return hits[0][0], hits[0][1], None
    why += f"; {len(hits)}/{len(candidates)} oEmbed matches"
    if hits:
        why += f" ({', '.join(c for c, _ in hits)})"
    if unsure:
        why += f", {len(unsure)} inconclusive ({', '.join(unsure)})"
    return None, None, why


def load_cache(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_cache(path, cache):
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False, indent=1)
    os.replace(path + ".tmp", path)


def clean(title):
    t = unicodedata.normalize("NFC", title)
    t = re.sub(r'[\\/:*?"<>|]', " ", t)
    t = "".join(c for c in t if c.isspace() or unicodedata.category(c) not in ("Cc", "Cs"))
    t = re.sub(r"\s+", " ", t).strip().rstrip(". ")
    if t.split(".")[0].strip().upper() in RESERVED:
        t = "_" + t
    return t


def fit(title, tail, folder):
    """Trim title so the name fits 255 UTF-8 bytes and the full path stays under 260 chars."""
    max_chars = min(255, 259 - len(folder) - 1) - len(tail)
    max_bytes = 255 - len(tail.encode("utf-8", "surrogateescape"))
    t = title[:max(max_chars, 0)]
    while t and len(t.encode("utf-8")) > max_bytes:
        t = t[:-1]
    return t.rstrip(". ")


def target_name(folder, title, vid, suffix, taken):
    title = clean(title)
    for n in range(100):
        extra = "" if n == 0 else f" [{vid}]" if n == 1 else f" [{vid}] ({n})"
        stem = fit(title, extra + suffix, folder)
        if not stem:
            return None
        name = stem + extra + suffix
        if name.casefold() not in taken:
            return name
    return None


def log(path, record):
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(record) + "\n")
        f.flush()
        os.fsync(f.fileno())


def safe_rename(folder, old, new):
    src, dst = os.path.join(folder, old), os.path.join(folder, new)
    if os.path.lexists(dst):  # os.rename would silently overwrite on Linux
        raise FileExistsError(f"target exists: {new}")
    os.rename(src, dst)


def build_plan(folder, workers):
    names = os.listdir(folder)
    found = []
    for name in sorted(names):
        parsed = parse(name)
        if parsed and os.path.isfile(os.path.join(folder, name)):
            found.append((name, *parsed))
    cache_path = os.path.join(folder, CACHE)
    cache = load_cache(cache_path)
    missing = sorted({v for _, v, _ in found if len(v) == 11 and v not in cache})
    errors = {}
    if missing:
        print(f"Looking up {len(missing)} video ID(s)...")
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for vid, (title, err) in zip(missing, pool.map(lookup, missing)):
                if title:
                    cache[vid] = title
                    try:
                        save_cache(cache_path, cache)
                    except OSError as e:
                        print(f"Warning: cache not saved: {e}")
                else:
                    errors[vid] = err
    broken = sorted({v for _, v, _ in found if len(v) != 11})
    repairs = {v: cache["repair:" + v] for v in broken if cache.get("repair:" + v) in cache}
    todo = [v for v in broken if v not in repairs]
    if todo:
        print(f"Repairing {len(todo)} malformed ID(s)...")
        known = local_ids(folder, names)
        for raw in todo:
            fixed, title, err = repair(raw, known, workers)
            if fixed:
                repairs[raw] = fixed
                cache["repair:" + raw], cache[fixed] = fixed, title
                try:
                    save_cache(cache_path, cache)
                except OSError as e:
                    print(f"Warning: cache not saved: {e}")
            else:
                errors[raw] = err
    taken = {n.casefold() for n in names}
    plan, skipped, review, repaired = [], [], [], {}
    for name, raw, suffix in found:
        vid = repairs.get(raw, raw)
        if len(vid) != 11:
            review.append((name, errors[raw]))
            continue
        if vid not in cache:
            skipped.append((name, errors.get(vid, "no title")))
            continue
        new = target_name(folder, cache[vid], vid, suffix, taken)
        if new:
            taken.add(new.casefold())
            plan.append((name, new))
            if raw != vid:
                repaired[name] = f'[REPAIRED] {raw} ({len(raw)} chars) -> {vid} | "{cache[vid]}"'
        else:
            skipped.append((name, "title empty or path too long"))
    return plan, skipped, review, repaired


def apply_plan(folder, plan, repaired):
    manifest, done = os.path.join(folder, MANIFEST), 0
    for i, (old, new) in enumerate(plan):
        rid = f"{time.time_ns()}-{i}"
        try:
            size = os.path.getsize(os.path.join(folder, old))
            # logged before renaming, so a crash can never leave an unrecorded rename
            record = {"op": "rename", "id": rid, "old": old, "new": new, "size": size}
            if old in repaired:
                record["repair"] = repaired[old]
            log(manifest, record)
            safe_rename(folder, old, new)
            done += 1
        except OSError as e:
            print(f"FAILED {old}: {e}")
            try:
                log(manifest, {"op": "failed", "id": rid})
            except OSError:
                pass
    print(f"Renamed {done}/{len(plan)}.")


def undo(folder, dry_run):
    manifest = os.path.join(folder, MANIFEST)
    pending = {}
    try:
        with open(manifest, encoding="utf-8") as f:
            for line in f:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if r["op"] == "rename":
                    pending[r["id"]] = r
                else:
                    pending.pop(r["id"], None)
    except FileNotFoundError:
        print("No manifest, nothing to undo.")
        return
    done = 0
    for rid, r in reversed(list(pending.items())):
        new_path = os.path.join(folder, r["new"])
        if not os.path.isfile(new_path) or os.path.getsize(new_path) != r["size"]:
            print(f"skip (missing or changed): {r['new']}")
        elif os.path.lexists(os.path.join(folder, r["old"])):
            print(f"skip (original name is taken): {r['old']}")
        else:
            print(f"{r['new']}\n  -> {r['old']}")
            if not dry_run:
                try:
                    safe_rename(folder, r["new"], r["old"])
                    log(manifest, {"op": "undone", "id": rid})
                    done += 1
                except OSError as e:
                    print(f"FAILED: {e}")
    print("Dry run, nothing changed." if dry_run else f"Reverted {done}.")


def main():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    ap = argparse.ArgumentParser(description="Rename YouTube-ID filenames to video titles.")
    ap.add_argument("folder", nargs="?")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="perform the renames")
    mode.add_argument("--dry-run", action="store_true", help="preview only (default)")
    ap.add_argument("--undo", action="store_true", help="revert logged renames")
    ap.add_argument("--workers", type=int, default=4)
    args = ap.parse_args()

    interactive = args.folder is None
    folder = args.folder or input("Folder: ").strip().strip("\"'")
    folder = os.path.abspath(os.path.expanduser(folder or "."))
    if not os.path.isdir(folder):
        sys.exit(f"Not a folder: {folder}")
    if args.undo:
        return undo(folder, args.dry_run)

    plan, skipped, review, repaired = build_plan(folder, max(args.workers, 1))
    for old, new in plan:
        if old in repaired:
            print(repaired[old])
        print(f"{old}\n  -> {new}")
    for name, why in skipped:
        print(f"SKIP {name}: {why}")
    if review:
        print("\nNeeds Manual Review:")
        for name, why in review:
            print(f"  {name}: {why}")
    print(f"\n{len(plan)} to rename, {len(skipped)} skipped, {len(review)} need review.")
    if not plan:
        return
    if args.apply or (interactive and not args.dry_run and input("Rename now? [y/N] ").strip().lower() == "y"):
        apply_plan(folder, plan, repaired)
    else:
        print("Nothing renamed." + ("" if interactive else " Re-run with --apply to rename."))


if __name__ == "__main__":
    main()
