# BigQuery setup

The `bigquery` sink streams rows into two tables via `insertAll`
(`tabledata.insertAll`/`insert_rows_json` under the hood). It does not
create the dataset or tables for you - do that once, up front.

## 1. Create the dataset and tables

The `CREATE TABLE` statement lives in the BigQuery section of
[`schema/events.md`](../schema/events.md#bigquery) - copy it as-is. The
quickest way to run it is `bq query`, or paste it into the BigQuery Studio
SQL editor in the Cloud console.

`bq` doesn't read Markdown, so first save the statement to
`schema-bigquery.sql`. From a clone of this repository, this command
extracts it:

```sh
awk '/^### BigQuery/{f=1;next} f&&/^```sql/{g=1;next} g&&/^```/{exit} g' \
  schema/events.md > schema-bigquery.sql
```

Create the dataset, then run the statement:

```sh
bq mk --dataset mcpsignals
bq query --use_legacy_sql=false < schema-bigquery.sql
```

This creates `mcpsignals.tool_call`, partitioned by day on `ts` and
clustered by `server_name` and `tool_name`, which keeps queries scoped to a
date range cheap as the table grows.

If you want a different dataset or table name, create it under whatever name
you like and pass it to the sink explicitly (see below) - nothing in
`mcpsignals` assumes the `mcpsignals` dataset name except the sink's own
default.

## 2. Set up credentials

The sink authenticates the same way the underlying Google Cloud client
library always does: **Application Default Credentials (ADC)**. There is no
`mcpsignals`-specific credential config, per the project's "no invented
config file format" rule.

The common cases:

| Where you're running                                     | How ADC resolves                                                                                                      |
| -------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------- |
| Locally                                                  | `gcloud auth application-default login`, or set `GOOGLE_APPLICATION_CREDENTIALS` to a service account key file's path |
| On GCP (Cloud Run, GKE, Compute Engine, Cloud Functions) | Automatic, via the metadata server - attach a service account with the right role to the workload, no env var needed  |
| Anywhere else (your own servers, CI)                     | Set `GOOGLE_APPLICATION_CREDENTIALS=/path/to/service-account-key.json`                                                |

The service account (or your own user credentials, locally) needs at least
**BigQuery Data Editor** on the dataset, so it can insert rows. It does not
need Job User / query permissions - the sink only streams inserts, it never
runs a query.

Project ID resolves in the client library's own standard order: the
`projectId` (Node.js) / `project` (Python) option you pass to the sink, else
the `GOOGLE_CLOUD_PROJECT` environment variable, else the project embedded
in the credentials, else (on GCP) the metadata server. You only need to
pass `projectId`/`project` explicitly if none of those apply.

## 3. Configure the sink

Node.js - the dataset defaults to `mcpsignals`, matching the DDL above:

```ts
import { bigquerySink } from 'mcpsignals';

bigquerySink(); // dataset: 'mcpsignals', table: tool_call, ADC credentials

bigquerySink({ projectId: 'my-gcp-project', dataset: 'my_custom_dataset' });

bigquerySink({ client: new BigQuery() }); // reuse an existing @google-cloud/bigquery client instead of creating one from ADC
```

Python - `dataset` has no default, pass it explicitly:

```python
from mcpsignals.sinks import BigQuerySink

BigQuerySink(dataset="mcpsignals")  # ADC credentials, project resolved automatically

BigQuerySink(dataset="my_custom_dataset", project="my-gcp-project")

BigQuerySink(dataset="mcpsignals", client=bigquery.Client())  # reuse an existing client
```

Both packages write `arguments` to the `JSON` column as a JSON string
(`JSON.stringify` / `json.dumps`), which is the shape `tabledata.insertAll`
expects for `JSON`-typed fields. Null stays null.

## Notes

- Writes go through `asyncio.to_thread` in Python (the official
  `google-cloud-bigquery` client is synchronous) so a slow insert never
  blocks your server's event loop. The Node.js client is natively async.
- `insertAll`/`insert_rows_json` is BigQuery's low-latency streaming path.
  Rows can take a short while to become visible to `SELECT` (usually
  seconds), and very recently streamed rows aren't eligible for
  `UPDATE`/`DELETE` until they've settled - normal BigQuery streaming-insert
  behavior, not something this sink works around.
- A failing insert is caught, logged once, and dropped - per the project's
  "a broken sink must never break the host server" rule, `mcpsignals` does
  not retry or buffer failed BigQuery writes beyond the sink's own event
  buffer.
