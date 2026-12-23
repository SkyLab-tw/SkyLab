import * as fc from "fast-check";
import { describe, expect, it } from "vitest";
import { parseEventBlock, readEventStream } from "./eventStream";

const encoder = new TextEncoder();
const TERMINATORS = ["\n", "\r\n", "\r"];

/* 事件名稱：單行，可能有冒號、開頭空白或是空字串 */
const nameArb = fc.option(fc.string({ unit: fc.constantFrom(..."delta:final x-"), maxLength: 8 }), { nil: null });

/* 一則事件：名稱（null＝不寫 event 行）、JSON 內容（含多位元組字元）、要不要排成多行 data、前面幾行註解 */
const eventArb = fc.record({
  name: nameArb,
  data: fc.jsonValue({ stringUnit: "grapheme", maxDepth: 2 }),
  pretty: fc.boolean(),
  comments: fc.integer({ min: 0, max: 2 }),
});
/* 事件之間偶爾夾一個只有註解的 keep-alive 區塊 */
const streamArb = fc.array(fc.oneof({ weight: 4, arbitrary: eventArb }, { weight: 1, arbitrary: fc.constant("keep-alive") }), { maxLength: 8 });

/* 依規格每一行的結尾：一則事件的各行，最後一個空行代表事件結束 */
function eventLines(item) {
  if (item === "keep-alive") return [": ping", ""];
  const lines = Array.from({ length: item.comments }, () => ":comment");
  if (item.name !== null) lines.push(`event: ${item.name}`);
  const json = JSON.stringify(item.data, null, item.pretty ? 2 : 0);
  for (const line of json.split("\n")) lines.push(`data: ${line}`);
  lines.push("");
  return lines;
}

const expectedEvents = (items) => items
  .filter((item) => item !== "keep-alive")
  .map((item) => ({ event: item.name ?? "message", data: JSON.parse(JSON.stringify(item.data)) }));

/* 照給定的切點把位元組切成好幾段送出（可能有空的段） */
function streamOf(bytes, cuts) {
  const points = [...new Set(cuts.map((cut) => cut % (bytes.length + 1)))].sort((a, b) => a - b);
  const chunks = [];
  let from = 0;
  for (const point of [...points, bytes.length]) {
    chunks.push(bytes.slice(from, point));
    from = point;
  }
  return new ReadableStream({
    start(controller) {
      for (const chunk of chunks) controller.enqueue(chunk);
      controller.close();
    },
  });
}

async function collect(body, options = {}) {
  const events = [];
  await readEventStream({ body }, { onEvent: (event) => events.push(event), idleTimeoutMs: 0, ...options });
  return events;
}

describe("readEventStream properties", () => {
  it("yields the same events for any split of the byte stream into chunks", async () => {
    await fc.assert(
      fc.asyncProperty(
        streamArb,
        fc.constantFrom(...TERMINATORS),
        fc.array(fc.nat(), { maxLength: 12 }),
        async (items, newline, cuts) => {
          const bytes = encoder.encode(items.flatMap(eventLines).map((line) => line + newline).join(""));
          const whole = await collect(streamOf(bytes, []));
          expect(whole).toEqual(expectedEvents(items));
          expect(await collect(streamOf(bytes, cuts))).toEqual(whole);
        },
      ),
      { numRuns: 200 },
    );
  });

  it("delivers a prefix of the events when the stream is cut off anywhere", async () => {
    await fc.assert(
      fc.asyncProperty(streamArb, fc.constantFrom(...TERMINATORS), fc.nat(), fc.array(fc.nat(), { maxLength: 6 }), async (items, newline, cutAt, cuts) => {
        const bytes = encoder.encode(items.flatMap(eventLines).map((line) => line + newline).join(""));
        const all = expectedEvents(items);
        const partial = await collect(streamOf(bytes.slice(0, cutAt % (bytes.length + 1)), cuts));
        expect(partial).toEqual(all.slice(0, partial.length));
      }),
      { numRuns: 150 },
    );
  });

  it("stops right before the event whose beforeEvent check throws", async () => {
    await fc.assert(
      fc.asyncProperty(
        fc.array(eventArb, { minLength: 1, maxLength: 6 }),
        fc.nat(),
        fc.array(fc.nat(), { maxLength: 8 }),
        async (items, stopSeed, cuts) => {
          const bytes = encoder.encode(items.flatMap(eventLines).map((line) => `${line}\n`).join(""));
          const stopAt = stopSeed % items.length;
          const seen = [];
          const stop = { status: 409, sessionChanged: true };
          await expect(readEventStream({ body: streamOf(bytes, cuts) }, {
            idleTimeoutMs: 0,
            onEvent: (event) => seen.push(event),
            beforeEvent: () => { if (seen.length === stopAt) throw stop; },
          })).rejects.toBe(stop);
          expect(seen).toEqual(expectedEvents(items).slice(0, stopAt));
        },
      ),
      { numRuns: 100 },
    );
  });

  // SSE 規格允許每一行各自用 LF、CRLF 或 CR 結尾；切事件的正規式只認同一種寫法連續兩次（\n\n、\r\n\r\n、\r\r）
  // 已知反例：'data: 0\n\r\n'（LF 結尾的 data 行接 CRLF 的空行）認不出事件結尾，這則永遠不會交出；
  // 後面再接一則（'data: 1\n\r\ndata: 2\n\n'）時兩則被併成一則，data 變成 "1\n2"，整個串流丟 502
  it.fails("splits events at a blank line whatever line ending each line uses", async () => {
    await fc.assert(
      fc.asyncProperty(
        fc.array(eventArb, { minLength: 1, maxLength: 4 }),
        fc.array(fc.constantFrom(...TERMINATORS), { minLength: 1, maxLength: 64 }),
        async (items, endings) => {
          const lines = items.flatMap(eventLines);
          let text = "";
          lines.forEach((line, index) => {
            let ending = endings[index % endings.length];
            /* CR 後面緊接 LF 依規格是一個 CRLF，不是空行：避開這種寫法本身就有歧義的組合 */
            if (line === "" && ending === "\n" && text.endsWith("\r")) ending = "\r\n";
            text += line + ending;
          });
          expect(await collect(streamOf(encoder.encode(text), []))).toEqual(expectedEvents(items));
        },
      ),
      { examples: [[[{ name: null, data: 0, pretty: false, comments: 0 }], ["\n", "\r\n"]]] },
    );
  });
});

describe("parseEventBlock properties", () => {
  it("reads a block the same whichever line ending it uses", async () => {
    await fc.assert(
      fc.property(eventArb, (item) => {
        const lines = eventLines(item).slice(0, -1);
        const [lf, crlf, cr] = TERMINATORS.map((newline) => parseEventBlock(lines.join(newline)));
        expect(crlf).toEqual(lf);
        expect(cr).toEqual(lf);
        expect(lf).toEqual(expectedEvents([item])[0]);
      }),
    );
  });

  it("returns null for blocks without any data line", async () => {
    const line = fc.oneof(
      fc.string({ maxLength: 10 }).map((text) => `:${text}`),
      nameArb.map((name) => `event: ${name ?? ""}`),
      fc.constantFrom("id: 7", "retry: 1000", "", "dat: x", "Data: 1"),
    );
    await fc.assert(
      fc.property(fc.array(line, { maxLength: 6 }), fc.constantFrom(...TERMINATORS), (lines, newline) => {
        expect(parseEventBlock(lines.join(newline))).toBeNull();
      }),
    );
  });
});
