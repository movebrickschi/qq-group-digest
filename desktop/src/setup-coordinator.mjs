import { randomUUID } from "node:crypto";
import { spawn as nodeSpawn } from "node:child_process";

export const SETUP_MESSAGE_PREFIX = "QQDIGEST_SETUP ";
const MAX_SETUP_OUTPUT_BYTES = 1024 * 1024;
const QQ_UIN = /^[1-9][0-9]{4,19}$/;
const ALLOWED_COMMIT_KEYS = new Set([
  "account_id",
  "qq_uin",
  "data_source",
  "llm_provider",
  "ollama_base_url",
  "ollama_model",
  "openai_base_url",
  "openai_api_key",
  "openai_model",
]);

export class SetupCoordinatorError extends Error {
  constructor(code, message) {
    super(message);
    this.name = "SetupCoordinatorError";
    this.code = code;
  }
}

export class SetupHelperClient {
  constructor({
    command,
    args = [],
    cwd,
    env,
    spawn = nodeSpawn,
    timeoutMs = 10_000,
    maxOutputBytes = MAX_SETUP_OUTPUT_BYTES,
  }) {
    this.command = command;
    this.args = [...args];
    this.cwd = cwd;
    this.env = env;
    this.spawn = spawn;
    this.timeoutMs = timeoutMs;
    this.maxOutputBytes = maxOutputBytes;
  }

  invoke(request) {
    return new Promise((resolve, reject) => {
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
        reject(new SetupCoordinatorError("spawn", `无法启动 setup helper：${error.message}`));
        return;
      }
      let stdout = Buffer.alloc(0);
      let settled = false;
      const finish = (callback) => {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        callback();
      };
      const fail = (code, message) =>
        finish(() => reject(new SetupCoordinatorError(code, message)));
      child.stdout.on("data", (chunk) => {
        stdout = Buffer.concat([stdout, chunk]);
        if (stdout.length > this.maxOutputBytes) {
          child.kill();
          fail("output-too-large", "setup helper 输出超过安全上限");
        }
      });
      child.stderr.on("data", () => {});
      child.once("error", (error) => fail("spawn", `setup helper 错误：${error.message}`));
      child.once("close", () => {
        if (settled) return;
        let text;
        try {
          text = new TextDecoder("utf-8", { fatal: true }).decode(stdout);
        } catch {
          fail("utf8", "setup helper 输出不是有效 UTF-8");
          return;
        }
        const protocolLines = text
          .split(/\r?\n/u)
          .filter((line) => line.startsWith(SETUP_MESSAGE_PREFIX));
        if (protocolLines.length !== 1) {
          fail("protocol", "setup helper 响应数量无效");
          return;
        }
        let message;
        try {
          message = JSON.parse(protocolLines[0].slice(SETUP_MESSAGE_PREFIX.length));
        } catch {
          fail("json", "setup helper 响应不是有效 JSON");
          return;
        }
        if (!message || typeof message !== "object" || typeof message.ok !== "boolean") {
          fail("schema", "setup helper 响应结构无效");
          return;
        }
        if (!message.ok) {
          fail("setup", String(message.error || "setup 操作失败").slice(0, 2000));
          return;
        }
        finish(() => resolve(message.result));
      });
      const timer = setTimeout(() => {
        child.kill();
        fail("timeout", "setup helper 超时");
      }, this.timeoutMs);
      timer.unref?.();
      child.stdin.end(JSON.stringify(request));
    });
  }
}

export class SetupCoordinator {
  constructor(helper) {
    this.helper = helper;
    this.accounts = new Map();
    this.state = {
      required: true,
      probing: false,
      error: null,
      qq: { installed: false, running: false, process_count: 0, accounts: [] },
      ollama: {
        reachable: false,
        installed: false,
        base_url: "http://127.0.0.1:11434",
        models: [],
        error: null,
      },
    };
  }

  getPublicState() {
    return structuredClone(this.state);
  }

  async probe(ollamaBaseUrl = "http://127.0.0.1:11434") {
    this.state = { ...this.state, probing: true, error: null };
    try {
      const result = await this.helper.invoke({
        action: "probe",
        ollama_base_url: ollamaBaseUrl,
      });
      this.accounts.clear();
      const accounts = [];
      for (const candidate of result.qq?.accounts || []) {
        if (!QQ_UIN.test(String(candidate.uin))) continue;
        const id = randomUUID();
        this.accounts.set(id, {
          qq_uin: String(candidate.uin),
          tencent_files_dir: String(candidate.tencent_files_root),
        });
        accounts.push({
          id,
          uin: String(candidate.uin),
          has_database: candidate.has_database === true,
        });
      }
      this.state = {
        required: result.configured !== true,
        probing: false,
        error: null,
        qq: {
          installed: result.qq?.installed === true,
          running: result.qq?.running === true,
          process_count: Number.isSafeInteger(result.qq?.process_count)
            ? result.qq.process_count
            : 0,
          accounts,
        },
        ollama: {
          reachable: result.ollama?.reachable === true,
          // 连不上时，「装了没起」和「压根没装」要给的指引完全不同。
          installed: result.ollama?.installed === true,
          base_url:
            typeof result.ollama?.base_url === "string"
              ? result.ollama.base_url
              : "http://127.0.0.1:11434",
          models: Array.isArray(result.ollama?.models)
            ? result.ollama.models.filter((item) => typeof item === "string").slice(0, 100)
            : [],
          error:
            typeof result.ollama?.error === "string" ? result.ollama.error : null,
        },
      };
      return this.getPublicState();
    } catch (error) {
      this.state = {
        ...this.state,
        probing: false,
        error: error instanceof Error ? error.message : String(error),
      };
      throw error;
    }
  }

  async commit(value) {
    if (!value || typeof value !== "object" || Array.isArray(value)) {
      throw new SetupCoordinatorError("input", "首次配置必须是对象");
    }
    const unknown = Object.keys(value).filter((key) => !ALLOWED_COMMIT_KEYS.has(key));
    if (unknown.length) {
      throw new SetupCoordinatorError("input", `首次配置包含未知字段：${unknown[0]}`);
    }
    const candidate = value.account_id ? this.accounts.get(value.account_id) : null;
    if (value.account_id && !candidate) {
      throw new SetupCoordinatorError("account", "所选 QQ 账号已失效，请重新检测");
    }
    const qqUin = candidate?.qq_uin || String(value.qq_uin || "").trim();
    if (!QQ_UIN.test(qqUin)) {
      throw new SetupCoordinatorError("account", "请输入有效 QQ 号");
    }
    const provider = value.llm_provider === "openai" ? "openai" : "ollama";
    const config = {
      qq_uin: qqUin,
      data_source: value.data_source === "onebot" ? "onebot" : "local",
      llm_provider: provider,
      ollama_base_url: String(value.ollama_base_url || "http://127.0.0.1:11434"),
      ollama_model: String(value.ollama_model || "qwen3:8b"),
    };
    // 仅在选云端时透传密钥等字段：ollama 模式不把一份空 key 写进配置。
    if (provider === "openai") {
      config.openai_base_url = String(value.openai_base_url || "https://api.deepseek.com");
      config.openai_api_key = String(value.openai_api_key || "");
      config.openai_model = String(value.openai_model || "deepseek-chat");
    }
    if (candidate) config.tencent_files_dir = candidate.tencent_files_dir;
    const result = await this.helper.invoke({ action: "commit", config });
    this.state = { ...this.state, required: false, error: null };
    return { created: result.created === true, qq_uin: qqUin };
  }

  async migrate(legacyRoot) {
    if (typeof legacyRoot !== "string" || legacyRoot.length === 0) {
      throw new SetupCoordinatorError("path", "未选择旧项目目录");
    }
    const result = await this.helper.invoke({
      action: "migrate",
      legacy_root: legacyRoot,
    });
    const migration = result.migration || {};
    return {
      config_copied: migration.config_copied === true,
      data_files_copied: Number.isSafeInteger(migration.data_files_copied)
        ? migration.data_files_copied
        : 0,
      already_present: Number.isSafeInteger(migration.already_present)
        ? migration.already_present
        : 0,
      conflicts: Array.isArray(migration.conflicts)
        ? migration.conflicts.filter((item) => typeof item === "string").slice(0, 1000)
        : [],
    };
  }
}
