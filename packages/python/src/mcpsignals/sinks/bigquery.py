"""BigQuery sink. Requires the `bigquery` extra (google-cloud-bigquery).
Credentials come from Application Default Credentials, same as the client
library's own defaults - never an invented config file. The client library
is synchronous, so writes run in a thread via asyncio.to_thread and never
block the event loop.

Rows go through `insert_rows_json` (`tabledata.insertAll`), which applies no
type conversion. A `JSON` column expects a JSON string on that path, so
`arguments` is encoded with `json.dumps` before insert - the same thing the
client library's own `insert_rows` does for JSON fields (`_helpers._json_to_json`).

Every row carries an insert id that is the same when the same event is sent
again. EventBuffer repeats a write that was cut off by shutdown, but the insert
runs on in its thread and usually succeeds. BigQuery drops the repeated rows on
a best-effort basis.
"""

import asyncio
import dataclasses
import hashlib
import json

from mcpsignals.events import ToolCallEvent


class BigQuerySink:
    def __init__(self, dataset: str, project: str | None = None, client=None):
        self._dataset = dataset
        self._project = project
        self._client = client

    def _get_client(self):
        if self._client is None:
            from google.cloud import bigquery  # local import: don't require the SDK unless used

            self._client = bigquery.Client(project=self._project)
        return self._client

    def _row(self, event) -> dict:
        row = dataclasses.asdict(event)
        row.pop("event_type", None)
        row["ts"] = event.ts.isoformat() if event.ts else None
        row["arguments"] = json.dumps(row["arguments"]) if row["arguments"] is not None else None
        return row

    def _insert_id(self, event, row: dict) -> str:
        # id() keeps two equal events apart. It is stable here: the buffer
        # holds the event object until the sink is done with it.
        content = json.dumps([id(event), row], default=str)
        return hashlib.sha256(content.encode()).hexdigest()

    def _insert_sync(self, table: str, rows: list[dict], row_ids: list[str]) -> None:
        client = self._get_client()
        table_ref = f"{self._dataset}.{table}"
        errors = client.insert_rows_json(table_ref, rows, row_ids=row_ids)
        if errors:
            raise RuntimeError(f"bigquery insert errors for {table_ref}: {errors}")

    async def write(self, events: list[ToolCallEvent]) -> None:
        tool_calls = [e for e in events if isinstance(e, ToolCallEvent)]

        if tool_calls:
            rows = [self._row(e) for e in tool_calls]
            row_ids = [self._insert_id(e, row) for e, row in zip(tool_calls, rows, strict=True)]
            await asyncio.to_thread(self._insert_sync, "tool_call", rows, row_ids)
