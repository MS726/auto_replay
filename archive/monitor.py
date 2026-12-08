from dataclasses import dataclass

@dataclass
class EndConfirmation:
    count: int = 0

    def update(self, observed: dict | None, live_id: int, required: int) -> bool:
        if observed is None:
            self.count = 0
        elif observed["status"] == "OPEN" and observed["liveId"] != live_id:
            return True
        elif observed["status"] == "CLOSE":
            self.count += 1
        else:
            self.count = 0
        return self.count >= required
