/** Map network/HTTP failures to a cause the operator can act on. */
export function describeRequestError(err, data, status) {
  const fromBody = data && typeof data.error === "string" ? data.error : "";
  if (fromBody) {
    if (status === 503 || /model unavailable|model is offline/i.test(fromBody)) {
      return fromBody.toLowerCase().startsWith("the local model")
        ? fromBody
        : `The local model is offline. ${fromBody}`;
    }
    return fromBody;
  }
  const raw = String((err && err.message) || err || "");
  if (
    (err && err.name === "TypeError")
    || /failed to fetch|networkerror|load failed|econnrefused|network request failed/i.test(raw)
  ) {
    return "The Meshtastic daemon (mtxd) is not running. Start it with: systemctl --user start mtxd";
  }
  if (status) return `HTTP ${status}`;
  return raw || "request failed";
}
