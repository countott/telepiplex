"""In-process operation views. Durable recovery data belongs in the job store."""

_FINISHED = frozenset({
    "completed", "cancelled", "failed", "rolled_back", "partially_rolled_back",
    "interrupted",
})


class OperationCache(dict):
    """Trim old finished records when admitting work on the Feature event loop.

    Records change in place. Recheck their current state before eviction and
    leave running work, unresolved handoffs and live task handles untouched.
    """

    def __init__(self, *, limit=128, on_evict=None):
        super().__init__()
        self.limit = max(1, int(limit))
        self.on_evict = on_evict

    def __setitem__(self, key, record):
        super().__setitem__(key, record)
        if len(self) <= self.limit:
            return
        finished = []
        for operation_id, item in self.items():
            state = item.get("state")
            if state not in _FINISHED and not (
                state == "handed_off" and item.get("handoff_completed") is True
            ):
                continue
            task = item.get("task")
            if task is not None and callable(getattr(task, "done", None)) and not task.done():
                continue
            finished.append(operation_id)
        for operation_id in finished[:-self.limit]:
            removed = self.pop(operation_id)
            if self.on_evict is not None:
                self.on_evict(operation_id, removed)
