import threading

from app.domain import PRIORITY_BACKFILL, PRIORITY_LIVE, Part, NormalizedPost, backfill_note, plan_failure
from tests.conftest import add_pair, text_post


def test_dedup_and_history_not_silent(repo):
    _s, _d, route_id = add_pair(repo)
    post = text_post(5, 10)
    first = repo.ingest(post, priority=PRIORITY_LIVE, limit_bytes=10_000, origin="live")
    second = repo.ingest(post, priority=PRIORITY_LIVE, limit_bytes=10_000, origin="live")
    assert first["enqueued"] == 1
    assert second["duplicates"] == 1
    assert repo.queue_counts()["queued"] == 1
    doc = text_post(6, 11, kind="document")
    repo.ingest(doc, priority=PRIORITY_LIVE, limit_bytes=10_000, origin="live")
    history = repo.list_history(status="unsupported")
    assert history and "PDF" in history[0]["error"]
    assert repo.claim_next()["source_message_id"] == "5"


def test_album_order_and_unsupported_does_not_block(repo):
    _s, _d, route_id = add_pair(repo)
    post = NormalizedPost(
        platform="telegram",
        channel_external_id="101",
        message_id="9",
        timestamp=1,
        group_id="g",
        parts=[
            Part(index=0, kind="image"),
            Part(index=1, kind="document"),
            Part(index=2, kind="image"),
        ],
    )
    repo.ingest(post, priority=PRIORITY_LIVE, limit_bytes=10_000, origin="live")
    first = repo.claim_next()
    assert first["part_index"] == 0
    repo.mark_sent(first["id"], "dest-1")
    second = repo.claim_next()
    assert second["part_index"] == 2
    assert any(row["status"] == "unsupported" for row in repo.list_history())


def test_backfill_oldest_and_live_priority(repo, clock):
    add_pair(repo)
    for mid in (1, 2, 3):
        repo.ingest(text_post(mid, mid), priority=PRIORITY_BACKFILL, limit_bytes=1000, origin="backfill")
    repo.ingest(text_post(9, 9), priority=PRIORITY_LIVE, limit_bytes=1000, origin="live")
    claimed = []
    for _ in range(4):
        job = repo.claim_next()
        claimed.append(job["source_message_id"])
        repo.mark_sent(job["id"], "wa-" + job["source_message_id"])
    assert claimed == ["9", "1", "2", "3"]
    assert backfill_note(7, 20, "whatsapp").startswith("از 20")


def test_retry_blocks_same_route_not_the_other(repo, clock):
    add_pair(repo, source="101", dest="a@newsletter")
    add_pair(repo, source="202", dest="b@newsletter")
    repo.ingest(text_post(1, 1, channel="101"), priority=PRIORITY_LIVE, limit_bytes=1000, origin="live")
    repo.ingest(text_post(2, 2, channel="101"), priority=PRIORITY_LIVE, limit_bytes=1000, origin="live")
    repo.ingest(text_post(3, 3, channel="202"), priority=PRIORITY_LIVE, limit_bytes=1000, origin="live")
    head = repo.claim_next()
    assert head["source_message_id"] == "1"
    status = repo.mark_failed(
        head["id"],
        "network down",
        permanent=False,
        permanent_status="rejected",
        max_retries=3,
        base=10,
        maximum=100,
        retry_after=None,
    )
    assert status == "retry"
    other = repo.claim_next()
    assert other["source_message_id"] == "3"
    assert repo.claim_next() is None
    clock.advance(30)
    again = repo.claim_next()
    assert again["source_message_id"] == "1"


def test_retries_exhausted_then_next_job(repo, clock):
    add_pair(repo)
    repo.ingest(text_post(1, 1), priority=PRIORITY_LIVE, limit_bytes=1000, origin="live")
    repo.ingest(text_post(2, 2), priority=PRIORITY_LIVE, limit_bytes=1000, origin="live")
    job = repo.claim_next()
    final = None
    for _ in range(5):
        final = repo.mark_failed(
            job["id"],
            "still failing",
            permanent=False,
            permanent_status="rejected",
            max_retries=5,
            base=1,
            maximum=10,
        )
        if final == "dead":
            break
        clock.advance(10_000)
        job = repo.claim_next()
        assert job is not None
    assert final == "dead"
    nxt = repo.claim_next()
    assert nxt["source_message_id"] == "2"
    assert repo.list_history(status="error")


def test_protected_is_explicit(repo):
    add_pair(repo)
    repo.ingest(text_post(4, 4, protected=True), priority=PRIORITY_LIVE, limit_bytes=1000, origin="live")
    assert repo.claim_next() is None
    rows = repo.list_history(status="rejected")
    assert rows and "noforwards" in rows[0]["error"]


def test_restart_recovers_sending_without_losing_queue(repo, tmp_path, clock):
    add_pair(repo)
    repo.ingest(text_post(1, 1), priority=PRIORITY_LIVE, limit_bytes=1000, origin="live")
    repo.ingest(text_post(2, 2), priority=PRIORITY_LIVE, limit_bytes=1000, origin="live")
    job = repo.claim_next()
    assert job["status"] == "sending"
    path = repo.path
    repo.close()
    revived = __import__("app.db", fromlist=["Repository"]).Repository(path, now_fn=clock)
    assert revived.reset_sending() == 1
    ids = []
    while True:
        nxt = revived.claim_next()
        if nxt is None:
            break
        ids.append(nxt["source_message_id"])
        revived.mark_sent(nxt["id"], "ok-" + nxt["source_message_id"])
    assert ids == ["1", "2"]
    revived.close()


def test_disabled_route_is_skipped(repo):
    _s, _d, route_id = add_pair(repo)
    repo.ingest(text_post(1, 1), priority=PRIORITY_LIVE, limit_bytes=1000, origin="live")
    repo.set_route_enabled(route_id, False)
    assert repo.claim_next() is None
    repo.set_route_enabled(route_id, True)
    assert repo.claim_next()["route_id"] == route_id


def test_round_robin_two_routes(repo):
    add_pair(repo, "101", "a@newsletter")
    add_pair(repo, "202", "b@newsletter")
    repo.ingest(text_post(1, 1, "101"), priority=PRIORITY_LIVE, limit_bytes=1000, origin="live")
    repo.ingest(text_post(2, 2, "101"), priority=PRIORITY_LIVE, limit_bytes=1000, origin="live")
    repo.ingest(text_post(3, 3, "202"), priority=PRIORITY_LIVE, limit_bytes=1000, origin="live")
    repo.ingest(text_post(4, 4, "202"), priority=PRIORITY_LIVE, limit_bytes=1000, origin="live")
    order = []
    for _ in range(4):
        job = repo.claim_next()
        order.append(job["source_message_id"])
        repo.mark_sent(job["id"], "d" + job["source_message_id"])
    assert order == ["1", "3", "2", "4"]


def test_claim_is_exclusive_across_threads(repo):
    for index in range(20):
        add_pair(repo, source=str(1000 + index), dest=f"{index}@newsletter")
        repo.ingest(
            text_post(index, index, channel=str(1000 + index)),
            priority=PRIORITY_LIVE,
            limit_bytes=1000,
            origin="live",
        )
    found = []
    lock = threading.Lock()

    def worker():
        while True:
            job = repo.claim_next()
            if job is None:
                return
            with lock:
                found.append(job["id"])

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(found) == 20
    assert len(set(found)) == 20


def test_oversized_media_is_rejected(repo):
    add_pair(repo)
    repo.ingest(text_post(1, 1, kind="image", size=5000), priority=PRIORITY_LIVE, limit_bytes=1000, origin="live")
    assert repo.claim_next() is None
    assert "media_too_large" in repo.list_history()[0]["error"]


def test_plan_failure_respects_flood_wait():
    status, when = plan_failure(1, 5, permanent=False, permanent_status="rejected", now=100, base=5, maximum=30, retry_after=40)
    assert status == "retry"
    assert when >= 140


def test_same_source_two_routes_are_isolated_on_failure(repo, clock):
    source = repo.upsert_channel({"platform": "telegram", "external_id": "101", "role": "source", "can_read": True, "title": "s"})
    dest_a = repo.upsert_channel({"platform": "whatsapp", "external_id": "a@newsletter", "role": "destination", "can_post": True, "title": "a"})
    dest_b = repo.upsert_channel({"platform": "whatsapp", "external_id": "b@newsletter", "role": "destination", "can_post": True, "title": "b"})
    repo.create_route("a", source, dest_a, 0, True)
    repo.create_route("b", source, dest_b, 0, True)
    stats = repo.ingest(text_post(7, 7), priority=PRIORITY_LIVE, limit_bytes=1000, origin="live")
    assert stats["enqueued"] == 2
    first = repo.claim_next()
    repo.mark_failed(first["id"], "boom", permanent=True, permanent_status="rejected", max_retries=3, base=1, maximum=10)
    second = repo.claim_next()
    assert second is not None
    assert second["route_id"] != first["route_id"]
    repo.mark_sent(second["id"], "ok")
    assert repo.list_history(route_id=second["route_id"])[0]["status"] == "sent"
