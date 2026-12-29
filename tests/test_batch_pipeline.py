"""Offline regression for the historical ~200 listing boundary.

Exercises the real CLI generation, pricing, validation and CSV serialization,
not the HTTP/job transport or live supplier pagination. No credentials needed.
"""
import csv
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import threading
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parents[1]


def ids(count):
    return [str(990000000000 + n) for n in range(count)]


def item(item_id):
    return {
        "legacyItemId": item_id,
        "title": f"Replacement Front Fender Panel Test {item_id}",
        "categoryId": "33644",
        "price": {"value": "10.00", "currency": "USD"},
        "conditionId": "1000",
        "image": {"imageUrl": "https://example.invalid/fixture.png"},
        "localizedAspects": [
            {"name": "Brand", "value": "Example"},
            {"name": "MPN", "value": f"TEST-{item_id}"},
        ],
    }


def run_fixture(mode, count, directory):
    """Child process: isolate CLI global configuration and in-memory dedupe."""
    sys.path.insert(0, str(ROOT / "core"))
    directory = Path(directory)
    settings = {
        "pricing": {"strategy": "multiplier", "multiplier": 2.0},
        "output": {"dir_uploads": str(directory / "uploads"),
                   "dir_tracking": str(directory / "tracking")},
        "google_sheets": {"enabled": False},
    }
    config_path = directory / "config.json"
    config_path.write_text(json.dumps(settings), encoding="utf-8")
    sys.argv = ["main.py", "--config", str(config_path), "--location", "Miami,FL",
                "--postal", "33101", "--max-items", str(count), "--events",
                "--account-id", "fixture-store"]
    if mode == "ids":
        sys.argv += ["--item-ids", ",".join(ids(count))]
    else:
        sys.argv += ["--keyword", "fender", "--seller", "synthetic-supplier"]
    # Prevent local dotenv files from injecting live credentials; block network
    # as an independent guard before importing generation modules.
    with patch("dotenv.load_dotenv", return_value=False), patch(
        "socket.socket.connect", side_effect=AssertionError("Unexpected network")
    ), patch("requests.sessions.Session.request",
             side_effect=AssertionError("Unexpected HTTP")):
        pipeline = runpy.run_path(str(ROOT / "core" / "main.py"), run_name="fixture_pipeline")
        import ai_writer
        import dedupe
        import search

        fetched = []
        lock = threading.Lock()

        def fetch_item(item_id):
            with lock:
                fetched.append(item_id)
            return item(item_id)

        with patch.object(dedupe, "_configured", False), patch.object(
            ai_writer, "generate_listing_copy", return_value=None
        ), patch.object(search, "search_items", return_value=[item(i) for i in ids(count)]) as find, patch.object(
            search, "fetch_detail", new=fetch_item
        ):
            pipeline["main"]()
            assert sorted(fetched) == ids(count)
            assert find.call_count == (0 if mode == "ids" else 1)


@pytest.mark.parametrize("mode", ["ids", "search"])
@pytest.mark.parametrize("count", [25, 200, 201, 500])
def test_batch_pipeline(mode, count, tmp_path):
    env = {k: v for k, v in os.environ.items() if k in {
        "PATH", "SYSTEMROOT", "WINDIR", "PYTHONPATH", "LANG", "LC_ALL",
    }}
    env.update({"HOME": str(tmp_path), "PYTHONIOENCODING": "utf-8"})
    proc = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), mode, str(count), str(tmp_path)],
        cwd=tmp_path, env=env, capture_output=True, text=True, encoding="utf-8", timeout=60,
    )
    assert proc.returncode == 0, proc.stderr[-4000:]
    result = json.loads(proc.stdout.strip().splitlines()[-1])
    assert result["status"] == "success", result
    assert result["rows"] == count
    listings = result["listings"]
    assert [listing["item_id"] for listing in listings] == ids(count)
    assert len({listing["sku"] for listing in listings}) == count
    assert all(listing["price"] == 20.0 and listing["source_price"] == 10.0
               for listing in listings)
    assert result["validation"]["critical_count"] == 0, result["validation"]
    for path_key in ("ebay_csv", "tracking_csv"):
        path = Path(result[path_key])
        assert path.is_relative_to(tmp_path)
        with path.open(encoding="utf-8-sig", newline="") as stream:
            rows = list(csv.reader(stream))
        assert len(rows) == count + 1
        if path_key == "ebay_csv":
            sku_index = rows[0].index("CustomLabel")
            assert [row[sku_index] for row in rows[1:]] == [listing["sku"] for listing in listings]
    events = [json.loads(line[len("@@EVT@@"):]) for line in proc.stderr.splitlines()
              if line.startswith("@@EVT@@")]
    assert [event["item_id"] for event in events
            if event["type"] == "item" and event["status"] == "built"] == ids(count)
    assert events[-1] == {"type": "complete", "status": "success"}


if __name__ == "__main__":
    run_fixture(sys.argv[1], int(sys.argv[2]), sys.argv[3])
