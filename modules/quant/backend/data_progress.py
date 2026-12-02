"""Report the active phase and its own units to live Quant runs."""
import time


def data_step(rows, stage, done=None, progress=None):
    """Where a check fetching its data is (`FactorData.prepare`'s report): {stage: prices or facts, done, total, waitingFor}, None once it is ready."""
    if stage == "ready":
        return None
    total = progress["total"] if progress is not None else len(rows)
    count = done if done is not None else sum(1 for row in rows if row.get("result") not in (None, "waiting"))
    if progress and "done" in progress:
        count = progress["done"]
    extra = {key: progress[key] for key in ("step", "nextStep", "providers", "activity") if progress and key in progress}
    return {**extra, "stage": "facts" if stage == "facts" else "prices", "done": count, "total": total, "waitingFor": (progress or {}).get("waitingFor")}


def every_half_second(show):
    """A data report passing its step to `show` at most twice a second (each a save or an event), and always the step that the data is ready."""
    last = {"at": 0.0, "stage": None}

    def report(rows, stage, done=None, progress=None):
        now = time.monotonic()
        phase = (stage, (progress or {}).get("step"))
        complete = progress is not None and progress.get("total", 0) > 0 and done == progress["total"]
        if now - last["at"] < .5 and phase == last["stage"] and stage != "ready" and not complete:
            return
        last.update(at=now, stage=phase)
        show(data_step(rows, stage, done, progress))
    return report
