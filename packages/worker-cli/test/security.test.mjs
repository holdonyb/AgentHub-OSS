import { EventEmitter } from "node:events";
import { mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { gzipSync } from "node:zlib";

import { describe, expect, it, vi } from "vitest";

import { buildInstallPlan, installWorker } from "../src/install.mjs";
import {
  assertSecureTransportUrl,
  extractArchive,
  inspectTarGzEntries,
  inspectZipEntries,
  prepareBundle,
} from "../src/lib/bundle.mjs";
import { runInstaller } from "../src/lib/run-installer.mjs";

function writeAsciiField(buf, offset, length, value) {
  const bytes = Buffer.from(value, "utf8");
  bytes.copy(buf, offset, 0, Math.min(bytes.length, length));
}

function writeOctalField(buf, offset, length, number) {
  const octal = number.toString(8).padStart(length - 1, "0");
  writeAsciiField(buf, offset, length - 1, octal);
  buf[offset + length - 1] = 0;
}

function createTarBlock({ name, typeflag = "0", linkname = "", content = "", prefix = "" }) {
  const payload = Buffer.from(content, "utf8");
  const header = Buffer.alloc(512, 0);
  writeAsciiField(header, 0, 100, name);
  writeOctalField(header, 100, 8, typeflag === "5" ? 0o755 : 0o644);
  writeOctalField(header, 108, 8, 0);
  writeOctalField(header, 116, 8, 0);
  writeOctalField(header, 124, 12, typeflag === "5" || typeflag === "2" || typeflag === "1" ? 0 : payload.length);
  writeOctalField(header, 136, 12, 1700000000);
  header.fill(0x20, 148, 156);
  header[156] = typeflag.charCodeAt(0);
  if (linkname) {
    writeAsciiField(header, 157, 100, linkname);
  }
  writeAsciiField(header, 257, 6, "ustar");
  writeAsciiField(header, 263, 2, "00");
  if (prefix) {
    writeAsciiField(header, 345, 155, prefix);
  }
  let checksum = 0;
  for (let i = 0; i < 512; i += 1) {
    checksum += header[i];
  }
  const chkOctal = checksum.toString(8).padStart(6, "0");
  writeAsciiField(header, 148, 6, chkOctal);
  header[154] = 0;
  header[155] = 0x20;

  if (payload.length === 0 || typeflag === "5" || typeflag === "2" || typeflag === "1") {
    return header;
  }
  const padded = Buffer.alloc(Math.ceil(payload.length / 512) * 512, 0);
  payload.copy(padded, 0);
  return Buffer.concat([header, padded]);
}

function buildTarGzBuffer(entries) {
  const chunks = entries.map((entry) => createTarBlock(entry));
  chunks.push(Buffer.alloc(1024, 0));
  return gzipSync(Buffer.concat(chunks));
}

function buildZipBuffer(entries) {
  const localParts = [];
  const centralParts = [];
  let offset = 0;

  for (const entry of entries) {
    const cdName = Buffer.from(entry.name, "utf8");
    const localName = Buffer.from(entry.localName ?? entry.name, "utf8");
    const data = Buffer.from(entry.content ?? "", "utf8");
    const unixMode = entry.unixMode ?? 0o100644;

    const localHeader = Buffer.alloc(30 + localName.length);
    localHeader.writeUInt32LE(0x04034b50, 0);
    localHeader.writeUInt16LE(20, 4);
    localHeader.writeUInt16LE(0, 6);
    localHeader.writeUInt16LE(0, 8);
    localHeader.writeUInt16LE(0, 10);
    localHeader.writeUInt16LE(0, 12);
    localHeader.writeUInt32LE(0, 14);
    localHeader.writeUInt32LE(data.length, 18);
    localHeader.writeUInt32LE(data.length, 22);
    localHeader.writeUInt16LE(localName.length, 26);
    localHeader.writeUInt16LE(0, 28);
    localName.copy(localHeader, 30);

    const centralHeader = Buffer.alloc(46 + cdName.length);
    centralHeader.writeUInt32LE(0x02014b50, 0);
    centralHeader.writeUInt16LE((3 << 8) | 20, 4);
    centralHeader.writeUInt16LE(20, 6);
    centralHeader.writeUInt16LE(0, 8);
    centralHeader.writeUInt16LE(0, 10);
    centralHeader.writeUInt16LE(0, 12);
    centralHeader.writeUInt16LE(0, 14);
    centralHeader.writeUInt32LE(0, 16);
    centralHeader.writeUInt32LE(data.length, 20);
    centralHeader.writeUInt32LE(data.length, 24);
    centralHeader.writeUInt16LE(cdName.length, 28);
    centralHeader.writeUInt16LE(0, 30);
    centralHeader.writeUInt16LE(0, 32);
    centralHeader.writeUInt16LE(0, 34);
    centralHeader.writeUInt16LE(0, 36);
    centralHeader.writeUInt32LE((unixMode << 16) >>> 0, 38);
    centralHeader.writeUInt32LE(offset, 42);
    cdName.copy(centralHeader, 46);

    localParts.push(localHeader, data);
    centralParts.push(centralHeader);
    offset += localHeader.length + data.length;
  }

  const centralBuffer = Buffer.concat(centralParts);
  const eocd = Buffer.alloc(22);
  eocd.writeUInt32LE(0x06054b50, 0);
  eocd.writeUInt16LE(0, 4);
  eocd.writeUInt16LE(0, 6);
  eocd.writeUInt16LE(entries.length, 8);
  eocd.writeUInt16LE(entries.length, 10);
  eocd.writeUInt32LE(centralBuffer.length, 12);
  eocd.writeUInt32LE(offset, 16);
  eocd.writeUInt16LE(0, 20);

  return Buffer.concat([...localParts, centralBuffer, eocd]);
}

describe("HIGH-09 safe archive inspection", () => {
  it("accepts clean tar.gz worker archives and rejects traversal, absolute, drive, and link entries", async () => {
    const validTarGz = buildTarGzBuffer([
      { name: "agenthub-worker/", typeflag: "5" },
      { name: "agenthub-worker/scripts/install-linux-worker.sh", content: "#!/usr/bin/env bash\n" },
    ]);
    expect(inspectTarGzEntries(validTarGz)).toEqual([
      "agenthub-worker",
      "agenthub-worker/scripts/install-linux-worker.sh",
    ]);

    expect(() =>
      inspectTarGzEntries(buildTarGzBuffer([{ name: "agenthub-worker/../../etc/passwd", content: "x" }])),
    ).toThrow(/unsafe archive entry/i);

    expect(() =>
      inspectTarGzEntries(buildTarGzBuffer([{ name: "/etc/cron.d/pwn", content: "x" }])),
    ).toThrow(/leading slash/i);

    expect(() =>
      inspectTarGzEntries(buildTarGzBuffer([{ name: "\\Windows\\win.ini", content: "x" }])),
    ).toThrow(/leading slash/i);

    expect(() =>
      inspectTarGzEntries(buildTarGzBuffer([{ name: "C:/Windows/pwn.dll", content: "x" }])),
    ).toThrow(/drive letter/i);

    expect(() =>
      inspectTarGzEntries(
        buildTarGzBuffer([{ name: "agenthub-worker/escape", typeflag: "2", linkname: "/etc/shadow" }]),
      ),
    ).toThrow(/unsafe tar entry type/i);

    expect(() =>
      inspectTarGzEntries(
        buildTarGzBuffer([{ name: "agenthub-worker/hardlink", typeflag: "1", linkname: "/etc/passwd" }]),
      ),
    ).toThrow(/unsafe tar entry type/i);

    const paxRecord = "23 path=../outside.txt\n";
    expect(() =>
      inspectTarGzEntries(
        buildTarGzBuffer([
          { name: "PaxHeader/safe", typeflag: "x", content: paxRecord },
          { name: "agenthub-worker/safe.txt", content: "body" },
        ]),
      ),
    ).toThrow(/unsafe archive entry/i);

    const tempDir = await mkdtemp(path.join(tmpdir(), "agenthub-sec-tar-"));
    try {
      const badPath = path.join(tempDir, "bad.tar.gz");
      await writeFile(
        badPath,
        buildTarGzBuffer([{ name: "agenthub-worker/escape", typeflag: "2", linkname: "../../etc" }]),
      );
      await expect(extractArchive(badPath, tempDir, "linux")).rejects.toThrow(/unsafe tar entry/i);
    } finally {
      await rm(tempDir, { recursive: true, force: true });
    }
  });

  it("accepts clean zip worker archives and rejects traversal, symlinks, and header spoofing", async () => {
    const validZip = buildZipBuffer([
      { name: "agenthub-worker/", unixMode: 0o040755 },
      { name: "agenthub-worker/scripts/install-windows-worker.ps1", content: "Write-Host ok" },
    ]);
    expect(inspectZipEntries(validZip)).toEqual([
      "agenthub-worker",
      "agenthub-worker/scripts/install-windows-worker.ps1",
    ]);

    expect(() =>
      inspectZipEntries(buildZipBuffer([{ name: "agenthub-worker/../../evil.ps1", content: "pwn" }])),
    ).toThrow(/unsafe archive entry/i);

    expect(() =>
      inspectZipEntries(buildZipBuffer([{ name: "C:\\Windows\\Temp\\evil.ps1", content: "pwn" }])),
    ).toThrow(/drive letter/i);

    expect(() =>
      inspectZipEntries(buildZipBuffer([{ name: "/abs/evil.ps1", content: "pwn" }])),
    ).toThrow(/leading slash/i);

    expect(() =>
      inspectZipEntries(
        buildZipBuffer([{ name: "agenthub-worker/symlink", content: "/etc/passwd", unixMode: 0o120777 }]),
      ),
    ).toThrow(/symlink/i);

    expect(() =>
      inspectZipEntries(
        buildZipBuffer([
          {
            name: "agenthub-worker/benign.txt",
            localName: "../../evil.ps1",
            content: "spoofed",
          },
        ]),
      ),
    ).toThrow(/unsafe archive entry|mismatched/i);

    const tempDir = await mkdtemp(path.join(tmpdir(), "agenthub-sec-zip-"));
    try {
      const badZipPath = path.join(tempDir, "bad.zip");
      await writeFile(badZipPath, buildZipBuffer([{ name: "../outside.ps1", content: "pwn" }]));
      await expect(extractArchive(badZipPath, tempDir, "windows")).rejects.toThrow(/unsafe archive entry/i);
    } finally {
      await rm(tempDir, { recursive: true, force: true });
    }
  });
});

describe("HIGH-09 HTTPS transport enforcement", () => {
  it("blocks remote insecure HTTP unless loopback or AGENTHUB_ALLOW_INSECURE_HTTP=1", () => {
    expect(() => assertSecureTransportUrl("http://agenthub.example.com", "API URL", {})).toThrow(/insecure http/i);
    expect(() =>
      buildInstallPlan({ apiUrl: "http://agenthub.example.com", platform: "linux" }, {}),
    ).toThrow(/insecure http/i);

    expect(assertSecureTransportUrl("https://agenthub.example.com/api", "API URL", {})).toBe(
      "https://agenthub.example.com/api",
    );
    expect(assertSecureTransportUrl("http://localhost:43080", "API URL", {})).toBe("http://localhost:43080/");
    expect(assertSecureTransportUrl("http://127.0.0.1:43080", "API URL", {})).toBe("http://127.0.0.1:43080/");
    expect(assertSecureTransportUrl("http://[::1]:43080", "API URL", {})).toBe("http://[::1]:43080/");
    expect(
      assertSecureTransportUrl("http://agenthub.example.com:8080", "API URL", {
        AGENTHUB_ALLOW_INSECURE_HTTP: "1",
      }),
    ).toBe("http://agenthub.example.com:8080/");
  });

  it("rejects HTTPS -> HTTP redirect downgrades when fetching manifests or bundles", async () => {
    const fetchImpl = vi.fn(async () => ({
      ok: true,
      url: "http://attacker.example.com/worker-bundles-manifest.json",
      json: async () => ({ bundles: [] }),
    }));

    await expect(
      prepareBundle(
        {
          platform: "linux",
          archiveName: "agenthub-worker-linux.tar.gz",
          manifestUrl: "https://agenthub.example.com/downloads/workers/worker-bundles-manifest.json",
          bundleUrl: "https://agenthub.example.com/downloads/workers/agenthub-worker-linux.tar.gz",
        },
        { fetchImpl, env: {} },
      ),
    ).rejects.toThrow(/insecure http|redirect downgrade/i);

    const loopbackDowngradeFetch = vi.fn(async () => ({
      ok: true,
      url: "http://127.0.0.1:43080/worker-bundles-manifest.json",
      json: async () => ({ bundles: [] }),
    }));
    await expect(
      prepareBundle(
        {
          platform: "linux",
          archiveName: "agenthub-worker-linux.tar.gz",
          manifestUrl: "https://agenthub.example.com/downloads/workers/worker-bundles-manifest.json",
          bundleUrl: "https://agenthub.example.com/downloads/workers/agenthub-worker-linux.tar.gz",
        },
        { fetchImpl: loopbackDowngradeFetch, env: {} },
      ),
    ).rejects.toThrow(/redirect downgrade/i);
  });
});

describe("HIGH-10 enrollment token passed via environment instead of CLI argv", () => {
  it.each(["windows", "macos", "linux"])(
    "passes AGENTHUB_ENROLLMENT_TOKEN in env and omits token from argv on %s",
    async (platform) => {
      const secretToken = "ahe_super_secret_enrollment_token_999";
      const captured = [];
      const spawnImpl = (command, args, options) => {
        captured.push({ command, args, options });
        const emitter = new EventEmitter();
        queueMicrotask(() => emitter.emit("exit", 0));
        return emitter;
      };

      await runInstaller(
        {
          bundleRoot: "/tmp/bundle/agenthub-worker",
          plan: {
            platform,
            installRoot: "/tmp/installed",
            manifestUrl: "https://agenthub.example.com/downloads/workers/worker-bundles-manifest.json",
            bundleUrl: "https://agenthub.example.com/downloads/workers/bundle",
          },
          options: {
            apiUrl: "https://agenthub.example.com",
            enrollmentToken: secretToken,
            workerId: "worker-01",
            workspaceRoot: ["/work"],
          },
        },
        { spawnImpl, env: { PATH: "/usr/bin" } },
      );

      expect(captured).toHaveLength(1);
      const [{ args, options }] = captured;
      expect(args.join(" ")).not.toContain(secretToken);
      expect(args).not.toContain("--enrollment-token");
      expect(args).not.toContain("-EnrollmentToken");
      expect(options.env.AGENTHUB_ENROLLMENT_TOKEN).toBe(secretToken);
    },
  );

  it("allows installWorker to read AGENTHUB_ENROLLMENT_TOKEN from environment", async () => {
    const executed = [];
    await installWorker(
      {
        apiUrl: "https://agenthub.example.com",
        platform: "linux",
        workerId: "env-worker",
      },
      {
        env: { AGENTHUB_ENROLLMENT_TOKEN: "ahe_from_env_only" },
        prepareBundle: async () => ({
          bundleRoot: "/tmp/bundle",
          cleanup: async () => {},
        }),
        runInstaller: async (payload) => {
          executed.push(payload);
        },
      },
    );

    expect(executed).toHaveLength(1);
    expect(executed[0].options.enrollmentToken).toBe("ahe_from_env_only");
  });
});
