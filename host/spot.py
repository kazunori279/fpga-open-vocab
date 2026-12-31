# /// script
# requires-python = ">=3.10"
# dependencies = ["pyserial"]
# ///
"""Two phrases in, one board telling them apart. The whole appliance, in order.

    uv run host/spot.py "an opened book" "a closed book"

This is the demonstration the rest of the repo was built to make possible, and
it is deliberately the only file here that assumes an operator rather than a
bench. It writes no measurement, holds nothing back for scoring and computes no
verdict of its own: every decision on the screen is the board's, mirrored.

**Why it exists as a separate file.** host/demo.py already does the work - it
loads the teacher, encodes the phrases, sends them, and forwards what comes
back - but it hands the operator a bare pipe. The two things that actually
decide whether a run works are invisible in that pipe:

  1. The background freezes over the first 30 frames and is then never
     revised, so ANYTHING in shot during the warm-up is subtracted out of every
     score afterwards. Leave the book on the desk while demo.py starts and the
     board spends the rest of the run unable to see it. Nothing warns you.
  2. The board has no idea what the phrases mean until it is SHOWN each one.
     M21's two-axis rule carries no threshold: `level = mean(z)` is presence,
     `c[i] = z[i] - level` is class, and both are compared against references
     the operator enrols by pressing a key while holding the object. An
     un-enrolled board prints scores that look fine and mean nothing.

So this walks the sequence: empty scene, phrase A, phrase B, empty again, live.
That is not ceremony, it is the order the firmware requires, and getting it
wrong is the single most common way a run is wasted on this desk.

**How the presses get there.** demo.py's `--enrol FRAME:KEY` schedules a press
against a frame number, which is right for a bench - there the schedule IS the
measurement - and useless for someone holding a book who decides when it is
steady. `--ask` grew a `!KEY` line form for this: a line beginning `!` on
demo.py's stdin is a keypress rather than a query set, so the timing goes back
to whoever is looking at the scene. This file is what drives it.

**Against host/watch.py, which also enrols.** watch.py is the monitor: it
confirms a state over several frames, emits an event on transition, and
restarts through a USB hiccup, which is what you want from something left
running for a day. Its `--enrol` builds demo.py's frame schedule out of
`--enrol-lead` seconds, so the operator is racing a countdown, and it presses
'1'..'N' only. This is the opposite trade and the reason both exist:

  * the operator says when, so a window never closes on a hand still in shot;
  * every press is confirmed against the board's own receipt before the next
    prompt, so a press that did not land stops the run instead of silently
    costing it a reference;
  * `--visits` shows each class more than once, which is the difference
    between measuring how still your hand was and measuring the staging;
  * '0' is pressed, so the empty scene becomes the third reference and
    presence is decided by #18's rule instead of the fitted band.

None of that helps a monitor and all of it helps a demonstration. If watch.py's
enrolment ever wants the operator's timing, this is the path to give it.

Ctrl-C stops it and leaves the board running, so the next start skips the
flash. Nothing here is archived: the log under /tmp is for reading back if a
run surprised you, not a bench record. Use host/cue.py if you want one of those.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import queue
import re
import signal
import statistics
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

# Below the insert above, necessarily.
import board
import calibrate
from protocol import board_name

# MUST MATCH demo.py's BG_TAU and firmware/m9.c's baseline window. This is the
# only number in this file that gates anything, and it is not a threshold on a
# measurement - it is how many frames the board spends before it stops learning
# the room, so it is how long the operator must keep the scene empty.
BG_TAU = 30

# What the board answers with, read off the tail of the frame line. Same
# patterns host/cue.py uses, and for the same reason: the verdict belongs to the
# firmware and recomputing it here would eventually disagree with it.
FRAME = re.compile(r"^frame\s+(\d+) :")
MATCHED = re.compile(r"\sMATCH (.+?) \(cos [-+]?[\d.]+, (?:nearer )?by "
                     r"([-+]?[\d.]+)\)")
ABSENT = re.compile(r"\s-\s\(nothing there\)")

# The board's own enrolment receipt, which is the only proof a press landed:
#   enrol     : an opened book, level +0.12, scatter 0.66 (20 frames, visit 1 of 2)
#
# THE TAIL IS NOT THE SAME FOR THE EMPTY SCENE, and matching it exactly cost a
# whole smoke run. m9.c prints "visit 1 of 2" for a class and "visit 1 - one is
# what the rule was measured on" for '0', deliberately: the empty reference is
# taken from a single visit, which is the shape #18's 79% was measured in, and
# "of 2" there would read as an instruction to press '0' again. A pattern that
# insists on the class form waits out the full timeout on the one press that
# did land and then reports it missing. So the tail is anything up to the
# bracket, and what this actually checks is the NAME.
ENROL_ONE = re.compile(r"^enrol\s+:\s+(.+?), level [-+][\d.]+"
                       r"(?:, scatter [\d.]+)? \(\d+ frames[^)]*\)")
# And the summary it prints once two classes exist, which says in one line
# whether the two references are far enough apart to be worth anything:
#   enrol     : 2 classes, nearest pair 6.46 apart, spread 0.66 (9.8x over 1 visit)
ENROL_PAIR = re.compile(r"^enrol\s+:\s+\d+ classes, nearest pair")

EMPTY_NAME = "the empty scene"
UNKNOWN_NAME = "something else"


def make_labels(phrases: list[str], explicit: list[str] | None = None) -> tuple[list[str], bool]:
    """Return unique <=23-byte wire/display labels for each phrase.

    Returns (labels, needs_override), where needs_override is True when any
    label differs from the raw clipped phrase (e.g. --labels, --expand, or
    collision disambiguation for long sentences with a shared prefix).
    """
    if explicit is not None:
        if len(explicit) != len(phrases):
            raise SystemExit("--labels count must match the number of phrases")
        raw = [board_name(lb) for lb in explicit]
        if len(set(raw)) != len(raw):
            raise SystemExit("--labels must be distinct within 23 UTF-8 bytes")
        return raw, True

    clipped = [board_name(p) for p in phrases]
    if len(set(clipped)) == len(clipped):
        return clipped, False

    # Long descriptive sentences often share an opening prefix ("A refrigerator
    # vegetable drawer..."). Prefixing with "1: ", "2: " guarantees uniqueness
    # while keeping the display compact on the board and terminal.
    deduped = [board_name(f"{i}: {p}") for i, p in enumerate(phrases, 1)]
    return deduped, True


def _local_expand_fallback(phrases: list[str]) -> list[str]:
    """Offline visual-detail expansion when no Gemini API key is available."""
    return [
        f"A clear real-world camera view showing {p.strip().rstrip('.')}, "
        f"with distinct visible shape, surface state, and surrounding context"
        for p in phrases
    ]


def expand_phrases(phrases: list[str], model: str | None = None) -> tuple[list[str], str]:
    """Expand short user phrases into mid-size visual descriptions (20-30 words).

    Uses Gemini REST API when GEMINI_API_KEY or GOOGLE_API_KEY is set; falls
    back cleanly to an offline visual-context template otherwise.
    Returns (expanded_phrases, source_tag).
    """
    api_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    if not api_key:
        return _local_expand_fallback(phrases), "offline-template"

    model_name = model or os.environ.get("SPOT_EXPAND_MODEL", "gemini-2.5-flash")
    url = (f"https://generativelanguage.googleapis.com/v1beta/models/"
           f"{model_name}:generateContent?key={api_key}")
    prompt = (
        "Rewrite each of the following short scene labels into a concise, "
        "photorealistic visual description (18-28 words each) for a vision-"
        "language embedding model watching a single fixed camera scene. "
        "Emphasize concrete visible differences (shape, orientation, lighting, "
        "open/closed state, presence of specific objects) rather than negation. "
        "Return ONLY a JSON array of strings in the exact same order.\n\n"
        f"Input labels: {json.dumps(phrases)}"
    )
    body = json.dumps({
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"responseMimeType": "application/json", "temperature": 0.2},
    }).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        text = data["candidates"][0]["content"]["parts"][0]["text"]
        parsed = json.loads(text)
        if isinstance(parsed, list) and len(parsed) == len(phrases) and all(isinstance(x, str) and x.strip() for x in parsed):
            return [x.strip() for x in parsed], f"gemini:{model_name}"
    except (urllib.error.URLError, TimeoutError, KeyError, IndexError, ValueError, json.JSONDecodeError) as exc:
        print(f"expand    : Gemini API unavailable ({exc}); using offline template", file=sys.stderr)
    return _local_expand_fallback(phrases), "offline-template"


def cue(text: str, *, speak: bool) -> None:
    """A banner and, if it can, a voice.

    Lifted from host/cue.py deliberately: the operator is looking at the desk,
    not at the terminal, which is the whole premise of an appliance you show
    things to. A printed line is the fallback, not the cue.
    """
    bar = "=" * 60
    print(f"\n{bar}\n>>> {text}\n{bar}", flush=True)
    sys.stdout.write("\a")
    sys.stdout.flush()
    if speak:
        # FileNotFoundError means not macOS; the banner and the bell still fired.
        with contextlib.suppress(FileNotFoundError):
            subprocess.Popen(["say", text],
                             stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)


class Board:
    """demo.py, running, with its output on a queue and its stdin open.

    The queue matters: while the main thread is blocked on `input()` waiting for
    the operator to say the book is in place, nothing is draining demo.py's
    pipe. A full pipe stalls the board, and a stalled board trips demo.py's own
    idle timer, so the run would die of the operator thinking. One reader thread
    fixes that; the lines wait in memory until somebody asks for them.
    """

    def __init__(self, cmd: list[str]) -> None:
        self.proc = subprocess.Popen(cmd, cwd=ROOT, stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT,
                                     text=True, bufsize=1)
        self.lines: queue.Queue = queue.Queue()
        self.frame = 0
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        for line in self.proc.stdout:
            self.lines.put(line.rstrip("\n"))
        self.lines.put(None)        # EOF, so a waiting reader stops waiting

    def press(self, key: str) -> None:
        self.proc.stdin.write(f"!{key}\n")
        self.proc.stdin.flush()

    def send_line(self, text: str) -> None:
        self.proc.stdin.write(f"{text}\n")
        self.proc.stdin.flush()

    def alive(self) -> bool:
        return self.proc.poll() is None

    def stop(self) -> None:
        """Let demo.py finish on its own terms, and only then insist.

        SIGINT and not terminate(): demo.py owns the serial port and its
        KeyboardInterrupt path is what decides whether the board is left
        running. Killing it skips that, and a board dropped into BOOTSEL costs
        the next start a flash - which is what --leave-running was passed to
        avoid.

        The grace period first, because a terminal Ctrl-C has ALREADY signalled
        demo.py: it shares this process group, so by the time this runs it is
        usually mid-shutdown, and a second SIGINT arriving there interrupts the
        shutdown rather than causing it. Only a stop that did not come from the
        keyboard - stdin closing, this file exiting on an error - leaves it
        running, and that is the case the signal is for.
        """
        with contextlib.suppress(Exception):
            self.proc.stdin.close()
        for sig in (None, signal.SIGINT, signal.SIGTERM):
            if sig is not None and self.proc.poll() is None:
                with contextlib.suppress(Exception):
                    self.proc.send_signal(sig)
            with contextlib.suppress(subprocess.TimeoutExpired):
                self.proc.wait(timeout=3 if sig is None else 20)
                return


def show(line: str) -> None:
    """Forward anything that is not a frame line, unchanged.

    demo.py and the firmware say a lot that is worth an operator's attention -
    the exposure never settling, a query set rejected, the watchdog - and none
    of it is worth paraphrasing. Frame lines are the only thing suppressed,
    because there are three and a half of them a second.
    """
    if line and not FRAME.match(line):
        print(line, flush=True)


def drain(b: Board, until: float, want=None):
    """Forward output until `want` matches a line or the clock runs out.

    Returns the match, or None. `want` is a callable so the two things this
    waits for - the warm-up ending, an enrolment receipt - can be expressed as
    predicates over lines and frame numbers rather than two near-copies of this.
    """
    while time.monotonic() < until:
        try:
            line = b.lines.get(timeout=0.2)
        except queue.Empty:
            if not b.alive():
                return None
            continue
        if line is None:
            return None
        m = FRAME.match(line)
        if m:
            b.frame = int(m.group(1))
        show(line)
        if want is not None:
            hit = want(line, b.frame)
            if hit:
                return hit
    return None


def enrol(b: Board, key: str, name: str, visit: int, visits: int,
          *, speak: bool, timeout: float, auto_delay: float = 0.0) -> bool:
    """One press, one held scene, one receipt from the board.

    The receipt is not optional. A press that the board did not act on - the
    scene moved, the window was still open from the last one - is silent from
    this side, and an operator who assumes it landed goes on to enrol the second
    class against a first that does not exist. So this waits for the board to
    name the class back, and says so if it never does.
    """
    if key == "0":
        what = "Empty scene. Take everything out of shot"
    else:
        what = f"Show it: {name}"
    if visits > 1:
        what += f". Visit {visit} of {visits}"
    cue(what, speak=speak)
    if auto_delay > 0:
        print(f"    auto-enrolling in {auto_delay:.0f}s (hands-free)...", flush=True)
        deadline = time.monotonic() + auto_delay
        while time.monotonic() < deadline:
            if not b.alive():
                return False
            time.sleep(0.2)
    else:
        try:
            input("    press Enter when the scene is right (Ctrl-C to stop) ")
        except EOFError:
            raise KeyboardInterrupt from None
    if not b.alive():
        return False
    b.press(key)
    print(f"    holding - the next 20 frames are '{name}'. "
          f"KEEP IT STILL.", flush=True)

    def receipt(line: str, _frame: int):
        m = ENROL_ONE.match(line)
        return m if m and m.group(1) == name else None

    got = drain(b, time.monotonic() + timeout, receipt)
    if got is None:
        print(f"    NO RECEIPT for '{name}' in {timeout:.0f} s. The board did "
              f"not confirm the press,\n    so this reference does not exist. "
              f"Nothing later in this run can fix that.", file=sys.stderr)
        return False
    return True


BEGIN_BLOCK = re.compile(r"^BEGIN (\w+) (\d+) (\d+) (\d+) ([0-9a-f]{8})\s*$")


def capture_block(b: Board, key: str, want_tag: str, timeout: float = 25.0) -> bytes | None:
    """Press `key` ('P' or 'V') and return the decoded bytes of its BEGIN/END block."""
    b.press(key)
    deadline = time.monotonic() + timeout
    in_block = False
    b64_lines: list[str] = []
    while time.monotonic() < deadline:
        try:
            line = b.lines.get(timeout=0.2)
        except queue.Empty:
            if not b.alive():
                return None
            continue
        if line is None:
            return None
        if not in_block:
            m = BEGIN_BLOCK.match(line)
            if m and m.group(1) == want_tag:
                in_block = True
                b64_lines = []
                continue
            mf = FRAME.match(line)
            if mf:
                b.frame = int(mf.group(1))
            continue
        if line.startswith(f"END {want_tag}"):
            return calibrate.decode_block_bytes(b64_lines)
        b64_lines.append(line.strip())
    return None


def capture_scene(
    b: Board,
    name: str,
    *,
    need_image: bool,
    n_samples: int,
    speak: bool,
    auto_delay: float,
) -> tuple[list[bytes], list[list[float]]] | None:
    """Cue the user, capture `n_samples` paired (PNG, FPGA 512-d embedding) frames."""
    if name == EMPTY_NAME:
        what = "Calibration: empty scene. Take everything out of shot"
    else:
        what = f"Calibration: show it {name}"
    cue(what, speak=speak)
    if auto_delay > 0:
        print(f"    capturing in {auto_delay:.0f}s (hands-free)...", flush=True)
        deadline = time.monotonic() + auto_delay
        while time.monotonic() < deadline:
            if not b.alive():
                return None
            time.sleep(0.2)
    else:
        try:
            input("    press Enter to capture (Ctrl-C to stop) ")
        except EOFError:
            raise KeyboardInterrupt from None
    if not b.alive():
        return None

    pngs: list[bytes] = []
    embs: list[list[float]] = []
    kind = "images + FPGA embeddings" if need_image else "FPGA embeddings"
    print(f"    capturing {n_samples} {kind} for '{name}'...", flush=True)
    for _ in range(n_samples):
        if need_image:
            raw_img = capture_block(b, "P", "m9", timeout=30.0)
            if raw_img is None:
                print(f"    failed to capture camera image for '{name}'", file=sys.stderr)
                return None
            pngs.append(calibrate.rgb565_to_png_bytes(raw_img, 128, 128, hi_first=True))
        raw_emb = capture_block(b, "V", "m9emb", timeout=20.0)
        if raw_emb is None:
            print(f"    failed to capture FPGA embedding for '{name}'", file=sys.stderr)
            return None
        embs.append(calibrate.decode_emb_bytes(raw_emb))
    return pngs, embs


def run_calibrate_phase(b: Board, names: list[str], args) -> bool:
    """Capture candidate frames per scene, let Gemini pick the best ones, and push 1-pass queries."""
    print("\n=== Adaptive Gemini VLM Calibration ===", flush=True)
    cap_a = capture_scene(b, names[0], need_image=True, n_samples=3,
                          speak=args.speak, auto_delay=args.auto_delay)
    if cap_a is None:
        return False
    cap_b = capture_scene(b, names[1], need_image=True, n_samples=3,
                          speak=args.speak, auto_delay=args.auto_delay)
    if cap_b is None:
        return False

    empty_embs: list[list[float]] = []
    img_path_empty: Path | None = None
    if args.empty:
        cap_0 = capture_scene(b, EMPTY_NAME, need_image=True, n_samples=3,
                              speak=args.speak, auto_delay=args.auto_delay)
        if cap_0 is None:
            return False
        empty_embs = cap_0[1]
        if cap_0[0]:
            img_path_empty = Path("/tmp/calibrate_empty.png")
            img_path_empty.write_bytes(cap_0[0][0])

    img_paths_a = []
    for i, png in enumerate(cap_a[0]):
        p = Path(f"/tmp/calibrate_a_{i}.png")
        p.write_bytes(png)
        img_paths_a.append(p)
    img_paths_b = []
    for i, png in enumerate(cap_b[0]):
        p = Path(f"/tmp/calibrate_b_{i}.png")
        p.write_bytes(png)
        img_paths_b.append(p)

    req_path = Path("/tmp/calibrate_req.json")
    out_path = Path("/tmp/calibrate_out.json")
    req_path.write_text(json.dumps({
        "labels": names,
        "image_paths_a": [str(p) for p in img_paths_a],
        "image_paths_b": [str(p) for p in img_paths_b],
        "image_path_empty": str(img_path_empty) if img_path_empty else None,
        "student_a": cap_a[1],
        "student_b": cap_b[1],
        "student_empty": empty_embs,
        "calibrate_mode": args.calibrate_mode,
        "gemini_model": args.gemini_model,
        "out_json": str(out_path),
    }))

    cue("Keep the scene empty while calibrating", speak=args.speak)
    print("\ncalibrate : sending 3+3 candidate 128x128 images + FPGA embeddings to Gemini VLM...",
          flush=True)
    b.send_line(f"@CALIBRATE {req_path}")
    got = drain(b, time.monotonic() + 60.0,
                lambda line, _f: line.startswith("calibrate : "))
    if got is None:
        print("calibrate : timed out waiting for demo.py", file=sys.stderr)
        return False

    if out_path.exists():
        summary = json.loads(out_path.read_text())
        print(f"calibrate : source = {summary.get('source')}", flush=True)
        for lbl, desc in zip(names, summary.get("diff_descriptions", []), strict=False):
            print(f"            diff[{lbl}] = {desc}", flush=True)
        print(f"            nuisances = {summary.get('nuisance_concepts')}", flush=True)
        print(f"            selected  = mode={summary.get('mode')}, "
              f"contrast={summary.get('contrast')}, "
              f"erased={summary.get('erased_names')}", flush=True)
        print(f"            FPGA SNR  = {summary.get('baseline_snr', 0):.2f} -> "
              f"{summary.get('snr', 0):.2f} (cos_ab={summary.get('cos_ab', 0):+.3f})",
              flush=True)
        g = summary.get("gate")
        if g:
            print(f"            1-pass    = gate_thr={g['gate_thr']:.2f} "
                  f"(z_A={g['z_gate_a']:+.1f}, z_B={g['z_gate_b']:+.1f}), "
                  f"z_margin A={g['z_margin_a']:+.1f} / B={g['z_margin_b']:+.1f}",
                  flush=True)
        print(f"            images    = {img_paths_a[0]} .. {img_paths_b[-1]}", flush=True)

    # Wait for the board to accept the new calibrated queries and complete ALL
    # BG_TAU=30 NEW background frames (note: recv_queries resets bg_n to 0 but
    # does NOT reset the board's monotonic frame counter!).
    print(f"\ncalibrate : keep scene EMPTY for background warm-up ({BG_TAU} frames)...",
          flush=True)
    accepted = drain(b, time.monotonic() + 30.0,
                     lambda line, _f: line.startswith("queries   :") and "accepted" in line)
    if accepted is None:
        print("calibrate : board did not accept calibrated queries", file=sys.stderr)
        return False
    start_frame = b.frame
    done = drain(b, time.monotonic() + 60.0,
                 lambda line, frame: ("(frozen," in line) or (frame >= start_frame + BG_TAU + 2))
    if done is None:
        print("calibrate : board did not finish post-calibration warm-up", file=sys.stderr)
        return False
    return True


def live(b: Board, names: list[str], tally: dict[str, int], *,
         tty: bool, frame_times: list[float] | None = None) -> None:
    """Mirror the board's verdict until Ctrl-C.

    Nothing is smoothed, held or voted on. The board decides once a frame and
    this prints what it decided; a display that steadied the answer would be a
    second classifier nobody scored, sitting on top of the one that was.
    host/watch.py is where confirmation lives, and it says why there.

    The tally is passed in rather than returned because the only way out of
    this loop is Ctrl-C, and a count that is lost by the thing that ends the
    run is a count nobody ever sees.
    """
    last = None
    while True:
        try:
            line = b.lines.get(timeout=0.5)
        except queue.Empty:
            if not b.alive():
                return
            continue
        if line is None:
            return
        m = FRAME.match(line)
        if not m:
            show(line)
            continue
        b.frame = int(m.group(1))
        if frame_times is not None:
            frame_times.append(time.monotonic())

        # THREE VERDICTS, NOT TWO, and the third is the easy one to lose - the
        # same trap host/watch.py fell into until 2026-08-22. A frame line that
        # ends in neither MATCH nor "nothing there" is not a missing answer: it
        # is the board saying the gate is open and nothing you asked about
        # fits, which on a demonstration is often the interesting frame.
        hit = MATCHED.search(line)
        if hit:
            verdict, detail = hit.group(1), f"by {hit.group(2)}"
        elif ABSENT.search(line):
            verdict, detail = EMPTY_NAME, ""
        else:
            verdict, detail = UNKNOWN_NAME, ""
        tally[verdict] = tally.get(verdict, 0) + 1

        if tty:
            print(f"\r  frame {b.frame:5d}   {verdict:<30.30s} {detail:<14s}",
                  end="", flush=True)
        elif verdict != last:
            print(f"  frame {b.frame:5d}   {verdict} {detail}".rstrip(),
                  flush=True)
        last = verdict


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Show the board two things and let it tell them apart.")
    ap.add_argument("phrases", nargs="*",
                    help="the phrases to tell apart, in plain English. Two is "
                         "what this is for; up to six work")
    ap.add_argument("--visits", type=int, default=2, metavar="N",
                    help="how many times each class is shown. The firmware "
                         "folds later visits into the same reference, and one "
                         "visit measures only how still your hand was - the "
                         "staging variance that actually decides runs needs a "
                         "second (default 2)")
    ap.add_argument("--no-empty", dest="empty", action="store_false",
                    help="skip enrolling the empty scene. The board then falls "
                         "back to a fitted band for 'is anything there', which "
                         "scores far worse - see bench/README.md #18")
    ap.add_argument("--quiet", dest="speak", action="store_false",
                    help="banners only, no spoken cues")
    ap.add_argument("--out", type=Path, default=Path("/tmp/spot.log"),
                    help="where demo.py's full output is kept (default "
                         "/tmp/spot.log)")
    ap.add_argument("--export", type=Path, default=None,
                    help="student export bundle; its metadata selects the matching teacher")
    ap.add_argument("--bitstream", type=Path, default=None,
                    help="FPGA image to send; forwarded to host/demo.py")
    ap.add_argument("--labels", nargs="+", default=None,
                    help="optional short display/board labels (<=23 bytes) for long phrases")
    ap.add_argument("--expand", action="store_true",
                    help="expand short phrases into 20-30 word visual descriptions "
                         "(uses GEMINI_API_KEY/GOOGLE_API_KEY when set, with offline fallback)")
    ap.add_argument("--contrast", type=float, default=0.0, metavar="ALPHA",
                    help="subtract ALPHA * mean(other queries) to amplify subtle "
                         "semantic differences (recommended 0.75-0.85)")
    ap.add_argument("--erase", nargs="+", default=None, metavar="PHRASE",
                    help="nuisance semantic concepts to project out orthogonally "
                         "(e.g. 'a human hand' 'a shadow' 'bright lighting')")
    ap.add_argument("--port", default=None)
    ap.add_argument("--enrol-timeout", type=float, default=90.0, metavar="S",
                    help="how long to wait for the board to confirm a press")
    ap.add_argument("--auto-delay", type=float, default=0.0, metavar="S",
                    help="hands-free mode: wait S seconds after each cue instead of pressing Enter")
    ap.add_argument("--no-smooth", dest="smooth", action="store_false", default=True,
                    help="disable board-side EMA smoothing (instant single-frame response)")
    ap.add_argument("--no-text-mapper", dest="text_mapper", action="store_false", default=True,
                    help="disable export_dir/text_mapper.npz host-side text->student mapper")
    ap.add_argument("--calibrate", action="store_true",
                    help="capture 128x128 camera images + FPGA embeddings, analyze with Gemini VLM, "
                         "and dynamically optimize nuisance erasure before enrolment (2 classes)")
    ap.add_argument("--calibrate-mode", choices=("auto", "text", "hybrid"), default="auto",
                    help="query family for --calibrate: 'text' (100%% text-only for generalization), "
                         "'hybrid' (text + teacher image), or 'auto' (includes FPGA prototype blend)")
    ap.add_argument("--gemini-model", default=None,
                    help="Gemini model for --calibrate (default: gemini-2.5-flash)")
    args = ap.parse_args()

    if len(args.phrases) < 2:
        raise SystemExit(
            'two phrases, please:\n'
            '  uv run host/spot.py "an opened book" "a closed book"')

    # THE BOARD IS CHECKED BEFORE THE TEACHER IS. Loading SigLIP costs about a
    # minute, and finding out after it that the board is in BOOTSEL wastes the
    # whole minute for a fault that was visible up front. The two failures wear
    # the same symptom from here and want opposite fixes, which is why board.py
    # returns a token rather than a bool.
    what, detail = board.state()
    if what == "bootsel":
        print(f"the board is in BOOTSEL ({detail}) - it is running no "
              f"firmware.\n"
              f"  uv run host/bootsel.py --flash firmware/build/forgix_m9.uf2",
              file=sys.stderr)
        return 1
    if what == "absent":
        print(f"no board on the bus ({detail}).\n  {board.recover()}",
              file=sys.stderr)
        return 1

    raw_phrases = list(args.phrases)
    explicit_labels = args.labels
    if args.expand:
        if explicit_labels is None:
            explicit_labels = [board_name(p) for p in raw_phrases]
            if len(set(explicit_labels)) != len(explicit_labels):
                explicit_labels = [board_name(f"{i}: {p}") for i, p in enumerate(raw_phrases, 1)]
        query_phrases, expand_src = expand_phrases(raw_phrases)
        print(f"\nexpand    : {expand_src}")
        for orig, exp in zip(raw_phrases, query_phrases, strict=True):
            print(f"            {orig!r} -> {exp!r}")
    else:
        query_phrases = raw_phrases

    names, needs_labels = make_labels(query_phrases, explicit_labels)
    clipped = [(p, n) for p, n in zip(query_phrases, names, strict=True)
               if p != n]
    if clipped and not args.expand and args.labels is None:
        print("clipped to the board's 23-byte name slot - the display below "
              "uses the short form:", file=sys.stderr)
        for was, now in clipped:
            print(f"  {was!r} -> {now!r}", file=sys.stderr)

    cmd = ["uv", "run", str(ROOT / "host/demo.py"),
           "--ask", "--leave-running", "--frames", "0",
           "--out", str(args.out), *query_phrases]
    if needs_labels:
        cmd += ["--labels", *names]
    if args.contrast > 0:
        cmd += ["--contrast", str(args.contrast)]
    if args.erase:
        cmd += ["--erase", *args.erase]
    if not args.smooth:
        cmd += ["--no-smooth"]
    if not args.text_mapper:
        cmd += ["--no-text-mapper"]
    if args.export:
        cmd += ["--export", str(args.export.resolve())]
    if args.bitstream:
        cmd += ["--bitstream", str(args.bitstream.resolve())]
    if args.port:
        cmd += ["--port", args.port]

    print(f"\nspot      : {len(query_phrases)} phrases, {args.visits} visit"
          f"{'' if args.visits == 1 else 's'} each"
          f"{', plus the empty scene' if args.empty else ''}")
    for i, (n, full) in enumerate(zip(names, query_phrases, strict=True), 1):
        if n == full:
            print(f"            '{i}' = {n}")
        else:
            print(f"            '{i}' = [{n}] {full}")
    print(f"log       : {args.out}  (not a bench record - nothing here is "
          f"archived)")
    print("\nLEAVE THE SCENE EMPTY. The board averages its first "
          f"{BG_TAU} frames into a\nbackground and then never revises it, so "
          "anything in shot now is\nsubtracted out of every score for the rest "
          "of the run.\n"
          "Loading the teacher takes about a minute.\n", flush=True)

    b = Board(cmd)
    tally: dict[str, int] = dict.fromkeys([*names, EMPTY_NAME, UNKNOWN_NAME], 0)
    frame_times: list[float] = []
    try:
        # The teacher load, the port open and the handshake all happen before
        # the first frame line, and how long that takes depends on whether the
        # model is in the page cache. Waiting on the frame COUNT rather than on
        # a clock means the warm-up is over when the board says it is.
        print("waiting for the board to finish its background "
              f"({BG_TAU} frames)...", flush=True)
        done = drain(b, time.monotonic() + 300.0,
                     lambda _line, frame: frame >= BG_TAU)
        if done is None:
            print("the board never got through its warm-up. See the log.",
                  file=sys.stderr)
            return 1

        one_pass_calibrated = False
        if args.calibrate:
            if len(names) != 2:
                print("--calibrate currently requires exactly 2 phrases",
                      file=sys.stderr)
                return 1
            if not run_calibrate_phase(b, names, args):
                return 1
            one_pass_calibrated = bool(args.empty)

        # In 1-pass calibrated mode (Q_GATE + 2x Q_CLASS), calibration and
        # registration are merged into a single capture pass, so go straight
        # to live classification without a second enrolment pass.
        if not one_pass_calibrated:
            for visit in range(1, args.visits + 1):
                for i, name in enumerate(names, 1):
                    if not enrol(b, str(i), name, visit, args.visits,
                                 speak=args.speak,
                                 timeout=args.enrol_timeout,
                                 auto_delay=args.auto_delay):
                        return 1

            if args.empty and not enrol(b, "0", EMPTY_NAME, 1, 1,
                                        speak=args.speak,
                                        timeout=args.enrol_timeout,
                                        auto_delay=args.auto_delay):
                return 1

            drain(b, time.monotonic() + 20.0,
                  lambda line, _f: ENROL_PAIR.match(line))

        cue("Ready. Show me either one.", speak=args.speak)
        print("    Ctrl-C to stop.\n", flush=True)
        live(b, names, tally, tty=sys.stdout.isatty(), frame_times=frame_times)
    except KeyboardInterrupt:
        pass
    finally:
        if sys.stdout.isatty():
            print(flush=True)
        b.stop()

    total = sum(tally.values())
    if total:
        print(f"\n{total} frames scored:")
        for name, n in sorted(tally.items(), key=lambda kv: -kv[1]):
            print(f"  {name:<30.30s} {n:5d}  {100.0 * n / total:5.1f}%")
        # NOT AN ACCURACY. Nobody recorded what was actually in front of the
        # camera, so these are shares of what the board said and not of what
        # was true - the two are only the same if the operator held each thing
        # for the same time and never got it wrong. tools/score_cue.py is what
        # turns held scenes into a number, and it needs host/cue.py's cues.
        print("  (what the board said, not what was there - this run held "
              "nothing out)")
    if len(frame_times) >= 2:
        dts_ms = [(t1 - t0) * 1000.0 for t0, t1 in zip(frame_times, frame_times[1:])]
        med_ms = statistics.median(dts_ms)
        fps = 1000.0 / med_ms if med_ms > 0 else 0.0
        print(f"\nframe rate: median {med_ms:.1f} ms/frame ({fps:.2f} fps) "
              f"over {len(dts_ms)} live intervals")
    print(f"\nfull output: {args.out}")
    print("the board is still running - the next start skips the flash.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
