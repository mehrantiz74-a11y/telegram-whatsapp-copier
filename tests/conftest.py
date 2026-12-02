import pytest

from app.db import Repository
from app.domain import NormalizedPost, Part


class Clock:
    def __init__(self) -> None:
        self.t = 1_700_000_000.0

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def repo(tmp_path, clock):
    store = Repository(tmp_path / "copier.db", now_fn=clock)
    yield store
    store.close()


def text_post(message_id, ts, channel="101", platform="telegram", kind="text", protected=False, size=None):
    return NormalizedPost(
        platform=platform,
        channel_external_id=channel,
        message_id=str(message_id),
        timestamp=ts,
        protected=protected,
        parts=[
            Part(
                index=0,
                kind=kind,
                text=f"m{message_id}" if kind == "text" else None,
                size=size,
                locator={"platform": platform, "channel_id": channel, "message_id": str(message_id), "part_index": 0},
            )
        ],
    )


def add_pair(repo: Repository, source="101", dest="abc@newsletter"):
    source_id = repo.upsert_channel(
        {
            "platform": "telegram",
            "external_id": source,
            "title": "منبع",
            "role": "source",
            "can_read": True,
        }
    )
    dest_id = repo.upsert_channel(
        {
            "platform": "whatsapp",
            "external_id": dest,
            "title": "مقصد",
            "role": "destination",
            "can_post": True,
            "can_read": True,
        }
    )
    route_id = repo.create_route("مسیر", source_id, dest_id, 0, True)
    return source_id, dest_id, route_id
