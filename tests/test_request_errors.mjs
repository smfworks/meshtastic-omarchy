import { describeRequestError } from "../src/mtx/webui/errors.js";

const daemon = describeRequestError(new TypeError("Failed to fetch"), null, 0);
if (/failed to fetch/i.test(daemon)) {
  console.error("still exposes raw failed to fetch:", daemon);
  process.exit(2);
}
if (!/daemon \(mtxd\) is not running/i.test(daemon)) {
  console.error("expected daemon message, got:", daemon);
  process.exit(3);
}
const model = describeRequestError(null, { error: "local model unavailable: connection refused" }, 503);
if (!/local model is offline/i.test(model)) {
  console.error("expected model offline, got:", model);
  process.exit(4);
}
const radio = describeRequestError(null, { error: "radio offline: no Meshtastic radio is connected" }, 409);
if (!/radio offline/i.test(radio)) {
  console.error("expected radio offline, got:", radio);
  process.exit(5);
}
console.log("ok");
