# Packet evidence

Small excerpts, one per protocol exchange, made by `scripts/evidence.py`. Open them in Wireshark.
Captured on R1's transit link `t0` (all client-server traffic) and R2's service link `s40`
(edge-origin fetches and DNS). Experiment captures keep 512 bytes per packet, so bodies are cut:
to see HTTP headers on every response, turn off *Edit > Preferences > Protocols > TCP >
Allow subdissector to reassemble TCP streams*.

## 01-dns-routing.pcapng

DNS routing: the same name gets a different A record per client subnet (authoritative answer, TTL 5). Filter: `dns`.

| Frame | From → to | Info |
|---|---|---|
| 1 | 10.26.10.10 → 10.26.40.53 | Standard query 0x3cf2 A cdn.lab.test |
| 2 | 10.26.40.53 → 10.26.10.10 | Standard query response 0x3cf2 A cdn.lab.test A 10.26.110.10 |
| 3 | 10.26.20.10 → 10.26.40.53 | Standard query 0xda21 A cdn.lab.test |
| 4 | 10.26.40.53 → 10.26.20.10 | Standard query response 0xda21 A cdn.lab.test A 10.26.120.10 |
| 5 | 10.26.30.10 → 10.26.40.53 | Standard query 0x54b5 A cdn.lab.test |
| 6 | 10.26.40.53 → 10.26.30.10 | Standard query response 0x54b5 A cdn.lab.test A 10.26.130.10 |

## 02-http-miss-hit.pcapng

C1's DNS lookup, TCP handshake to E1, `GET` answered with `X-Cache-Status: MISS` after the edge fetches the object from 10.26.40.10 with the same `X-Request-ID`, then a later `GET` for the same object answered with `HIT` and no origin traffic. Filter: `http || tcp.flags.syn == 1 || dns`.

From run `cdn-z0.8-s42-c20-N2`: MISS `cdn-z0.8-s42-c20-N2-c1-00000`, HIT `cdn-z0.8-s42-c20-N2-c1-00117` for `/objects/obj-0193`.

| Frame | From → to | Info |
|---|---|---|
| 1 | 10.26.10.10 → 10.26.40.53 | Standard query 0x3cf2 A cdn.lab.test |
| 2 | 10.26.40.53 → 10.26.10.10 | Standard query response 0x3cf2 A cdn.lab.test A 10.26.110.10 |
| 6 | 10.26.10.10 → 10.26.110.10 | GET /objects/obj-0193 HTTP/1.1 |
| 8 | 10.26.110.10 → 10.26.40.10 | GET /objects/obj-0193 HTTP/1.1 |
| 10 | 10.26.40.10 → 10.26.110.10 | HTTP/1.1 200 OK — ETag: "6b02a1f0-10000", Cache-Control: public, max-age=86400 |
| 15 | 10.26.110.10 → 10.26.10.10 | HTTP/1.1 200 OK — ETag: "6b02a1f0-10000", Cache-Control: public, max-age=86400, X-Cache-Status: MISS |
| 87 | 10.26.10.10 → 10.26.110.10 | GET /objects/obj-0193 HTTP/1.1 |
| 89 | 10.26.110.10 → 10.26.10.10 | HTTP/1.1 200 OK — ETag: "6b02a1f0-10000", Cache-Control: public, max-age=86400, X-Cache-Status: HIT |
