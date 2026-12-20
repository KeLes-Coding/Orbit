import assert from "node:assert/strict";
import test from "node:test";
import wire from "../../backend/tests/protocol/wire.json";
import { isProtocol } from "../src/protocol";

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
