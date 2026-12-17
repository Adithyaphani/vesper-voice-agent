"""Download & benchmark 3 small ONNX embedding models and calibrate Tier-2 router (Phase 2 Guide §9.4)."""

import argparse
import asyncio
import hashlib
import os
import statistics
import time
from collections import Counter
from pathlib import Path
from typing import Any

import httpx
import yaml

from vesper.backends.fake import FakeWindowManager
from vesper.backends.select import select_backend
from vesper.bus import EventBus
from vesper.config import Config
from vesper.db import Db
from vesper.files.workingset import WorkingSet
from vesper.handlers.audit import AuditLog
from vesper.handlers.dispatcher import Dispatcher
from vesper.handlers.files import register_file_handlers, register_undo_handler
from vesper.handlers.placeholders import register_placeholders
from vesper.handlers.registry import Registry
from vesper.handlers.reminders import register_reminder_handlers
from vesper.handlers.session import register_session_handlers
from vesper.handlers.system import (
    register_calc_handlers,
    register_system_handlers,
    register_time_handlers,
)
from vesper.handlers.undo import UndoLog
from vesper.handlers.windows import (
    register_window_handlers,
    register_window_slot_resolver,
)
from vesper.index.apps import AppIndex
from vesper.index.bookmarks import BookmarkIndex
from vesper.index.files import FileIndex
from vesper.index.music import MusicIndex
from vesper.index.recents import RecentIndex
from vesper.index.store import EntityStore
from vesper.prompts import Prompts
from vesper.router.intents import COMMAND_SESSION_INTENT_FILES, load_intents
from vesper.router.normalize import normalize
from vesper.router.semantic import (
    MODEL_SPECS,
    OnnxEmbedder,
    SemanticRouter,
)
from vesper.router.slots import default_slot_registry
from vesper.sched.prefs import Prefs
from vesper.sched.runner import JobRunner
from vesper.sched.store import JobStore
from vesper.session_ids import SessionIds
from vesper.state import StateMachine

HF_MODELS: dict[str, dict[str, str]] = {
    "all-MiniLM-L6-v2": {
        "repo": "Xenova/all-MiniLM-L6-v2",
        "onnx": "onnx/model_quantized.onnx",
        "license": "Apache-2.0",
    },
    "bge-small-en-v1.5": {
        "repo": "Xenova/bge-small-en-v1.5",
        "onnx": "onnx/model_quantized.onnx",
        "license": "MIT",
    },
    "multilingual-e5-small": {
        "repo": "Xenova/multilingual-e5-small",
        "onnx": "onnx/model_quantized.onnx",
        "license": "MIT",
    },
}


def download_models(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    with httpx.Client(follow_redirects=True, timeout=120.0) as client:
        for name, info in HF_MODELS.items():
            mdir = root / name
            mdir.mkdir(parents=True, exist_ok=True)
            for fname, remote in [
                ("tokenizer.json", "tokenizer.json"),
                ("model_quantized.onnx", info["onnx"]),
            ]:
                dest = mdir / fname
                if dest.exists() and dest.stat().st_size > 1000:
                    print(f"[skip] {dest} ({dest.stat().st_size / 1e6:.1f} MB)")
                    continue
                url = f"https://huggingface.co/{info['repo']}/resolve/main/{remote}"
                print(f"[download] {url} -> {dest}", flush=True)
                with client.stream("GET", url) as resp:
                    resp.raise_for_status()
                    tmp = dest.with_suffix(".part")
                    with tmp.open("wb") as fh:
                        for chunk in resp.iter_bytes(chunk_size=1024 * 256):
                            fh.write(chunk)
                    tmp.rename(dest)
                print(f"[done] {dest} ({dest.stat().st_size / 1e6:.1f} MB)", flush=True)


def load_splits(
    path: Path,
) -> dict[str, list[tuple[str, str | None]]]:
    """Load explicit splits (`calibration`, `heldout_v1_seen`, `heldout_v2`) or legacy YAML."""
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if "calibration" in raw:
        splits: dict[str, list[tuple[str, str | None]]] = {}
        for key in ("calibration", "heldout_v1_seen", "heldout_v2"):
            rows = raw.get(key) or []
            splits[key] = [(str(r["text"]), r.get("intent")) for r in rows]
        return splits

    # Legacy positives/negatives format: deterministic 70/30 stratified split
    cal: list[tuple[str, str | None]] = []
    held: list[tuple[str, str | None]] = []

    def _order(items: list[str], salt: str) -> list[str]:
        return sorted(
            items,
            key=lambda s: hashlib.sha256(f"{salt}:{s}".encode()).hexdigest(),
        )

    for intent_id, phrases in sorted((raw.get("positives") or {}).items()):
        ordered = _order(list(phrases), intent_id)
        cut = max(1, round(len(ordered) * 0.7))
        for p in ordered[:cut]:
            cal.append((p, intent_id))
        for p in ordered[cut:]:
            held.append((p, intent_id))

    negs = _order(list(raw.get("negatives") or []), "negatives")
    cut_n = max(1, round(len(negs) * 0.7))
    for p in negs[:cut_n]:
        cal.append((p, None))
    for p in negs[cut_n:]:
        held.append((p, None))
    return {"calibration": cal, "heldout_v1_seen": held, "heldout_v2": []}


def split_dataset(
    path: Path,
) -> tuple[list[tuple[str, str | None]], list[tuple[str, str | None]]]:
    """Return `(calibration, heldout)` from `path` (uses `heldout_v2` if present, else `heldout_v1_seen`)."""
    splits = load_splits(path)
    held = splits["heldout_v2"] or splits["heldout_v1_seen"]
    return splits["calibration"], held


async def load_all_intents(tmp_db: Path):
    cfg = Config()
    db = Db(tmp_db)
    await db.open()
    bus = EventBus()
    sm = StateMachine(bus)
    prompts = Prompts(bus, sm)
    sessions = SessionIds()
    ws = WorkingSet()
    prefs = Prefs(db)
    job_store = JobStore(db)

    async def _noop(_j, _l):
        return None

    job_runner = JobRunner(job_store, bus, cfg.scheduler, notifier=_noop)
    recents = RecentIndex(db, roots=[], deny_paths=[], deny_names=[])
    store = EntityStore(
        apps=AppIndex(app_dirs=[]),
        files=FileIndex(db, roots=[], deny_paths=[], deny_names=[]),
        music=MusicIndex(
            music_dirs=[], video_dirs=[], allowed_roots=[], deny_paths=[], deny_names=[]
        ),
        bookmarks=BookmarkIndex(enabled=False),
        recents=recents,
    )
    _d, backends = select_backend(env_desktop="KDE", windows=FakeWindowManager([]))
    reg = Registry()
    undo = UndoLog(db)
    disp = Dispatcher(reg, prompts, bus, AuditLog(db), undo)
    register_time_handlers(reg)
    register_calc_handlers(reg)
    register_placeholders(reg, skip_search_files=True, skip_set_reminder=True)
    register_session_handlers(reg, sessions)
    register_system_handlers(reg, backends, store, cfg)
    register_window_handlers(reg, backends)
    register_file_handlers(reg, store, ws, cfg, backends)
    register_undo_handler(reg, disp, undo)
    register_reminder_handlers(reg, prefs, job_store, job_runner)
    sreg = default_slot_registry()
    store.register_slot_resolvers(sreg, working_set=ws, cfg=cfg)
    register_window_slot_resolver(sreg, backends)
    intents = load_intents(None, reg, sreg, skip_files=COMMAND_SESSION_INTENT_FILES)
    return db, bus, prompts, intents


def evaluate_scores(
    scored_rows: list[tuple[Any, ...]],
    accept: float,
    ask: float,
    min_margin: float = 0.05,
    ask_min_margin: float = 0.0,
) -> dict[str, Any]:
    pos_total = sum(1 for row in scored_rows if row[1] is not None)
    neg_total = sum(1 for row in scored_rows if row[1] is None)
    direct_correct = 0
    direct_wrong = 0
    ask_pos_hit = 0
    ask_neg = 0
    fallthrough_pos = 0
    fallthrough_neg = 0
    confusions: Counter[tuple[str, str]] = Counter()
    wrong_examples: list[tuple[str, str | None, str, float, float]] = []

    for row in scored_rows:
        utt, gold, ranked = row[0], row[1], row[2]
        guarded = bool(row[3]) if len(row) > 3 else False
        if not ranked or guarded:
            if gold is None:
                fallthrough_neg += 1
            else:
                fallthrough_pos += 1
            continue
        top_id, top_sc = ranked[0]
        sec_sc = ranked[1][1] if len(ranked) > 1 else -1.0
        margin = top_sc - sec_sc

        if top_sc >= accept and margin >= min_margin:
            if top_id == gold:
                direct_correct += 1
            else:
                direct_wrong += 1
                confusions[(gold or "NEGATIVE", top_id)] += 1
                wrong_examples.append((utt, gold, top_id, top_sc, margin))
        elif top_sc >= ask and margin >= ask_min_margin:
            top3 = [iid for iid, sc in ranked[:3] if sc >= ask]
            if gold is None:
                ask_neg += 1
            elif gold in top3:
                ask_pos_hit += 1
            else:
                fallthrough_pos += 1
        else:
            if gold is None:
                fallthrough_neg += 1
            else:
                fallthrough_pos += 1

    total = pos_total + neg_total
    return {
        "pos_total": pos_total,
        "neg_total": neg_total,
        "direct_correct": direct_correct,
        "direct_wrong": direct_wrong,
        "direct_recall": direct_correct / pos_total if pos_total else 0.0,
        "ask_pos_hit": ask_pos_hit,
        "ask_pos_rate": ask_pos_hit / pos_total if pos_total else 0.0,
        "ask_neg": ask_neg,
        "fallthrough_pos": fallthrough_pos,
        "fallthrough_neg": fallthrough_neg,
        "fallthrough_rate": (
            (fallthrough_pos + fallthrough_neg) / total if total else 0.0
        ),
        "confusions": confusions,
        "wrong_examples": wrong_examples,
    }


async def benchmark_model(
    name: str,
    model_dir: Path,
    cal: list[tuple[str, str | None]],
    held: list[tuple[str, str | None]],
    intents,
    bus,
    prompts,
) -> dict[str, Any]:
    spec = MODEL_SPECS[name]
    t_load0 = time.perf_counter()
    embedder = OnnxEmbedder(model_dir, spec=spec)
    load_ms = (time.perf_counter() - t_load0) * 1000.0

    router = SemanticRouter(intents, embedder, prompts, bus)
    t_idx0 = time.perf_counter()
    n_examples = await router.build_index()
    index_ms = (time.perf_counter() - t_idx0) * 1000.0

    # Measure idle CPU over 1.0s after model load
    cpu0 = os.times()
    t_wall0 = time.perf_counter()
    await asyncio.sleep(1.0)
    cpu1 = os.times()
    idle_cores = ((cpu1.user - cpu0.user) + (cpu1.system - cpu0.system)) / (
        time.perf_counter() - t_wall0
    )

    # Score calibration split and measure per-utterance latency
    lat_ms: list[float] = []
    cal_scored: list[tuple[str, str | None, list[tuple[str, float]], bool]] = []
    for utt, gold in cal:
        t0 = time.perf_counter()
        matches = await router.score(utt)
        lat_ms.append((time.perf_counter() - t0) * 1000.0)
        guarded = bool(
            matches and router.check_compound_guard(utt, matches[0].intent) is not None
        )
        cal_scored.append(
            (utt, gold, [(m.intent.definition.id, m.score) for m in matches], guarded)
        )

    lat_ms.sort()
    p50 = statistics.median(lat_ms)
    p95 = lat_ms[min(len(lat_ms) - 1, int(0.95 * len(lat_ms)))]

    # Tune accept on 70% calibration split for ZERO wrong actions, maximizing direct recall
    best_accept = 0.99
    best_cal_metrics = None
    for step in range(50, 100):
        cand_acc = step / 100.0
        m = evaluate_scores(cal_scored, accept=cand_acc, ask=max(0.50, cand_acc - 0.15))
        if m["direct_wrong"] == 0:
            best_accept = cand_acc
            best_cal_metrics = m
            break
    if best_cal_metrics is None:
        best_cal_metrics = evaluate_scores(cal_scored, accept=0.99, ask=0.80)

    # Choose ask threshold on calibration split so ask_neg <= 5% of negatives while maximizing ask_pos_hit
    best_ask = max(0.50, round(best_accept - 0.12, 2))
    for step in range(int(best_accept * 100) - 2, 45, -1):
        cand_ask = step / 100.0
        m = evaluate_scores(cal_scored, accept=best_accept, ask=cand_ask)
        if m["ask_neg"] <= max(1, int(0.05 * m["neg_total"])):
            best_ask = cand_ask
        else:
            break

    cal_final = evaluate_scores(cal_scored, accept=best_accept, ask=best_ask)

    # Evaluate ONCE on untouched 30% held-out split
    held_scored: list[tuple[str, str | None, list[tuple[str, float]], bool]] = []
    for utt, gold in held:
        matches = await router.score(utt)
        guarded = bool(
            matches and router.check_compound_guard(utt, matches[0].intent) is not None
        )
        held_scored.append(
            (utt, gold, [(m.intent.definition.id, m.score) for m in matches], guarded)
        )
    held_final = evaluate_scores(held_scored, accept=best_accept, ask=best_ask)

    return {
        "name": name,
        "license": HF_MODELS[name]["license"],
        "pooling": spec.pooling,
        "query_prefix": spec.query_prefix,
        "size_mb": (model_dir / "model_quantized.onnx").stat().st_size / 1e6,
        "load_ms": load_ms,
        "index_ms": index_ms,
        "n_examples": n_examples,
        "idle_cores": idle_cores,
        "p50_ms": p50,
        "p95_ms": p95,
        "accept": best_accept,
        "ask": best_ask,
        "cal": cal_final,
        "held": held_final,
    }


async def compare_options(
    model_dir: Path,
    cal: list[tuple[str, str | None]],
    held: list[tuple[str, str | None]],
    intents,
    bus,
    prompts,
    *,
    higher_ask: float = 0.81,
) -> None:
    """Compare recalibration options (a)-(d) on cal split, then report held-out once."""
    emb = OnnxEmbedder(model_dir, spec=MODEL_SPECS["bge-small-en-v1.5"])
    router = SemanticRouter(intents, emb, prompts, bus, accept=0.89, ask=0.79)
    await router.build_index()

    async def _score(split):
        rows = []
        for utt, gold in split:
            matches = await router.score(utt)
            guarded = bool(
                matches
                and router.check_compound_guard(utt, matches[0].intent) is not None
            )
            rows.append(
                (
                    utt,
                    gold,
                    [(m.intent.definition.id, m.score) for m in matches],
                    guarded,
                )
            )
        return rows

    cal_rows = await _score(cal)
    held_rows = await _score(held)
    known_five = [
        ("932abe15c2c4", "say hello"),
        ("3b80c993964e", "say hello"),
        ("a956f8f8f9b3", "say hello"),
        ("e04e6a6462b0", "what is 17 plus 25 and what is the current time"),
        ("773a0e928d15", "what is 17 plus 25 and what is the current time"),
    ]
    known_rows = await _score([(u, None) for _, u in known_five])

    options = [
        ("(a) accept=0.89, ask=0.79", 0.89, 0.79, 0.0),
        (f"(b) accept=0.89, ask={higher_ask:.2f}", 0.89, higher_ask, 0.0),
        ("(c) accept=0.89, ask=0.79, ask_margin>=0.05", 0.89, 0.79, 0.05),
        (
            f"(d) accept=0.89, ask={higher_ask:.2f}, ask_margin>=0.05",
            0.89,
            higher_ask,
            0.05,
        ),
    ]
    print("\n=== Calibration Split (70%) ===")
    for label, acc, ask, am in options:
        m = evaluate_scores(cal_rows, accept=acc, ask=ask, ask_min_margin=am)
        print(
            f"{label:45s} | wrong={m['direct_wrong']} | ask_neg={m['ask_neg']}/{m['neg_total']} "
            f"| direct={m['direct_recall'] * 100:5.1f}% | ask_pos={m['ask_pos_rate'] * 100:5.1f}% "
            f"| ft={m['fallthrough_rate'] * 100:5.1f}%"
        )

    print("\n=== Held-Out Split (30%, evaluated once) + 5 Known False Asks ===")
    for label, acc, ask, am in options:
        m = evaluate_scores(held_rows, accept=acc, ask=ask, ask_min_margin=am)
        k = evaluate_scores(known_rows, accept=acc, ask=ask, ask_min_margin=am)
        print(
            f"{label:45s} | wrong={m['direct_wrong']} | ask_neg={m['ask_neg']}/{m['neg_total']} "
            f"| direct={m['direct_recall'] * 100:5.1f}% | ask_pos={m['ask_pos_rate'] * 100:5.1f}% "
            f"| ft={m['fallthrough_rate'] * 100:5.1f}% | known5_asks={k['ask_neg']}/5"
        )


async def recalibrate_calibration_only(
    model_dir: Path,
    splits: dict[str, list[tuple[str, str | None]]],
    intents,
    bus,
    prompts,
    *,
    eval_heldout: bool = False,
    chosen_accept: float | None = None,
    chosen_ask: float | None = None,
) -> None:
    """Recalibrate accept (+0.02 margin) and ask on calibration split only; optionally evaluate held-out once."""
    emb = OnnxEmbedder(model_dir, spec=MODEL_SPECS["bge-small-en-v1.5"])
    router = SemanticRouter(intents, emb, prompts, bus, accept=0.89, ask=0.79)
    await router.build_index()

    async def _score(rows):
        out = []
        for utt, gold in rows:
            matches = await router.score(utt)
            guarded = bool(
                matches
                and router.check_compound_guard(utt, matches[0].intent) is not None
            )
            out.append(
                (
                    utt,
                    gold,
                    [(m.intent.definition.id, m.score) for m in matches],
                    guarded,
                )
            )
        return out

    cal_rows = await _score(splits["calibration"])

    # 1. Find lowest accept with 0 wrong actions on calibration split
    min_zero_wrong_accept = 0.99
    for step in range(50, 100):
        cand = step / 100.0
        m = evaluate_scores(cal_rows, accept=cand, ask=0.79)
        if m["direct_wrong"] == 0:
            min_zero_wrong_accept = cand
            break
    safe_accept = round(min(0.99, min_zero_wrong_accept + 0.02), 2)

    # 2. Check ask <= 0.81 for lowest ask with 0 calibration negative asks
    lowest_zero_neg_ask = 0.81
    for step in range(81, 69, -1):
        cand_ask = step / 100.0
        m = evaluate_scores(cal_rows, accept=safe_accept, ask=cand_ask)
        if m["ask_neg"] == 0:
            lowest_zero_neg_ask = cand_ask
        else:
            break

    print(
        f"Calibration-only search: min_zero_wrong_accept={min_zero_wrong_accept:.2f} "
        f"-> +0.02 safety margin = {safe_accept:.2f}; lowest_zero_neg_ask (<=0.81) = {lowest_zero_neg_ask:.2f}"
    )

    pairs = [
        ("baseline 0.89 / 0.79", 0.89, 0.79),
        (
            f"min_zero_wrong {min_zero_wrong_accept:.2f} / 0.81",
            min_zero_wrong_accept,
            0.81,
        ),
        (f"safe_accept {safe_accept:.2f} / 0.79", safe_accept, 0.79),
        (f"safe_accept {safe_accept:.2f} / 0.80", safe_accept, 0.80),
        (f"safe_accept {safe_accept:.2f} / 0.81", safe_accept, 0.81),
    ]
    print("\n=== Calibration Split Table ===")
    for label, acc, ask in pairs:
        m = evaluate_scores(cal_rows, accept=acc, ask=ask)
        print(
            f"{label:32s} | wrong={m['direct_wrong']} | ask_neg={m['ask_neg']}/{m['neg_total']} "
            f"| direct={m['direct_correct']}/{m['pos_total']} ({m['direct_recall'] * 100:5.1f}%) "
            f"| ask_pos={m['ask_pos_hit']}/{m['pos_total']} ({m['ask_pos_rate'] * 100:5.1f}%) "
            f"| ft={m['fallthrough_rate'] * 100:5.1f}%"
        )
        if m["wrong_examples"]:
            for u, g, p, sc, mg in m["wrong_examples"]:
                print(
                    f"    cal_wrong: {u!r} gold={g} pred={p} score={sc:.4f} margin={mg:.4f}"
                )

    if not eval_heldout:
        return

    acc = chosen_accept if chosen_accept is not None else safe_accept
    ask = chosen_ask if chosen_ask is not None else lowest_zero_neg_ask
    print(
        f"\n=== Held-Out Evaluation ONCE for chosen pair accept={acc:.2f}, ask={ask:.2f} ==="
    )
    for split_name in ("heldout_v2", "heldout_v1_seen"):
        h_rows = await _score(splits[split_name])
        m = evaluate_scores(h_rows, accept=acc, ask=ask)
        print(
            f"{split_name:16s} | wrong={m['direct_wrong']} | ask_neg={m['ask_neg']}/{m['neg_total']} "
            f"| direct={m['direct_correct']}/{m['pos_total']} ({m['direct_recall'] * 100:5.1f}%) "
            f"| ask_pos={m['ask_pos_hit']}/{m['pos_total']} ({m['ask_pos_rate'] * 100:5.1f}%) "
            f"| ft={m['fallthrough_rate'] * 100:5.1f}%"
        )
        if m["wrong_examples"]:
            for u, g, p, sc, mg in m["wrong_examples"]:
                print(
                    f"    {split_name}_WRONG: {u!r} gold={g} pred={p} score={sc:.4f} margin={mg:.4f}"
                )


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--download", action="store_true")
    ap.add_argument("--models-dir", type=Path, default=Path("models/embed"))
    ap.add_argument(
        "--fixtures", type=Path, default=Path("fixtures/router/utterances.yaml")
    )
    ap.add_argument("--compare-options", action="store_true")
    ap.add_argument("--higher-ask", type=float, default=0.81)
    ap.add_argument("--recalibrate", action="store_true")
    ap.add_argument("--eval-heldout", action="store_true")
    ap.add_argument("--accept", type=float, default=None)
    ap.add_argument("--ask", type=float, default=None)
    args = ap.parse_args()

    if args.download:
        download_models(args.models_dir)

    cal, held = split_dataset(args.fixtures)
    print(
        f"Dataset: cal={len(cal)} (pos={sum(1 for _, g in cal if g)}, neg={sum(1 for _, g in cal if g is None)}) | "
        f"held={len(held)} (pos={sum(1 for _, g in held if g)}, neg={sum(1 for _, g in held if g is None)})"
    )

    tmp_db = Path("/tmp/vesper_cal.db")
    tmp_db.unlink(missing_ok=True)
    db, bus, prompts, intents = await load_all_intents(tmp_db)
    try:
        # Verify zero calibration utterances duplicate exact normalized Tier-1 examples
        t1_examples = {
            normalize(ex.template)
            for it in intents
            for ex in it.examples
            if not any(c in ex.template for c in "{}[]()")
        }
        dups = [u for u, g in cal + held if g and normalize(u) in t1_examples]
        print(f"Verbatim duplicates against Tier-1 examples: {len(dups)}")

        if args.recalibrate:
            splits = load_splits(args.fixtures)
            await recalibrate_calibration_only(
                args.models_dir / "bge-small-en-v1.5",
                splits,
                intents,
                bus,
                prompts,
                eval_heldout=args.eval_heldout,
                chosen_accept=args.accept,
                chosen_ask=args.ask,
            )
            return

        if args.compare_options:
            await compare_options(
                args.models_dir / "bge-small-en-v1.5",
                cal,
                held,
                intents,
                bus,
                prompts,
                higher_ask=args.higher_ask,
            )
            return

        for name in HF_MODELS:
            mdir = args.models_dir / name
            if not mdir.exists():
                print(f"[missing] {mdir}")
                continue
            res = await benchmark_model(name, mdir, cal, held, intents, bus, prompts)
            c, h = res["cal"], res["held"]
            print(
                f"\n=== {name} ({res['license']}, pooling={res['pooling']}, {res['size_mb']:.1f} MB) ==="
            )
            print(
                f"  load={res['load_ms']:.0f}ms  index({res['n_examples']} ex)={res['index_ms']:.0f}ms  "
                f"embed p50={res['p50_ms']:.2f}ms  p95={res['p95_ms']:.2f}ms  idle_cpu={res['idle_cores']:.4f} cores"
            )
            print(
                f"  Tuned on 70% cal: accept={res['accept']:.2f}  ask={res['ask']:.2f}"
            )
            print(
                f"  CAL  (70%): direct_ok={c['direct_correct']}/{c['pos_total']} ({c['direct_recall'] * 100:.1f}%)  "
                f"wrong={c['direct_wrong']}  ask_pos={c['ask_pos_hit']}  ask_neg={c['ask_neg']}/{c['neg_total']}  "
                f"fallthrough_pos={c['fallthrough_pos']}  fallthrough_neg={c['fallthrough_neg']}/{c['neg_total']}"
            )
            print(
                f"  HELD (30%): direct_ok={h['direct_correct']}/{h['pos_total']} ({h['direct_recall'] * 100:.1f}%)  "
                f"wrong={h['direct_wrong']}  ask_pos={h['ask_pos_hit']}  ask_neg={h['ask_neg']}/{h['neg_total']}  "
                f"fallthrough_pos={h['fallthrough_pos']}  fallthrough_neg={h['fallthrough_neg']}/{h['neg_total']}"
            )
            if h["wrong_examples"]:
                print("  HELD wrong examples:")
                for u, g, p, sc, mg in h["wrong_examples"]:
                    print(
                        f"    {u!r}: gold={g} pred={p} score={sc:.3f} margin={mg:.3f}"
                    )
    finally:
        await db.close()
        tmp_db.unlink(missing_ok=True)


if __name__ == "__main__":
    asyncio.run(main())
