"""PC-side test for the 37-bit (H10304) parity logic in weikeypad.py.

Runs on a PC under CPython, not on the Pico: machine, rp2 and time are stubbed, the real
weikeypad.py is executed, and every frame it would transmit is compared with an
independent H10304 reference.

    python paritytest.py            # test weikeypad.py in this folder
    python paritytest.py d97cfa7    # also test a git revision, e.g. to compare before/after
"""
import contextlib
import io
import os
import random
import subprocess
import sys
import types

HERE = os.path.dirname(os.path.abspath(__file__))


# ---------- independent reference (integer math, modelled on proxmark3 Pack_H10304) ----------
def ref_frame(data35):
    """data35 = the 35 payload bits (positions 1..35, MSB first). Returns 37-char string."""
    data35 &= (1 << 35) - 1

    def bit(pos):  # pos is the 0-indexed position in the 37-bit frame
        return (data35 >> (35 - pos)) & 1

    even = sum(bit(p) for p in range(1, 19)) & 1          # positions 1..18
    odd = 1 ^ (sum(bit(p) for p in range(18, 36)) & 1)    # positions 18..35
    return "%d%s%d" % (even, format(data35, "035b"), odd)


def ref_valid(frame):
    return len(frame) == 37 and frame == ref_frame(int(frame[1:36], 2))


def ref_h10301(fc, cn):
    s = format(((fc & 0xFF) << 16) | (cn & 0xFFFF), "024b")
    even = s[:12].count("1") & 1
    odd = 1 ^ (s[12:].count("1") & 1)
    return "%d%s%d" % (even, s, odd)


# ---------- stubs for the Pico-only modules ----------
class StopSim(Exception):
    pass


class Clock:
    def __init__(self):
        self.now = 0


class FakePin:
    IN, OUT, PULL_UP, IRQ_RISING, IRQ_FALLING = 0, 1, 2, 4, 8
    registry = {}

    def __init__(self, num, mode=None, pull=None):
        self.num = num
        self.level = 1
        self.handler = None
        FakePin.registry[num] = self

    def irq(self, trigger=None, handler=None):
        self.handler = handler

    def value(self):
        return self.level

    def high(self):
        self.level = 1

    def low(self):
        self.level = 0


class FakeSM:
    script = []          # scripted reader input, shared by all instances
    tx_bits = []         # bits put on the transmit state machine
    clock = None

    def __init__(self, sm_id, prog, freq=None, in_base=None, set_base=None):
        self.gap_start = None

    def active(self, v):
        pass

    def rx_fifo(self):
        while True:
            if not FakeSM.script:
                raise StopSim()
            head = FakeSM.script[0]
            if isinstance(head, int):
                return 1
            if head[0] == "gap":
                if self.gap_start is None:
                    self.gap_start = FakeSM.clock.now
                FakeSM.clock.now += 1
                if FakeSM.clock.now - self.gap_start > head[1]:
                    FakeSM.script.pop(0)
                    self.gap_start = None
                    continue
                return 0
            if head[0] == "tamper":
                FakeSM.script.pop(0)
                pin = FakePin.registry[28]
                pin.level = head[1]
                pin.handler(pin)
                return 0

    def get(self):
        return FakeSM.script.pop(0)

    def put(self, v):
        FakeSM.tx_bits.append("1" if v else "0")


def make_modules(clock, frames):
    machine = types.ModuleType("machine")
    machine.Pin = FakePin
    machine.Timer = object

    rp2 = types.ModuleType("rp2")

    class PIO:
        IN_HIGH = OUT_LOW = OUT_HIGH = 0

    rp2.PIO = PIO
    rp2.asm_pio = lambda **kw: (lambda f: f)
    rp2.StateMachine = FakeSM

    ftime = types.ModuleType("time")

    def ticks_ms():
        clock.now += 1
        return clock.now

    def sleep(s):
        # Transmit() sleeps after each frame, so this is where a frame ends
        clock.now += int(s * 1000)
        if FakeSM.tx_bits:
            frames.append("".join(FakeSM.tx_bits))
            FakeSM.tx_bits.clear()

    ftime.ticks_ms = ticks_ms
    ftime.ticks_diff = lambda a, b: a - b
    ftime.sleep = sleep
    return {"machine": machine, "rp2": rp2, "time": ftime}


def get_source(rev):
    if rev is None:
        with open(os.path.join(HERE, "weikeypad.py"), encoding="utf-8") as f:
            return f.read()
    return subprocess.check_output(["git", "show", "%s:weikeypad.py" % rev], text=True, cwd=HERE)


def load(rev, run_main=False, script=None):
    """Exec weikeypad.py (working tree if rev is None). Returns (namespace, transmitted frames)."""
    clock, frames = Clock(), []
    FakeSM.clock, FakeSM.script, FakeSM.tx_bits = clock, list(script or []), []
    FakePin.registry = {}
    mods = make_modules(clock, frames)
    saved = {k: sys.modules.get(k) for k in mods}
    sys.modules.update(mods)
    ns = {"__name__": "__main__" if run_main else "weikeypad"}
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            try:
                exec(compile(get_source(rev), "weikeypad.py", "exec"), ns)
            except StopSim:
                pass
    finally:
        for k, v in saved.items():
            if v is None:
                del sys.modules[k]
            else:
                sys.modules[k] = v
    return ns, frames


def word(bits):
    # the receive PIO pushes 1 for a one bit and 2 for a zero bit
    return [1 if b == "1" else 2 for b in bits]


def keys(digits):
    """Keypad bursts: 4 bits per key; '#' = 0xB, '*' = 0xA."""
    out = []
    for d in digits:
        v = {"#": 11, "*": 10}.get(d)
        v = int(d) if v is None else v
        out += word(format(v, "04b")) + [("gap", 150)]
    return out


def ranges(sorted_vals):
    out, start, prev = [], None, None
    for v in sorted_vals:
        if start is None:
            start = prev = v
        elif v == prev + 1:
            prev = v
        else:
            out.append((start, prev))
            start = prev = v
    if start is not None:
        out.append((start, prev))
    return out


def unit_checks(rev):
    rng = random.Random(1234)
    ns, _ = load(rev)
    wt = ns["WeigandTranslator"]()
    r = {}
    sink = io.StringIO()

    # A. every keypad PIN 0..999999 through GetAccumulatedBits + CalculateParity
    bad = []
    with contextlib.redirect_stdout(sink):
        for pin in range(1000000):
            wt.accumulatedBits = pin
            if wt.CalculateParity(wt.GetAccumulatedBits()) != ref_frame(pin):
                bad.append(pin)
            if pin % 50000 == 0:
                sink.seek(0)
                sink.truncate(0)
    r["pin_bad"] = bad

    with contextlib.redirect_stdout(io.StringIO()):
        # B. tamper frames
        tam = {}
        for level, val in ((1, 15000911), (0, 15000912)):
            wt.pin_TAMP.level = level
            out = wt.DoTamper()
            tam[val] = (out, out == ref_frame(val))
        r["tamper"] = tam

        # C. valid 37-bit badge frames through CalculateParity (badge-during-PIN path)
        n, changed, example = 200000, 0, None
        for _ in range(n):
            f = ref_frame(rng.getrandbits(35))
            out = wt.CalculateParity(f)
            if out != f:
                changed += 1
                example = example or (f, out)
        r["badge_valid"] = (n, changed, example)

        # Info: single-bit-corrupted 37-bit frames that leave with valid parity
        repaired = 0
        for _ in range(n):
            f = ref_frame(rng.getrandbits(35))
            i = rng.randrange(37)
            c = f[:i] + ("1" if f[i] == "0" else "0") + f[i + 1:]
            if ref_valid(wt.CalculateParity(c)):
                repaired += 1
        r["badge_corrupt"] = (n, repaired)

        # Info: valid 26-bit H10301 frames altered by the 37-bit parity logic
        mangled = 0
        for _ in range(50000):
            f = ref_h10301(rng.getrandbits(8), rng.getrandbits(16))
            if wt.CalculateParity(f) != f:
                mangled += 1
        r["h10301"] = (50000, mangled)
    return r


def scenarios():
    # a valid card the pre-fix code corrupted: position 18 set, leading parity bit 0
    card_p18 = ref_frame((1 << 34) | (1 << 17))
    card_plain = ref_frame((0x1234 << 19) | 0x0FFFF)
    gap = [("gap", 150)]
    return [
        ("PIN 123456 (bit 0x20000 clear)", keys("123456"), [ref_frame(123456)]),
        ("PIN 131072 (bit 0x20000 set)", keys("131072"), [ref_frame(131072)]),
        ("PIN 999999 (bit 0x20000 set)", keys("999999"), [ref_frame(999999)]),
        ("PIN 1234 then #", keys("1234#"), [ref_frame(1234)]),
        ("PIN 99999 then #", keys("99999#"), [ref_frame(99999)]),
        ("lone # (nothing sent)", keys("#"), []),
        ("badge alone (pos 18 set)", word(card_p18) + gap, [card_p18]),
        ("digit, then badge (pos 18 clear)", keys("1") + word(card_plain) + gap, [card_plain]),
        ("digit, then badge (pos 18 set)", keys("1") + word(card_p18) + gap, [card_p18]),
        ("2 digits, 6 s timeout, then PIN 131072",
         keys("12")[:-1] + [("gap", 7000)] + keys("131072"), [ref_frame(131072)]),
        ("tamper set", [("tamper", 0)] + gap, [ref_frame(15000912)]),
        ("tamper restored", [("tamper", 1)] + gap, [ref_frame(15000911)]),
    ]


def main(argv):
    targets = [("weikeypad.py", None)] + [(rev, rev) for rev in argv]
    results = {name: unit_checks(rev) for name, rev in targets}
    width = max(len(name) for name, _ in targets) + 2
    line = "=" * 78

    print(line)
    print("A. keypad PINs 0..999999 -> frame vs independent H10304 reference")
    for name, r in results.items():
        bad = r["pin_bad"]
        print("  %-*s wrong frames: %d" % (width, name, len(bad)))
        if bad:
            print("      ranges: " + ", ".join("%d-%d" % x for x in ranges(bad)))

    print("B. tamper frames (15000911 restored / 15000912 set)")
    for name, r in results.items():
        for val, (out, ok) in r["tamper"].items():
            print("  %-*s %d -> %s  valid=%s" % (width, name, val, out, ok))

    print("C. valid 37-bit badge frames through CalculateParity (badge during PIN entry)")
    for name, r in results.items():
        n, changed, example = r["badge_valid"]
        print("  %-*s altered %d / %d" % (width, name, changed, n))
        if example:
            print("      e.g. in  %s\n           out %s" % example)

    print("Info only (badge during PIN entry, not part of pass/fail):")
    for name, r in results.items():
        n, repaired = r["badge_corrupt"]
        m, mangled = r["h10301"]
        print("  %-*s corrupted 37-bit frames sent with valid parity: %.1f%%; "
              "valid 26-bit frames altered: %.1f%%"
              % (width, name, 100.0 * repaired / n, 100.0 * mangled / m))

    print(line)
    print("D. end-to-end main loop: scripted reader input -> frames transmitted")
    print("  %-42s" % "scenario" + "".join("%-*s" % (width, name) for name, _ in targets))
    fails = {name: 0 for name, _ in targets}
    detail = []
    for label, script, expect in scenarios():
        row = "  %-42s" % label
        for name, rev in targets:
            _, frames = load(rev, run_main=True, script=script)
            ok = frames == expect
            if not ok:
                fails[name] += 1
                detail.append((name, label, expect, frames))
            row += "%-*s" % (width, "ok" if ok else "WRONG")
        print(row)
    for name, label, expect, frames in detail:
        print("    [%s] %s\n       expected %s\n       got      %s" % (name, label, expect, frames))

    print(line)
    status = 0
    for name, _ in targets:
        r = results[name]
        ok = (not r["pin_bad"] and all(v for _, v in r["tamper"].values())
              and r["badge_valid"][1] == 0 and fails[name] == 0)
        print("%-*s %s" % (width, name, "PASS" if ok else "FAIL"))
        status = status or (0 if ok else 1)
    return status


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
