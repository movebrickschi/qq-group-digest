const QQ_UIN = /^[1-9][0-9]{4,19}$/u;

function object(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    ? value
    : {};
}

export function isRuntimeFullyReady(value) {
  const state = object(value);
  const web = object(state.web);
  if (state.state !== "running" || state.ready !== true || web.ready !== true) {
    return false;
  }
  // Local mode owns no QQ session, so there is no identity to match: the console
  // only offers the local decrypt-and-scan source, which needs no OneBot client.
  if (state.mode === "local") return true;
  const napcat = object(state.napcat);
  const onebot = object(state.onebot);
  const napcatId = typeof napcat.self_id === "string" ? napcat.self_id : "";
  const onebotId = typeof onebot.self_id === "string" ? onebot.self_id : "";
  return (
    napcat.online === true &&
    onebot.connected === true &&
    QQ_UIN.test(napcatId) &&
    napcatId === onebotId
  );
}
