"""Правила выпуска из раздела о нечётком выводе в докладе ВКРБ."""

from itertools import product
from statistics import median
from tempfile import TemporaryFile
import os
import shutil
import time


def measure_copy(candidate, destination):
    """Оценка затрат на запись без замены действующей модели."""
    cpu, elapsed = [], []
    for _ in range(5):
        start, clock = time.process_time(), time.perf_counter()
        with candidate.open("rb") as source, TemporaryFile(dir=destination) as target:
            shutil.copyfileobj(source, target)
            target.flush()
            os.fsync(target.fileno())
        cpu.append(time.process_time() - start)
        elapsed.append(time.perf_counter() - clock)
    return median(cpu), median(elapsed)


def release_decision(candidate, reference, previous, cpu=0., elapsed=0.):
    """previous — до четырёх прошлых сравнений, начиная с последнего."""
    def change(new, old):
        if old == 0:
            return 0. if new == 0 else 1.
        return (new - old) / old

    gain = -change(candidate["overall"]["rmsle"], reference["overall"]["rmsle"])
    growth = max(0., max(
        change(candidate["by_unit"][unit]["rmsle"], scores["rmsle"])
        for unit, scores in reference["by_unit"].items()
    ))
    comparisons = [gain > 0, *previous[:4]]
    g = min(1., max(0., gain / .08))
    s = max(0., 1 - growth / .08)
    v = sum(comparisons) / len(comparisons)
    rules = {}
    for i, (high_g, high_s, high_v) in enumerate(product((False, True), repeat=3), 1):
        q = min(g if high_g else 1-g, s if high_s else 1-s, v if high_v else 1-v)
        if q > 0:
            action = "keep" if not high_s else "release" if high_g and high_v else "review"
            rules[str(i)] = {"q": q, "action": action}
    # У повторной проверки нет немедленного выигрыша, а затраты неотрицательны.
    effect = (gain - growth) / .16
    score = 3 * effect - cpu / 60 - elapsed / 600
    decision = "keep" if "8" not in rules or score <= 0 else "release"
    return {
        "gain": gain, "worst_growth": growth, "g": g, "s": s, "v": v,
        "comparisons": len(comparisons), "rules": rules, "effect": effect,
        "cpu_seconds": cpu, "elapsed_seconds": elapsed, "score": score, "decision": decision,
    }
