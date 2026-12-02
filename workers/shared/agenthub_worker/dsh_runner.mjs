#!/usr/bin/env node
/**
 * AgentHub Worker-owned Node >=22 driver for resuming DeepSeek Harness (`@deepseek-ai/dsh`)
 * sessions cleanly in headless mode, with graceful fallback to `dsh --profile headless`
 * if `@deepseek-ai/dsh` internal resume APIs shift across RC releases.
 */
import { spawn } from "node:child_process";
import { existsSync, readFileSync, writeFileSync } from "node:fs";
import { createRequire } from "node:module";
import { dirname, join, resolve } from "node:path";
import { pathToFileURL } from "node:url";

function parseArgs(argv) {
  let dshBin = "";
  let sessionId = "";
  let cwd = "";
  let contextFile = "";
  const patches = [];
  const positionals = [];
  let afterDoubleDash = false;

  for (let i = 0; i < argv.length; i += 1) {
    const token = argv[i];
    if (afterDoubleDash) {
      positionals.push(token);
      continue;
    }
    if (token === "--") {
      afterDoubleDash = true;
      continue;
    }
    if (token === "--dsh-bin" && i + 1 < argv.length) {
      dshBin = argv[++i];
    } else if (token === "--session-id" && i + 1 < argv.length) {
      sessionId = argv[++i];
    } else if (token === "--cwd" && i + 1 < argv.length) {
      cwd = argv[++i];
    } else if (token === "--patch" && i + 1 < argv.length) {
      patches.push(argv[++i]);
    } else if (token === "--context-file" && i + 1 < argv.length) {
      contextFile = argv[++i];
    } else {
      positionals.push(token);
    }
  }

  return {
    dshBin,
    sessionId: sessionId.trim(),
    cwd: cwd.trim(),
    contextFile: contextFile.trim(),
    patches,
    prompt: positionals.join(" ").trim(),
  };
}

function normalizeDshSessionId(raw) {
  if (!raw) return "";
  return raw.startsWith("session-") ? raw : `session-${raw}`;
}

function summarizeEvents(events, firstSeq) {
  let started = false;
  let text = "";
  let reason = undefined;
  for (const event of events || []) {
    if (typeof event?.seq === "number" && event.seq < firstSeq) continue;
    if (event?.type === "turn/start") {
      started = true;
      continue;
    }
    if (!started) continue;
    if (event?.type === "assistant/message") {
      const blocks = event?.data?.message?.content;
      if (Array.isArray(blocks)) {
        const joined = blocks
          .filter((b) => b && b.type === "text" && typeof b.text === "string")
          .map((b) => b.text)
          .join("");
        if (joined) text = joined;
      }
    }
    if (event?.type === "turn/end") {
      reason = event?.data?.reason;
    }
  }
  return { text, reason };
}

async function importFromDsh(dshRequire, specifier) {
  const resolvedPath = dshRequire.resolve(specifier);
  return import(pathToFileURL(resolvedPath).href);
}

async function tryNativeResume(opts) {
  if (!opts.dshBin || !existsSync(opts.dshBin) || !opts.sessionId) {
    throw new Error("missing dsh binary or session id for native resume");
  }
  const dshBinAbs = resolve(opts.dshBin);
  const dshPkgPath = resolve(dirname(dshBinAbs), "../package.json");
  const shippedPresetRoot = resolve(dirname(dshBinAbs), "../config/agent-presets");
  const dshRequire = createRequire(dshPkgPath);

  const [appBoot, homePaths, launchEnv, cmdline, dshAgent, dshLlm, dshSession] = await Promise.all([
    importFromDsh(dshRequire, "@deepseek-ai/dsh-app-boot"),
    importFromDsh(dshRequire, "@deepseek-ai/dsh-home-paths"),
    importFromDsh(dshRequire, "@deepseek-ai/dsh-launch-environment"),
    importFromDsh(dshRequire, "@deepseek-ai/dsh-cmdline"),
    importFromDsh(dshRequire, "@deepseek-ai/dsh-agent"),
    importFromDsh(dshRequire, "@deepseek-ai/dsh-llm"),
    importFromDsh(dshRequire, "@deepseek-ai/dsh-session"),
  ]);

  appBoot.healProfilesModuleFallback(dshPkgPath);
  const profile = appBoot.loadProfile("dsh", "headless", dshPkgPath, undefined, { userLayer: true });
  const rootConfig = join(profile.dir, "cordis.yml");
  writeFileSync(rootConfig, "[]\n", "utf8");

  const homePatches =
    appBoot.loadOptionalPatches("dsh", join(homePaths.resolveDshHome(), appBoot.PROFILE_PATCH_FILENAME)) ?? [];
  const userOverlays = opts.patches.flatMap((file) => appBoot.loadOverlayPatches("dsh", resolve(file)));
  const bundlePatches = profile.layers.flatMap((layer) => layer.patches);

  // Disable one-shot headless startup/runner so we resume the existing session instead of creating a new one.
  const disableHeadlessAutostart = [
    { id: "headless-startup", disabled: true },
    { id: "headless-runner", disabled: true },
    { id: "session-telemetry-otel", disabled: true },
  ];
  const rows = new Map();
  for (const row of appBoot.composeEntries([bundlePatches, profile.patches, homePatches, userOverlays])) {
    if (typeof row?.id === "string") rows.set(row.id, row);
  }
  const extraOverlays = [...userOverlays, ...disableHeadlessAutostart];
  if (rows.has("agent-presets") && existsSync(shippedPresetRoot)) {
    extraOverlays.push({
      id: "agent-presets",
      config: {
        ...(rows.get("agent-presets")?.config ?? {}),
        roots: [{ path: shippedPresetRoot, trust: "system" }],
      },
    });
  }

  const allPatches = [...bundlePatches, ...profile.patches, ...homePatches, ...extraOverlays];
  const environment = appBoot.loadLayeredEnv("dsh");
  const ctx = await appBoot.boot("dsh", rootConfig, structuredClone(allPatches), (hostCtx) => {
    hostCtx.provide(launchEnv.DSH_LAUNCH_ENVIRONMENT_KEY, environment);
    cmdline.provideCmdline(hostCtx, { args: [], exit: () => {} });
  });

  try {
    await ctx.get("loader")?.await();
    const agents = ctx.get("agents");
    const defaultModel = ctx.get("agentDefaultModel");
    const sessions = ctx.get("sessions");
    if (!agents || !defaultModel || !sessions || typeof agents.resume !== "function") {
      throw new Error("dsh core services do not expose agents.resume");
    }

    const selection = defaultModel.currentSelection();
    const candidateIds = Array.from(new Set([normalizeDshSessionId(opts.sessionId), opts.sessionId]));
    let resumedHandle = null;
    let lastError = null;
    for (const candidateId of candidateIds) {
      try {
        resumedHandle = await agents.resume({
          resumeSessionId: dshSession.SessionId(candidateId),
          agentOptions: {
            provider: selection.provider,
            model: selection.model,
          },
          setup: (agentCtx) => {
            dshAgent.installModelSelection(agentCtx, {
              current: selection,
              assembled: undefined,
            });
          },
        });
        break;
      } catch (err) {
        lastError = err;
      }
    }
    if (!resumedHandle) {
      throw lastError || new Error(`unable to resume dsh session ${opts.sessionId}`);
    }

    const { agent } = resumedHandle;
    await agent.whenIdle();
    const firstSeq = agent.session.seq;
    agent.followup(
      dshLlm.createUserMessage({
        content: [{ type: "text", text: opts.prompt }],
        source: { kind: "user" },
      })
    );
    await agent.whenIdle();
    await sessions.flush(agent.session);
    const outcome = summarizeEvents(agent.session.events, firstSeq);
    if (outcome.reason?.kind === "error") {
      const code = outcome.reason?.error?.code ?? "dsh_error";
      const msg = outcome.reason?.error?.message ?? "turn failed";
      throw new Error(`${code}: ${msg}`);
    }
    process.stdout.write(`${outcome.text}\n`);
  } finally {
    await ctx.fiber?.dispose?.().catch(() => {});
  }
}

function runHeadlessFallback(opts) {
  return new Promise((resolvePromise, rejectPromise) => {
    if (!opts.dshBin || !existsSync(opts.dshBin)) {
      rejectPromise(new Error(`dsh binary entrypoint not found: ${opts.dshBin || "(unset)"}`));
      return;
    }
    let fallbackContext = "";
    if (opts.contextFile && existsSync(opts.contextFile)) {
      try {
        fallbackContext = readFileSync(opts.contextFile, "utf8").trim();
      } catch {
        fallbackContext = "";
      }
    }
    const effectivePrompt = fallbackContext
      ? `${fallbackContext}\n\nUser follow-up request:\n${opts.prompt}`
      : opts.prompt;
    const childArgs = [resolve(opts.dshBin), "--profile", "headless"];
    for (const patch of opts.patches) {
      childArgs.push("--patch", resolve(patch));
    }
    if (effectivePrompt.startsWith("-")) {
      childArgs.push("--", effectivePrompt);
    } else {
      childArgs.push(effectivePrompt);
    }

    const child = spawn(process.execPath, childArgs, {
      cwd: opts.cwd && existsSync(opts.cwd) ? opts.cwd : process.cwd(),
      stdio: ["ignore", "pipe", "pipe"],
      env: process.env,
      windowsHide: true,
    });
    let stdout = "";
    let stderr = "";
    child.stdout.on("data", (chunk) => {
      stdout += chunk.toString("utf8");
    });
    child.stderr.on("data", (chunk) => {
      stderr += chunk.toString("utf8");
    });
    child.on("error", rejectPromise);
    child.on("close", (code) => {
      if (code === 0) {
        process.stdout.write(stdout);
        resolvePromise();
      } else {
        process.stderr.write(stderr || stdout || `dsh fallback exited with code ${code}\n`);
        process.exitCode = code || 1;
        resolvePromise();
      }
    });
  });
}

async function main() {
  const opts = parseArgs(process.argv.slice(2));
  if (!opts.prompt) {
    process.stderr.write("dsh_runner: prompt is required\n");
    process.exit(2);
  }
  if (opts.cwd && existsSync(opts.cwd)) {
    process.chdir(opts.cwd);
  }
  if (opts.dshBin && opts.versionProbe) {
    process.exit(0);
  }
  try {
    await tryNativeResume(opts);
  } catch (resumeErr) {
    // Graceful fallback to headless turn when session cannot be resumed in-place or RC API differs.
    await runHeadlessFallback(opts);
  }
}

main().catch((err) => {
  process.stderr.write(`dsh_runner: ${err instanceof Error ? err.message : String(err)}\n`);
  process.exit(1);
});
