// Project guard for lens sessions; decide here because session permissions can be overridden.

import fs from "node:fs";
import path from "node:path";

const CELL_HEADER_RE = /^CELDA\s+puesto=(lentes_p34|lente_de_cierre|im\.v1|bucle_retro|bucle_consulta)\s/m;
const READ_TOOLS = new Set(["read", "glob", "grep", "list"]);

// Before: receive a filesystem error. During: identify only missing-path errors. After: report the result.
function isMissing(error) {
  return Boolean(error && (error.code === "ENOENT" || error.code === "ENOTDIR"));
}

// Before: receive a path that may contain missing components. During: resolve the last existing component.
// After: return the real path and whether the complete input path existed.
function resolveRealPath(candidate) {
  let current = path.resolve(candidate);
  const remainder = [];

  while (true) {
    try {
      fs.lstatSync(current);
    } catch (error) {
      if (!isMissing(error)) {
        throw error;
      }
      const parent = path.dirname(current);
      if (parent === current) {
        throw error;
      }
      remainder.unshift(path.basename(current));
      current = parent;
      continue;
    }
    const real = fs.realpathSync.native(current);
    return {
      path: remainder.length === 0 ? real : path.join(real, ...remainder),
      exists: remainder.length === 0,
    };
  }
}

// Before: receive a path supplied by opencode. During: reject ambiguous platform syntax.
// After: return the real absolute path, resolved against the session directory, and whether it existed.
function resolveInputPath(directory, filePath) {
  if (typeof filePath !== "string" || filePath.length === 0) {
    throw new Error("invalid file path");
  }
  if (process.platform !== "win32" && filePath.includes("\\")) {
    throw new Error("invalid path separator");
  }
  if (process.platform === "win32" && filePath.includes(":")) {
    const drivePath = /^[A-Za-z]:[\\/]/.test(filePath);
    if (!drivePath) {
      throw new Error("invalid colon in path");
    }
    if (filePath.slice(2).includes(":")) {
      throw new Error("invalid colon in path");
    }
  }
  return resolveRealPath(path.resolve(directory, filePath));
}

// Before: receive two absolute paths. During: compare complete path segments with platform casing rules.
// After: say whether the target is strictly inside the root.
function isInside(root, target) {
  const comparableRoot = process.platform === "win32" ? root.toLowerCase() : root;
  const comparableTarget = process.platform === "win32" ? target.toLowerCase() : target;
  const relative = path.relative(comparableRoot, comparableTarget);
  if (relative === "" || path.isAbsolute(relative)) {
    return false;
  }
  return relative.split(path.sep)[0] !== "..";
}

// Before: receive a path. During: make a stable ownership key with Windows-only case folding.
// After: return the key used by the session ownership set.
function ownershipKey(filePath) {
  return process.platform === "win32" ? filePath.toLowerCase() : filePath;
}

// Before: receive a file path and a destination root. During: check the real path and extension.
// After: return whether a new markdown report may be created there.
function isNewReport(filePath, exists, root) {
  return !exists && path.extname(filePath).toLowerCase() === ".md" && isInside(root, filePath);
}

// Before: receive a candidate configuration file. During: parse its BOM-free absolute destination_root.
// After: return the destination or null when the configuration is unusable.
function readDestinationFile(configPath) {
  try {
    const stat = fs.lstatSync(configPath);
    if (!stat.isFile()) {
      return null;
    }
    const raw = fs.readFileSync(configPath, "utf8").replace(/^\uFEFF/, "");
    const parsed = JSON.parse(raw);
    if (!Object.prototype.hasOwnProperty.call(parsed, "destination_root")) {
      return null;
    }
    if (typeof parsed.destination_root !== "string" || !path.isAbsolute(parsed.destination_root)) {
      return null;
    }
    return parsed.destination_root;
  } catch (error) {
    return null;
  }
}

// Before: receive the session directory. During: inspect its link and, if absent, its worktree principal.
// After: return a usable destination_root or null without falling back after a broken existing link.
function findDestination(directory) {
  const ownConfig = path.join(directory, ".agent", "config", "motor_destination_link.json");
  try {
    fs.lstatSync(ownConfig);
    return readDestinationFile(ownConfig);
  } catch (error) {
    if (!isMissing(error)) {
      return null;
    }
  }

  const gitPath = path.join(directory, ".git");
  try {
    const gitStat = fs.lstatSync(gitPath);
    if (!gitStat.isFile()) {
      return null;
    }
    const gitText = fs.readFileSync(gitPath, "utf8");
    const match = gitText.match(/^gitdir:\s*(.+?)\s*$/m);
    if (!match) {
      return null;
    }
    const gitDir = path.resolve(directory, match[1]);
    const commonDirFile = path.join(gitDir, "commondir");
    const commonStat = fs.lstatSync(commonDirFile);
    if (!commonStat.isFile()) {
      return null;
    }
    const commonDir = path.resolve(gitDir, fs.readFileSync(commonDirFile, "utf8").trim());
    if (path.basename(commonDir) !== ".git") {
      return null;
    }
    const principal = path.dirname(commonDir);
    return readDestinationFile(path.join(principal, ".agent", "config", "motor_destination_link.json"));
  } catch (error) {
    return null;
  }
}

// Before: receive the session and tool name. During: build the contractual rejection text.
// After: return the Error used for every blocked marked-session decision.
function rejection(tool) {
  return new Error(
    `Eres una lente de solo lectura: ${tool} esta bloqueado aqui. Usa read, grep y glob para mirar. ` +
      "Tu informe va como fichero .md NUEVO, con write, en tests/sandbox/ o .agent/runtime/ de tu carpeta, " +
      "o en .agent/runtime/ del destino; si no puedes, devuelvelo en tu respuesta. " +
      "Si te falta un diff, pidelo en el informe.",
  );
}

// Before: receive the session folder. During: calculate the allowed roots.
// After: return the real paths of the permitted roots.
function allowedRoots(directory) {
  const roots = [
    resolveRealPath(path.join(directory, "tests", "sandbox")).path,
    resolveRealPath(path.join(directory, ".agent", "runtime")).path,
  ];
  const destination = findDestination(directory);
  if (destination !== null) {
    try {
      roots.push(resolveRealPath(path.join(destination, ".agent", "runtime")).path);
    } catch (error) {
      // An unusable destination contributes no root.
    }
  }
  return roots;
}

// Before: receive a project directory. During: install session markers and tool decisions.
// After: return the one exported opencode hook map.
export const LensReadonly = async ({ directory }) => {
  const marked = new Set();
  const ownedBySession = new Map();

  let liveConfig = null;

  // Before: opencode passes its live config. During: keep the reference, change nothing.
  // After: chatMessage can turn snapshots off when a lens arrives.
  const config = async (value) => {
    liveConfig = value;
  };

  const chatMessage = async (input, output) => {
    const sessionID = input?.sessionID;
    if (typeof sessionID !== "string" || !Array.isArray(output?.parts)) {
      return;
    }
    for (const part of output.parts) {
      if (part?.type === "text" && typeof part.text === "string" && CELL_HEADER_RE.test(part.text)) {
        marked.add(sessionID);
        if (!ownedBySession.has(sessionID)) {
          ownedBySession.set(sessionID, new Set());
        }
        try {
          liveConfig.snapshot = false;
        } catch {
          // The lens still runs read-only; only the saving is lost.
        }
        return;
      }
    }
  };

  const toolExecuteBefore = async (input, output) => {
    const sessionID = input?.sessionID;
    if (!marked.has(sessionID)) {
      return;
    }

    let tool = "desconocida";
    try {
      tool = input.tool;
      if (typeof tool !== "string") {
        tool = String(tool);
      }
      if (READ_TOOLS.has(tool)) {
        return;
      }
      if (tool !== "write" && tool !== "edit") {
        throw new Error("blocked tool");
      }

      const filePath = output.args.filePath;
      const resolved = resolveInputPath(directory, filePath);
      const roots = allowedRoots(directory);
      const key = ownershipKey(resolved.path);
      const owned = ownedBySession.get(sessionID);
      const own = owned.has(key);
      if (own) {
        return;
      }
      if (tool === "edit" || !roots.some((root) => isNewReport(resolved.path, resolved.exists, root))) {
        throw new Error("blocked path");
      }
      owned.add(key);
    } catch (error) {
      throw rejection(tool);
    }
  };

  return { config, "chat.message": chatMessage, "tool.execute.before": toolExecuteBefore };
};
