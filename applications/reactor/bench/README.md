# Local reactor comparison

Run the [Million Users Challenge](https://github.com/arjaythedev/million-users-challenge)
and [Multicore Server Challenge](https://github.com/arjaythedev/multicore-server-challenge)
drivers against the same Linux reactor binary with one and four workers.

## Prepare a disposable cluster

Use a fresh, **loopback-only** PostgreSQL 18 instance on a dedicated port.
The upstream seed scripts replace databases. Never run them on a shared cluster.
Install Go 1.27 or newer, Git, Bash, Node.js 18 or newer, psql, Python 3.10 or
newer, curl, jq and OpenSSL. Set up two local Git checkouts at these revisions.

| Environment variable | Repository | Commit |
| --- | --- | --- |
| FEED | million-users-challenge | `b1f40be2833b550813f8a382715fbbcc86c2ed34` |
| CONDUIT | multicore-server-challenge | `6145e7291a3625c184a58b63b86ed9d1f7304700` |

Set the paths above and supply the local postgres account password through
libpq if needed. The service uses the challenges' public test accounts on
disposable clones. Run this setup once, with the upstream seed defaults.

```sh
export PGHOST=127.0.0.1 PGPORT=55486 PGUSER=postgres
unset JWT_SECRET SEED_DB
bash "$FEED/seed/make-seed.sh"
bash "$CONDUIT/seed/make-seed.sh" --dev
psql -X -v ON_ERROR_STOP=1 -d feed_seed <<'SQL'
CREATE ROLE feed LOGIN PASSWORD 'feed';
GRANT SELECT ON users, posts, likes TO feed;
GRANT INSERT ON posts, likes TO feed;
GRANT USAGE ON SEQUENCE posts_id_seq TO feed;
SQL
```

Check that both seed scripts confirm their content fingerprints. The
Conduit seed script grants its own role. Leave seed databases disconnected
so PostgreSQL can clone them. To use 500,000 Conduit articles instead of
10,000, run its seed script without `--dev` and pass `--full-seed` below.

## Run

From this directory, set SERVER to the built executable and RESULTS to a
new directory path with an existing parent.

```sh
python3 compare.py --server "$SERVER" --feed "$FEED" --conduit "$CONDUIT" --output "$RESULTS"
```

Add `--check-only` for conformance alone. The driver validates both ports
and requires all 42 feed checks and 197 Conduit steps with **each** worker
count before any load starts. Every check and measurement uses a new
server and a uniquely named database clone. The driver stops that server
and removes its clone on exit. Server logs, conformance logs, executable
digest and upstream revisions remain in the output directory.

## Interpret results

Compare `summary.json` entries within the same application. Each run uses
64 simulated users, two seconds of ramp, eight seconds of load and 0.1×
think time. Feed uses both ports and requests gzip. Its generator includes
the ramp in reported throughput and latency. Conduit uses one port, a
separate two-second tail and the upstream histogram merger. Both retain
their original JSON reports. A failed upstream verdict makes the command
fail. Check the Conduit load-generator limit flag before interpreting a run.

This short smoke test shares one host across PostgreSQL, the server and
the client. Random request mixes, short measurement windows and database
cache warmth affect the results. It establishes local behavior only.
Official capacity measurements require the full upstream datasets, hardware
layout, request timing and five-minute holds.

Use `--users N` and `--seconds S` to change the number of simulated users
and measurement window. The settings are recorded in `manifest.json`.
Keep these settings and the seed size fixed across comparisons.

Add `--idle-connections 10000` to hold 10,000 HTTP connections across
both feed ports for 45 seconds. Each connection must complete a database
health check before and after the pause on the same socket. This optional
probe runs after conformance and before the timed trials. It requires a
file descriptor limit above the requested count for both client and server.
The result goes in `idle.json`.
