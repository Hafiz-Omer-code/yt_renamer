#!/usr/bin/env python3
"""Rename <youtube_id>.ext and <youtube_id>__tags.ext files to their video titles.

  python renamer.py                  interactive menu
  python renamer.py --from-image PATH|clipboard [--send-to-downloader]
  python renamer.py --from-titles FILE [--send-to-downloader]
  python renamer.py --setup          optional OCR / translation models
  python renamer.py FOLDER           dry-run preview (default)
  python renamer.py FOLDER --apply   rename
  python renamer.py FOLDER --undo    revert (add --dry-run to preview)
"""
import argparse, difflib, hashlib, json, os, re, shutil, subprocess, sys, time, unicodedata, zipfile
import urllib.error, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor
from importlib.util import find_spec
from pathlib import Path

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
    # titles already resolved by reverse mode need no second lookup
    cache = {**load_cache(str(Path(os.environ.get("VIDFLOW_HOME") or Path.home() / ".vidflow") / "renamer_cache.json")).get("titles", {}), **cache}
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
            print(f"[RENAMED] {new}")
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


def forward(folder, apply, dry_run, workers):
    """dry_run=None means: ask before renaming."""
    plan, skipped, review, repaired = build_plan(folder, max(workers, 1))
    for old, new in plan:
        if old in repaired:
            print(repaired[old])
        print(f"{old}\n  -> {new}")
    for name, why in skipped:
        print(f"[SKIPPED] {name}: {why}")
    if review:
        print("\nNeeds Manual Review:")
        for name, why in review:
            print(f"[REVIEW] {name}: {why}")
    print(f"\n{len(plan)} to rename, {len(skipped)} skipped, {len(review)} need review.")
    if not plan:
        return
    if apply or (dry_run is None and ask("Rename now? [y/N] ").lower() == "y"):
        apply_plan(folder, plan, repaired)
    else:
        print("Nothing renamed." + ("" if dry_run is None else " Re-run with --apply to rename."))


# ---------------------------------------------------------------- reverse mode: screenshot/title -> URL

HOME = Path(os.environ.get("VIDFLOW_HOME") or Path.home() / ".vidflow")
CONFIG, SHARED, QUEUE = HOME / "renamer.json", HOME / "renamer_cache.json", HOME / "vidflow_ocr_queue.json"
DEFAULTS = {"ocr": "none", "translate": "google"}
OCR_MODELS = {  # key: (label, ocr_version, model_type)
    "v6tiny": ("PP-OCRv6 Tiny (~6 MB), fastest", "PPOCRV6", "TINY"),
    "v5mobile": ("PP-OCRv5 Mobile (~12 MB), small/messy text [recommended]", "PPOCRV5", "MOBILE"),
    "v6small": ("PP-OCRv6 Small (~31 MB), balanced multilingual", "PPOCRV6", "SMALL"),
}
ARGOS_INDEX = "https://raw.githubusercontent.com/argosopentech/argospm-index/main/index.json"
AUTO_SCORE, AUTO_MARGIN = 0.85, 0.05


def save_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    save_cache(str(path), data)


def config():
    return {**DEFAULTS, **load_cache(CONFIG)}


def ask(prompt):
    if not sys.stdin.isatty():
        return ""  # never install or accept anything without a person answering
    try:
        return input(prompt).strip()
    except EOFError:
        return ""


def pip(action, *packages):
    cmd = [sys.executable, "-m", "pip", action, *(["-y"] if action == "uninstall" else []), *packages]
    return subprocess.run(cmd).returncode == 0


def ocr_engine(key):
    from rapidocr import ModelType, OCRVersion, RapidOCR
    _, version, size = OCR_MODELS[key]
    params = {"Global.model_root_dir": str(HOME / "ocr_models"), "Global.log_level": "warning"}
    for part in ("Det", "Rec"):
        params[part + ".ocr_version"] = OCRVersion[version]
        params[part + ".model_type"] = ModelType[size]
    return RapidOCR(params=params)


def setup_menu():
    """Optional OCR/translation installer and remover. VidFlow's setup can call this."""
    cfg = config()
    print(f"\nScreenshot OCR (now: {cfg['ocr']})\n  [1] Skip / remove OCR (default)")
    keys = list(OCR_MODELS)
    for n, key in enumerate(keys, 2):
        print(f"  [{n}] {OCR_MODELS[key][0]}")
    choice = ask("Choice (Enter = keep): ")
    if choice == "1":
        shutil.rmtree(HOME / "ocr_models", ignore_errors=True)
        cfg["ocr"] = "none"
        if ask("Also pip-uninstall rapidocr? [y/N] ").lower() == "y":
            pip("uninstall", "rapidocr")
    elif choice in ("2", "3", "4"):
        key = keys[int(choice) - 2]
        if pip("install", "rapidocr", "onnxruntime"):
            try:
                ocr_engine(key)  # downloads the chosen models now, with consent
                cfg["ocr"] = key
            except Exception as e:
                print(f"OCR setup failed: {e}")
    print(f"\nTranslation (now: {cfg['translate']})\n"
          "  [1] Online Google Translate, 0 MB (default)\n"
          "  [2] Offline Argos packs, ~65-125 MB per language, fetched when first needed\n"
          "  [3] Off (nothing is sent to a translator)")
    choice = ask("Choice (Enter = keep): ")
    if choice == "2":
        if pip("install", "ctranslate2", "sentencepiece", "langdetect"):
            cfg["translate"] = "argos"
    elif choice in ("1", "3"):
        if (HOME / "argos").exists() and ask("Delete downloaded Argos packs? [y/N] ").lower() == "y":
            shutil.rmtree(HOME / "argos", ignore_errors=True)
        cfg["translate"] = "google" if choice == "1" else "off"
    save_json(CONFIG, cfg)


# ---- OCR

NOISE = re.compile(r"""(?ix)^(
    [\d\s:.,%/|\-]+ | (failed|retry|retrying|pause[d]?|resume|queued|waiting|downloading|completed?|cancel(led)?|
    subscribe[d]?|share|download(s)?|library|home|shorts|subscriptions|you|live|new)\W* |
    .*\b\d+(\.\d+)?\s?(KB|MB|GB)(/s)?\b.* | .*\b[\d.,]+\s?[KMB]?\s?(views|subscribers)\b.* |
    .*\b\d+\s(second|minute|hour|day|week|month|year)s?\sago\b.* )$""")
DURATION = re.compile(r"(?<![\d:])(?:(\d{1,2}):)?(\d{1,2}):([0-5]\d)(?![\d:])")
IMAGES = (".png", ".jpg", ".jpeg", ".webp", ".bmp")


def clean_lines(rows):
    """rows: (x, y, height, text) -> [{'text', 'duration'}], merging titles wrapped onto two lines."""
    out, last, duration = [], None, None
    for x, y, h, text in sorted(rows, key=lambda r: (r[1], r[0])):
        m = DURATION.search(text)
        if m:
            seconds = int(m[1] or 0) * 3600 + int(m[2]) * 60 + int(m[3])
            if out and out[-1]["duration"] is None:
                out[-1]["duration"] = seconds
            else:
                duration = seconds
        text = re.sub(r"\s+", " ", DURATION.sub(" ", re.sub(r"\d{1,3}\s?%", " ", text))).strip(" -|•·")
        if len(text) < 6 or NOISE.match(text):
            last = None
            continue
        if last and abs(x - last[0]) < h and 0 < y - last[1] < 1.7 * h and abs(h - last[2]) < 0.2 * h:
            out[-1]["text"] += " " + text
        else:
            out.append({"text": text, "duration": duration})
            duration = None
        last = (x, y, h)
    return out


def read_image(engine, image):
    res = engine(image)
    if res.txts is None:
        return []
    rows = []
    for box, text in zip(res.boxes, res.txts):
        xs, ys = [p[0] for p in box], [p[1] for p in box]
        rows.append((min(xs), min(ys), max(ys) - min(ys), text))
    return clean_lines(rows)


def from_images(source):
    cfg = config()
    if cfg["ocr"] == "none":
        print("OCR is not installed.")
        if ask("Open the installer? [y/N] ").lower() == "y":
            setup_menu()
            cfg = config()
        if cfg["ocr"] == "none":
            return []
    if source == "clipboard":
        try:
            from PIL import ImageGrab
            grabbed = ImageGrab.grabclipboard()
        except Exception as e:
            print(f"Clipboard unavailable: {e}")
            return []
        if grabbed is None:
            print("No image in the clipboard.")
            return []
        images = grabbed if isinstance(grabbed, list) else [grabbed]
    else:
        p = Path(source).expanduser()
        images = sorted(str(f) for f in p.iterdir() if f.suffix.lower() in IMAGES) if p.is_dir() else [str(p)]
    try:
        engine = ocr_engine(cfg["ocr"])
    except Exception as e:
        print(f"OCR unavailable: {e}")
        return []
    items, seen = [], set()
    for image in images:
        try:
            found = read_image(engine, image)
        except Exception as e:
            print(f"[SKIPPED] {image}: {e}")
            continue
        for item in found:
            if norm(item["text"]) and norm(item["text"]) not in seen:
                seen.add(norm(item["text"]))
                items.append(item)
    return items


# ---- translation

def detect(text):
    if re.search(r"[\u3040-\u30ff]", text):
        return "ja"
    for code, block in (("ko", r"\uac00-\ud7af"), ("zh", r"\u4e00-\u9fff"), ("ru", r"\u0400-\u04ff"),
                        ("ar", r"\u0600-\u06ff"), ("hi", r"\u0900-\u097f")):
        if re.search(f"[{block}]", text):
            return code
    try:
        from langdetect import DetectorFactory, detect as guess
        DetectorFactory.seed = 0
        return guess(text).split("-")[0]
    except Exception:
        return "en"


def google(text):
    url = "https://translate.googleapis.com/translate_a/single?" + urllib.parse.urlencode(
        {"client": "gtx", "sl": "auto", "tl": "en", "dt": "t", "q": text})
    with urllib.request.urlopen(url, timeout=15) as r:
        data = json.load(r)
    return None if data[2] == "en" else "".join(part[0] for part in data[0])


def argos_pack(code):
    """Folder of the <code>->en pack, downloading it only after the user agrees."""
    root = HOME / "argos" / code
    if not root.exists():
        with urllib.request.urlopen(ARGOS_INDEX, timeout=30) as r:
            packs = [p for p in json.load(r) if p["from_code"] == code and p["to_code"] == "en"]
        if not packs or ask(f"Download the offline {code}->en pack (~65-125 MB)? [y/N] ").lower() != "y":
            return None
        link = next(u for u in packs[0]["links"] if u.startswith("https://"))
        root.parent.mkdir(parents=True, exist_ok=True)
        tmp = root.with_suffix(".zip")
        urllib.request.urlretrieve(link, tmp)
        with zipfile.ZipFile(tmp) as z:
            z.extractall(root.with_suffix(".part"))
        root.with_suffix(".part").rename(root)
        tmp.unlink()
    return root


def argos(text):
    code = detect(text)
    if code == "en":
        return None
    root = argos_pack(code)
    if not root:
        return None
    spm = next(root.rglob("sentencepiece.model"), None)
    if not spm:
        raise RuntimeError(f"the {code} pack uses a tokenizer this loader does not support")
    import ctranslate2, sentencepiece
    tok = sentencepiece.SentencePieceProcessor(model_file=str(spm))
    model = ctranslate2.Translator(str(spm.parent / "model"), device="cpu")
    pieces = model.translate_batch([tok.encode(text, out_type=str)])[0].hypotheses[0]
    return "".join(pieces).replace("\u2581", " ").strip()


def translate(text, cache):
    mode = config()["translate"]
    if mode == "off":
        return None
    if text in cache["translations"]:
        return cache["translations"][text]
    for fn in ([argos, google] if mode == "argos" else [google]):
        try:
            out = fn(text)
        except Exception as e:
            print(f"Translation ({fn.__name__}) failed: {e}")
            continue
        if fn is argos and out is None and detect(text) != "en":
            continue  # no pack: fall back to online
        cache["translations"][text] = out
        return out
    return None


# ---- search and hand-off

def norm(text):
    text = unicodedata.normalize("NFKC", text).casefold()
    return " ".join("".join(c if unicodedata.category(c)[0] in "LNM" else " " for c in text).split())


def score(query, title, q_dur=None, dur=None):
    cut = query.rstrip().endswith(("...", "\u2026"))
    a, b = norm(query), norm(title)
    if cut:
        b = b[:len(a)]
    value = difflib.SequenceMatcher(None, a, b, autojunk=False).ratio()
    if q_dur and dur:
        value += 0.05 if abs(q_dur - dur) <= 2 else -0.15
    return max(0.0, min(value, 1.0))


def ytdlp_cmd():
    if find_spec("yt_dlp"):
        return [sys.executable, "-m", "yt_dlp"]
    return [shutil.which("yt-dlp")] if shutil.which("yt-dlp") else None


def search(query):
    cmd = ytdlp_cmd()
    if not cmd:
        raise RuntimeError("yt-dlp is not installed")
    p = subprocess.run(cmd + ["--flat-playlist", "--dump-json", "--no-download", "--", f"ytsearch3:{query}"],
                       capture_output=True, text=True, encoding="utf-8", errors="replace",
                       timeout=90, env={**os.environ, "PYTHONIOENCODING": "utf-8"})
    if p.returncode:
        raise RuntimeError((p.stderr.strip().splitlines() or ["search failed"])[-1])
    return [json.loads(line) for line in p.stdout.splitlines() if line.startswith("{")]


def candidates(item, cache):
    text, found = item["text"], {}
    translated = translate(text, cache)
    queries = [text] + ([translated] if translated and norm(translated) != norm(text) else [])
    for query in queries:
        for hit in search(query.rstrip(". \u2026")):
            s = score(query, hit.get("title") or "", item.get("duration"), hit.get("duration"))
            if hit.get("id") and s > found.get(hit["id"], (0,))[0]:
                found[hit["id"]] = (s, hit.get("title") or "")
        if any(s >= AUTO_SCORE for s, _ in found.values()):
            break
    ranked = sorted(((s, vid, t) for vid, (s, t) in found.items()), reverse=True)[:3]
    return translated, ranked


def confident(ranked):
    return bool(ranked) and ranked[0][0] >= AUTO_SCORE and (
        len(ranked) == 1 or ranked[0][0] - ranked[1][0] >= AUTO_MARGIN)


def send(approved, enqueue=None, download=False):
    queue = load_cache(str(QUEUE)) or []
    have = {q["video_id"] for q in queue}
    fresh = [q for q in approved if q["video_id"] not in have]
    save_json(QUEUE, queue + fresh)
    print(f"{len(fresh)} added to {QUEUE}")
    script = Path(__file__).with_name("vidflow.py")
    for q in approved:
        if enqueue:
            enqueue(q["url"], {"source": q["source"], "title": q["title"]})
        elif download and script.exists():
            subprocess.run([sys.executable, str(script), "download", q["url"]])
    if download and not enqueue and not script.exists():
        print("vidflow.py not found next to renamer.py; URLs are only in the queue file.")


def reverse(items, enqueue=None, download=False):
    if not items:
        print("No titles found.")
        return []
    HOME.mkdir(parents=True, exist_ok=True)
    save_json(HOME / "extracted_titles.json", items)
    cache = {"titles": {}, "translations": {}, "urls": {}, **load_cache(str(SHARED))}
    approved = []
    for n, item in enumerate(items, 1):
        text = item["text"]
        key = hashlib.sha1(norm(text).encode()).hexdigest()
        try:
            if key in cache["urls"]:
                vid = cache["urls"][key]
                translated, ranked = cache["translations"].get(text), [(1.0, vid, cache["titles"][vid])]
            else:
                translated, ranked = candidates(item, cache)
        except Exception as e:
            print(f"[SKIPPED] {text}: {e}")
            continue
        print(f"\n{n}/{len(items)}  OCR: {text}" + (f"\n  Translated: {translated}" if translated else ""))
        for i, (s, vid, title) in enumerate(ranked, 1):
            print(f"  [{i}] {s:4.0%}  {title}  https://youtu.be/{vid}")
        if not ranked:
            print("[REVIEW] no search results")
            continue
        if confident(ranked):
            pick = ask("Accept [1]? (Enter = yes, 2/3, s = skip): ") or ("1" if sys.stdin.isatty() else "")
        else:
            pick = ask("Low confidence. Pick 1-3 (Enter = skip): ")
        if not pick.isdigit() or not 1 <= int(pick) <= len(ranked):
            print("[REVIEW] " + text)
            continue
        _, vid, title = ranked[int(pick) - 1]
        cache["titles"][vid], cache["urls"][key] = title, vid
        save_json(SHARED, cache)
        url = f"https://www.youtube.com/watch?v={vid}"
        approved.append({"url": url, "video_id": vid, "title": title, "source": "ocr_reverse"})
        print(f"[OCR->URL] {url}")
    save_json(SHARED, cache)
    if approved:
        send(approved, enqueue, download)
    return approved


def read_titles(path):
    with open(path, encoding="utf-8-sig") as f:
        return [{"text": t, "duration": None} for t in dict.fromkeys(line.strip() for line in f) if t]


def menu(enqueue=None):
    """Single entry point for VidFlow's Tools and Download menus."""
    while True:
        print("\n[1] Rename folder (ID -> title)  [2] Undo renames  [3] Screenshot(s) -> queue\n"
              "[4] Clipboard image -> queue     [5] Type/paste titles  [6] OCR/translation setup  [0] Back")
        choice = ask("Choice: ")
        try:
            if choice in ("1", "2"):
                folder = os.path.abspath(os.path.expanduser(ask("Folder: ").strip("\"'")))
                if not os.path.isdir(folder):
                    print("Not a folder.")
                elif choice == "1":
                    forward(folder, False, None, 4)
                else:
                    undo(folder, True)
                    if ask("Revert these? [y/N] ").lower() == "y":
                        undo(folder, False)
            elif choice == "3":
                reverse(from_images(ask("Image or folder: ").strip("\"'")), enqueue, True)
            elif choice == "4":
                reverse(from_images("clipboard"), enqueue, True)
            elif choice == "5":
                print("One title per line, blank line to finish.")
                lines = iter(lambda: ask("> "), "")
                reverse([{"text": t, "duration": None} for t in dict.fromkeys(lines)], enqueue, True)
            elif choice == "6":
                setup_menu()
            else:
                return
        except Exception as e:
            print(f"Error: {e}")


def main():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    ap = argparse.ArgumentParser(description="Rename YouTube-ID files, or turn screenshots/titles into URLs.")
    ap.add_argument("folder", nargs="?")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="perform the renames")
    mode.add_argument("--dry-run", action="store_true", help="preview only (default)")
    ap.add_argument("--undo", action="store_true", help="revert logged renames")
    ap.add_argument("--from-image", metavar="PATH", help="image, folder or 'clipboard'")
    ap.add_argument("--from-titles", metavar="FILE")
    ap.add_argument("--send-to-downloader", action="store_true")
    ap.add_argument("--setup", action="store_true")
    ap.add_argument("--workers", type=int, default=4)
    args = ap.parse_args()

    if args.setup:
        return setup_menu()
    if args.from_image or args.from_titles:
        items = from_images(args.from_image) if args.from_image else read_titles(args.from_titles)
        return reverse(items, download=args.send_to_downloader) and None
    if args.folder is None:
        return menu()
    folder = os.path.abspath(os.path.expanduser(args.folder))
    if not os.path.isdir(folder):
        sys.exit(f"Not a folder: {folder}")
    if args.undo:
        return undo(folder, args.dry_run)
    forward(folder, args.apply, True, args.workers)


if __name__ == "__main__":
    main()
