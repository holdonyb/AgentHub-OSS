import { createHash } from "node:crypto";
import { mkdir, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { spawn } from "node:child_process";
import { gunzipSync } from "node:zlib";

const LOOPBACK_HOSTS = new Set(["localhost", "127.0.0.1", "::1", "[::1]"]);
const MAX_TAR_UNCOMPRESSED_BYTES = 512 * 1024 * 1024;
const ZIP_EOCD_SIGNATURE = 0x06054b50;
const ZIP_CENTRAL_HEADER_SIGNATURE = 0x02014b50;
const ZIP_LOCAL_HEADER_SIGNATURE = 0x04034b50;

function isInsecureHttpAllowed(env = process.env) {
  const raw = String(env?.AGENTHUB_ALLOW_INSECURE_HTTP || "").trim().toLowerCase();
  return raw === "1" || raw === "true" || raw === "yes";
}

export function isLoopbackHostname(hostname) {
  const normalized = String(hostname || "").trim().toLowerCase();
  return LOOPBACK_HOSTS.has(normalized);
}

export function assertSecureTransportUrl(rawUrl, label = "URL", env = process.env) {
  let parsed;
  try {
    parsed = new URL(String(rawUrl || "").trim());
  } catch {
    throw new Error(`Invalid ${label}: ${rawUrl}`);
  }
  if (parsed.protocol === "https:") {
    return parsed.toString();
  }
  if (parsed.protocol === "http:") {
    if (isLoopbackHostname(parsed.hostname) || isInsecureHttpAllowed(env)) {
      return parsed.toString();
    }
    throw new Error(
      `Insecure HTTP is not allowed for remote ${label} (${parsed.origin}); use HTTPS or set AGENTHUB_ALLOW_INSECURE_HTTP=1`,
    );
  }
  throw new Error(`Unsupported URL protocol '${parsed.protocol}' for ${label}`);
}

function assertSafeRedirectResponse(requestedUrl, response, label, env = process.env) {
  if (!response?.url) {
    return;
  }
  const reqProtocol = new URL(requestedUrl).protocol;
  const finalUrl = assertSecureTransportUrl(response.url, `${label} redirect target`, env);
  const resProtocol = new URL(finalUrl).protocol;
  if (reqProtocol === "https:" && resProtocol !== "https:") {
    throw new Error(`Refusing HTTPS redirect downgrade for ${label}: ${requestedUrl} -> ${response.url}`);
  }
}

export function validateArchiveEntryPath(rawEntryName) {
  if (typeof rawEntryName !== "string" || rawEntryName.length === 0) {
    throw new Error("Unsafe archive entry: empty path");
  }
  if (rawEntryName.includes("\0")) {
    throw new Error("Unsafe archive entry: NUL byte in path");
  }
  if (rawEntryName.startsWith("/") || rawEntryName.startsWith("\\")) {
    throw new Error(`Unsafe archive entry with leading slash: ${rawEntryName}`);
  }
  if (/^[A-Za-z]:/.test(rawEntryName)) {
    throw new Error(`Unsafe archive entry with drive letter: ${rawEntryName}`);
  }
  const normalized = rawEntryName.replace(/\\/g, "/");
  const trimmed = normalized.endsWith("/") ? normalized.replace(/\/+$/, "") : normalized;
  if (!trimmed) {
    throw new Error(`Unsafe archive entry: ${rawEntryName}`);
  }
  const segments = trimmed.split("/");
  for (const segment of segments) {
    if (!segment || segment === ".." || segment.includes(":")) {
      throw new Error(`Unsafe archive entry path segment in: ${rawEntryName}`);
    }
  }
  return segments.join("/");
}

function readNullTerminatedUtf8(buffer, start, end) {
  let stop = start;
  while (stop < end && buffer[stop] !== 0) {
    stop += 1;
  }
  return buffer.subarray(start, stop).toString("utf8");
}

function parseTarOctalSize(buffer, start, end) {
  const firstByte = buffer[start];
  if ((firstByte & 0x80) !== 0) {
    // Base-256 GNU binary size encoding (positive big-endian integer)
    if ((firstByte & 0x40) !== 0) {
      throw new Error("Negative tar entry size is invalid");
    }
    let size = BigInt(firstByte & 0x7f);
    for (let idx = start + 1; idx < end; idx += 1) {
      size = (size << 8n) | BigInt(buffer[idx]);
    }
    if (size > BigInt(MAX_TAR_UNCOMPRESSED_BYTES)) {
      throw new Error("Tar entry exceeds maximum allowed size");
    }
    return Number(size);
  }
  const text = readNullTerminatedUtf8(buffer, start, end).trim();
  if (!text) {
    return 0;
  }
  if (!/^[0-7]+$/.test(text)) {
    throw new Error(`Invalid tar octal size field: ${text}`);
  }
  const parsed = Number.parseInt(text, 8);
  if (!Number.isSafeInteger(parsed) || parsed < 0) {
    throw new Error(`Invalid tar entry size: ${text}`);
  }
  return parsed;
}

function parsePaxRecords(payloadBuffer) {
  const text = payloadBuffer.toString("utf8");
  const records = new Map();
  let index = 0;
  while (index < text.length) {
    const spaceIndex = text.indexOf(" ", index);
    if (spaceIndex === -1) {
      throw new Error("Malformed PAX extended header in tar archive");
    }
    const lengthText = text.slice(index, spaceIndex);
    if (!/^\d+$/.test(lengthText)) {
      throw new Error("Malformed PAX record length in tar archive");
    }
    const byteLength = Number.parseInt(lengthText, 10);
    if (byteLength <= 0) {
      throw new Error("Invalid PAX record length in tar archive");
    }
    // Slice by UTF-8 bytes so multi-byte characters do not skew record boundaries.
    const restBytes = Buffer.from(text.slice(index), "utf8");
    if (byteLength > restBytes.length) {
      throw new Error("Truncated PAX record in tar archive");
    }
    const recordText = restBytes.subarray(0, byteLength).toString("utf8");
    const spaceInRecord = recordText.indexOf(" ");
    const body = recordText.slice(spaceInRecord + 1).replace(/\n$/, "");
    const eqIndex = body.indexOf("=");
    if (eqIndex === -1) {
      throw new Error("Malformed PAX key-value record in tar archive");
    }
    records.set(body.slice(0, eqIndex), body.slice(eqIndex + 1));
    index += recordText.length;
  }
  return records;
}

export function inspectTarGzEntries(archiveBuffer) {
  const tarBuffer = gunzipSync(archiveBuffer, { maxOutputLength: MAX_TAR_UNCOMPRESSED_BYTES });
  if (tarBuffer.length < 512) {
    throw new Error("Invalid tar archive: truncated header");
  }
  const entries = [];
  let offset = 0;
  let zeroBlocks = 0;
  let pendingPaxPath = null;
  let pendingLongName = null;

  while (offset + 512 <= tarBuffer.length) {
    const header = tarBuffer.subarray(offset, offset + 512);
    let allZero = true;
    for (let i = 0; i < 512; i += 1) {
      if (header[i] !== 0) {
        allZero = false;
        break;
      }
    }
    if (allZero) {
      zeroBlocks += 1;
      offset += 512;
      if (zeroBlocks >= 2) {
        break;
      }
      continue;
    }
    zeroBlocks = 0;

    const rawName = readNullTerminatedUtf8(header, 0, 100);
    const size = parseTarOctalSize(header, 124, 136);
    const typeByte = header[156];
    const typeflag = typeByte === 0 ? "\0" : String.fromCharCode(typeByte);
    const linkname = readNullTerminatedUtf8(header, 157, 257);
    const magic = readNullTerminatedUtf8(header, 257, 263);
    const prefix = magic.startsWith("ustar") ? readNullTerminatedUtf8(header, 345, 500) : "";

    const paddedSize = Math.ceil(size / 512) * 512;
    const dataStart = offset + 512;
    const dataEnd = dataStart + size;
    if (dataStart + paddedSize > tarBuffer.length) {
      throw new Error("Truncated tar entry payload");
    }

    if (typeflag === "x" || typeflag === "g") {
      const pax = parsePaxRecords(tarBuffer.subarray(dataStart, dataEnd));
      if (pax.has("linkpath")) {
        throw new Error(`Unsafe tar linkpath in PAX header: ${pax.get("linkpath")}`);
      }
      if (typeflag === "g" && pax.has("path")) {
        throw new Error("Unsafe global PAX path override in tar archive");
      }
      if (typeflag === "x" && pax.has("path")) {
        pendingPaxPath = pax.get("path");
      }
      offset = dataStart + paddedSize;
      continue;
    }

    if (typeflag === "L") {
      pendingLongName = readNullTerminatedUtf8(tarBuffer, dataStart, dataEnd);
      offset = dataStart + paddedSize;
      continue;
    }

    if (typeflag !== "0" && typeflag !== "\0" && typeflag !== "5") {
      throw new Error(`Unsafe tar entry type '${typeflag}' for ${rawName || "<unnamed>"}`);
    }
    if (linkname) {
      throw new Error(`Unsafe tar link target on entry: ${rawName || "<unnamed>"}`);
    }

    const headerPath = prefix ? `${prefix}/${rawName}` : rawName;
    if (pendingPaxPath !== null) {
      const validatedPax = validateArchiveEntryPath(pendingPaxPath);
      if (headerPath) {
        validateArchiveEntryPath(headerPath);
      }
      entries.push(validatedPax);
      pendingPaxPath = null;
      pendingLongName = null;
    } else if (pendingLongName !== null) {
      const validatedLong = validateArchiveEntryPath(pendingLongName);
      if (headerPath && headerPath !== "././@LongLink") {
        validateArchiveEntryPath(headerPath);
      }
      entries.push(validatedLong);
      pendingLongName = null;
    } else {
      entries.push(validateArchiveEntryPath(headerPath));
    }

    offset = dataStart + paddedSize;
  }

  if (pendingPaxPath !== null || pendingLongName !== null) {
    throw new Error("Dangling extended header in tar archive");
  }
  if (entries.length === 0) {
    throw new Error("Worker tar archive contains no entries");
  }
  return entries;
}

export function inspectZipEntries(archiveBuffer) {
  if (archiveBuffer.length < 22) {
    throw new Error("Invalid ZIP archive: too small");
  }
  const minEocdOffset = Math.max(0, archiveBuffer.length - (65535 + 22));
  let eocdOffset = -1;
  for (let pos = archiveBuffer.length - 22; pos >= minEocdOffset; pos -= 1) {
    if (archiveBuffer.readUInt32LE(pos) === ZIP_EOCD_SIGNATURE) {
      const commentLen = archiveBuffer.readUInt16LE(pos + 20);
      if (pos + 22 + commentLen === archiveBuffer.length) {
        eocdOffset = pos;
        break;
      }
    }
  }
  if (eocdOffset === -1) {
    throw new Error("Invalid ZIP archive: End of Central Directory not found");
  }

  const totalEntries = archiveBuffer.readUInt16LE(eocdOffset + 10);
  const cdSize = archiveBuffer.readUInt32LE(eocdOffset + 12);
  const cdOffset = archiveBuffer.readUInt32LE(eocdOffset + 16);
  if (totalEntries === 0xffff || cdSize === 0xffffffff || cdOffset === 0xffffffff) {
    throw new Error("Unsupported ZIP64 worker archive");
  }
  if (totalEntries === 0) {
    throw new Error("Worker ZIP archive contains no entries");
  }
  if (cdOffset + cdSize > eocdOffset) {
    throw new Error("Invalid ZIP archive: Central Directory out of bounds");
  }

  const entries = [];
  let cursor = cdOffset;
  for (let i = 0; i < totalEntries; i += 1) {
    if (cursor + 46 > eocdOffset || archiveBuffer.readUInt32LE(cursor) !== ZIP_CENTRAL_HEADER_SIGNATURE) {
      throw new Error("Invalid ZIP Central Directory header");
    }
    const nameLen = archiveBuffer.readUInt16LE(cursor + 28);
    const extraLen = archiveBuffer.readUInt16LE(cursor + 30);
    const commentLen = archiveBuffer.readUInt16LE(cursor + 32);
    const externalAttrs = archiveBuffer.readUInt32LE(cursor + 38);
    const localHeaderOffset = archiveBuffer.readUInt32LE(cursor + 42);

    const nameEnd = cursor + 46 + nameLen;
    if (nameEnd + extraLen + commentLen > eocdOffset) {
      throw new Error("Truncated ZIP Central Directory entry");
    }
    const entryName = archiveBuffer.subarray(cursor + 46, nameEnd).toString("utf8");
    const validatedName = validateArchiveEntryPath(entryName);

    const unixFileType = (externalAttrs >>> 16) & 0o170000;
    if (unixFileType === 0o120000 || (unixFileType !== 0 && unixFileType !== 0o100000 && unixFileType !== 0o040000)) {
      throw new Error(`Unsafe ZIP entry file type (symlink or special file): ${entryName}`);
    }

    if (
      localHeaderOffset + 30 > cdOffset ||
      archiveBuffer.readUInt32LE(localHeaderOffset) !== ZIP_LOCAL_HEADER_SIGNATURE
    ) {
      throw new Error(`Invalid ZIP Local File Header for ${entryName}`);
    }
    const localNameLen = archiveBuffer.readUInt16LE(localHeaderOffset + 26);
    if (localHeaderOffset + 30 + localNameLen > cdOffset) {
      throw new Error(`Truncated ZIP Local File Header for ${entryName}`);
    }
    const localEntryName = archiveBuffer
      .subarray(localHeaderOffset + 30, localHeaderOffset + 30 + localNameLen)
      .toString("utf8");
    validateArchiveEntryPath(localEntryName);
    if (localEntryName !== entryName) {
      throw new Error(`Mismatched ZIP Central/Local entry name: ${entryName} vs ${localEntryName}`);
    }

    entries.push(validatedName);
    cursor = nameEnd + extraLen + commentLen;
  }

  return entries;
}

export function validateArchiveBuffer(archiveBuffer, platform) {
  if (platform === "windows") {
    return inspectZipEntries(archiveBuffer);
  }
  return inspectTarGzEntries(archiveBuffer);
}

function runCommand(command, args) {
  return new Promise((resolve, reject) => {
    const child = spawn(command, args, { stdio: "inherit" });
    child.on("error", reject);
    child.on("exit", (code) => {
      if (code === 0) {
        resolve();
        return;
      }
      reject(new Error(`${command} exited with code ${code ?? "unknown"}`));
    });
  });
}

export async function extractArchive(archivePath, extractRoot, platform) {
  const archiveBuffer = await readFile(archivePath);
  validateArchiveBuffer(archiveBuffer, platform);

  if (platform === "windows") {
    await runCommand("powershell.exe", [
      "-NoProfile",
      "-ExecutionPolicy",
      "Bypass",
      "-Command",
      `Expand-Archive -LiteralPath '${archivePath.replace(/'/g, "''")}' -DestinationPath '${extractRoot.replace(/'/g, "''")}' -Force`,
    ]);
    return;
  }

  await runCommand("tar", ["-xzf", archivePath, "-C", extractRoot]);
}

export function verifyBundlePayload(payload, manifest, { archiveName, platform }) {
  const bundle = Array.isArray(manifest?.bundles)
    ? manifest.bundles.find((item) => item?.platform === platform)
    : undefined;
  if (!bundle) {
    throw new Error(`Worker manifest does not contain a ${platform} bundle`);
  }
  if (bundle.archive !== archiveName) {
    throw new Error(`Worker manifest archive mismatch: expected ${archiveName}, got ${bundle.archive || "<missing>"}`);
  }
  const expectedSha = String(bundle.sha256 || "").trim().toLowerCase();
  if (!/^[a-f0-9]{64}$/.test(expectedSha)) {
    throw new Error(`Worker manifest is missing a valid sha256 for ${platform}`);
  }
  const actualSha = createHash("sha256").update(payload).digest("hex");
  if (actualSha !== expectedSha) {
    throw new Error(`Worker bundle sha256 mismatch: expected ${expectedSha}, got ${actualSha}`);
  }
  return bundle;
}

export async function prepareBundle(
  { bundleUrl, manifestUrl, archiveName, platform },
  dependencies = {},
) {
  const env = dependencies.env || process.env;
  assertSecureTransportUrl(manifestUrl, "worker manifest URL", env);
  assertSecureTransportUrl(bundleUrl, "worker bundle URL", env);

  const fetchImpl = dependencies.fetchImpl || globalThis.fetch;
  const extract = dependencies.extractArchive || extractArchive;
  const tempRoot = await mkdtemp(path.join(tmpdir(), "agenthub-worker-cli-"));
  try {
    const manifestResponse = await fetchImpl(manifestUrl);
    if (!manifestResponse.ok) {
      throw new Error(`Failed to download worker manifest: ${manifestResponse.status} ${manifestResponse.statusText || ""}`.trim());
    }
    assertSafeRedirectResponse(manifestUrl, manifestResponse, "worker manifest URL", env);
    let manifest;
    try {
      manifest = await manifestResponse.json();
    } catch (error) {
      throw new Error(`Failed to parse worker manifest: ${error.message}`);
    }

    const response = await fetchImpl(bundleUrl);
    if (!response.ok) {
      throw new Error(`Failed to download worker bundle: ${response.status} ${response.statusText}`);
    }
    assertSafeRedirectResponse(bundleUrl, response, "worker bundle URL", env);
    const payload = Buffer.from(await response.arrayBuffer());
    verifyBundlePayload(payload, manifest, { archiveName, platform });
    const archivePath = path.join(tempRoot, archiveName);
    const extractRoot = path.join(tempRoot, "extract");
    await writeFile(archivePath, payload);
    await mkdir(extractRoot, { recursive: true });
    await extract(archivePath, extractRoot, platform);

    const bundleRoot = path.join(extractRoot, "agenthub-worker");
    return {
      tempRoot,
      bundleRoot,
      cleanup: async () => rm(tempRoot, { recursive: true, force: true }),
    };
  } catch (error) {
    await rm(tempRoot, { recursive: true, force: true });
    throw error;
  }
}
