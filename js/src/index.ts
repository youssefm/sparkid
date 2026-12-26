import {
  ALPHABET,
  BASE,
  TIMESTAMP_CHAR_COUNT,
  COUNTER_CHAR_COUNT,
  RANDOM_CHAR_COUNT,
  ID_LENGTH,
  MAX_TIMESTAMP,
  BASE58_INDEX,
} from "./constants";

export { MAX_TIMESTAMP };

// How many random bytes to fetch per batch. After rejection sampling,
// ~90.6% survive (58/64), yielding ~14848 valid chars (~2121 IDs).
const RANDOM_BATCH_SIZE = 16384;

// Derived layout constants
const TIMESTAMP_LAST_INDEX = TIMESTAMP_CHAR_COUNT - 1; // 7
const COUNTER_HEAD_CHAR_COUNT = COUNTER_CHAR_COUNT - 1; // 5
const PREFIX_CHAR_COUNT = TIMESTAMP_CHAR_COUNT + COUNTER_HEAD_CHAR_COUNT; // 13
const COUNTER_HEAD_LAST_INDEX = PREFIX_CHAR_COUNT - 1; // 12
const SUCCESSOR_TABLE_SIZE = ALPHABET.charCodeAt(BASE - 1) + 1; // 123

// Timestamp encoding: Base58 index (0-57) -> alphabet char code
const ALPHABET_CHAR_CODES: Uint8Array = new Uint8Array(BASE);
for (let i = 0; i < BASE; i++) {
  ALPHABET_CHAR_CODES[i] = ALPHABET.charCodeAt(i);
}

// Random encoding: for each byte 0-255, mask to 6 bits (0-63).
// Values < 58 map to their alphabet char code; values >= 58 are rejected (0).
// No modulo bias.
const RANDOM_CHARCODE_LOOKUP: Uint8Array = new Uint8Array(256);
for (let byte = 0; byte < 256; byte++) {
  const value = byte & 0x3f;
  RANDOM_CHARCODE_LOOKUP[byte] = value < BASE ? ALPHABET.charCodeAt(value) : 0;
}

// Successor table: charCode -> next Base58 char code, or 0 if carry needed.
const SUCCESSOR_CHAR_CODES: Uint8Array = new Uint8Array(SUCCESSOR_TABLE_SIZE);
for (let i = 0; i < BASE - 1; i++) {
  SUCCESSOR_CHAR_CODES[ALPHABET.charCodeAt(i)] = ALPHABET.charCodeAt(i + 1);
}
// Last char ('z') stays 0 (carry)

const FIRST_CHAR_CODE = ALPHABET.charCodeAt(0);

// Pre-allocated buffers for getRandomValues and rejection-sampled char codes.
// Allocated lazily on first use (in refillRandom) to avoid 32KB upfront cost
// at import time. Plain module-level `let`s: aliasing them to function-local
// consts was measured as noise (see docs/perf-experiments.md).
let randomRaw: Uint8Array<ArrayBuffer> | undefined;
let randomCharCodes: Uint8Array<ArrayBuffer>;

// Millisecond of the cached timestamp in prefixCharCodes[0..7]
let timestampCacheMs = -Infinity;
let randomCharCount = 0;
let randomCharPosition = 0;

// The counter is split into a stable head (5 chars) and a frequently-changing
// tail (1 char code). On the hot path (same millisecond, no carry), only the
// tail char code is bumped via a single successor lookup — no string ops needed.
// The timestamp (8 chars) and counter head (5 chars) are cached as 13 char
// codes, rewritten only when the millisecond changes or the counter carries.
// Each ID is then emitted by one 21-argument String.fromCharCode, which yields
// a flat string. Concatenating a cached prefix string instead is slightly
// faster to generate, but V8 returns the result as a rope (cons-string), which
// costs more to serialize and hold than it saves (see docs/perf-experiments.md).
const prefixCharCodes = new Uint8Array(PREFIX_CHAR_COUNT);
let counterTailCharCode = FIRST_CHAR_CODE;

function timestampOutOfRange(timestamp: number): RangeError {
  return new RangeError(
    `Timestamp out of range: ${timestamp} (valid range: 0 to ${MAX_TIMESTAMP})`,
  );
}

function encodeTimestamp(timestamp: number): void {
  if (timestamp < 0 || timestamp > MAX_TIMESTAMP) {
    throw timestampOutOfRange(timestamp);
  }
  timestampCacheMs = timestamp;
  // Timestamps exceed 2^31, so they are doubles, and `%` on doubles compiles
  // to a slow fmod call. Subtracting quotient * BASE is exact below 2^53 and
  // measured ~100 ns faster per full encode.
  for (let i = TIMESTAMP_LAST_INDEX; i >= 0; i--) {
    const quotient = Math.trunc(timestamp / BASE);
    prefixCharCodes[i] = ALPHABET_CHAR_CODES[timestamp - quotient * BASE];
    timestamp = quotient;
  }
}

/**
 * Increment the cached timestamp char codes by `delta` (1..58).
 *
 * Decodes the last character to a Base58 index, adds delta, and replaces
 * the character. If the result carries (>= 58), bumps the nearest higher
 * digit that is not already the last alphabet char and wraps the ones below it.
 *
 * Throws RangeError past MAX_TIMESTAMP before mutating any state.
 * Does not update `timestampCacheMs`; the caller does that after success.
 */
function incrementEncodedTimestamp(delta: number): void {
  const newIndex =
    BASE58_INDEX[prefixCharCodes[TIMESTAMP_LAST_INDEX]] + delta;
  if (newIndex < BASE) {
    prefixCharCodes[TIMESTAMP_LAST_INDEX] = ALPHABET_CHAR_CODES[newIndex];
    return;
  }
  // Carry: scan backward to find which digit absorbs carry.
  let carryPosition = -1;
  for (let i = TIMESTAMP_LAST_INDEX - 1; i >= 0; i--) {
    if (SUCCESSOR_CHAR_CODES[prefixCharCodes[i]]) {
      carryPosition = i;
      break;
    }
  }
  if (carryPosition < 0) {
    throw timestampOutOfRange(timestampCacheMs + delta);
  }
  // Successor, wrapped zeros, remainder.
  prefixCharCodes[carryPosition] =
    SUCCESSOR_CHAR_CODES[prefixCharCodes[carryPosition]];
  prefixCharCodes.fill(
    FIRST_CHAR_CODE,
    carryPosition + 1,
    TIMESTAMP_LAST_INDEX,
  );
  prefixCharCodes[TIMESTAMP_LAST_INDEX] = ALPHABET_CHAR_CODES[newIndex - BASE];
}

function refillRandom(): void {
  if (randomRaw === undefined) {
    randomRaw = new Uint8Array(RANDOM_BATCH_SIZE);
    randomCharCodes = new Uint8Array(RANDOM_BATCH_SIZE);
  }
  crypto.getRandomValues(randomRaw);
  const lookup = RANDOM_CHARCODE_LOOKUP;
  let count = 0;
  // Branch-free compaction: always store, advance only for accepted bytes.
  // Rejections (~1,500 per refill) land at crypto-random positions, so an
  // `if (charCode !== 0)` here is unpredictable and measured ~2.5x slower.
  // A rejected byte's 0 is overwritten by the next accepted one, or sits past
  // `count` unread. `count <= i` always holds, so the write stays in bounds.
  // Don't write the advance as `charCode !== 0 ? 1 : 0`: V8 compiles that
  // ternary back into a branch.
  for (let i = 0; i < RANDOM_BATCH_SIZE; i++) {
    const charCode = lookup[randomRaw[i]];
    randomCharCodes[count] = charCode;
    count += +(charCode !== 0);
  }
  randomCharCount = count;
  randomCharPosition = 0;
}

function seedCounter(): void {
  while (randomCharPosition + COUNTER_CHAR_COUNT > randomCharCount) {
    refillRandom();
  }
  const pos = randomCharPosition;
  randomCharPosition = pos + COUNTER_CHAR_COUNT;
  for (let i = 0; i < COUNTER_HEAD_CHAR_COUNT; i++) {
    prefixCharCodes[TIMESTAMP_CHAR_COUNT + i] = randomCharCodes[pos + i];
  }
  counterTailCharCode = randomCharCodes[pos + COUNTER_HEAD_CHAR_COUNT];
}

/**
 * Handle carry propagation through the counter head portion.
 *
 * Called when the counter tail char overflows. Walks backward through
 * the counter head chars (positions 4 down to 0, stored at indices 12
 * down to 8 in prefixCharCodes). On full overflow (all 6 counter
 * chars maxed), bumps the timestamp forward by 1 ms and reseeds.
 * Because the counter is randomly seeded each ms, overflow probability
 * is n / 58^6 for n IDs generated in that ms.
 */
function incrementCarry(): void {
  for (let i = COUNTER_HEAD_LAST_INDEX; i >= TIMESTAMP_CHAR_COUNT; i--) {
    const next = SUCCESSOR_CHAR_CODES[prefixCharCodes[i]];
    if (next) {
      prefixCharCodes[i] = next;
      prefixCharCodes.fill(FIRST_CHAR_CODE, i + 1, PREFIX_CHAR_COUNT);
      counterTailCharCode = FIRST_CHAR_CODE;
      return;
    }
  }
  // Full overflow: bump timestamp, reseed.
  encodeTimestamp(timestampCacheMs + 1);
  seedCounter();
}

/**
 * Internal emit: advance the state machine for `ms` and return a 21-char ID.
 *
 * Contains the shared logic for both `sparkid` and `sparkidAt`:
 *   1. Advance timestamp / increment counter
 *   2. Fill random tail
 *   3. Assemble and return the ID string
 */
function _generateIdAt(ms: number): string {
  if (ms > timestampCacheMs) {
    // New millisecond (or first call): update timestamp, seed counter.
    const delta = ms - timestampCacheMs;
    if (delta <= BASE) {
      // Fast path: increment the encoded timestamp directly,
      // avoiding 8 divisions.
      incrementEncodedTimestamp(delta);
      // Commit only after the range check above: if it throws, state must be
      // untouched so a retry with the same input throws again instead of
      // taking the same-millisecond branch and emitting a stale ID.
      timestampCacheMs = ms;
    } else {
      // Large jump or first call: full re-encode.
      encodeTimestamp(ms);
    }
    seedCounter();
  } else {
    // Same millisecond (or clock went backward): increment counter tail.
    const nxt = SUCCESSOR_CHAR_CODES[counterTailCharCode];
    if (nxt) {
      counterTailCharCode = nxt;
    } else {
      incrementCarry();
    }
  }

  // Ensure random buffer has enough chars for the tail.
  while (randomCharPosition + RANDOM_CHAR_COUNT > randomCharCount) {
    refillRandom();
  }
  const pos = randomCharPosition;
  randomCharPosition = pos + RANDOM_CHAR_COUNT;

  const prefix = prefixCharCodes;
  return String.fromCharCode(
    prefix[0],
    prefix[1],
    prefix[2],
    prefix[3],
    prefix[4],
    prefix[5],
    prefix[6],
    prefix[7],
    prefix[8],
    prefix[9],
    prefix[10],
    prefix[11],
    prefix[12],
    counterTailCharCode,
    randomCharCodes[pos],
    randomCharCodes[pos + 1],
    randomCharCodes[pos + 2],
    randomCharCodes[pos + 3],
    randomCharCodes[pos + 4],
    randomCharCodes[pos + 5],
    randomCharCodes[pos + 6],
  );
}

/**
 * Generate a unique, time-sortable, 21-char Base58 ID.
 *
 * Each ID is composed of three parts:
 *   - 8-char timestamp prefix   (milliseconds, Base58-encoded, sortable)
 *   - 6-char monotonic counter  (randomly seeded each ms, incremented)
 *   - 7-char random tail        (independently random per ID)
 *
 * IDs are strictly monotonically increasing within one loaded copy of this
 * module: across milliseconds by the timestamp prefix, and within the same
 * millisecond by incrementing the counter (seeded from crypto.getRandomValues
 * at the start of each new millisecond).
 *
 * Separately loaded copies (worker threads, the ESM and CommonJS builds,
 * multiple installed versions) each have their own state, so their IDs are
 * unique but unordered within the same millisecond. See "Ordering guarantees"
 * in the README.
 *
 * The random tail is freshly generated for every ID, making individual IDs
 * unpredictable even when the counter value can be inferred.
 *
 * Properties:
 *   - 21 characters, fixed length
 *   - Lexicographically sortable by creation time
 *   - Monotonically increasing (within one loaded copy of the module)
 *   - URL-safe, no ambiguous characters
 *   - ~58^13 (~8.4 x 10^22) total combinations per millisecond
 *   - Cryptographically secure randomness (crypto.getRandomValues)
 *
 * Works in Node.js (>=19), browsers, Deno, Bun, and Cloudflare Workers.
 */
export function sparkid(): string {
  return _generateIdAt(Date.now());
}

/**
 * Generate a unique, time-sortable, 21-char Base58 ID at a caller-supplied timestamp.
 *
 * Behaves identically to {@link sparkid} but uses the provided `Date` instead
 * of `Date.now()`. This enables deterministic testing without mocking internals and
 * server-side use when a request timestamp is already available.
 *
 * **Clock regression / backward timestamps:** If the supplied timestamp is non-negative
 * but earlier than the last-seen timestamp (from either `sparkid` or a prior `sparkidAt`
 * call), the generator preserves monotonicity by incrementing the counter instead of
 * encoding the earlier timestamp. This is the same clock-regression behavior as
 * `sparkid`.
 *
 * @param timestamp - A `Date` instance representing the desired creation time.
 * @returns A 21-character Base58 sparkid string.
 * @throws {TypeError} If `timestamp` is not a `Date` instance.
 * @throws {RangeError} If the `Date` is invalid (NaN), negative, or exceeds
 *   {@link MAX_TIMESTAMP} (128,063,081,718,015 ms, around the year 6028).
 *
 * @example
 * ```ts
 * import { sparkidAt, extractTimestamp } from "sparkid";
 *
 * const id = sparkidAt(new Date("2024-01-01T00:00:00Z"));
 * const ts = extractTimestamp(id);
 * console.log(ts.toISOString()); // 2024-01-01T00:00:00.000Z
 * ```
 */
export function sparkidAt(timestamp: Date): string {
  if (!(timestamp instanceof Date)) {
    throw new TypeError(
      "sparkidAt: expected a Date instance",
    );
  }
  const ms = timestamp.getTime();
  if (Number.isNaN(ms)) {
    throw new RangeError(
      "sparkidAt: invalid Date (getTime() returned NaN)",
    );
  }
  // Reject negatives up front: _generateIdAt only range-checks when the
  // timestamp moves forward, so after any prior ID a negative would otherwise
  // be treated as clock regression instead of throwing.
  if (ms < 0) {
    throw timestampOutOfRange(ms);
  }
  return _generateIdAt(ms);
}

/**
 * Extract the embedded timestamp from a sparkid as a `Date`.
 *
 * Decodes the first 8 Base58 characters back to the original millisecond
 * timestamp and returns it as a `Date` object.
 *
 * @param id - A 21-character Base58 sparkid string.
 * @returns The `Date` corresponding to the embedded timestamp.
 * @throws {TypeError} If `id` is not a string.
 * @throws {RangeError} If `id` is not exactly 21 characters long or contains
 *   a character outside the Base58 alphabet.
 *
 * @example
 * ```ts
 * import { sparkid, extractTimestamp } from "sparkid";
 *
 * const id = sparkid();
 * const ts = extractTimestamp(id);
 * console.log(ts.toISOString());
 * ```
 */
export function extractTimestamp(id: string): Date {
  if (typeof id !== "string") {
    throw new TypeError("extractTimestamp: expected a string argument");
  }
  if (id.length !== ID_LENGTH) {
    throw new RangeError(
      `extractTimestamp: expected a ${ID_LENGTH}-character string, got ${id.length}`,
    );
  }
  // `!(idx < BASE)` rejects both INVALID_BASE58_INDEX and the undefined
  // that non-ASCII char codes read from past the end of the table.
  let ms = 0;
  for (let i = 0; i < TIMESTAMP_CHAR_COUNT; i++) {
    const idx = BASE58_INDEX[id.charCodeAt(i)];
    if (!(idx < BASE)) {
      throw new RangeError(
        `extractTimestamp: invalid Base58 character '${id[i]}' at position ${i}`,
      );
    }
    ms = ms * BASE + idx;
  }
  for (let i = TIMESTAMP_CHAR_COUNT; i < ID_LENGTH; i++) {
    const idx = BASE58_INDEX[id.charCodeAt(i)];
    if (!(idx < BASE)) {
      throw new RangeError(
        `extractTimestamp: invalid Base58 character '${id[i]}' at position ${i}`,
      );
    }
  }
  return new Date(ms);
}


