import { EventEmitter } from "node:events";
import { spawn as nodeSpawn } from "node:child_process";

import { redactText } from "./desktop-logger.mjs";
import {
  RuntimeLineParser,
  RuntimeProtocolError,
  toPublicRuntimeState,
  validateBootstrapSnapshot,
} from "./runtime-protocol.mjs";

export const RUNTIME_ACTIONS = new Set([
  "retry_napcat",
  "refresh_qr",
  "restart_napcat",
]);

export class RuntimeSupervisorError extends Error {
  constructor(code, message) {
    super(message);
    this.name = "RuntimeSupervisorError";
    this.code = code;
  }
}

function deferred() {
  let resolve;
  let reject;
  let settled = false;
  const promise = new Promise((yes, no) => {
    resolve = (value) => {
      if (settled) return;
      settled = true;
      yes(value);
    };
    reject = (error) => {
      if (settled) return;
      settled = true;
      no(error);
    };
  });
  return { promise, resolve, reject };
}

export class RuntimeSupervisor extends EventEmitter {
  constructor({
    command,
    args = [],
    cwd,
    env,
    spawn = nodeSpawn,
    readyTimeoutMs = 30_000,
    shutdownTimeoutMs = 10_000,
    snapshotPollMs = 500,
    actionTimeoutMs = 15_000,
    maxLineBytes,
    terminate,
    logger = null,
  }) {
    super();
    if (typeof command !== "string" || command.length === 0) {
      throw new TypeError("runtime command 不能为空");
    }
    if (!Number.isSafeInteger(snapshotPollMs) || snapshotPollMs < 10 || snapshotPollMs > 10_000) {
      throw new TypeError("snapshotPollMs 必须在 10 到 10000 毫秒之间");
    }
    if (!Number.isSafeInteger(actionTimeoutMs) || actionTimeoutMs < 100 || actionTimeoutMs > 120_000) {
      throw new TypeError("actionTimeoutMs 必须在 100 到 120000 毫秒之间");
    }
    if (logger !== null && typeof logger?.write !== "function") {
      throw new TypeError("logger 必须提供 write 方法");
    }
    this.command = command;
    this.args = [...args];
    this.cwd = cwd;
    this.env = env;
    this.spawn = spawn;
    this.readyTimeoutMs = readyTimeoutMs;
    this.shutdownTimeoutMs = shutdownTimeoutMs;
    this.snapshotPollMs = snapshotPollMs;
    this.actionTimeoutMs = actionTimeoutMs;
    this.maxLineBytes = maxLineBytes;
    this.terminate = terminate ?? ((child) => child.kill());
    this.logger = logger;
    this.child = null;
    this.snapshot = null;
    this.publicState = {
      state: "starting",
      ready: false,
      error: null,
      web: { ready: false },
      napcat: {
        state: "created",
        ready: false,
        online: false,
        offline: false,
      },
      onebot: { state: "created", ready: false, connected: false },
      scheduler: {},
      jobs: {},
    };
    this.bootstrap = null;
    this.#startDeferred = null;
    this.#exitDeferred = null;
    this.#actionDeferred = null;
    this.#actionPromise = null;
    this.#readyTimer = null;
    this.#snapshotTimer = null;
    this.#actionTimer = null;
    this.#stopping = false;
  }

  #startDeferred;
  #exitDeferred;
  #actionDeferred;
  #actionPromise;
  #readyTimer;
  #snapshotTimer;
  #actionTimer;
  #stopping;

  #log(details) {
    try {
      this.logger?.write(details);
    } catch {
      // Diagnostics must never break process supervision.
    }
  }

  async start() {
    if (this.child !== null) {
      throw new RuntimeSupervisorError("already-started", "runtime 已启动");
    }
    this.#stopping = false;
    const parser = new RuntimeLineParser(
      this.maxLineBytes ? { maxLineBytes: this.maxLineBytes } : {},
    );
    const started = deferred();
    const exited = deferred();
    this.#startDeferred = started;
    this.#exitDeferred = exited;

    let child;
    try {
      child = this.spawn(this.command, this.args, {
        cwd: this.cwd,
        env: this.env,
        windowsHide: true,
        shell: false,
        stdio: ["pipe", "pipe", "pipe"],
      });
    } catch (error) {
      throw new RuntimeSupervisorError("spawn", "无法启动 runtime");
    }
    this.child = child;
    this.#log({
      level: "info",
      component: "runtime",
      action: "start",
      result: "spawned",
    });

    const fail = (error) => {
      const normalized =
        error instanceof RuntimeSupervisorError
          ? error
          : new RuntimeSupervisorError("runtime", redactText(error?.message ?? error));
      if (this.#startDeferred !== null) {
        this.#startDeferred.reject(normalized);
        this.#startDeferred = null;
      }
      this.#settleAction("reject", normalized);
      this.#stopSnapshotPolling();
      this.#publishError(normalized.message);
      this.#log({
        level: "error",
        component: "runtime",
        action: "supervise",
        result: "failed",
        errorCode: normalized.code,
        message: normalized.message,
      });
    };

    child.stdout.on("data", (chunk) => {
      try {
        for (const entry of parser.push(chunk)) {
          if (entry.kind === "message") this.#handleMessage(entry.message);
          else if (entry.text) {
            this.#log({
              level: "info",
              component: "runtime",
              action: "stdout",
              result: "diagnostic",
              message: entry.text,
            });
          }
        }
      } catch (error) {
        fail(
          error instanceof RuntimeProtocolError
            ? new RuntimeSupervisorError(error.code, error.message)
            : new RuntimeSupervisorError("protocol", "runtime 协议处理失败"),
        );
        this.terminate(child);
      }
    });
    child.stderr.on("data", (chunk) => {
      this.#log({
        level: "warn",
        component: "runtime",
        action: "stderr",
        result: "diagnostic",
        message: redactText(Buffer.isBuffer(chunk) ? chunk.toString("utf8") : chunk),
      });
    });
    child.once("error", () => {
      fail(new RuntimeSupervisorError("spawn", "runtime 进程错误"));
    });
    child.once("close", (code, signal) => {
      clearTimeout(this.#readyTimer);
      this.#readyTimer = null;
      this.#stopSnapshotPolling();
      const waitingForStart = this.#startDeferred !== null;
      try {
        parser.finish();
      } catch (error) {
        if (!this.#stopping) {
          fail(
            error instanceof RuntimeProtocolError
              ? new RuntimeSupervisorError(error.code, error.message)
              : new RuntimeSupervisorError("protocol", "runtime 协议处理失败"),
          );
        }
      }
      if (this.#startDeferred !== null) {
        fail(new RuntimeSupervisorError("early-exit", "runtime 在就绪前退出"));
      }
      this.#settleAction(
        "reject",
        new RuntimeSupervisorError("unexpected-exit", "runtime 恢复操作被中断"),
      );
      this.child = null;
      this.#exitDeferred?.resolve({ code, signal });
      if (!this.#stopping && !waitingForStart) {
        this.#publishError("runtime 意外退出");
        this.#log({
          level: "error",
          component: "runtime",
          action: "exit",
          result: "unexpected",
          errorCode: "unexpected-exit",
        });
      }
      this.emit("exit", { code, signal });
    });

    this.#readyTimer = setTimeout(() => {
      if (this.#startDeferred === null) return;
      fail(new RuntimeSupervisorError("ready-timeout", "runtime 启动超时"));
      this.terminate(child);
    }, this.readyTimeoutMs);
    this.#readyTimer.unref?.();
    return started.promise;
  }

  getPublicState() {
    return structuredClone(this.publicState);
  }

  requestSnapshot() {
    this.#send({ command: "snapshot" });
  }

  performAction(action) {
    if (typeof action !== "string" || !RUNTIME_ACTIONS.has(action)) {
      throw new RuntimeSupervisorError("invalid-action", "不支持的 runtime 恢复操作");
    }
    if (this.#actionPromise !== null) return this.#actionPromise;
    if (this.#stopping) {
      throw new RuntimeSupervisorError("stopping", "runtime 正在停止");
    }
    const pending = deferred();
    this.#actionDeferred = pending;
    this.#stopSnapshotPolling();
    try {
      this.#send({ command: "action", action });
    } catch (error) {
      this.#actionDeferred = null;
      throw error;
    }
    this.#log({
      level: "info",
      component: "runtime",
      action,
      result: "requested",
    });
    this.#actionTimer = setTimeout(() => {
      if (this.#actionDeferred !== pending) return;
      this.#settleAction(
        "reject",
        new RuntimeSupervisorError("action-timeout", "runtime 恢复操作超时"),
      );
      this.#publishError("runtime 恢复操作超时");
    }, this.actionTimeoutMs);
    this.#actionTimer.unref?.();

    const result = pending.promise.finally(() => {
      if (this.#actionPromise === result) this.#actionPromise = null;
      if (!this.#stopping && !this.publicState.ready && this.child !== null) {
        this.#startSnapshotPolling();
      }
    });
    this.#actionPromise = result;
    return result;
  }

  async stop() {
    const child = this.child;
    if (child === null) return;
    if (this.#stopping) {
      await this.#exitDeferred?.promise;
      return;
    }
    this.#stopping = true;
    this.#stopSnapshotPolling();
    this.#settleAction(
      "reject",
      new RuntimeSupervisorError("stopping", "runtime 正在停止"),
    );
    try {
      this.#send({ command: "shutdown" });
    } catch {
      // A closing stdin is equivalent to shutdown for the Python sidecar.
    }

    let timer;
    const timeout = new Promise((resolve) => {
      timer = setTimeout(() => resolve("timeout"), this.shutdownTimeoutMs);
      timer.unref?.();
    });
    const result = await Promise.race([
      this.#exitDeferred.promise.then(() => "exited"),
      timeout,
    ]);
    clearTimeout(timer);
    if (result === "timeout" && this.child !== null) {
      this.terminate(child);
      await this.#exitDeferred.promise;
    }
    this.#log({
      level: "info",
      component: "runtime",
      action: "stop",
      result: "complete",
    });
  }

  #send(value) {
    const child = this.child;
    if (child === null || child.stdin.destroyed || !child.stdin.writable) {
      throw new RuntimeSupervisorError("not-running", "runtime 未运行");
    }
    child.stdin.write(`${JSON.stringify(value)}\n`);
  }

  #settleAction(kind, value) {
    const pending = this.#actionDeferred;
    if (pending === null) return;
    this.#actionDeferred = null;
    clearTimeout(this.#actionTimer);
    this.#actionTimer = null;
    if (kind === "resolve") pending.resolve(value);
    else pending.reject(value);
  }

  #startSnapshotPolling() {
    if (this.#snapshotTimer !== null || this.publicState.ready || this.#stopping) return;
    this.#snapshotTimer = setInterval(() => {
      try {
        this.requestSnapshot();
      } catch {
        this.#stopSnapshotPolling();
      }
    }, this.snapshotPollMs);
    this.#snapshotTimer.unref?.();
  }

  #stopSnapshotPolling() {
    if (this.#snapshotTimer !== null) {
      clearInterval(this.#snapshotTimer);
      this.#snapshotTimer = null;
    }
  }

  #handleMessage(message) {
    if (message.event === "fatal") {
      const safe = redactText(message.error);
      const error = new RuntimeSupervisorError("fatal", safe || "runtime 启动失败");
      if (this.#startDeferred !== null) {
        this.#startDeferred.reject(error);
        this.#startDeferred = null;
      }
      this.#settleAction("reject", error);
      this.#stopSnapshotPolling();
      this.#publishError(error.message);
      return;
    }
    if (message.event === "error") {
      const safe = redactText(message.error);
      this.#log({
        level: "error",
        component: "runtime",
        action: "protocol",
        result: "failed",
        errorCode: "sidecar-error",
        message: safe,
      });
      if (this.#actionDeferred !== null) {
        const error = new RuntimeSupervisorError(
          "action-failed",
          "runtime 恢复操作失败",
        );
        this.#settleAction("reject", error);
        this.#publishError(error.message);
      } else {
        this.emit("diagnostic", { level: "error", message: safe });
      }
      return;
    }
    if (["ready", "snapshot", "stopped"].includes(message.event)) {
      this.snapshot = message.snapshot;
      if (message.event === "ready") {
        this.bootstrap = validateBootstrapSnapshot(message.snapshot);
      }
      this.publicState = toPublicRuntimeState(message.snapshot);
      if (this.publicState.ready || message.event === "stopped") {
        this.#stopSnapshotPolling();
      } else if (message.event === "snapshot" && !this.#stopping) {
        this.#startSnapshotPolling();
      }
      this.emit("state", this.getPublicState());
      if (message.event === "snapshot" && this.#actionDeferred !== null) {
        this.#settleAction("resolve", this.getPublicState());
      }
    }
    if (message.event === "ready" && this.#startDeferred !== null) {
      clearTimeout(this.#readyTimer);
      this.#readyTimer = null;
      const ready = this.#startDeferred;
      this.#startDeferred = null;
      if (!this.publicState.ready) this.#startSnapshotPolling();
      ready.resolve({
        snapshot: this.snapshot,
        publicState: this.getPublicState(),
        bootstrap: { ...this.bootstrap },
      });
    }
  }

  #publishError(message) {
    const safe = redactText(message) || "runtime 操作失败";
    this.publicState = {
      ...this.publicState,
      state: "error",
      ready: false,
      error: safe,
      web: { ready: false },
    };
    this.emit("state", this.getPublicState());
  }
}
