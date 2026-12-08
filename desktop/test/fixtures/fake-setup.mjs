import { writeFileSync } from "node:fs";

const prefix = "QQDIGEST_SETUP ";
let body = "";
process.stdin.setEncoding("utf8");
process.stdin.on("data", (chunk) => {
  body += chunk;
});
process.stdin.on("end", () => {
  const request = JSON.parse(body);
  if (process.env.QQD_SETUP_CAPTURE) {
    writeFileSync(process.env.QQD_SETUP_CAPTURE, JSON.stringify(request), "utf8");
  }
  let result;
  if (request.action === "probe") {
    result = {
      configured: false,
      qq: {
        installed: true,
        running: true,
        process_count: 2,
        accounts: [
          {
            uin: "123456789",
            tencent_files_root: "C:/Users/test/Documents/Tencent Files",
            has_database: true,
          },
        ],
      },
      ollama: {
        reachable: true,
        base_url: "http://127.0.0.1:11434",
        models: ["qwen3:8b"],
        error: null,
      },
    };
  } else if (request.action === "commit") {
    result = { created: true, qq_uin: request.config.qq_uin };
  } else if (request.action === "migrate") {
    result = {
      migration: {
        config_copied: true,
        data_files_copied: 3,
        already_present: 1,
        conflicts: ["data/conflict.db"],
        source_path: request.legacy_root,
      },
    };
  } else {
    process.stdout.write(`${prefix}${JSON.stringify({ ok: false, error: "unknown" })}\n`);
    process.exit(1);
  }
  process.stdout.write("diagnostic ignored\n");
  process.stdout.write(`${prefix}${JSON.stringify({ ok: true, result })}\n`);
});
