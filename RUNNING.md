# How to run the Mini-CDN lab

This guide explains, step by step, how to start the lab on our Fedora laptop, check that it works, run traffic through it, and switch it off. Every command is run from the project folder:

```bash
cd ~/Desktop/CN-Project
```

Most commands need `sudo`, because they create virtual networks. Type your password when asked.

## What the lab is

One laptop pretends to be a small network of 10 machines:

- **3 clients** (C1, C2, C3) that ask for files
- **2 routers** (R1, R2) that carry all traffic between clients and servers
- **3 edge caches** (E1, E2, E3) that keep copies of popular files
- **1 origin server** that has every file
- **1 DNS server** that tells each client which edge to use

The servers run in Docker containers. The routers and the cables between machines are Linux network namespaces, created by `scripts/lab.py`.

## One-time setup

You only do this once on a new machine.

**1. Install the tools.**

```bash
sudo dnf config-manager addrepo --from-repofile=https://download.docker.com/linux/fedora/docker-ce.repo
sudo dnf install -y docker-ce docker-ce-cli containerd.io docker-compose-plugin iperf3
sudo dnf install -y iproute iputils traceroute tcpdump wireshark-cli bind-utils curl bc python3
sudo systemctl enable --now docker
```

Check that Docker works:

```bash
sudo docker run --rm hello-world
```

**2. Check the laptop has everything the lab needs.**

```bash
sudo python3 scripts/lab.py doctor --output results/phase1-doctor.json
sudo python3 scripts/lab.py probe  --output results/phase1-probe.json
```

Both should finish without errors. The results are saved in the `results/` folder.

**3. Create the test files.** This makes 1,000 files of 64 KiB each in `data/objects/`, plus the request lists the clients will replay.

```bash
python3 -m src.workload.catalogue generate --seed 42 --output-dir data
for seed in 42 137 2026; do
  for skew in 0.6 0.8 1.0; do
    python3 -m src.workload.scheduler generate --seed $seed --skew $skew --output data/schedules
  done
done
```

The same seed always produces exactly the same files and the same request list.

## Every time: start the lab

```bash
sudo bash scripts/reset_lab.sh
```

This one command:

1. stops anything left over from last time,
2. starts all the containers with **empty caches**,
3. builds the routers and virtual cables,
4. starts the DNS server.

It ends with `Lab ready` when everything is up. Run it again whenever you want a fresh start, for example before a demo or before a new experiment.

## Check that everything works

```bash
sudo bash scripts/smoke_check.sh
```

This takes about 30 seconds and runs 45 checks. It ends with `Result: 45 passed, 0 failed`. It tests:

- all containers are running and the network is built
- a client can reach the origin through both routers
- the first request for a file is a **MISS** (the edge fetches it from the origin) and the second is a **HIT** (the edge answers by itself)
- files arrive unchanged (their SHA-256 hashes match)
- an expired file is re-checked with the origin, which answers **304 Not Modified**
- each client gets its own edge from DNS: C1 → E1, C2 → E2, C3 → E3
- when E1 is unplugged, C1 is sent to E2 within a few seconds, and back to E1 when it is plugged in again
- when all edges are down, DNS answers **SERVFAIL**

A copy of the output is saved as `results/smoke-<time>.txt`.

## Run traffic through the lab

Each run sends 10,000 requests: C1, C2 and C3 each replay their share at the same time.

**Straight to the origin (no CDN):**

```bash
sudo bash scripts/run_workload.sh direct data/schedules/s42-0.8.json
```

**Through the CDN:**

```bash
sudo bash scripts/run_workload.sh cdn data/schedules/s42-0.8.json
```

Run `reset_lab.sh` before a CDN run if you want the caches to start empty.

The file name says which request list to use: `s42-0.8` means seed 42 and popularity skew 0.8. There are 9 lists: seeds 42, 137 and 2026, each with skews 0.6, 0.8 and 1.0.

To try a quick run with fewer requests, add a number at the end. This sends the first 200 requests of each client:

```bash
sudo bash scripts/run_workload.sh cdn data/schedules/s42-0.8.json 200
```

### Reading the results

At the end, the script prints a summary and saves everything in `results/workload/<run name>/`:

| File | What it holds |
|---|---|
| `c1.jsonl`, `c2.jsonl`, `c3.jsonl` | One line per request: object, edge, HIT/MISS, timings, errors |
| `summary.json` | Totals for the run and for each client |
| `origin-requests.txt` | How many requests reached the origin |

The most useful numbers in `summary.json`:

| Field | Meaning |
|---|---|
| `attempts` / `succeeded` / `failed` | Requests sent, delivered, and lost. Failures are never hidden or retried. |
| `hash_mismatches` | Files that arrived damaged. Should be 0. |
| `hit_ratio` | Share of requests the edges answered without the origin. |
| `p50_ms` / `p95_ms` | Typical and slow-end response time in milliseconds. |
| `errors` | What went wrong, grouped by type. |

To summarize a saved run again later:

```bash
python3 -m src.workload.scheduler summarize results/workload/<run name>/c?.jsonl
```

**Example (27 Nov 2026, seed 42, skew 0.8, empty caches, no added delay):** the direct run sent all 10,000 requests to the origin. The CDN run answered 76.5% from the edges, so only 2,349 requests reached the origin.

Response times are below 1 ms here, because no network delay was added. Experiments add delay; see the next section.

## Run experiments (Phase 5 and 6)

`scripts/experiment.py` runs one complete, recorded experiment. It does every step itself, so you don't need `reset_lab.sh` first:

1. rebuilds the lab with **empty caches** of the size you ask for,
2. adds the network delay on R2 and checks it with `ping`,
3. starts DNS with an event log,
4. replays the request list from C1, C2 and C3,
5. in failure runs, unplugs E1 after 5,000 requests have finished, then plugs it back in at the end,
6. collects every log and checks that nothing is missing.

```bash
sudo python3 scripts/experiment.py run --mode direct --skew 0.8 --seed 42 --profile N1
sudo python3 scripts/experiment.py run --mode cdn    --skew 0.8 --seed 42 --capacity 20 --profile N1
sudo python3 scripts/experiment.py run --mode fail   --skew 0.8 --seed 42 --capacity 20 --profile N1
```

| Option | Meaning |
|---|---|
| `--mode` | `direct` (clients go to the origin), `cdn` (clients use DNS and the edges), `fail` (cdn, plus E1 is unplugged halfway) |
| `--capacity` | Edge cache size: `5`, `20` or `50` percent of the 1,000 files (not used in direct mode) |
| `--profile` | Network delay: `N1` (small), `N2`, `N3` (large) or `none` |
| `--limit 200` | Send only the first 200 requests per client, for a quick test |
| `--capture` | Also save packet traces in `captures/<run name>/` |
| `--replace` | Run again even if the run already exists. The old results are moved to `results/runs/_superseded/`, not deleted |

The run ends with one line saying `VALID` or `INVALID`, the hit ratio, the origin requests and response times. Failure runs add a second line with the failover timings.

**The delay profiles** add this much delay in *each direction* on R2's link to each server (the round trip gets twice as much):

| Profile | E1 | E2 | E3 | Origin |
|---|---|---|---|---|
| N1 | 1 ms | 3 ms | 5 ms | 10 ms |
| N2 | 5 ms | 10 ms | 20 ms | 50 ms |
| N3 | 10 ms | 20 ms | 40 ms | 100 ms |

DNS traffic is never delayed. To add or remove delay by hand, use `sudo python3 scripts/lab.py shape N2` (or `none`); `shape show` prints what is set.

### What a run saves

Everything goes to `results/runs/<run name>/`. Run names look like `cdn-z0.8-s42-c20-N1`: mode, skew, seed, cache size, delay profile.

| File | What it holds |
|---|---|
| `validation.json` | `valid: true/false`, and the reasons if not. Check this first. |
| `summary.json` | Totals, per-client figures, origin requests and bytes, cache occupancy, failover timings |
| `metadata.json` | Settings, software versions, file hashes, measured ping times |
| `c1.jsonl` … `c3.jsonl` | One line per request |
| `dns-events.jsonl` | Every DNS answer and health check, with times |
| `occupancy.jsonl` | How many files each edge cache held, every 2 seconds |
| `origin-access.jsonl`, `e1-access.jsonl` … | The servers' own logs |
| `routes.txt`, `shaping-before.txt`, `shaping-after.txt` | Network setup before and after the run |
| `failure-trigger.json` | Failure runs only: when E1 was unplugged, and after how many requests |

**Cache sizes are approximate during a run.** nginx only clears out old files every 10 seconds. Between clean-ups a "5%" cache can hold two or three times its 50 files. `summary.json` shows the real average and peak (`occupancy`), so report those next to the nominal size.

To re-check a saved run without the lab (no `sudo` needed):

```bash
python3 scripts/experiment.py check results/runs/<run name>
```

### The full 117-run matrix

```bash
python3 scripts/experiment.py matrix --list          # every run and whether it is done
sudo python3 scripts/experiment.py matrix            # run everything not yet valid
sudo python3 scripts/experiment.py matrix --max-runs 5   # or a few at a time
```

The order is shuffled (always the same way) so slow and fast runs are mixed. You can stop it with Ctrl+C at any time; the next `matrix` call skips the runs that are already valid. Each repetition uses a different seed: 42, 137 and 2026.

## Analyse the results (Phase 6)

After the runs, one command turns them into tables and charts. It doesn't need `sudo` or the lab, and takes about 20 seconds:

```bash
python3 scripts/analyze.py
```

It writes to `results/analysis/`:

| File | What it holds |
|---|---|
| `report.md` | All the result tables, ready to copy into the report: hit ratio, origin offload, response times, cache occupancy, DNS correctness, failover timings |
| `runs.csv` | One row per run, every metric. Open it in a spreadsheet. |
| `aggregate.csv` | One row per setting: the mean and spread over the three seeds |
| `plots/*.png` | Charts: hit ratio, response time, cache occupancy, failover |

If a run is missing or invalid, it says so at the end and in `report.md`.

**Check results against packet captures.** Runs made with `--capture` can be compared with their own logs (needs `tshark`, from `wireshark-cli`):

```bash
python3 scripts/analyze.py crosscheck
```

For each captured run it counts the HIT and MISS headers, the origin requests and the DNS answers on the wire, and prints `"agree": true` when they match the logs.

## Packet evidence for the report

`scripts/evidence.py` makes the small `.pcapng` files in `evidence/`, one per protocol exchange, and writes `evidence/README.md` with the frames to look at.

```bash
python3 scripts/evidence.py extract        # DNS routing and MISS -> HIT, cut from a saved capture (no sudo)
sudo bash scripts/reset_lab.sh             # the lab must be running for the next step
sudo python3 scripts/evidence.py live      # optional: records the ETag revalidation (If-None-Match -> 304), about 10 s
```

`extract` needs the captured run `cdn-z0.8-s42-c20-N2` (made with `--capture`). In Wireshark, turn off *Edit > Preferences > Protocols > TCP > Allow subdissector to reassemble TCP streams* to see the headers of every response, because experiment captures keep only 512 bytes per packet.

## Handy commands for a demo

**Live dashboard (optional).** Install once with `sudo dnf install -y python3-fastapi python3-uvicorn`, then run `sudo python3 -m src.dashboard.app` and open http://127.0.0.1:8026 in your normal browser. It only reads the lab's logs and shows health, DNS answers, HIT/MISS counts and every request live. Stop it with Ctrl+C.

For the full live demo, run `sudo bash scripts/demo.sh`. It walks through every step below and more, and waits for Enter between steps. The runbook with talking points and Q&A notes is [docs/DEMO.md](docs/DEMO.md).

Run any command "inside" a machine by putting `sudo ip netns exec mcdn26-<name>` in front of it. The names are `c1`, `c2`, `c3`, `r1`, `r2`, `e1`, `e2`, `e3`, `origin` and `dns`.

**Ask DNS which edge C1 should use:**

```bash
sudo ip netns exec mcdn26-c1 dig @10.26.40.53 cdn.lab.test A
```

**See a MISS, then a HIT.** Pick a file you have not asked for since the last reset:

```bash
sudo ip netns exec mcdn26-c1 curl -sI http://10.26.110.10/objects/obj-0500 | grep -i x-cache
sudo ip netns exec mcdn26-c1 curl -sI http://10.26.110.10/objects/obj-0500 | grep -i x-cache
```

**Show the route from C1 to the origin through both routers:**

```bash
sudo ip netns exec mcdn26-c1 traceroute -n -I 10.26.40.10
```

It should show 3 hops: `10.26.10.1` (R1), `10.26.254.2` (R2), then `10.26.40.10` (the origin).

**Unplug E1 and plug it back in:**

```bash
sudo ip netns exec mcdn26-fabric ip link set pe1 down    # unplug
sudo ip netns exec mcdn26-fabric ip link set pe1 up      # plug back in
```

After unplugging, run the `dig` command again. Within about 5 seconds C1 gets E2 (`10.26.120.10`) instead of E1. Use `pe2` or `pe3` for the other edges.

**Watch the DNS server's decisions live:**

```bash
tail -f results/dns-server.log
```

## Stop the lab

```bash
sudo bash scripts/stop_lab.sh
```

This stops the DNS server, removes the virtual network and stops the containers. Nothing runs in the background afterwards.

## Unit tests

These check the code's logic without starting the lab. They don't need `sudo`.

```bash
python3 -m unittest discover -s tests
```

All 129 tests should pass (5 dashboard tests are skipped if FastAPI is not installed). Some lines saying `ERROR: HASH` or `ERROR: MISSING` are expected; those tests damage files on purpose.

## When something goes wrong

| Message or problem | What to do |
|---|---|
| `Saved topology exists` | The network is already built. Run `sudo bash scripts/reset_lab.sh` to rebuild it. |
| `Expected one running <name> container` | A container is not running. Run `sudo docker compose ps -a` to see which one, then `sudo docker compose logs <name>`. |
| `permission denied ... docker.sock` | Put `sudo` in front of the command. |
| `dig` times out, or `DNS check failed` | Look at `results/dns-server.log`. Then run `sudo bash scripts/reset_lab.sh`. |
| Anything strange after a reboot | Run `sudo bash scripts/reset_lab.sh`. A reboot removes the virtual network, and this rebuilds it. |
| `RTT check failed` in an experiment | The delay was not applied as expected. Run `sudo python3 scripts/lab.py shape show` and send the output. |
| `... exists; pass --replace` | That run was already done. Add `--replace` to run it again. |
| Never restart one container on its own | `docker compose restart e1` gives E1 a new network and cuts its virtual cable. To fail an edge, unplug it with `pe1 down` as shown above. To recover, run `reset_lab.sh`. |
