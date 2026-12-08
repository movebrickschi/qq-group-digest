const prefix = "QQDIGEST_RUNTIME ";

function emit(event, snapshot) {
  process.stdout.write(
    `${prefix}${JSON.stringify({ protocol_version: 1, event, snapshot })}\n`,
  );
}

const base = {
  protocol_version: 1,
  pid: process.pid,
  state: "qr_required",
  ready: false,
  error: null,
  web: {
    ready: true,
    origin: "http://127.0.0.1:45123",
    bootstrap_url:
      "http://127.0.0.1:45123/__qqdigest_bootstrap?token=abcdefghijklmnopqrstuvwxyzABCDEFGH_1234",
  },
  napcat: {
    state: "qr_required",
    ready: false,
    online: false,
    offline: false,
    self_id: null,
    nickname: null,
    avatar_url: null,
    qr_code: "https://ssl.ptlogin2.qq.com/ptqrshow?k=qr-only",
    error: null,
    process: { owned: true, running: true, pid: 5151 },
  },
  onebot: {
    state: "listening",
    ready: true,
    connected: false,
    mode: "reverse_ws",
    self_id: null,
    received: 0,
    stored: 0,
    skipped: 0,
  },
  scheduler: {},
  jobs: {},
};

emit("ready", base);
let buffer = "";
process.stdin.setEncoding("utf8");
process.stdin.on("data", (chunk) => {
  buffer += chunk;
  while (buffer.includes("\n")) {
    const newline = buffer.indexOf("\n");
    const line = buffer.slice(0, newline);
    buffer = buffer.slice(newline + 1);
    if (!line.trim()) continue;
    const command = JSON.parse(line);
    if (command.command === "snapshot") {
      emit("snapshot", {
        ...base,
        state: "running",
        ready: true,
        napcat: {
          ...base.napcat,
          state: "online",
          ready: true,
          online: true,
          self_id: "123456789",
          qr_code: null,
        },
        onebot: {
          ...base.onebot,
          state: "connected",
          connected: true,
          self_id: "123456789",
        },
      });
    }
    if (command.command === "shutdown") {
      emit("stopped", {
        ...base,
        state: "stopped",
        ready: false,
        web: { ready: false },
      });
      process.exit(0);
    }
  }
});
