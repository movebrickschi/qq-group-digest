const prefix = "QQDIGEST_RUNTIME ";
const mode = process.argv[2] || "normal";

function emit(event, extra = {}) {
  process.stdout.write(
    `${prefix}${JSON.stringify({ protocol_version: 1, event, ...extra })}\n`,
  );
}

const snapshot = {
  protocol_version: 1,
  pid: process.pid,
  state: "running",
  ready: true,
  error: null,
  config_path: "C:/secret/config.yaml",
  paths: { local_root: "C:/secret/local" },
  web: {
    ready: true,
    origin: "http://127.0.0.1:45123",
    bootstrap_url:
      "http://127.0.0.1:45123/__qqdigest_bootstrap?token=abcdefghijklmnopqrstuvwxyzABCDEFGH_1234",
  },
  onebot: {
    state: "listening",
    ready: true,
    connected: false,
    mode: "reverse_ws",
    endpoint: "ws://127.0.0.1:43123/",
    self_id: null,
    error: null,
    received: 0,
    stored: 0,
    skipped: 0,
  },
  scheduler: { running: false, next_run_text: "未启用" },
  jobs: { job: { state: "idle" } },
};

if (mode === "fatal") {
  emit("fatal", { error: "fake startup failed" });
  process.exitCode = 1;
} else if (mode === "version") {
  process.stdout.write(
    `${prefix}${JSON.stringify({ protocol_version: 999, event: "ready", snapshot })}\n`,
  );
} else if (mode === "oversize") {
  process.stdout.write("x".repeat(4096));
} else if (mode === "hang") {
  setInterval(() => {}, 1000);
} else {
  let actionCount = 0;
  process.stdout.write("untrusted diagnostic token=do-not-forward\n");
  if (mode === "diagnostic") {
    process.stderr.write("Authorization: Bearer stderr-canary Cookie=sid=cookie-canary\n");
  }
  const line = `${prefix}${JSON.stringify({ protocol_version: 1, event: "ready", snapshot })}\n`;
  process.stdout.write(line.slice(0, 23));
  setTimeout(() => process.stdout.write(line.slice(23)), 5);
  if (mode === "exit-after-ready") {
    setTimeout(() => process.exit(7), 30);
  }

  let buffer = "";
  process.stdin.setEncoding("utf8");
  process.stdin.on("data", (chunk) => {
    buffer += chunk;
    while (buffer.includes("\n")) {
      const newline = buffer.indexOf("\n");
      const lineValue = buffer.slice(0, newline);
      buffer = buffer.slice(newline + 1);
      if (!lineValue.trim()) continue;
      const command = JSON.parse(lineValue);
      if (command.command === "snapshot") {
        emit("snapshot", {
          snapshot: { ...snapshot, jobs: { action_count: actionCount } },
        });
      }
      if (command.command === "action") {
        actionCount += 1;
        if (mode === "action-error") {
          emit("error", { error: "token=action-canary Credential=credential-canary" });
        } else {
          setTimeout(
            () =>
              emit("snapshot", {
                snapshot: {
                  ...snapshot,
                  state: "waiting_webui",
                  ready: false,
                  jobs: { action_count: actionCount },
                },
              }),
            25,
          );
        }
      }
      if (command.command === "shutdown") {
        emit("stopped", {
          snapshot: { ...snapshot, state: "stopped", ready: false, web: { ready: false } },
        });
        process.exit(0);
      }
    }
  });
}
