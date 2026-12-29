import { test } from "node:test";
import assert from "node:assert/strict";
import { createRowMenu } from "../src/ui/rowmenu.ts";

test("shared action markup keeps the current escaped instance and running state", () => {
  const running = createRowMenu([{ action: "stop", label: "Stop" }]);
  const stopped = createRowMenu([{ action: "start", label: "Start" },
    { action: "restart", label: "Restart", disabled: true }]);
  const a = running('a"&');
  assert.match(a, /data-instance="a&quot;&amp;"/);
  assert.match(a, /data-rowmenu-action="stop"/);
  const b = running("b");
  assert.match(b, /data-rowmenu="rm-b" data-instance="b"/);
  assert.doesNotMatch(b, /a&quot;/);
  assert.match(stopped("b"), /disabled\s+data-rowmenu-action="restart"/);
  assert.doesNotMatch(stopped("b"), /data-rowmenu-action="stop"/);
});
