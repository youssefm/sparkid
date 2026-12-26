# ⚡ sparkid

Fast, monotonic, time-sortable, 21-char Base58 unique ID generator. Zero dependencies.

```
1ocmpHE1bFnygEBAPTzMK
1ocmpHE1bFnygFv4Wp4dL
1ocmpHE1bFnygGoUXUL7X
```

## Install

```bash
npm install sparkid
```

## Usage

```typescript
import { sparkid } from "sparkid";

const id = sparkid();
// => "1ocmpHE1bFnygEBAPTzMK"
```

Upgrading from 2.x? `generateId` and `generateIdAt` were renamed to `sparkid` and `sparkidAt` in 3.0.

### Extract timestamp

```typescript
import { sparkid, extractTimestamp } from "sparkid";

const id = sparkid();
const date = extractTimestamp(id);
console.log(date.toISOString());
// => "2024-11-14T22:13:20.000Z"
```

`extractTimestamp` and `toBytes` (below) both throw a `RangeError` when given a string that isn't a valid sparkid (wrong length or a non-Base58 character), so one `catch` covers both when validating untrusted input. The largest timestamp an ID can encode is exported as `MAX_TIMESTAMP`.

### Binary representation

Pack IDs into 16 bytes for compact storage. Sort order is preserved — `memcmp` on the binary bytes gives the same ordering as string comparison.

```typescript
import { sparkid } from "sparkid";
import { toBytes, fromBytes } from "sparkid/binary";

const id = sparkid();

const bytes = toBytes(id);    // Uint8Array(16)
const restored = fromBytes(bytes);
console.log(id === restored); // true
```

## Properties

| Property | Value |
|---|---|
| **Length** | 21 characters, fixed |
| **Alphabet** | Base58 (no `0`, `O`, `I`, `l`) |
| **Sortable** | Lexicographically, by creation time |
| **Monotonic** | Strictly increasing per loaded copy of the module ([details](#ordering-guarantees)) |
| **URL-safe** | Yes |
| **Collision resistance** | ~58^13 (~8.4 x 10^22) combinations per millisecond |
| **Randomness** | Cryptographically secure (`crypto.getRandomValues`) |

## How it works

Each ID is composed of three parts:

```
[8-char timestamp][6-char counter][7-char random]
```

- **Timestamp** (8 chars): Current time in milliseconds, Base58-encoded. IDs generated in a later millisecond always sort after earlier ones.
- **Counter** (6 chars): Randomly seeded at the start of each millisecond, then incremented for each subsequent ID within that millisecond. This guarantees strict ordering even when multiple IDs share a timestamp.
- **Random** (7 chars): Freshly generated for every ID from `crypto.getRandomValues` and rejection-sampled to avoid modulo bias. Within a millisecond, the counter alone would make each ID predictable from the previous one; the random tail prevents that.

## Ordering guarantees

IDs from `sparkid()` and `sparkidAt()` are **strictly monotonically increasing** within one loaded copy of the module — every ID is lexicographically greater than the one before it. In a typical app that loads sparkid once per thread, this covers every ID that thread generates.

Each copy keeps its own counter, so IDs from **different copies** are **unique but not ordered** relative to each other within the same millisecond. A single process can load more than one copy:

- **Worker threads** (`worker_threads`, Web Workers): each worker loads its own copy.
- **ESM and CommonJS together** (Node.js): `import "sparkid"` and `require("sparkid")` resolve to separate builds (`dist/index.mjs` and `dist/index.js`), each with its own state.
- **Multiple installed versions**: e.g. copies in nested `node_modules`.

If you need a single ordered sequence across these, generate all the IDs in one place (e.g. the main thread) and hand them out from there.

## Platform support

Works in any environment with `crypto.getRandomValues`:

- Node.js >= 19
- All modern browsers
- Deno
- Bun
- Cloudflare Workers

## License

MIT
