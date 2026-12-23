import assert from "node:assert/strict";
import test from "node:test";
import wire from "../../backend/tests/protocol/wire.json";
import { isProtocol } from "../src/protocol";
import { readFrames } from "../src/api/sse";
import { runtimeApi, visibleTurn, watchTurn } from "../src/api/runtime";
import type { ActiveTurnSummary } from "../src/protocol";

test("chat commands accept reasoning levels and bound thinking budgets", () => {
  const command = {
    version: 1, type: "turn.create", command_id: "2a43aeb1-0485-4e32-8b69-4e802757280c",
    data: { agent_id: "chat", trigger: "chat", input: { operation: "new", content: "hello" } },
  };
  const valid = (params: object) => isProtocol("Command", {
    ...command, data: { ...command.data, input: { ...command.data.input, ...params } },
  });
  assert.ok(valid({ reasoning: "high" }));
  assert.ok(valid({ reasoning: "budget", thinking_budget: 2048 }));
  assert.equal(valid({ reasoning: "unknown" }), false);
  assert.equal(valid({ reasoning: "budget", thinking_budget: 8192 }), false);
});

test("only one unambiguous visible turn may be resumed or stopped", () => {
  const pending: ActiveTurnSummary = {
    turn_id: "first", root_run_id: "root", input_message_id: "user", output_message_ids: [],
    pending_approval_count: 0, status: "running", revision: 2, through_seq: 4,
  };
  const sibling = { ...pending, turn_id: "sibling", output_message_ids: ["other"] };
  assert.equal(visibleTurn([pending, sibling], ["user"]), pending);
  assert.equal(visibleTurn([pending, sibling], ["user", "other"]), sibling);
  assert.equal(visibleTurn([pending, sibling], ["user", "different"]), undefined);
  assert.equal(visibleTurn([pending, { ...pending, turn_id: "second" }], ["user"]), undefined);
  assert.equal(visibleTurn([pending], []), undefined);
  const regeneration = { turnId: pending.turn_id, sourceId: "old" };
  assert.equal(visibleTurn([pending], ["user", "old"], regeneration), pending);
  assert.equal(visibleTurn([pending], ["user", "other"], regeneration), undefined);
  assert.equal(visibleTurn([pending], ["someone", "old"], regeneration), undefined);
});

for (const name of Object.keys(wire) as (keyof typeof wire)[]) {
  test(name, () => {
    const { valid, invalid } = wire[name];
    assert.equal(isProtocol(name, valid), true);
    for (const patch of invalid) {
      const value = Array.isArray(valid) ? patch : { ...valid, ...patch };
      assert.equal(isProtocol(name, value), false, JSON.stringify(patch));
    }
  });
}

test("SSE preserves split UTF-8 and ignores unfinished Runtime frames", async () => {
  const bytes = new TextEncoder().encode(': ping\r\n\r\nid: 7\r\nevent: text\r\ndata: "你好"\r\n\r\nevent: text\ndata: {');
  const body = new ReadableStream({
    start(controller) {
      for (const byte of bytes) controller.enqueue(Uint8Array.of(byte));
      controller.close();
    },
  });
  const frames = [];
  for await (const frame of readFrames(body)) frames.push(frame);
  assert.deepEqual(frames, [{ id: "7", event: "text", data: "你好" }]);
});

test("Runtime deduplicates frames and repairs gaps before advancing", async (context) => {
  const original = Object.getOwnPropertyDescriptor(globalThis, "localStorage");
  Object.defineProperty(globalThis, "localStorage", { configurable: true, value: { getItem: () => null } });
  context.after(() => {
    if (original) Object.defineProperty(globalThis, "localStorage", original);
    else Reflect.deleteProperty(globalThis, "localStorage");
  });
  const event = wire.Event.valid;
  const frame = (seq: number) => `id: ${seq}\nevent: ${event.type}\ndata: ${JSON.stringify({ ...event, seq })}\n\n`;
  const fetchMock = context.mock.method(globalThis, "fetch", async (url: string) => {
    if (url.endsWith("/events?after=2")) return Response.json({
      items: [{ ...event, seq: 3 }], next_after: 3, has_more: true,
    });
    return new Response(frame(2) + frame(2) + frame(4), { headers: { "Content-Type": "text/event-stream" } });
  });
  const seen = [];
  for await (const item of runtimeApi.events(event.turn_id, 1, new AbortController().signal)) seen.push(item.seq);
  assert.deepEqual(seen, [2, 3, 4]);
  assert.equal(fetchMock.mock.callCount(), 2);
  const controller = new AbortController();
  const paths: string[] = [];
  fetchMock.mock.mockImplementation(async (url: string) => {
    paths.push(url);
    if (paths.length === 2) return new Response(frame(3), { headers: { "Content-Type": "text/event-stream" } });
    if (paths.length === 3) return Response.json({ ...wire.ErrorResponse.valid, code: "cursor_expired" }, { status: 410 });
    return Response.json({ ...wire.TurnSnapshot.valid, through_seq: paths.length === 1 ? 2 : 5 });
  });
  const watch = watchTurn(event.turn_id, controller.signal);
  assert.equal((await watch.next()).value.through_seq, 2);
  assert.equal((await watch.next()).value.seq, 3);
  assert.equal((await watch.next()).value.through_seq, 5);
  controller.abort();
  assert.equal((await watch.next()).done, true);
  assert.ok(paths[1].endsWith("/stream?after=2"));
  assert.ok(paths[2].endsWith("/stream?after=3"));
  assert.equal(paths.length, 4);
});
